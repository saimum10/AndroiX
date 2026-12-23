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


if __name__ == "__main__":
    unittest.main()
