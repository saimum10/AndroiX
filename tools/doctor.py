# AndroiX (Phase 3): `androix doctor` - kernel, dependency, service and permission checks.
# SPDX-License-Identifier: GPL-3.0-or-later
#
# This module must work when the rest of the engine cannot even be imported (for example
# python3-gbinder is missing), so it uses the standard library only. tools/__init__.py
# calls main() directly in that case.
#
# Result levels:  PASS  ok            INFO  informational, nothing to do
#                 WARN  degraded or unverified   FAIL  `androix start` will not work
import configparser
import glob as _glob
import gzip
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys

PASS, INFO, WARN, FAIL = "PASS", "INFO", "WARN", "FAIL"

SBIN = "/usr/local/sbin:/usr/sbin:/sbin"

BINDER_NODES = ("anbox-binder", "puddlejumper", "bonder", "binder")

CONTAINER_UNIT = "androix-container.service"
USER_UNIT = "androix-session.service"
SYSTEM_UNIT_DIRS = ("/usr/lib/systemd/system", "/lib/systemd/system", "/etc/systemd/system")
USER_UNIT_DIRS = ("/usr/lib/systemd/user", "/lib/systemd/user", "/etc/systemd/user")


# --------------------------------------------------------------------------------------
# host access (replaceable in tests)
# --------------------------------------------------------------------------------------
class Host:
    def read(self, path):
        try:
            with open(path, "r", errors="replace") as f:
                return f.read()
        except OSError:
            return None

    def exists(self, path):
        return os.path.exists(path)

    def isdir(self, path):
        return os.path.isdir(path)

    def glob(self, pattern):
        return sorted(_glob.glob(pattern))

    def env(self, name, default=None):
        return os.environ.get(name, default)

    def which(self, name):
        return shutil.which(name, path=os.environ.get("PATH", "") + ":" + SBIN)

    def run(self, cmd, timeout=10):
        """-> (returncode, stdout); (None, "") if the program does not exist."""
        env = dict(os.environ, PATH=os.environ.get("PATH", "") + ":" + SBIN, LC_ALL="C")
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
            return r.returncode, r.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return None, ""

    def has_module(self, name):
        try:
            return importlib.util.find_spec(name) is not None
        except (ImportError, ValueError):
            return False

    def uname_release(self):
        return os.uname().release

    def machine(self):
        return os.uname().machine

    def uid(self):
        return os.getuid()

    def disk_free(self, path):
        try:
            return shutil.disk_usage(path).free
        except OSError:
            return None

    def kernel_config(self):
        """CONFIG_* -> value of the running kernel, {} when no config is readable."""
        text = None
        path = "/boot/config-" + self.uname_release()
        if self.exists(path):
            text = self.read(path)
        elif self.exists("/proc/config.gz"):
            try:
                with gzip.open("/proc/config.gz", "rt", errors="replace") as f:
                    text = f.read()
            except OSError:
                text = None
        cfg = {}
        for line in (text or "").splitlines():
            m = re.match(r"^(CONFIG_[A-Z0-9_]+)=(.*)$", line.strip())
            if m:
                cfg[m.group(1)] = m.group(2)
        return cfg


# --------------------------------------------------------------------------------------
# checks: each returns (level, summary, hint-or-None)
# --------------------------------------------------------------------------------------
def _os_release(h):
    out = {}
    for line in (h.read("/etc/os-release") or "").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k] = v.strip().strip('"')
    return out


def check_os(h):
    osr = _os_release(h)
    name = osr.get("PRETTY_NAME") or osr.get("NAME") or "unknown"
    if osr.get("ID") == "debian" and osr.get("VERSION_ID") == "13":
        return PASS, name, None
    return WARN, name + " (AndroiX targets Debian 13)", \
        "Other systems may work but are not what AndroiX is built and tested for."


def check_arch(h):
    machine = h.machine()
    if machine in ("x86_64", "i686"):
        cpuinfo = h.read("/proc/cpuinfo") or ""
        if "ssse3" not in cpuinfo:
            return FAIL, machine + ": CPU lacks SSSE3", "The Android images need SSSE3; `androix init` refuses this CPU."
        if machine == "x86_64" and "sse4_2" not in cpuinfo:
            return INFO, machine + ": no SSE4.2, the 32-bit x86 image will be used", None
        return PASS, machine, None
    if machine in ("aarch64", "armv7l", "armv8l"):
        return PASS, machine, None
    return FAIL, machine + " is not a supported architecture", None


def check_kernel(h):
    return INFO, "kernel " + h.uname_release(), None


def check_session_type(h):
    st = h.env("XDG_SESSION_TYPE")
    if st == "x11":
        return PASS, "X11 session (DISPLAY={})".format(h.env("DISPLAY") or "unset"), None
    if st == "wayland":
        return WARN, "Wayland session; AndroiX targets X11", \
            "Choose 'GNOME on Xorg' at the login screen. Headless mode (`androix start --headless`) does not care."
    return INFO, "XDG_SESSION_TYPE={}".format(st or "unset") + " (fine for --headless)", None


def check_cgroup(h):
    if h.exists("/sys/fs/cgroup/cgroup.controllers"):
        return INFO, "cgroup v2 (unified)", None
    return INFO, "cgroup v1 or hybrid", None


def check_binder(h):
    fs = h.read("/proc/filesystems") or ""
    registered = any(line.split()[-1:] == ["binder"] for line in fs.splitlines())
    nodes = [n for n in BINDER_NODES if h.exists("/dev/" + n)]
    if registered:
        return PASS, "binderfs is registered in the kernel" + (
            "; device nodes present: " + ", ".join(nodes) if nodes else ""), None
    rc, _ = h.run(["modinfo", "binder_linux"])
    if rc == 0:
        return PASS, "binder_linux module is available (the engine loads it on `androix start`)", None
    cfg = h.kernel_config()
    found = ", ".join("{}={}".format(k, cfg[k]) for k in
                      ("CONFIG_ANDROID_BINDER_IPC", "CONFIG_ANDROID_BINDERFS") if k in cfg) or "kernel config not readable"
    return FAIL, "kernel has no binderfs and no binder_linux module ({})".format(found), \
        ("Android cannot run without binder. Boot a kernel built with CONFIG_ANDROID_BINDER_IPC and "
         "CONFIG_ANDROID_BINDERFS (built-in or as the binder_linux module). AndroiX cannot work around this.")


def check_ashmem(h):
    if h.exists("/dev/ashmem"):
        return PASS, "/dev/ashmem present", None
    return INFO, "no /dev/ashmem; the engine sets sys.use_memfd=true (expected on kernels >= 5.18)", None


def check_overlayfs(h):
    fs = h.read("/proc/filesystems") or ""
    if any(line.split()[-1:] == ["overlay"] for line in fs.splitlines()):
        return PASS, "overlayfs available", None
    return WARN, "overlayfs not listed in /proc/filesystems", \
        "The engine then disables mount_overlays (changes to the system image are not kept)."


def check_loop(h):
    if h.exists("/dev/loop-control"):
        return PASS, "loop devices available (system/vendor images are loop-mounted)", None
    return WARN, "/dev/loop-control missing", "`modprobe loop` as root; the images are mounted through loop devices."


def check_lxc(h):
    required = ("lxc-start", "lxc-stop", "lxc-attach", "lxc-info")
    missing = [c for c in required if not h.which(c)]
    if missing:
        return FAIL, "missing: " + ", ".join(missing), "apt install lxc"
    rc, ver = h.run(["lxc-info", "--version"])
    extra = [c for c in ("lxc-freeze", "lxc-unfreeze") if not h.which(c)]
    if extra:
        return WARN, "LXC {} but missing {} (suspend/freeze will not work)".format(ver or "?", ", ".join(extra)), None
    return PASS, "LXC " + (ver or "version unknown"), None


def check_net_tools(h):
    missing = [c for c in ("ip", "dnsmasq") if not h.which(c)]
    if not (h.which("iptables") or h.which("iptables-legacy")):
        missing.append("iptables")
    if missing:
        return FAIL, "missing: " + ", ".join(missing), \
            "apt install iproute2 dnsmasq-base iptables   (data/scripts/waydroid-net.sh needs them to build the waydroid0 bridge)"
    return PASS, "ip, dnsmasq, iptables found", None


def check_modprobe(h):
    if h.which("modprobe"):
        return PASS, "modprobe found", None
    return WARN, "modprobe not found", "apt install kmod (needed to load binder_linux)"


def check_python_modules(h):
    out = []
    for mod, pkg in (("dbus", "python3-dbus"), ("gi", "python3-gi"), ("gbinder", "python3-gbinder (+ libgbinder1)")):
        if not h.has_module(mod):
            out.append((mod, pkg))
    if out:
        hint = "apt install " + " ".join(p for _, p in out)
        if any(m == "gbinder" for m, _ in out):
            hint += ("\npython3-gbinder is not in every Debian 13 repository; "
                     "see `scripts/install-deps-debian13.sh --list gbinder` (trixie-backports may be needed).")
        return FAIL, "missing: " + ", ".join(m for m, _ in out), hint
    return PASS, "dbus, gi, gbinder importable", None


def check_optional_tools(h):
    notes = []
    if not h.which("pactl"):
        notes.append("pactl missing (`androix audio` needs pulseaudio-utils)")
    if not h.which("sudo"):
        notes.append("sudo missing (init/shell/logcat need root)")
    if notes:
        return INFO, "; ".join(notes), None
    return PASS, "pactl, sudo present", None


def check_conflict(h):
    found = [p for p in ("/usr/bin/waydroid", "/usr/lib/waydroid") if h.exists(p)]
    found += [d + "/waydroid-container.service" for d in SYSTEM_UNIT_DIRS if h.exists(d + "/waydroid-container.service")]
    if found:
        return FAIL, "stock Waydroid is installed ({})".format(", ".join(found)), \
            "It uses the same D-Bus name, /var/lib/waydroid and LXC container name. Remove it first (apt remove waydroid)."
    return PASS, "no stock Waydroid installation found", None


def check_system_bus(h):
    if h.exists("/run/dbus/system_bus_socket") or h.exists("/var/run/dbus/system_bus_socket"):
        return PASS, "system D-Bus socket present", None
    return FAIL, "no system D-Bus socket", "systemctl start dbus"


def check_dbus_files(h):
    missing = []
    if not h.exists("/usr/share/dbus-1/system.d/id.waydro.Container.conf") and \
            not h.exists("/etc/dbus-1/system.d/id.waydro.Container.conf"):
        missing.append("system.d/id.waydro.Container.conf")
    if missing:
        return FAIL, "D-Bus policy missing: " + ", ".join(missing), \
            "Run `sudo make install`; without the policy the container service cannot own its bus name."
    notes = []
    if not h.exists("/usr/share/dbus-1/system-services/id.waydro.Container.service"):
        notes.append("D-Bus activation file missing (the service must then be started with systemctl)")
    if not h.exists("/usr/share/polkit-1/actions/id.waydro.Container.policy"):
        notes.append("polkit action missing (only `androix init --client` needs it)")
    if notes:
        return WARN, "; ".join(notes), None
    return PASS, "D-Bus policy, activation file and polkit action installed", None


def _unit_installed(h, dirs, unit):
    return any(h.exists(d + "/" + unit) for d in dirs)


def check_container_unit(h):
    if not _unit_installed(h, SYSTEM_UNIT_DIRS, CONTAINER_UNIT):
        return WARN, CONTAINER_UNIT + " is not installed", "Run `sudo make install` (or install the .deb, Phase 11)."
    rc, out = h.run(["systemctl", "is-active", CONTAINER_UNIT])
    state = out or ("unknown" if rc is None else "inactive")
    return INFO if state != "failed" else WARN, "{}: {}".format(CONTAINER_UNIT, state) + (
        " (D-Bus activation starts it on demand)" if state == "inactive" else ""), \
        ("journalctl -u " + CONTAINER_UNIT) if state == "failed" else None


def check_user_unit(h):
    if _unit_installed(h, USER_UNIT_DIRS, USER_UNIT):
        return PASS, USER_UNIT + " installed (autostart: systemctl --user enable --now " + USER_UNIT + ")", None
    return INFO, USER_UNIT + " not installed (optional; `androix start` does not need it)", None


def check_user_session(h):
    rt = h.env("XDG_RUNTIME_DIR")
    if not rt or not h.isdir(rt):
        fallback = "/run/user/{}".format(h.uid())
        if h.isdir(fallback):
            return WARN, "XDG_RUNTIME_DIR is not set (found {}; `androix start` will use it)".format(fallback), None
        return FAIL, "XDG_RUNTIME_DIR is not set and no /run/user/<uid> exists", \
            "Log in with a normal user session. Do not run the session part with sudo."
    bus = h.env("DBUS_SESSION_BUS_ADDRESS")
    if bus or h.exists(rt + "/bus"):
        return PASS, "user runtime dir and session D-Bus found", None
    return FAIL, "no user D-Bus session bus (DBUS_SESSION_BUS_ADDRESS unset, {}/bus missing)".format(rt), \
        "Log in through a normal desktop/ssh session that starts the user manager (systemd --user)."


def _read_cfg(h):
    text = h.read("/var/lib/waydroid/waydroid.cfg")
    if text is None:
        return None
    cp = configparser.ConfigParser()
    try:
        cp.read_string(text)
    except configparser.Error:
        return {}
    return dict(cp["waydroid"]) if "waydroid" in cp else {}


def check_initialized(h):
    cfg = _read_cfg(h)
    if cfg is None:
        if h.exists("/var/lib/waydroid") and not os.access("/var/lib/waydroid", os.R_OK | os.X_OK):
            return INFO, "/var/lib/waydroid is not readable for this user; run `sudo androix doctor` for this check", None
        return FAIL, "not initialized (/var/lib/waydroid/waydroid.cfg missing)", "sudo androix init"
    images = cfg.get("images_path") or "/var/lib/waydroid/images"
    missing = [n for n in ("system.img", "vendor.img") if not h.exists(images + "/" + n)]
    if missing:
        return FAIL, "images missing in {}: {}".format(images, ", ".join(missing)), "sudo androix init -f"
    return PASS, "initialized; images in {} (vendor type {})".format(images, cfg.get("vendor_type", "?")), None


def check_disk(h):
    free = h.disk_free("/var/lib")
    if free is None:
        return INFO, "free space not available", None
    gib = free / 2**30
    if gib < 2:
        return WARN, "only {:.1f} GiB free on /var/lib".format(gib), "Images plus Android user data need several GiB."
    return INFO, "{:.1f} GiB free on /var/lib".format(gib), None


BRIDGE_PATHS = ("/usr/lib/androix/bin/androix-bridge",
                os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "build", "bridge",
                             "androix-bridge"))


def check_x11_bridge(h):
    path = h.env("ANDROIX_BRIDGE")
    if path and not h.exists(path):
        return WARN, "ANDROIX_BRIDGE points to {}, which does not exist".format(path), None
    path = path or next((p for p in BRIDGE_PATHS if h.exists(p)), None)
    if not path:
        return WARN, "androix-bridge (X11 display backend) is not installed: `androix start` cannot open a window " \
            "(`androix start --headless` still works)", \
            "scripts/install-deps-debian13.sh --build --bridge-dev && make bridge && sudo make install"
    if not h.env("DISPLAY"):
        return INFO, "androix-bridge installed ({}); no DISPLAY in this shell, so the X display was not probed".format(path), None
    rc, out = h.run([path, "--probe"])
    try:
        info = json.loads(out) if rc == 0 else None
    except ValueError:
        info = None
    if not info:
        return WARN, "androix-bridge is installed but the X display is not usable (run: androix-bridge --probe)", \
            "Check DISPLAY and XAUTHORITY; use a local X11 session (GNOME on Xorg) or XWayland."
    shm = info.get("mit_shm", {})
    detail = "X display {}: {}x{}, DPI {:g}, {:g} Hz".format(info.get("display"), info.get("screen_width"),
                                                          info.get("screen_height"), info.get("dpi", 0),
                                                          info.get("refresh_hz", 0))
    if shm.get("fd_passing_version"):
        return PASS, detail + ", zero-copy MIT-SHM available", None
    return WARN, detail + ", but MIT-SHM fd passing is unavailable: frames will use slow PutImage", \
        "Normal on a remote X connection (ssh -X); on a local session check that the X server supports MIT-SHM."


def check_gpu(h):
    nodes = h.glob("/dev/dri/renderD*")
    if nodes:
        return INFO, "render node: " + ", ".join(nodes) + \
            " (frames reach the X11 window through wl_shm; see `androix display status`)", None
    return WARN, "no /dev/dri/renderD* node: Android will use software rendering", None


def check_audio(h):
    rt = h.env("XDG_RUNTIME_DIR")
    pulse = h.env("PULSE_RUNTIME_PATH") or (rt + "/pulse" if rt else None)
    if pulse and h.exists(pulse + "/native"):
        return PASS, "PulseAudio/PipeWire-pulse socket present", None
    return WARN, "no PulseAudio socket ({}/native)".format(pulse or "<none>"), \
        ("Headless start tolerates this. A normal start would fail at the container's socket bind mount "
         "(engine mount entry is not optional) [Untested].")


CHECKS = [
    ("os", "system", "Operating system", check_os),
    ("arch", "system", "CPU architecture", check_arch),
    ("kernel", "system", "Kernel", check_kernel),
    ("session-type", "system", "Desktop session", check_session_type),
    ("cgroup", "system", "cgroups", check_cgroup),
    ("binder", "kernel", "Binder (binderfs / binder_linux)", check_binder),
    ("ashmem", "kernel", "ashmem", check_ashmem),
    ("overlayfs", "kernel", "overlayfs", check_overlayfs),
    ("loop", "kernel", "loop devices", check_loop),
    ("lxc", "dependencies", "LXC", check_lxc),
    ("net-tools", "dependencies", "Network tools", check_net_tools),
    ("modprobe", "dependencies", "kmod", check_modprobe),
    ("python-modules", "dependencies", "Python modules", check_python_modules),
    ("optional-tools", "dependencies", "Optional tools", check_optional_tools),
    ("conflict", "services", "Stock Waydroid", check_conflict),
    ("system-bus", "services", "System D-Bus", check_system_bus),
    ("dbus-files", "services", "D-Bus / polkit files", check_dbus_files),
    ("container-unit", "services", "Container service", check_container_unit),
    ("user-unit", "services", "Session service (user)", check_user_unit),
    ("user-session", "permissions", "User session", check_user_session),
    ("initialized", "androix", "Initialization", check_initialized),
    ("disk", "androix", "Disk space", check_disk),
    ("x11-bridge", "androix", "X11 display backend", check_x11_bridge),
    ("gpu", "androix", "GPU render node", check_gpu),
    ("audio", "androix", "Audio socket", check_audio),
]


def run_checks(host=None):
    host = host or Host()
    results = []
    for cid, group, title, fn in CHECKS:
        try:
            level, summary, hint = fn(host)
        except Exception as e:  # a broken check must not hide the others
            level, summary, hint = WARN, "check crashed: {}".format(e), None
        results.append({"id": cid, "group": group, "title": title,
                        "level": level, "summary": summary, "hint": hint})
    return results


def summarize(results):
    return {lvl.lower(): sum(1 for r in results if r["level"] == lvl) for lvl in (PASS, INFO, WARN, FAIL)}


def render_text(results, color=False):
    marks = {PASS: " OK ", INFO: "INFO", WARN: "WARN", FAIL: "FAIL"}
    colors = {PASS: "32", INFO: "36", WARN: "33", FAIL: "31"}
    lines = []
    group = None
    for r in results:
        if r["group"] != group:
            group = r["group"]
            lines.append("")
            lines.append(group.upper())
        mark = "[{}]".format(marks[r["level"]])
        if color:
            mark = "\033[{}m{}\033[0m".format(colors[r["level"]], mark)
        lines.append("  {} {}: {}".format(mark, r["title"], r["summary"]))
        if r["hint"] and r["level"] in (WARN, FAIL):
            for hl in r["hint"].splitlines():
                lines.append("         -> " + hl)
    s = summarize(results)
    lines.append("")
    if s["fail"]:
        lines.append("Result: {} problem(s) will stop `androix start`, {} warning(s).".format(s["fail"], s["warn"]))
    elif s["warn"]:
        lines.append("Result: no blocking problem, {} warning(s).".format(s["warn"]))
    else:
        lines.append("Result: all checks passed.")
    lines.append("Checks only inspect the host; they cannot prove that Android boots (that is `androix start`).")
    return "\n".join(lines).lstrip("\n")


def add_arguments(parser):
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    return parser


def run(args, host=None, out=None):
    out = out or sys.stdout
    results = run_checks(host)
    if getattr(args, "json", False):
        json.dump({"results": results, "summary": summarize(results)}, out, indent=2)
        out.write("\n")
    else:
        out.write(render_text(results, color=out.isatty() if hasattr(out, "isatty") else False) + "\n")
    return 1 if any(r["level"] == FAIL for r in results) else 0


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(prog="androix doctor",
                                     description="check kernel, dependencies, services and permissions")
    add_arguments(parser)
    return run(parser.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
