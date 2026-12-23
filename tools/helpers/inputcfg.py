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
DEFAULTS = {"keyboard": "auto", "pointer": "mouse", "right-click": "secondary", "paste": "auto"}
HOTKEYS = {"back": "alt+Left", "home": "alt+Home", "recents": "alt+Up", "menu": "alt+Down",
           "fullscreen": "F11", "release-pointer": "ctrl+alt+p"}
_COMBO = re.compile(r"^(?:none|(?:(?:ctrl|alt|shift|super)\+)*[A-Za-z0-9_]+)$", re.IGNORECASE)


class InputError(ValueError):
    pass


def config_path(environ=None):
    environ = os.environ if environ is None else environ
    base = environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "androix", "input.json")


def check(key, value):
    if key not in CHOICES:
        raise InputError("unknown setting '{}' (choose from {})".format(key, ", ".join(CHOICES)))
    if value not in CHOICES[key]:
        raise InputError("bad {} '{}' (choose from {})".format(key, value, ", ".join(CHOICES[key])))


def check_hotkey(action, combo):
    if action not in HOTKEYS:
        raise InputError("unknown action '{}' (choose from {})".format(action, ", ".join(HOTKEYS)))
    if not isinstance(combo, str) or len(combo) > 64 or not _COMBO.match(combo) \
            or combo.lower() in ("ctrl", "alt", "shift", "super"):
        raise InputError("bad key combination '{}' (examples: alt+Left, ctrl+shift+b, F9, none)".format(combo))


def load(environ=None):
    """The saved preferences over the defaults. Broken files and values are ignored."""
    cfg = dict(DEFAULTS, hotkeys={})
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
            else:
                check(key, value)
                cfg[key] = value
        except (InputError, AttributeError, TypeError):
            logging.debug("ignoring a bad entry '%s' in %s", key, config_path(environ))
    return cfg


def save(cfg, environ=None):
    path = config_path(environ)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    data = {k: v for k, v in cfg.items() if k in DEFAULTS and v != DEFAULTS[k]}
    if cfg.get("hotkeys"):
        data["hotkeys"] = cfg["hotkeys"]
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
    return args
