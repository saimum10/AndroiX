# AndroiX (Phase 6): input preferences -- pure helpers (~/.config/androix/input.json).
# SPDX-License-Identifier: GPL-3.0-or-later
import json
import logging
import os
import re
import tempfile

CHOICES = {
    "keyboard": ("auto", "raw"),            # auto: host input method / Bangla layouts; raw: key codes only
    "pointer": ("mouse", "touch"),          # touch: the left button is a finger
    "right-click": ("secondary", "back"),
    "paste": ("auto", "wayland", "x11"),    # how composed text reaches Android
}
# Settings of the Android container, not of the bridge: they apply when AndroiX is started again.
# hardware-keyboard off: Android sees no PC keyboard, so games show their touch controls (like a phone).
SYSTEM_CHOICES = {"hardware-keyboard": ("on", "off")}
SYSTEM_DEFAULTS = {"hardware-keyboard": "on"}
DEFAULTS = {"keyboard": "auto", "pointer": "mouse", "right-click": "secondary", "paste": "auto"}
HOTKEYS = {"back": "alt+Left", "home": "alt+Home", "recents": "alt+Up", "menu": "alt+Down",
           "fullscreen": "F11", "release-pointer": "ctrl+alt+p", "game-mode": "ctrl+alt+g"}
_COMBO = re.compile(r"^(?:none|(?:(?:ctrl|alt|shift|super)\+)*[A-Za-z0-9_]+)$", re.IGNORECASE)


class InputError(ValueError):
    pass


# Game mode (positions and radius in percent of the window). Names and defaults: bridge/src/gamemap.c
GAME_KEYS = tuple("abcdefghijklmnopqrstuvwxyz0123456789") + (
    "space", "enter", "tab", "backspace", "shift", "ctrl", "up", "down", "left", "right",
    "mouse-left", "mouse-right", "mouse-middle")
GAME_JOYSTICK = (18, 72, 14)
GAME_DEFAULT_KEYS = {"space": (88, 72), "shift": (76, 86), "ctrl": (90, 89), "enter": (93, 50),
                     "e": (77, 58), "r": (82, 42), "f": (69, 72), "q": (66, 56),
                     "mouse-left": (87, 60), "mouse-right": (94, 34), "mouse-middle": (72, 40)}
GAME_LOOK = (62, 30)
GAME_MICE = ("touch", "pointer")
GAME_SPEEDS = ("sensitivity", "pointer-speed")     # percent, 100 = one to one


def _percent(values, count):
    try:
        nums = [float(v) for v in values]
    except (TypeError, ValueError):
        raise InputError("positions are numbers from 0 to 100")
    if len(nums) != count or not all(0 <= n <= 100 for n in nums):
        raise InputError("positions are numbers from 0 to 100")
    return [int(n) if n == int(n) else round(n, 2) for n in nums]


def check_joystick(values):
    nums = _percent(values, 3)
    if nums[2] < 1:
        raise InputError("the joystick radius is at least 1")
    return nums


def check_game_key(name, values):
    """values None: the key is removed from the map."""
    if name not in GAME_KEYS:
        raise InputError("unknown key '{}' (a-z, 0-9, {})".format(name, ", ".join(GAME_KEYS[36:])))
    return None if values is None else _percent(values, 2)


def check_look(values):
    return _percent(values, 2)


def check_speed(value):
    try:
        n = float(value)
    except (TypeError, ValueError):
        n = 0.0
    if not 10 <= n <= 500:
        raise InputError("sensitivity and speed are numbers from 10 to 500")
    return int(n) if n == int(n) else round(n, 2)


def check_mouse(value):
    if value not in GAME_MICE:
        raise InputError("the game mouse is touch or pointer")
    return value


GAME_MOVE = {"up": ("w", "up"), "left": ("a", "left"), "down": ("s", "down"), "right": ("d", "right")}
LABEL_MAX = 32


def check_move(direction, names):
    """names: up to two keys that push the joystick this way; [] = none."""
    if direction not in GAME_MOVE:
        raise InputError("the direction is up, left, down or right")
    names = [n.lower() if isinstance(n, str) else n for n in names]
    if len(names) > 2 or not all(n in GAME_KEYS and not n.startswith("mouse-") for n in names):
        raise InputError("a direction takes at most two keyboard keys")
    return names


def check_label(name, text):
    if name not in GAME_KEYS or not isinstance(text, str) or len(text) > LABEL_MAX or not text.isprintable():
        raise InputError("a button name is at most {} characters".format(LABEL_MAX))
    return text


def game_settings(game):
    """(setting, value) pairs of the bridge for everything in a game map that is not the default."""
    pairs = []
    if "joystick" in game:
        pairs.append(("game-joystick", _csv(game["joystick"])))
    if "look" in game:
        pairs.append(("game-look", _csv(game["look"])))
    for name in GAME_SPEEDS + ("mouse",):
        if name in game:
            pairs.append(("game-" + name, str(game[name])))
    for direction, names in sorted(game.get("move", {}).items()):
        pairs.append(("game-move", "{}={}".format(direction, ",".join(names) or "none")))
    for name, pos in sorted(game.get("keys", {}).items()):
        pairs.append(("game-key", "{}={}".format(name, "none" if pos is None else _csv(pos))))
    return pairs


def _csv(nums):
    return ",".join(str(n) for n in nums)


def config_path(environ=None):
    environ = os.environ if environ is None else environ
    base = environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "androix", "input.json")


def check(key, value):
    choices = dict(CHOICES, **SYSTEM_CHOICES)
    if key not in choices:
        raise InputError("unknown setting '{}' (choose from {})".format(key, ", ".join(choices)))
    if value not in choices[key]:
        raise InputError("bad {} '{}' (choose from {})".format(key, value, ", ".join(choices[key])))


def check_hotkey(action, combo):
    if action not in HOTKEYS:
        raise InputError("unknown action '{}' (choose from {})".format(action, ", ".join(HOTKEYS)))
    if not isinstance(combo, str) or len(combo) > 64 or not _COMBO.match(combo) \
            or combo.lower() in ("ctrl", "alt", "shift", "super"):
        raise InputError("bad key combination '{}' (examples: alt+Left, ctrl+shift+b, F9, none)".format(combo))


def load(environ=None):
    """The saved preferences over the defaults. Broken files and values are ignored."""
    cfg = dict(DEFAULTS, hotkeys={}, game={})
    try:
        with open(config_path(environ)) as f:
            data = json.load(f)
        items = list(data.items())
    except (OSError, ValueError, AttributeError):
        return cfg
    for key, value in items:
        try:
            if key == "hotkeys":
                for action, combo in value.items():
                    check_hotkey(action, combo)
                    cfg["hotkeys"][action] = combo
            elif key == "game":
                if "joystick" in value:
                    cfg["game"]["joystick"] = check_joystick(value["joystick"])
                if "look" in value:
                    cfg["game"]["look"] = check_look(value["look"])
                for name in GAME_SPEEDS:
                    if name in value:
                        cfg["game"][name] = check_speed(value[name])
                if "mouse" in value:
                    cfg["game"]["mouse"] = check_mouse(value["mouse"])
                for name, pos in value.get("keys", {}).items():
                    cfg["game"].setdefault("keys", {})[name] = check_game_key(name, pos)
                for direction, names in value.get("move", {}).items():
                    cfg["game"].setdefault("move", {})[direction] = check_move(direction, names)
                for name, text in value.get("labels", {}).items():
                    cfg["game"].setdefault("labels", {})[name] = check_label(name, text)
                if isinstance(value.get("profile"), str):
                    cfg["game"]["profile"] = value["profile"]
            else:
                check(key, value)
                cfg[key] = value
        except (InputError, AttributeError, TypeError):
            logging.debug("ignoring a bad entry '%s' in %s", key, config_path(environ))
    return cfg


def save(cfg, environ=None):
    path = config_path(environ)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    defaults = dict(DEFAULTS, **SYSTEM_DEFAULTS)
    data = {k: v for k, v in cfg.items() if k in defaults and v != defaults[k]}
    if cfg.get("hotkeys"):
        data["hotkeys"] = cfg["hotkeys"]
    if cfg.get("game"):
        data["game"] = cfg["game"]
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".input.json.")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def bridge_args(cfg):
    """Command line options of androix-bridge for everything that is not the default."""
    args = []
    for key, default in DEFAULTS.items():
        if cfg.get(key, default) != default:
            args += ["--" + key, cfg[key]]
    for action, combo in sorted(cfg.get("hotkeys", {}).items()):
        args += ["--hotkey", "{}={}".format(action, combo)]
    for key, value in game_settings(cfg.get("game") or {}):
        args += ["--" + key, value]
    return args
