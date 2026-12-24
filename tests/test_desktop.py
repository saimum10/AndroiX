"""Phase 10: app .desktop entries, autostart, the CLI and the session hooks. No binder or Android."""
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
import _engine  # noqa: F401
from _engine import ROOT, subprocess_env

from gi.repository import GLib

from tools.actions import appctl, desktopctl
from tools.helpers import arguments, desktop
from tools.services import notification_manager, user_manager

LAUNCH = ["android.intent.category.LAUNCHER"]


def app(package, name="App", categories=LAUNCH):
    return {"packageName": package, "name": name, "categories": categories}


def keys(path):
    k = GLib.KeyFile()
    k.load_from_file(str(path), GLib.KeyFileFlags.NONE)
    return k


class Entries(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_entry_has_launch_icon_and_wm_class(self):
        self.assertEqual(desktop.update_entry(self.dir, "/icons", app("org.a.b", "A & B")), "written")
        k = keys(self.dir / "waydroid.org.a.b.desktop")
        self.assertEqual(k.get_string("Desktop Entry", "Name"), "A & B")
        self.assertEqual(k.get_string("Desktop Entry", "Exec"), "androix app launch org.a.b")
        self.assertEqual(k.get_string("Desktop Entry", "TryExec"), "androix")
        self.assertEqual(k.get_string("Desktop Entry", "Icon"), "/icons/org.a.b.png")
        self.assertEqual(k.get_string("Desktop Entry", "StartupWMClass"), "waydroid.org.a.b")

    def test_wm_class_is_what_the_bridge_sets(self):
        self.assertIn('memcpy(out->klass, "waydroid.", 9)', (ROOT / "bridge/src/winmap.c").read_text())

    def test_user_edit_survives_and_lists_are_not_duplicated(self):
        desktop.update_entry(self.dir, "/i", app("com.android.settings"))
        path = self.dir / "waydroid.com.android.settings.desktop"
        self.assertTrue(keys(path).get_boolean("Desktop Entry", "NoDisplay"))
        path.write_text(path.read_text().replace("NoDisplay=true", "NoDisplay=false"))
        desktop.update_entry(self.dir, "/i", app("com.android.settings"))
        self.assertFalse(keys(path).get_boolean("Desktop Entry", "NoDisplay"))
        self.assertEqual(keys(path).get_string_list("Desktop Entry", "Actions"), ["app-settings"])

    def test_hostile_package_names_are_refused(self):
        for bad in ("../../x", "a b", "a;rm", "a\nExec=sh", "", None):
            self.assertIsNone(desktop.update_entry(self.dir, "/i", app(bad)), bad)
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_sync_adds_removes_and_ignores_an_empty_answer(self):
        (self.dir / "other.desktop").write_text("x")
        self.assertEqual(desktop.sync(self.dir, "/i", [app("a.one"), app("a.two")]), (2, 0))
        self.assertEqual(desktop.sync(self.dir, "/i", []), (0, 0))
        self.assertEqual(desktop.installed_packages(self.dir), ["a.one", "a.two"])
        self.assertEqual(desktop.sync(self.dir, "/i", [app("a.one")]), (1, 1))
        self.assertEqual(desktop.sync(self.dir, "/i", [app("a.one", categories=[])]), (0, 1))
        self.assertTrue((self.dir / "other.desktop").exists())

    def test_read_entries(self):
        desktop.sync(self.dir, "/i", [app("z.z", "apple"), app("a.a", "Zed"), app("com.android.settings", "S")])
        self.assertEqual([e["name"] for e in desktop.read_entries(self.dir)], ["apple", "S", "Zed"])
        self.assertEqual([e["hidden"] for e in desktop.read_entries(self.dir)], [False, True, False])

    def test_autostart(self):
        self.assertFalse(desktop.autostart_enabled(self.dir))
        desktop.set_autostart(True, self.dir)
        self.assertTrue(desktop.autostart_enabled(self.dir))
        path = desktop.autostart_path(self.dir)
        self.assertIn("Exec=androix start\n", path.read_text())
        path.write_text(path.read_text() + "Hidden=true\n")      # disabled by a desktop tool
        self.assertFalse(desktop.autostart_enabled(self.dir))
        desktop.set_autostart(False, self.dir)
        desktop.set_autostart(False, self.dir)
        self.assertFalse(path.exists())


class SessionHooks(unittest.TestCase):
    """user_manager with the binder services replaced: unlock, install, uninstall."""

    def test_callbacks_keep_the_entries_in_step(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = {"xdg_data_home": tmp, "waydroid_user_state": tmp, "waydroid_data": tmp + "/data"}
            service = mock.Mock()
            service.getAppsInfo.return_value = [app("a.one")]
            service.getAppInfo.return_value = app("a.two")
            seen = []

            def add_service(args, unlocked, changed):
                apps = Path(tmp) / "applications"
                unlocked(0)
                seen.append(desktop.installed_packages(apps))
                changed(user_manager.IUserMonitor.PACKAGE_ADDED, "a.two", 0)
                seen.append(desktop.installed_packages(apps))
                changed(user_manager.IUserMonitor.PACKAGE_REMOVED, "a.two", 0)
                seen.append(desktop.installed_packages(apps))
                user_manager.stopping = True

            args = types.SimpleNamespace()
            with mock.patch.object(user_manager.IUserMonitor, "add_service", add_service), \
                    mock.patch.object(user_manager.IPlatform, "get_service", return_value=service), \
                    mock.patch.object(user_manager.tools.config, "load",
                                      return_value={"waydroid": {"auto_adb": "False"}}):
                user_manager.start(args, session)
                args.user_manager.join(10)
            self.assertEqual(seen, [["a.one"], ["a.one", "a.two"], ["a.one"]])

    def test_notifications_group_under_the_app_or_androix(self):
        with tempfile.TemporaryDirectory() as tmp:
            desktop.update_entry(tmp, "/i", app("a.one"))
            self.assertEqual(notification_manager.desktop_entry_of(tmp, "a.one"), "waydroid.a.one")
            self.assertEqual(notification_manager.desktop_entry_of(tmp, "android"), "AndroiX")


class Command(unittest.TestCase):
    def cli(self, *argv, **env):
        return subprocess.run([sys.executable, str(ROOT / "waydroid.py"), *argv], capture_output=True, text=True,
                              env={**os.environ, **subprocess_env(), **env}, timeout=60)

    def test_real_cli_autostart_and_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"XDG_CONFIG_HOME": tmp + "/c", "XDG_DATA_HOME": tmp + "/d", "HOME": tmp}
            self.assertIn("Autostart: on", self.cli("desktop", "autostart", "on", **env).stdout)
            self.assertIn("Autostart: on", self.cli("desktop", "autostart", **env).stdout)
            self.assertIn("Autostart: off", self.cli("desktop", "autostart", "off", **env).stdout)
            os.makedirs(tmp + "/d/applications")
            desktop.update_entry(tmp + "/d/applications", "/i", app("a.one", "One"))
            self.assertIn("a.one\tOne", self.cli("desktop", "list", **env).stdout)

    def test_parser(self):
        with mock.patch.object(sys, "argv", ["androix", "desktop", "autostart", "on"]):
            self.assertEqual(arguments().state, "on")

    def test_sync_needs_a_running_session_and_reports_counts(self):
        out = []
        with mock.patch.object(appctl, "ensure_ready", return_value=appctl.NOT_RUNNING):
            self.assertEqual(desktopctl.sync(None, out.append), appctl.NOT_RUNNING)
        service = mock.Mock()
        service.getAppsInfo.return_value = [app("a.one")]
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(appctl, "ensure_ready", return_value=appctl.OK), \
                mock.patch.object(appctl, "awake", mock.MagicMock()), \
                mock.patch.object(appctl, "platform", return_value=service), \
                mock.patch.object(desktopctl, "apps_dir", return_value=tmp):
            self.assertEqual(desktopctl.sync(None, out.append), appctl.OK)
        self.assertEqual(out[-1], "Desktop entries: 1 written, 0 removed.")


if __name__ == "__main__":
    unittest.main()
