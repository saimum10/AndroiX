"""Phase 5 on the Python side: the window mode (desktop / multi), `androix mode`, `androix windows`,
what `androix start` does differently in multi-window mode, and how the mode reaches Android.
Everything that needs D-Bus, the bridge or a real display is replaced."""
import io
import json
import os
import stat
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import _engine  # noqa: F401
import tools.actions.session_manager as sm
import tools.config
import tools.helpers.images as images
from tools import helpers
from tools.actions import display as dp
from tools.actions import runtime as rt
from tools.actions import windows as wd
from tools.helpers import uimode


def parse(*argv):
    with mock.patch.object(sys, "argv", ["androix", *argv]):
        return helpers.arguments()


class IsolatedConfig(unittest.TestCase):
    """XDG_CONFIG_HOME / XDG_DATA_HOME point into a temp dir; ANDROIX_MODE is unset."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = {"XDG_CONFIG_HOME": self.tmp.name + "/cfg", "XDG_DATA_HOME": self.tmp.name + "/data"}
        p = mock.patch.dict(os.environ, self.env)
        p.start()
        os.environ.pop("ANDROIX_MODE", None)
        self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)


class ModeFile(IsolatedConfig):
    def test_default_is_desktop(self):
        self.assertEqual(uimode.load_mode(), "desktop")

    def test_save_and_load_round_trip(self):
        path = uimode.save_mode("multi")
        self.assertEqual(path, self.tmp.name + "/cfg/androix/display.json")
        self.assertEqual(json.loads(Path(path).read_text()), {"mode": "multi"})
        self.assertEqual(uimode.load_mode(), "multi")
        uimode.save_mode("desktop")
        self.assertEqual(uimode.load_mode(), "desktop")

    def test_saving_leaves_no_temporary_files(self):
        uimode.save_mode("multi")
        uimode.save_mode("desktop")
        self.assertEqual(os.listdir(self.tmp.name + "/cfg/androix"), ["display.json"])

    def test_the_file_is_not_world_writable(self):
        path = uimode.save_mode("multi")
        self.assertFalse(os.stat(path).st_mode & stat.S_IWOTH)

    def test_environment_overrides_the_file(self):
        uimode.save_mode("desktop")
        with mock.patch.dict(os.environ, {"ANDROIX_MODE": "multi"}):
            self.assertEqual(uimode.load_mode(), "multi")
        with mock.patch.dict(os.environ, {"ANDROIX_MODE": "nonsense"}):
            self.assertEqual(uimode.load_mode(), "desktop")     # a bad value is ignored, not fatal

    def test_broken_files_fall_back_to_desktop(self):
        d = Path(self.tmp.name, "cfg", "androix")
        d.mkdir(parents=True)
        for content in ("", "not json", "[]", '{"mode": 7}', '{"mode": "windowed"}', '{"other": 1}'):
            (d / "display.json").write_text(content)
            self.assertEqual(uimode.load_mode(), "desktop", content)

    def test_bad_modes_are_refused(self):
        for bad in ("", "window", "MULTI", None):
            with self.assertRaises(uimode.ModeError):
                uimode.save_mode(bad)
        self.assertFalse(os.path.exists(self.tmp.name + "/cfg/androix/display.json"))

    def test_explicit_request_beats_the_saved_mode(self):
        uimode.save_mode("multi")
        self.assertEqual(uimode.resolve_mode("desktop"), "desktop")
        self.assertEqual(uimode.resolve_mode(None), "multi")
        with self.assertRaises(uimode.ModeError):
            uimode.resolve_mode("both")

    def test_android_property_values(self):
        self.assertEqual(uimode.ANDROID_PROP, "persist.waydroid.multi_windows")
        self.assertEqual(uimode.android_prop_value("multi"), "true")
        self.assertEqual(uimode.android_prop_value("desktop"), "false")

    def test_icon_dir_is_waydroids_icon_directory(self):
        self.assertEqual(uimode.icon_dir(), self.tmp.name + "/data/waydroid/data/icons")
        self.assertEqual(uimode.icon_dir({"XDG_DATA_HOME": "/x"}), "/x/waydroid/data/icons")


class FormatWindows(unittest.TestCase):
    W = [
        {"id": "0x1", "title": "Settings", "wm_class": "waydroid.com.android.settings", "package": "com.android.settings",
         "width": 900, "height": 700, "mapped": True, "minimized": False, "maximized": False, "fullscreen": False,
         "focused": False, "stack": 1},
        {"id": "0x2", "title": "Files", "wm_class": "waydroid.com.android.documentsui", "package": "com.android.documentsui",
         "width": 640, "height": 480, "mapped": True, "minimized": False, "maximized": True, "fullscreen": False,
         "focused": True, "stack": 2},
        {"id": "0x3", "title": "Clock", "wm_class": "Waydroid", "package": "", "width": 300, "height": 300,
         "mapped": False, "minimized": True, "maximized": False, "fullscreen": False, "focused": False, "stack": -1},
    ]

    def test_bottom_to_top_with_unknown_last_and_flags(self):
        lines = uimode.format_windows(self.W)
        self.assertEqual(len(lines), 3)
        self.assertIn("'Settings'", lines[0])
        self.assertIn("z=1", lines[0])
        self.assertIn("[focused, maximized]", lines[1])
        self.assertIn("[minimized]", lines[2])
        self.assertNotIn("z=", lines[2])

    def test_the_package_is_not_repeated_when_it_is_in_the_class(self):
        self.assertNotIn("(com.android.settings)", uimode.format_windows(self.W)[0])

    def test_hidden_and_empty(self):
        w = dict(self.W[0], mapped=False, stack=-1)
        self.assertIn("[hidden]", uimode.format_windows([w])[0])
        self.assertEqual(uimode.format_windows([]), ["(no windows yet)"])

    def test_titles_are_shown_verbatim_and_safely(self):
        w = dict(self.W[0], title="a 'quoted' \u09ac\u09be\u0982\u09b2\u09be title")
        self.assertIn("\u09ac\u09be\u0982\u09b2\u09be", uimode.format_windows([w])[0])


class OptionsAndCommandLine(IsolatedConfig):
    def args(self, **kw):
        base = dict(size=None, fullscreen=False, dpi=None, density=None, present="auto", no_show=False)
        base.update(kw)
        return types.SimpleNamespace(**base)

    def test_desktop_is_the_default_and_adds_nothing_to_the_command_line(self):
        opts = dp.options_from_args(self.args())
        self.assertEqual(opts["mode"], "desktop")
        cmd = dp.bridge_command("/bin/androix-bridge", {"XDG_RUNTIME_DIR": "/r"}, opts)
        self.assertNotIn("--mode", cmd)
        self.assertNotIn("--icon-dir", cmd)

    def test_multi_adds_mode_and_icon_dir(self):
        opts = dp.options_from_args(self.args(mode="multi"))
        cmd = dp.bridge_command("/bin/androix-bridge", {"XDG_RUNTIME_DIR": "/r"}, opts)
        self.assertEqual(cmd[cmd.index("--mode") + 1], "multi")
        self.assertEqual(cmd[cmd.index("--icon-dir") + 1], self.tmp.name + "/data/waydroid/data/icons")

    def test_saved_mode_is_used_when_no_option_is_given(self):
        uimode.save_mode("multi")
        self.assertEqual(dp.options_from_args(self.args())["mode"], "multi")
        self.assertEqual(dp.options_from_args(self.args(mode="desktop"))["mode"], "desktop")

    def test_bad_mode_is_a_display_error(self):
        with self.assertRaises(dp.DisplayError):
            dp.options_from_args(self.args(mode="tiled"))


class CommandLine(unittest.TestCase):
    def test_start_and_restart_accept_a_mode(self):
        self.assertEqual(parse("start", "--mode", "multi").mode, "multi")
        self.assertEqual(parse("restart", "--mode", "desktop").mode, "desktop")
        self.assertIsNone(parse("start").mode)

    def test_bad_mode_is_rejected_by_the_parser(self):
        with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            parse("start", "--mode", "tiled")

    def test_mode_command(self):
        a = parse("mode")
        self.assertEqual((a.action, a.new_mode, a.no_restart), ("mode", None, False))
        a = parse("mode", "multi", "--no-restart")
        self.assertEqual((a.new_mode, a.no_restart), ("multi", True))
        self.assertEqual(parse("mode", "desktop").new_mode, "desktop")
        with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            parse("mode", "sideways")

    def test_windows_command(self):
        a = parse("windows", "--json")
        self.assertEqual((a.action, a.json), ("windows", True))
        self.assertFalse(parse("windows").json)


class ModeCommand(IsolatedConfig):
    def run_mode(self, new_mode, *, state=None, live=None, set_ok=True, **kw):
        args = types.SimpleNamespace(new_mode=new_mode, no_restart=kw.pop("no_restart", False), wait_timeout=7, **kw)
        out = []
        set_prop = mock.Mock(return_value=set_ok)
        restart = mock.Mock(return_value=rt.EXIT_OK)
        with mock.patch.object(rt, "session_state", return_value=state), \
                mock.patch.object(wd, "running_mode", return_value=live):
            rc = wd.mode_command(args, out=out.append, set_prop=set_prop, restart=restart)
        return types.SimpleNamespace(rc=rc, out="\n".join(out), set_prop=set_prop, restart=restart, args=args)

    def test_status_when_nothing_runs(self):
        r = self.run_mode(None)
        self.assertEqual(r.rc, rt.EXIT_OK)
        self.assertIn("full desktop", r.out)
        self.assertIn("not running", r.out)
        r.restart.assert_not_called()
        self.assertFalse(os.path.exists(uimode.config_path()))           # asking changes nothing

    def test_status_shows_a_difference_between_saved_and_running_mode(self):
        uimode.save_mode("multi")
        r = self.run_mode("status", state={"headless": "false"}, live="desktop")
        self.assertIn("multi-window", r.out)
        self.assertIn("differs", r.out)
        self.assertIn("androix restart", r.out)

    def test_switch_while_stopped_only_saves(self):
        r = self.run_mode("multi")
        self.assertEqual(r.rc, rt.EXIT_OK)
        self.assertEqual(uimode.load_mode(), "multi")
        self.assertIn("next time", r.out)
        r.set_prop.assert_not_called()
        r.restart.assert_not_called()

    def test_switch_while_running_sets_the_property_and_restarts_in_the_new_mode(self):
        r = self.run_mode("multi", state={"headless": "false"}, live="desktop")
        self.assertEqual(uimode.load_mode(), "multi")
        r.set_prop.assert_called_once()
        self.assertEqual(r.set_prop.call_args.args[1:], ("persist.waydroid.multi_windows", "true"))
        r.restart.assert_called_once()
        ns = r.restart.call_args.args[0]
        self.assertEqual((ns.mode, ns.headless, ns.wait_timeout), ("multi", False, 7))
        self.assertIn("restarting", r.out)

    def test_switch_back_to_desktop_sets_false(self):
        uimode.save_mode("multi")
        r = self.run_mode("desktop", state={"headless": "false"}, live="multi")
        self.assertEqual(r.set_prop.call_args.args[1:], ("persist.waydroid.multi_windows", "false"))
        self.assertEqual(r.restart.call_args.args[0].mode, "desktop")
        self.assertEqual(uimode.load_mode(), "desktop")

    def test_no_restart_only_prepares(self):
        r = self.run_mode("multi", state={"headless": "false"}, live="desktop", no_restart=True)
        r.set_prop.assert_called_once()
        r.restart.assert_not_called()
        self.assertIn("androix restart", r.out)
        self.assertEqual(uimode.load_mode(), "multi")

    def test_already_in_that_mode_does_nothing(self):
        r = self.run_mode("multi", state={"headless": "false"}, live="multi")
        self.assertIn("Already running", r.out)
        r.set_prop.assert_not_called()
        r.restart.assert_not_called()

    def test_headless_session_is_not_restarted(self):
        r = self.run_mode("multi", state={"headless": "true"}, live=None)
        self.assertIn("headless", r.out)
        r.restart.assert_not_called()
        self.assertEqual(uimode.load_mode(), "multi")

    def test_a_property_that_cannot_be_set_warns_but_the_restart_still_passes_the_mode_on(self):
        r = self.run_mode("multi", state={"headless": "false"}, live="desktop", set_ok=False)
        self.assertIn("Warning", r.out)
        r.restart.assert_called_once()

    def test_unwritable_config_is_a_clean_failure(self):
        with mock.patch.object(uimode, "save_mode", side_effect=PermissionError("denied")):
            r = self.run_mode("multi", state={"headless": "false"}, live="desktop")
        self.assertEqual(r.rc, rt.EXIT_FAIL)
        self.assertIn("denied", r.out)
        r.restart.assert_not_called()

    def test_a_bad_mode_is_refused(self):
        r = self.run_mode("sideways")
        self.assertEqual(r.rc, rt.EXIT_FAIL)
        self.assertIn("bad mode", r.out)


class WindowsCommand(IsolatedConfig):
    STATS = {"mode": "multi", "window": {"width": 900, "height": 700, "mapped": True},
             "windows": FormatWindows.W[:2]}

    def run_windows(self, stats, pid=123, **kw):
        out = []
        with mock.patch.object(dp, "running_bridge_pid", return_value=pid), \
                mock.patch.object(dp, "read_stats", return_value=stats):
            rc = wd.windows_command(types.SimpleNamespace(**kw), out=out.append)
        return rc, "\n".join(out)

    def test_not_running(self):
        rc, out = self.run_windows(None, pid=None, json=False)
        self.assertEqual(rc, rt.EXIT_NOT_RUNNING)
        self.assertIn("not running", out)

    def test_multi_lists_the_windows(self):
        rc, out = self.run_windows(self.STATS, json=False)
        self.assertEqual(rc, rt.EXIT_OK)
        self.assertIn("2 window(s)", out)
        self.assertIn("Settings", out)
        self.assertIn("Files", out)

    def test_json_output_is_valid_and_complete(self):
        rc, out = self.run_windows(self.STATS, json=True)
        data = json.loads(out)
        self.assertEqual(data["mode"], "multi")
        self.assertEqual([w["title"] for w in data["windows"]], ["Settings", "Files"])

    def test_desktop_mode_explains_itself(self):
        rc, out = self.run_windows({"mode": "desktop", "window": {"width": 1280, "height": 720, "mapped": True},
                                    "windows": []}, json=False)
        self.assertEqual(rc, rt.EXIT_OK)
        self.assertIn("One window, 1280x720", out)
        self.assertIn("androix mode multi", out)

    def test_old_statistics_without_a_mode_count_as_desktop(self):
        rc, out = self.run_windows({"window": {"width": 800, "height": 600, "mapped": False}}, json=False)
        self.assertIn("full desktop", out)
        self.assertIn("(hidden)", out)

    def test_display_status_lists_windows_in_multi_mode(self):
        info = {"bridge_installed": True, "bridge_running": True, "bridge_pid": 9, "stats": dict(
            self.STATS, dpi=96, dpi_source="x", fps=1, commit_fps=1, dropped=0, stalls=0, bridge_cpu_percent=0,
            xserver_roundtrip_ms_avg=0, bound_globals={}), "gpu_devices": [], "acceleration": []}
        out = []
        with mock.patch.object(dp, "status_info", return_value=info):
            dp.print_status(types.SimpleNamespace(json=False), out=out.append)
        text = "\n".join(out)
        self.assertIn("multi-window", text)
        self.assertIn("2 open", text)
        self.assertIn("Settings", text)


class StartInMultiMode(IsolatedConfig):
    ENV = {"XDG_RUNTIME_DIR": "/run/user/1", "DBUS_SESSION_BUS_ADDRESS": "unix:path=/x", "DISPLAY": ":0"}
    PROBE = {"dpi": 96.0, "mit_shm": {"fd_passing_version": True}}

    def args(self, **kw):
        base = dict(headless=False, no_wait=False, wait_timeout=5, verbose=False, size=None, fullscreen=False,
                    dpi=None, density=None, present="auto", no_show=False, no_full_ui=False, no_bridge=False)
        base.update(kw)
        return types.SimpleNamespace(**base)

    def run_start(self, args):
        spawn = mock.Mock(return_value=mock.Mock(pid=4242))
        out = io.StringIO()
        env = dict(self.ENV)
        state_dir = tempfile.mkdtemp(dir=self.tmp.name)
        with mock.patch.object(rt, "user_env", return_value=env), \
                mock.patch.object(rt, "session_state", return_value=None), \
                mock.patch.object(rt, "spawn_session", spawn), \
                mock.patch.object(rt, "wait_ready", return_value=rt.EXIT_OK), \
                mock.patch.object(rt, "state_dir", return_value=state_dir), \
                mock.patch.object(dp, "probe", return_value=self.PROBE), \
                mock.patch.object(dp, "start_bridge", return_value=(555, True)) as sb, \
                redirect_stdout(out):
            rc = rt.start(args)
        self.assertEqual(rc, rt.EXIT_OK)
        return types.SimpleNamespace(env=spawn.call_args.args[1], out=out.getvalue(), start_bridge=sb)

    def test_multi_mode_does_not_ask_for_the_full_ui(self):
        r = self.run_start(self.args(mode="multi"))
        self.assertNotIn("ANDROIX_SHOW_FULL_UI", r.env)
        self.assertEqual(r.env["ANDROIX_MODE"], "multi")
        self.assertEqual(r.start_bridge.call_args.args[1]["mode"], "multi")
        self.assertIn("multi-window", r.out)
        self.assertIn("androix app launch", r.out)

    def test_desktop_mode_is_exactly_as_in_phase_4(self):
        r = self.run_start(self.args())
        self.assertEqual(r.env["ANDROIX_SHOW_FULL_UI"], "1")
        self.assertEqual(r.env["ANDROIX_MODE"], "desktop")
        self.assertNotIn("androix app launch", r.out)

    def test_saved_mode_applies_without_an_option(self):
        uimode.save_mode("multi")
        r = self.run_start(self.args())
        self.assertEqual(r.env["ANDROIX_MODE"], "multi")
        self.assertNotIn("ANDROIX_SHOW_FULL_UI", r.env)

    def test_an_explicit_mode_option_becomes_the_saved_choice(self):
        self.run_start(self.args(mode="multi"))
        self.assertEqual(uimode.load_mode(), "multi")
        self.run_start(self.args(mode="desktop"))
        self.assertEqual(uimode.load_mode(), "desktop")

    def test_without_an_option_the_saved_choice_is_left_alone(self):
        uimode.save_mode("multi")
        before = Path(uimode.config_path()).read_text()
        self.run_start(self.args())
        self.assertEqual(Path(uimode.config_path()).read_text(), before)

    def test_headless_start_has_no_windows_and_no_mode(self):
        r = self.run_start(self.args(headless=True, mode="multi"))
        self.assertNotIn("ANDROIX_MODE", r.env)
        self.assertNotIn("ANDROIX_SHOW_FULL_UI", r.env)


class ModeReachesAndroid(unittest.TestCase):
    """session -> container property persist.waydroid.multi_windows"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.defaults = dict(tools.config.session_defaults, xdg_runtime_dir=self.tmp.name, wayland_display="None",
                             waydroid_data=self.tmp.name + "/data", xdg_data_home=self.tmp.name)
        self.container = mock.MagicMock()
        patches = [
            mock.patch.object(tools.config, "session_defaults", self.defaults),
            mock.patch.object(sm.dbus, "SessionBus", mock.MagicMock()),
            mock.patch.object(sm.dbus.service, "BusName", mock.MagicMock()),
            mock.patch.object(sm.GLib, "MainLoop", mock.MagicMock()),
            mock.patch.object(sm.GLib, "unix_signal_add", mock.MagicMock()),
            mock.patch.object(sm.tools.helpers.props, "host_get", return_value=""),
            mock.patch.object(sm.tools.helpers.ipc, "DBusContainerService", return_value=self.container),
            mock.patch.object(sm.services.user_manager, "start", mock.MagicMock()),
            mock.patch.object(sm.services.clipboard_manager, "start", mock.MagicMock()),
            mock.patch.object(sm.services.notification_manager, "start", mock.MagicMock()),
            mock.patch.object(sm, "service", mock.MagicMock()),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        Path(self.tmp.name, "wayland-0").touch()

    def session_for(self, mode):
        env = {} if mode is None else {"ANDROIX_MODE": mode}
        with mock.patch.dict(os.environ, env):
            if mode is None:
                os.environ.pop("ANDROIX_MODE", None)
            sm.start(types.SimpleNamespace())
        return self.container.Start.call_args.args[0]

    def test_session_carries_the_mode(self):
        self.assertEqual(self.session_for("multi")["multi_windows"], "true")
        self.assertEqual(self.session_for("desktop")["multi_windows"], "false")

    def test_without_a_mode_the_session_leaves_android_alone(self):
        self.assertEqual(self.session_for(None)["multi_windows"], "None")
        self.assertEqual(self.session_for("bogus")["multi_windows"], "None")

    def props_for(self, multi_windows):
        work = Path(self.tmp.name, "work")
        work.mkdir(exist_ok=True)
        (work / "waydroid_base.prop").write_text("ro.base=1\n")
        out = Path(self.tmp.name, "waydroid.prop")
        cfg = dict(self.defaults, multi_windows=multi_windows)
        with mock.patch.object(images, "which", return_value="/usr/bin/waydroid-sensord"):
            images.make_prop(types.SimpleNamespace(work=str(work)), cfg, str(out))
        return out.read_text().splitlines()

    def test_container_writes_the_property(self):
        self.assertIn("persist.waydroid.multi_windows=true", self.props_for("true"))
        self.assertIn("persist.waydroid.multi_windows=false", self.props_for("false"))

    def test_no_property_when_no_mode_was_chosen(self):
        self.assertFalse([p for p in self.props_for("None") if "multi_windows" in p])

    def test_an_old_session_without_the_key_still_works(self):
        work = Path(self.tmp.name, "work2")
        work.mkdir()
        (work / "waydroid_base.prop").write_text("ro.base=1\n")
        cfg = dict(self.defaults)
        del cfg["multi_windows"]
        out = Path(self.tmp.name, "p2.prop")
        with mock.patch.object(images, "which", return_value="/x"):
            images.make_prop(types.SimpleNamespace(work=str(work)), cfg, str(out))
        self.assertNotIn("multi_windows", out.read_text())


if __name__ == "__main__":
    unittest.main()
