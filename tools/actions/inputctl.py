# AndroiX (Phase 6): `androix input`.
# SPDX-License-Identifier: GPL-3.0-or-later
#
#   androix input                          show the settings and the hotkeys
#   androix input set KEY VALUE            keyboard auto|raw, pointer mouse|touch, right-click secondary|back, paste ...
#   androix input set hardware-keyboard on|off   off: no PC keyboard in Android (games show touch controls)
#   androix input hotkey ACTION COMBO      e.g. back ctrl+b, or `none` to disable
#   androix input reset                    back to the defaults
#   androix input key back|home|recents|menu
#   androix input game on|off|toggle       keyboard -> touch for games (also ctrl+alt+g)
#   androix input game [show]              the key map
#   androix input game joystick X Y R      WASD / arrow stick: centre and radius, percent of the window
#   androix input game map KEY X Y         KEY taps at X,Y (percent); `unmap KEY` removes it
#   androix input game mouse touch|pointer touch: the mouse drags the camera and clicks are touches
#   androix input game look X Y            where the camera drag starts
#   androix input game sensitivity N       camera speed, 10..500 percent
#   androix input game speed N             mouse speed for apps that lock the pointer, 10..500 percent
#   androix input game reset
#   androix input type "text"              type text (Bangla too) into the focused Android app
import os
import socket
import subprocess

from tools.actions import display, runtime
from tools.helpers import gameprofiles, inputcfg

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
    for key, default in inputcfg.SYSTEM_DEFAULTS.items():
        out("{}: {}   ({})".format(key, cfg.get(key, default), " | ".join(inputcfg.SYSTEM_CHOICES[key])))
    out("hotkeys:")
    for action, default in inputcfg.HOTKEYS.items():
        out("  {:<16} {}".format(action, cfg["hotkeys"].get(action, default)))


def _show_game(cfg, out):
    game = cfg.get("game") or {}
    keys = dict(inputcfg.GAME_DEFAULT_KEYS, **game.get("keys", {}))
    for direction, default in inputcfg.GAME_MOVE.items():
        out("stick {:<6} {}".format(direction, " ".join(game.get("move", {}).get(direction, default)) or "-"))
    out("joystick (WASD, arrows): x {} y {} radius {}".format(*game.get("joystick", inputcfg.GAME_JOYSTICK)))
    out("camera: start x {} y {}".format(*game.get("look", inputcfg.GAME_LOOK)))
    out("mouse {}, sensitivity {}, pointer speed {}".format(
        game.get("mouse", "touch"), game.get("sensitivity", 100), game.get("pointer-speed", 100)))
    for name, pos in keys.items():
        if pos is not None:
            out("  {:<10} x {} y {}".format(name, *pos))


PROFILE_USAGE = ("Usage: androix input game profile list | save NAME [PACKAGE] | use NAME | rename OLD NEW | "
                 "delete NAME | export NAME FILE | import FILE [NAME]")


def _profile_command(values, out, send):
    op, rest = (values[0], values[1:]) if values else ("list", [])
    need = {"list": (0,), "save": (1, 2), "use": (1,), "rename": (2,), "delete": (1,), "export": (2,),
            "import": (1, 2)}
    if len(rest) not in need.get(op, ()):
        out(PROFILE_USAGE)
        return runtime.EXIT_FAIL
    try:
        if op == "list":
            active = inputcfg.load()["game"].get("profile")
            for name in gameprofiles.names():
                try:
                    package = gameprofiles.read(name)["package"]
                except inputcfg.InputError:
                    package = "(broken file)"
                out("{} {}  {}".format("*" if name == active else " ", name, package))
        elif op == "save":
            package = rest[1] if len(rest) > 1 else ""
            if not package and rest[0] in gameprofiles.names():
                package = gameprofiles.read(rest[0])["package"]
            gameprofiles.write(rest[0], inputcfg.load()["game"], package)
            gameprofiles.apply(inputcfg.load()["game"], rest[0])
            out("Saved profile '{}'.".format(rest[0]))
        elif op == "use":
            return _applied(gameprofiles.apply(gameprofiles.read(rest[0])["game"], rest[0]), out, send)
        elif op == "rename":
            gameprofiles.rename(*rest)
        elif op == "delete":
            gameprofiles.delete(rest[0])
        elif op == "export":
            gameprofiles.export(*rest)
        else:
            out("Imported as '{}'.".format(gameprofiles.import_file(*rest)))
    except (inputcfg.InputError, OSError) as e:
        out("Error: {}".format(e))
        return runtime.EXIT_FAIL
    return runtime.EXIT_OK


def _game_command(values, out, send):
    op, rest = (values[0], values[1:]) if values else ("show", [])
    if op == "profile":
        return _profile_command(rest, out, send)
    if op == "move":                        # move up|left|down|right [KEY [KEY]]
        cfg = inputcfg.load()
        try:
            if not rest:
                raise inputcfg.InputError("usage: androix input game move up|left|down|right [KEY [KEY]]")
            names = inputcfg.check_move(rest[0], rest[1:])
            cfg["game"].setdefault("move", {})[rest[0]] = names
            cfg["game"].pop("profile", None)       # changed by hand: no longer that profile
            inputcfg.save(cfg)
        except (inputcfg.InputError, OSError) as e:
            out("Error: {}".format(e))
            return runtime.EXIT_FAIL
        return _applied(["set game-move {}={}".format(rest[0], ",".join(names) or "none")], out, send)
    need = {"on": 0, "off": 0, "toggle": 0, "show": 0, "reset": 0, "joystick": 3, "map": 3, "unmap": 1,
            "mouse": 1, "look": 2, "sensitivity": 1, "speed": 1}
    if op not in need or len(rest) != need[op]:
        out("Usage: androix input game on|off|toggle|show|reset | joystick X Y R | map KEY X Y | unmap KEY | "
            "mouse touch|pointer | look X Y | sensitivity N | speed N")
        return runtime.EXIT_FAIL
    if op in ("on", "off", "toggle"):
        if not display.running_bridge_pid() or not send("set game " + op):
            out("The AndroiX display is not running (androix start).")
            return runtime.EXIT_NOT_RUNNING
        return runtime.EXIT_OK

    cfg = inputcfg.load()
    if op == "show":
        _show_game(cfg, out)
        return runtime.EXIT_OK
    try:
        if op == "reset":
            cfg["game"] = {}
            messages = ["set game-map default"]
        elif op == "joystick":
            nums = inputcfg.check_joystick(rest)
            cfg["game"]["joystick"] = nums
            messages = ["set game-joystick {},{},{}".format(*nums)]
        elif op == "look":
            nums = inputcfg.check_look(rest)
            cfg["game"]["look"] = nums
            messages = ["set game-look {},{}".format(*nums)]
        elif op in ("mouse", "sensitivity", "speed"):
            name = "pointer-speed" if op == "speed" else op
            value = inputcfg.check_mouse(rest[0]) if op == "mouse" else inputcfg.check_speed(rest[0])
            cfg["game"][name] = value
            messages = ["set game-{} {}".format(name, value)]
        else:
            name = rest[0].lower()
            pos = inputcfg.check_game_key(name, rest[1:] if op == "map" else None)
            cfg["game"].setdefault("keys", {})[name] = pos
            messages = ["set game-key {}={}".format(name, "none" if pos is None else "{},{}".format(*pos))]
        cfg["game"].pop("profile", None)       # changed by hand: no longer that profile
        inputcfg.save(cfg)
    except (inputcfg.InputError, OSError) as e:
        out("Error: {}".format(e))
        return runtime.EXIT_FAIL
    return _applied(messages, out, send)


def _applied(messages, out, send):
    live = bool(display.running_bridge_pid()) and all([send(m) for m in messages])
    out("Saved{}.".format(" and applied to the running display" if live else "; applies with the next androix start"))
    return runtime.EXIT_OK


def input_command(args, out=print, send=send_control, accepts=bridge_accepts_hotkey):
    op = getattr(args, "input_action", None) or "status"
    values = list(getattr(args, "values", None) or [])
    if op == "game":
        return _game_command(values, out, send)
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
            out("running:     host input method {}, pointer {}, game mode {}".format(
                "connected" if stats.get("ime") else "not connected",
                "captured" if stats.get("captured") else "free",
                "on" if stats.get("game") else "off"))
        return runtime.EXIT_OK

    messages = []
    try:
        if op == "set":
            key, value = values
            inputcfg.check(key, value)
            cfg[key] = value
            if key in inputcfg.SYSTEM_CHOICES:
                inputcfg.save(cfg)
                out("Saved. It applies after: androix stop && androix start")
                return runtime.EXIT_OK
            messages = ["set {} {}".format(key, value)]
        elif op == "hotkey":
            action, combo = values
            inputcfg.check_hotkey(action, combo)
            if not accepts(action, combo):
                raise inputcfg.InputError("unknown key name in '{}'".format(combo))
            cfg["hotkeys"][action] = combo
            messages = ["set hotkey {}={}".format(action, combo)]
        else:
            cfg = dict(inputcfg.DEFAULTS, hotkeys={}, game={})
            messages = ["set {} {}".format(k, v) for k, v in inputcfg.DEFAULTS.items()]
            messages += ["set hotkey {}={}".format(a, c) for a, c in inputcfg.HOTKEYS.items()]
            messages.append("set game-map default")
        inputcfg.save(cfg)
    except (inputcfg.InputError, OSError) as e:
        out("Error: {}".format(e))
        return runtime.EXIT_FAIL
    return _applied(messages, out, send)
