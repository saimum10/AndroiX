"""Gaming input: the C unit test of keys -> touches, and `androix input game`."""
import os
import re
import shutil
import subprocess
import tempfile
import types
import unittest
from unittest import mock

from tests import _engine  # noqa: F401
from tools.actions import display, inputctl, runtime
from tools.helpers import inputcfg

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bridge")


class CUnit(unittest.TestCase):
    @unittest.skipUnless(shutil.which("cc") and os.path.exists("/usr/include/linux/input-event-codes.h"),
                         "needs a C compiler and the Linux headers")
    def test_keys_become_touches(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = os.path.join(tmp, "t")
            subprocess.run(["cc", "-std=gnu11", "-Wall", "-Wextra", "-Werror", "-I", os.path.join(SRC, "src"),
                            os.path.join(SRC, "test", "test-gamemap.c"), os.path.join(SRC, "src", "gamemap.c"),
                            "-lm", "-o", exe], check=True)
            subprocess.run([exe], check=True, capture_output=True)

    def test_python_and_c_agree(self):
        with open(os.path.join(SRC, "src", "gamemap.c")) as f:
            c = f.read()
        self.assertEqual(sorted(re.findall(r'\{ "([\w-]+)", (?:KEY|BTN)_', c)), sorted(inputcfg.GAME_KEYS))
        defaults = {n: (int(x), int(y)) for n, x, y in re.findall(r'"([\w-]+)=(\d+),(\d+)"', c)}
        self.assertEqual(defaults, inputcfg.GAME_DEFAULT_KEYS)
        self.assertIn('"{},{},{}"'.format(*inputcfg.GAME_JOYSTICK), c)
        self.assertIn('"{},{}"'.format(*inputcfg.GAME_LOOK), c)


class Command(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp.name, "XDG_RUNTIME_DIR": tmp.name})
        p.start()
        self.addCleanup(p.stop)
        self.lines, self.sent = [], []

    def game(self, *values, running=False):
        args = types.SimpleNamespace(input_action="game", values=list(values))
        with mock.patch.object(display, "running_bridge_pid", return_value=1 if running else None):
            return inputctl.input_command(args, out=self.lines.append, send=lambda m: self.sent.append(m) or True)

    def test_on_needs_a_display(self):
        self.assertEqual(self.game("on"), runtime.EXIT_NOT_RUNNING)
        self.assertEqual(self.game("toggle", running=True), runtime.EXIT_OK)
        self.assertEqual(self.sent, ["set game toggle"])

    def test_the_map_is_saved_and_passed_to_the_bridge(self):
        self.assertEqual(self.game("map", "M", "50", "40.5", running=True), runtime.EXIT_OK)
        self.assertEqual(self.game("unmap", "q"), runtime.EXIT_OK)
        self.assertEqual(self.game("joystick", "20", "70", "12"), runtime.EXIT_OK)
        self.assertEqual(self.sent, ["set game-key m=50,40.5"])
        self.assertEqual(inputcfg.bridge_args(inputcfg.load()),
                         ["--game-joystick", "20,70,12", "--game-key", "m=50,40.5", "--game-key", "q=none"])
        self.assertEqual(self.game("reset"), runtime.EXIT_OK)
        self.assertEqual(inputcfg.bridge_args(inputcfg.load()), [])

    def test_mouse_settings(self):
        for argv in (("mouse", "pointer"), ("look", "60", "40"), ("sensitivity", "150"), ("speed", "80")):
            self.assertEqual(self.game(*argv, running=True), runtime.EXIT_OK, argv)
        self.assertEqual(self.sent, ["set game-mouse pointer", "set game-look 60,40",
                                     "set game-sensitivity 150", "set game-pointer-speed 80"])
        self.assertEqual(inputcfg.bridge_args(inputcfg.load()),
                         ["--game-look", "60,40", "--game-sensitivity", "150", "--game-pointer-speed", "80",
                          "--game-mouse", "pointer"])

    def test_bad_input_changes_nothing(self):
        for argv in (("map", "f13", "1", "1"), ("map", "a", "101", "1"), ("map", "a", "nan", "1"),
                     ("joystick", "1", "1", "0"), ("unmap",), ("fly",),
                     ("mouse", "laser"), ("sensitivity", "5"), ("speed", "nan"), ("look", "1")):
            self.assertEqual(self.game(*argv), runtime.EXIT_FAIL, argv)
        self.assertFalse(os.path.exists(inputcfg.config_path()))


if __name__ == "__main__":
    unittest.main()
