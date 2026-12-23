"""Command-line surface of Phase 3 and the systemd units."""
import configparser
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import _engine  # noqa: F401
from tools import helpers

ROOT = Path(__file__).resolve().parents[1]


def parse(*argv):
    with mock.patch.object(sys, "argv", ["androix", *argv]):
        return helpers.arguments()


class Cli(unittest.TestCase):
    def test_start(self):
        a = parse("start", "--headless", "--timeout", "12", "--no-wait")
        self.assertEqual((a.action, a.headless, a.wait_timeout, a.no_wait), ("start", True, 12, True))
        a = parse("start")
        self.assertEqual((a.headless, a.wait_timeout, a.no_wait), (False, 300, False))

    def test_stop_restart_status_doctor(self):
        self.assertEqual(parse("stop").wait_timeout, 90)
        a = parse("restart", "--headless")
        self.assertEqual((a.action, a.headless, a.wait_timeout), ("restart", True, 300))
        self.assertTrue(parse("status", "--json").json)
        self.assertTrue(parse("doctor", "--json").json)
        self.assertFalse(parse("doctor").json)

    def test_session_start_headless_and_log_options(self):
        self.assertTrue(parse("session", "start", "--headless").headless)
        self.assertFalse(parse("session", "start").headless)
        a = parse("log", "--session", "--no-follow", "-n", "5")
        self.assertEqual((a.session_log, a.no_follow, a.lines), (True, True, "5"))
        a = parse("log")
        self.assertEqual((a.session_log, a.no_follow), (False, False))

    def test_existing_commands_are_untouched(self):
        self.assertEqual(parse("shell", "ls").COMMAND, ["ls"])
        self.assertEqual(parse("init", "-s", "GAPPS").system_type, "GAPPS")
        self.assertEqual(parse("container", "stop").subaction, "stop")
        self.assertEqual(parse("app", "launch", "com.x").PACKAGE, "com.x")

    def test_display_options_of_start_and_restart(self):
        a = parse("start", "--size", "1600x900", "--fullscreen", "--dpi", "144", "--density", "240",
                  "--present", "put-image", "--no-show", "--no-full-ui")
        self.assertEqual((a.size, a.fullscreen, a.dpi, a.density, a.present, a.no_show, a.no_full_ui),
                         ("1600x900", True, 144.0, 240, "put-image", True, True))
        a = parse("start")
        self.assertEqual((a.size, a.fullscreen, a.dpi, a.density, a.present, a.no_bridge),
                         (None, False, None, None, "auto", False))
        self.assertTrue(parse("start", "--no-bridge").no_bridge)
        self.assertEqual(parse("restart", "--fullscreen", "--size", "800x600").size, "800x600")
        with self.assertRaises(SystemExit):
            parse("start", "--present", "gl")

    def test_show_and_display_commands(self):
        self.assertEqual(parse("show").action, "show")
        a = parse("display", "status", "--json")
        self.assertEqual((a.action, a.subaction, a.json), ("display", "status", True))
        self.assertEqual(parse("display", "probe").subaction, "probe")
        t = parse("display", "test", "--seconds", "3", "--uncapped", "--size", "640x480")
        self.assertEqual((t.seconds, t.uncapped, t.size, t.present), (3, True, "640x480", "auto"))
        self.assertEqual(parse("display", "software-render", "on").mode, "on")
        with self.assertRaises(SystemExit):
            parse("display", "software-render", "maybe")

    def test_wait_timeout_does_not_collide_with_engine_timeout(self):
        # tools.prep_args() sets args.timeout = 1800 after parsing; our option has its own name
        a = parse("start", "--timeout", "5")
        self.assertFalse(hasattr(a, "timeout"))


def unit(name):
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    cp.optionxform = str
    cp.read(ROOT / "systemd" / name)
    return cp


class Units(unittest.TestCase):
    def test_container_unit_clean_shutdown_settings(self):
        s = unit("androix-container.service")["Service"]
        self.assertEqual(s["ExecStart"], "/usr/bin/androix container start")
        self.assertEqual(s["BusName"], "id.waydro.Container")
        self.assertEqual(s["KillMode"], "mixed")
        self.assertEqual(s["TimeoutStopSec"], "60")
        self.assertEqual(s["ExecStopPost"], "-/usr/bin/androix container stop")

    def test_session_unit(self):
        u = unit("androix-session.service")
        s = u["Service"]
        self.assertEqual(s["ExecStart"], "/usr/bin/androix session start $ANDROIX_SESSION_ARGS")
        self.assertTrue(s["EnvironmentFile"].startswith("-"))     # optional file
        self.assertEqual(s["KillMode"], "mixed")
        self.assertEqual(u["Install"]["WantedBy"], "default.target")
        self.assertNotIn("Restart", s)

    def test_session_unit_is_the_headless_one_and_excludes_the_desktop_unit(self):
        u = unit("androix-session.service")
        self.assertIn("headless", u["Unit"]["Description"])
        self.assertEqual(u["Unit"]["Conflicts"], "androix-desktop.service")

    def test_bridge_unit(self):
        u = unit("androix-bridge.service")
        s = u["Service"]
        self.assertEqual(s["Type"], "notify")            # androix-bridge sends READY=1 itself
        self.assertEqual(s["NotifyAccess"], "main")
        self.assertTrue(s["ExecStart"].startswith("/usr/lib/androix/bin/androix-bridge --socket androix-0 "))
        self.assertIn("$ANDROIX_BRIDGE_ARGS", s["ExecStart"])
        self.assertIn("%t/androix-bridge.stats.json", s["ExecStart"])      # %t = $XDG_RUNTIME_DIR
        self.assertTrue(s["EnvironmentFile"].startswith("-"))
        self.assertEqual(s["Restart"], "no")
        self.assertEqual(u["Unit"]["PartOf"], "androix-desktop.service")

    def test_desktop_unit_ties_the_session_to_the_bridge(self):
        u = unit("androix-desktop.service")
        s = u["Service"]
        self.assertEqual(u["Unit"]["Requires"], "androix-bridge.service")
        self.assertIn("androix-bridge.service", u["Unit"]["After"])
        self.assertEqual(u["Unit"]["Conflicts"], "androix-session.service")
        self.assertEqual(s["ExecStart"], "/usr/bin/androix session start $ANDROIX_SESSION_ARGS")
        self.assertEqual(s["KillMode"], "mixed")
        self.assertEqual(u["Install"]["WantedBy"], "graphical-session.target")
        text = (ROOT / "systemd/androix-desktop.service").read_text()     # two Environment= lines
        self.assertIn("Environment=WAYLAND_DISPLAY=androix-0\n", text)
        self.assertIn("Environment=ANDROIX_SHOW_FULL_UI=1\n", text)

    def test_units_pass_systemd_analyze_verify(self):
        if not shutil.which("systemd-analyze"):
            self.skipTest("systemd-analyze not installed")
        with tempfile.TemporaryDirectory() as root:
            sysd = Path(root, "usr/lib/systemd/system")
            sysd.mkdir(parents=True)
            Path(root, "usr/bin").mkdir(parents=True)
            exe = Path(root, "usr/bin/androix")
            exe.write_text("#!/bin/sh\n")
            exe.chmod(0o755)
            for pattern in ("dbus.*", "sysinit.target", "basic.target", "multi-user.target"):
                for f in Path("/usr/lib/systemd/system").glob(pattern):
                    shutil.copy(f, sysd)
            # the user units are checked as system units: same directives, %h and %t are valid in both
            shutil.copy(ROOT / "systemd/androix-container.service", sysd)
            Path(root, "usr/lib/androix/bin").mkdir(parents=True)
            bridge = Path(root, "usr/lib/androix/bin/androix-bridge")
            bridge.write_text("#!/bin/sh\n")
            bridge.chmod(0o755)
            names = ["androix-container.service"]
            for src in ("androix-session", "androix-desktop", "androix-bridge"):
                shutil.copy(ROOT / f"systemd/{src}.service", sysd / f"{src}.service")
                names.append(f"{src}.service")
            for name in names:
                r = subprocess.run(["systemd-analyze", "verify", f"--root={root}", f"/usr/lib/systemd/system/{name}"],
                                   capture_output=True, text=True)
                if "Failed to initialize" in r.stderr or "not found" in r.stderr:
                    self.skipTest("systemd-analyze cannot run here: " + r.stderr.strip())
                self.assertEqual(r.stdout + r.stderr, "", name)  # warnings (e.g. unknown keys) are failures


if __name__ == "__main__":
    unittest.main()
