# AndroiX (Phase 6): `androix input`.
# SPDX-License-Identifier: GPL-3.0-or-later
#
#   androix input                          show the settings and the hotkeys
#   androix input set KEY VALUE            keyboard auto|raw, pointer mouse|touch, right-click secondary|back, paste ...
#   androix input hotkey ACTION COMBO      e.g. back ctrl+b, or `none` to disable
#   androix input reset                    back to the defaults
#   androix input key back|home|recents|menu
#   androix input type "text"              type text (Bangla too) into the focused Android app
import os
import socket
import subprocess

from tools.actions import display, runtime
from tools.helpers import inputcfg

KEYS = ("back", "home", "recents", "menu")
TEXT_MAX = 4096


def control_path(environ=None):
    environ = os.environ if environ is None else environ
    return os.path.join(environ.get("XDG_RUNTIME_DIR", ""), display.SOCKET_NAME + ".ctl")


def send_control(message, environ=None):
    """One datagram to the running bridge. False if there is none listening."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        s.settimeout(2)
        s.sendto(message.encode("utf-8"), control_path(environ))
        return True
    except (OSError, UnicodeError):
        return False
    finally:
        s.close()


def bridge_accepts_hotkey(action, combo, environ=None, run=subprocess.run):
    """The bridge knows the key names; ask it, so that a typo cannot stop the next start."""
    bridge = display.find_binary(display.BRIDGE_NAME, dict(os.environ if environ is None else environ))
    if not bridge:
        return True
    try:
        r = run([bridge, "--hotkey", "{}={}".format(action, combo), "--version"], capture_output=True, text=True,
                timeout=10)
    except (OSError, subprocess.SubprocessError):
        return True
    return r.returncode == 0


def _show(cfg, out):
    for key in inputcfg.DEFAULTS:
        out("{:<12} {}   ({})".format(key + ":", cfg[key], " | ".join(inputcfg.CHOICES[key])))
    out("hotkeys:")
    for action, default in inputcfg.HOTKEYS.items():
        out("  {:<16} {}".format(action, cfg["hotkeys"].get(action, default)))


def input_command(args, out=print, send=send_control, accepts=bridge_accepts_hotkey):
    op = getattr(args, "input_action", None) or "status"
    values = list(getattr(args, "values", None) or [])
    need = {"status": 0, "set": 2, "hotkey": 2, "reset": 0, "key": 1, "type": 1}
    if len(values) != need[op]:
        out("Error: 'androix input {}' takes {} value(s). See: androix input --help".format(op, need[op]))
        return runtime.EXIT_FAIL

    if op in ("key", "type"):
        text = values[0]
        if op == "key" and text not in KEYS:
            out("Error: unknown key '{}' (choose from {})".format(text, ", ".join(KEYS)))
            return runtime.EXIT_FAIL
        try:
            size = len(text.encode("utf-8"))
        except UnicodeError:
            size = 0
        if not 0 < size <= TEXT_MAX:
            out("Error: the text must be valid UTF-8 of 1..{} bytes".format(TEXT_MAX))
            return runtime.EXIT_FAIL
        if not display.running_bridge_pid() or not send("{} {}".format(op, text)):
            out("The AndroiX display is not running (androix start).")
            return runtime.EXIT_NOT_RUNNING
        return runtime.EXIT_OK

    cfg = inputcfg.load()
    if op == "status":
        _show(cfg, out)
        stats = (display.read_stats() or {}).get("input") if display.running_bridge_pid() else None
        if stats:
            out("running:     host input method {}, pointer {}".format(
                "connected" if stats.get("ime") else "not connected",
                "captured" if stats.get("captured") else "free"))
        return runtime.EXIT_OK

    messages = []
    try:
        if op == "set":
            key, value = values
            inputcfg.check(key, value)
            cfg[key] = value
            messages = ["set {} {}".format(key, value)]
        elif op == "hotkey":
            action, combo = values
            inputcfg.check_hotkey(action, combo)
            if not accepts(action, combo):
                raise inputcfg.InputError("unknown key name in '{}'".format(combo))
            cfg["hotkeys"][action] = combo
            messages = ["set hotkey {}={}".format(action, combo)]
        else:
            cfg = dict(inputcfg.DEFAULTS, hotkeys={})
            messages = ["set {} {}".format(k, v) for k, v in inputcfg.DEFAULTS.items()]
            messages += ["set hotkey {}={}".format(a, c) for a, c in inputcfg.HOTKEYS.items()]
        inputcfg.save(cfg)
    except (inputcfg.InputError, OSError) as e:
        out("Error: {}".format(e))
        return runtime.EXIT_FAIL
    live = bool(display.running_bridge_pid()) and all([send(m) for m in messages])
    out("Saved{}.".format(" and applied to the running display" if live else "; applies with the next androix start"))
    return runtime.EXIT_OK
