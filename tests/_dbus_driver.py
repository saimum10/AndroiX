"""Runs inside test_dbus_integration.py's private buses: real python-dbus calls from tools.actions.runtime
against the fake engine services. Prints one JSON document."""
import json
import os
import subprocess
import sys
import tempfile
import time
import types

sys.path.insert(0, os.path.dirname(__file__))
import _engine  # noqa: F401
from tools.actions import runtime as rt

HERE = os.path.dirname(os.path.abspath(__file__))
out = {}


def spawn(role):
    p = subprocess.Popen([sys.executable, os.path.join(HERE, "_fake_engine_services.py"), role],
                         stdout=subprocess.PIPE, text=True)
    assert p.stdout.readline().strip() == "READY"
    return p


def capture(fn, *a, **kw):
    lines = []
    rc = fn(*a, out=lines.append, **kw)
    return rc, lines


container = spawn("container")
out["before_session"] = {"session_state": rt.session_state(), "container_session": rt.container_session(),
                         "fully_stopped": rt._fully_stopped()}
args = types.SimpleNamespace(json=False)
info = rt.collect_status(args)
out["status_idle"] = {k: info[k] for k in ("service", "session", "container", "android")}
out["stop_idle"] = capture(rt.stop, types.SimpleNamespace(wait_timeout=5))

# full start through runtime.start(): only the process spawn is replaced by the fake session
procs = []
def fake_spawn(headless, env, verbose=False):
    os.environ["FAKE_HEADLESS"] = "true" if headless else "false"
    p = subprocess.Popen([sys.executable, os.path.join(HERE, "_fake_engine_services.py"), "session"],
                         stdout=subprocess.PIPE, text=True)
    procs.append(p)
    return p
rt.spawn_session = fake_spawn
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()
os.environ["XDG_RUNTIME_DIR"] = "/tmp"
t0 = time.time()
buf = []
import io
from contextlib import redirect_stdout
with redirect_stdout(io.StringIO()) as so:
    rc = rt.start(types.SimpleNamespace(headless=True, no_wait=False, wait_timeout=30, verbose=False))
out["start"] = {"rc": rc, "seconds": round(time.time() - t0, 1), "stdout": so.getvalue()}
out["running_state"] = rt.session_state()
out["running_container"] = rt.container_session()
info = rt.collect_status(args)
out["status_running"] = {k: info[k] for k in ("service", "session", "container", "android", "display", "session_user")}
with redirect_stdout(io.StringIO()):
    out["start_again_rc"] = rt.start(types.SimpleNamespace(headless=True, no_wait=False, wait_timeout=30, verbose=False))
out["spawned_processes"] = len(procs)

rc, lines = capture(rt.stop, types.SimpleNamespace(wait_timeout=20))
out["stop"] = {"rc": rc, "lines": lines}
out["after_stop"] = {"session_state": rt.session_state(), "container_session": rt.container_session()}
procs[0].wait(timeout=10)

# a restart: starts again with the recorded mode, headless survives
with redirect_stdout(io.StringIO()):
    out["restart_rc"] = rt.restart(types.SimpleNamespace(headless=False, no_wait=False, wait_timeout=30, verbose=False))
out["restart_state"] = rt.session_state()
with redirect_stdout(io.StringIO()):
    rt.stop(types.SimpleNamespace(wait_timeout=20))

# the REAL engine class (tools.actions.session_manager.DbusSessionManager) on the bus: GetState signature
real = subprocess.Popen([sys.executable, "-c", """
import sys, types
sys.path.insert(0, %r)
import _engine
import dbus, dbus.mainloop.glib, dbus.service
from gi.repository import GLib
dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
from tools.actions.session_manager import DbusSessionManager
loop = GLib.MainLoop()
bus = dbus.SessionBus()
name = dbus.service.BusName("id.waydro.Session", bus, do_not_queue=True)
DbusSessionManager(loop, bus, "/SessionManager", types.SimpleNamespace(headless=True, android_ready=True))
print("READY", flush=True)
loop.run()
""" % HERE], stdout=subprocess.PIPE, text=True)
assert real.stdout.readline().strip() == "READY"
out["real_session_manager"] = rt.session_state()
real.terminate(); real.wait()

# root service gone: nothing may try to activate it
container.terminate(); container.wait()
out["no_service"] = {"container_session": rt.container_session(), "service_up": rt.system_bus_has("id.waydro.Container")}
for p in procs:
    if p.poll() is None:
        p.terminate()
print(json.dumps(out))
