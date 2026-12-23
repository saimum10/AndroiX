"""Fake Waydroid services on two private D-Bus daemons (used by test_dbus_integration.py).

Implements only the D-Bus surface AndroiX relies on:
  session bus : id.waydro.Session   /SessionManager  id.waydro.SessionManager  GetState, Stop
  "system" bus: id.waydro.Container /ContainerManager id.waydro.ContainerManager GetSession, Stop
It does NOT start LXC, binder or Android.
"""
import os
import sys
import dbus
import dbus.service
import dbus.mainloop.glib
from gi.repository import GLib

BOOT_DELAY = float(os.environ.get("FAKE_BOOT_DELAY", "1"))
STOP_DELAY = float(os.environ.get("FAKE_STOP_DELAY", "1"))
WITH_GETSTATE = os.environ.get("FAKE_NO_GETSTATE") != "1"

dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
loop = GLib.MainLoop()
state = {"ready": False, "container": "RUNNING", "session_up": True}


class Session(dbus.service.Object):
    @dbus.service.method("id.waydro.SessionManager", in_signature="", out_signature="")
    def Stop(self):
        state["container"] = "STOPPED"
        GLib.timeout_add(int(STOP_DELAY * 1000), release)

    if WITH_GETSTATE:
        @dbus.service.method("id.waydro.SessionManager", in_signature="", out_signature="a{ss}")
        def GetState(self):
            return {"pid": str(os.getpid()), "headless": "true", "android_ready": "true" if state["ready"] else "false"}


class Container(dbus.service.Object):
    @dbus.service.method("id.waydro.ContainerManager", in_signature="", out_signature="a{ss}")
    def GetSession(self):
        if not state["session_up"]:
            return {}
        return {"state": state["container"], "user_name": "tester", "user_id": "1000", "wayland_display": "None"}

    @dbus.service.method("id.waydro.ContainerManager", in_signature="b", out_signature="")
    def Stop(self, quit_session):
        state["container"] = "STOPPED"
        state["session_up"] = False


session_bus = dbus.SessionBus()
system_bus = dbus.SystemBus()
names = [dbus.service.BusName("id.waydro.Session", session_bus, do_not_queue=True),
         dbus.service.BusName("id.waydro.Container", system_bus, do_not_queue=True)]
Session(session_bus, "/SessionManager")
Container(system_bus, "/ContainerManager")


def release():
    state["session_up"] = False
    session_bus.release_name("id.waydro.Session")
    return False


def boot():
    state["ready"] = True
    return False


GLib.timeout_add(int(BOOT_DELAY * 1000), boot)
print("READY", flush=True)
loop.run()
