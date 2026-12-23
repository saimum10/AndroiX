# AndroiX (Phase 7): bridge/src/clipsync.c (Android's wl_data_device <-> X11 CLIPBOARD) on a real X server
# (Xvfb) with real libwayland. tests/_wl_wire.py plays Android, tests/xpeer.c plays the other X programs.
# SPDX-License-Identifier: GPL-3.0-or-later
import os
import pathlib
import select
import shutil
import subprocess
import tempfile
import time
import unittest

from tests._wl_wire import Android, _string
from tests._xserver import XServer, build_xpeer, Peer

ROOT = pathlib.Path(__file__).resolve().parents[1]


def find_harness():
    for p in (os.environ.get("ANDROIX_CLIPSYNC_HARNESS"), str(ROOT / "build/bridge/androix-clipsync-harness")):
        if p and os.access(p, os.X_OK):
            return p
    return None


@unittest.skipUnless(find_harness() and shutil.which("Xvfb") and shutil.which("gcc"),
                     "needs `make bridge` (androix-clipsync-harness), Xvfb and gcc")
class ClipSync(unittest.TestCase):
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
        run = tempfile.TemporaryDirectory()
        self.addCleanup(run.cleanup)
        env = dict(self.x.env, XDG_RUNTIME_DIR=run.name)
        self.h = subprocess.Popen([find_harness(), "clip-test"], env=env, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
        self.addCleanup(self._stop_harness)
        self.assertEqual(self._line(), "ready")
        self.peer = Peer(self.xpeer, self.x.env)
        self.addCleanup(self.peer.stop)
        self.path = os.path.join(run.name, "clip-test")

    def _stop_harness(self):
        if self.h.poll() is None:
            self.h.stdin.close()
            try:
                self.h.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.h.kill()
                self.h.wait()
        err = self.h.stderr.read().decode(errors="replace")
        self.h.stdout.close()
        self.h.stderr.close()
        self.assertEqual(self.h.returncode, 0, "the bridge module crashed:\n" + err[-4000:])
        self.assertNotIn("runtime error", err)
        self.assertNotIn("Sanitizer", err)

    def _line(self, timeout=5):
        self.assertTrue(select.select([self.h.stdout], [], [], timeout)[0], "harness silent")
        return self.h.stdout.readline().decode().strip()

    def cmd(self, text):
        self.h.stdin.write((text + "\n").encode())
        reply = self._line().split()
        self.assertEqual(reply[0], "ok")
        return int(reply[1]), int(reply[2])          # to_android, to_host

    def android(self, **kw):
        a = Android(self.path, **kw)
        self.addCleanup(a.close)
        return a

    def selections(self, a, n, timeout=5):
        a.wait(lambda: len(a.selections) >= n, timeout)
        return a.selections

    # -- X11 -> Android
    def test_the_x11_clipboard_reaches_android_when_it_gets_the_keyboard(self):
        self.peer.set("host text বাংলা 😀")
        a = self.android()
        a.pump(0.3)
        self.assertEqual(a.selections, [], "nothing may be sent to Android while it has no keyboard")
        self.cmd("focus")
        self.selections(a, 1)
        self.assertEqual(a.offers[a.selections[-1]], ["text/plain;charset=utf-8", "UTF8_STRING", "text/plain"])
        self.assertEqual(a.paste(), "host text বাংলা 😀")

    def test_an_unchanged_clipboard_is_offered_once_a_changed_one_again(self):
        self.peer.set("one")
        a = self.android()
        self.cmd("focus")
        self.selections(a, 1)
        self.cmd("blur")
        self.cmd("focus")
        a.pump(0.4)
        self.assertEqual(len(a.selections), 1)
        self.peer.set("two")
        self.cmd("blur")
        self.cmd("focus")
        self.selections(a, 2)
        self.assertEqual(a.paste(), "two")

    def test_large_text_and_incr_transfers(self):
        big = "অ" * 100000 + "end"                  # 300 kB: more than a pipe holds
        for extra in ((), ("--incr",)):
            with self.subTest(extra=extra):
                self.peer.set(big + "".join(extra), *extra)
                a = self.android()
                self.cmd("focus")
                self.selections(a, 1)
                self.assertEqual(a.paste(), big + "".join(extra))
                self.cmd("blur")
                a.close()

    def test_more_than_one_mebibyte_is_refused(self):
        for extra in ((), ("--incr",)):
            with self.subTest(extra=extra):
                self.peer.set("x" * (1024 * 1024 + 1), *extra)
                a = self.android()
                self.cmd("focus")
                a.pump(1.0)
                self.assertEqual(a.selections, [])
                a.close()

    def test_latin1_only_owners_are_converted(self):
        self.peer.set("caf\u00e9".encode("latin-1"), "--latin1")
        a = self.android()
        self.cmd("focus")
        self.selections(a, 1)
        self.assertEqual(a.paste(), "café")

    def test_images_invalid_text_and_silent_owners_leave_android_alone(self):
        for data, extra in ((b"\x89PNG....", ("--image",)), (b"\xff\xfe\x00bad", ()), (b"hi", ("--mute",))):
            with self.subTest(extra=extra, data=data):
                self.peer.set(data, *extra)
                a = self.android()
                self.cmd("focus")
                a.pump(1.6)
                self.assertEqual(a.selections, [])
                a.close()
        self.peer.set("works again")
        a = self.android()
        self.cmd("focus")
        self.selections(a, 1)
        self.assertEqual(a.paste(), "works again")

    def test_an_image_without_a_data_device_gets_nothing_until_it_has_one(self):
        self.peer.set("later")
        a = self.android(device=False)
        self.cmd("focus")
        a.pump(0.3)
        self.assertEqual(a.selections, [])
        a.add_device()
        self.cmd("focus")
        self.selections(a, 1)

    # -- Android -> X11
    def test_android_copy_reaches_x11(self):
        a = self.android()
        src = a.copy("from Android বাংলা 😀")
        self.assertTrue(self.peer.wait_get("from Android বাংলা 😀", a))
        self.assertEqual(a.sources[src]["sends"], ["text/plain;charset=utf-8"])
        self.assertIn("UTF8_STRING", self.peer.get("TARGETS").split())
        self.assertEqual(self.peer.get("text/plain;charset=utf-8"), "from Android বাংলা 😀")
        self.assertIsNone(self.peer.get("image/png"))
        self.assertEqual(self.cmd("counts")[1], 1)

    def test_every_android_copy_arrives_although_the_serial_never_changes(self):
        a = self.android()
        first = a.copy("first")
        self.assertTrue(self.peer.wait_get("first", a))
        a.copy("second")                             # same serial, as the hwcomposer does
        self.assertTrue(self.peer.wait_get("second", a))
        a.wait(lambda: a.sources[first]["cancelled"])

    def test_the_new_selection_is_handed_back_to_the_focused_client(self):
        a = self.android()
        self.cmd("focus")
        a.copy("mine")
        self.selections(a, 1)
        self.assertEqual(a.paste(), "mine")

    def test_a_reflected_offer_does_not_take_the_clipboard_from_its_owner(self):
        self.peer.set("rich text of a host program")
        a = self.android()
        self.cmd("focus")
        self.selections(a, 1)
        owner = self.peer.owner()
        src = a.copy("rich text of a host program")  # an image that reports back what it was given
        a.wait(lambda: a.sources[src]["cancelled"])
        self.assertEqual(self.peer.owner(), owner)

    def test_a_host_copy_replaces_androids(self):
        a = self.android()
        src = a.copy("android")
        self.assertTrue(self.peer.wait_get("android", a))
        self.peer.set("host")
        a.wait(lambda: a.sources[src]["cancelled"])
        self.cmd("focus")
        self.selections(a, 1)
        self.assertEqual(a.paste(), "host")

    def test_bad_android_data_never_reaches_x11(self):
        self.peer.set("kept")
        a = self.android()
        for data, mimes in ((b"\xff\xfe", ("text/plain",)), (b"png", ("image/png",)), (b"", ("text/plain",)),
                            (b"a\0b", ("text/plain",)), (b"x" * (1024 * 1024 + 1), ("text/plain",))):
            with self.subTest(data=data[:8], mimes=mimes):
                src = a.copy(data, mimes)
                a.wait(lambda: a.sources[src]["cancelled"])
                self.assertEqual(self.peer.get(), "kept")

    def test_a_client_that_never_writes_times_out(self):
        self.peer.set("kept")
        a = self.android()
        a.stall = True
        src = a.copy("never sent")
        a.wait(lambda: a.sources[src]["cancelled"], 6)
        self.assertEqual(self.peer.get(), "kept")
        a.stall = False
        a.copy("next one works")
        self.assertTrue(self.peer.wait_get("next one works", a))

    def test_a_client_that_goes_away_mid_transfer_is_harmless(self):
        a = self.android()
        a.stall = True
        src = a.copy("x")
        a.wait(lambda: "held" in a.sources[src])
        a.close()
        a.sources.clear()
        a.fds.clear()
        time.sleep(0.3)
        self.cmd("counts")

    def test_android_reading_nothing_of_a_large_offer_does_not_block_the_bridge(self):
        self.peer.set("y" * 500000)
        a = self.android()
        self.cmd("focus")
        self.selections(a, 1)
        r, w = os.pipe()
        self.addCleanup(os.close, r)
        a._send(a.selections[-1], 1, _string("text/plain"), fds=[w])
        os.close(w)
        started = time.monotonic()
        self.cmd("counts")
        self.assertLess(time.monotonic() - started, 1.0)
        time.sleep(3.3)                              # the write is given up
        self.cmd("counts")

    # -- typed text (Phase 6) and policy
    def test_typed_text_does_not_reach_x11_and_androids_clipboard_comes_back(self):
        self.peer.set("the user's own")
        a = self.android()
        self.cmd("focus")
        self.selections(a, 1)
        owner = self.peer.owner()
        self.cmd("typed বাংলা")                      # input.c offered this to paste it
        src = a.copy("বাংলা")                        # ...and the image reports it as a new copy
        a.wait(lambda: a.sources[src]["cancelled"])
        self.assertEqual(self.peer.owner(), owner)
        self.selections(a, 2, timeout=4)             # after a quiet moment
        self.assertEqual(a.paste(), "the user's own")

    def test_typing_right_after_focus_is_not_overtaken_by_the_host_clipboard(self):
        self.peer.set("host")
        a = self.android()
        self.h.stdin.write("focus\ntyped বাংলা\n".encode())      # both before the X server can answer
        self._line()
        self._line()
        a.pump(0.7)
        self.assertEqual(a.selections, [], "the host clipboard would have replaced the text being pasted")
        self.selections(a, 1, timeout=4)
        self.assertEqual(a.paste(), "host")

    def test_direction_settings(self):
        self.peer.set("host")
        a = self.android()
        self.cmd("mode to-host")
        self.cmd("focus")
        a.pump(0.4)
        self.assertEqual(a.selections, [])
        a.copy("android 1")
        self.assertTrue(self.peer.wait_get("android 1", a))

        self.cmd("mode to-android")                  # gives the X clipboard up
        self.peer.set("host 2")
        a.copy("android 2")
        a.pump(0.5)
        self.assertEqual(self.peer.get(), "host 2")
        count = len(a.selections)
        self.cmd("blur")
        self.cmd("focus")                            # the older host text must not override the newer copy...
        a.pump(0.5)
        self.peer.set("host 3")                      # ...a new host copy does
        self.cmd("blur")
        self.cmd("focus")
        self.selections(a, count + 1)
        a.pump(0.3)
        self.assertEqual(a.paste(), "host 3")

        self.cmd("mode off")
        src = a.copy("secret")
        a.wait(lambda: a.sources[src]["cancelled"])
        self.assertEqual(a.sources[src]["sends"], [], "off: Android's text is not even read")
        self.assertEqual(self.peer.get(), "host 3")
        self.peer.set("host secret")
        count = len(a.selections)
        self.cmd("blur")
        self.cmd("focus")
        a.pump(0.4)
        self.assertEqual(len(a.selections), count)


if __name__ == "__main__":
    unittest.main()
