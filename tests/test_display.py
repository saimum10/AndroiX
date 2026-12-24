"""Phase 4 Python side: tools/actions/display.py (bridge lifecycle, DPI -> density, reports)."""
import configparser
import io
import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import _engine  # noqa: F401
from tools.actions import display as dp
from tools.actions import runtime as rt


class Clock:
    def __init__(self):
        self.t = 0.0
    def now(self): return self.t
    def sleep(self, s): self.t += s


class StateMixin:
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        (self.tmp / "run").mkdir()
        self._env = mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.tmp / "state"),
                                                 "XDG_RUNTIME_DIR": str(self.tmp / "run")})
        self._env.start()
    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()


class Density(unittest.TestCase):
    def test_table(self):
        for dpi, density in ((96, 160), (120, 200), (144, 240), (168, 280), (192, 320), (288, 480)):
            self.assertEqual(dp.density_for_dpi(dpi), density, dpi)

    def test_clamped_and_robust(self):
        self.assertEqual(dp.density_for_dpi(40), dp.DENSITY_MIN)
        self.assertEqual(dp.density_for_dpi(2000), dp.DENSITY_MAX)
        self.assertEqual(dp.density_for_dpi(0), 160)
        self.assertEqual(dp.density_for_dpi(-5), 160)
        self.assertEqual(dp.density_for_dpi("100"), 168)

    def test_always_a_multiple_of_four_in_range(self):
        for dpi in range(40, 600, 7):
            d = dp.density_for_dpi(dpi)
            self.assertEqual(d % 4, 0)
            self.assertTrue(dp.DENSITY_MIN <= d <= dp.DENSITY_MAX)

    def test_effective_density_precedence(self):
        info = {"dpi": 144}
        self.assertEqual(dp.effective_density({"density": 400}, info, {"ANDROIX_LCD_DENSITY": "200"}), 400)
        self.assertEqual(dp.effective_density({}, info, {"ANDROIX_LCD_DENSITY": "200"}), 200)
        self.assertEqual(dp.effective_density({}, info, {"ANDROIX_LCD_DENSITY": "abc"}), 240)
        self.assertEqual(dp.effective_density({"dpi": 96}, info, {}), 160)
        self.assertEqual(dp.effective_density({}, {}, {}), 160)


class Options(unittest.TestCase):
    def ns(self, **kw):
        return types.SimpleNamespace(**kw)

    def test_defaults(self):
        o = dp.options_from_args(self.ns())
        self.assertEqual(o["present"], "auto")
        self.assertFalse(o["fullscreen"])

    def test_validation(self):
        for kw in (dict(size="12x"), dict(size="axb"), dict(size="8x8"), dict(size="99999x99999"),
                   dict(present="gl"), dict(dpi=10), dict(dpi=1000), dict(density=10), dict(density=9000)):
            with self.assertRaises(dp.DisplayError, msg=str(kw)):
                dp.options_from_args(self.ns(**kw))
        self.assertEqual(dp.parse_size("1280X720"), (1280, 720))

    def test_command_line(self):
        cmd = dp.bridge_command("/x/androix-bridge", {"XDG_RUNTIME_DIR": "/run/u"},
                                {"size": "800x600", "fullscreen": True, "no_show": True, "dpi": 120.0,
                                 "present": "put-image"})
        self.assertEqual(cmd[0], "/x/androix-bridge")
        self.assertEqual(cmd[cmd.index("--socket") + 1], "androix-0")
        self.assertEqual(cmd[cmd.index("--stats-file") + 1], "/run/u/androix-bridge.stats.json")
        for flag in ("--fullscreen", "--no-show"):
            self.assertIn(flag, cmd)
        self.assertEqual(cmd[cmd.index("--size") + 1], "800x600")
        self.assertEqual(cmd[cmd.index("--dpi") + 1], "120.0")
        self.assertEqual(cmd[cmd.index("--present") + 1], "put-image")
        plain = dp.bridge_command("/b", {"XDG_RUNTIME_DIR": "/r"}, {"present": "auto"})
        self.assertNotIn("--present", plain)
        self.assertNotIn("--size", plain)


class FindBinary(StateMixin, unittest.TestCase):
    def make(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\n")
        path.chmod(0o755)

    def test_env_override_and_search_order(self):
        exe = self.tmp / "custom" / "androix-bridge"
        self.make(exe)
        self.assertEqual(dp.find_binary(dp.BRIDGE_NAME, {"ANDROIX_BRIDGE": str(exe)}), str(exe))
        self.assertIsNone(dp.find_binary(dp.BRIDGE_NAME, {"ANDROIX_BRIDGE": str(self.tmp / "nope")}))
        with mock.patch.object(dp, "search_dirs", return_value=[str(self.tmp / "a"), str(self.tmp / "b")]):
            self.make(self.tmp / "b" / "androix-bridge")
            self.assertEqual(dp.find_binary(dp.BRIDGE_NAME, {}), str(self.tmp / "b" / "androix-bridge"))
            self.make(self.tmp / "a" / "androix-bridge")
            self.assertEqual(dp.find_binary(dp.BRIDGE_NAME, {}), str(self.tmp / "a" / "androix-bridge"))
            self.assertIsNone(dp.find_binary(dp.CLIENT_NAME, {}))

    def test_override_does_not_apply_to_the_test_client(self):
        with mock.patch.object(dp, "search_dirs", return_value=[]):
            self.assertIsNone(dp.find_binary(dp.CLIENT_NAME, {"ANDROIX_BRIDGE": "/bin/true"}))

    def test_require_bridge_message(self):
        with mock.patch.object(dp, "find_binary", return_value=None):
            with self.assertRaises(dp.DisplayError) as cm:
                dp.require_bridge()
        self.assertIn("--bridge-dev", str(cm.exception))
        self.assertIn("--headless", str(cm.exception))


class Probe(unittest.TestCase):
    def test_parses_the_bridge_output(self):
        info = {"dpi": 120.0, "mit_shm": {"present": True}}
        run = mock.Mock(return_value=types.SimpleNamespace(returncode=0, stdout=json.dumps(info), stderr=""))
        self.assertEqual(dp.probe({"DISPLAY": ":0"}, bridge="/b", run=run), info)
        self.assertEqual(run.call_args.args[0], ["/b", "--probe"])

    def test_failure_carries_the_bridges_reason(self):
        run = mock.Mock(return_value=types.SimpleNamespace(
            returncode=1, stdout="", stderr="androix-bridge: error: DISPLAY is not set. Start AndroiX from X11\n"))
        with self.assertRaises(dp.DisplayError) as cm:
            dp.probe({}, bridge="/b", run=run)
        self.assertIn("DISPLAY is not set", str(cm.exception))
        self.assertNotIn("androix-bridge: ", str(cm.exception))

    def test_garbage_and_missing_binary(self):
        run = mock.Mock(return_value=types.SimpleNamespace(returncode=0, stdout="not json", stderr=""))
        with self.assertRaises(dp.DisplayError):
            dp.probe({}, bridge="/b", run=run)
        with self.assertRaises(dp.DisplayError):
            dp.probe({}, bridge="/b", run=mock.Mock(side_effect=FileNotFoundError("/b")))


class FakeProc:
    def __init__(self, polls=(None,), pid=321):
        self.polls = list(polls)
        self.pid = pid
        self.returncode = None
        self.terminated = False
    def poll(self):
        v = self.polls.pop(0) if len(self.polls) > 1 else self.polls[0]
        self.returncode = v
        return v
    def terminate(self):
        self.terminated = True


class StartBridge(StateMixin, unittest.TestCase):
    def env(self, **kw):
        e = {"XDG_RUNTIME_DIR": str(self.tmp / "run"), "DISPLAY": ":0"}
        e.update(kw)
        return e

    def test_waits_for_the_socket_and_returns_the_pid(self):
        env = self.env()
        sock = Path(dp.socket_path(env))
        clock = Clock()
        def popen(cmd, **kw):
            popen.cmd, popen.kw = cmd, kw
            return FakeProc()
        def sleep(s):
            clock.sleep(s)
            if clock.t > 0.2:
                sock.touch()
        with mock.patch.object(dp, "require_bridge", return_value="/x/androix-bridge"), \
                mock.patch.object(dp, "running_bridge_pid", return_value=None):
            pid, started = dp.start_bridge(env, {"present": "auto"}, popen=popen, now=clock.now, sleep=sleep)
        self.assertEqual((pid, started), (321, True))
        self.assertTrue(popen.kw["start_new_session"])
        self.assertEqual(popen.kw["env"], env)
        self.assertIn("=== androix-bridge", Path(dp.bridge_log_path()).read_text())
        data = rt.read_runtime_file()
        self.assertEqual((data["bridge_pid"], data["bridge_socket"]), (321, "androix-0"))   # recorded at once

    def test_an_already_running_bridge_is_reused(self):
        popen = mock.Mock()
        with mock.patch.object(dp, "require_bridge", return_value="/b"), \
                mock.patch.object(dp, "running_bridge_pid", return_value=77):
            self.assertEqual(dp.start_bridge(self.env(), {}, popen=popen), (77, False))
        popen.assert_not_called()

    def test_needs_a_display(self):
        with mock.patch.object(dp, "require_bridge", return_value="/b"):
            with self.assertRaises(dp.DisplayError) as cm:
                dp.start_bridge({"XDG_RUNTIME_DIR": str(self.tmp)}, {}, popen=mock.Mock())
        self.assertIn("DISPLAY", str(cm.exception))
        self.assertIn("--headless", str(cm.exception))

    def test_immediate_exit_shows_the_log_tail(self):
        def popen(cmd, stdout=None, **kw):
            stdout.write(b"androix-bridge: error: cannot connect to the X server ':0'\n")
            stdout.flush()
            return FakeProc(polls=[1])
        with mock.patch.object(dp, "require_bridge", return_value="/b"), \
                mock.patch.object(dp, "running_bridge_pid", return_value=None):
            with self.assertRaises(dp.DisplayError) as cm:
                dp.start_bridge(self.env(), {}, popen=popen, now=Clock().now, sleep=Clock().sleep)
        self.assertIn("cannot connect to the X server", str(cm.exception))
        self.assertIn("bridge.log", str(cm.exception))
        self.assertNotIn("bridge_pid", rt.read_runtime_file())        # a dead bridge is not remembered

    def test_timeout_terminates_the_process(self):
        proc = FakeProc()
        clock = Clock()
        with mock.patch.object(dp, "require_bridge", return_value="/b"), \
                mock.patch.object(dp, "running_bridge_pid", return_value=None):
            with self.assertRaises(dp.DisplayError) as cm:
                dp.start_bridge(self.env(), {}, timeout=1, popen=lambda *a, **k: proc, now=clock.now, sleep=clock.sleep)
        self.assertTrue(proc.terminated)
        self.assertIn("did not create", str(cm.exception))
        self.assertNotIn("bridge_pid", rt.read_runtime_file())

    def test_the_record_keeps_other_runtime_keys(self):
        rt.write_runtime_file(headless=False, pid=5)
        dp._record_bridge(9)
        self.assertEqual(rt.read_runtime_file(), {"headless": False, "pid": 5, "bridge_pid": 9, "bridge_socket": "androix-0"})
        dp._forget_bridge()
        self.assertEqual(rt.read_runtime_file(), {"headless": False, "pid": 5})
        dp._forget_bridge()                                               # harmless when nothing is recorded


class StopAndShow(StateMixin, unittest.TestCase):
    def fake_bridge(self):
        exe = self.tmp / "androix-bridge"
        shutil.copy(shutil.which("sleep"), exe)       # a real process whose argv[0] is androix-bridge
        proc = subprocess.Popen([str(exe), "60"])
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        for _ in range(200):                       # wait for exec(): argv[0] changes from python to the copy
            if dp.is_bridge_pid(proc.pid):
                break
            time.sleep(0.01)
        return proc

    def test_stop_terminates_only_a_real_bridge_and_forgets_it(self):
        proc = self.fake_bridge()
        rt.write_runtime_file(headless=False, bridge_pid=proc.pid, bridge_socket="androix-0")
        self.assertEqual(dp.running_bridge_pid(), proc.pid)
        self.assertTrue(dp.stop_bridge())
        self.assertEqual(proc.wait(timeout=5), -signal.SIGTERM)
        self.assertNotIn("bridge_pid", rt.read_runtime_file())
        self.assertEqual(rt.read_runtime_file()["headless"], False)      # other keys survive
        self.assertFalse(dp.stop_bridge())

    def test_a_recycled_pid_is_never_signalled(self):
        rt.write_runtime_file(bridge_pid=os.getpid())      # this python process is not androix-bridge
        kill = mock.Mock()
        self.assertFalse(dp.stop_bridge(kill=kill))
        kill.assert_not_called()
        self.assertIsNone(dp.running_bridge_pid())

    def test_stop_escalates_to_sigkill(self):
        calls = []
        rt.write_runtime_file(bridge_pid=4242)
        clock = Clock()
        with mock.patch.object(dp, "is_bridge_pid", return_value=True):
            dp.stop_bridge(timeout=1, now=clock.now, sleep=clock.sleep, kill=lambda p, s: calls.append(s))
        self.assertEqual(calls, [signal.SIGTERM, signal.SIGKILL])

    def test_show_sends_sigusr1_or_explains(self):
        proc = self.fake_bridge()
        rt.write_runtime_file(bridge_pid=proc.pid)
        sent = []
        self.assertEqual(dp.show_window(kill=lambda p, s: sent.append((p, s))), proc.pid)
        self.assertEqual(sent, [(proc.pid, signal.SIGUSR1)])
        rt.write_runtime_file(headless=True)
        with self.assertRaises(dp.DisplayError):
            dp.show_window()
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(dp.show(types.SimpleNamespace()), rt.EXIT_FAIL)
        self.assertIn("no androix-bridge is running", out.getvalue())


class Reports(StateMixin, unittest.TestCase):
    def sysfs(self):
        root = self.tmp / "drm"
        for name, vendor, driver in (("renderD128", "0x8086", "i915"), ("renderD129", "0x10de", "nvidia"),
                                     ("renderD130", "0x9999", "foo")):
            dev = root / name / "device"
            dev.mkdir(parents=True)
            (dev / "vendor").write_text(vendor + "\n")
            os.symlink("/sys/bus/pci/drivers/" + driver, dev / "driver")
        (root / "card0").mkdir()
        return str(root)

    def test_gpu_devices(self):
        devs = dp.gpu_devices(self.sysfs())
        self.assertEqual([(d["node"], d["vendor"], d["driver"]) for d in devs], [
            ("/dev/dri/renderD128", "Intel", "i915"), ("/dev/dri/renderD129", "NVIDIA", "nvidia"),
            ("/dev/dri/renderD130", "0x9999", "foo")])
        self.assertEqual(dp.gpu_devices(str(self.tmp / "nothing")), [])

    def test_acceleration_report_is_honest(self):
        text = "\n".join(dp.acceleration_report([], {"present_mode": "shm-fd"}))
        self.assertIn("none (Android renders in software)", text)
        self.assertIn("without a copy", text)                  # the zero-copy path is described
        self.assertNotIn("linux-dmabuf", text)                 # not claimed unless the bridge says so
        live = "\n".join(dp.acceleration_report([], {"gpu": {"dmabuf": True, "node": "/dev/dri/renderD128"}}))
        self.assertIn("not zero-copy", live)
        self.assertIn("not measured: GPU load", text)
        gpu = "\n".join(dp.acceleration_report([{"node": "/dev/dri/renderD128", "vendor": "Intel", "driver": "i915"}], None))
        self.assertIn("renderD128", gpu)
        self.assertNotIn("bridge -> X11", gpu)       # nothing claimed without a running bridge

    def stats(self):
        return {"fps": 59.9, "commit_fps": 60.1, "dropped": 3, "stalls": 0, "bridge_cpu_percent": 0.8,
                "xserver_roundtrip_ms_avg": 1.2, "dpi": 144.0, "dpi_source": "Xft.dpi", "present_mode": "shm-fd",
                "window": {"width": 1280, "height": 720, "mapped": True, "fullscreen": False},
                "bound_globals": {"wl_shm": {"version": 1, "binds": 1}, "xdg_wm_base": {"version": 5, "binds": 1}}}

    def test_status_when_running(self):
        Path(dp.stats_path(os.environ)).write_text(json.dumps(self.stats()))
        out = io.StringIO()
        with mock.patch.object(dp, "running_bridge_pid", return_value=99), \
                mock.patch.object(dp, "find_binary", return_value="/b"), \
                mock.patch.object(dp, "gpu_devices", return_value=[]):
            rc = dp.print_status(types.SimpleNamespace(json=False), out=out.write)
        text = out.getvalue()
        self.assertEqual(rc, rt.EXIT_OK)
        self.assertIn("running (pid 99)", text)
        self.assertIn("1280x720", text)
        self.assertIn("59.9 fps presented", text)
        self.assertIn("Android density 240", text)
        self.assertIn("wl_shm", text)

    def test_status_variants_and_exit_codes(self):
        with mock.patch.object(dp, "running_bridge_pid", return_value=None), \
                mock.patch.object(dp, "gpu_devices", return_value=[]):
            with mock.patch.object(dp, "find_binary", return_value=None):
                out = io.StringIO()
                self.assertEqual(dp.print_status(types.SimpleNamespace(json=False), out=out.write), rt.EXIT_NOT_RUNNING)
                self.assertIn("not installed", out.getvalue())
            with mock.patch.object(dp, "find_binary", return_value="/b"):
                out = io.StringIO()
                dp.print_status(types.SimpleNamespace(json=False), out=out.write)
                self.assertIn("not running", out.getvalue())
                out = io.StringIO()
                dp.print_status(types.SimpleNamespace(json=True), out=out.write)
                data = json.loads(out.getvalue())
                self.assertFalse(data["bridge_running"])
                self.assertIn("acceleration", data)

    def test_stale_stats_are_not_reported_without_a_bridge(self):
        Path(dp.stats_path(os.environ)).write_text(json.dumps(self.stats()))
        with mock.patch.object(dp, "running_bridge_pid", return_value=None), \
                mock.patch.object(dp, "find_binary", return_value="/b"), \
                mock.patch.object(dp, "gpu_devices", return_value=[]):
            self.assertIsNone(dp.status_info()["stats"])

    def test_read_stats_tolerates_garbage_and_absence(self):
        self.assertIsNone(dp.read_stats())
        Path(dp.stats_path(os.environ)).write_text("{broken")
        self.assertIsNone(dp.read_stats())
        self.assertIsNone(dp.read_stats({}))

    def test_probe_printout(self):
        info = {"display": ":0", "screen_width": 1920, "screen_height": 1080, "refresh_hz": 60.0, "dpi": 192.0,
                "dpi_source": "Xft.dpi", "mit_shm": {"present": True, "version": "1.2", "fd_passing_version": True},
                "window_manager": "Mutter"}
        out = io.StringIO()
        with mock.patch.object(dp, "probe", return_value=info):
            dp.print_probe(types.SimpleNamespace(json=False), out=out.write)
        text = out.getvalue()
        self.assertIn("Android density 320", text)
        self.assertIn("fd passing (zero-copy) possible", text)
        info["mit_shm"] = {"present": False}
        out = io.StringIO()
        with mock.patch.object(dp, "probe", return_value=info):
            dp.print_probe(types.SimpleNamespace(json=False), out=out.write)
        self.assertIn("missing", out.getvalue())
        self.assertIn("put-image fallback", out.getvalue())


class SoftwareRender(StateMixin, unittest.TestCase):
    def run_cmd(self, mode, current=None, euid=0):
        cfg = configparser.ConfigParser()
        cfg["waydroid"] = {"vendor_type": "MAINLINE"}
        if current:
            cfg["waydroid"]["drm_device"] = current
        saved = []
        out = io.StringIO()
        with mock.patch.object(dp.tools.config, "load", return_value=cfg), \
                mock.patch.object(dp.tools.config, "save", side_effect=lambda a, c: saved.append(dict(c["waydroid"]))), \
                mock.patch.object(dp.os, "geteuid", return_value=euid):
            rc = dp.software_render(types.SimpleNamespace(mode=mode), out=out.write)
        return rc, saved, out.getvalue()

    def test_on_off_status(self):
        rc, saved, _ = self.run_cmd("on")
        self.assertEqual(saved[-1]["drm_device"], "none")
        rc, saved, _ = self.run_cmd("off", current="none")
        self.assertNotIn("drm_device", saved[-1])
        rc, saved, out = self.run_cmd("status", current="none")
        self.assertEqual(saved, [])
        self.assertIn("forced", out)

    def test_off_keeps_a_user_chosen_node(self):
        _, saved, _ = self.run_cmd("off", current="/dev/dri/renderD129")
        self.assertEqual(saved[-1]["drm_device"], "/dev/dri/renderD129")

    def test_changing_needs_root_but_status_does_not(self):
        with self.assertRaises(RuntimeError) as cm:
            self.run_cmd("on", euid=1000)
        self.assertIn("sudo androix display software-render on", str(cm.exception))
        self.assertEqual(self.run_cmd("status", euid=1000)[0], rt.EXIT_OK)


class Dispatch(unittest.TestCase):
    def test_unknown_subaction_prints_help_hint(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(dp.dispatch(types.SimpleNamespace(subaction=None)), rt.EXIT_OK)
        self.assertIn("androix display -h", out.getvalue())

    def test_display_errors_become_messages_and_exit_1(self):
        out = io.StringIO()
        with mock.patch.object(dp, "probe", side_effect=dp.DisplayError("no X")), redirect_stdout(out):
            rc = dp.dispatch(types.SimpleNamespace(subaction="probe", json=False))
        self.assertEqual(rc, rt.EXIT_FAIL)
        self.assertIn("Error: no X", out.getvalue())


if __name__ == "__main__":
    unittest.main()
