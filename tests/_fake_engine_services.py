"""Stand-ins for the engine's D-Bus services, used by test_dbus_integration.py.

  container:  system bus,  id.waydro.Container  /ContainerManager  id.waydro.ContainerManager
  session:    session bus, id.waydro.Session    /SessionManager    id.waydro.SessionManager

Same bus names, object paths, interfaces, method names and signatures as tools/actions/{container,session}_manager.py.
They fake only the behaviour behind the methods (Android "boots" after a delay, Stop takes a moment).
"""
import os
import sys
import dbus
import dbus.mainloop.glib
import dbus.service
from gi.repository import GLib

dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
FLAG = os.environ["FAKE_SESSION_FLAG"]  # file exists while a session "runs"
role = sys.argv[1]
loop = GLib.MainLoop()


class Container(dbus.service.Object):
    @dbus.service.method("id.waydro.ContainerManager", in_signature='', out_signature='a{ss}')
    def GetSession(self):
        if not os.path.exists(FLAG):
            return {}
        return {"state": "RUNNING", "user_name": "tester", "user_id": "1000", "wayland_display": "None"}

    @dbus.service.method("id.waydro.ContainerManager", in_signature='b', out_signature='')
    def Stop(self, quit_session):
        if os.path.exists(FLAG):
            os.remove(FLAG)


class Session(dbus.service.Object):
    def __init__(self, *a):
        super().__init__(*a)
        self.ready = False
        self.headless = os.environ.get("FAKE_HEADLESS", "true")
        GLib.timeout_add(int(float(os.environ.get("FAKE_BOOT_SECONDS", "1")) * 1000), self._boot)

    def _boot(self):
        self.ready = True
        return False

    @dbus.service.method("id.waydro.SessionManager", in_signature='', out_signature='a{ss}')
    def GetState(self):
        return {"pid": str(os.getpid()), "headless": self.headless,
                "android_ready": "true" if self.ready else "false"}

    @dbus.service.method("id.waydro.SessionManager", in_signature='', out_signature='')
    def Stop(self):
        if os.path.exists(FLAG):
            os.remove(FLAG)
        GLib.timeout_add(int(float(os.environ.get("FAKE_STOP_SECONDS", "0.5")) * 1000), loop.quit)


if role == "container":
    bus = dbus.SystemBus()
    name = dbus.service.BusName("id.waydro.Container", bus, do_not_queue=True)
    Container(bus, "/ContainerManager")
else:
    bus = dbus.SessionBus()
    name = dbus.service.BusName("id.waydro.Session", bus, do_not_queue=True)
    Session(bus, "/SessionManager")
    open(FLAG, "w").close()
print("READY", flush=True)
loop.run()
