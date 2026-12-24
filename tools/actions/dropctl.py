# AndroiX (Phase 4): `androix drop` -- what the bridge runs for files dropped on the window.
# SPDX-License-Identifier: GPL-3.0-or-later
#
#   androix drop FILE...              APKs are installed; other files are copied to Android's
#                                     Download/AndroiX and (a single file) opened or shared
#   androix drop --share FILE         this time: share instead
#   androix drop --default ACTION     what drag and drop does from now on: open | share | save
#
# There is no terminal when the bridge starts it, so every result is also a notification.
import logging
import os
from contextlib import suppress

import dbus

from tools.actions import appctl, display, runtime
from tools.helpers import bundle, dropcfg

APP_TYPES = (".apk",) + bundle.EXTENSIONS
MAX_FILES = 32


def import_file(path, action):
    with open(path, "rb") as f:
        return appctl._reply("ImportFile", dbus.types.UnixFd(f.fileno()), os.path.basename(path), action)


def show_app(args, package):
    """Multi-window mode only shows apps the host asked for; say which one may appear."""
    try:
        with appctl.awake():
            service = appctl.platform(args)
            multi = service.getprop("persist.waydroid.multi_windows", "false") != "false"
            if multi and package:
                service.setprop("waydroid.active_apps", "Waydroid" if package == "android" else package)
                service.settingsPutString(2, "policy_control", "immersive.full=*")
        if display.running_bridge_pid():
            with suppress(OSError, display.DisplayError):
                display.show_window()
    except Exception as e:                  # the file is already in Android; this is only cosmetic
        logging.debug("cannot show the app: %s", e)


def drop_command(args, out=print, notify=appctl.notify, install=appctl.install_apk,
                 send=import_file, show=show_app, ready=appctl.ensure_ready):
    default = getattr(args, "drop_default", None)
    if default:
        dropcfg.save(default)
        out("Dropped files: " + dropcfg.ACTION_TEXT[default])
        return runtime.EXIT_OK
    files = list(getattr(args, "FILES", None) or [])
    if not files:
        out("Drag and drop: {}. Usage: androix drop FILE...".format(dropcfg.ACTION_TEXT[dropcfg.load()]))
        return runtime.EXIT_OK
    failed = []

    def fail(path, why):
        failed.append(path)
        out("Error: {}: {}".format(os.path.basename(path), why))
        notify("AndroiX could not take the file", "{}: {}".format(os.path.basename(path), why))

    apks, others = [], []
    for path in files[:MAX_FILES]:
        if not os.path.isfile(path):
            fail(path, "not a regular file (folders cannot be dropped)")
        else:
            (apks if path.lower().endswith(APP_TYPES) else others).append(path)
    if len(files) > MAX_FILES:
        notify("AndroiX", "Only the first {} files were taken.".format(MAX_FILES))

    args.notify_progress = True
    for path in apks:
        notify("Installing app", os.path.basename(path))
        try:
            code, text = install(args, path, out, autostart=False)
        except Exception as e:
            logging.exception("install of %s failed", path)
            code, text = runtime.EXIT_FAIL, str(e)
        if code != runtime.EXIT_OK:
            failed.append(path)
        notify("AndroiX" if code == runtime.EXIT_OK else "AndroiX could not install the app", text)

    if others:
        if ready(args, out, autostart=False) != runtime.EXIT_OK:
            notify("AndroiX is not running", "Start it, then drop the files again.")
            return runtime.EXIT_NOT_RUNNING
        action = getattr(args, "drop_action", None) or dropcfg.load()
        if len(others) > 1:
            action = "save"                 # opening many at once would only bury the screen in windows
        saved = 0
        for path in others:
            try:
                result = send(path, action)
            except (appctl.OpError, appctl.Unavailable, dbus.DBusException, OSError, ValueError) as e:   # ValueError: name is not UTF-8
                fail(path, str(e))
                continue
            saved += 1
            out("{} -> {}".format(path, result["path"]))
            if result["action"] != "save":
                show(args, result.get("package"))
            elif len(others) == 1:
                notify("File copied to Android", (result.get("note") or result["path"]))
        if len(others) > 1 and saved:
            notify("AndroiX", "{} files copied to Download/AndroiX.".format(saved))
    return runtime.EXIT_FAIL if failed else runtime.EXIT_OK
