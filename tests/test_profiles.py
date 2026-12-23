"""AndroiX Phase 9: image profiles.

Real here: the engine's OTA lookup/download/sha256 check against a local HTTP server, waydroid.cfg,
waydroid_base.prop, GNU tar backup and restore. Faked: binder setup, LXC. No Android is run.
The backup/restore tests need root (ownership is the point) and skip otherwise.
"""
import argparse
import functools
import hashlib
import http.server
import io
import json
import os
import pwd
import shutil
import subprocess
import tempfile
import threading
import unittest
import zipfile
from contextlib import redirect_stdout
from unittest import mock

import _engine  # noqa: F401
import tools.config
import tools.helpers
import tools.helpers.logging
from tools.actions import container_manager, initializer, profilectl
from tools.helpers import profiles, uimode
from tools.helpers.profiles import ProfileError

ROOT = os.geteuid() == 0
tools.helpers.logging.add_verbose_log_level()     # the CLI does this at startup


def tar_restores_metadata():
    """Can the local tar give files back their owner and accept --acls? (Real Debian: yes.)"""
    if not ROOT:
        return False
    with tempfile.TemporaryDirectory() as tmp:
        os.chmod(tmp, 0o755)
        os.mkdir(tmp + "/in")
        os.mkdir(tmp + "/out")
        open(tmp + "/in/f", "w").close()
        os.chown(tmp + "/in/f", 10123, 10123)
        try:
            profilectl.run_tar(["--create", "--file", tmp + "/a.tar"] + profilectl.TAR_KEEP + ["-C", tmp + "/in", "."])
            profilectl.run_tar(["--extract", "--file", tmp + "/a.tar", "--same-owner"] + profilectl.TAR_KEEP
                               + ["-C", tmp + "/out"])
            return os.stat(tmp + "/out/f").st_uid == 10123
        except (ProfileError, OSError):
            return False


FULL_TAR = tar_restores_metadata()


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


def publish(web, system_type, stamp, content=None, bad_hash=False):
    """A minimal OTA channel: <web>/system/... and <web>/vendor/... with real zips and sha256 ids."""
    arch = tools.helpers.arch.host()
    for kind, leaf, image in (("system", "lineage/waydroid_{}/{}.json".format(arch, system_type), "system.img"),
                              ("vendor", "waydroid_{}/MAINLINE.json".format(arch), "vendor.img")):
        zip_name = "{}-{}-{}.zip".format(kind, system_type, stamp)
        zip_path = os.path.join(web[0], zip_name)
        with zipfile.ZipFile(zip_path, "w") as z:
            z.writestr(image, content or "{} {} {}".format(kind, system_type, stamp))
        with open(zip_path, "rb") as f:
            digest = hashlib.sha256(f.read()).hexdigest()
        channel = os.path.join(web[0], kind, leaf)
        os.makedirs(os.path.dirname(channel), exist_ok=True)
        with open(channel, "w") as f:
            json.dump({"response": [{"datetime": stamp, "filename": zip_name, "url": web[1] + "/" + zip_name,
                                     "id": "0" * 64 if bad_hash else digest}]}, f)


class Sandbox(unittest.TestCase):
    """A temporary work directory with an initialized VANILLA install, as `androix init` leaves it."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        os.chmod(self.tmp, 0o755)
        saved = dict(tools.config.defaults), dict(tools.config.session_defaults)

        def restore():
            tools.config.defaults.clear(), tools.config.defaults.update(saved[0])
            tools.config.session_defaults.clear(), tools.config.session_defaults.update(saved[1])
        self.addCleanup(restore)

        self.work = os.path.join(self.tmp, "work")
        d = tools.config.defaults
        d.update(work=self.work, images_path=self.work + "/images", rootfs=self.work + "/rootfs",
                 overlay_rw=self.work + "/overlay_rw", overlay_work=self.work + "/overlay_work",
                 lxc=self.work + "/lxc", preinstalled_images_paths=[])
        for sub in ("rootfs", "images", "overlay_rw/system", "overlay_rw/vendor"):
            os.makedirs(os.path.join(self.work, sub))
        for name in profiles.IMAGE_FILES:
            self.write(self.work + "/images/" + name, "old " + name)
        self.home = os.path.join(self.tmp, "home")
        self.data_home = self.home + "/.local/share"
        os.makedirs(self.data_home + "/applications")
        tools.config.session_defaults["xdg_data_home"] = self.data_home

        self.args = argparse.Namespace(work=self.work, config=self.work + "/waydroid.cfg",
                                       log=self.tmp + "/log", cache={}, details_to_stdout=False,
                                       sudo_timer=False, timeout=1800, user=None, to=None, yes=True, force=False, backup=False,
                                       record=False, keep_data=False, json=False, name=None,
                                       system_channel=None, vendor_channel=None, rom_type=None)
        cfg = tools.config.load(self.args)
        cfg["waydroid"].update(images_path=self.work + "/images", system_datetime="100", vendor_datetime="100",
                               system_ota="http://x/lineage/waydroid_x86_64/VANILLA.json",
                               vendor_ota="http://x/waydroid_x86_64/MAINLINE.json")
        tools.config.save(self.args, cfg)

        passwd = pwd.struct_passwd(("alice", "x", 4321, 4321, "", self.home, "/bin/sh"))
        for target, value in (("tools.actions.profilectl.invoking_user", lambda args: passwd),
                              ("tools.helpers.drivers.setupBinderNodes",
                               lambda a: (setattr(a, "BINDER_DRIVER", "binder"),
                                          setattr(a, "VNDBINDER_DRIVER", "vndbinder"),
                                          setattr(a, "HWBINDER_DRIVER", "hwbinder"))),
                              ("tools.helpers.props.host_get", lambda a, p: ""),
                              ("tools.actions.profilectl.need_root", lambda c: None),
                              ("tools.actions.profilectl.MIN_FREE", 1024)):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        def base_props(args):       # make_base_props probes the host; keep only what matters here
            with open(args.work + "/waydroid_base.prop", "w") as f:
                f.write("waydroid.system_ota={}\n".format(args.system_ota))
        patcher = mock.patch("tools.helpers.lxc.make_base_props", base_props)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.lines = []

    def out(self, *parts):
        self.lines.append(" ".join(str(p) for p in parts))

    def text(self):
        return "\n".join(self.lines)

    def write(self, path, data):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(data)

    def read(self, path):
        with open(path) as f:
            return f.read()

    def run_command(self, subaction, **values):
        for key, value in values.items():
            setattr(self.args, key, value)
        self.args.subaction = subaction
        with redirect_stdout(io.StringIO()):
            return profilectl.profile_command(self.args, out=self.out)

    def fake_gapps(self):
        """A second profile without downloading."""
        reg = profiles.adopt(self.args)
        images = profiles.profile_dir("gapps") + "/images"
        for name in profiles.IMAGE_FILES:
            self.write(images + "/" + name, "gapps " + name)
        config = dict(reg["profiles"]["vanilla"]["config"], images_path=images,
                      system_ota="http://x/lineage/waydroid_x86_64/GAPPS.json", system_datetime="200")
        reg["profiles"]["gapps"] = {"layout": "own", "config": config,
                                    "images": profiles.reference_for(config)}
        profiles.save_registry(reg)


class Adoption(Sandbox):
    def test_existing_install_becomes_a_profile_without_moving_anything(self):
        reg = profiles.adopt(self.args)
        self.assertEqual((reg["active"], reg["profiles"]["vanilla"]["layout"]), ("vanilla", "legacy"))
        self.assertEqual(profiles.apply(), "vanilla")
        self.assertEqual(tools.config.defaults["overlay_rw"], self.work + "/overlay_rw")
        self.assertEqual(tools.config.session_defaults["waydroid_data"], self.data_home + "/waydroid/data")
        self.assertEqual(os.stat(profiles.registry_path()).st_mode & 0o777, 0o644)

    def test_list_writes_nothing(self):
        self.assertEqual(self.run_command("list"), 0)
        self.assertIn("vanilla", self.text())
        self.assertIn("Not added yet: gapps", self.text())
        self.assertFalse(os.path.exists(profiles.registry_path()))

    def test_not_initialized(self):
        shutil.rmtree(self.work + "/rootfs")
        self.assertIsNone(profiles.initial_registry(self.args))
        self.assertEqual(self.run_command("list"), 1)

    def test_damaged_registry_is_refused_not_guessed(self):
        self.write(profiles.registry_path(), '{"active": "gapps", "profiles": {}}')
        self.assertRaises(ProfileError, profiles.apply)
        self.assertEqual(self.run_command("list"), 1)


class Add(Sandbox):
    def setUp(self):
        super().setUp()
        web = os.path.join(self.tmp, "web")
        os.makedirs(web)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=web))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.web = (web, "http://127.0.0.1:{}".format(server.server_address[1]))
        self.channels = dict(system_channel=self.web[1] + "/system", vendor_channel=self.web[1] + "/vendor")
        patcher = mock.patch.dict(os.environ, {"no_proxy": "127.0.0.1", "NO_PROXY": "127.0.0.1"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_download_verify_and_leave_the_active_profile_alone(self):
        publish(self.web, "GAPPS", 500)
        self.write(self.work + "/overlay_rw/system/mine", "keep")
        before = self.read(self.args.config)
        self.assertEqual(self.run_command("add", name="gapps", **self.channels), 0, self.text())
        entry = profiles.load_registry()["profiles"]["gapps"]
        images = profiles.profile_dir("gapps") + "/images"
        self.assertEqual(entry["config"]["images_path"], images)
        self.assertEqual(entry["config"]["system_datetime"], "500")
        self.assertTrue(entry["config"]["system_ota"].endswith("/GAPPS.json"))
        self.assertEqual(self.read(images + "/system.img"), "system GAPPS 500")
        self.assertEqual(self.read(self.args.config), before)
        self.assertEqual(self.read(self.work + "/overlay_rw/system/mine"), "keep")
        self.assertEqual(self.read(self.work + "/images/system.img"), "old system.img")
        self.assertEqual(self.run_command("verify", name="gapps"), 0)

    def test_wrong_hash_adds_nothing(self):
        publish(self.web, "GAPPS", 500, bad_hash=True)
        self.assertEqual(self.run_command("add", name="gapps", **self.channels), 1)
        self.assertIn("hash doesn't match", self.text())
        self.assertEqual(list(profiles.load_registry()["profiles"]), ["vanilla"])

    def test_force_redownloads_and_a_failure_keeps_the_old_images(self):
        publish(self.web, "GAPPS", 500)
        self.run_command("add", name="gapps", **self.channels)
        self.assertEqual(self.run_command("add", name="gapps", **self.channels), 1)     # needs --force
        publish(self.web, "GAPPS", 600, bad_hash=True)
        self.assertEqual(self.run_command("add", name="gapps", force=True, **self.channels), 1)
        images = profiles.profile_dir("gapps") + "/images/system.img"
        self.assertEqual(self.read(images), "system GAPPS 500")
        publish(self.web, "GAPPS", 700)
        self.assertEqual(self.run_command("add", name="gapps", force=True, **self.channels), 0, self.text())
        self.assertEqual(self.read(images), "system GAPPS 700")

    def test_force_on_the_first_profile_keeps_its_data_location(self):
        self.fake_gapps()
        self.run_command("switch", name="gapps")
        publish(self.web, "VANILLA", 800)
        self.assertEqual(self.run_command("add", name="vanilla", force=True, **self.channels), 0, self.text())
        entry = profiles.load_registry()["profiles"]["vanilla"]
        self.assertEqual(entry["layout"], "legacy")
        self.assertEqual(entry["config"]["images_path"], profiles.profile_dir("vanilla") + "/images")
        self.assertFalse(os.path.exists(self.work + "/images"))

    def test_the_active_profile_is_updated_by_upgrade_not_add(self):
        self.assertEqual(self.run_command("add", name="vanilla", force=True), 1)
        self.assertIn("androix upgrade", self.text())


class SwitchAndVerify(Sandbox):
    def setUp(self):
        super().setUp()
        self.fake_gapps()

    def test_there_and_back(self):
        apps = self.data_home + "/applications/"
        self.write(apps + "waydroid.com.example.desktop", "x")
        self.write(apps + "other.desktop", "x")
        self.assertEqual(self.run_command("switch", name="gapps"), 0, self.text())
        cfg = tools.config.load(self.args)["waydroid"]
        self.assertEqual(cfg["images_path"], profiles.profile_dir("gapps") + "/images")
        self.assertEqual(cfg["system_datetime"], "200")
        self.assertIn("GAPPS.json", self.read(self.work + "/waydroid_base.prop"))
        self.assertEqual(tools.config.defaults["overlay_rw"], profiles.profile_dir("gapps") + "/overlay_rw")
        self.assertEqual(tools.config.session_defaults["waydroid_data"],
                         self.data_home + "/waydroid/profiles/gapps/data")
        self.assertEqual(os.listdir(apps), ["other.desktop"])
        self.assertEqual(uimode.icon_dir({"XDG_DATA_HOME": "/x"}), "/x/waydroid/profiles/gapps/data/icons")
        self.assertFalse(profiles.load_registry()["switching"])
        self.assertEqual(self.run_command("switch", name="vanilla"), 0, self.text())
        cfg = tools.config.load(self.args)["waydroid"]
        self.assertEqual((cfg["images_path"], cfg["system_datetime"]), (self.work + "/images", "100"))
        self.assertEqual(tools.config.session_defaults["waydroid_data"], self.data_home + "/waydroid/data")

    def test_refused_while_running(self):
        os.makedirs(self.work + "/lxc/waydroid")
        for state in ("RUNNING", "FROZEN"):
            with mock.patch("tools.helpers.lxc.status", return_value=state):
                self.assertEqual(self.run_command("switch", name="gapps"), 1)
        self.assertIn("androix stop", self.text())
        self.assertEqual(profiles.load_registry()["active"], "vanilla")

    def test_answering_no_changes_nothing(self):
        self.args.name, self.args.yes = "gapps", False
        self.assertEqual(profilectl.switch(self.args, out=self.out, ask=lambda q: "n"), 1)
        self.assertEqual(profiles.load_registry()["active"], "vanilla")

    def test_no_terminal_needs_yes(self):
        with mock.patch("sys.stdin.isatty", return_value=False):
            self.assertEqual(self.run_command("switch", name="gapps", yes=False), 1)
        self.assertIn("--yes", self.text())

    def test_missing_images(self):
        os.remove(profiles.profile_dir("gapps") + "/images/vendor.img")
        self.assertEqual(self.run_command("switch", name="gapps"), 1)
        self.assertEqual(profiles.load_registry()["active"], "vanilla")

    def test_failure_rolls_back(self):
        calls = []

        def fail_once(args):
            calls.append(args.system_ota)
            if len(calls) == 1:
                raise OSError("disk full")
        with mock.patch("tools.helpers.lxc.make_base_props", fail_once):
            self.assertEqual(self.run_command("switch", name="gapps"), 1)
        reg = profiles.load_registry()
        self.assertEqual((reg["active"], reg["switching"]), ("vanilla", False))
        self.assertEqual(tools.config.load(self.args)["waydroid"]["images_path"], self.work + "/images")

    def test_interrupted_switch_is_finished_at_container_start(self):
        reg = profiles.load_registry()
        reg.update(active="gapps", switching=True)
        profiles.save_registry(reg)
        session = {"xdg_data_home": self.data_home, "user_id": "4321",
                   "waydroid_data": self.data_home + "/waydroid/profiles/gapps/data"}
        profiles.before_container_start(self.args, session)
        self.assertEqual(tools.config.load(self.args)["waydroid"]["system_datetime"], "200")
        reg = profiles.load_registry()
        self.assertEqual((reg["switching"], reg["users"]), (False, {"4321": self.data_home}))

    def test_stale_session_cannot_mount_the_other_profiles_data(self):
        self.run_command("switch", name="gapps")
        stale = {"xdg_data_home": self.data_home, "user_id": "4321",
                 "waydroid_data": self.data_home + "/waydroid/data"}
        with mock.patch.object(container_manager.actions.initializer, "is_initialized", return_value=True), \
                mock.patch("tools.helpers.run.user") as host_command:
            self.assertRaises(ProfileError, container_manager.do_start,
                              argparse.Namespace(**vars(self.args)), stale)
        host_command.assert_not_called()

    def test_start_is_refused_while_a_profile_command_runs(self):
        with profiles.locked():
            self.assertRaises(ProfileError, profiles.before_container_start, self.args, {})

    def test_verify_detects_a_change_and_an_updated_build(self):
        self.run_command("switch", name="gapps")
        self.assertEqual(self.run_command("verify"), 0)
        self.write(profiles.profile_dir("gapps") + "/images/system.img", "tampered")
        self.assertEqual(self.run_command("verify"), 1)
        cfg = tools.config.load(self.args)
        cfg["waydroid"]["system_datetime"] = "201"
        tools.config.save(self.args, cfg)
        self.assertEqual(self.run_command("verify"), 2)
        profiles.refresh_active(self.args)          # what init / upgrade do
        self.assertEqual(self.run_command("verify"), 0)


class InitGuard(Sandbox):
    def guard(self, **values):
        args = argparse.Namespace(**vars(self.args))
        args.system_type, args.images_path = None, ""
        for key, value in values.items():
            setattr(args, key, value)
        profiles.guard_init(args)
        return args

    def test_other_type_over_existing_data_is_refused(self):
        with self.assertRaisesRegex(ProfileError, "androix profile add gapps"):
            self.guard(system_type="GAPPS")
        with mock.patch.object(initializer, "setup_config") as setup:
            args = argparse.Namespace(**dict(vars(self.args), system_type="GAPPS", force=True, images_path=""))
            self.assertRaises(ProfileError, initializer.init, args)
        setup.assert_not_called()

    def test_reinit_keeps_type_and_images_of_the_active_profile(self):
        self.assertEqual(self.guard().system_type, "VANILLA")
        self.fake_gapps()
        self.run_command("switch", name="gapps")
        args = self.guard()
        self.assertEqual((args.system_type, args.images_path),
                         ("GAPPS", profiles.profile_dir("gapps") + "/images"))


@unittest.skipUnless(ROOT, "ownership and overlayfs attributes need root")
class BackupRestoreRemove(Sandbox):
    def setUp(self):
        super().setUp()
        self.fake_gapps()
        self.data = self.data_home + "/waydroid/data"
        self.write(self.data + "/app/com.example/secret", "v1")
        os.chown(self.data, 1000, 1000)
        os.chown(self.data + "/app/com.example/secret", 10123, 10123)
        os.chmod(self.data + "/app/com.example/secret", 0o600)
        self.upper = self.work + "/overlay_rw/system"
        self.write(self.upper + "/changed", "system v1")
        self.whiteout = True
        try:
            os.mknod(self.upper + "/deleted", 0o600 | 0o020000, os.makedev(0, 0))     # overlayfs whiteout
        except PermissionError:     # some CI containers forbid device nodes, even as root
            self.whiteout = False
        self.xattr = True
        try:
            os.setxattr(self.data + "/app", "user.inode_cache", b"abc")
        except OSError:
            self.xattr = False

    def backup(self):
        self.assertEqual(self.run_command("backup", name=None), 0, self.text())
        root = self.home + "/AndroiX-backups"
        (only,) = os.listdir(root)
        return os.path.join(root, only)

    def test_archive_records_owners_modes_whiteouts(self):
        saved = self.backup()
        self.assertEqual(os.stat(saved).st_uid, 4321)
        self.assertEqual(os.stat(saved).st_mode & 0o777, 0o700)
        for item in os.listdir(saved):
            self.assertEqual(os.stat(os.path.join(saved, item)).st_uid, 4321)
        listing = ""
        for item in os.listdir(saved):
            if ".tar" in item:
                listing += subprocess.check_output(["tar", "--list", "--verbose", "--numeric-owner", "--file",
                                                    os.path.join(saved, item)]).decode()
        self.assertRegex(listing, r"-rw------- 10123/10123 .*\./app/com\.example/secret")
        self.assertRegex(listing, r"drwx\S+ 1000/1000 .* \./\n")
        if self.whiteout:
            self.assertRegex(listing, r"crw------- 0/0 +0, *0 .*\./system/deleted")

    def test_restore_brings_content_back_and_keeps_the_replaced_data(self):
        if not FULL_TAR and self.whiteout:
            os.remove(self.upper + "/deleted")      # the confined tar may not create device nodes
        saved = self.backup()
        self.write(self.data + "/app/com.example/secret", "v2")
        keep = profilectl.TAR_KEEP if FULL_TAR else [a for a in profilectl.TAR_KEEP if a != "--acls"]
        with mock.patch.object(profilectl, "TAR_KEEP", keep):
            self.assertEqual(self.run_command("restore", backup_dir=saved), 0, self.text())
        secret = self.data + "/app/com.example/secret"
        self.assertEqual(self.read(secret), "v1")
        parent = os.path.dirname(self.data)
        (old,) = [n for n in os.listdir(parent) if n.startswith("data.before-restore-")]
        self.assertEqual(self.read(os.path.join(parent, old, "app/com.example/secret")), "v2")

    @unittest.skipUnless(FULL_TAR, "this tar cannot restore owners / ACLs here (confined sandbox)")
    def test_restore_keeps_owners_modes_whiteouts_and_xattrs(self):
        saved = self.backup()
        self.assertEqual(self.run_command("restore", backup_dir=saved), 0, self.text())
        st = os.stat(self.data + "/app/com.example/secret")
        self.assertEqual((st.st_uid, st.st_mode & 0o777), (10123, 0o600))
        self.assertEqual(os.stat(self.data).st_uid, 1000)
        if self.whiteout:
            self.assertEqual(os.stat(self.upper + "/deleted").st_rdev, 0)
        if self.xattr:
            self.assertEqual(os.getxattr(self.data + "/app", "user.inode_cache"), b"abc")

    def test_damaged_backup_changes_nothing(self):
        saved = self.backup()
        archive = [n for n in os.listdir(saved) if n.startswith("data.")][0]
        with open(os.path.join(saved, archive), "ab") as f:
            f.write(b"x")
        self.write(self.data + "/app/com.example/secret", "v2")
        self.assertEqual(self.run_command("restore", backup_dir=saved), 1)
        self.assertEqual(self.read(self.data + "/app/com.example/secret"), "v2")

    def test_old_system_changes_are_not_put_on_newer_images(self):
        saved = self.backup()
        cfg = tools.config.load(self.args)
        cfg["waydroid"]["system_datetime"] = "101"
        tools.config.save(self.args, cfg)
        self.write(self.upper + "/changed", "system v2")
        self.assertEqual(self.run_command("restore", backup_dir=saved), 0, self.text())
        self.assertEqual(self.read(self.upper + "/changed"), "system v2")

    def test_switch_with_backup(self):
        self.assertEqual(self.run_command("switch", name="gapps", backup=True), 0, self.text())
        self.assertEqual(len(os.listdir(self.home + "/AndroiX-backups")), 1)
        self.assertEqual(self.read(self.data + "/app/com.example/secret"), "v1")

    def test_remove_inactive_profile_only(self):
        self.assertEqual(self.run_command("remove", name="vanilla"), 1)      # active
        data = self.data_home + "/waydroid/profiles/gapps/data"
        self.write(data + "/f", "x")
        self.assertEqual(self.run_command("remove", name="gapps"), 0, self.text())
        self.assertFalse(os.path.exists(data))
        self.assertFalse(os.path.exists(profiles.profile_dir("gapps")))
        self.assertTrue(os.path.exists(self.data + "/app/com.example/secret"))
        self.assertTrue(os.path.exists(self.work + "/images/system.img"))

    def test_remove_keep_data(self):
        data = self.data_home + "/waydroid/profiles/gapps/data"
        self.write(data + "/f", "x")
        self.assertEqual(self.run_command("remove", name="gapps", keep_data=True), 0, self.text())
        self.assertTrue(os.path.exists(data + "/f"))

    def test_symlinked_data_directory_is_not_followed(self):
        os.makedirs(self.data_home + "/waydroid/profiles")
        os.makedirs(self.tmp + "/elsewhere/data")
        os.symlink(self.tmp + "/elsewhere", self.data_home + "/waydroid/profiles/gapps")
        self.assertEqual(self.run_command("remove", name="gapps"), 1)
        self.assertTrue(os.path.exists(self.tmp + "/elsewhere/data"))


class Certify(Sandbox):
    def test_only_for_gapps(self):
        self.assertEqual(self.run_command("certify"), 1)

    def test_shows_id_and_address(self):
        self.fake_gapps()
        self.run_command("switch", name="gapps")
        with mock.patch("tools.actions.appctl.ensure_ready", return_value=0), \
                mock.patch("tools.actions.appctl.package_op", return_value="3871234567890123456"):
            self.assertEqual(self.run_command("certify"), 0)
        self.assertIn("3871234567890123456", self.text())
        self.assertIn("https://www.google.com/android/uncertified", self.text())

    def test_package_op_accepts_only_a_number(self):
        ok = tools.helpers.pm.package_op(None, "gsf-id", "", run=lambda a, argv: "3871234567890123456\n")
        self.assertEqual(ok, "3871234567890123456")
        for bad in ("", "Error: no such table: main"):
            with self.assertRaises(tools.helpers.pm.PmError):
                tools.helpers.pm.package_op(None, "gsf-id", "", run=lambda a, argv: bad)


if __name__ == "__main__":
    unittest.main()
