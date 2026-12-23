"""Phase 6: input preferences, `androix input`, and the C unit test of the input mapping."""
import argparse
import importlib
import json
import os
import shutil
import socket
import subprocess
import tempfile
import types
import unittest
from unittest import mock

from tests import _engine  # noqa: F401  (stand-ins for gbinder and friends, before tools.actions)
from tools.actions import display, inputctl, runtime
from tools.helpers import inputcfg


class Config(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        p = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.dir, "XDG_RUNTIME_DIR": self.dir})
        p.start()
        self.addCleanup(p.stop)
        self.lines, self.sent = [], []

    def run_cmd(self, *argv, running=False, accepts=True):
        args = types.SimpleNamespace(input_action=argv[0] if argv else None, values=list(argv[1:]))
        with mock.patch.object(display, "running_bridge_pid", return_value=123 if running else None), \
                mock.patch.object(display, "read_stats", return_value={}):
            return inputctl.input_command(args, out=self.lines.append,
                                          send=lambda m: self.sent.append(m) or True,
                                          accepts=lambda a, c: accepts)

    def test_defaults_need_no_bridge_options(self):
        self.assertEqual(inputcfg.bridge_args(inputcfg.load()), [])

    def test_saved_settings_become_bridge_options(self):
        self.assertEqual(self.run_cmd("set", "pointer", "touch"), runtime.EXIT_OK)
        self.assertEqual(self.run_cmd("hotkey", "back", "ctrl+b"), runtime.EXIT_OK)
        self.assertEqual(inputcfg.bridge_args(inputcfg.load()), ["--pointer", "touch", "--hotkey", "back=ctrl+b"])
        self.assertEqual(self.sent, [])
        opts = display.options_from_args(types.SimpleNamespace())
        cmd = display.bridge_command("/b", {"XDG_RUNTIME_DIR": self.dir}, opts)
        self.assertEqual(cmd[-4:], ["--pointer", "touch", "--hotkey", "back=ctrl+b"])

    def test_a_running_bridge_is_told_at_once(self):
        self.assertEqual(self.run_cmd("set", "right-click", "back", running=True), runtime.EXIT_OK)
        self.assertEqual(self.sent, ["set right-click back"])
        self.sent.clear()
        self.assertEqual(self.run_cmd("reset", running=True), runtime.EXIT_OK)
        self.assertIn("set right-click secondary", self.sent)
        self.assertEqual(inputcfg.bridge_args(inputcfg.load()), [])

    def test_bad_values_change_nothing(self):
        for argv in (("set", "pointer", "pen"), ("set", "volume", "1"), ("set", "pointer"),
                     ("hotkey", "jump", "a"), ("hotkey", "back", "alt+"), ("hotkey", "back", "alt"),
                     ("hotkey", "back", "a b"), ("key", "power"), ("type", ""), ("type", "x" * 5000),
                     ("type", "\udcff")):
            self.assertEqual(self.run_cmd(*argv, running=True), runtime.EXIT_FAIL, argv)
        self.assertEqual(self.run_cmd("hotkey", "back", "alt+Lefft", accepts=False), runtime.EXIT_FAIL)
        self.assertFalse(os.path.exists(inputcfg.config_path()))
        self.assertEqual(self.sent, [])

    def test_a_broken_file_is_ignored(self):
        os.makedirs(os.path.dirname(inputcfg.config_path()))
        for text in ("{", "[1]", json.dumps({"pointer": "pen", "hotkeys": ["x"], "keyboard": "raw"})):
            with open(inputcfg.config_path(), "w") as f:
                f.write(text)
            self.assertEqual(inputcfg.load()["pointer"], "mouse")
        self.assertEqual(inputcfg.load()["keyboard"], "raw")

    def test_keys_and_text_need_a_running_display(self):
        self.assertEqual(self.run_cmd("key", "back"), runtime.EXIT_NOT_RUNNING)
        self.assertEqual(self.run_cmd("type", "বাংলা", running=True), runtime.EXIT_OK)
        self.assertEqual(self.sent, ["type বাংলা"])

    def test_send_control_is_one_datagram(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.addCleanup(s.close)
        self.assertFalse(inputctl.send_control("key back"))
        s.bind(inputctl.control_path())
        self.assertTrue(inputctl.send_control("type কখ"))
        self.assertEqual(s.recv(100).decode(), "type কখ")

    def test_command_line(self):
        arguments = importlib.import_module("tools.helpers.arguments")
        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers(dest="action")
        arguments.arguments_input(sub)
        a = parser.parse_args(["input"])
        self.assertEqual((a.input_action, a.values), ("status", []))
        a = parser.parse_args(["input", "hotkey", "back", "ctrl+b"])
        self.assertEqual((a.input_action, a.values), ("hotkey", ["back", "ctrl+b"]))
        self.assertEqual(self.run_cmd(), runtime.EXIT_OK)
        self.assertIn("  back             alt+Left", self.lines)
