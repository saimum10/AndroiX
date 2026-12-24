# AndroiX (Phase 7): `androix clipboard`.
# SPDX-License-Identifier: GPL-3.0-or-later
#
#   androix clipboard                                 the setting and what has crossed
#   androix clipboard on|off|both|to-android|to-host  change it (applies at once)
from tools.actions import display, inputctl, runtime
from tools.helpers import clipcfg


def clipboard_command(args, out=print, send=inputctl.send_control):
    mode = getattr(args, "clip_mode", None) or "status"
    if mode == "status":
        current = clipcfg.load()
        out("clipboard:  {} ({}), text only".format(current, clipcfg.MODE_TEXT[current]))
        stats = (display.read_stats() or {}).get("input") if display.running_bridge_pid() else None
        if stats and "clipboard" in stats:
            out("display:    {} -> Android, {} -> PC (newer images; older ones use the session service)".format(
                stats.get("clip_to_android", 0), stats.get("clip_to_host", 0)))
        return runtime.EXIT_OK
    if mode == "on":
        mode = clipcfg.resume()
    try:
        clipcfg.save(mode)
    except (ValueError, OSError) as e:
        out("Error: {}".format(e))
        return runtime.EXIT_FAIL
    live = bool(display.running_bridge_pid()) and send("set clipboard " + mode)
    out("Clipboard: {}{}.".format(clipcfg.MODE_TEXT[mode],
                                  ", applied to the running display" if live else ""))
    return runtime.EXIT_OK
