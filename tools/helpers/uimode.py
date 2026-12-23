# AndroiX (Phase 5): window mode (full desktop / multi-window) -- pure helpers, no D-Bus, no bridge.
# SPDX-License-Identifier: GPL-3.0-or-later
#
#   desktop  Android draws its whole desktop into ONE X11 window (Phase 4).
#   multi    every Android task gets its own X11 window with the app's title, icon and WM_CLASS.
#
# The mode is a preference of the user: it is kept in ~/.config/androix/display.json, can be
# overridden for one run with $ANDROIX_MODE, and is handed to Android as the property
# persist.waydroid.multi_windows (the switch Waydroid's Android image reads for this).
import json
import os
import tempfile

MODES = ("desktop", "multi")
DEFAULT_MODE = "desktop"
ANDROID_PROP = "persist.waydroid.multi_windows"
MODE_TEXT = {
    "desktop": "full desktop (one window)",
    "multi": "multi-window (one window per Android app)",
}


class ModeError(ValueError):
    pass


def check_mode(mode):
    if mode not in MODES:
        raise ModeError("bad mode '{}' (choose from {})".format(mode, ", ".join(MODES)))
    return mode


def config_path(environ=None):
    environ = os.environ if environ is None else environ
    base = environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "androix", "display.json")


def icon_dir(environ=None):
    """Where Waydroid keeps the PNG icon of every installed app (<package>.png)."""
    environ = os.environ if environ is None else environ
    base = environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    from tools.helpers import profiles      # Phase 9: each image profile has its own data directory
    return os.path.join(base, profiles.active_data_suffix(), "icons")


def load_mode(environ=None):
    """$ANDROIX_MODE > the saved choice > desktop. A broken file or value is ignored (with desktop)."""
    environ = os.environ if environ is None else environ
    env = environ.get("ANDROIX_MODE")
    if env in MODES:
        return env
    try:
        with open(config_path(environ)) as f:
            mode = json.load(f).get("mode")
    except (OSError, ValueError, AttributeError):
        return DEFAULT_MODE
    return mode if mode in MODES else DEFAULT_MODE


def save_mode(mode, environ=None):
    check_mode(mode)
    path = config_path(environ)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".display.json.")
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


def resolve_mode(requested, environ=None):
    """An explicit --mode wins, otherwise the saved/env mode."""
    if requested:
        return check_mode(requested)
    return load_mode(environ)


def android_prop_value(mode):
    return "true" if check_mode(mode) == "multi" else "false"


def format_windows(windows):
    """Lines for `androix windows` / `androix display status` from the bridge's statistics."""
    if not windows:
        return ["(no windows yet)"]
    lines = []
    for w in sorted(windows, key=lambda w: (w.get("stack", -1) < 0, w.get("stack", -1))):
        flags = []
        if w.get("focused"):
            flags.append("focused")
        if w.get("fullscreen"):
            flags.append("fullscreen")
        if w.get("maximized"):
            flags.append("maximized")
        if w.get("minimized"):
            flags.append("minimized")
        elif not w.get("mapped"):
            flags.append("hidden")
        stack = w.get("stack", -1)
        lines.append("{id}  {w}x{h}  {title!r}  {klass}{pkg}{flags}{stack}".format(
            id=w.get("id", "?"), w=w.get("width"), h=w.get("height"), title=w.get("title", ""),
            klass=w.get("wm_class", ""),
            pkg="" if not w.get("package") or w.get("package") in w.get("wm_class", "") else " ({})".format(w["package"]),
            flags="  [" + ", ".join(flags) + "]" if flags else "",
            stack="" if stack is None or stack < 0 else "  z={}".format(stack)))
    return lines
