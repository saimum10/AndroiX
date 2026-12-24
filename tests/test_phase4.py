"""New Phase 4 (clipboard switch, drag and drop, USB passthrough): fake sysfs, fake Android, real shell."""
import io
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
import _engine  # noqa: F401

from tools.actions import dropctl, runtime, usbctl
from tools.helpers import arguments
from tools.gui import model
from tools.helpers import clipcfg, dropcfg, pm, usb
from tools.services import usb_manager

ns = types.SimpleNamespace


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name


def device(vendor="1a86", product="7523", serial="", classes=("ff",), hub=False, mounted=False, dev=5,
           port="1-2"):
    return {"port": port, "vendor": vendor, "product": product, "serial": serial, "name": "Thing", "bus": 1,
            "dev": dev, "major": 189, "minor": dev - 1, "classes": list(classes), "hub": hub, "mounted": mounted}


class Usb(Tmp):
    def sysfs(self, name, **files):
        for key, value in files.items():
            path = Path(self.dir, name, key)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(value + "\n")

    def test_scan_reads_devices_and_interfaces(self):
        self.sysfs("1-2", idVendor="1A86", idProduct="7523", busnum="1", devnum="5", dev="189:4",
                   bDeviceClass="00", product="Serial", manufacturer="QinHeng")
        self.sysfs("1-2/1-2:1.0", bInterfaceClass="03")
        self.sysfs("1-2:1.0", bInterfaceClass="03")
        (found,) = usb.scan(self.dir)
        self.assertEqual((found["vendor"], found["bus"], found["dev"], found["name"]),
                         ("1a86", 1, 5, "QinHeng Serial"))
        self.assertIn("03", found["classes"])

    def test_refusals(self):
        self.assertIsNone(usb.refusal(device()))
        self.assertIn("hub", usb.refusal(device(hub=True), force=True))
        self.assertIn("unmount", usb.refusal(device(mounted=True), force=True))
        self.assertIn("--force", usb.refusal(device(classes=("03",))))
        self.assertIsNone(usb.refusal(device(classes=("03",)), force=True))

    def test_allow_deny_and_replug(self):
        entry = usb.allow(self.dir, "1a86:7523", [device(serial="AB")])
        self.assertEqual(usb.format_id(entry), "1a86:7523:AB")
        replugged = device(serial="AB", dev=9)
        self.assertEqual(usb.desired([replugged, device(serial="CD")], usb.load(self.dir)), [replugged])
        self.assertEqual(usb.desired([device(serial="AB", mounted=True)], usb.load(self.dir)), [])
        self.assertEqual(usb.deny(self.dir, "1a86:7523"), 1)
        self.assertEqual(usb.load(self.dir), [])

    def test_allow_needs_a_connected_safe_device(self):
        for text, devices in (("1a86:7523", []), ("zz", [device()]), ("1a86:7523", [device(hub=True)])):
            with self.assertRaises(usb.UsbError):
                usb.allow(self.dir, text, devices)

    def test_damaged_list_allows_nothing(self):
        Path(self.dir, usb.CONFIG_NAME).write_text("{")
        self.assertEqual(usb.load(self.dir), [])

    def test_in_use(self):
        mounts, swaps = Path(self.dir, "m"), Path(self.dir, "s")
        mounts.write_text("36 25 8:17 / /media/x rw - vfat /dev/sdb1 rw\n")
        swaps.write_text("Filename Type\n")
        self.assertTrue(usb.in_use_by_host([("sdb1", "8:17")], str(mounts), str(swaps)))
        self.assertFalse(usb.in_use_by_host([("sdc1", "8:33")], str(mounts), str(swaps)))

    def test_cli_needs_root_and_lists(self):
        lines = []
        args = ns(usb_action="allow", device="1a86:7523", force=False)
        self.assertEqual(usbctl.usb_command(args, lines.append, self.dir, lambda: [device()], False),
                         runtime.EXIT_FAIL)
        self.assertEqual(usbctl.usb_command(args, lines.append, self.dir, lambda: [device()], True), 0)
        self.assertIn("androix restart", "\n".join(lines))
        out = []
        usbctl.usb_command(ns(usb_action="list", json=True), out.append, self.dir, lambda: [])
        rows, error = model.parse_usb(out[0])
        self.assertEqual((rows[0]["connected"], rows[0]["allowed"], error), (False, True, ""))

    def test_sync_only_acts_on_changes_and_refreezes(self):
        calls, present, state = [], [device()], ["FROZEN"]
        sync = usb_manager.Sync(self.dir, lambda: state[0], lambda: calls.append("freeze"),
                                lambda: calls.append("unfreeze"),
                                lambda argv: calls.append(argv[5:]) or "ANDROIX_OK", lambda: present)
        sync.tick()
        self.assertEqual(calls, [])                         # nothing allowed: Android is never touched
        usb.allow(self.dir, "1a86:7523", present)
        sync.tick()
        self.assertEqual(calls, ["unfreeze", ["001", "005", "189", "4"], "freeze"])
        calls.clear()
        for _ in range(40):
            sync.tick()
        self.assertEqual(calls, [])                         # frozen and unchanged: stays asleep
        present.clear()
        sync.tick()
        self.assertEqual(calls, ["unfreeze", [], "freeze"])  # unplugged: node removed

    @unittest.skipUnless(os.geteuid() == 0, "mknod needs root")
    def test_sync_script_in_a_real_shell(self):
        root = os.path.join(self.dir, "usb")

        def run(devices):
            argv = usb.sync_argv(devices, root)
            r = subprocess.run(["sh"] + argv[1:], capture_output=True, text=True)
            if "Operation not permitted" in r.stderr:
                self.skipTest("mknod is not allowed here")
            self.assertIn("ANDROIX_OK", r.stdout, r.stderr)

        run([device()])
        node = os.stat(os.path.join(root, "001", "005"))
        self.assertTrue(stat.S_ISCHR(node.st_mode))
        self.assertEqual((os.major(node.st_rdev), os.minor(node.st_rdev), node.st_gid,
                          stat.S_IMODE(node.st_mode)), (189, 4, 1018, 0o660))
        run([device(dev=9)])
        self.assertEqual(os.listdir(os.path.join(root, "001")), ["009"])


class Import(Tmp):
    def test_names_cannot_escape(self):
        self.assertEqual(pm.safe_name("../../etc/pass wd"), ("pass wd", ""))
        self.assertEqual(pm.safe_name("..hidden.txt"), ("hidden", ".txt"))
        self.assertEqual(pm.safe_name('a<b>:"c?.png'), ("a_b___c_", ".png"))
        self.assertLessEqual(len(pm.safe_name("é" * 500 + ".jpg")[0].encode()), 200)

    def test_import_script_never_overwrites(self):
        script = pm.IMPORT_SCRIPT.replace("chown 1023:1023", ": chown")
        target = os.path.join(self.dir, "Download", "AndroiX")
        for data in (b"one", b"two"):
            r = subprocess.run(["sh", "-c", script, "sh", target, "a $(x)", ".txt"], input=data,
                               capture_output=True)
            self.assertIn(b"ANDROIX_OK 3 ", r.stdout, r.stderr)
        self.assertEqual(sorted(os.listdir(target)), ["a $(x) (1).txt", "a $(x).txt"])

    def android(self, replies):
        def run(_args, argv, stdin=None, timeout=60):
            self.calls.append(argv)
            if argv[0].endswith("/sh"):
                return "ANDROIX_OK 3 /data/media/0/Download/AndroiX/n.txt\n"
            if argv[0].endswith("content"):
                return "Result: Bundle[{android.intent.extra.STREAM=content://media/external/file/7}]"
            if argv[0].endswith("am"):
                return replies.pop(0)
            return "priority=0\norg.viewer/.Main\n"
        self.calls = []
        path = Path(self.dir, "n.txt")
        path.write_text("abc")
        with open(path, "rb") as f:
            return pm.import_fd(None, f.fileno(), "n.txt", "open", run)

    def test_open_then_share_fallback(self):
        result = self.android(["Starting: Intent\n"])
        self.assertEqual((result["action"], result["package"]), ("open", "org.viewer"))
        result = self.android(["Error: Activity not started\n", "Starting: Intent\n"])
        self.assertEqual(result["action"], "share")
        result = self.android(["Error: x\n", "Error: y\n"])
        self.assertEqual(result["action"], "save")
        self.assertIn("No Android app", result["note"])


class Drop(Tmp):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.dir})
        env.start()
        self.addCleanup(env.stop)

    def files(self, *names):
        for name in names:
            Path(self.dir, name).write_bytes(b"x")
        return [os.path.join(self.dir, n) for n in names]

    def drop(self, files, **kw):
        self.sent, self.installed, self.notes = [], [], []
        return dropctl.drop_command(
            ns(FILES=files, **kw), lambda *_: None, lambda *a: self.notes.append(a),
            lambda args, path, out, autostart: self.installed.append(path) or (0, "Installed"),
            lambda path, action: self.sent.append((path, action)) or {"path": "/x", "action": action,
                                                                     "package": None},
            lambda *a: None, lambda *a, **k: runtime.EXIT_OK)

    def test_apk_installed_file_opened_many_only_saved(self):
        apk, one, two = self.files("a.APK", "b.txt", "c.txt")
        self.assertEqual(self.drop([apk, one]), 0)
        self.assertEqual((self.installed, self.sent), ([apk], [(one, "open")]))
        self.drop([one, two])
        self.assertEqual([action for _, action in self.sent], ["save", "save"])

    def test_bundles_are_installed_folders_refused_and_default(self):
        (bundle,) = self.files("a.xapk")
        self.assertEqual(self.drop([bundle, self.dir]), runtime.EXIT_FAIL)
        self.assertEqual((self.sent, self.installed), ([], [bundle]))
        self.drop([], drop_default="share")
        self.assertEqual(dropcfg.load(), "share")

    def test_cli_parses_what_the_bridge_sends(self):
        with mock.patch.object(sys, "argv", ["androix", "drop", "--", "/tmp/-a", "/tmp/b c"]):
            args = arguments()
        self.assertEqual(args.FILES, ["/tmp/-a", "/tmp/b c"])


class Clipboard(Tmp):
    def test_on_returns_to_the_old_direction(self):
        env = {"XDG_CONFIG_HOME": self.dir}
        clipcfg.save("to-android", env)
        clipcfg.save("off", env)
        clipcfg.save("off", env)
        self.assertEqual((clipcfg.load(env), clipcfg.resume(env)), ("off", "to-android"))


BUILD = Path(__file__).resolve().parent.parent / "build" / "bridge"


@unittest.skipUnless((BUILD / "androix-bridge").exists() and (BUILD / "androix-xdnd-source").exists()
                     and shutil.which("Xvfb") and shutil.which("xdotool"), "needs make bridge, Xvfb, xdotool")
class DragAndDrop(Tmp):
    """The real bridge on a virtual X server; a small XDND source drops files on its window."""

    def start(self, proc):
        self.addCleanup(lambda: (proc.terminate(), proc.wait(10)))
        return proc

    def wait(self, check, what):
        for _ in range(200):
            value = check()
            if value:
                return value
            time.sleep(0.05)
        self.fail(what)

    def test_drop_reaches_the_handler_with_decoded_paths(self):
        read, write = os.pipe()
        xvfb = self.start(subprocess.Popen(["Xvfb", "-displayfd", str(write), "-screen", "0", "1024x768x24"],
                                           pass_fds=[write], stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL))
        os.close(write)
        with os.fdopen(read) as f:
            display = ":" + f.readline().strip()
        self.assertIsNone(xvfb.poll())
        got = Path(self.dir, "got")
        handler = Path(self.dir, "handler")
        handler.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "{0}.tmp" && mv "{0}.tmp" "{0}"\n'.format(got))
        handler.chmod(0o755)
        env = dict(os.environ, DISPLAY=display, XDG_RUNTIME_DIR=self.dir, XDG_CONFIG_HOME=self.dir,
                   ANDROIX_DROP_HANDLER=str(handler))
        self.start(subprocess.Popen([str(BUILD / "androix-bridge"), "--socket", "dnd-0"], env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))

        def window():
            r = subprocess.run(["xdotool", "search", "--class", "androix"], env=env, capture_output=True, text=True)
            return r.stdout.split()

        win = self.wait(window, "no bridge window")[0]
        source = [str(BUILD / "androix-xdnd-source"), win]
        r = subprocess.run(source + ["file:///tmp/a%20b.apk\r\nfile:///tmp/%24(x)\r\n"], env=env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.stdout.strip(), "accepted")
        self.wait(got.exists, "the handler did not run")
        self.assertEqual(got.read_text().splitlines(), ["drop", "--", "/tmp/a b.apk", "/tmp/$(x)"])
        r = subprocess.run(source + ["http://example.com/x\r\n"], env=env, capture_output=True, text=True,
                           timeout=30)
        self.assertEqual(r.stdout.strip(), "rejected")


if __name__ == "__main__":
    unittest.main()
