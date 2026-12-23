"""App management end to end over REAL D-Bus (two private daemons): client -> real container service
methods -> fake lxc-attach. The APK travels as a file descriptor. No LXC, binder or Android."""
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
class AppsOverDBus(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls.tmp.name)
        (tmp / "bin").mkdir()
        shutil.copy(TESTS / "_fake_lxc_attach.py", tmp / "bin/lxc-attach")
        os.chmod(tmp / "bin/lxc-attach", 0o755)
        cls.state = tmp / "pm.json"
        cls.state.write_text(json.dumps({"apps": {}, "log": []}))
        cls.daemons, addrs = [], []
        for _ in range(2):
            p = subprocess.Popen(["dbus-daemon", "--session", "--nofork", "--print-address=1"],
                                 stdout=subprocess.PIPE, text=True)
            cls.daemons.append(p)
            addrs.append(p.stdout.readline().strip())
        env = dict(os.environ, DBUS_SESSION_BUS_ADDRESS=addrs[0], DBUS_SYSTEM_BUS_ADDRESS=addrs[1],
                   PATH=str(tmp / "bin") + os.pathsep + os.environ["PATH"], FAKE_PM_STATE=str(cls.state),
                   FAKE_ROOT=str(TESTS.parent), FAKE_STATE="FROZEN", XDG_RUNTIME_DIR=cls.tmp.name,
                   XDG_STATE_HOME=cls.tmp.name)
        r = subprocess.run([sys.executable, str(TESTS / "_apps_driver.py")], env=env,
                           capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            raise AssertionError("driver failed:\n" + r.stdout + r.stderr)
        cls.out = json.loads(r.stdout.strip().splitlines()[-1])
        cls.log = json.loads(cls.state.read_text())["log"]

    @classmethod
    def tearDownClass(cls):
        for p in cls.daemons:
            p.terminate()
            p.wait()
        cls.tmp.cleanup()

    def test_update_needs_an_installed_app(self):
        self.assertEqual(self.out["update_missing"][0], 1)
        self.assertIn("is not installed", self.out["update_missing"][1][-1])

    def test_install_streams_the_apk_and_downgrade_is_explained(self):
        self.assertEqual(self.out["install"], [0, ["Installing org.example.app 2.0...",
                                                   "Installed org.example.app 2.0"]])
        self.assertEqual(self.out["downgrade"][0], 1)
        self.assertIn("installed version is newer", self.out["downgrade"][1][-1])

    def test_list_clear_remove(self):
        self.assertEqual(self.out["list_user"], [0, ["org.example.app\t2"]])
        self.assertEqual(self.out["clear"][0], 0)
        self.assertEqual(self.out["remove"], [0, ["Removed org.example.app"]])
        self.assertEqual(self.out["remove_again"][0], 1)

    def test_launchers(self):
        self.assertEqual(self.out["launcher_list_None"], [0, ["com.android.launcher3/.Launcher   (default)"]])
        self.assertEqual(self.out["launcher_set-default_com.android.launcher3/.Launcher"][0], 0)
        self.assertEqual(self.out["launcher_set-default_x.y/.Nope"][0], 1)

    def test_only_fixed_operations_exist(self):
        self.assertTrue(self.out["start_ok"])
        self.assertEqual(self.out["bad_op"], "BAD_ARGUMENT")
        tools = {os.path.basename(argv[0]) for argv in self.log}
        self.assertEqual(tools, {"dumpsys", "pm", "cmd", "am"})


if __name__ == "__main__":
    unittest.main()
