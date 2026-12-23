"""`androix start/stop/restart/status`: logic with the D-Bus layer replaced (see test_dbus_integration.py
for the real D-Bus round trip)."""
import io
import json
import os
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import _engine  # noqa: F401
import dbus
from tools.actions import display as dp
from tools.actions import runtime as rt


class Clock:
    def __init__(self):
        self.t = 0.0
    def now(self): return self.t
    def sleep(self, s): self.t += s


class FakeProc:
    def __init__(self, polls=(None,), pid=4242):
        self.polls = list(polls)
        self.pid = pid
        self.returncode = None
    def poll(self):
        v = self.polls.pop(0) if len(self.polls) > 1 else self.polls[0]
        self.returncode = v
        return v


def st(ready="false", headless="true", pid="77"):
    return {"pid": pid, "headless": headless, "android_ready": ready}


class StateDirMixin:
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._env = mock.patch.dict(os.environ, {"XDG_STATE_HOME": self._tmp.name})
        self._env.start()
    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()


class Environment(StateDirMixin, unittest.TestCase):
    def test_user_env_fills_runtime_dir_and_bus_from_run_user(self):
        with tempfile.TemporaryDirectory() as run:
            d = Path(run) / str(os.getuid())
            d.mkdir()
            (d / "bus").touch()
            env = rt.user_env({"HOME": "/h"}, run_root=run)
            self.assertEqual(env["XDG_RUNTIME_DIR"], str(d))
            self.assertEqual(env["DBUS_SESSION_BUS_ADDRESS"], "unix:path=" + str(d / "bus"))

    def test_user_env_keeps_what_is_set(self):
        env = rt.user_env({"XDG_RUNTIME_DIR": "/x", "DBUS_SESSION_BUS_ADDRESS": "unix:path=/y"}, run_root="/nonexistent")
        self.assertEqual((env["XDG_RUNTIME_DIR"], env["DBUS_SESSION_BUS_ADDRESS"]), ("/x", "unix:path=/y"))

    def test_user_env_without_anything(self):
        env = rt.user_env({}, run_root="/nonexistent")
        self.assertNotIn("XDG_RUNTIME_DIR", env)

    def test_find_display_socket(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "wayland-0").touch()
            (Path(d) / "other").touch()
            self.assertEqual(rt.find_display_socket({"XDG_RUNTIME_DIR": d}), str(Path(d) / "wayland-0"))
            self.assertEqual(rt.find_display_socket({"XDG_RUNTIME_DIR": d, "WAYLAND_DISPLAY": "other"}), str(Path(d) / "other"))
            self.assertIsNone(rt.find_display_socket({"XDG_RUNTIME_DIR": d, "WAYLAND_DISPLAY": "nope"}))
            self.assertEqual(rt.find_display_socket({"WAYLAND_DISPLAY": str(Path(d) / "other")}), str(Path(d) / "other"))
            self.assertIsNone(rt.find_display_socket({}))

    def test_runtime_file_roundtrip_and_garbage(self):
        self.assertEqual(rt.read_runtime_file(), {})
        rt.write_runtime_file(headless=True, pid=5)
        self.assertEqual(rt.read_runtime_file(), {"headless": True, "pid": 5})
        Path(rt.runtime_file_path()).write_text("not json")
        self.assertEqual(rt.read_runtime_file(), {})


class WaitReady(StateDirMixin, unittest.TestCase):
    def run_wait(self, states, containers=(), proc=None, timeout=30):
        clock = Clock()
        lines = []
        states = list(states)
        containers = list(containers) or [{"state": "RUNNING"}]
        with mock.patch.object(rt, "session_state", side_effect=lambda: states.pop(0) if len(states) > 1 else states[0]), \
                mock.patch.object(rt, "container_session", side_effect=lambda: containers.pop(0) if len(containers) > 1 else containers[0]):
            rc = rt.wait_ready(timeout, proc, out=lines.append, now=clock.now, sleep=clock.sleep)
        return rc, lines, clock

    def test_success_after_boot(self):
        rc, lines, _ = self.run_wait([None, st("false"), st("false"), st("true")])
        self.assertEqual(rc, rt.EXIT_OK)
        self.assertEqual([line.split(".")[0].strip() for line in lines], ["session", "container", "android"])

    def test_timeout_keeps_session_and_says_so(self):
        rc, lines, clock = self.run_wait([st("false")], timeout=10)
        self.assertEqual(rc, rt.EXIT_TIMEOUT)
        self.assertGreaterEqual(clock.t, 10)
        self.assertIn("keeps running", lines[-2])

    def test_session_process_dies_shows_log_tail(self):
        os.makedirs(rt.state_dir())
        Path(rt.session_log_path()).write_text("line1\nERROR: container service is not listening\n")
        rc, lines, _ = self.run_wait([None], proc=FakeProc(polls=[None, 1]))
        self.assertEqual(rc, rt.EXIT_FAIL)
        text = "\n".join(lines)
        self.assertIn("exit code 1", text)
        self.assertIn("container service is not listening", text)

    def test_session_vanishing_after_it_was_up_is_failure(self):
        rc, lines, _ = self.run_wait([st("false"), None])
        self.assertEqual(rc, rt.EXIT_FAIL)

    def test_frozen_container_counts_as_up(self):
        rc, lines, _ = self.run_wait([st("true")], containers=[{"state": "FROZEN"}])
        self.assertEqual(rc, rt.EXIT_OK)
        self.assertIn("FROZEN", "\n".join(lines))


class Start(StateDirMixin, unittest.TestCase):
    def args(self, **kw):
        base = dict(headless=False, no_wait=False, wait_timeout=5, verbose=False)
        base.update(kw)
        return types.SimpleNamespace(**base)

    def run_start(self, args, env=None, state=None, spawn=None, wait=rt.EXIT_OK):
        env = env if env is not None else {"XDG_RUNTIME_DIR": "/run/user/1", "DBUS_SESSION_BUS_ADDRESS": "unix:path=/x"}
        spawn = spawn or mock.Mock(return_value=FakeProc())
        out = io.StringIO()
        with mock.patch.object(rt, "user_env", return_value=env), \
                mock.patch.object(rt, "session_state", return_value=state), \
                mock.patch.object(rt, "spawn_session", spawn), \
                mock.patch.object(rt, "wait_ready", return_value=wait) as w, \
                redirect_stdout(out):
            rc = rt.start(args)
        return rc, out.getvalue(), spawn, w

    def test_without_the_bridge_binary_the_error_explains_how_to_get_it_or_go_headless(self):
        with mock.patch.object(dp, "find_binary", return_value=None):
            with self.assertRaises(RuntimeError) as cm:
                self.run_start(self.args(), env={"XDG_RUNTIME_DIR": "/run/user/1", "DBUS_SESSION_BUS_ADDRESS": "unix:path=/x",
                                                 "DISPLAY": ":0"})
        self.assertIn("--headless", str(cm.exception))
        self.assertIn("not installed", str(cm.exception))
        self.assertIn("make bridge", str(cm.exception))

    def test_headless_spawns_session_with_flag_and_records_mode(self):
        rc, out, spawn, wait = self.run_start(self.args(headless=True))
        self.assertEqual(rc, rt.EXIT_OK)
        self.assertEqual(spawn.call_args.args[0], True)
        self.assertEqual(rt.read_runtime_file()["headless"], True)
        self.assertEqual(rt.read_runtime_file()["pid"], 4242)
        wait.assert_called_once()
        self.assertIn("androix stop", out)

    def test_no_bridge_uses_an_existing_wayland_socket(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "wayland-0").touch()
            rc, _, spawn, _ = self.run_start(self.args(no_bridge=True),
                                             env={"XDG_RUNTIME_DIR": d, "DBUS_SESSION_BUS_ADDRESS": "unix:path=/x"})
        self.assertEqual(rc, rt.EXIT_OK)
        self.assertEqual(spawn.call_args.args[0], False)

    def test_no_bridge_session_still_asks_for_the_full_ui(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "wayland-0").touch()
            _, _, spawn, _ = self.run_start(self.args(no_bridge=True),
                                            env={"XDG_RUNTIME_DIR": d, "DBUS_SESSION_BUS_ADDRESS": "unix:path=/x"})
        self.assertEqual(spawn.call_args.args[1]["ANDROIX_SHOW_FULL_UI"], "1")

    def test_no_bridge_without_socket_is_an_error(self):
        with self.assertRaises(RuntimeError) as cm:
            self.run_start(self.args(no_bridge=True))
        self.assertIn("--no-bridge", str(cm.exception))

    def test_no_wait_returns_without_waiting(self):
        rc, out, _, wait = self.run_start(self.args(headless=True, no_wait=True))
        self.assertEqual(rc, rt.EXIT_OK)
        wait.assert_not_called()
        self.assertIn("not waiting", out)

    def test_already_running_does_not_spawn_again(self):
        rc, out, spawn, wait = self.run_start(self.args(headless=True), state=st("true"))
        spawn.assert_not_called()
        self.assertIn("already running (headless)", out)
        wait.assert_called_once()

    def test_failure_code_is_propagated(self):
        rc, *_ = self.run_start(self.args(headless=True), wait=rt.EXIT_FAIL)
        self.assertEqual(rc, rt.EXIT_FAIL)

    def test_missing_runtime_dir_or_bus_is_a_clear_error(self):
        with self.assertRaises(RuntimeError) as cm:
            self.run_start(self.args(headless=True), env={})
        self.assertIn("XDG_RUNTIME_DIR", str(cm.exception))
        with self.assertRaises(RuntimeError) as cm:
            self.run_start(self.args(headless=True), env={"XDG_RUNTIME_DIR": "/run/user/1"})
        self.assertIn("D-Bus", str(cm.exception))

    def test_spawn_builds_the_engine_command_and_logs(self):
        captured = {}
        class P:
            pid = 1
        def popen(cmd, **kw):
            captured.update(cmd=cmd, kw=kw)
            return P()
        with mock.patch.object(rt.subprocess, "Popen", popen):
            rt.spawn_session(True, {"A": "b"}, verbose=True)
        cmd = captured["cmd"]
        self.assertTrue(cmd[1].endswith("waydroid.py"))
        self.assertEqual(cmd[2:], ["-v", "session", "start", "--headless"])
        self.assertTrue(captured["kw"]["start_new_session"])
        self.assertEqual(captured["kw"]["env"], {"A": "b"})
        self.assertIn("=== androix start", Path(rt.session_log_path()).read_text())
        with mock.patch.object(rt.subprocess, "Popen", popen):
            rt.spawn_session(False, {}, verbose=False)
        self.assertEqual(captured["cmd"][2:], ["session", "start"])


class StartWithBridge(StateDirMixin, unittest.TestCase):
    """`androix start` (not headless): androix-bridge first, then the engine session."""
    ENV = {"XDG_RUNTIME_DIR": "/run/user/1", "DBUS_SESSION_BUS_ADDRESS": "unix:path=/x", "DISPLAY": ":0"}
    PROBE = {"dpi": 144.0, "mit_shm": {"fd_passing_version": True}}

    def args(self, **kw):
        base = dict(headless=False, no_wait=False, wait_timeout=5, verbose=False, size=None, fullscreen=False,
                    dpi=None, density=None, present="auto", no_show=False, no_full_ui=False, no_bridge=False)
        base.update(kw)
        return types.SimpleNamespace(**base)

    def run_start(self, args, state=None, wait=rt.EXIT_OK, bridge=(555, True), probe=None):
        spawn = mock.Mock(return_value=FakeProc())
        out = io.StringIO()
        env = dict(self.ENV)
        with mock.patch.object(rt, "user_env", return_value=env), \
                mock.patch.object(rt, "session_state", return_value=state), \
                mock.patch.object(rt, "spawn_session", spawn), \
                mock.patch.object(rt, "wait_ready", return_value=wait), \
                mock.patch.object(dp, "probe", return_value=probe or self.PROBE) as pr, \
                mock.patch.object(dp, "start_bridge", return_value=bridge) as sb, \
                mock.patch.object(dp, "stop_bridge") as stopb, \
                mock.patch.object(dp, "show_window") as show, \
                redirect_stdout(out):
            rc = rt.start(args)
        self.last = types.SimpleNamespace(spawn=spawn, out=out.getvalue(), probe=pr, start_bridge=sb,
                                          stop_bridge=stopb, show=show, env=env)
        return rc

    def test_bridge_first_then_session_with_socket_and_density(self):
        self.assertEqual(self.run_start(self.args()), rt.EXIT_OK)
        sb, spawn = self.last.start_bridge, self.last.spawn
        sb.assert_called_once()
        env = spawn.call_args.args[1]
        self.assertEqual(env["WAYLAND_DISPLAY"], "androix-0")
        self.assertEqual(env["ANDROIX_LCD_DENSITY"], "240")      # 144 dpi -> 1.5x -> 240
        self.assertEqual(spawn.call_args.args[0], False)
        self.assertIn("density 240", self.last.out)
        self.assertEqual(rt.read_runtime_file()["bridge_pid"], 555)

    def test_density_option_beats_the_dpi(self):
        self.run_start(self.args(density=320))
        self.assertEqual(self.last.spawn.call_args.args[1]["ANDROIX_LCD_DENSITY"], "320")

    def test_dpi_option_is_used_for_the_density(self):
        self.run_start(self.args(dpi=96.0))
        self.assertEqual(self.last.spawn.call_args.args[1]["ANDROIX_LCD_DENSITY"], "160")

    def test_session_is_told_to_show_the_full_ui_unless_skipped(self):
        self.run_start(self.args())
        self.assertEqual(self.last.spawn.call_args.args[1]["ANDROIX_SHOW_FULL_UI"], "1")
        self.run_start(self.args(no_full_ui=True))
        self.assertNotIn("ANDROIX_SHOW_FULL_UI", self.last.spawn.call_args.args[1])

    def test_bridge_is_stopped_when_the_session_fails_but_not_on_a_timeout(self):
        self.run_start(self.args(), wait=rt.EXIT_FAIL)
        self.last.stop_bridge.assert_called_once()
        self.run_start(self.args(), wait=rt.EXIT_TIMEOUT)
        self.last.stop_bridge.assert_not_called()

    def test_a_bridge_that_was_already_running_is_not_stopped_on_failure(self):
        self.run_start(self.args(), wait=rt.EXIT_FAIL, bridge=(555, False))
        self.last.stop_bridge.assert_not_called()

    def test_bridge_problems_become_clear_errors_and_no_session_is_spawned(self):
        for target in ("probe", "start_bridge"):
            with mock.patch.object(rt, "user_env", return_value=dict(self.ENV)), \
                    mock.patch.object(rt, "session_state", return_value=None), \
                    mock.patch.object(rt, "spawn_session") as spawn, \
                    mock.patch.object(dp, "probe", return_value=self.PROBE, **({"side_effect": dp.DisplayError("no X")} if target == "probe" else {})), \
                    mock.patch.object(dp, "start_bridge", **({"side_effect": dp.DisplayError("no socket")} if target == "start_bridge" else {"return_value": (1, True)})):
                with self.assertRaises(RuntimeError) as cm:
                    rt.start(self.args())
            self.assertIn("no X" if target == "probe" else "no socket", str(cm.exception))
            spawn.assert_not_called()

    def test_bad_display_options_are_rejected_before_anything_starts(self):
        for kw in (dict(size="banana"), dict(present="vulkan"), dict(density=5), dict(dpi=9999)):
            with self.assertRaises(RuntimeError):
                self.run_start(self.args(**kw))
            self.last_start = None

    def test_headless_never_touches_the_bridge(self):
        self.run_start(self.args(headless=True))
        self.last.start_bridge.assert_not_called()
        self.last.probe.assert_not_called()
        self.assertNotIn("WAYLAND_DISPLAY", self.last.spawn.call_args.args[1])
        self.assertNotIn("ANDROIX_SHOW_FULL_UI", self.last.spawn.call_args.args[1])

    def test_session_spawn_failure_stops_the_bridge_it_started(self):
        with mock.patch.object(rt, "user_env", return_value=dict(self.ENV)), \
                mock.patch.object(rt, "session_state", return_value=None), \
                mock.patch.object(rt, "spawn_session", side_effect=OSError("boom")), \
                mock.patch.object(dp, "probe", return_value=self.PROBE), \
                mock.patch.object(dp, "start_bridge", return_value=(9, True)), \
                mock.patch.object(dp, "stop_bridge") as stopb, redirect_stdout(io.StringIO()):
            with self.assertRaises(OSError):
                rt.start(self.args())
        stopb.assert_called_once()

    def test_already_running_with_display_brings_the_window_back(self):
        with mock.patch.object(dp, "running_bridge_pid", return_value=555):
            self.run_start(self.args(), state=st("true", headless="false"))
        self.last.show.assert_called_once()
        self.last.spawn.assert_not_called()
        self.last.start_bridge.assert_not_called()


class Stop(unittest.TestCase):
    def run_stop(self, session_up, container, stopped_after, timeout=10, bridge=False):
        """session_up/container: initial state; stopped_after: number of polls until fully stopped."""
        clock = Clock()
        lines = []
        calls = []
        polls = {"n": 0}

        def fully_stopped():
            polls["n"] += 1
            return polls["n"] > stopped_after

        self.bridge = mock.Mock(return_value=bridge)
        with mock.patch.object(rt, "session_bus_has", return_value=session_up), \
                mock.patch.object(rt, "container_session", return_value=container), \
                mock.patch.object(rt, "_close_bridge", self.bridge), \
                mock.patch.object(rt, "_fully_stopped", side_effect=fully_stopped), \
                mock.patch.object(rt, "request_session_stop", side_effect=lambda t: calls.append(("session", t))), \
                mock.patch.object(rt, "request_container_stop", side_effect=lambda: calls.append(("container",))):
            rc = rt.stop(types.SimpleNamespace(wait_timeout=timeout), out=lines.append, now=clock.now, sleep=clock.sleep)
        return rc, lines, calls

    def test_nothing_running(self):
        for container in (None, {}, {"state": "STOPPED"}):
            rc, lines, calls = self.run_stop(False, container, 0)
            self.assertEqual((rc, calls), (rt.EXIT_OK, []))
            self.assertIn("not running", lines[0])

    def test_stops_through_the_session(self):
        rc, lines, calls = self.run_stop(True, {"state": "RUNNING"}, 3)
        self.assertEqual(rc, rt.EXIT_OK)
        self.assertEqual(calls, [("session", 10)])
        self.assertEqual(lines[-1], "AndroiX stopped.")

    def test_orphan_container_without_session_is_stopped_directly(self):
        rc, lines, calls = self.run_stop(False, {"state": "RUNNING"}, 1)
        self.assertEqual(rc, rt.EXIT_OK)
        self.assertEqual(calls, [("container",)])

    def test_the_x11_window_is_closed_after_a_stop(self):
        rc, lines, _ = self.run_stop(True, {"state": "RUNNING"}, 1, bridge=True)
        self.assertEqual(rc, rt.EXIT_OK)
        self.bridge.assert_called_once()
        self.assertIn("X11 window closed", "\n".join(lines))

    def test_a_leftover_window_is_closed_even_when_nothing_else_runs(self):
        rc, lines, calls = self.run_stop(False, None, 0, bridge=True)
        self.assertEqual((rc, calls), (rt.EXIT_OK, []))
        self.assertIn("leftover X11 window", lines[0])

    def test_timeout(self):
        rc, lines, _ = self.run_stop(True, {"state": "RUNNING"}, 10 ** 6, timeout=5)
        self.assertEqual(rc, rt.EXIT_TIMEOUT)
        self.assertIn("did not stop within 5 s", lines[-1])

    def test_dbus_timeout_on_the_stop_call_is_not_fatal(self):
        clock = Clock()
        err = dbus.DBusException("NoReply")
        with mock.patch.object(rt, "session_bus_has", return_value=True), \
                mock.patch.object(rt, "container_session", return_value={"state": "RUNNING"}), \
                mock.patch.object(rt, "_close_bridge", return_value=False), \
                mock.patch.object(rt, "_fully_stopped", side_effect=[False, True]), \
                mock.patch.object(rt, "request_session_stop", side_effect=err):
            rc = rt.stop(types.SimpleNamespace(wait_timeout=10), out=lambda s: None, now=clock.now, sleep=clock.sleep)
        self.assertEqual(rc, rt.EXIT_OK)

    def test_fully_stopped_definition(self):
        with mock.patch.object(rt, "session_bus_has", return_value=True):
            self.assertFalse(rt._fully_stopped())
        for container, expected in ((None, True), ({}, True), ({"state": "STOPPED"}, True), ({"state": "RUNNING"}, False)):
            with mock.patch.object(rt, "session_bus_has", return_value=False), \
                    mock.patch.object(rt, "container_session", return_value=container):
                self.assertEqual(rt._fully_stopped(), expected, container)


class Restart(StateDirMixin, unittest.TestCase):
    def run_restart(self, state, fully_stopped=True, stop_rc=rt.EXIT_OK, **argkw):
        order = []
        args = types.SimpleNamespace(headless=False, no_wait=False, wait_timeout=7, **argkw)
        with mock.patch.object(rt, "session_state", return_value=state), \
                mock.patch.object(rt, "_fully_stopped", return_value=fully_stopped), \
                mock.patch.object(rt, "stop", side_effect=lambda a: order.append(("stop", a.wait_timeout)) or stop_rc), \
                mock.patch.object(rt, "start", side_effect=lambda a: order.append(("start", a.headless)) or rt.EXIT_OK), \
                redirect_stdout(io.StringIO()):
            rc = rt.restart(args)
        return rc, order

    def test_running_headless_session_restarts_headless(self):
        rc, order = self.run_restart(st("true", headless="true"), fully_stopped=False)
        self.assertEqual(order, [("stop", rt.DEFAULT_STOP_TIMEOUT), ("start", True)])

    def test_running_display_session_keeps_display_mode(self):
        rc, order = self.run_restart(st("true", headless="false"), fully_stopped=False)
        self.assertEqual(order[-1], ("start", False))

    def test_not_running_starts_with_last_recorded_mode(self):
        rt.write_runtime_file(headless=True)
        rc, order = self.run_restart(None)
        self.assertEqual(order, [("start", True)])

    def test_flag_forces_headless(self):
        args = types.SimpleNamespace(headless=True, no_wait=False, wait_timeout=7)
        with mock.patch.object(rt, "session_state", return_value=st(headless="false")), \
                mock.patch.object(rt, "_fully_stopped", return_value=False), \
                mock.patch.object(rt, "stop", return_value=rt.EXIT_OK), \
                mock.patch.object(rt, "start", return_value=rt.EXIT_OK) as start, \
                redirect_stdout(io.StringIO()):
            rt.restart(args)
        self.assertTrue(start.call_args.args[0].headless)

    def test_failed_stop_aborts_the_restart(self):
        rc, order = self.run_restart(st(), fully_stopped=False, stop_rc=rt.EXIT_TIMEOUT)
        self.assertEqual(rc, rt.EXIT_TIMEOUT)
        self.assertEqual([o[0] for o in order], ["stop"])


class Status(unittest.TestCase):
    def collect(self, service=True, session=None, container=None, ip="192.168.240.112", bridge_pid=None):
        args = types.SimpleNamespace(json=False)
        with mock.patch.object(rt, "system_bus_has", return_value=service), \
                mock.patch.object(rt, "session_state", return_value=session), \
                mock.patch.object(rt, "container_session", return_value=container), \
                mock.patch.object(dp, "running_bridge_pid", return_value=bridge_pid), \
                mock.patch.object(rt.tools.helpers.net, "get_device_ip_address", return_value=ip), \
                mock.patch.object(rt.tools.config, "load", return_value={"waydroid": {"vendor_type": "MAINLINE"}}):
            return rt.collect_status(args), args

    def test_stopped(self):
        info, _ = self.collect(service=False)
        self.assertEqual((info["service"], info["session"], info["container"]), ("inactive", "STOPPED", "UNKNOWN"))
        self.assertIsNone(info["ip_address"])

    def test_running_headless_booted(self):
        info, _ = self.collect(session=st("true"), container={"state": "RUNNING", "user_name": "ana", "user_id": "1000"})
        self.assertEqual((info["session"], info["container"], info["android"]), ("RUNNING", "RUNNING", "booted"))
        self.assertIn("headless", info["display"])
        self.assertEqual((info["session_user"], info["ip_address"], info["vendor_type"]), ("ana(1000)", "192.168.240.112", "MAINLINE"))

    def test_booting_and_display_name(self):
        info, _ = self.collect(session=st("false", headless="false"),
                               container={"state": "RUNNING", "wayland_display": "wayland-1"})
        self.assertEqual(info["android"], "booting")
        self.assertEqual(info["display"], "wayland-1")

    def test_display_session_with_the_bridge_names_it(self):
        info, _ = self.collect(session=st("true", headless="false"), container={"state": "RUNNING"}, bridge_pid=555)
        self.assertEqual(info["bridge_pid"], 555)
        self.assertIn("X11 window", info["display"])
        self.assertIn("555", info["display"])

    def test_headless_session_ignores_a_stray_bridge(self):
        info, _ = self.collect(session=st("true", headless="true"), container={"state": "RUNNING"}, bridge_pid=555)
        self.assertIn("headless", info["display"])

    def test_session_up_but_root_service_unreachable(self):
        info, _ = self.collect(session=st(), container=None)
        self.assertIn("not reachable", info["container"])

    def test_exit_codes_and_outputs(self):
        for session, container, code in ((st("true"), {"state": "RUNNING"}, 0), (None, None, 3)):
            args = types.SimpleNamespace(json=True)
            out = io.StringIO()
            with mock.patch.object(rt, "collect_status", return_value=self.collect(session=session, container=container)[0]), \
                    redirect_stdout(out):
                rc = rt.print_status(args)
            self.assertEqual(rc, code)
            self.assertEqual(json.loads(out.getvalue())["session"], "RUNNING" if code == 0 else "STOPPED")
        args = types.SimpleNamespace(json=False)
        out = io.StringIO()
        with mock.patch.object(rt, "collect_status", return_value=self.collect(session=st("true"), container={"state": "RUNNING"})[0]), \
                redirect_stdout(out):
            rt.print_status(args)
        self.assertIn("Session:\tRUNNING", out.getvalue())
        self.assertIn("Android:\tbooted", out.getvalue())


class DBusAdapters(unittest.TestCase):
    def test_container_session_never_activates_the_service(self):
        with mock.patch.object(rt, "system_bus_has", return_value=False), \
                mock.patch.object(rt.tools.helpers.ipc, "DBusContainerService", side_effect=AssertionError("activated!")):
            self.assertIsNone(rt.container_session())

    def test_session_state_converts_and_handles_old_sessions(self):
        class Iface:
            def GetState(self): return {dbus.String("pid"): dbus.String("5"), "headless": "true", "android_ready": "false"}
        with mock.patch.object(rt, "session_bus_has", return_value=True), \
                mock.patch.object(rt.tools.helpers.ipc, "DBusSessionService", return_value=Iface()):
            s = rt.session_state()
        self.assertEqual(s, {"pid": "5", "headless": "true", "android_ready": "false"})
        self.assertIs(type(s["pid"]), str)

        class Old:
            def GetState(self):
                raise dbus.DBusException("no such method", name="org.freedesktop.DBus.Error.UnknownMethod")
        with mock.patch.object(rt, "session_bus_has", return_value=True), \
                mock.patch.object(rt.tools.helpers.ipc, "DBusSessionService", return_value=Old()):
            self.assertEqual(rt.session_state()["android_ready"], "unknown")

    def test_stop_calls_pass_a_long_dbus_timeout(self):
        # the default D-Bus call timeout is 25 s, a container stop can take longer
        iface = mock.MagicMock()
        with mock.patch.object(rt.tools.helpers.ipc, "DBusSessionService", return_value=iface):
            rt.request_session_stop(77)
        iface.Stop.assert_called_once_with(timeout=77)
        iface = mock.MagicMock()
        with mock.patch.object(rt.tools.helpers.ipc, "DBusContainerService", return_value=iface):
            rt.request_container_stop()
        iface.Stop.assert_called_once_with(False, timeout=60)

    def test_no_session_bus_means_no_session(self):
        with mock.patch.object(rt.dbus, "SessionBus", side_effect=dbus.DBusException("no bus")):
            self.assertFalse(rt.session_bus_has("id.waydro.Session"))


if __name__ == "__main__":
    unittest.main()
