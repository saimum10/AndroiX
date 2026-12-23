"""The app icon is `icon.png` from the repository root, scaled into the hicolor theme as `androix`."""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/install-icons.py"

try:
    from PIL import Image
except ImportError:  # pragma: no cover
    Image = None


def make_icon(path, w, h, margin=50):
    """Non-square RGBA picture: transparent margin around an opaque red rectangle."""
    im = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    for x in range(margin, w - margin):
        for y in range(margin, h - margin):
            im.putpixel((x, y), (220, 30, 30, 255))
    im.save(path)


def hicolor(dest, size):
    return Path(dest) / "hicolor" / f"{size}x{size}" / "apps" / "androix.png"


@unittest.skipUnless(Image, "Pillow (python3-pil) not installed")
class IconScriptTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def run_script(self, src, dest, **kw):
        return subprocess.run([sys.executable, str(SCRIPT), "--src", str(src), "--dest", str(dest)],
                              capture_output=True, text=True, **kw)

    def check_outputs(self, dest, sizes):
        for size in sizes:
            p = hicolor(dest, size)
            self.assertTrue(p.is_file(), p)
            with Image.open(p) as im:
                self.assertEqual(im.size, (size, size))
                self.assertEqual(im.mode, "RGBA")
                self.assertLessEqual(im.getpixel((0, 0))[3], 8, "corner must stay (almost) transparent")
                self.assertEqual(im.getpixel((size // 2, size // 2))[:3], (220, 30, 30))

    def test_non_square_icon_becomes_square_sizes(self):
        src = self.tmp / "icon.png"
        make_icon(src, 600, 800)  # content 500x700 -> square canvas 761 px -> all sizes up to 512
        r = self.run_script(src, self.tmp / "icons")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.check_outputs(self.tmp / "icons", (16, 22, 24, 32, 48, 64, 96, 128, 192, 256, 512))

    def test_no_upscaling_of_small_icons(self):
        src = self.tmp / "icon.png"
        make_icon(src, 40, 40, margin=4)  # canvas 33 px
        r = self.run_script(src, self.tmp / "icons")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(hicolor(self.tmp / "icons", 32).is_file())
        self.assertFalse(hicolor(self.tmp / "icons", 48).exists())

    def test_rejects_non_png_and_missing_file(self):
        bad = self.tmp / "icon.png"
        bad.write_text("not a png")
        self.assertNotEqual(self.run_script(bad, self.tmp / "o").returncode, 0)
        self.assertNotEqual(self.run_script(self.tmp / "missing.png", self.tmp / "o").returncode, 0)

    @unittest.skipUnless(shutil.which("convert") or shutil.which("magick"), "ImageMagick not installed")
    def test_imagemagick_fallback_without_pillow(self):
        fake = self.tmp / "nopil" / "PIL"
        fake.mkdir(parents=True)
        (fake / "__init__.py").write_text("raise ImportError('PIL hidden for this test')\n")
        src = self.tmp / "icon.png"
        make_icon(src, 600, 800)
        r = subprocess.run([sys.executable, str(SCRIPT), "--src", str(src), "--dest", str(self.tmp / "icons")],
                           capture_output=True, text=True, env={"PYTHONPATH": str(self.tmp / "nopil"), "PATH": "/usr/bin:/bin"})
        self.assertEqual(r.returncode, 0, r.stderr)
        for size in (16, 48, 512):
            with Image.open(hicolor(self.tmp / "icons", size)) as im:
                self.assertEqual(im.size, (size, size))


@unittest.skipUnless(Image, "Pillow (python3-pil) not installed")
class IconMakeTests(unittest.TestCase):
    def make(self, *args):
        return subprocess.run(["make", "-C", str(ROOT), *args], capture_output=True, text=True)

    def test_make_install_uses_icon_png_and_drops_svg(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "icon.png"
            make_icon(src, 600, 800)
            r = self.make("install", f"DESTDIR={tmp}/root", f"ICON_SRC={src}")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            icons = Path(tmp) / "root/usr/share/icons"
            for size in (16, 48, 256, 512):
                self.assertTrue(hicolor(icons, size).is_file())
            self.assertFalse((icons / "hicolor/scalable/apps/androix.svg").exists())
            self.assertFalse((Path(tmp) / "root/usr/lib/androix/data/androix.svg").exists())
            for desktop in (Path(tmp) / "root/usr/share/applications").glob("*.desktop"):
                self.assertIn("Icon=androix", desktop.read_text(), desktop.name)

    def test_bad_icon_makes_install_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "icon.png"
            bad.write_text("not a png")
            r = self.make("install_icons", f"DESTDIR={tmp}/root", f"ICON_SRC={bad}")
            self.assertNotEqual(r.returncode, 0)

    def test_missing_icon_falls_back_to_bundled_svg(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self.make("install_icons", f"DESTDIR={tmp}/root", "ICON_SRC=/nonexistent/icon.png")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("not found", r.stdout)
            self.assertTrue((Path(tmp) / "root/usr/share/icons/hicolor/scalable/apps/androix.svg").is_file())

    @unittest.skipUnless((ROOT / "icon.png").is_file(), "no icon.png in the repository root")
    def test_repository_icon_png_installs(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self.make("install_icons", f"DESTDIR={tmp}/root")  # default ICON_SRC=icon.png
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertTrue(hicolor(Path(tmp) / "root/usr/share/icons", 512).is_file())


if __name__ == "__main__":
    unittest.main()
