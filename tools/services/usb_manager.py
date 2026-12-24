# AndroiX (Phase 4): keeps the container's USB nodes in step with what is plugged in and allowed.
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Runs in the root container service, on its GLib loop. sysfs is polled (no udev dependency); Android is
# only entered when something changed, plus a slow re-check while devices are attached.
import logging
import os

import tools.config
from tools.helpers import pm, usb

POLL_SECONDS = 2
RECHECK_TICKS = 15


class Sync:
    def __init__(self, work, status, freeze, unfreeze, run, scan=usb.scan):
        self.work, self.status, self.run, self.scan = work, status, run, scan
        self.freeze, self.unfreeze = freeze, unfreeze
        self.applied = None             # signature of what the container has; None: never touched
        self.ticks = 0
        self.failures = 0

    def tick(self):
        self.ticks += 1
        entries = usb.load(self.work)
        if not entries and self.applied is None:
            return                      # passthrough never used in this session: leave /dev alone
        devices = usb.desired(self.scan(), entries)
        signature = tuple(sorted((d["bus"], d["dev"], d["major"], d["minor"]) for d in devices))
        changed = signature != self.applied
        if not changed and (not signature or self.ticks % RECHECK_TICKS):
            return
        if self.failures > 3 and self.ticks % RECHECK_TICKS:
            return                      # do not hammer a container that keeps failing
        state = self.status()
        if state == "FROZEN" and not changed:
            return                      # never wake Android just to look
        if state not in ("RUNNING", "FROZEN"):
            return
        try:
            if state == "FROZEN":
                self.unfreeze()
            try:
                out = self.run(usb.sync_argv(devices))
            finally:
                if state == "FROZEN":
                    self.freeze()
            if "ANDROIX_OK" not in out:
                raise RuntimeError(out.strip()[-200:] or "no answer from Android")
        except Exception as e:
            self.failures += 1
            if self.failures == 1:
                logging.warning("USB passthrough: {}".format(e))
            self.save([], str(e))
            return
        self.failures = 0
        self.applied = signature
        self.save([{"vendor": d["vendor"], "product": d["product"], "serial": d["serial"],
                    "port": d["port"]} for d in devices], "")

    def save(self, attached, error):
        try:
            usb.write_json(os.path.join(self.work, usb.STATE_NAME), {"attached": attached, "error": error})
        except OSError as e:
            logging.debug("cannot save the USB state: {}".format(e))


_timer = None


def prepare(args):
    """Before the container boots: declare USB host support if the user allowed any device."""
    try:
        usb.set_feature(tools.config.defaults["host_perms"], bool(usb.load(args.work)))
    except OSError as e:
        logging.warning("USB passthrough: cannot write the Android feature file: {}".format(e))


def start(args):
    global _timer
    from gi.repository import GLib
    import tools.helpers.lxc

    stop(args)
    sync = Sync(args.work,
                status=lambda: tools.helpers.lxc.status(args),
                freeze=lambda: tools.helpers.lxc.freeze(args),
                unfreeze=lambda: tools.helpers.lxc.unfreeze(args),
                run=lambda argv: pm.run_android(args, argv, timeout=20))

    def tick():
        try:
            sync.tick()
        except Exception:
            logging.exception("USB passthrough")
        return True

    _timer = GLib.timeout_add_seconds(POLL_SECONDS, tick)


def stop(args):
    global _timer
    if _timer is None:
        return
    from gi.repository import GLib
    GLib.source_remove(_timer)
    _timer = None
    try:
        os.unlink(os.path.join(args.work, usb.STATE_NAME))
    except OSError:
        pass
