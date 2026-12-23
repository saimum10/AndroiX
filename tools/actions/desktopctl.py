# AndroiX (Phase 10): `androix desktop sync|list|autostart`.
# SPDX-License-Identifier: GPL-3.0-or-later
import json
import os

import dbus
from gi.repository import GLib

import tools.config
from tools.actions import appctl
from tools.helpers import desktop


def apps_dir():
    return os.path.join(GLib.get_user_data_dir(), "applications")


def sync(args, out=print):
    rc = appctl.ensure_ready(args, out, autostart=False)
    if rc != appctl.OK:
        return rc
    try:
        with appctl.awake():
            apps = appctl.platform(args).getAppsInfo()
    except (appctl.OpError, dbus.DBusException) as e:
        out("Error: {}".format(e))
        return appctl.FAIL
    if not apps:
        out("Error: Android returned no apps; nothing was changed.")
        return appctl.FAIL
    icons = os.path.join(tools.config.session_defaults["waydroid_data"], "icons")
    written, removed = desktop.sync(apps_dir(), icons, apps)
    out("Desktop entries: {} written, {} removed.".format(written, removed))
    return appctl.OK


def list_entries(args, out=print):
    entries = desktop.read_entries(apps_dir())
    if getattr(args, "json", False):
        out(json.dumps(entries, indent=2, ensure_ascii=False))
    else:
        for e in entries:
            out("{}\t{}{}".format(e["package"], e["name"], "\t(hidden)" if e["hidden"] else ""))
    return appctl.OK


def autostart(args, out=print):
    if args.state != "status":
        try:
            desktop.set_autostart(args.state == "on")
        except OSError as e:
            out("Error: {}".format(e))
            return appctl.FAIL
    out("Autostart: {}".format("on" if desktop.autostart_enabled() else "off"))
    return appctl.OK


def desktop_command(args, out=print):
    command = {"sync": sync, "list": list_entries, "autostart": autostart}.get(getattr(args, "subaction", None))
    if command is None:
        out("Run 'androix desktop -h' for usage information.")
        return appctl.OK
    return command(args, out)
