"""Gaming Phase 5: the new pieces together, and with the settings and features next to them."""
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests import _engine  # noqa: F401
from tools.actions import app_manager, inputctl
from tools.helpers import gameprofiles, inputcfg

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "bridge", "src")

# feeds "setting value" lines to the same setters the bridge uses
HARNESS = r'''
#include <stdio.h>
#include <string.h>
#include "gamemap.h"
int main(void)
{
	struct game_cfg c;
	char line[256], *v;
	int bad = 0;

	game_cfg_defaults(&c);
	while (fgets(line, sizeof(line), stdin)) {
		line[strcspn(line, "\n")] = 0;
		if (!(v = strchr(line, ' ')))
			return 2;
		*v++ = 0;
		if (!strcmp(line, "game-joystick")) bad |= game_cfg_set_joystick(&c, v) != 0;
		else if (!strcmp(line, "game-key")) bad |= game_cfg_set_key(&c, v) != 0;
		else if (!strcmp(line, "game-move")) bad |= game_cfg_set_move(&c, v) != 0;
		else bad |= game_cfg_set_mouse(&c, line + 5, v) != 0;
	}
	printf("%d\n", c.nbinds);
	return bad;
}
'''

# the real editor on a real GTK
SMOKE = r'''
from tests import _engine
import cairo, gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk
from tools.gui.gameeditor import GameEditor

class Window:
    def toast(self, text):
        print(text)

Adw.init()
editor = GameEditor(Adw, GLib, Gtk, Window())
window = Gtk.Window()
window.set_child(editor.page)
window.present()
for _ in range(200):
    GLib.MainContext.default().iteration(False)
editor.keys.set_selected(12)
editor.add()
editor.drag_begin(None, 1, 1)
editor.draw(None, cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 640, 360)), 640, 360)
assert editor.store("smoke")
editor.open("smoke")
editor.apply()
assert "m" in editor.full["keys"]
'''


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        p = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp.name, "XDG_RUNTIME_DIR": tmp.name})
        p.start()
        self.addCleanup(p.stop)


class Together(Base):
    @unittest.skipUnless(shutil.which("cc") and os.path.exists("/usr/include/linux/input-event-codes.h"),
                         "needs a C compiler and the Linux headers")
    def test_the_bridge_takes_every_key_the_editor_offers(self):
        full = {"joystick": [20, 70, 12.5], "look": [60, 30], "sensitivity": 250, "pointer-speed": 40,
                "mouse": "touch", "move": {"up": ["i"], "left": []},
                "keys": {n: [50, 50] for n in inputcfg.GAME_KEYS}}
        lines = "".join("{} {}\n".format(*p) for p in inputcfg.game_settings(gameprofiles.check_game(full)))
        exe, src = os.path.join(self.tmp, "h"), os.path.join(self.tmp, "h.c")
        with open(src, "w") as f:
            f.write(HARNESS)
        subprocess.run(["cc", "-std=gnu11", "-Wall", "-Werror", "-I", SRC, src, os.path.join(SRC, "gamemap.c"),
                        "-lm", "-o", exe], check=True)
        r = subprocess.run([exe], input=lines, capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, str(len(inputcfg.GAME_KEYS))))

    def test_a_profile_leaves_the_other_settings_alone(self):
        cfg = inputcfg.load()
        cfg.update({"keyboard": "raw", "right-click": "back", "hotkeys": {"back": "ctrl+b"}})
        inputcfg.save(cfg)
        gameprofiles.apply({"mouse": "pointer"}, None)
        after = inputcfg.load()
        self.assertEqual((after["keyboard"], after["right-click"], after["hotkeys"]),
                         ("raw", "back", {"back": "ctrl+b"}))

    def test_launching_a_game_sends_its_profile_to_the_bridge(self):
        gameprofiles.write("g", {"joystick": [20, 70, 10]}, "com.a.game")
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as bridge:
            bridge.bind(inputctl.control_path())
            bridge.settimeout(2)
            app_manager.apply_game_profile("com.a.game")
            self.assertEqual([bridge.recv(256), bridge.recv(256)],
                             [b"set game-map default", b"set game-joystick 20,70,10"])
            bridge.setblocking(False)
            app_manager.apply_game_profile("com.a.game")          # already in use
            app_manager.apply_game_profile("com.other")           # no profile
            with self.assertRaises(BlockingIOError):
                bridge.recv(256)

    def test_a_broken_profile_never_stops_a_launch(self):
        os.makedirs(gameprofiles.folder())
        with open(os.path.join(gameprofiles.folder(), "x.json"), "w") as f:
            f.write("{broken")
        app_manager.apply_game_profile("com.a.game")

    def test_a_command_line_change_survives_the_next_launch_as_a_backup(self):
        gameprofiles.write("g", {}, "com.a.game")
        gameprofiles.apply({}, "g")
        inputctl._game_command(["map", "m", "5", "5"], lambda line: None, lambda m: True)
        self.assertNotIn("profile", inputcfg.load()["game"])
        app_manager.apply_game_profile("com.a.game")
        self.assertIn("m", gameprofiles.read(gameprofiles.BACKUP)["game"]["keys"])


def _have_gtk():
    code = "import cairo, gi; gi.require_version('Gtk', '4.0'); gi.require_version('Adw', '1')"
    return bool(shutil.which("xvfb-run")) and \
        subprocess.run([sys.executable, "-c", code], capture_output=True).returncode == 0


class RealGtk(Base):
    @unittest.skipUnless(_have_gtk(), "needs GTK4, libadwaita, python3-gi-cairo and xvfb-run")
    def test_the_editor_runs(self):
        r = subprocess.run(["xvfb-run", "-a", sys.executable, "-c", SMOKE], cwd=ROOT, capture_output=True,
                           text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("Traceback", r.stderr)
