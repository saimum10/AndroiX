"""The small changes AndroiX makes inside the Waydroid engine (Phase 3)."""
import logging
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import _engine  # noqa: F401
import tools.config
import tools.actions.session_manager as sm
import tools.actions.container_manager as cm
import tools.helpers.lxc as lxc
from tools import helpers

ROOT = Path(__file__).resolve().parents[1]


class Headless(unittest.TestCase):
    def test_is_headless(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ANDROIX_HEADLESS", None)
            self.assertFalse(sm.is_headless(types.SimpleNamespace()))
            self.assertTrue(sm.is_headless(types.SimpleNamespace(headless=True)))
        with mock.patch.dict(os.environ, {"ANDROIX_HEADLESS": "1"}):
            self.assertTrue(sm.is_headless(types.SimpleNamespace(headless=False)))
        with mock.patch.dict(os.environ, {"ANDROIX_HEADLESS": "0"}):
            self.assertFalse(sm.is_headless(types.SimpleNamespace(headless=False)))


class SessionStart(unittest.TestCase):
    """session_manager.start(): everything that talks to D-Bus/GLib/the container is replaced."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.defaults = dict(tools.config.session_defaults,
                             xdg_runtime_dir=self.tmp.name, wayland_display="None",
                             waydroid_data=self.tmp.name + "/data", xdg_data_home=self.tmp.name)
        self.container = mock.MagicMock()
        self.patches = [
            mock.patch.object(tools.config, "session_defaults", self.defaults),
            mock.patch.object(sm.dbus, "SessionBus", mock.MagicMock()),
            mock.patch.object(sm.dbus.service, "BusName", mock.MagicMock()),
            mock.patch.object(sm.dbus, "SessionBus", mock.MagicMock()),
            mock.patch.object(sm.GLib, "MainLoop", mock.MagicMock()),
            mock.patch.object(sm.GLib, "unix_signal_add", mock.MagicMock()),
            mock.patch.object(sm.tools.helpers.props, "host_get", return_value=""),
            mock.patch.object(sm.tools.helpers.ipc, "DBusContainerService", return_value=self.container),
            mock.patch.object(sm.services.user_manager, "start", mock.MagicMock()),
            mock.patch.object(sm.services.clipboard_manager, "start", mock.MagicMock()),
            mock.patch.object(sm.services.notification_manager, "start", mock.MagicMock()),
            mock.patch.object(sm, "service", mock.MagicMock()),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def start_with_density(self, value):
        (Path(self.tmp.name) / "wayland-0").touch()
        env = {} if value is None else {"ANDROIX_LCD_DENSITY": value}
        with mock.patch.dict(os.environ, env):
            if value is None:
                os.environ.pop("ANDROIX_LCD_DENSITY", None)
            os.environ.pop("GRID_UNIT_PX", None)
            sm.start(types.SimpleNamespace())
        return self.container.Start.call_args.args[0]["lcd_density"]

    def test_androix_lcd_density_reaches_the_container(self):
        self.assertEqual(self.start_with_density("240"), "240")
        self.assertEqual(self.start_with_density("640"), "640")

    def test_bad_density_values_are_ignored(self):
        for bad in ("", "abc", "12", "5000", "-240", "2.5"):
            self.assertEqual(self.start_with_density(bad), "0", bad)      # upstream default: engine decides
        self.assertEqual(self.start_with_density(None), "0")

    def test_without_display_socket_fails_and_points_to_headless(self):
        args = types.SimpleNamespace()
        with self.assertLogs(level="ERROR") as logs, self.assertRaises(SystemExit) as e:
            sm.start(args)
        self.assertEqual(e.exception.code, 1)
        self.assertIn("--headless", "\n".join(logs.output))
        self.assertIn("androix start", "\n".join(logs.output))
        self.container.Start.assert_not_called()

    def test_with_display_socket_behaves_like_upstream(self):
        (Path(self.tmp.name) / "wayland-0").touch()
        args = types.SimpleNamespace()
        sm.start(args)
        session = self.container.Start.call_args.args[0]
        self.assertEqual(session["headless"], "false")
        self.assertEqual(session["wayland_display"], "wayland-0")
        self.assertFalse(args.headless)
        self.assertFalse(args.android_ready)

    def test_headless_needs_no_socket_and_tells_the_container(self):
        args = types.SimpleNamespace(headless=True)
        sm.start(args)
        session = self.container.Start.call_args.args[0]
        self.assertEqual(session["headless"], "true")
        self.assertTrue(args.headless)
        sm.service.assert_called_once()

    def test_container_not_reachable_is_a_failing_exit_code(self):
        import dbus
        self.container.Start.side_effect = dbus.DBusException("x", name="org.freedesktop.DBus.Error.ServiceUnknown")
        with self.assertRaises(SystemExit) as e:
            sm.start(types.SimpleNamespace(headless=True))
        self.assertEqual(e.exception.code, 1)  # upstream exited 0 here

    def test_get_state_reports_headless_and_readiness(self):
        obj = object.__new__(sm.DbusSessionManager)
        obj.args = types.SimpleNamespace(headless=True, android_ready=False)
        state = sm.DbusSessionManager.GetState(obj)
        self.assertEqual((state["headless"], state["android_ready"]), ("true", "false"))
        self.assertEqual(state["pid"], str(os.getpid()))
        obj.args.android_ready = True
        self.assertEqual(sm.DbusSessionManager.GetState(obj)["android_ready"], "true")
        obj.args = types.SimpleNamespace()  # session of a code path that never set the flags
        self.assertEqual(sm.DbusSessionManager.GetState(obj)["headless"], "false")

    def test_user_manager_sets_the_readiness_flag(self):
        text = (ROOT / "tools/services/user_manager.py").read_text()
        self.assertIn("args.android_ready = True", text)
        self.assertLess(text.index('"Android with user {} is ready"'), text.index("args.android_ready = True"))


class LxcSessionConfig(unittest.TestCase):
    def generate(self, headless):
        with tempfile.TemporaryDirectory() as work:
            args = types.SimpleNamespace(work=work)
            session = {"xdg_runtime_dir": "/run/user/1000", "wayland_display": "wayland-0",
                       "pulse_runtime_path": "/run/user/1000/pulse", "waydroid_data": "/home/u/.local/share/waydroid/data",
                       "user_id": "1000", "headless": "true" if headless else "false"}
            with mock.patch.object(lxc.tools.helpers.run, "user", return_value=0):
                lxc.generate_session_lxc_config(args, session)
            return Path(work, "config_session").read_text().splitlines()

    def test_normal_session_binds_wayland_and_pulse_as_before(self):
        lines = self.generate(False)
        wl = [line for line in lines if "wayland" in line]
        self.assertEqual(wl, ["lxc.mount.entry = /run/user/1000/wayland-0 run/xdg/wayland-0 none rbind,create=file 0 0"])
        pulse = [line for line in lines if "pulse" in line]
        self.assertEqual(pulse, ["lxc.mount.entry = /run/user/1000/pulse/native run/xdg/pulse/native none rbind,create=file 0 0"])

    def test_the_bridge_socket_is_mounted_where_android_expects_wayland_0(self):
        with tempfile.TemporaryDirectory() as work:
            args = types.SimpleNamespace(work=work)
            session = {"xdg_runtime_dir": "/run/user/1000", "wayland_display": "androix-0",
                       "pulse_runtime_path": "/run/user/1000/pulse", "waydroid_data": "/home/u/data",
                       "user_id": "1000", "headless": "false"}
            with mock.patch.object(lxc.tools.helpers.run, "user", return_value=0):
                lxc.generate_session_lxc_config(args, session)
            lines = Path(work, "config_session").read_text().splitlines()
        self.assertEqual([line for line in lines if "wayland" in line or "androix-0" in line],
                         ["lxc.mount.entry = /run/user/1000/androix-0 run/xdg/wayland-0 none rbind,create=file 0 0"])

    def test_headless_has_no_wayland_bind_and_optional_pulse(self):
        lines = self.generate(True)
        self.assertEqual([line for line in lines if "wayland" in line], [])
        pulse = [line for line in lines if "pulse" in line]
        self.assertEqual(len(pulse), 1)
        self.assertIn("rbind,create=file,optional 0 0", pulse[0])
        self.assertTrue(any(line.endswith("data none rbind 0 0") for line in lines))  # userdata is still bound
        self.assertTrue(any("tmpfs run/xdg" in line or "/run/xdg" in line for line in lines))  # XDG_RUNTIME_DIR mount stays

    def test_old_container_service_without_the_key_means_not_headless(self):
        with tempfile.TemporaryDirectory() as work:
            session = {"xdg_runtime_dir": "/r", "wayland_display": "w", "pulse_runtime_path": "/p",
                       "waydroid_data": "/d", "user_id": "1"}
            with mock.patch.object(lxc.tools.helpers.run, "user", return_value=0):
                lxc.generate_session_lxc_config(types.SimpleNamespace(work=work), session)
            self.assertTrue(any("wayland" in line for line in Path(work, "config_session").read_text().splitlines()))


class ContainerStop(unittest.TestCase):
    def run_stop(self, statuses):
        """statuses: values lxc.status() returns in order (the last one repeats)."""
        seq = list(statuses)
        clock = {"t": 0.0}
        def status(args):
            return seq.pop(0) if len(seq) > 1 else seq[0]
        def mono():
            return clock["t"]
        def sleep(s):
            clock["t"] += s
        patches = [
            mock.patch.object(cm.actions.initializer, "is_initialized", return_value=True),
            mock.patch.object(cm.services.hardware_manager, "stop"),
            mock.patch.object(cm.helpers.lxc, "status", side_effect=status),
            mock.patch.object(cm.helpers.lxc, "stop"),
            mock.patch.object(cm.tools.helpers.run, "user", return_value=0),
            mock.patch.object(cm.helpers.images, "umount_rootfs"),
            mock.patch.object(cm.helpers.mount, "umount_all"),
            mock.patch.object(cm.time, "monotonic", mono),
            mock.patch.object(cm.time, "sleep", sleep),
        ]
        for p in patches:
            p.start()
        try:
            args = types.SimpleNamespace()
            with self.assertLogs(level="DEBUG") as captured:
                cm.stop(args)
                logging.debug("sentinel")  # assertLogs needs at least one record
            return clock["t"], captured.output, cm.helpers.images.umount_rootfs
        finally:
            for p in patches:
                p.stop()

    def test_waits_until_stopped_then_tears_down(self):
        elapsed, logs, umount = self.run_stop(["RUNNING", "RUNNING", "RUNNING", "STOPPED"])
        self.assertLess(elapsed, 5)
        umount.assert_called_once()
        self.assertFalse([line for line in logs if "did not reach STOPPED" in line])

    def test_a_container_that_never_stops_cannot_hang_the_service(self):
        elapsed, logs, umount = self.run_stop(["RUNNING"])
        self.assertGreaterEqual(elapsed, 30)
        self.assertLess(elapsed, 40)
        self.assertTrue([line for line in logs if "did not reach STOPPED within 30 seconds" in line])
        umount.assert_called_once()  # teardown continues

    def test_teardown_errors_are_no_longer_hidden_at_debug_level(self):
        text = (ROOT / "tools/actions/container_manager.py").read_text()
        self.assertIn('logging.warning("Error while stopping container: %s", e)', text)


if __name__ == "__main__":
    unittest.main()


class GpuSoftwareSwitch(unittest.TestCase):
    def test_drm_device_none_means_no_gpu_node(self):
        import tools.helpers.gpu as gpu
        cfg = {"waydroid": {"drm_device": "none"}}
        with mock.patch.object(gpu.tools.config, "load", return_value=cfg), \
                mock.patch.object(gpu, "getKernelDriver") as drv, mock.patch.object(gpu.os.path, "exists") as ex:
            self.assertEqual(gpu.getDriNode(types.SimpleNamespace()), ("", ""))
        drv.assert_not_called()          # no probing of the hardware at all
        ex.assert_not_called()

    def test_other_values_keep_the_upstream_behaviour(self):
        import tools.helpers.gpu as gpu
        cfg = {"waydroid": {"drm_device": "/dev/dri/renderD999"}}
        with mock.patch.object(gpu.tools.config, "load", return_value=cfg):
            with self.assertRaises(OSError):
                gpu.getDriNode(types.SimpleNamespace())


class FullUiHook(unittest.TestCase):
    def test_show_full_ui_is_split_so_the_session_can_call_it_directly(self):
        import tools.actions.app_manager as am
        platform = mock.MagicMock()
        bar = mock.MagicMock()
        with mock.patch.object(am.IPlatform, "get_service", return_value=platform), \
                mock.patch.object(am.IStatusBarService, "get_service", return_value=bar), \
                mock.patch.object(am.time, "sleep"):
            am.showFullUINow(types.SimpleNamespace())
        platform.setprop.assert_called_once_with("waydroid.active_apps", "Waydroid")
        bar.expand.assert_called_once()
        bar.collapse.assert_called_once()
        with mock.patch.object(am, "maybeLaunchLater") as later:
            am.showFullUI(types.SimpleNamespace())
        later.assert_called_once()

    def test_session_start_cli_installs_the_hook_only_when_asked(self):
        text = (ROOT / "tools/__init__.py").read_text()
        self.assertIn('ANDROIX_SHOW_FULL_UI', text)
        self.assertIn("showFullUINow", text)
