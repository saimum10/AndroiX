import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent


def read(name):
    return (ROOT / name).read_text()


class Packaging(unittest.TestCase):
    def test_control(self):
        text = read("debian/control")
        for want in ("Package: androix", "Conflicts: waydroid", "${shlibs:Depends}",
                     "python3-gbinder", "gir1.2-adw-1"):
            self.assertIn(want, text)

    def test_user_units_not_enabled_globally(self):
        self.assertIn("override_dh_installsystemduser:", read("debian/rules"))

    def test_old_postinst_gone(self):
        self.assertFalse((ROOT / "debian/waydroid.postinst").exists())
        self.assertIn("androix upgrade -o", read("debian/androix.postinst"))

    def test_fresh_install_does_not_run_upgrade(self):
        text = read("debian/androix.postinst")
        self.assertIn("-f /var/lib/waydroid/waydroid.cfg", text)
        self.assertLess(text.index("#DEBHELPER#"), text.index("androix upgrade -o"))

    def test_purge_never_deletes_user_data(self):
        text = read("debian/androix.postrm")
        for want in ("/proc/self/mountinfo", "! -name data", "--one-file-system", "#DEBHELPER#"):
            self.assertIn(want, text)
        self.assertNotIn('rm -rf "$WORK"', text)

    def test_desktop_unit_has_no_ordering_cycle(self):
        self.assertIn("After=androix-bridge.service dbus.socket graphical-session.target\n", read("systemd/androix-desktop.service"))

    def test_python_abi_is_pinned(self):
        self.assertIn("${androix:PythonABI}", read("debian/control"))
        self.assertIn("-Vandroix:PythonABI=", read("debian/rules"))


if __name__ == "__main__":
    unittest.main()
