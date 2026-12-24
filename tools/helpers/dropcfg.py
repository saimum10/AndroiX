# AndroiX (Phase 4): what a file dropped on the window does (~/.config/androix/drop.json).
# SPDX-License-Identifier: GPL-3.0-or-later
import json
import os

ACTIONS = ("open", "share", "save")
DEFAULT = "open"
ACTION_TEXT = {"open": "Open it in Android", "share": "Share it with an app", "save": "Only copy to Download"}


def config_path(environ=None):
    environ = os.environ if environ is None else environ
    base = environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "androix", "drop.json")


def load(environ=None):
    try:
        with open(config_path(environ)) as f:
            action = json.load(f)["action"]
    except (OSError, ValueError, KeyError, TypeError):
        return DEFAULT
    return action if action in ACTIONS else DEFAULT


def save(action, environ=None):
    if action not in ACTIONS:
        raise ValueError("unknown drop action '{}' (choose from {})".format(action, ", ".join(ACTIONS)))
    path = config_path(environ)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w") as f:
        json.dump({"action": action}, f)
    os.replace(path + ".tmp", path)
