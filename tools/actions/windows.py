# AndroiX (Phase 5): `androix mode` and `androix windows`.
# SPDX-License-Identifier: GPL-3.0-or-later
#
#   androix mode                 show the saved mode and the mode the display is running in
#   androix mode multi|desktop   choose the window mode; a running session is restarted for it
#   androix windows              list the X11 windows the bridge currently shows (one per Android app)
import json
import logging
import types

from tools.actions import display, runtime
from tools.helpers import uimode


def set_android_prop(args, key, value):
    """Set an Android property of the running session (the same path as `androix prop set`)."""
    import dbus
    import tools.helpers.ipc
    import tools.helpers.props

    try:
        tools.helpers.ipc.DBusSessionService()
        cm = tools.helpers.ipc.DBusContainerService()
        session = cm.GetSession()
        if session["state"] == "FROZEN":
            cm.Unfreeze()
        try:
            tools.helpers.props.set(args, key, value)
        finally:
            if session["state"] == "FROZEN":
                cm.Freeze()
        return True
    except (dbus.DBusException, KeyError) as e:
        logging.debug("setting %s failed: %s", key, e)
        return False


def running_mode():
    """The mode of the running bridge ('desktop' | 'multi'), or None when no bridge runs."""
    if not display.running_bridge_pid():
        return None
    return (display.read_stats() or {}).get("mode", "desktop")


def mode_command(args, out=print, set_prop=set_android_prop, restart=None):
    restart = restart or runtime.restart
    wanted = getattr(args, "new_mode", None)
    saved = uimode.load_mode()
    live = running_mode()

    if wanted in (None, "status"):
        out("Mode:\t\t{}".format(uimode.MODE_TEXT[saved]))
        if live is None:
            out("Running:\t(the X11 display is not running)")
        elif live != saved:
            out("Running:\t{} -- differs from the saved mode; 'androix restart' applies it".format(
                uimode.MODE_TEXT.get(live, live)))
        else:
            out("Running:\t{}".format(uimode.MODE_TEXT.get(live, live)))
        out("Change it:\tandroix mode desktop | androix mode multi")
        return runtime.EXIT_OK

    try:
        uimode.check_mode(wanted)
        path = uimode.save_mode(wanted)
    except (uimode.ModeError, OSError) as e:
        out("Error: {}".format(e))
        return runtime.EXIT_FAIL
    logging.debug("saved the mode in %s", path)

    st = runtime.session_state()
    if st is None:
        out("Mode set to {}. It applies the next time you run: androix start".format(uimode.MODE_TEXT[wanted]))
        return runtime.EXIT_OK
    if st.get("headless") == "true":
        out("Mode set to {}. The running session is headless (no windows); it applies with the next "
            "'androix start'.".format(uimode.MODE_TEXT[wanted]))
        return runtime.EXIT_OK
    if live == wanted and not getattr(args, "force", False):
        out("Already running in {} mode.".format(uimode.MODE_TEXT[wanted]))
        return runtime.EXIT_OK

    # Android reads the property when it builds its windows, so it is set first and Android is restarted.
    args.key, args.value = uimode.ANDROID_PROP, uimode.android_prop_value(wanted)
    if not set_prop(args, args.key, args.value):
        out("Warning: could not set {} in the running Android; the restart passes it on at boot.".format(
            uimode.ANDROID_PROP))
    if getattr(args, "no_restart", False):
        out("Mode set to {}. Android has to be restarted to apply it: androix restart".format(
            uimode.MODE_TEXT[wanted]))
        return runtime.EXIT_OK
    out("Switching to {}: restarting AndroiX...".format(uimode.MODE_TEXT[wanted]))
    ns = types.SimpleNamespace(mode=wanted, headless=False, no_wait=False,
                               wait_timeout=getattr(args, "wait_timeout", runtime.DEFAULT_START_TIMEOUT),
                               verbose=getattr(args, "verbose", False))
    return restart(ns)


def windows_command(args, out=print):
    if not display.running_bridge_pid():
        out("The AndroiX display is not running (androix start).")
        return runtime.EXIT_NOT_RUNNING
    st = display.read_stats() or {}
    wins = st.get("windows") or []
    if getattr(args, "json", False):
        out(json.dumps({"mode": st.get("mode", "desktop"), "windows": wins}, indent=2, sort_keys=True))
        return runtime.EXIT_OK
    mode = st.get("mode", "desktop")
    out("Mode: {}".format(uimode.MODE_TEXT.get(mode, mode)))
    if mode != "multi":
        w = st.get("window", {})
        out("One window, {}x{}{}.".format(w.get("width"), w.get("height"), "" if w.get("mapped") else " (hidden)"))
        out("In this mode all of Android's windows are drawn inside it; 'androix mode multi' gives every app "
            "its own window.")
        return runtime.EXIT_OK
    out("{} window(s), bottom to top shown by z:".format(len(wins)))
    for line in uimode.format_windows(wins):
        out("  " + line)
    return runtime.EXIT_OK
