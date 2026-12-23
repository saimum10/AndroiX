"""Phase 6: keyboard, mouse, touch, capture and Unicode text through the real androix-bridge on a private Xvfb.

xdotool plays the user and androix-test-client --log-input plays the image's hwcomposer (it prints the Wayland
events it receives). Skipped when the build dependencies, Xvfb, xdotool or openbox are missing. What Android
itself does with these events is NOT proven here."""
import os
import queue
import shutil
import socket
import subprocess
import threading
import time
import unittest

from tests.test_bridge import CAN_X, Build, OnXvfb

CAN_INPUT = CAN_X and all(shutil.which(t) for t in ("xdotool", "openbox"))

K_ESC, K_TAB, K_Q, K_ENTER, K_CTRL, K_A, K_S, K_D, K_SHIFT, K_V, K_B = 1, 15, 16, 28, 29, 30, 31, 32, 42, 47, 48
K_ALT, K_SPACE, K_MENU, K_BACK, K_HOME, K_META = 56, 57, 139, 158, 172, 125
BTN_LEFT, BTN_RIGHT, BTN_MIDDLE = 272, 273, 274


class Log:
    """Collects the client's "EV ..." lines in a thread."""

    def __init__(self, proc):
        self.q = queue.Queue()
        self.seen = []
        threading.Thread(target=self._read, args=(proc.stdout,), daemon=True).start()

    def _read(self, stream):
        for line in stream:
            if line.startswith("EV "):
                self.q.put(line[3:].rstrip("\n"))

    def wait(self, want, timeout=5.0):
        """The first new line that starts with `want`."""
        end = time.time() + timeout
        while time.time() < end:
            try:
                line = self.q.get(timeout=0.1)
            except queue.Empty:
                continue
            self.seen.append(line)
            if line == want or line.startswith(want + " "):
                return line
        raise AssertionError("no {!r} within {} s; got {}".format(want, timeout, self.seen[-25:]))

    def drain(self, settle=0.4):
        time.sleep(settle)
        out = []
        while not self.q.empty():
            out.append(self.q.get())
        self.seen += out
        return out


def keys(lines):
    return [(int(line.split()[1]), int(line.split()[2])) for line in lines if line.startswith("key ")]


@unittest.skipUnless(CAN_INPUT and shutil.which("setxkbmap"), "Xvfb/xdotool/openbox or the build dependencies are missing")
class Input(OnXvfb):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env.pop("XMODIFIERS", None)
        cls.wm = subprocess.Popen(["openbox"], env=cls.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1.0)

    @classmethod
    def tearDownClass(cls):
        cls.wm.terminate()
        cls.wm.wait(timeout=10)
        super().tearDownClass()

    def xdo(self, *args):
        r = subprocess.run(["xdotool"] + [str(a) for a in args], env=self.env, capture_output=True, text=True,
                           timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def up(self, *bridge_args, client=(), env=None):
        """Bridge + client with a focused window; returns (bridge, log, window id)."""
        self.xdo("mousemove", 1590, 890)
        self.xdo("keyup", "shift", "keyup", "ctrl", "keyup", "alt")
        # clipboard sync off: these tests watch what *typing* puts on the clipboard (test_clipsync.py covers sync)
        bridge = self.start_bridge("--size", "640x480", "--clipboard", "off", *bridge_args, env=env)
        cl = self.start_client("--log-input", "--seconds", "60", "--app-id", "com.example.app", *client)
        log = Log(cl)
        self.client_proc = cl
        log.wait("keymap")
        self.assertNotIn("keymap INVALID", log.seen)
        win = None
        for _ in range(100):
            r = subprocess.run(["xdotool", "search", "--onlyvisible", "--pid", str(bridge.pid)], env=self.env,
                               capture_output=True, text=True)
            if r.stdout.strip():
                win = r.stdout.split()[0]
                break
            time.sleep(0.05)
        self.assertIsNotNone(win, "the bridge never showed a window")
        time.sleep(0.3)
        self.xdo("windowactivate", "--sync", win)
        log.wait("kbd-enter")
        log.drain()
        return bridge, log, win

    def move(self, win, x, y):
        self.xdo("mousemove", "--window", win, x, y)

    def ctl(self, text):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            s.sendto(text.encode(), str(self.run_dir / (self.sock + ".ctl")))
        finally:
            s.close()

    # -- keyboard
    def test_keys_arrive_as_evdev_codes_in_order(self):
        _, log, _ = self.up()
        self.xdo("key", "a", "shift+b", "Escape", "Return")
        got = keys(log.drain())
        self.assertEqual(got, [(K_A, 1), (K_A, 0), (K_SHIFT, 1), (K_B, 1), (K_SHIFT, 0), (K_B, 0),  # xdotool's order
                               (K_ESC, 1), (K_ESC, 0), (K_ENTER, 1), (K_ENTER, 0)])

    def test_a_held_key_is_pressed_once_and_released_when_focus_leaves(self):
        _, log, win = self.up()
        self.xdo("keydown", "a")
        time.sleep(1.2)          # longer than the X autorepeat delay
        self.assertEqual(keys(log.drain()), [(K_A, 1)])
        self.xdo("windowminimize", win)
        lines = log.drain(1.0)
        self.assertIn((K_A, 0), keys(lines))
        self.assertIn("kbd-leave", lines)
        self.xdo("keyup", "a")

    def test_navigation_hotkeys(self):
        _, log, _ = self.up()
        for combo, code in (("alt+Left", K_BACK), ("alt+Home", K_HOME), ("alt+Down", K_MENU)):
            self.xdo("key", combo)
            got = keys(log.drain())
            self.assertIn((code, 1), got, combo)
            self.assertIn((code, 0), got, combo)
            # Alt is lifted while the key is sent, and nothing stays pressed
            self.assertLess(got.index((K_ALT, 0)), got.index((code, 1)), combo)
            held = {}
            for k, v in got:
                held[k] = v
            self.assertEqual([k for k, v in held.items() if v], [], combo)
        self.xdo("key", "alt+Up")
        got = keys(log.drain())
        self.assertEqual([g for g in got if g[0] in (K_META, K_TAB)], [(K_META, 1), (K_TAB, 1), (K_TAB, 0), (K_META, 0)])

    def test_a_hotkey_can_be_changed_and_disabled(self):
        _, log, _ = self.up("--hotkey", "back=ctrl+b", "--hotkey", "home=none")
        self.xdo("key", "ctrl+b")
        got = keys(log.drain())
        self.assertIn((K_BACK, 1), got)
        self.assertNotIn((K_B, 1), got)
        self.xdo("key", "alt+Home")
        self.assertNotIn(K_HOME, [k for k, _ in keys(log.drain())])

    def test_f11_still_toggles_fullscreen(self):
        bridge, log, _ = self.up()
        self.xdo("key", "F11")
        self.assertTrue(self.load_stats(bridge)["window"]["fullscreen"])
        self.assertNotIn(87, [k for k, _ in keys(log.drain())])

    # -- Unicode
    def test_a_bangla_layout_is_pasted_through_the_clipboard(self):
        subprocess.run(["setxkbmap", "bd"], env=self.env, check=True)
        try:
            _, log, _ = self.up()
            self.xdo("key", 44)             # X keycode of the J key; in the "bd" layout it types ka
            line = log.wait("clipboard")
            text = line.split(" ", 1)[1]
            self.assertTrue(any("\u0980" <= c <= "\u09ff" for c in text), text)
            got = keys(log.drain())
            self.assertEqual(got, [(K_CTRL, 1), (K_V, 1), (K_V, 0), (K_CTRL, 0)])
        finally:
            subprocess.run(["setxkbmap", "us"], env=self.env, check=True)

    def test_text_keeps_its_place_among_the_keys(self):
        bridge, log, _ = self.up()
        self.ctl("type বাংলা ভাষা")
        self.xdo("key", "Return")
        lines = log.drain(1.0)
        self.assertIn("clipboard বাংলা ভাষা", lines)
        got = keys(lines)
        self.assertLess(got.index((K_V, 1)), got.index((K_ENTER, 1)))
        self.assertEqual(self.load_stats(bridge)["input"]["texts"], 1)

    def test_several_texts_in_a_row_lose_nothing(self):
        _, log, _ = self.up()
        parts = ["আমি ", "বাংলায় ", "গান ", "গাই ", "😀"]
        for p in parts:
            self.ctl("type " + p)
        lines = log.drain(2.0)
        self.assertEqual("".join(line[len("clipboard "):] for line in lines if line.startswith("clipboard ")), "".join(parts))

    def test_ascii_text_is_typed_without_the_clipboard(self):
        _, log, _ = self.up()
        self.ctl("type aB?")
        lines = log.drain(0.8)
        self.assertFalse([line for line in lines if line.startswith("clipboard")])
        self.assertEqual(keys(lines), [(K_A, 1), (K_A, 0), (K_SHIFT, 1), (K_B, 1), (K_B, 0), (K_SHIFT, 0),
                                       (K_SHIFT, 1), (53, 1), (53, 0), (K_SHIFT, 0)])

    def test_the_x11_clipboard_path_restores_what_the_user_had(self):
        if not shutil.which("xclip"):
            self.skipTest("xclip is missing")
        subprocess.run(["xclip", "-selection", "clipboard", "-i"], input=b"my own text", env=self.env, check=True,
                       timeout=10, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def paste():
            return subprocess.run(["xclip", "-selection", "clipboard", "-o"], env=self.env, capture_output=True,
                                  timeout=10).stdout.decode()

        bridge, log, _win = self.up("--paste", "x11")
        self.ctl("type কখগ")
        log.wait("key %d 1" % K_V)
        self.assertEqual(paste(), "কখগ")                 # Android's host clipboard service reads this
        time.sleep(2.5)
        self.assertEqual(paste(), "my own text")
        self.assertEqual(self.load_stats(bridge)["input"]["texts_failed"], 0)
        # a focus change in the middle of typing must not leave the typed text on the clipboard either
        self.ctl("type ঘঙচ")
        time.sleep(0.45)
        self.xdo("windowminimize", _win)
        time.sleep(3.0)
        self.assertEqual(paste(), "my own text")

    def test_control_keys_work_without_the_window_having_focus(self):
        _, log, win = self.up()
        self.xdo("windowminimize", win)
        log.wait("kbd-leave")
        log.drain()
        self.ctl("key back")
        lines = log.drain(0.8)
        self.assertEqual(keys(lines), [(K_BACK, 1), (K_BACK, 0)])
        self.assertLess(lines.index("kbd-enter"), lines.index("kbd-leave"))

    def test_bad_control_messages_are_survived(self):
        bridge, log, _ = self.up()
        for m in ("", "nonsense", "type", "key nope", "set pointer sideways", "x" * 9000):
            self.ctl(m)
        self.ctl("type \udcff".encode("utf-8", "surrogatepass").decode("latin-1"))
        self.xdo("key", "a")
        self.assertIn((K_A, 1), keys(log.drain()))
        self.assertIsNone(bridge.poll())

    # -- pointer
    def test_motion_click_right_click_and_middle(self):
        _, log, win = self.up()
        self.move(win, 100, 50)
        log.wait("motion 100 50")
        self.xdo("click", 1, "click", 3, "click", 2)
        got = [line for line in log.drain() if line.startswith("button")]
        self.assertEqual(got, ["button %d %d" % (b, s) for b in (BTN_LEFT, BTN_RIGHT, BTN_MIDDLE) for s in (1, 0)])

    def test_drag_outside_the_window_is_clamped_and_released(self):
        _, log, win = self.up()
        self.move(win, 100, 100)
        self.xdo("mousedown", 1)
        self.move(win, 200, 150)
        log.wait("motion 200 150")
        self.xdo("mousemove", 1500, 850)
        self.xdo("mouseup", 1)
        lines = log.drain()
        self.assertIn("motion 639 479", lines)
        self.assertIn("button %d 0" % BTN_LEFT, lines)
        self.assertIn("ptr-leave", lines)

    def test_scroll_wheel_both_axes(self):
        _, log, win = self.up()
        self.move(win, 300, 200)
        log.drain()
        for button, axis, value in ((4, 0, -10), (5, 0, 10), (6, 1, -10), (7, 1, 10)):
            self.xdo("click", button)
            lines = [line for line in log.drain(0.3) if line.startswith("axis")]
            self.assertEqual(lines, ["axis-source 0", "axis-discrete %d %d" % (axis, value // 10),
                                     "axis %d %d" % (axis, value)])

    def test_right_click_can_mean_back(self):
        _, log, win = self.up("--right-click", "back")
        self.move(win, 100, 100)
        log.drain()
        self.xdo("click", 3)
        lines = log.drain()
        self.assertEqual(keys(lines), [(K_BACK, 1), (K_BACK, 0)])
        self.assertFalse([line for line in lines if line.startswith("button")])

    def test_touch_mode_turns_the_left_button_into_a_finger(self):
        bridge, log, win = self.up("--pointer", "touch")
        self.move(win, 40, 60)
        log.drain()
        self.xdo("mousedown", 1)
        log.wait("touch-down 40 60")
        self.move(win, 90, 120)
        log.wait("touch-motion 90 120")
        self.xdo("mouseup", 1)
        log.wait("touch-up")
        self.assertFalse([line for line in log.drain() if line.startswith("button")])
        self.ctl("set pointer mouse")
        time.sleep(0.2)
        self.xdo("click", 1)
        log.wait("button %d 1" % BTN_LEFT)

    def test_pointer_capture_relative_motion_and_escape_hatch(self):
        bridge, log, win = self.up(client=("--lock-after", "5"))
        deadline = time.time() + 5
        while not self.load_stats(bridge, 1.0)["input"]["captured"]:
            self.assertLess(time.time(), deadline)
        time.sleep(0.3)
        log.drain()
        dx = dy = 0
        for _ in range(5):
            self.xdo("mousemove_relative", "--", 30, -10)
            time.sleep(0.1)
        for line in log.drain():
            self.assertFalse(line.startswith("motion"), line)
            if line.startswith("rel "):
                dx += int(line.split()[1])
                dy += int(line.split()[2])
        self.assertEqual((dx, dy), (150, -50))
        self.xdo("click", 1)
        log.wait("button %d 1" % BTN_LEFT)
        self.xdo("key", "ctrl+alt+p")               # the user takes the pointer back
        log.wait("unlocked")
        self.xdo("mousemove", 1500, 850)
        self.assertIn("x:1500 y:850", self.xdo("getmouselocation"))
        self.assertFalse(self.load_stats(bridge)["input"]["captured"])
        self.move(win, 100, 100)
        self.xdo("click", 1)                        # a click in the window captures again
        log.wait("locked")

    def test_capture_ends_with_focus_and_with_the_app(self):
        bridge, log, win = self.up(client=("--lock-after", "5", "--unlock-after", "200"))
        log.wait("lock-released-by-app", 10)
        self.assertFalse(self.load_stats(bridge)["input"]["captured"])
        self.xdo("mousemove", 1500, 850)
        self.assertIn("x:1500 y:850", self.xdo("getmouselocation"))

    def test_the_client_going_away_frees_the_pointer(self):
        bridge, log, win = self.up(client=("--lock-after", "5"))
        time.sleep(1.0)
        self.client_proc.kill()
        time.sleep(1.0)
        self.xdo("mousemove", 1500, 850)
        self.assertIn("x:1500 y:850", self.xdo("getmouselocation"))
        self.assertIsNone(bridge.poll())

    # -- multi-window mode
    def test_each_window_gets_its_own_input(self):
        bridge = self.start_bridge("--mode", "multi")
        logs = []
        for name in ("one", "two"):
            logs.append(Log(self.start_client("--log-input", "--seconds", "60", "--app-id", "com.ex." + name,
                                              "--title", name, "--size", "300x200")))
            time.sleep(0.8)
        wins = [self.xdo("search", "--onlyvisible", "--name", "^%s$" % n).split()[0] for n in ("one", "two")]
        for i in (0, 1, 0):
            for log in logs:
                log.drain(0.1)
            self.xdo("windowactivate", "--sync", wins[i])
            logs[i].wait("kbd-enter")
            self.xdo("key", "q")
            self.move(wins[i], 10, 20)
            self.xdo("click", 1)
            mine = logs[i].drain()
            self.assertEqual(keys(mine), [(K_Q, 1), (K_Q, 0)])
            self.assertIn("button %d 1" % BTN_LEFT, mine)
            other = logs[1 - i].drain(0.1)
            self.assertEqual(keys(other), [])
            self.assertFalse([line for line in other if line.startswith("button")])
        self.assertIsNone(bridge.poll())


# only this module's own tests: the Phase 4 ones inherited from OnXvfb run in test_bridge
for _name in [n for n in dir(OnXvfb) if n.startswith("test_")]:
    if _name not in Input.__dict__:
        setattr(Input, _name, None)
del OnXvfb

if __name__ == "__main__":
    unittest.main()
