"""`make install` must produce the AndroiX layout (command, unit, D-Bus, desktop files, icon)."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class InstallLayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.dest = Path(cls._tmp.name)
        for target in ("install", "install_apparmor"):
            r = subprocess.run(["make", "-C", str(ROOT), target, f"DESTDIR={cls.dest}", "ICON_SRC=/nonexistent/icon.png"],
                               capture_output=True, text=True)
            assert r.returncode == 0, r.stdout + r.stderr

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_command_is_androix_and_waydroid_is_not_installed(self):
        link = self.dest / "usr/bin/androix"
        self.assertTrue(link.is_symlink())
        self.assertEqual(os.readlink(link), "../lib/androix/waydroid.py")
        self.assertTrue((self.dest / "usr/lib/androix/waydroid.py").is_file())
        self.assertFalse((self.dest / "usr/bin/waydroid").exists())
        self.assertFalse((self.dest / "usr/lib/waydroid").exists())

    def test_systemd_unit_and_dbus_activation(self):
        unit = (self.dest / "usr/lib/systemd/system/androix-container.service").read_text()
        self.assertIn("ExecStart=/usr/bin/androix container start", unit)
        self.assertFalse((self.dest / "usr/lib/systemd/system/waydroid-container.service").exists())
        dbus = (self.dest / "usr/share/dbus-1/system-services/id.waydro.Container.service").read_text()
        self.assertIn("Exec=/usr/bin/androix container start", dbus)
        self.assertIn("SystemdService=androix-container.service", dbus)
        user_unit = (self.dest / "usr/lib/systemd/user/androix-session.service").read_text()
        self.assertIn("ExecStart=/usr/bin/androix session start", user_unit)
        for name in ("androix-desktop.service", "androix-bridge.service"):
            self.assertTrue((self.dest / "usr/lib/systemd/user" / name).is_file(), name)
        self.assertIn("KillMode=mixed", unit)
        self.assertIn("ExecStopPost=-/usr/bin/androix container stop", unit)

    def test_the_bridge_is_installed_where_python_looks_for_it_when_it_was_built(self):
        exe = self.dest / "usr/lib/androix/bin/androix-bridge"
        if (ROOT / "build/bridge/androix-bridge").exists():
            self.assertTrue(os.access(exe, os.X_OK))
            self.assertTrue(os.access(self.dest / "usr/lib/androix/bin/androix-test-client", os.X_OK))
        else:
            self.assertFalse(exe.exists())      # `make install` without a build must still succeed

    def test_desktop_integration_is_branded_and_commands_use_androix(self):
        apps = sorted((self.dest / "usr/share/applications").glob("*.desktop"))
        self.assertEqual([p.name for p in apps], ["AndroiX.desktop", "androix.app.install.desktop", "androix.market.desktop",
                                                  "id.androix.Manager.desktop"])
        for desktop in apps:
            text = desktop.read_text()
            self.assertNotIn("aydroid", text, desktop.name)
            for line in text.splitlines():
                if line.startswith("Exec="):
                    self.assertTrue(line.startswith("Exec=androix"), line)
        opener = (self.dest / "usr/share/applications/androix.app.install.desktop").read_text()
        self.assertIn("Exec=androix app open %F", opener)
        self.assertIn("MimeType=application/vnd.android.package-archive", opener)
        self.assertTrue((self.dest / "etc/xdg/menus/applications-merged/androix.menu").is_file())
        self.assertTrue((self.dest / "usr/share/desktop-directories/androix.directory").is_file())

    def test_icon_fallback_svg_and_metainfo_not_shipped(self):  # no icon.png -> bundled svg (icon.png: see test_icon.py)
        self.assertTrue((self.dest / "usr/share/icons/hicolor/scalable/apps/androix.svg").is_file())
        self.assertFalse((self.dest / "usr/share/icons/hicolor/512x512").exists())
        self.assertEqual(list(self.dest.rglob("*.metainfo.xml")), [])
        self.assertFalse((self.dest / "usr/lib/androix/data/AppIcon.png").exists())

    def test_polkit_text_is_branded(self):
        policy = (self.dest / "usr/share/polkit-1/actions/id.waydro.Container.policy").read_text()
        self.assertIn("<vendor>AndroiX</vendor>", policy)
        self.assertIn("Initialize AndroiX", policy)
        self.assertIn('action id="id.waydro.Initializer.Init"', policy)  # id is used by the engine, must not change

    def test_engine_python_compiles(self):
        r = subprocess.run(["python3", "-m", "compileall", "-q", str(self.dest / "usr/lib/androix")],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_user_manager_writes_androix_commands(self):
        text = (ROOT / "tools/helpers/desktop.py").read_text()
        self.assertIn('f"androix app launch {package}"', text)
        self.assertNotIn('"waydroid app', text)

    def test_cli_prog_name(self):
        self.assertIn('prog="androix"', (ROOT / "tools/helpers/arguments.py").read_text())


if __name__ == "__main__":
    unittest.main()
