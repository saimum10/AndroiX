"""Runs inside test_apps_dbus.py's private buses: the real client (tools.actions.appctl) talks over real
D-Bus to the real DbusContainerManager, whose lxc-attach is _fake_lxc_attach.py. Prints JSON."""
import json
import os
import subprocess
import sys
import tempfile
import types

sys.path.insert(0, os.path.dirname(__file__))
import _engine  # noqa: F401
import _axml

HERE = os.path.dirname(os.path.abspath(__file__))

if sys.argv[1:] == ["service"]:
    import dbus
    import dbus.mainloop.glib
    import dbus.service
    from unittest import mock
    from gi.repository import GLib
    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    import tools.helpers
    from tools.actions import container_manager, session_manager
    tools.helpers.lxc.status = lambda args: os.environ.get("FAKE_STATE", "RUNNING")
    tools.helpers.lxc.android_env_attach_options = lambda args: ["--set-var", "X=1"]
    frozen = []
    container_manager.freeze = lambda args: frozen.append("freeze")
    container_manager.unfreeze = lambda args: frozen.append("unfreeze")
    loop = GLib.MainLoop()
    system, session = dbus.SystemBus(), dbus.SessionBus()
    names = [dbus.service.BusName("id.waydro.Container", system, do_not_queue=True),
             dbus.service.BusName("id.waydro.Session", session, do_not_queue=True)]
    args = types.SimpleNamespace(session={"user_id": str(os.getuid())})
    container_manager.DbusContainerManager(loop, system, "/ContainerManager", args)
    session_manager.DbusSessionManager(loop, session, "/SessionManager",
                                       types.SimpleNamespace(headless=True, android_ready=True))
    print("READY", flush=True)
    loop.run()
    sys.exit()

from tools.actions import appctl  # noqa: E402  (imported only after the server-mode branch has exited)

tmp = tempfile.mkdtemp()
service = subprocess.Popen([sys.executable, __file__, "service"], stdout=subprocess.PIPE, text=True)
assert service.stdout.readline().strip() == "READY"
out = {}


def run(name, **kw):
    lines = []
    args = types.SimpleNamespace(**kw)
    rc = appctl.dispatch(args, out=lines.append)
    out[name] = [rc, lines]


v2 = _axml.apk(tmp + "/two.apk", code=2, name="2.0")
v1 = _axml.apk(tmp + "/one.apk", code=1, name="1.0")
run("update_missing", subaction="update", PACKAGE=v2)
run("install", subaction="install", PACKAGE=v2)
run("downgrade", subaction="install", PACKAGE=v1)
run("list_user", subaction="list", user=True, json=False)
run("clear", subaction="clear", PACKAGE="org.example.app", yes=True)
run("remove", subaction="remove", PACKAGE="org.example.app")
run("remove_again", subaction="remove", PACKAGE="org.example.app")
for action, component in (("list", None), ("set-default", "com.android.launcher3/.Launcher"),
                          ("set-default", "x.y/.Nope")):
    lines = []
    rc = appctl.launcher_command(types.SimpleNamespace(launcher_action=action, component=component), lines.append)
    out["launcher_{}_{}".format(action, component)] = [rc, lines]
try:
    appctl.package_op("start", "settings:wifi")
    appctl.package_op("start", "home")
    out["start_ok"] = True
    appctl.package_op("shell", "id")
except appctl.OpError as e:
    out["bad_op"] = e.code
service.terminate()
service.wait()
print(json.dumps(out))
