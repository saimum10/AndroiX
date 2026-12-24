# AndroiX (Phase 4): `androix usb`.
# SPDX-License-Identifier: GPL-3.0-or-later
#
#   androix usb                               connected devices and what Android has
#   sudo androix usb allow ID [--force]       give a device to Android (remembered across re-plugging)
#   sudo androix usb deny ID                  take it back
import json
import os

import tools.config
from tools.actions import runtime
from tools.helpers import usb


def overview(work, devices=None):
    devices = usb.scan() if devices is None else devices
    entries, state = usb.load(work), usb.read_state(work)
    attached = {a.get("port") for a in state.get("attached", [])}
    rows = []
    for d in devices:
        if d["hub"]:
            continue
        allowed = any(usb.matches(e, d) for e in entries)
        rows.append({"id": usb.format_id(d), "name": d["name"], "port": d["port"], "connected": True,
                     "allowed": allowed, "attached": d["port"] in attached,
                     "refused": usb.refusal(d, False)})
    for e in entries:                               # allowed, but unplugged right now
        if not any(usb.matches(e, d) for d in devices):
            rows.append({"id": usb.format_id(e), "name": "(not connected)", "port": "", "connected": False,
                         "allowed": True, "attached": False, "refused": None})
    return {"devices": rows, "error": state.get("error", "")}


def usb_command(args, out=print, work=None, scan=usb.scan, is_root=None):
    work = work or tools.config.defaults["work"]
    action = getattr(args, "usb_action", None) or "list"
    if action == "list":
        info = overview(work, scan())
        if getattr(args, "json", False):
            out(json.dumps(info))
            return runtime.EXIT_OK
        for row in info["devices"]:
            status = ("in Android" if row["attached"] else
                      "allowed" if row["allowed"] else
                      "refused: " + row["refused"] if row["refused"] else "not allowed")
            out("{}  {}  [{}]".format(row["id"], row["name"], status))
        if not info["devices"]:
            out("No USB devices.")
        if info["error"]:
            out("Last error: " + info["error"])
        return runtime.EXIT_OK
    if not (os.geteuid() == 0 if is_root is None else is_root):
        out("Error: run as root: sudo androix usb {} ID".format(action))
        return runtime.EXIT_FAIL
    if not getattr(args, "device", None):
        out("Error: give the device ID (see: androix usb).")
        return runtime.EXIT_FAIL
    try:
        if action == "allow":
            first = not usb.load(work)
            entry = usb.allow(work, args.device, scan(), getattr(args, "force", False))
            out("Allowed {}.".format(usb.format_id(entry)))
            if first:
                out("First USB device: run 'androix restart' once so that Android enables USB host support.")
        else:
            if not usb.deny(work, args.device):
                out("{} was not allowed.".format(args.device))
                return runtime.EXIT_FAIL
            out("Removed. An app that already opened the device may keep it until it is unplugged.")
    except (usb.UsbError, OSError) as e:
        out("Error: {}".format(e))
        return runtime.EXIT_FAIL
    return runtime.EXIT_OK
