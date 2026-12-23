# AndroiX (Phase 7): clipboard direction -- pure helpers (~/.config/androix/clipboard.json).
# SPDX-License-Identifier: GPL-3.0-or-later
import json
import os
import tempfile

MODES = ("both", "to-android", "to-host", "off")
DEFAULT = "both"
MODE_TEXT = {
    "both": "both ways",
    "to-android": "only PC -> Android",
    "to-host": "only Android -> PC",
    "off": "off",
}


def config_path(environ=None):
    environ = os.environ if environ is None else environ
    base = environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "androix", "clipboard.json")


def load(environ=None):
    """The saved direction; the default for no file. A broken file means "off": whoever wrote it wanted
    something other than the default, and sharing too little is the harmless mistake."""
    try:
        with open(config_path(environ)) as f:
            mode = json.load(f)["mode"]
    except FileNotFoundError:
        return DEFAULT
    except (OSError, ValueError, KeyError, TypeError):
        return "off"
    return mode if mode in MODES else "off"


def save(mode, environ=None):
    if mode not in MODES:
        raise ValueError("unknown clipboard mode '{}' (choose from {})".format(mode, ", ".join(MODES)))
    path = config_path(environ)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".clipboard.json.")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump({"mode": mode}, f)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path
