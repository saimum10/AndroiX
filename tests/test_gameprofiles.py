"""Gaming Phase 3: key mapping profiles and the editor's model."""
import json
import os
import tempfile
import unittest
from unittest import mock

from tests import _engine  # noqa: F401
from tools.actions import inputctl, runtime
from tools.gui import gamemodel
from tools.helpers import gameprofiles, inputcfg


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        p = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp.name, "XDG_RUNTIME_DIR": tmp.name})
        p.start()
        self.addCleanup(p.stop)


class Profiles(Base):
    def test_save_rename_delete_and_package(self):
        gameprofiles.write("এক", {"joystick": [20, 70, 10]}, "com.a.game")
        gameprofiles.write("two", {}, "com.a.game")
        self.assertEqual(gameprofiles.for_package("com.a.game"), "two")
        gameprofiles.rename("two", "three")
        gameprofiles.delete("এক")
        self.assertEqual(gameprofiles.names(), ["three"])
        for bad in ("../x", ".x", "", "a/b"):
            with self.assertRaises(inputcfg.InputError):
                gameprofiles.write(bad, {})

    def test_export_import(self):
        gameprofiles.write("a", {"keys": {"m": [1, 2], "q": None}, "move": {"up": ["i"]}}, "com.a")
        path = os.path.join(self.tmp, "a.json")
        gameprofiles.export("a", path)
        self.assertEqual(gameprofiles.import_file(path), "a 2")
        self.assertEqual(gameprofiles.read("a 2")["game"], gameprofiles.read("a")["game"])
        self.assertEqual(gameprofiles.read("a 2")["package"], "")
        for text in ("x", "[]", json.dumps({"format": gameprofiles.FORMAT, "version": 1, "name": "b",
                                            "game": {"keys": {"m": [200, 0]}}})):
            with open(path, "w") as f:
                f.write(text)
            with self.assertRaises(inputcfg.InputError):
                gameprofiles.import_file(path)

    def test_apply_keeps_an_unsaved_mapping(self):
        lines = []
        inputctl._game_command(["map", "m", "5", "5"], lines.append, lambda m: True)
        gameprofiles.write("a", {"move": {"up": ["i"]}})
        messages = gameprofiles.apply(gameprofiles.read("a")["game"], "a")
        self.assertEqual(messages, ["set game-map default", "set game-move up=i"])
        self.assertIn("m", gameprofiles.read(gameprofiles.BACKUP)["game"]["keys"])
        self.assertEqual(inputcfg.load()["game"]["profile"], "a")
        self.assertIn("--game-move", inputcfg.bridge_args(inputcfg.load()))

    def test_command_line(self):
        lines = []
        run = lambda *v: inputctl._game_command(list(v), lines.append, lambda m: True)
        self.assertEqual(run("move", "up", "i"), runtime.EXIT_OK)
        self.assertEqual(run("profile", "save", "a", "com.a"), runtime.EXIT_OK)
        self.assertEqual(run("profile", "use", "a"), runtime.EXIT_OK)
        self.assertEqual(run("profile", "use", "nope"), runtime.EXIT_FAIL)


class Model(Base):
    def test_round_trip_drag_and_conflicts(self):
        full = gamemodel.expand({})
        self.assertEqual(gamemodel.compact(full), {})
        self.assertEqual(gamemodel.hit(full, 880, 360, 1000, 500), "space")
        gamemodel.move_to(full, "space", 120, -3)
        del full["keys"]["q"]
        self.assertEqual(gamemodel.compact(full), {"keys": {"space": [100, 0], "q": None}})
        with self.assertRaises(inputcfg.InputError):
            gamemodel.add_key(full, "w")
        with self.assertRaises(inputcfg.InputError):
            gamemodel.set_move(full, "up", "e")
