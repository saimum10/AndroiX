# AndroiX: split APK packages (.apks, .xapk, .apkm).
import io
import os
import sys
import tempfile
import types
import unittest
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
import _axml
from tools.actions import appctl
from tools.helpers import apkinfo, bundle, pm

DEVICE = {"abis": ["x86_64", "x86", "arm64-v8a"], "sdk": 33, "density": 240}
PKG = "org.example.app"


def apk_bytes(**kw):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        z.writestr("AndroidManifest.xml", _axml.manifest(**kw))
    return data.getvalue()


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        env = mock.patch.dict(os.environ, {"XDG_CACHE_HOME": self.tmp + "/cache"})
        env.start()
        self.addCleanup(env.stop)

    def make(self, name, entries):
        path = os.path.join(self.tmp, name)
        with zipfile.ZipFile(path, "w") as z:
            for entry, data in entries.items():
                z.writestr(entry, data)
        return path

    def xapk(self, **extra):
        entries = {PKG + ".apk": apk_bytes(), "manifest.json": b"{}", "icon.png": b"x"}
        for split in ("config.x86_64", "config.armeabi_v7a", "config.arm64_v8a", "config.hdpi", "config.xxhdpi",
                      "config.bn", "config.en"):
            entries[split + ".apk"] = apk_bytes(split=split)
        entries.update(extra)
        return self.make("a.xapk", entries)

    def splits(self, path, device=DEVICE):
        with bundle.opened(path, device) as pkg:
            self.assertTrue(all(os.path.isfile(p) for _, p, _ in pkg.apks))
            return [s for _, _, s in pkg.apks]


class Selection(Base):
    def test_abi_and_density_are_chosen_languages_kept(self):
        self.assertEqual(self.splits(self.xapk()),
                         [None, "config.bn", "config.en", "config.hdpi", "config.x86_64"])

    def test_temporary_files_are_removed(self):
        self.splits(self.xapk())
        self.assertEqual(os.listdir(self.tmp + "/cache/androix"), [])

    def test_bundletool_variants_and_standalones(self):
        path = self.make("a.apks", {
            "toc.pb": b"", "standalones/standalone-hdpi.apk": apk_bytes(),
            "splits/base-master.apk": apk_bytes(min_sdk=21), "splits/base-master_2.apk": apk_bytes(min_sdk=31),
            "splits/base-master_3.apk": apk_bytes(min_sdk=99), "splits/base-x86_64.apk": apk_bytes(split="config.x86_64")})
        with bundle.opened(path, DEVICE) as pkg:
            self.assertEqual(len(pkg.apks), 2)
        self.assertEqual(bundle.variant("splits/base-x86_64.apk"), 0)
        self.assertEqual(bundle.variant("splits/base-x86_64_2.apk"), 2)

    def test_errors(self):
        cases = {
            "no native code": {"base.apk": apk_bytes(), "a.apk": apk_bytes(split="config.mips")},
            "no base": {"a.apk": apk_bytes(split="config.en")},
            "different apps": {"base.apk": apk_bytes(), "a.apk": apk_bytes(split="config.en", package="x.y")},
            "different versions": {"base.apk": apk_bytes(), "a.apk": apk_bytes(split="config.en", code=8)},
            "newer Android": {"base.apk": apk_bytes(min_sdk=40)},
        }
        for message, entries in cases.items():
            with self.assertRaisesRegex(apkinfo.ApkError, message):
                self.splits(self.make("e.apkm", entries))
        encrypted = os.path.join(self.tmp, "old.apkm")
        with open(encrypted, "wb") as f:
            f.write(b"APKM encrypted")
        with self.assertRaisesRegex(apkinfo.ApkError, "encrypted"):
            bundle.is_bundle(encrypted)
        self.assertFalse(bundle.is_bundle(_axml.apk(self.tmp + "/plain.apk")))

    def test_obb_of_another_app_is_refused(self):
        with self.assertRaisesRegex(apkinfo.ApkError, "expansion"):
            self.splits(self.xapk(**{"Android/obb/other.app/main.7.other.app.obb": b"data"}))


class Install(Base):
    def run_install(self, path, fail_on=None):
        calls, lines = [], []

        def reply(method, *params):
            calls.append(method)
            if method == fail_on:
                raise appctl.OpError("INSTALL_FAILED_INVALID_APK", "bad")
            return 42 if method == "InstallBegin" else None

        with mock.patch.object(appctl, "ensure_ready", return_value=0), \
                mock.patch.object(appctl, "package_op", return_value=DEVICE), \
                mock.patch.object(appctl, "installed_info", return_value=None), \
                mock.patch.object(appctl, "_reply", reply):
            rc, _ = appctl.install_apk(types.SimpleNamespace(), path, lines.append)
        return rc, calls, "\n".join(lines)

    def test_session_progress_and_obb(self):
        obb = "Android/obb/{0}/main.7.{0}.obb".format(PKG)
        rc, calls, text = self.run_install(self.xapk(**{obb: b"data"}))
        self.assertEqual(rc, 0, text)
        self.assertEqual(calls, ["InstallBegin"] + ["InstallWrite"] * 5 + ["InstallCommit", "ImportObb"])
        self.assertIn("Progress: 100%", text)
        self.assertIn("Installed " + PKG, text)

    def test_a_failure_abandons_the_session(self):
        rc, calls, text = self.run_install(self.xapk(), fail_on="InstallWrite")
        self.assertEqual((rc, calls[-1]), (1, "InstallAbandon"), text)
        self.assertIn("could not install", text)


class Service(Base):
    def test_session_commands(self):
        seen = []

        def run(args, argv, stdin=None, timeout=None):
            seen.append(argv[1])
            return "Success: created install session [7]\n" if argv[1] == "install-create" else "Success\n"

        path = self.make("x", {})
        session = pm.install_begin(None, 100, run)
        with open(path, "rb") as f:
            with self.assertRaises(pm.PmError):
                pm.install_write(None, session, "../x.apk", f.fileno(), run)
            pm.install_write(None, session, "base.apk", f.fileno(), run)
        pm.install_commit(None, session, run)
        self.assertEqual(seen, ["install-create", "install-write", "install-commit"])
        with self.assertRaisesRegex(pm.PmError, "unknown install session"):
            pm.install_commit(None, session, run)

    def test_device_facts(self):
        answers = {"ro.build.version.sdk": "33\n", "ro.product.cpu.abilist": "x86_64,x86\n",
                   "density": "Physical density: 160\nOverride density: 240\n"}
        self.assertEqual(pm.device_info(None, lambda a, argv: answers[argv[-1]]),
                         {"abis": ["x86_64", "x86"], "sdk": 33, "density": 240})

    def test_obb_name_is_checked(self):
        with open(self.make("x", {}), "rb") as f:
            with self.assertRaises(pm.PmError):
                pm.import_obb(None, f.fileno(), PKG, "../a.obb", run=self.fail)


if __name__ == "__main__":
    unittest.main()
