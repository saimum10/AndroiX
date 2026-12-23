"""Phase 8 units: APK reading, the root operations' validation and parsing, the client's decisions.
Binder, D-Bus and lxc-attach are replaced; nothing here touches Android."""
import os
import struct
import sys
import tempfile
import types
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
import _engine  # noqa: F401
import _axml

import dbus

from tools.actions import app_manager, appctl, container_manager, runtime
from tools.helpers import apkinfo, arguments, pm

ns = types.SimpleNamespace

DUMPSYS = """Activity Resolver Table:
  Package [org.other] (9):
    versionCode=1
Packages:
  Package [org.a.b] (1a2b):
    userId=10100
    versionCode=42 minSdk=23 targetSdk=33
    versionName=4.2 beta
    flags=[ SYSTEM HAS_CODE ]
    lastUpdateTime=2026-02-03 04:05:06
    User 0: installed=true
  Package [org.next] (3):
    versionCode=7
Hidden system packages:
  Package [org.a.b] (4):
    versionCode=1
"""


class ApkInfoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "a.apk")

    def test_utf8_utf16_and_blank_attribute_names(self):
        for utf8, blank in ((True, False), (False, False), (True, True)):
            _axml.apk(self.path, package="org.x.y", code=1234, name="3.0", utf8=utf8, blank_names=blank)
            self.assertEqual(apkinfo.read_apk(self.path),
                             {"package": "org.x.y", "version_code": 1234, "version_name": "3.0"})

    def test_split_bundle_garbage_and_truncation_are_refused(self):
        _axml.apk(self.path, split="config.arm64")
        with self.assertRaisesRegex(apkinfo.ApkError, "split APK set"):
            apkinfo.read_apk(self.path)
        with zipfile.ZipFile(self.path, "w") as z:
            z.writestr("base.apk", b"x")
        with self.assertRaisesRegex(apkinfo.ApkError, "bundle"):
            apkinfo.read_apk(self.path)
        Path(self.path).write_bytes(b"not a zip")
        with self.assertRaises(apkinfo.ApkError):
            apkinfo.read_apk(self.path)
        good = _axml.manifest()
        for cut in range(0, len(good) - 1, 7):
            with self.assertRaises(apkinfo.ApkError):
                apkinfo.parse_manifest(good[:cut])

    def test_corrupted_bytes_never_raise_anything_else(self):
        good = _axml.manifest()
        for i in range(0, len(good) - 4, 4):
            bad = good[:i] + struct.pack("<I", 0x7FFFFFF0) + good[i + 4:]
            try:
                apkinfo.parse_manifest(bad)
            except apkinfo.ApkError:
                pass


class PmTests(unittest.TestCase):
    def test_names_that_could_be_options_or_shell_are_refused(self):
        for bad in ("", "-r", "a", "org.x;reboot", "org.x y", "org.x\n", "$(id).b", "a.b/../c"):
            with self.assertRaises(pm.PmError):
                pm.check_package(bad)
        self.assertEqual(pm.check_package("org.fdroid.fdroid"), "org.fdroid.fdroid")
        with self.assertRaises(pm.PmError):
            pm.start_argv("settings:../../x")

    def test_dumpsys_reads_only_the_installed_package_block(self):
        info = pm.parse_dumpsys_package(DUMPSYS, "org.a.b")
        self.assertEqual((info["version_code"], info["version_name"], info["system"], info["last_update"]),
                         (42, "4.2 beta", True, "2026-02-03 04:05:06"))
        self.assertIsNone(pm.parse_dumpsys_package("Unable to find package: org.a.b", "org.a.b"))

    def test_pm_failures_keep_androids_code(self):
        with self.assertRaises(pm.PmError) as c:
            pm.parse_result("Failure [INSTALL_FAILED_OLDER_SDK: Requires newer sdk]\n")
        self.assertEqual(c.exception.code, "INSTALL_FAILED_OLDER_SDK")
        pm.parse_result("Success\n")

    def test_only_regular_files_are_installed(self):
        r, w = os.pipe()
        self.addCleanup(os.close, r)
        self.addCleanup(os.close, w)
        with self.assertRaises(pm.PmError):
            pm.install_fd(None, r, run=self.fail)

    def test_lxc_attach_errors_are_marked_for_fallback(self):
        done = ns(returncode=1, stdout=b"lxc-attach: waydroid: Failed to get init pid")
        with mock.patch.object(pm, "attach_command", return_value=["x"]), \
                mock.patch.object(pm.subprocess, "run", return_value=done):
            with self.assertRaises(pm.PmError) as c:
                pm.run_android(None, ["/system/bin/pm"])
        self.assertEqual(c.exception.code, "EXEC")

    def test_only_the_session_owner_or_root_passes(self):
        manager = container_manager.DbusContainerManager.__new__(container_manager.DbusContainerManager)
        manager.args = ns(session={"user_id": "1000"})
        for uid, allowed in ((1000, True), (0, True), (1001, False)):
            iface = mock.Mock(GetConnectionUnixUser=mock.Mock(return_value=uid))
            with mock.patch.object(container_manager.dbus, "Interface", return_value=iface):
                if allowed:
                    manager._require_owner(":1.5", mock.Mock())
                else:
                    with self.assertRaisesRegex(RuntimeError, "Only the user"):
                        manager._require_owner(":1.5", mock.Mock())


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.lines = []
        self.out = self.lines.append
        for target, value in ((appctl, "ensure_ready"),):
            p = mock.patch.object(target, value, return_value=0)
            p.start()
            self.addCleanup(p.stop)

    def apk(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return _axml.apk(os.path.join(tmp.name, "a.apk"))

    def test_an_old_service_falls_back_to_the_engine_installer(self):
        old = dbus.DBusException("no", name="org.freedesktop.DBus.Error.UnknownMethod")
        cm = mock.Mock()
        cm.PackageOp.side_effect = old
        cm.InstallPackage.side_effect = old
        states = iter([None, {"name": "A"}])          # absent before, present after
        with mock.patch.object(appctl.tools.helpers.ipc, "DBusContainerService", return_value=cm), \
                mock.patch.object(appctl, "binder_info", side_effect=lambda a, p: next(states)), \
                mock.patch.object(app_manager, "install") as upstream:
            rc, _ = appctl.install_apk(ns(), self.apk(), self.out)
        self.assertEqual(rc, 0)
        upstream.assert_called_once()
        self.assertIn("sudo systemctl restart androix-container", "\n".join(self.lines))

    def test_an_android_failure_is_not_retried_elsewhere(self):
        error = appctl.OpError("INSTALL_FAILED_UPDATE_INCOMPATIBLE", "signatures differ")
        with mock.patch.object(appctl, "installed_info", return_value=None), \
                mock.patch.object(appctl, "install_file", side_effect=error), \
                mock.patch.object(app_manager, "install") as upstream:
            rc, text = appctl.install_apk(ns(), self.apk(), self.out)
        self.assertEqual(rc, 1)
        self.assertIn("another key", text)
        upstream.assert_not_called()

    def test_clear_asks_first(self):
        with mock.patch.object(appctl, "package_op") as op, \
                mock.patch.object(appctl, "installed_info", return_value={}):
            self.assertEqual(appctl.clear_data(ns(yes=False), "a.b", self.out, interactive=False), 1)
            self.assertEqual(appctl.clear_data(ns(yes=False), "a.b", self.out, ask=lambda q: "", interactive=True), 1)
            op.assert_not_called()
            self.assertEqual(appctl.clear_data(ns(yes=False), "a.b", self.out, ask=lambda q: "y", interactive=True), 0)
            op.assert_called_once_with("clear", "a.b")

    def test_settings_in_both_window_modes(self):
        for multi, policy in (("false", "immersive.status=*"), ("true", "immersive.full=*")):
            service = mock.Mock()
            service.getprop.return_value = multi
            with mock.patch.object(appctl, "platform", return_value=service), \
                    mock.patch.object(appctl, "awake", mock.MagicMock()), \
                    mock.patch.object(appctl, "package_op") as op, \
                    mock.patch.object(appctl.display, "running_bridge_pid", return_value=None):
                self.assertEqual(appctl.settings_command(ns(page="wifi", package=None), self.out), 0)
            op.assert_called_once_with("start", "settings:wifi")
            service.setprop.assert_called_once_with("waydroid.active_apps", "com.android.settings")
            service.settingsPutString.assert_called_once_with(2, "policy_control", policy)

    def test_open_always_notifies_even_on_a_crash(self):
        with mock.patch.object(appctl, "notify") as notify, \
                mock.patch.object(appctl, "install_apk", side_effect=RuntimeError("no X display")):
            self.assertEqual(appctl.open_apks(ns(FILES=["/x.apk"]), self.out), 1)
        self.assertEqual(notify.call_args[0], ("AndroiX could not install the app", "no X display"))


class StartingTests(unittest.TestCase):
    def test_ensure_ready_starts_only_when_allowed(self):
        with mock.patch.object(runtime, "session_state", return_value=None), \
                mock.patch.object(runtime, "start", return_value=0) as start:
            self.assertEqual(appctl.ensure_ready(ns(), lambda *_: None, autostart=False), 3)
            start.assert_not_called()
            self.assertEqual(appctl.ensure_ready(ns(), lambda *_: None), 0)
            start.assert_called_once()

    def test_launch_without_a_session_uses_androix_start_not_the_wayland_path(self):
        for rc, launched in ((0, 1), (2, 0)):
            now = mock.Mock()
            with mock.patch.object(app_manager.tools.helpers.ipc, "DBusSessionService",
                                   side_effect=dbus.DBusException("down")), \
                    mock.patch.object(runtime, "start", return_value=rc) as start:
                app_manager.maybeLaunchLater(ns(), now)
            start.assert_called_once()
            self.assertEqual(now.call_count, launched)


class CliTests(unittest.TestCase):
    def parse(self, *argv):
        with mock.patch.object(sys, "argv", ["androix", *argv]):
            return arguments()

    def test_new_commands(self):
        self.assertTrue(self.parse("app", "clear", "a.b", "-y").yes)
        self.assertEqual(self.parse("app", "open", "a.apk", "b.apk").FILES, ["a.apk", "b.apk"])
        self.assertTrue(self.parse("app", "list", "--user").user)
        self.assertEqual(self.parse("settings").page, "main")
        self.assertEqual(self.parse("settings", "wifi").page, "wifi")
        self.assertEqual(self.parse("launcher").launcher_action, "show")


if __name__ == "__main__":
    unittest.main()
