"""runtime.py against REAL python-dbus on two private dbus-daemon instances (one plays the system bus),
with fake engine services behind the real bus names/interfaces. Covers the D-Bus plumbing only:
no LXC, no binder, no Android, no root service."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent


@unittest.skipUnless(shutil.which("dbus-daemon"), "dbus-daemon not installed")
class DBusRoundTrip(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.daemons = []
        addrs = []
        for _ in range(2):
            p = subprocess.Popen(["dbus-daemon", "--session", "--nofork", "--print-address=1"],
                                 stdout=subprocess.PIPE, text=True)
            cls.daemons.append(p)
            addrs.append(p.stdout.readline().strip())
        cls.env = dict(os.environ, DBUS_SESSION_BUS_ADDRESS=addrs[0], DBUS_SYSTEM_BUS_ADDRESS=addrs[1],
                       FAKE_SESSION_FLAG=cls.tmp.name + "/session-flag", FAKE_BOOT_SECONDS="1",
                       FAKE_STOP_SECONDS="0.5")
        r = subprocess.run([sys.executable, str(TESTS / "_dbus_driver.py")], env=cls.env,
                           capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            raise AssertionError("driver failed:\n" + r.stdout + r.stderr)
        cls.out = json.loads(r.stdout.strip().splitlines()[-1])

    @classmethod
    def tearDownClass(cls):
        for p in cls.daemons:
            p.terminate()
            p.wait()
        cls.tmp.cleanup()

    def test_idle_system(self):
        o = self.out
        self.assertEqual(o["before_session"], {"session_state": None, "container_session": {}, "fully_stopped": True})
        self.assertEqual(o["status_idle"], {"service": "active", "session": "STOPPED", "container": "STOPPED", "android": "-"})
        self.assertEqual(o["stop_idle"][0], 0)
        self.assertIn("not running", o["stop_idle"][1][0])

    def test_start_waits_for_android_and_reports_state(self):
        o = self.out
        self.assertEqual(o["start"]["rc"], 0)
        self.assertGreaterEqual(o["start"]["seconds"], 1.0)   # it really waited for the fake boot
        self.assertIn("android ......... booted", o["start"]["stdout"])
        self.assertEqual(o["running_state"]["headless"], "true")
        self.assertEqual(o["running_state"]["android_ready"], "true")
        self.assertEqual(o["running_container"]["state"], "RUNNING")
        self.assertEqual(o["status_running"], {"service": "active", "session": "RUNNING", "container": "RUNNING",
                                               "android": "booted", "display": "headless (no display attached)",
                                               "session_user": "tester(1000)"})

    def test_second_start_does_not_spawn_another_session(self):
        self.assertEqual(self.out["start_again_rc"], 0)
        self.assertEqual(self.out["spawned_processes"], 1)

    def test_stop_goes_through_session_stop_and_waits(self):
        o = self.out
        self.assertEqual(o["stop"]["rc"], 0)
        self.assertEqual(o["stop"]["lines"][-1], "AndroiX stopped.")
        self.assertEqual(o["after_stop"], {"session_state": None, "container_session": {}})

    def test_restart_keeps_headless_mode(self):
        self.assertEqual(self.out["restart_rc"], 0)
        self.assertEqual(self.out["restart_state"]["headless"], "true")
        self.assertEqual(self.out["restart_state"]["android_ready"], "true")

    def test_real_engine_session_manager_answers_get_state(self):
        st = self.out["real_session_manager"]
        self.assertEqual((st["headless"], st["android_ready"]), ("true", "true"))
        self.assertTrue(st["pid"].isdigit())

    def test_missing_root_service_is_reported_not_activated(self):
        self.assertEqual(self.out["no_service"], {"container_session": None, "service_up": False})


if __name__ == "__main__":
    unittest.main()
