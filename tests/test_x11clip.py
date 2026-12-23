# AndroiX (Phase 7): tools/helpers/x11clip.py and the session's clipboard relay on a real X server (Xvfb),
# against an independent X11 program (tests/xpeer.c).
# SPDX-License-Identifier: GPL-3.0-or-later
import importlib.util
import pathlib
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

from tests import _engine  # noqa: F401  (stand-in for gbinder)
from tests._xserver import XServer, build_xpeer, Peer

from tools.helpers import clipcfg, x11clip

ROOT = pathlib.Path(__file__).resolve().parents[1]


def load_manager():
    """tools/services/clipboard_manager.py without gbinder (its binder glue is replaced)."""
    fake = types.ModuleType("tools.interfaces.IClipboard")
    fake.add_service = lambda *a: None
    pkg = types.ModuleType("tools.interfaces")
    pkg.IClipboard = fake
    with mock.patch.dict(sys.modules, {"tools.interfaces": pkg, "tools.interfaces.IClipboard": fake}):
        spec = importlib.util.spec_from_file_location("clipboard_manager_t",
                                                      ROOT / "tools/services/clipboard_manager.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    return mod


@unittest.skipUnless(shutil.which("Xvfb") and shutil.which("gcc") and pathlib.Path("/usr/include/xcb/xcb.h").exists(),
                     "needs Xvfb, gcc and libxcb1-dev")
class X11Clip(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.xpeer = build_xpeer(cls.tmp.name)
        cls.x = XServer()

    @classmethod
    def tearDownClass(cls):
        cls.x.stop()
        cls.tmp.cleanup()

    def setUp(self):
        self.peer = Peer(self.xpeer, self.x.env)
        self.addCleanup(self.peer.stop)

    def clip(self, **kw):
        c = x11clip.X11Clipboard(self.x.env["DISPLAY"], **kw)
        self.addCleanup(c.close)
        return c

    def test_what_we_set_others_can_read(self):
        c = self.clip()
        text = "হ্যালো 😀 world"
        self.assertTrue(c.set_text(text))
        self.assertEqual(self.peer.get(), text)
        self.assertEqual(self.peer.get("text/plain;charset=utf-8"), text)
        self.assertIn("UTF8_STRING", self.peer.get("TARGETS").split())
        self.assertIsNone(self.peer.get("image/png"))
        self.assertEqual(c.get_text(), text)

    def test_what_others_copy_we_can_read(self):
        c = self.clip()
        for text in ("one", "বাংলা " * 100):
            self.peer.set(text)
            self.assertEqual(c.get_text(), text)

    def test_incr_both_directions(self):
        big = "অ" * 200000
        c = self.clip(chunk=4096)
        self.peer.set(big, "--incr")
        self.assertEqual(c.get_text(), big)
        self.assertTrue(c.set_text(big[::-1] + "!"))
        self.assertEqual(self.peer.get(), big[::-1] + "!")

    def test_latin1_owner(self):
        c = self.clip()
        self.peer.set("caf\u00e9".encode("latin-1"), "--latin1")
        self.assertEqual(c.get_text(), "café")

    def test_nothing_usable(self):
        c = self.clip(timeout=0.4)
        for data, flags in ((b"png", ("--image",)), (b"\xff\xfe", ()), (b"x", ("--mute",)),
                            (b"x" * (1024 * 1024 + 1), ()), (b"x" * (1024 * 1024 + 1), ("--incr",))):
            with self.subTest(flags=flags, data=data[:4]):
                self.peer.set(data, *flags)
                self.assertIsNone(c.get_text())
        self.peer.stop()
        self.assertIsNone(c.get_text(), "no owner")
        self.assertFalse(c.set_text("x" * (1024 * 1024 + 1)))
        self.assertFalse(c.set_text("\ud800"))

    def test_another_copy_takes_over(self):
        c = self.clip()
        c.set_text("ours")
        self.peer.set("theirs")
        time.sleep(0.2)
        self.assertEqual(c.get_text(), "theirs")

    def test_many_threads(self):
        c = self.clip()
        errors = []

        def work(i):
            try:
                for n in range(30):
                    c.set_text("t{} {}".format(i, n))
                    assert c.get_text().startswith("t")
            except Exception as e:  # pragma: no cover
                errors.append(e)

        threads = [threading.Thread(target=work, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(errors, [])

    def test_no_display(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            self.assertRaises(x11clip.ClipboardError, x11clip.X11Clipboard)
        self.assertRaises(x11clip.ClipboardError, x11clip.X11Clipboard, ":6553")

    def test_the_server_going_away_does_not_end_the_process(self):
        x = XServer()
        c = x11clip.X11Clipboard(x.env["DISPLAY"])
        c.set_text("x")
        x.stop()
        time.sleep(0.5)
        self.assertIsNone(c.get_text())
        c.close()

    # -- the session's relay (Android's binder calls)
    def test_service_uses_x11_even_though_wayland_display_is_set(self):
        manager = load_manager()
        env = {"DISPLAY": self.x.env["DISPLAY"], "WAYLAND_DISPLAY": "androix-0"}
        backend = manager.make_backend(env)
        self.addCleanup(backend.close)
        self.assertIsInstance(backend, x11clip.X11Clipboard)
        mode = ["both"]
        relay = manager.Relay(backend, mode=lambda: mode[0])

        relay.send("from Android")
        self.assertEqual(self.peer.get(), "from Android")
        self.peer.set("from the PC")
        self.assertEqual(relay.get(), "from the PC")
        relay.send("")
        self.assertEqual(self.peer.get(), "from the PC")

        owner = self.peer.owner()
        relay.send("from the PC")                        # the same text: the owner keeps the clipboard
        self.assertEqual(self.peer.owner(), owner)

        mode[0] = "to-android"
        relay.send("newer")
        self.assertEqual(self.peer.get(), "from the PC")
        self.assertEqual(relay.get(), "from the PC")
        mode[0] = "to-host"
        relay.send("android only")
        self.assertEqual(self.peer.get(), "android only")
        self.peer.set("secret")
        self.assertEqual(relay.get(), "android only")
        mode[0] = "off"
        relay.send("nothing")
        self.assertEqual(self.peer.get(), "secret")
        self.assertEqual(relay.get(), "")

    def test_start_and_stop(self):
        manager = load_manager()
        args = types.SimpleNamespace()
        manager.IClipboard.add_service = lambda a, send, get: time.sleep(0.05)
        with mock.patch.dict("os.environ", {"DISPLAY": self.x.env["DISPLAY"]}):
            manager.start(args)
        manager.stop(args)
        args.clipboard_manager.join(5)
        self.assertFalse(args.clipboard_manager.is_alive())


class Config(unittest.TestCase):
    def test_save_load_and_broken_files(self):
        with tempfile.TemporaryDirectory() as d:
            env = {"XDG_CONFIG_HOME": d}
            self.assertEqual(clipcfg.load(env), "both")
            clipcfg.save("to-host", env)
            self.assertEqual(clipcfg.load(env), "to-host")
            self.assertRaises(ValueError, clipcfg.save, "maybe", env)
            for bad in ("{", "[]", '{"mode": "maybe"}', '{}'):
                pathlib.Path(clipcfg.config_path(env)).write_text(bad)
                self.assertEqual(clipcfg.load(env), "off", bad)


if __name__ == "__main__":
    unittest.main()
