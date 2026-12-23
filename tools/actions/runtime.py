# AndroiX (Phase 3): user-facing runtime lifecycle.
# SPDX-License-Identifier: GPL-3.0-or-later
#
# start / stop / restart / status are thin wrappers around the unchanged Waydroid engine:
#
#   androix start  ->  androix-bridge (X11 window, Phase 4; skipped with --headless)
#                      ->  `androix session start` (detached)  ->  id.waydro.Container.Start (root service)
#                      ->  LXC + binder + overlay mounts + network, all done by the engine
#                      ->  the session asks Android for its full UI once it has booted (ANDROIX_SHOW_FULL_UI,
#                          the same thing `show-full-ui` does)
#   androix stop   ->  id.waydro.SessionManager.Stop       ->  id.waydro.Container.Stop
#
# Nothing here talks to LXC, binder or the images directly.
import json
import logging
import os
import subprocess
import sys
import time
import types
from contextlib import suppress

import dbus

import tools.config
import tools.helpers.ipc
import tools.helpers.net
import tools.helpers.profiles
from tools.helpers import audio, uimode

CONTAINER_BUS_NAME = "id.waydro.Container"
SESSION_BUS_NAME = "id.waydro.Session"

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_TIMEOUT = 2        # still starting/stopping when the wait ran out
EXIT_NOT_RUNNING = 3    # `status` convention (same as systemctl status)

DEFAULT_START_TIMEOUT = 300
DEFAULT_STOP_TIMEOUT = 90


# --------------------------------------------------------------------------------------
# paths / environment
# --------------------------------------------------------------------------------------
def state_dir():
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "androix")


def session_log_path():
    return os.path.join(state_dir(), "session.log")


def runtime_file_path():
    return os.path.join(state_dir(), "runtime.json")


def user_env(env=None, run_root="/run/user"):
    """Environment for the session process.

    Over ssh (or from cron) XDG_RUNTIME_DIR and DBUS_SESSION_BUS_ADDRESS are often unset
    although the user's systemd manager has a bus; fill them in when the files exist.
    """
    env = dict(os.environ if env is None else env)
    runtime_dir = env.get("XDG_RUNTIME_DIR")
    if not runtime_dir:
        candidate = os.path.join(run_root, str(os.getuid()))
        if os.path.isdir(candidate):
            runtime_dir = env["XDG_RUNTIME_DIR"] = candidate
    if runtime_dir and not env.get("DBUS_SESSION_BUS_ADDRESS"):
        bus = os.path.join(runtime_dir, "bus")
        if os.path.exists(bus):
            env["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=" + bus
    return env


def find_display_socket(env):
    """Same lookup the engine does in session_manager.start() for a non-headless session."""
    display = env.get("WAYLAND_DISPLAY") or "wayland-0"
    if os.path.isabs(display):
        return display if os.path.exists(display) else None
    runtime_dir = env.get("XDG_RUNTIME_DIR")
    if not runtime_dir:
        return None
    path = os.path.join(runtime_dir, display)
    return path if os.path.exists(path) else None


def tail_file(path, lines=15):
    try:
        with open(path, "r", errors="replace") as f:
            return f.read().splitlines()[-lines:]
    except OSError:
        return []


def read_runtime_file():
    try:
        with open(runtime_file_path()) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_runtime_file(**data):
    os.makedirs(state_dir(), exist_ok=True)
    tmp = runtime_file_path() + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, runtime_file_path())


# --------------------------------------------------------------------------------------
# D-Bus access (small functions so that tests can replace them)
# --------------------------------------------------------------------------------------
def _has_owner(bus_factory, name):
    try:
        return bool(bus_factory().name_has_owner(name))
    except dbus.DBusException:
        return False


def system_bus_has(name):
    return _has_owner(dbus.SystemBus, name)


def session_bus_has(name):
    return _has_owner(dbus.SessionBus, name)


def session_state():
    """SessionManager.GetState() as a plain dict, or None when no session is running."""
    if not session_bus_has(SESSION_BUS_NAME):
        return None
    try:
        return {str(k): str(v) for k, v in tools.helpers.ipc.DBusSessionService().GetState().items()}
    except dbus.DBusException as e:
        if e.get_dbus_name() == "org.freedesktop.DBus.Error.UnknownMethod":
            # session of an engine without GetState(): up, but no details
            return {"pid": "?", "headless": "unknown", "android_ready": "unknown"}
        return None


def container_session():
    """Container.GetSession() as a plain dict ({} = no session), or None when the root
    service is not running. Never starts the service (D-Bus activation) as a side effect."""
    if not system_bus_has(CONTAINER_BUS_NAME):
        return None
    try:
        return {str(k): str(v) for k, v in tools.helpers.ipc.DBusContainerService().GetSession().items()}
    except dbus.DBusException as e:
        logging.debug("GetSession failed: %s", e)
        return None


def request_session_stop(timeout):
    tools.helpers.ipc.DBusSessionService().Stop(timeout=timeout)


def request_container_stop():
    tools.helpers.ipc.DBusContainerService().Stop(False, timeout=60)


# --------------------------------------------------------------------------------------
# start
# --------------------------------------------------------------------------------------
def spawn_session(headless, env, verbose=False):
    """Run `androix session start` detached, logging to ~/.local/state/androix/session.log."""
    os.makedirs(state_dir(), exist_ok=True)
    log_path = session_log_path()
    with suppress(OSError):
        if os.path.getsize(log_path) > 5 * 1024 * 1024:
            os.replace(log_path, log_path + ".1")
    cmd = [sys.executable, os.path.join(tools.config.tools_src, "waydroid.py")]
    if verbose:
        cmd.append("-v")
    cmd += ["session", "start"]
    if headless:
        cmd.append("--headless")
    log = open(log_path, "ab")
    try:
        log.write(("\n=== androix start {} ===\n".format(time.strftime("%Y-%m-%d %H:%M:%S"))).encode())
        log.flush()
        return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                env=env, start_new_session=True, close_fds=True)
    finally:
        log.close()


def wait_ready(timeout, proc=None, out=print, now=time.monotonic, sleep=time.sleep, interval=1.0):
    """Wait for: session on the bus -> container RUNNING -> Android user unlocked.

    Returns EXIT_OK, EXIT_FAIL (session process died) or EXIT_TIMEOUT.
    """
    deadline = now() + timeout
    seen_session = seen_container = False
    while True:
        st = session_state()
        if st is not None:
            if not seen_session:
                seen_session = True
                out("  session ......... up (pid {})".format(st.get("pid", "?")))
            cs = container_session() or {}
            if cs.get("state") in ("RUNNING", "FROZEN") and not seen_container:
                seen_container = True
                out("  container ....... {}".format(cs["state"]))
            if st.get("android_ready") == "true":
                out("  android ......... booted (user unlocked)")
                return EXIT_OK
        else:
            died = proc is not None and proc.poll() is not None
            if died or seen_session:
                code = proc.returncode if died else "?"
                out("The AndroiX session ended before Android was ready (exit code {}).".format(code))
                for line in tail_file(session_log_path()):
                    out("  | " + line)
                out("Full log: {}   (engine/container log: androix log)".format(session_log_path()))
                return EXIT_FAIL
        if now() >= deadline:
            out("Still not ready after {} s. The session keeps running in the background "
                "(first boot of an image can take several minutes).".format(timeout))
            out("Check: androix status    Logs: androix log --session | androix log")
            return EXIT_TIMEOUT
        sleep(interval)


def start(args):
    from tools.actions import display

    headless = bool(getattr(args, "headless", False))
    no_bridge = bool(getattr(args, "no_bridge", False))
    timeout = getattr(args, "wait_timeout", DEFAULT_START_TIMEOUT)
    env = user_env()

    st = session_state()
    if st is not None:
        mode = "headless" if st.get("headless") == "true" else "with display"
        print("AndroiX session is already running ({}).".format(mode))
        if st.get("headless") != "true" and display.running_bridge_pid():
            with suppress(OSError, display.DisplayError):
                display.show_window()
                print("The AndroiX window was brought back.")
        if getattr(args, "no_wait", False):
            return EXIT_OK
        return wait_ready(timeout)

    if "XDG_RUNTIME_DIR" not in env:
        raise RuntimeError("XDG_RUNTIME_DIR is not set and /run/user/{} does not exist; "
                           "log in with a normal user session (do not use sudo).".format(os.getuid()))
    if not env.get("DBUS_SESSION_BUS_ADDRESS"):
        raise RuntimeError("no D-Bus session bus found (DBUS_SESSION_BUS_ADDRESS unset and "
                           "$XDG_RUNTIME_DIR/bus missing). Log in with a normal user session.")

    bridge_pid = None
    bridge_started = False
    density = None
    mode = None
    if not headless:
        if no_bridge:
            if find_display_socket(env) is None:
                raise RuntimeError("--no-bridge needs an existing Wayland socket in $WAYLAND_DISPLAY (found none). "
                                   "This is only for testing; normally AndroiX starts its own X11 bridge.")
        else:
            try:
                opts = display.options_from_args(args)
                info = display.probe(env)
                bridge_pid, bridge_started = display.start_bridge(env, opts)
            except display.DisplayError as e:
                raise RuntimeError(str(e))
            density = display.effective_density(opts, info, env)
            mode = opts["mode"]
            if getattr(args, "mode", None):
                with suppress(OSError):
                    uimode.save_mode(mode)       # an explicit --mode is the user's new choice
            env["ANDROIX_MODE"] = mode           # the session hands it to Android (persist.waydroid.multi_windows)
            env["WAYLAND_DISPLAY"] = display.SOCKET_NAME
            env["ANDROIX_LCD_DENSITY"] = str(density)
            print("  display ......... X11 window via androix-bridge (pid {}, DPI {:g}, Android density {}, {})".format(
                bridge_pid, info.get("dpi", 0), density,
                "zero-copy MIT-SHM" if info.get("mit_shm", {}).get("fd_passing_version") else "PutImage"))
            print("  window mode ..... {}".format(uimode.MODE_TEXT[mode]))

    if not headless and mode != "multi" and not getattr(args, "no_full_ui", False):
        # the session asks Android for its full UI once it has booted -- only in desktop mode: in
        # multi-window mode every app opens in its own window (androix app launch <package>)
        env["ANDROIX_SHOW_FULL_UI"] = "1"

    print("Starting AndroiX ({})...".format("headless" if headless else "with display"))
    try:
        proc = spawn_session(headless, env, verbose=bool(getattr(args, "verbose", False)))
    except Exception:
        if bridge_started:
            display.stop_bridge()
        raise
    state = dict(headless=headless, pid=proc.pid, started_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"))
    # Phase 7: the container gets this very socket (a bind mount); `androix audio` notices if it is replaced
    identity = audio.socket_identity(audio.socket_path(env))
    if identity:
        state["pulse_socket"] = identity
    if bridge_pid:
        state.update(bridge_pid=bridge_pid, bridge_socket=display.SOCKET_NAME)
    write_runtime_file(**state)

    if getattr(args, "no_wait", False):
        print("Session process started (pid {}); not waiting. See: androix status".format(proc.pid))
        return EXIT_OK
    try:
        rc = wait_ready(timeout, proc)
    except KeyboardInterrupt:
        print("\nInterrupted. The session keeps running in the background (androix status / androix stop).")
        return EXIT_TIMEOUT
    if rc == EXIT_FAIL and bridge_started:
        display.stop_bridge()
        print("The X11 window was closed again.")
    if rc == EXIT_OK:
        print("AndroiX is running. Stop it with: androix stop")
        if mode == "multi":
            print("Multi-window mode: open an app with 'androix app launch <package>' "
                  "(e.g. com.android.settings); every app gets its own window. See: androix windows")
    return rc


# --------------------------------------------------------------------------------------
# stop / restart
# --------------------------------------------------------------------------------------
def _fully_stopped():
    if session_bus_has(SESSION_BUS_NAME):
        return False
    cs = container_session()
    return cs is None or not cs or cs.get("state") == "STOPPED"


def _close_bridge():
    from tools.actions import display
    return display.stop_bridge()


def stop(args, out=print, now=time.monotonic, sleep=time.sleep):
    timeout = getattr(args, "wait_timeout", DEFAULT_STOP_TIMEOUT)
    has_session = session_bus_has(SESSION_BUS_NAME)
    cs = container_session()
    if not has_session and (cs is None or not cs or cs.get("state") == "STOPPED"):
        if _close_bridge():
            out("Closed a leftover X11 window.")
        else:
            out("AndroiX is not running.")
        return EXIT_OK

    out("Stopping AndroiX...")
    try:
        if has_session:
            request_session_stop(timeout)
        else:
            out("  no session, but the container is {}; stopping it".format(cs.get("state")))
            request_container_stop()
    except dbus.DBusException as e:
        # A slow stop can outlive the D-Bus call timeout; what counts is the state afterwards.
        logging.debug("stop request returned: %s", e)

    deadline = now() + timeout
    while not _fully_stopped():
        if now() >= deadline:
            out("AndroiX did not stop within {} s. Check: androix status, androix log".format(timeout))
            return EXIT_TIMEOUT
        sleep(0.5)
    if _close_bridge():
        out("  X11 window closed")
    out("AndroiX stopped.")
    return EXIT_OK


def restart(args):
    headless = bool(getattr(args, "headless", False))
    st = session_state()
    if st is not None and st.get("headless") in ("true", "false"):
        headless = headless or st["headless"] == "true"
    elif st is None:
        headless = headless or bool(read_runtime_file().get("headless"))
    was_running = st is not None or not _fully_stopped()
    if not was_running:
        print("AndroiX was not running; starting it.")
    else:
        rc = stop(types.SimpleNamespace(wait_timeout=DEFAULT_STOP_TIMEOUT))
        if rc != EXIT_OK:
            return rc
    args.headless = headless
    return start(args)


# --------------------------------------------------------------------------------------
# status
# --------------------------------------------------------------------------------------
def collect_status(args):
    info = {
        "service": "active" if system_bus_has(CONTAINER_BUS_NAME) else "inactive",
        "session": "STOPPED",
        "container": "UNKNOWN",
        "android": "-",
        "display": "-",
        "vendor_type": None,
        "profile": None,
        "ip_address": None,
        "session_user": None,
        "session_pid": None,
        "bridge_pid": None,
    }
    with suppress(Exception):
        info["vendor_type"] = tools.config.load(args)["waydroid"]["vendor_type"]

    with suppress(Exception):
        info["profile"] = tools.helpers.profiles.apply()

    st = session_state()
    cs = container_session()
    if cs is not None:
        info["container"] = cs.get("state") or "STOPPED"
        if cs.get("user_name"):
            info["session_user"] = "{}({})".format(cs.get("user_name"), cs.get("user_id"))
    if st is not None:
        info["session"] = "RUNNING"
        info["session_pid"] = st.get("pid")
        if st.get("headless") == "true":
            info["display"] = "headless (no display attached)"
        elif st.get("headless") == "false":
            info["display"] = (cs or {}).get("wayland_display") or "display"
        info["android"] = "booted" if st.get("android_ready") == "true" else "booting"
        if info["container"] == "UNKNOWN":
            info["container"] = "UNKNOWN (root service not reachable)"
    from tools.actions import display
    bpid = display.running_bridge_pid()
    info["bridge_pid"] = bpid
    if bpid and st is not None and st.get("headless") == "false":
        info["display"] = "X11 window (androix-bridge pid {})".format(bpid)
    if info["container"] in ("RUNNING", "FROZEN"):
        with suppress(Exception):
            info["ip_address"] = tools.helpers.net.get_device_ip_address()
    return info


def print_status(args):
    info = collect_status(args)
    if getattr(args, "json", False):
        print(json.dumps(info, indent=2, sort_keys=True))
    else:
        rows = [
            ("Container service", info["service"]),
            ("Session", info["session"]),
            ("Container", info["container"]),
            ("Android", info["android"]),
            ("Display", info["display"]),
            ("Vendor type", info["vendor_type"]),
            ("Profile", info["profile"]),
            ("IP address", info["ip_address"] or ("UNKNOWN" if info["container"] == "RUNNING" else None)),
            ("Session user", info["session_user"]),
            ("Session pid", info["session_pid"]),
        ]
        for key, value in rows:
            if value is not None:
                print("{}:\t{}".format(key, value))
    return EXIT_OK if info["session"] == "RUNNING" else EXIT_NOT_RUNNING
