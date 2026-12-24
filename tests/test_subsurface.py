# AndroiX: multi-window the way Android's hwcomposer does it (subsurfaces), on a virtual X server.
# SPDX-License-Identifier: GPL-3.0-or-later
import os
import pathlib
import queue
import subprocess
import tempfile
import threading
import time
import unittest

from test_bridge import CAN_X, Build, have, read_xwd, start_xvfb, tearDownModule  # noqa: F401


@unittest.skipUnless(CAN_X and have("openbox", "xdotool"), "Xvfb, openbox, xdotool or build tools are missing")
class SubsurfaceWindows(unittest.TestCase):
    def setUp(self):
        out = Build.ensure()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        xvfb, display = start_xvfb("1280x800x24")
        self.assertIsNotNone(xvfb, "Xvfb did not start")
        self.procs = [xvfb]
        self.addCleanup(self.stop_all)
        self.env = dict(os.environ, DISPLAY=display, XDG_RUNTIME_DIR=self.tmp.name, WAYLAND_DISPLAY="sub-0")
        self.spawn(["openbox"])
        time.sleep(0.5)
        self.spawn([str(out / "androix-bridge"), "--socket", "sub-0", "--mode", "multi"])
        self.wait(lambda: os.path.exists(os.path.join(self.tmp.name, "sub-0")))
        self.client = self.spawn([str(out / "androix-sub-client")], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, text=True)
        self.lines = queue.Queue()
        self.seen = []
        threading.Thread(target=lambda: [self.lines.put(x.strip()) for x in self.client.stdout],
                         daemon=True).start()
        self.expect("ready")
        self.a = self.wait(lambda: self.window("com.example.a"))
        self.b = self.wait(lambda: self.window("com.example.b"))
        time.sleep(0.5)

    def spawn(self, argv, **kw):
        kw.setdefault("stdout", subprocess.DEVNULL)
        p = subprocess.Popen(argv, env=self.env, stderr=subprocess.DEVNULL, **kw)
        self.procs.append(p)
        return p

    def stop_all(self):
        for p in reversed(self.procs):
            p.terminate()
            p.wait(timeout=10)
            for f in (p.stdin, p.stdout):
                if f:
                    f.close()

    def wait(self, fn, timeout=8):
        end = time.time() + timeout
        while time.time() < end:
            v = fn()
            if v:
                return v
            time.sleep(0.05)
        self.fail("timed out; client said: {}".format(self.seen[-15:]))

    def expect(self, prefix, timeout=8):
        end = time.time() + timeout
        while time.time() < end:
            try:
                line = self.lines.get(timeout=0.1)
            except queue.Empty:
                continue
            self.seen.append(line)
            if line.startswith(prefix):
                return line
        self.fail("no '{}' from the client; it said: {}".format(prefix, self.seen[-15:]))

    def xdo(self, *args):
        return subprocess.run(["xdotool", *args], env=self.env, capture_output=True, text=True).stdout

    def window(self, app):
        found = self.xdo("search", "--onlyvisible", "--class", "waydroid." + app).split()
        return found[0] if found else None

    def geometry(self, wid):
        v = dict(x.split("=") for x in self.xdo("getwindowgeometry", "--shell", wid).split())
        return int(v["X"]), int(v["Y"]), int(v["WIDTH"]), int(v["HEIGHT"])

    def focus(self, wid):
        self.xdo("windowactivate", "--sync", wid)
        time.sleep(0.2)

    def pixel(self, wid, x, y):
        self.focus(wid)
        r = subprocess.run(["xwd", "-silent", "-id", wid], env=self.env, capture_output=True)
        return read_xwd(r.stdout)[2](x, y)

    def test_two_tasks_get_two_windows_cropped_to_their_layers(self):
        self.assertEqual(self.geometry(self.a)[2:], (300, 200))
        self.assertEqual(self.geometry(self.b)[2:], (400, 250))
        self.assertEqual(self.pixel(self.a, 10, 10), (255, 0, 0))
        self.assertEqual(self.pixel(self.b, 390, 240), (0, 255, 0))

    def test_no_window_size_is_ever_sent_to_android(self):
        self.xdo("windowsize", "--sync", self.a, "600", "400")
        time.sleep(0.5)
        while not self.lines.empty():
            self.seen.append(self.lines.get())
        configures = [x.split() for x in self.seen if x.startswith("configure")]
        self.assertTrue(configures)
        self.assertEqual({(c[2], c[3]) for c in configures}, {("0", "0")})

    def test_pointer_goes_to_the_layer_and_keyboard_focus_to_the_toplevel(self):
        self.focus(self.b)
        self.focus(self.a)
        self.expect("focus A-main")
        self.xdo("mousemove", "--window", self.a, "30", "40")
        self.xdo("click", "1")
        self.expect("enter A 30 40")
        self.expect("button A 1")
        self.focus(self.b)
        self.expect("focus B-main")
        self.xdo("mousemove", "--window", self.b, "50", "60")
        self.expect("enter B 50 60")

    def test_resize_scales_the_picture_and_the_input(self):
        self.xdo("windowsize", "--sync", self.a, "600", "400")
        time.sleep(0.5)
        self.assertEqual(self.pixel(self.a, 590, 390), (255, 0, 0))
        self.xdo("mousemove", "--window", self.a, "300", "200")
        line = self.expect("enter A")
        x, y = map(int, line.split()[2:])
        self.assertLessEqual(abs(x - 150), 1)
        self.assertLessEqual(abs(y - 100), 1)

    def test_moving_the_task_inside_android_moves_the_window(self):
        before = self.geometry(self.a)
        self.client.stdin.write("move\n")
        self.client.stdin.flush()
        self.expect("done")
        self.wait(lambda: self.geometry(self.a)[0] == before[0] + 50)
        self.assertEqual(self.geometry(self.a)[1:], before[1:])

    def test_close_asks_the_right_task_and_a_gone_task_loses_its_window(self):
        self.focus(self.a)
        self.xdo("key", "alt+F4")
        self.expect("close A")
        self.client.stdin.write("gone\n")
        self.client.stdin.flush()
        self.expect("done")
        self.wait(lambda: self.window("com.example.b") is None)
        self.assertIsNotNone(self.window("com.example.a"))


if __name__ == "__main__":
    unittest.main()
