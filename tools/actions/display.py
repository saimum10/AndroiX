# AndroiX (Phase 4/5): the X11 display backend as seen from Python.
# SPDX-License-Identifier: GPL-3.0-or-later
#
# The backend itself is the C program `androix-bridge` (bridge/): a Wayland server on a private
# socket that shows what Android draws in one X11 window (Phase 5: or, in multi-window mode, one
# window per Android task). This module only starts and stops it,
# asks it about the X display (DPI -> Android density), and reports its statistics.
#
#   androix start  ->  androix-bridge (socket $XDG_RUNTIME_DIR/androix-0)  ->  engine session
#                      with WAYLAND_DISPLAY=androix-0 and ANDROIX_LCD_DENSITY=<from X11 DPI>
import glob
import json
import logging
import os
import signal
import subprocess
import time
import types
from contextlib import suppress

import tools.config
import tools.helpers.gpu
from tools.actions import runtime
from tools.helpers import uimode
from tools.helpers import clipcfg, inputcfg, rendering

BRIDGE_NAME = "androix-bridge"
CLIENT_NAME = "androix-test-client"
SOCKET_NAME = "androix-0"

DENSITY_MIN = 120
DENSITY_MAX = 640

PRESENT_MODES = ("auto", "shm-fd", "put-image")

VENDORS = {"0x8086": "Intel", "0x1002": "AMD", "0x10de": "NVIDIA", "0x1af4": "virtio", "0x15ad": "VMware",
           "0x1414": "Microsoft", "0x1b36": "QEMU", "0x5143": "Qualcomm", "0x13b5": "ARM"}


class DisplayError(RuntimeError):
    pass


# --------------------------------------------------------------------------------------
# finding the binaries
# --------------------------------------------------------------------------------------
def search_dirs():
    src = tools.config.tools_src
    return [os.path.join(src, "bin"), "/usr/lib/androix/bin", os.path.join(src, "build", "bridge")]


def find_binary(name, environ=None):
    environ = os.environ if environ is None else environ
    override = environ.get("ANDROIX_BRIDGE") if name == BRIDGE_NAME else None
    if override:
        return override if os.access(override, os.X_OK) else None
    for d in search_dirs():
        path = os.path.join(d, name)
        if os.access(path, os.X_OK):
            return path
    return None


def require_bridge(environ=None):
    path = find_binary(BRIDGE_NAME, environ)
    if path is None:
        raise DisplayError(
            "androix-bridge (the X11 display backend) is not installed.\n"
            "  Build and install it:  scripts/install-deps-debian13.sh --bridge-dev && make bridge && sudo make install\n"
            "  Or boot without a display:  androix start --headless")
    return path


# --------------------------------------------------------------------------------------
# DPI -> Android density
# --------------------------------------------------------------------------------------
def density_for_dpi(dpi):
    """Android's baseline is 160 dpi per 96 dpi of desktop DPI (100 % scale); round to 4."""
    dpi = float(dpi)
    if dpi <= 0:
        return 160
    value = int(round(dpi * 160.0 / 96.0 / 4.0)) * 4
    return max(DENSITY_MIN, min(DENSITY_MAX, value))


def parse_size(text):
    try:
        w, h = text.lower().split("x")
        w, h = int(w), int(h)
    except (ValueError, AttributeError):
        raise DisplayError("bad --size '{}': use WIDTHxHEIGHT, e.g. 1280x720".format(text))
    if not (16 <= w <= 16384 and 16 <= h <= 16384):
        raise DisplayError("bad --size '{}': both values must be 16..16384".format(text))
    return w, h


# --------------------------------------------------------------------------------------
# options -> command line
# --------------------------------------------------------------------------------------
def options_from_args(args):
    """Collect the display options that `androix start/restart` accept (all optional)."""
    opts = {
        "size": getattr(args, "size", None),
        "fullscreen": bool(getattr(args, "fullscreen", False)),
        "dpi": getattr(args, "dpi", None),
        "density": getattr(args, "density", None),
        "present": getattr(args, "present", None) or "auto",
        "no_show": bool(getattr(args, "no_show", False)),
    }
    try:
        opts["mode"] = uimode.resolve_mode(getattr(args, "mode", None))
    except uimode.ModeError as e:
        raise DisplayError(str(e))
    opts["icon_dir"] = uimode.icon_dir()
    opts["input"] = inputcfg.load()
    opts["clipboard"] = clipcfg.load()
    if opts["size"]:
        parse_size(opts["size"])
    if opts["present"] not in PRESENT_MODES:
        raise DisplayError("bad --present '{}' (choose from {})".format(opts["present"], ", ".join(PRESENT_MODES)))
    for key, lo, hi in (("dpi", 40, 600), ("density", DENSITY_MIN, DENSITY_MAX)):
        if opts[key] is not None and not (lo <= float(opts[key]) <= hi):
            raise DisplayError("bad --{} {} (allowed {}..{})".format(key, opts[key], lo, hi))
    return opts


def stats_path(environ):
    return os.path.join(environ["XDG_RUNTIME_DIR"], "androix-bridge.stats.json")


def bridge_command(bridge, environ, opts, socket_name=SOCKET_NAME, stats=None):
    cmd = [bridge, "--socket", socket_name, "--stats-file", stats or stats_path(environ)]
    if opts.get("size"):
        cmd += ["--size", opts["size"]]
    if opts.get("fullscreen"):
        cmd.append("--fullscreen")
    if opts.get("no_show"):
        cmd.append("--no-show")
    if opts.get("dpi") is not None:
        cmd += ["--dpi", str(opts["dpi"])]
    if opts.get("present") and opts["present"] != "auto":
        cmd += ["--present", opts["present"]]
    if opts.get("mode") == "multi":
        cmd += ["--mode", "multi"]
        if opts.get("icon_dir"):
            cmd += ["--icon-dir", opts["icon_dir"]]
    cmd += inputcfg.bridge_args(opts.get("input") or {})
    if opts.get("clipboard", clipcfg.DEFAULT) != clipcfg.DEFAULT:
        cmd += ["--clipboard", opts["clipboard"]]
    return cmd


# --------------------------------------------------------------------------------------
# probing the X display
# --------------------------------------------------------------------------------------
def engine_gpu_node(args=None):
    """The render node the engine hands to Android; "" when there is none or acceleration is off."""
    try:
        if args is None:
            args = types.SimpleNamespace(config=tools.config.defaults["work"] + "/waydroid.cfg")
        return tools.helpers.gpu.getDriNode(args)[0]
    except Exception:
        logging.debug("cannot determine the GPU render node", exc_info=True)
        return ""


def bridge_shows_gpu_buffers(args=None, environ=None, run=subprocess.run):
    """Can the display show GPU buffers? A running bridge's own answer wins (it may have been started
    before it could open the GPU); else `androix-bridge --probe-gpu` on the engine's node.
    False on any doubt, so that Android falls back to software rendering instead of crashing."""
    stats = read_stats(environ) or {}
    if "gpu" in stats and is_bridge_pid(stats.get("pid")):
        return bool(stats["gpu"].get("dmabuf"))
    node = engine_gpu_node(args)
    bridge = find_binary(BRIDGE_NAME, environ)
    if not node or bridge is None:
        return False
    try:
        r = run([bridge, "--probe-gpu", "--gpu-node", node], capture_output=True, text=True, timeout=15)
        info = json.loads(r.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    if not info.get("dmabuf"):
        logging.warning("The display bridge cannot show GPU buffers (%s): using software rendering",
                        info.get("reason") or "unknown reason")
    return bool(info.get("dmabuf"))


def probe(environ=None, bridge=None, run=subprocess.run):
    """`androix-bridge --probe` -> dict. Raises DisplayError with the bridge's own message."""
    environ = dict(os.environ if environ is None else environ)
    bridge = bridge or require_bridge(environ)
    try:
        r = run([bridge, "--probe"], capture_output=True, text=True, timeout=15, env=environ)
    except (OSError, subprocess.SubprocessError) as e:
        raise DisplayError("cannot run {}: {}".format(bridge, e))
    if r.returncode != 0:
        msg = "\n".join(line.replace("androix-bridge: ", "") for line in r.stderr.strip().splitlines()[-4:])
        raise DisplayError("the X11 display is not usable:\n  " + (msg or "androix-bridge --probe failed"))
    try:
        return json.loads(r.stdout)
    except ValueError:
        raise DisplayError("androix-bridge --probe printed something unreadable")


def effective_density(opts, probe_info, environ):
    """--density > $ANDROIX_LCD_DENSITY > computed from the X11 DPI."""
    if opts.get("density") is not None:
        return int(opts["density"])
    env = environ.get("ANDROIX_LCD_DENSITY")
    if env and env.isdigit():
        return int(env)
    return density_for_dpi(opts.get("dpi") or probe_info.get("dpi") or 96)


# --------------------------------------------------------------------------------------
# bridge process: start / stop / state
# --------------------------------------------------------------------------------------
def bridge_log_path():
    return os.path.join(runtime.state_dir(), "bridge.log")


def _cmdline(pid):
    try:
        with open("/proc/{}/cmdline".format(int(pid)), "rb") as f:
            return f.read().split(b"\0")
    except (OSError, ValueError, TypeError):
        return []


def is_bridge_pid(pid):
    parts = _cmdline(pid)
    return bool(parts) and os.path.basename(parts[0].decode(errors="replace")) == BRIDGE_NAME


def running_bridge_pid():
    pid = runtime.read_runtime_file().get("bridge_pid")
    return pid if pid and is_bridge_pid(pid) else None


def socket_path(environ, socket_name=SOCKET_NAME):
    return os.path.join(environ["XDG_RUNTIME_DIR"], socket_name)


def _record_bridge(pid):
    """Remember the bridge in runtime.json right away, so that stop_bridge() finds it on every failure path."""
    data = runtime.read_runtime_file()
    data.update(bridge_pid=pid, bridge_socket=SOCKET_NAME)
    runtime.write_runtime_file(**data)


def _forget_bridge():
    data = runtime.read_runtime_file()
    if data.pop("bridge_pid", None) is not None or data.pop("bridge_socket", None) is not None:
        data.pop("bridge_socket", None)
        runtime.write_runtime_file(**data)


def start_bridge(environ, opts, timeout=10.0, popen=subprocess.Popen, now=time.monotonic, sleep=time.sleep):
    """Start androix-bridge (detached) and wait until its Wayland socket exists."""
    bridge = require_bridge(environ)
    if not environ.get("DISPLAY"):
        raise DisplayError(
            "DISPLAY is not set: the X11 backend needs a graphical session (log in with 'GNOME on Xorg').\n"
            "  Without a display use:  androix start --headless")
    existing = running_bridge_pid()
    if existing:
        return existing, False
    os.makedirs(runtime.state_dir(), exist_ok=True)
    log_path = bridge_log_path()
    with suppress(OSError):
        if os.path.getsize(log_path) > 2 * 1024 * 1024:
            os.replace(log_path, log_path + ".1")
    with suppress(OSError):
        os.unlink(stats_path(environ))
    cmd = bridge_command(bridge, environ, opts)
    node = engine_gpu_node()
    if node:
        cmd += ["--gpu-node", node]      # the same GPU Android renders on
    log = open(log_path, "ab")
    try:
        log.write("\n=== androix-bridge {} ===\n".format(time.strftime("%Y-%m-%d %H:%M:%S")).encode())
        log.flush()
        proc = popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, env=environ,
                     start_new_session=True, close_fds=True)
    finally:
        log.close()
    _record_bridge(proc.pid)
    deadline = now() + timeout
    sock = socket_path(environ)
    while not os.path.exists(sock):
        if proc.poll() is not None:
            _forget_bridge()
            tail = runtime.tail_file(log_path, 6)
            raise DisplayError("androix-bridge exited immediately (code {}):\n  | {}\n  Full log: {}".format(
                proc.returncode, "\n  | ".join(line.replace("androix-bridge: ", "") for line in tail), log_path))
        if now() >= deadline:
            with suppress(OSError):
                proc.terminate()
            _forget_bridge()
            raise DisplayError("androix-bridge did not create {} within {} s (log: {})".format(sock, int(timeout), log_path))
        sleep(0.05)
    return proc.pid, True


def stop_bridge(timeout=5.0, now=time.monotonic, sleep=time.sleep, kill=os.kill):
    """SIGTERM the bridge we started (only if the pid really is androix-bridge). True if one was running."""
    pid = running_bridge_pid()
    data = runtime.read_runtime_file()
    if "bridge_pid" in data:
        data.pop("bridge_pid", None)
        data.pop("bridge_socket", None)
        runtime.write_runtime_file(**data)
    if not pid:
        return False
    with suppress(OSError):
        kill(int(pid), signal.SIGTERM)
    deadline = now() + timeout
    while is_bridge_pid(pid) and now() < deadline:
        sleep(0.05)
    if is_bridge_pid(pid):
        with suppress(OSError):
            kill(int(pid), signal.SIGKILL)
    return True


def show_window(kill=os.kill):
    pid = running_bridge_pid()
    if not pid:
        raise DisplayError("no androix-bridge is running (start AndroiX with a display: androix start)")
    kill(int(pid), signal.SIGUSR1)
    return pid


def read_stats(environ=None):
    environ = os.environ if environ is None else environ
    if not environ.get("XDG_RUNTIME_DIR"):
        return None
    try:
        with open(stats_path(environ)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


# --------------------------------------------------------------------------------------
# graphics acceleration report
# --------------------------------------------------------------------------------------
def gpu_devices(sysfs="/sys/class/drm"):
    """Render-capable DRM devices: [{'node', 'vendor', 'driver'}]."""
    out = []
    for path in sorted(glob.glob(os.path.join(sysfs, "renderD*"))):
        name = os.path.basename(path)
        dev = os.path.join(path, "device")
        vendor, driver = "?", "?"
        with suppress(OSError):
            with open(os.path.join(dev, "vendor")) as f:
                vid = f.read().strip().lower()
            vendor = VENDORS.get(vid, vid)
        with suppress(OSError):
            driver = os.path.basename(os.readlink(os.path.join(dev, "driver")))
        out.append({"node": "/dev/dri/" + name, "vendor": vendor, "driver": driver})
    return out


def acceleration_report(devices, stats):
    """Plain statement of what is accelerated, without claiming more than is known."""
    lines = []
    if devices:
        lines.append("host GPU render nodes: " + ", ".join("{} ({}, {})".format(d["node"], d["vendor"], d["driver"])
                                                          for d in devices))
    else:
        lines.append("host GPU render nodes: none (Android renders in software)")
    mode = (stats or {}).get("present_mode")
    if mode:
        how = {"shm-fd": "the client's wl_shm memory is handed to the X server without a copy",
               "put-image": "pixels are copied over the X socket"}.get(mode, mode)
        lines.append("bridge -> X11: {} ({})".format(mode, how))
    gpu = (stats or {}).get("gpu") or {}
    if gpu.get("dmabuf"):
        lines.append("Android -> bridge: linux-dmabuf on {}; frames so far: {} GPU, {} software".format(
            gpu.get("node"), gpu.get("dmabuf_frames", 0), gpu.get("shm_frames", 0)))
        lines.append("GPU frames are copied to memory once (GBM read, {} ms on average) before X11 shows them: "
                     "not zero-copy".format(gpu.get("read_ms_avg", 0)))
    elif stats and "gpu" in stats:
        lines.append("Android -> bridge: wl_shm only (no usable GPU node): software rendering")
    lines.append("not measured: GPU load (use intel_gpu_top / radeontop / nvtop) and the X server's CPU use")
    return lines


# --------------------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------------------
def status_info(environ=None):
    environ = dict(os.environ if environ is None else environ)
    stats = read_stats(environ)
    pid = running_bridge_pid()
    info = {
        "bridge_installed": find_binary(BRIDGE_NAME, environ) is not None,
        "bridge_running": bool(pid),
        "bridge_pid": pid,
        "stats": stats if pid else None,
        "gpu_devices": gpu_devices(),
    }
    info["acceleration"] = acceleration_report(info["gpu_devices"], info["stats"])
    return info


def print_status(args, out=print):
    info = status_info()
    if getattr(args, "json", False):
        out(json.dumps(info, indent=2, sort_keys=True))
        return runtime.EXIT_OK if info["bridge_running"] else runtime.EXIT_NOT_RUNNING
    if not info["bridge_installed"]:
        out("X11 bridge:\tnot installed (androix start --headless still works)")
    elif not info["bridge_running"]:
        out("X11 bridge:\tnot running")
    else:
        st = info["stats"] or {}
        w = st.get("window", {})
        out("X11 bridge:\trunning (pid {})".format(info["bridge_pid"]))
        if st:
            mode = st.get("mode", "desktop")
            out("Mode:\t\t{}".format(uimode.MODE_TEXT.get(mode, mode)))
            if mode == "multi":
                wins = st.get("windows") or []
                out("Windows:\t{} open".format(len(wins)))
                for line in uimode.format_windows(wins) if wins else []:
                    out("  " + line)
            else:
                out("Window:\t\t{}x{}{}{}".format(w.get("width"), w.get("height"),
                                                  ", fullscreen" if w.get("fullscreen") else "",
                                                  "" if w.get("mapped") else ", hidden"))
            out("DPI:\t\t{} ({}); Android density {}".format(st.get("dpi"), st.get("dpi_source"),
                                                              density_for_dpi(st.get("dpi") or 96)))
            out("Frames:\t\t{} fps presented, {} fps committed by Android ({} dropped, {} X stalls)".format(
                st.get("fps"), st.get("commit_fps"), st.get("dropped"), st.get("stalls")))
            out("Bridge CPU:\t{} % (last second); X round trip {} ms".format(
                st.get("bridge_cpu_percent"), st.get("xserver_roundtrip_ms_avg")))
            binds = st.get("bound_globals") or {}
            inp = st.get("input")
            if inp:
                out("Input:\t\tkeyboard {}, pointer {}, host input method {}{}".format(
                    inp.get("keyboard"), inp.get("pointer"), "connected" if inp.get("ime") else "not connected",
                    ", pointer captured" if inp.get("captured") else ""))
            out("Android bound:\t{}".format(", ".join(sorted(binds)) or "nothing yet (Android has not connected)"))
    out("")
    for line in info["acceleration"]:
        out(line)
    return runtime.EXIT_OK if info["bridge_running"] else runtime.EXIT_NOT_RUNNING


def print_probe(args, out=print):
    info = probe()
    if getattr(args, "json", False):
        out(json.dumps(info, indent=2, sort_keys=True))
        return runtime.EXIT_OK
    shm = info.get("mit_shm", {})
    out("X display:\t{} ({}x{}, {} Hz)".format(info.get("display"), info.get("screen_width"),
                                              info.get("screen_height"), info.get("refresh_hz")))
    out("DPI:\t\t{} (from {}) -> Android density {}".format(info.get("dpi"), info.get("dpi_source"),
                                                            density_for_dpi(info.get("dpi") or 96)))
    out("MIT-SHM:\t{}{}".format("present, version " + str(shm.get("version")) if shm.get("present") else "missing",
                                ", fd passing (zero-copy) possible" if shm.get("fd_passing_version") else
                                " (no fd passing: put-image fallback)"))
    out("Window manager:\t{}".format(info.get("window_manager") or "none/unknown"))
    return runtime.EXIT_OK


def run_test(args, out=print, popen=subprocess.Popen):
    """Bridge + synthetic client for a few seconds: checks the window path without Android."""
    environ = runtime.user_env()
    bridge = require_bridge(environ)
    client = find_binary(CLIENT_NAME, environ)
    if client is None:
        raise DisplayError("androix-test-client is not installed (it is built together with androix-bridge)")
    if not environ.get("DISPLAY"):
        raise DisplayError("DISPLAY is not set; run this from a graphical session")
    if running_bridge_pid():
        raise DisplayError("the AndroiX bridge is running; stop it first (androix stop)")
    seconds = max(1, int(getattr(args, "seconds", 5) or 5))
    opts = options_from_args(args)
    sock = "androix-test-{}".format(os.getpid())
    stats = os.path.join(environ["XDG_RUNTIME_DIR"], "androix-test.stats.json")
    cmd = bridge_command(bridge, environ, opts, socket_name=sock, stats=stats) + ["--run-for", str(seconds + 6)]
    bridge_proc = popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                        env=environ, text=True)
    try:
        deadline = time.monotonic() + 10
        while not os.path.exists(socket_path(environ, sock)):
            if bridge_proc.poll() is not None or time.monotonic() > deadline:
                err = bridge_proc.stderr.read() if bridge_proc.poll() is not None else ""
                raise DisplayError("androix-bridge did not start:\n  " + err.strip().replace("\n", "\n  "))
            time.sleep(0.05)
        ccmd = [client, "--socket", sock, "--seconds", str(seconds)]
        if opts.get("size"):
            ccmd += ["--size", opts["size"]]
        if getattr(args, "uncapped", False):
            ccmd.append("--uncapped")
        out("Showing a synthetic test window for {} s (this is NOT Android)...".format(seconds))
        t0 = time.monotonic()
        cpu0 = _proc_cpu(bridge_proc.pid)
        r = subprocess.run(ccmd, env=environ, capture_output=True, text=True, timeout=seconds + 30)
        wall = max(time.monotonic() - t0, 0.001)
        cpu = (_proc_cpu(bridge_proc.pid) - cpu0) if cpu0 is not None else None
        time.sleep(1.2)
        if r.returncode != 0:
            raise DisplayError("test client failed: " + (r.stderr.strip() or "exit {}".format(r.returncode)))
        res = json.loads(r.stdout.strip().splitlines()[-1])
        st = read_stats_file(stats) or {}
    finally:
        with suppress(OSError):
            bridge_proc.terminate()
        with suppress(Exception):
            bridge_proc.wait(timeout=5)
        with suppress(Exception):
            bridge_proc.stderr.close()
        with suppress(OSError):
            os.unlink(stats)
    out("Client:\t\t{} frames in {:.1f} s = {:.1f} fps".format(res["frames"], res["seconds"], res["fps"]))
    out("Bridge:\t\t{} presented, {} dropped, mode {}".format(st.get("presents"), st.get("dropped"), st.get("present_mode")))
    if cpu is not None:
        out("Bridge CPU:\t{:.1f} % of one core".format(cpu / wall * 100.0))
    out("X round trip:\t{} ms (average)".format(st.get("xserver_roundtrip_ms_avg")))
    out("Window:\t\t{}x{}, DPI {} ({})".format(res["buffer"][0], res["buffer"][1], st.get("dpi"), st.get("dpi_source")))
    out("Measures the bridge and your X server only; it says nothing about how Android itself performs.")
    return runtime.EXIT_OK


def read_stats_file(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _proc_cpu(pid):
    try:
        with open("/proc/{}/stat".format(pid)) as f:
            fields = f.read().rsplit(")", 1)[1].split()
        return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        return None


# --------------------------------------------------------------------------------------
# GPU acceleration on/off
# --------------------------------------------------------------------------------------
def gpu_report(args, environ=None, prop_path=None):
    """Three separate facts: the setting, what the last container start applied, and what Android is
    really sending to the bridge. None means "not known", never "fine"."""
    setting = "off" if tools.config.load(args)["waydroid"].get("drm_device") == "none" else "on"
    applied, reason = rendering.applied(prop_path)
    observed, frames = None, {}
    if running_bridge_pid():
        stats = read_stats(dict(os.environ if environ is None else environ)) or {}
        frames = stats.get("gpu") or {}
        if frames.get("dmabuf_frames"):
            observed = "hardware"
        elif frames.get("shm_frames"):
            observed = "software"
    restart = bool(applied) and ((setting == "off" and applied == "hardware") or
                                 (setting == "on" and reason == "gpu-off"))
    if restart:
        verdict = "not applied yet: restart AndroiX"
    elif observed and applied and observed != applied:
        verdict = "MISMATCH: {} rendering was applied, but Android draws in {}".format(applied, observed)
    elif observed:
        verdict = "verified: Android draws with {} rendering".format(observed)
    elif applied:
        verdict = "applied {} rendering; no frames seen to verify it".format(applied)
    else:
        verdict = "takes effect when AndroiX starts"
    hint = None
    node = engine_gpu_node(args) if setting == "on" else ""
    if node and not os.access(node, os.R_OK | os.W_OK):
        hint = ("your user cannot open {}: sudo usermod -aG render $USER, then log out and in".format(node))
    return {"hint": hint, "setting": setting, "applied": applied, "reason": rendering.REASON_TEXT.get(reason, reason),
            "observed": observed, "restart_needed": restart, "verdict": verdict,
            "dmabuf_frames": frames.get("dmabuf_frames"), "shm_frames": frames.get("shm_frames")}


def set_gpu(args, mode, command="gpu"):
    """on: the engine picks a render node (software fallback stays). off: `drm_device = none`."""
    if os.geteuid() != 0:
        raise RuntimeError('Action "display {0} {1}" needs root access, run: sudo androix display {0} {1}'.format(
            command, mode))
    enable = (mode == "on") == (command == "gpu")
    cfg = tools.config.load(args)
    current = cfg["waydroid"].get("drm_device", "")
    if not enable:
        if current and current != "none":
            cfg["waydroid"]["androix_drm_device"] = current    # not a config key: restored below
        cfg["waydroid"]["drm_device"] = "none"
    elif current == "none":
        previous = cfg["waydroid"].pop("androix_drm_device", None)    # a node the user had chosen
        if previous:
            cfg["waydroid"]["drm_device"] = previous
        else:
            cfg["waydroid"].pop("drm_device", None)
    tools.config.save(args, cfg)


def gpu_command(args, out=print):
    if args.mode != "status":
        set_gpu(args, args.mode)
    info = gpu_report(args)
    if getattr(args, "json", False):
        out(json.dumps(info, indent=2, sort_keys=True))
        return runtime.EXIT_OK
    out("GPU acceleration:\t{}".format(info["setting"]))
    if info["applied"]:
        out("Last start used:\t{} ({})".format(info["applied"], info["reason"]))
    if info["observed"]:
        out("Frames from Android:\t{} GPU, {} software".format(info["dmabuf_frames"], info["shm_frames"]))
    out("Status:\t\t\t{}".format(info["verdict"]))
    if info["hint"]:
        out("Hint:\t\t\t{}".format(info["hint"]))
    if args.mode != "status":
        out("Restart AndroiX to apply it: androix restart")
    return runtime.EXIT_OK


# the older name of the same switch
def software_render(args, out=print):
    """`drm_device = none` in /var/lib/waydroid/waydroid.cfg makes the engine skip the GPU render node."""
    cfg = tools.config.load(args)
    current = cfg["waydroid"].get("drm_device", "")
    mode = args.mode
    if mode == "status":
        out("Software rendering: {}".format("forced (drm_device = none)" if current == "none" else
                                            "not forced (the engine picks a GPU render node when it can)"))
        return runtime.EXIT_OK
    set_gpu(args, mode, command="software-render")
    out("Software rendering {}. Restart AndroiX for it to take effect: androix restart".format(
        "forced" if mode == "on" else "no longer forced"))
    return runtime.EXIT_OK


def dispatch(args):
    sub = getattr(args, "subaction", None)
    try:
        if sub == "status":
            return print_status(args)
        if sub == "probe":
            return print_probe(args)
        if sub == "test":
            return run_test(args)
        if sub == "software-render":
            return software_render(args)
        if sub == "gpu":
            return gpu_command(args)
    except DisplayError as e:
        print("Error: {}".format(e))
        return runtime.EXIT_FAIL
    print("Run 'androix display -h' for usage information.")
    return runtime.EXIT_OK


def show(args):
    try:
        pid = show_window()
    except DisplayError as e:
        print("Error: {}".format(e))
        return runtime.EXIT_FAIL
    print("Showing the AndroiX window (bridge pid {}).".format(pid))
    return runtime.EXIT_OK
