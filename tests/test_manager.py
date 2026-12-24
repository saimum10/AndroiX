"""Phase 10: the Manager window. The model runs for real; GTK/libadwaita are REPLACED by recording
fakes, so this checks the window's logic, not that the widgets exist or look right."""
import ctypes
import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
from _engine import subprocess_env

from tools.gui import app as gui
from tools.gui import model
from tools.helpers import desktop


class Model(unittest.TestCase):
    def test_status(self):
        def state(**info):
            return model.parse_status(json.dumps(info, indent=2))[0]
        self.assertEqual(state(session="STOPPED"), "stopped")
        self.assertEqual(state(session="RUNNING", android="booting"), "starting")
        self.assertEqual(state(session="RUNNING", android="booted"), "running")
        self.assertEqual(model.parse_status('AndroiX is not initialized, run "androix init"')[0], "uninitialized")
        self.assertEqual(model.parse_status("{broken")[0], "unknown")

    def test_real_status_command_is_understood(self):
        with mock.patch.dict(os.environ, subprocess_env()):
            state, _ = model.parse_status(model.run(model.cli("status", "--json"))[1])
        self.assertIn(state, ("uninitialized", "stopped"))

    def test_buttons(self):
        self.assertEqual(model.allowed("stopped", None), {"start": True, "stop": False, "restart": False})
        self.assertEqual(model.allowed("running", None), {"start": False, "stop": True, "restart": True})
        self.assertFalse(any(model.allowed("running", "busy").values()))

    def test_profiles_and_root_commands(self):
        rows = model.parse_profiles(json.dumps([{"name": "vanilla", "active": True}]))
        self.assertEqual([r["name"] for r in rows], ["vanilla"])
        self.assertEqual(model.parse_profiles("Error: x"), [])
        argv = model.profile_argv("switch", "gapps", backup=True)
        self.assertTrue(argv[0].endswith("pkexec"))
        self.assertEqual(argv[2:], ["profile", "switch", "gapps", "-y", "--backup"])
        self.assertEqual(model.profile_argv("add", "gapps")[2:], ["profile", "add", "gapps"])
        self.assertTrue(os.access(model.script(), os.X_OK), "pkexec needs an executable")

    def test_run_streams_and_reports_failures(self):
        seen = []
        rc, out = model.run([sys.executable, "-c", "print('a', end='\\r'); print('Error: b'); exit(3)"], seen.append)
        self.assertEqual((rc, seen), (3, ["a", "Error: b"]))
        self.assertEqual(model.failure_text(rc, out), "Error: b")
        self.assertEqual(model.run(["/nonexistent"])[0], 127)
        self.assertIn("cancelled", model.failure_text(126, "", root=True))

    def test_tail(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write("first line\nsecond\n")
        self.addCleanup(os.unlink, f.name)
        self.assertEqual(model.tail(f.name, 10), "second\n")
        self.assertIn("Cannot read", model.tail("/nonexistent"))


# ---- fake toolkit --------------------------------------------------------------------------
class Fake:
    made = []

    def __init__(self, *args, **kwargs):
        self.props = dict(kwargs, args=args)
        self.children, self.handlers = [], {}
        Fake.made.append(self)

    def __getattr__(self, name):
        if name.startswith("set_"):
            return lambda *v: self.props.__setitem__(name[4:], v[0] if v else None)
        if name.startswith("get_"):
            return lambda *a: self.props.get(name[4:], Fake())
        if name in ("add", "append", "add_suffix", "add_prefix"):
            return self.children.append
        if name == "remove":
            return self.children.remove
        return mock.MagicMock()

    def connect(self, signal, callback):
        self.handlers[signal] = callback


class Namespace:
    """Gtk / Adw: every class is a Fake, `Class.new...(...)` builds one, enum members are mocks."""

    def __init__(self):
        meta = type("Meta", (type,), {"__getattr__": lambda cls, n: cls if n.startswith("new") else mock.MagicMock()})
        self.make = lambda name: meta(name, (Fake,), {})
        self.cache = {}

    def __getattr__(self, name):
        return self.cache.setdefault(name, self.make(name))


class Window(unittest.TestCase):
    def setUp(self):
        Fake.made = []
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        desktop.update_entry(self.tmp, "/i", {"packageName": "a.one", "name": "One",
                                              "categories": [desktop.LAUNCHER_CATEGORY]})
        self.status = {"session": "STOPPED"}
        self.calls = []
        self.result = (0, "")

        def run(argv, on_line=None):
            words = argv[2:]
            self.calls.append(words)
            if words[:1] == ["status"]:
                return 0, json.dumps(self.status)
            if words[:2] == ["profile", "list"]:
                return 0, json.dumps([{"name": "vanilla", "active": True, "type": "vanilla"}, {"name": "gapps", "active": False,
                                                                            "images_present": True}])
            return self.result

        def thread(target, daemon):
            return types.SimpleNamespace(start=target)
        for patch in (mock.patch.object(model, "run", run), mock.patch.object(gui.threading, "Thread", thread),
                      mock.patch("tools.actions.desktopctl.apps_dir", return_value=self.tmp),
                      mock.patch.object(desktop, "autostart_enabled", return_value=False)):
            patch.start()
            self.addCleanup(patch.stop)
        glib = mock.MagicMock(Error=RuntimeError)
        glib.idle_add = lambda f: f()
        glib.markup_escape_text = lambda s: s
        self.gtk, self.adw = Namespace(), Namespace()
        application = gui.make_application(self.adw, mock.MagicMock(), glib, self.gtk)
        application.do_activate()
        self.win = application.window

    def rows(self):
        return {r.props["title"]: r for r in self.win.app_rows + self.win.profile_action_rows}

    def click(self, widget, label):
        b = next(c for c in widget.children if c.props.get("label") == label)
        b.handlers["clicked"](b)

    def test_stopped_window(self):
        self.assertEqual(self.win.state, "stopped")
        self.assertTrue(self.win.buttons["start"].props["sensitive"])
        self.assertFalse(self.win.buttons["stop"].props["sensitive"])
        self.assertEqual(self.rows()["vanilla"].props["subtitle"], "Vanilla · In use")
        self.assertIn("One", self.rows())

    def test_profile_dialogs_open(self):
        self.win.new_profile()
        self.win.new_profile("mine")
        self.win.rename_profile("gapps")
        self.win.delete_profile("remove", "gapps", False)
        self.win.delete_profile("os-remove", "vanilla", True)
        self.result = (0, json.dumps({"name": "vanilla", "type": "vanilla", "installed": True}))
        self.win.show_info("vanilla")
        self.assertIn(["profile", "info", "vanilla", "--json"], self.calls)

    def test_start_open_and_busy(self):
        self.win.buttons["start"].handlers["clicked"](None)
        self.assertIn(["start"], self.calls)
        self.click(self.rows()["One"], "Open")
        self.assertIn(["app", "launch", "a.one"], self.calls)
        self.assertIsNone(self.win.busy)
        self.win.set_busy("Working")
        before = len(self.calls)
        self.win.lifecycle("stop", "x")
        self.assertEqual(len(self.calls), before)
        self.assertTrue(self.win.on_close())

    def test_a_crashing_job_does_not_leave_the_window_busy(self):
        with mock.patch.object(model, "run", side_effect=ValueError("boom")):
            self.win.sync_apps()
        self.assertIsNone(self.win.busy)

    def test_uninstall_asks_first(self):
        self.click(self.rows()["One"], "Uninstall")
        self.assertNotIn(["app", "remove", "a.one"], self.calls)
        dialog = next(f for f in Fake.made if "response" in f.handlers)
        dialog.handlers["response"](dialog, "cancel")
        self.assertNotIn(["app", "remove", "a.one"], self.calls)
        dialog.handlers["response"](dialog, "ok")
        self.assertIn(["app", "remove", "a.one"], self.calls)

    def test_switch_only_while_stopped(self):
        switch = self.rows()["gapps"].children[0]
        self.assertTrue(switch.props["sensitive"])
        self.status = {"session": "RUNNING", "android": "booted"}
        self.win.poll_status()
        self.assertFalse(switch.props["sensitive"])

    def test_pages_refresh(self):
        for name in ("status", "apps", "profiles", "log"):
            self.win.stack.props["visible_child_name"] = name
            self.win.log_choice.props["selected"] = 0
            self.assertTrue(self.win.tick())
            self.win.refresh_page()

    def test_autostart_switch(self):
        with mock.patch.object(desktop, "set_autostart") as setter:
            self.win.autostart.props["active"] = True
            self.win.on_autostart()
        setter.assert_called_once_with(True)


class GtkSymbols(unittest.TestCase):
    """The GTK half of the calls in app.py exists in the real library (libadwaita is not checked)."""

    def test_symbols(self):
        try:
            lib = ctypes.CDLL("libgtk-4.so.1")
        except OSError:
            self.skipTest("no libgtk-4")
        for name in ("button_new_with_label", "widget_add_css_class", "widget_set_valign", "label_set_ellipsize",
                     "spinner_start", "spinner_stop", "box_append", "widget_set_margin_start",
                     "widget_set_margin_end", "drop_down_new_from_strings", "drop_down_get_selected",
                     "text_view_set_wrap_mode", "text_view_scroll_to_iter", "text_buffer_get_start_iter",
                     "scrolled_window_set_child", "image_new_from_file", "image_new_from_icon_name",
                     "image_set_pixel_size", "file_dialog_new", "file_dialog_open", "file_dialog_open_finish",
                     "file_dialog_set_default_filter", "file_filter_add_suffix", "window_set_default_size",
                     "window_set_icon_name", "window_is_active", "window_present", "widget_set_sensitive"):
            self.assertTrue(hasattr(lib, "gtk_" + name), name)


class NoToolkit(unittest.TestCase):
    def test_missing_typelib_is_explained(self):
        with mock.patch("gi.require_version", side_effect=ValueError("no Gtk 4.0")), \
                mock.patch("builtins.print") as out:
            self.assertEqual(gui.run(), 1)
        self.assertIn("gir1.2-adw-1", out.call_args[0][0])


if __name__ == "__main__":
    unittest.main()
