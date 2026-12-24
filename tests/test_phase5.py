# AndroiX (profile management): create, rename, OS information and removal.
import argparse
import json
import os
import shutil
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
import test_profiles
import tools.config
from tools.actions import profilectl
from tools.gui import model
from tools.helpers import profiles
from tools.helpers.arguments import arguments_profile


class ProfileManagement(test_profiles.Sandbox):
    """Uses the fake install of test_profiles without repeating its tests."""
    def folder(self, magic_at=1080, magic=b"\x53\xef"):
        path = os.path.join(self.tmp, "mine")
        os.makedirs(path, exist_ok=True)
        for name in profiles.IMAGE_FILES:
            with open(os.path.join(path, name), "wb") as f:
                f.write(b"\0" * magic_at + magic + b"\0" * 100)
        return path

    def create(self, name="mine", **values):
        values.setdefault("type", "custom")
        if "images" not in values:       # folder() rewrites the files: not for a prepared one
            values["images"] = self.folder()
        return self.run_command("add", name=name, **values)

    def test_create_custom_from_folder(self):
        self.assertEqual(self.create(), 0, self.text())
        entry = profiles.load_registry()["profiles"]["mine"]
        self.assertEqual((entry["type"], entry["dir"], entry["config"]["system_ota"]), ("custom", "mine", "None"))

    def test_bad_names_and_images_are_refused(self):
        for name in ("../x", "A b", "-x", ""):
            self.assertEqual(self.create(name), 1, name)
        self.assertEqual(self.create(images=self.folder(magic=b"no")), 1)
        self.assertEqual(self.create(images=self.folder(0, b"\x3a\xff\x26\xed")), 1)
        source = self.folder()
        os.remove(source + "/system.img")
        os.symlink("/etc/hostname", source + "/system.img")
        self.assertEqual(self.create(images=source), 1)
        self.assertEqual(list(profiles.load_registry()["profiles"]), ["vanilla"])

    def test_rename_moves_nothing_and_new_profile_gets_its_own_directory(self):
        self.create()
        self.assertEqual(self.run_command("rename", name="mine", new_name="work"), 0, self.text())
        self.assertEqual(profiles.load_registry()["profiles"]["work"]["dir"], "mine")
        self.assertEqual(self.create(), 0, self.text())
        self.assertEqual(profiles.load_registry()["profiles"]["mine"]["dir"], "mine-2")
        self.assertEqual(self.run_command("rename", name="mine", new_name="work"), 1)

    def test_renamed_active_profile_keeps_its_data_path(self):
        self.assertEqual(self.run_command("rename", name="vanilla", new_name="main"), 0, self.text())
        self.assertEqual(profiles.apply(), "main")
        self.assertEqual(tools.config.session_defaults["waydroid_data"], self.data_home + "/waydroid/data")

    def test_restore_follows_a_rename(self):
        self.write(self.data_home + "/waydroid/data/file", "1")
        reg = profiles.adopt(self.args)
        with mock.patch.object(profilectl, "chown"), mock.patch.object(profilectl, "TAR_KEEP", []):
            path = profilectl.make_backup(self.args, reg, "vanilla", self.out)
            self.run_command("rename", name="vanilla", new_name="main")
            self.write(self.data_home + "/waydroid/data/file", "2")
            with mock.patch.object(profilectl.os, "chown"):
                rc = self.run_command("restore", backup_dir=path, into=None)
        self.assertEqual(rc, 0, self.text())
        self.assertEqual(self.read(self.data_home + "/waydroid/data/file"), "1")

    def test_delete_inactive_os_keeps_data_and_reinstall(self):
        self.create()
        data = self.data_home + "/waydroid/profiles/mine/data"
        self.write(data + "/file", "x")
        images = profiles.profile_dir("mine") + "/images"
        self.assertEqual(self.run_command("os-remove", name="mine", active=False), 0, self.text())
        self.assertFalse(os.path.exists(images))
        self.assertTrue(os.path.exists(data + "/file"))
        self.assertEqual(self.run_command("switch", name="mine"), 1)
        self.assertEqual(self.create(), 0, self.text())
        self.assertNotIn("os_removed", profiles.load_registry()["profiles"]["mine"])

    def test_delete_active_os_needs_flag_and_blocks_start(self):
        self.assertEqual(self.run_command("os-remove", name="vanilla", active=False), 1)
        self.assertTrue(os.path.exists(self.work + "/images/system.img"))
        self.assertEqual(self.run_command("os-remove", name="vanilla", active=True), 0, self.text())
        self.assertFalse(os.path.exists(self.work + "/images"))
        self.assertEqual(tools.config.load(self.args)["waydroid"]["system_datetime"], "0")
        with self.assertRaisesRegex(profiles.ProfileError, "removed"):
            profiles.before_container_start(self.args, {})

    def test_cancelled_deletion_changes_nothing(self):
        profiles.adopt(self.args)
        self.args.yes, self.args.active = False, True
        self.args.name = "vanilla"
        self.assertEqual(profilectl.os_remove(self.args, out=self.out, ask=lambda q: "n"), 1)
        self.assertTrue(os.path.exists(self.work + "/images/system.img"))

    @unittest.skipUnless(shutil.which("mkfs.ext4"), "needs mkfs.ext4")
    def test_information_reads_the_image(self):
        tree = os.path.join(self.tmp, "tree")
        self.write(tree + "/system/build.prop", "ro.build.version.release=13\n")
        image = self.work + "/images/system.img"
        os.remove(image)
        subprocess.run(["mkfs.ext4", "-q", "-d", tree, image, "4M"], check=True)
        self.assertEqual(self.run_command("info", name=None, json=True), 0, self.text())
        self.assertEqual(json.loads(self.text())["android_version"], "13")
        self.assertIn("Android version: 13", model.info_text(self.text()))

    def test_command_line_and_form(self):
        parser = argparse.ArgumentParser()
        arguments_profile(parser.add_subparsers())
        ns = parser.parse_args(["profile", "os-remove", "work", "--active", "--backup", "-y"])
        self.assertTrue(ns.active and ns.backup and ns.yes)
        self.assertEqual(parser.parse_args(["profile", "add", "a", "--type", "foss"]).type, "foss")
        self.assertFalse(model.profile_form_ready("a", ["a"], "vanilla"))
        self.assertFalse(model.profile_form_ready("b", [], "custom"))
        self.assertEqual(model.profile_argv("os-remove", "a", True, True)[2:],
                         ["profile", "os-remove", "a", "-y", "--backup", "--active"])
