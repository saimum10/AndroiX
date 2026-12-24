"""androix-bridge (Phase 4 + Phase 5, C): built with meson exactly like `make bridge`, then exercised on a private
Xvfb with androix-test-client as a stand-in for Android.

Skipped (never failed) when the build dependencies or Xvfb are missing; CI installs them
(.github/workflows/androix-build.yml). What this proves: the bridge speaks wl_shm/xdg-shell to a real
Wayland client, puts the right pixels into a real X11 window, follows resizes, and shuts down cleanly.
It proves nothing about the Android image."""
import atexit
import json
import os
import fcntl
import select
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PKGS = ("wayland-server", "wayland-client", "wayland-protocols", "xcb", "xcb-shm", "xcb-randr", "xcb-keysyms",
        "xcb-xkb", "xkbcommon", "xkbcommon-x11")


def have(*tools):
    return all(shutil.which(t) for t in tools)


def pkgs_ok():
    return have("pkg-config") and subprocess.run(["pkg-config", "--exists", *PKGS]).returncode == 0 \
        and have("wayland-scanner")


CAN_BUILD = have("meson", "ninja", "gcc") and pkgs_ok()
CAN_X = CAN_BUILD and have("Xvfb", "xwd", "xdpyinfo")


class Build:
    """One meson build shared by all test classes."""
    dir = None
    tmp = None

    @classmethod
    def ensure(cls):
        if cls.dir:
            return cls.dir
        cls.tmp = tempfile.TemporaryDirectory(prefix="androix-bridge-build-")
        # Other test modules use this build too, so it lives until the whole run ends. A tearDownModule here
        # would delete it after the first module and leave cls.dir pointing at nothing.
        atexit.register(cls.tmp.cleanup)
        d = Path(cls.tmp.name) / "build"
        for cmd in (["meson", "setup", str(d), str(ROOT / "bridge"), "--prefix=/usr"], ["ninja", "-C", str(d)]):
            r = subprocess.run(cmd, capture_output=True, text=True)
            if r.returncode != 0:
                raise AssertionError("{} failed:\n{}\n{}".format(cmd[0], r.stdout[-3000:], r.stderr[-3000:]))
        cls.dir = d
        return d


@unittest.skipUnless(CAN_BUILD, "meson/ninja/gcc or the wayland/xcb development packages are missing")
class BuildAndCli(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = Build.ensure()
        cls.exe = str(cls.dir / "androix-bridge")

    def test_installs_into_the_directory_the_python_side_searches(self):
        with tempfile.TemporaryDirectory() as dest:
            r = subprocess.run(["meson", "install", "-C", str(self.dir), "--destdir", dest, "--no-rebuild"],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            for name in ("androix-bridge", "androix-test-client"):
                self.assertTrue(os.access(os.path.join(dest, "usr/lib/androix/bin", name), os.X_OK), name)

    def test_version_and_help(self):
        v = subprocess.run([self.exe, "--version"], capture_output=True, text=True)
        self.assertEqual((v.returncode, v.stdout.split()[0]), (0, "androix-bridge"))
        h = subprocess.run([self.exe, "--help"], capture_output=True, text=True)
        self.assertEqual(h.returncode, 0)
        for word in ("--socket", "--present", "--fullscreen", "SIGUSR1"):
            self.assertIn(word, h.stdout)

    def test_bad_arguments_exit_2_with_a_reason(self):
        for args, word in ((["--size", "12"], "--size"), (["--size", "8x8"], "--size"), (["--dpi", "5"], "--dpi"),
                           (["--scale", "1.5"], "--scale"), (["--present", "gl"], "--present"),
                           (["--refresh", "fast"], "--refresh"), (["stray"], "unexpected")):
            r = subprocess.run([self.exe] + args, capture_output=True, text=True)
            self.assertEqual(r.returncode, 2, args)
            self.assertIn(word, r.stderr)

    def test_without_a_display_it_explains_instead_of_crashing(self):
        env = {k: v for k, v in os.environ.items() if k != "DISPLAY"}
        r = subprocess.run([self.exe, "--probe"], capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 1)
        self.assertIn("DISPLAY is not set", r.stderr)

    def test_unreachable_display_is_a_clear_error(self):
        r = subprocess.run([self.exe, "--probe", "--display", ":65"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn("cannot connect to the X server", r.stderr)

    def test_without_xdg_runtime_dir_it_refuses(self):
        env = {k: v for k, v in os.environ.items() if k != "XDG_RUNTIME_DIR"}
        r = subprocess.run([self.exe, "--display", ":65"], capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 1)
        self.assertIn("XDG_RUNTIME_DIR", r.stderr)


def read_xwd(data):
    """-> (width, height, pixel(x, y) -> (r, g, b)) from `xwd` output (32 bpp TrueColor)."""
    hdr = struct.unpack(">25I", data[:100])
    header_size, byte_order, bpp, bpl = hdr[0], hdr[7], hdr[11], hdr[12]
    rmask, gmask, bmask, ncolors, w, h = hdr[14], hdr[15], hdr[16], hdr[19], hdr[20], hdr[21]
    assert bpp == 32, "expected 32 bits per pixel, got %d" % bpp
    base = header_size + ncolors * 12
    endian = "little" if byte_order == 0 else "big"

    def shift(mask):
        return (mask & -mask).bit_length() - 1

    def pixel(x, y):
        v = int.from_bytes(data[base + y * bpl + x * 4: base + y * bpl + x * 4 + 4], endian)
        return ((v & rmask) >> shift(rmask), (v & gmask) >> shift(gmask), (v & bmask) >> shift(bmask))
    return w, h, pixel


def start_xvfb(size):
    """Start Xvfb and return (process, ':N'). The display-number pipe is moved to a high fd number: Xvfb
    fails with 'Cannot write display number to fd' when it is handed one of the low descriptors."""
    r, w = os.pipe()
    w_high = fcntl.fcntl(w, fcntl.F_DUPFD, 40)
    os.close(w)
    log = tempfile.TemporaryFile()
    proc = subprocess.Popen(["Xvfb", "-displayfd", str(w_high), "-screen", "0", size, "-nolisten", "tcp"],
                            pass_fds=(w_high,), stdout=log, stderr=subprocess.STDOUT)
    log.close()
    os.close(w_high)
    buf = b""
    deadline = time.time() + 20
    while b"\n" not in buf and time.time() < deadline:     # Xvfb writes the number and the newline separately,
        ready, _, _ = select.select([r], [], [], 1)        # and dies if the pipe is closed in between
        if ready:
            chunk = os.read(r, 32)
            if not chunk:
                break
            buf += chunk
    os.close(r)
    line = buf.decode().strip()
    if not line.isdigit():
        proc.kill()
        proc.wait()
        return None, None
    return proc, ":" + line


@unittest.skipUnless(CAN_X, "Xvfb/xwd/xdpyinfo or the build dependencies are missing")
class OnXvfb(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = Build.ensure()
        cls.bridge = str(cls.dir / "androix-bridge")
        cls.client = str(cls.dir / "androix-test-client")
        cls.tmp = tempfile.TemporaryDirectory(prefix="androix-bridge-test-")
        cls.run_dir = Path(cls.tmp.name) / "run"
        cls.run_dir.mkdir(mode=0o700)
        cls.xvfb, cls.display = start_xvfb("1600x900x24")
        if not cls.xvfb:
            raise unittest.SkipTest("Xvfb did not start")
        cls.env = dict(os.environ, DISPLAY=cls.display, XDG_RUNTIME_DIR=str(cls.run_dir))
        cls.env.pop("WAYLAND_DISPLAY", None)
        cls.env.pop("NOTIFY_SOCKET", None)

    @classmethod
    def tearDownClass(cls):
        cls.xvfb.terminate()
        cls.xvfb.wait(timeout=10)
        cls.tmp.cleanup()

    def setUp(self):
        self.procs = []
        self.sock = "t%d" % (time.time_ns() % 10**9)
        self.env = dict(self.__class__.env, WAYLAND_DISPLAY=self.sock)
        self.stats = str(self.run_dir / (self.sock + ".json"))

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.wait()
            for pipe in (p.stdin, p.stdout, p.stderr):
                if pipe:
                    pipe.close()

    # -- helpers
    def start_bridge(self, *args, env=None, wait_socket=True):
        p = subprocess.Popen([self.bridge, "--socket", self.sock, "--stats-file", self.stats] + list(args),
                             env=env or self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.procs.append(p)
        if wait_socket:
            path = self.run_dir / self.sock
            for _ in range(200):
                if path.exists():
                    return p
                if p.poll() is not None:
                    self.fail("bridge exited early: " + p.stderr.read())
                time.sleep(0.05)
            self.fail("socket never appeared")
        return p

    def run_client(self, *args, timeout=30):
        r = subprocess.run([self.client, "--socket", self.sock] + list(args), env=self.env,
                           capture_output=True, text=True, timeout=timeout)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout.strip().splitlines()[-1])

    def start_client(self, *args):
        p = subprocess.Popen([self.client, "--socket", self.sock] + list(args), env=self.env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.procs.append(p)
        return p

    def screenshot(self):
        r = subprocess.run(["xwd", "-root", "-silent", "-display", self.display], capture_output=True)
        self.assertEqual(r.returncode, 0)
        return read_xwd(r.stdout)

    def load_stats(self, bridge, wait=2.5):
        time.sleep(wait)       # the bridge writes its statistics once per second
        with open(self.stats) as f:
            return json.load(f)

    def finish(self, bridge):
        bridge.send_signal(signal.SIGTERM)
        out, err = bridge.communicate(timeout=10)
        return bridge.returncode, err

    # -- tests
    def test_probe_describes_the_display(self):
        r = subprocess.run([self.bridge, "--probe"], env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        info = json.loads(r.stdout)
        self.assertEqual((info["screen_width"], info["screen_height"], info["depth"]), (1600, 900, 24))
        self.assertTrue(info["mit_shm"]["present"])
        self.assertGreater(info["dpi"], 40)
        self.assertGreater(info["refresh_hz"], 20)

    def test_pixels_arrive_unchanged_in_both_present_modes(self):
        for mode in ("shm-fd", "put-image"):
            with self.subTest(mode=mode):
                b = self.start_bridge("--size", "640x400", "--present", mode)
                c = self.start_client("--seconds", "3", "--solid", "336699")
                time.sleep(1.8)
                w, h, px = self.screenshot()
                self.assertEqual(px(3, 3), (255, 0, 0))                 # top-left marker: red
                self.assertEqual(px(636, 3), (0, 255, 0))               # top-right: green
                self.assertEqual(px(3, 396), (0, 0, 255))               # bottom-left: blue
                self.assertEqual(px(636, 396), (255, 255, 255))         # bottom-right: white
                self.assertEqual(px(320, 200), (0x33, 0x66, 0x99))      # body, byte-exact colour
                self.assertEqual(px(700, 500), (0, 0, 0))               # outside the window
                c.wait(timeout=15)
                rc, err = self.finish(b)
                self.assertEqual(rc, 0, err)
                self.assertIn("present mode: " + mode, err)
                self.sock += "x"
                self.env["WAYLAND_DISPLAY"] = self.sock

    def test_argb_buffers_are_shown_like_xrgb(self):
        b = self.start_bridge("--size", "400x300")
        c = self.start_client("--seconds", "2", "--solid", "A0B0C0", "--argb")
        time.sleep(1.2)
        _, _, px = self.screenshot()
        self.assertEqual(px(200, 150), (0xA0, 0xB0, 0xC0))
        c.wait(timeout=15)
        self.assertEqual(self.finish(b)[0], 0)

    def test_frames_are_paced_and_statistics_are_written(self):
        b = self.start_bridge("--size", "640x360", "--refresh", "60", "--stats-interval", "1")
        res = self.run_client("--seconds", "3")
        self.assertGreater(res["fps"], 40)
        self.assertLess(res["fps"], 75)
        st = self.load_stats(b, wait=1.2)
        self.assertGreaterEqual(st["presents"], res["frames"] - 3)
        self.assertEqual(st["dropped"], 0)
        self.assertEqual(st["present_mode"], "shm-fd")
        for key in ("fps", "bridge_cpu_percent", "xserver_roundtrip_ms_avg", "dpi", "window", "bound_globals"):
            self.assertIn(key, st)
        for iface in ("wl_compositor", "wl_shm", "xdg_wm_base", "wl_output"):
            self.assertIn(iface, st["bound_globals"])
        rc, err = self.finish(b)
        self.assertEqual(rc, 0, err)
        self.assertIn("fps presented", err)                    # --stats-interval log line

    def test_the_client_learns_size_output_and_dpi(self):
        b = self.start_bridge("--size", "700x500", "--dpi", "192", "--scale", "1")
        res = self.run_client("--seconds", "2")
        self.assertEqual(res["last_configure"], [700, 500])
        self.assertEqual(res["buffer"], [700, 500])
        self.assertEqual((res["output"]["width"], res["output"]["height"], res["output"]["scale"]), (700, 500, 1))
        self.assertAlmostEqual(res["output"]["mm_width"], 700 * 25.4 / 192, delta=1)   # DPI -> physical size
        self.assertEqual(self.finish(b)[0], 0)

    def test_output_scale_divides_the_configure_size(self):
        b = self.start_bridge("--size", "800x600", "--scale", "2")
        res = self.run_client("--seconds", "2")
        self.assertEqual(res["last_configure"], [400, 300])
        self.assertEqual(res["output"]["scale"], 2)
        self.assertEqual(self.finish(b)[0], 0)

    def test_window_resize_reaches_the_client(self):
        if not have("xdotool"):
            self.skipTest("xdotool not installed")
        b = self.start_bridge("--size", "640x400")
        c = self.start_client("--seconds", "4")
        time.sleep(1.2)
        wid = subprocess.run(["xdotool", "search", "--class", "androix"], env=self.env, capture_output=True,
                             text=True).stdout.split()[0]
        subprocess.run(["xdotool", "windowsize", wid, "900", "600"], env=self.env, check=True)
        out, _ = c.communicate(timeout=20)
        res = json.loads(out.strip().splitlines()[-1])
        self.assertEqual(res["last_configure"], [900, 600])
        self.assertEqual(res["buffer"], [900, 600])
        self.assertGreaterEqual(res["resizes"], 2)
        self.assertEqual(self.finish(b)[0], 0)

    def test_fullscreen_through_a_window_manager(self):
        if not have("openbox", "xdotool"):
            self.skipTest("openbox/xdotool not installed")
        wm = subprocess.Popen(["openbox"], env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(wm)
        time.sleep(0.8)
        b = self.start_bridge("--size", "640x400")
        c = self.start_client("--seconds", "5", "--fullscreen-after", "30")      # client asks for fullscreen
        out, _ = c.communicate(timeout=20)
        res = json.loads(out.strip().splitlines()[-1])
        self.assertEqual(res["last_configure"], [1600, 900])
        self.assertTrue(res["state"]["fullscreen"])
        self.assertEqual(self.finish(b)[0], 0)

    def test_closing_hides_the_window_and_sigusr1_shows_it(self):
        if not have("openbox", "xdotool"):
            self.skipTest("openbox/xdotool not installed")
        wm = subprocess.Popen(["openbox"], env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(wm)
        time.sleep(0.8)
        b = self.start_bridge("--size", "640x400")
        c = self.start_client("--seconds", "6")
        def visible():
            return bool(subprocess.run(["xdotool", "search", "--onlyvisible", "--class", "androix"], env=self.env,
                                       capture_output=True, text=True).stdout.split())
        time.sleep(1.5)
        self.assertTrue(visible())
        subprocess.run(["xdotool", "key", "alt+F4"], env=self.env)        # WM sends WM_DELETE_WINDOW
        time.sleep(0.8)
        self.assertFalse(visible())
        self.assertIsNone(b.poll(), "the bridge must survive a closed window")
        b.send_signal(signal.SIGUSR1)
        time.sleep(0.8)
        self.assertTrue(visible())
        c.wait(timeout=20)
        self.assertEqual(self.finish(b)[0], 0)

    def test_no_show_keeps_the_window_unmapped_until_sigusr1(self):
        if not have("xdotool"):
            self.skipTest("xdotool not installed")
        b = self.start_bridge("--size", "640x400", "--no-show")
        c = self.start_client("--seconds", "4")
        time.sleep(1.2)
        q = ["xdotool", "search", "--onlyvisible", "--class", "androix"]
        self.assertEqual(subprocess.run(q, env=self.env, capture_output=True, text=True).stdout.split(), [])
        b.send_signal(signal.SIGUSR1)
        time.sleep(0.6)
        self.assertNotEqual(subprocess.run(q, env=self.env, capture_output=True, text=True).stdout.split(), [])
        c.wait(timeout=20)
        self.assertEqual(self.finish(b)[0], 0)

    def test_window_destroyed_by_someone_else_ends_the_bridge_with_an_error(self):
        if not have("xdotool"):
            self.skipTest("xdotool not installed")
        b = self.start_bridge("--size", "640x400")
        c = self.start_client("--seconds", "6")
        time.sleep(1.2)
        wid = subprocess.run(["xdotool", "search", "--class", "androix"], env=self.env, capture_output=True,
                             text=True).stdout.split()[0]
        # XDestroyWindow is what is meant; "windowkill" cuts the whole X connection (XKillClient)
        if subprocess.run(["xdotool", "windowclose", wid], env=self.env, capture_output=True).returncode != 0:
            self.skipTest("this xdotool has no windowclose")
        out, err = b.communicate(timeout=10)
        self.assertEqual(b.returncode, 1)
        self.assertIn("destroyed", err)
        c.kill()

    def test_losing_the_android_client_does_not_take_the_bridge_down(self):
        b = self.start_bridge("--size", "640x400")
        c = self.start_client("--seconds", "30")
        time.sleep(1.0)
        c.kill()
        c.wait()
        time.sleep(0.5)
        self.assertIsNone(b.poll())
        res = self.run_client("--seconds", "1")             # a new client works at once
        self.assertGreater(res["frames"], 10)
        rc, err = self.finish(b)
        self.assertEqual(rc, 0, err)
        self.assertIn("disconnected", err)

    def test_a_second_bridge_on_the_same_socket_is_refused(self):
        b = self.start_bridge("--size", "640x400")
        r = subprocess.run([self.bridge, "--socket", self.sock], env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(r.returncode, 1)
        self.assertIn("already running", r.stderr)
        self.assertEqual(self.finish(b)[0], 0)

    def test_socket_is_removed_on_exit_and_systemd_is_told_when_ready(self):
        notify = str(self.run_dir / "notify.sock")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        srv.bind(notify)
        srv.settimeout(10)
        try:
            b = self.start_bridge("--size", "640x400", env=dict(self.env, NOTIFY_SOCKET=notify))
            msg = srv.recv(512).decode()
        finally:
            srv.close()
        self.assertIn("READY=1", msg)
        self.assertEqual(self.finish(b)[0], 0)
        self.assertFalse((self.run_dir / self.sock).exists())

    def test_run_for_exits_by_itself(self):
        b = self.start_bridge("--size", "640x400", "--run-for", "2")
        b.wait(timeout=10)
        self.assertEqual(b.returncode, 0)

    def test_xserver_loss_is_reported_not_hung(self):
        # a second, throw-away X server that we kill under the bridge
        x2, disp = start_xvfb("800x600x24")
        self.assertIsNotNone(x2, "second Xvfb did not start")
        self.procs.append(x2)
        b = self.start_bridge("--size", "400x300", "--display", disp)
        c = self.start_client("--seconds", "10")
        time.sleep(1.2)
        x2.kill()
        out, err = b.communicate(timeout=15)
        self.assertEqual(b.returncode, 1)
        self.assertIn("lost the connection to the X server", err)
        c.kill()


@unittest.skipUnless(CAN_X, "Xvfb/xwd/xdpyinfo or the build dependencies are missing")
class PythonSideWithTheRealBridge(unittest.TestCase):
    """tools/actions/display.py driving the real androix-bridge on a real (virtual) X server, no mocks."""

    @classmethod
    def setUpClass(cls):
        import _engine  # noqa: F401
        from tools.actions import display
        cls.dp = display
        cls.build = Build.ensure()
        cls.tmp = tempfile.TemporaryDirectory(prefix="androix-pyside-")
        cls.xvfb, cls.display = start_xvfb("1280x800x24")
        if not cls.xvfb:
            raise unittest.SkipTest("Xvfb did not start")

    @classmethod
    def tearDownClass(cls):
        cls.xvfb.terminate()
        cls.xvfb.wait(timeout=10)
        cls.tmp.cleanup()

    def setUp(self):
        run = Path(self.tmp.name) / "run"
        run.mkdir(mode=0o700, exist_ok=True)
        self.env = dict(os.environ, DISPLAY=self.display, XDG_RUNTIME_DIR=str(run),
                        XDG_STATE_HOME=str(Path(self.tmp.name) / "state"))
        from unittest import mock
        self.patches = [mock.patch.dict(os.environ, self.env), mock.patch.object(self.dp, "search_dirs",
                                                                              return_value=[str(self.build)])]
        for p in self.patches:
            p.start()

    def tearDown(self):
        self.dp.stop_bridge()
        for p in self.patches:
            p.stop()

    def test_probe_start_status_show_stop(self):
        dp = self.dp
        info = dp.probe(self.env)
        self.assertEqual(info["screen_width"], 1280)
        density = dp.effective_density({}, info, self.env)
        self.assertEqual(density % 4, 0)
        pid, started = dp.start_bridge(self.env, dp.options_from_args(
            type("A", (), {"size": "640x400", "present": "auto"})()))
        self.assertTrue(started)
        self.assertEqual(dp.running_bridge_pid(), pid)
        self.assertEqual(dp.start_bridge(self.env, {}), (pid, False))          # idempotent
        self.assertTrue(os.path.exists(dp.socket_path(self.env)))
        time.sleep(2.2)                                                          # first stats file
        st = dp.read_stats(self.env)
        self.assertEqual((st["window"]["width"], st["window"]["height"]), (640, 400))
        info = dp.status_info(self.env)
        self.assertTrue(info["bridge_running"])
        self.assertTrue(any("wl_shm" in line for line in info["acceleration"]) or any("bridge -> X11" in line for line in info["acceleration"]))
        self.assertEqual(dp.show_window(), pid)
        self.assertTrue(dp.stop_bridge())
        for _ in range(50):
            if not dp.is_bridge_pid(pid):
                break
            time.sleep(0.1)
        self.assertFalse(dp.is_bridge_pid(pid))
        self.assertFalse(os.path.exists(dp.socket_path(self.env)))
        self.assertFalse(dp.stop_bridge())

    def test_display_test_command_reports_fps_and_cpu(self):
        import io
        lines = []
        rc = self.dp.run_test(type("A", (), {"seconds": 2, "size": "640x400", "present": "auto", "uncapped": False})(),
                              out=lines.append)
        text = "\n".join(lines)
        self.assertEqual(rc, 0)
        self.assertIn("NOT Android", text)
        self.assertIn("Client:", text)
        self.assertIn("Bridge CPU:", text)
        fps = float(text.split("= ")[1].split(" fps")[0])
        self.assertTrue(40 < fps < 75, fps)

    def test_a_bridge_that_cannot_start_gives_a_readable_error(self):
        env = dict(self.env, DISPLAY=":97")                                   # no such X server
        with self.assertRaises(self.dp.DisplayError) as cm:
            self.dp.probe(env)
        self.assertIn("not usable", str(cm.exception))
        self.assertIn("cannot connect to the X server", str(cm.exception))


@unittest.skipUnless(CAN_X, "Xvfb/xwd/xdpyinfo or the build dependencies are missing")
class MultiWindow(OnXvfb):
    """Phase 5: --mode multi, one X11 window per Android toplevel. Each client process stands in for one
    Android task (its own wl_client, surface, xdg_toplevel, app id and title)."""

    def need(self, *tools):
        if not have(*tools):
            self.skipTest("/".join(tools) + " not installed")

    def wm(self):
        self.need("openbox", "xdotool")
        p = subprocess.Popen(["openbox"], env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(p)
        time.sleep(0.8)

    def windows(self, cls, visible=False):
        cmd = ["xdotool", "search"] + (["--onlyvisible"] if visible else []) + ["--class", cls]
        return subprocess.run(cmd, env=self.env, capture_output=True, text=True).stdout.split()

    def xprop(self, wid, prop):
        return subprocess.run(["xprop", "-id", wid, prop], env=self.env, capture_output=True, text=True).stdout

    def wait_windows(self, cls, count, timeout=8.0, **kw):
        end = time.time() + timeout
        found = []
        while time.time() < end:
            found = self.windows(cls, **kw)
            if len(found) == count:
                return found
            time.sleep(0.2)
        self.fail("expected {} window(s) of class {}, found {}".format(count, cls, found))

    def result(self, client, timeout=30):
        out, _ = client.communicate(timeout=timeout)
        return json.loads(out.strip().splitlines()[-1])

    # ---- identity
    def test_every_toplevel_gets_its_own_window_with_title_and_class(self):
        self.need("xdotool", "xprop")
        b = self.start_bridge("--mode", "multi")
        c1 = self.start_client("--seconds", "5", "--app-id", "com.example.one", "--title", "One")
        c2 = self.start_client("--seconds", "5", "--app-id", "com.example.two", "--title", "Two")
        w1 = self.wait_windows("waydroid.com.example.one", 1)[0]
        w2 = self.wait_windows("waydroid.com.example.two", 1)[0]
        self.assertNotEqual(w1, w2)
        self.assertEqual(self.windows("androix$"), [])                    # no empty desktop window in this mode
        def name(w):
            return subprocess.run(["xdotool", "getwindowname", w], env=self.env, capture_output=True,
                                  text=True).stdout.strip()

        self.assertEqual((name(w1), name(w2)), ("One", "Two"))
        self.assertIn('"waydroid.com.example.one", "waydroid.com.example.one"', self.xprop(w1, "WM_CLASS"))
        self.assertIn("_NET_WM_PID", self.xprop(w1, "_NET_WM_PID"))
        st = self.load_stats(b, wait=1.5)
        self.assertEqual(st["mode"], "multi")
        self.assertEqual(sorted(w["title"] for w in st["windows"]), ["One", "Two"])
        self.assertEqual(sorted(w["package"] for w in st["windows"]), ["com.example.one", "com.example.two"])
        self.result(c1)
        self.result(c2)
        self.assertEqual(self.finish(b)[0], 0)

    def test_the_window_goes_when_the_toplevel_goes(self):
        self.need("xdotool")
        b = self.start_bridge("--mode", "multi")
        c = self.start_client("--seconds", "2", "--app-id", "com.example.gone")
        self.wait_windows("waydroid.com.example.gone", 1)
        self.result(c)
        self.wait_windows("waydroid.com.example.gone", 0)
        self.assertEqual(self.finish(b)[0], 0)

    def test_title_changes_follow_android(self):
        self.need("xdotool")
        b = self.start_bridge("--mode", "multi")
        c = self.start_client("--seconds", "4", "--app-id", "com.example.t", "--title", "Before",
                              "--title-after", "20", "--new-title", "After \u09ac\u09be\u0982\u09b2\u09be")
        w = self.wait_windows("waydroid.com.example.t", 1)[0]
        time.sleep(2.5)
        title = subprocess.run(["xdotool", "getwindowname", w], env=self.env, capture_output=True, text=True).stdout
        self.assertEqual(title.strip(), "After \u09ac\u09be\u0982\u09b2\u09be")
        self.result(c)
        self.assertEqual(self.finish(b)[0], 0)

    def test_window_icon_comes_from_the_icon_directory(self):
        self.need("xdotool", "xprop")
        from test_winmap import make_png, rand_rows
        import random
        icons = Path(self.tmp.name) / "icons"
        icons.mkdir(exist_ok=True)
        (icons / "com.example.icon.png").write_bytes(make_png(8, 8, 6, 8, rand_rows(random.Random(1), 8, 8, 4, 8)))
        b = self.start_bridge("--mode", "multi", "--icon-dir", str(icons))
        c1 = self.start_client("--seconds", "4", "--app-id", "com.example.icon")
        c2 = self.start_client("--seconds", "4", "--app-id", "com.example.noicon")
        w1 = self.wait_windows("waydroid.com.example.icon", 1)[0]
        w2 = self.wait_windows("waydroid.com.example.noicon", 1)[0]
        self.assertRegex(self.xprop(w1, "_NET_WM_ICON"), r"_NET_WM_ICON\(CARDINAL\) = (8, 8,|\s*Icon \(8 x 8\))")   # newer xprop draws it
        self.assertIn("not found", self.xprop(w2, "_NET_WM_ICON"))
        self.result(c1)
        self.result(c2)
        self.assertEqual(self.finish(b)[0], 0)

    def test_hostile_names_do_not_escape_the_icon_directory(self):
        self.need("xdotool")
        outside = Path(self.tmp.name) / "outside.png"
        outside.write_bytes(b"not an icon")
        icons = Path(self.tmp.name) / "icons2"
        icons.mkdir(exist_ok=True)
        b = self.start_bridge("--mode", "multi", "--icon-dir", str(icons))
        c = self.start_client("--seconds", "3", "--app-id", "../outside")
        self.wait_windows("outside", 1)
        self.result(c)
        self.assertEqual(self.finish(b)[0], 0)           # no crash, no complaint

    # ---- state and size
    def test_resizing_one_window_tells_only_that_client(self):
        self.need("xdotool")
        b = self.start_bridge("--mode", "multi")
        c1 = self.start_client("--seconds", "5", "--app-id", "com.example.a", "--size", "500x400")
        c2 = self.start_client("--seconds", "5", "--app-id", "com.example.b", "--size", "420x300")
        w1 = self.wait_windows("waydroid.com.example.a", 1)[0]
        self.wait_windows("waydroid.com.example.b", 1)
        time.sleep(0.8)
        subprocess.run(["xdotool", "windowsize", w1, "700", "450"], env=self.env, check=True)
        r1, r2 = self.result(c1), self.result(c2)
        self.assertEqual(r1["last_configure"], [700, 450])
        self.assertEqual(r1["buffer"], [700, 450])
        self.assertEqual(r2["buffer"], [420, 300])
        self.assertEqual(self.finish(b)[0], 0)

    def test_a_window_starts_at_the_size_of_its_first_buffer(self):
        self.need("xdotool")
        b = self.start_bridge("--mode", "multi")
        c = self.start_client("--seconds", "3", "--app-id", "com.example.size", "--size", "533x377")
        w = self.wait_windows("waydroid.com.example.size", 1)[0]
        geom = subprocess.run(["xdotool", "getwindowgeometry", w], env=self.env, capture_output=True, text=True).stdout
        self.assertIn("533x377", geom)
        self.result(c)
        self.assertEqual(self.finish(b)[0], 0)

    def test_min_and_max_size_become_window_manager_hints(self):
        self.need("xdotool", "xprop")
        b = self.start_bridge("--mode", "multi")
        c = self.start_client("--seconds", "3", "--app-id", "com.example.hints", "--min-size", "300x200",
                              "--max-size", "800x600")
        w = self.wait_windows("waydroid.com.example.hints", 1)[0]
        time.sleep(0.5)
        hints = self.xprop(w, "WM_NORMAL_HINTS")
        self.assertIn("minimum size: 300 by 200", hints)
        self.assertIn("maximum size: 800 by 600", hints)
        self.result(c)
        self.assertEqual(self.finish(b)[0], 0)

    def test_maximize_through_the_window_manager(self):
        self.wm()
        b = self.start_bridge("--mode", "multi")
        c = self.start_client("--seconds", "5", "--app-id", "com.example.max", "--maximize-after", "20")
        res = self.result(c)
        self.assertTrue(res["state"]["maximized"], res)
        self.assertEqual(self.finish(b)[0], 0)

    def test_fullscreen_of_one_window_only(self):
        self.wm()
        b = self.start_bridge("--mode", "multi")
        c1 = self.start_client("--seconds", "5", "--app-id", "com.example.f1", "--fullscreen-after", "20")
        c2 = self.start_client("--seconds", "5", "--app-id", "com.example.f2")
        r1, r2 = self.result(c1), self.result(c2)
        self.assertTrue(r1["state"]["fullscreen"])
        self.assertFalse(r2["state"]["fullscreen"])
        self.assertEqual(self.finish(b)[0], 0)

    def test_minimized_windows_stop_getting_frame_callbacks(self):
        self.wm()
        b = self.start_bridge("--mode", "multi")
        c1 = self.start_client("--seconds", "4", "--app-id", "com.example.min", "--minimize-after", "10")
        c2 = self.start_client("--seconds", "4", "--app-id", "com.example.vis")
        r1, r2 = self.result(c1), self.result(c2)
        self.assertLess(r1["frames"], 40, r1)               # throttled after it was minimized
        self.assertGreater(r2["frames"], 120, r2)           # the other window is unaffected
        self.assertEqual(self.finish(b)[0], 0)

    # ---- closing
    def test_closing_a_window_asks_android_to_close_that_task(self):
        self.wm()
        b = self.start_bridge("--mode", "multi")
        c1 = self.start_client("--seconds", "20", "--app-id", "com.example.c1")
        c2 = self.start_client("--seconds", "6", "--app-id", "com.example.c2")
        w1 = self.wait_windows("waydroid.com.example.c1", 1)[0]
        self.wait_windows("waydroid.com.example.c2", 1)
        time.sleep(0.5)
        subprocess.run(["xdotool", "windowactivate", "--sync", w1], env=self.env)
        subprocess.run(["xdotool", "key", "alt+F4"], env=self.env)             # WM_DELETE_WINDOW
        r1 = self.result(c1, timeout=15)
        self.assertTrue(r1["closed"], r1)
        self.wait_windows("waydroid.com.example.c1", 0)
        self.assertEqual(len(self.windows("waydroid.com.example.c2")), 1)       # the other task lives on
        self.result(c2)
        self.assertEqual(self.finish(b)[0], 0)

    def test_a_task_that_refuses_to_close_keeps_its_window(self):
        self.wm()
        b = self.start_bridge("--mode", "multi")
        c = self.start_client("--seconds", "5", "--app-id", "com.example.stubborn", "--ignore-close")
        w = self.wait_windows("waydroid.com.example.stubborn", 1)[0]
        time.sleep(0.5)
        subprocess.run(["xdotool", "windowactivate", "--sync", w], env=self.env)
        subprocess.run(["xdotool", "key", "alt+F4"], env=self.env)
        res = self.result(c)
        self.assertGreaterEqual(res["close_events"], 1)
        self.assertFalse(res["closed"])
        self.assertEqual(self.finish(b)[0], 0)

    def test_a_window_destroyed_from_outside_does_not_stop_the_bridge(self):
        self.need("xdotool")
        b = self.start_bridge("--mode", "multi")
        c1 = self.start_client("--seconds", "5", "--app-id", "com.example.d1", "--ignore-close")
        c2 = self.start_client("--seconds", "5", "--app-id", "com.example.d2")
        w1 = self.wait_windows("waydroid.com.example.d1", 1)[0]
        self.wait_windows("waydroid.com.example.d2", 1)
        subprocess.run(["xdotool", "windowclose", w1], env=self.env)
        time.sleep(1.0)
        self.assertIsNone(b.poll(), "the bridge must survive")
        r1, r2 = self.result(c1), self.result(c2)
        self.assertGreaterEqual(r1["close_events"], 1)
        self.assertGreater(r2["frames"], 100)
        self.assertEqual(self.finish(b)[0], 0)

    # ---- show / hide, modes
    def test_no_show_holds_every_window_until_sigusr1(self):
        self.need("xdotool")
        b = self.start_bridge("--mode", "multi", "--no-show")
        c1 = self.start_client("--seconds", "5", "--app-id", "com.example.h1")
        c2 = self.start_client("--seconds", "5", "--app-id", "com.example.h2")
        self.wait_windows("waydroid.com.example.h1", 1)
        self.wait_windows("waydroid.com.example.h2", 1)
        time.sleep(0.5)
        self.assertEqual(self.windows("waydroid.com.example", visible=True), [])
        b.send_signal(signal.SIGUSR1)
        self.wait_windows("waydroid.com.example.h1", 1, visible=True)
        self.wait_windows("waydroid.com.example.h2", 1, visible=True)
        self.result(c1)
        self.result(c2)
        self.assertEqual(self.finish(b)[0], 0)

    def test_desktop_mode_still_shows_only_the_first_toplevel(self):
        self.need("xdotool")
        b = self.start_bridge("--size", "640x400")
        c1 = self.start_client("--seconds", "4", "--app-id", "com.example.first")
        time.sleep(1.0)
        c2 = self.start_client("--seconds", "3", "--app-id", "com.example.second")
        self.assertEqual(len(self.windows("androix$")), 1)
        self.assertEqual(self.windows("waydroid.com.example"), [])
        r2 = self.result(c2)
        self.assertGreater(r2["frames"], 100, "the ignored toplevel must not stall")
        self.result(c1)
        st = self.load_stats(b, wait=0.2)
        self.assertEqual(st["mode"], "desktop")
        self.assertEqual(self.finish(b)[0], 0)

    def test_multi_mode_output_is_the_whole_screen(self):
        b = self.start_bridge("--mode", "multi")
        res = self.run_client("--seconds", "1", "--app-id", "com.example.out")
        self.assertEqual((res["output"]["width"], res["output"]["height"]), (1600, 900))
        self.assertEqual(self.finish(b)[0], 0)

    def test_stats_list_windows_with_stacking_and_focus(self):
        self.wm()
        b = self.start_bridge("--mode", "multi")
        c1 = self.start_client("--seconds", "5", "--app-id", "com.example.s1")
        c2 = self.start_client("--seconds", "5", "--app-id", "com.example.s2")
        self.wait_windows("waydroid.com.example.s1", 1)
        self.wait_windows("waydroid.com.example.s2", 1)
        st = self.load_stats(b, wait=2.5)
        wins = {w["package"]: w for w in st["windows"]}
        self.assertEqual(set(wins), {"com.example.s1", "com.example.s2"})
        self.assertTrue(all(w["mapped"] and w["stack"] >= 0 for w in wins.values()), wins)
        self.assertEqual(sum(1 for w in wins.values() if w["focused"]), 1, wins)
        self.result(c1)
        self.result(c2)
        self.assertEqual(self.finish(b)[0], 0)

    def test_bad_mode_is_a_usage_error(self):
        r = subprocess.run([self.bridge, "--mode", "tiled"], env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn("desktop|multi", r.stderr)

    def test_many_windows_come_and_go_without_leaking_or_crashing(self):
        self.need("xdotool")
        b = self.start_bridge("--mode", "multi")
        for i in range(6):
            cs = [self.start_client("--seconds", "1", "--app-id", "com.example.m%d" % k) for k in range(4)]
            for c in cs:
                self.result(c)
        self.wait_windows("waydroid.com.example", 0)
        self.assertIsNone(b.poll())
        self.assertEqual(self.finish(b)[0], 0)


if __name__ == "__main__":
    unittest.main()
