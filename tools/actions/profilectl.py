# AndroiX (Phase 9): `androix profile` -- add, switch, verify, back up, restore and remove image
# profiles, and the Google Play certification helper.
# SPDX-License-Identifier: GPL-3.0-or-later
import argparse
import configparser
import glob
import json
import logging
import os
import pwd
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager, suppress

import tools.config
import tools.helpers.images
import tools.helpers.lxc
import tools.helpers.mount
from tools.actions import initializer
from tools.helpers import profiles
from tools.helpers.profiles import ProfileError

OK, FAIL, UNVERIFIED = 0, 1, 2
MIN_FREE = 4 * 1024 ** 3
BACKUP_PARTS = ("data", "overlay_rw")
CERTIFY_URL = "https://www.google.com/android/uncertified"


# --------------------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------------------
def need_root(command):
    if os.geteuid() != 0:
        raise ProfileError("this needs root, run: sudo androix profile " + command)


def invoking_user(args):
    """The person whose Android data is meant: --user, else who ran sudo/pkexec."""
    try:
        if getattr(args, "user", None):
            return pwd.getpwnam(args.user)
        uid = os.environ.get("SUDO_UID") or os.environ.get("PKEXEC_UID") or str(os.getuid())
        return pwd.getpwuid(int(uid))
    except (KeyError, ValueError):
        raise ProfileError("unknown user; name one with --user")


def data_home_of(reg, user):
    return reg.get("users", {}).get(str(user.pw_uid)) or os.path.join(user.pw_dir, ".local", "share")


def all_data_homes(reg, args):
    """{uid: XDG_DATA_HOME} of everyone who has used AndroiX, plus the invoking user."""
    homes = dict(reg.get("users", {}))
    user = invoking_user(args)
    if user.pw_uid != 0 or getattr(args, "user", None):
        homes[str(user.pw_uid)] = data_home_of(reg, user)
    return homes


def data_dir(data_home, name, layout):
    """Root works inside a user's home here: refuse to follow symlinks below XDG_DATA_HOME."""
    path = data_home
    for part in profiles.data_suffix(name, layout).split("/"):
        path = os.path.join(path, part)
        if os.path.islink(path):
            raise ProfileError("{} is a symbolic link; refusing to work on it as root".format(path))
    return path


def require_stopped(args):
    if os.path.exists(tools.config.defaults["lxc"] + "/waydroid"):
        state = tools.helpers.lxc.status(args)
        if state != "STOPPED":
            raise ProfileError("AndroiX is {}; stop it first:  androix stop".format(state))
    if tools.helpers.mount.ismount(tools.config.defaults["rootfs"]):
        raise ProfileError("Android's file system is still mounted; run:  androix stop")


def confirm(args, question, ask=input):
    if getattr(args, "yes", False):
        return True
    if ask is input and not sys.stdin.isatty():
        raise ProfileError("not a terminal; add --yes to confirm")
    return ask(question + " [y/N] ").strip().lower() in ("y", "yes")


def existing_registry(args):
    reg = profiles.load_registry() or profiles.initial_registry(args)
    if reg is None:
        raise ProfileError("AndroiX is not initialized, run:  sudo androix init")
    return reg


def entry_of(reg, name):
    if name not in reg["profiles"]:
        raise ProfileError("there is no '{0}' profile; add it with:  sudo androix profile add {0}".format(name))
    return reg["profiles"][name]


def have_images(config):
    path = config.get("images_path", "")
    return all(os.path.exists(os.path.join(path, f)) for f in profiles.IMAGE_FILES)


def chown(path, user):
    os.chown(path, user.pw_uid, user.pw_gid, follow_symlinks=False)


def makedirs_owned(path, user, mode=0o700):
    """makedirs; every directory that had to be created belongs to `user`."""
    missing = []
    probe = path
    while not os.path.lexists(probe):
        missing.append(probe)
        probe = os.path.dirname(probe)
    for directory in reversed(missing):
        os.mkdir(directory, mode)
        chown(directory, user)


@contextmanager
def defaults_override(**values):
    saved = {k: tools.config.defaults[k] for k in values}
    tools.config.defaults.update(values)
    try:
        yield
    finally:
        tools.config.defaults.update(saved)


# --------------------------------------------------------------------------------------
# list
# --------------------------------------------------------------------------------------
def describe(args, reg):
    result = []
    for name, entry in sorted(reg["profiles"].items()):
        config = profiles.config_of(args) if name == reg["active"] else entry["config"]
        built = config.get("system_datetime", "0")
        result.append({
            "name": name,
            "active": name == reg["active"],
            "system_type": profiles.type_from_ota(config.get("system_ota")) or "unknown",
            "layout": entry["layout"],
            "images_path": config.get("images_path"),
            "images_present": have_images(config),
            "system_build": time.strftime("%Y-%m-%d", time.gmtime(int(built))) if built.isdigit() and int(built)
                            else None,
        })
    return result


def list_profiles(args, out=print):
    rows = describe(args, existing_registry(args))
    if getattr(args, "json", False):
        out(json.dumps(rows, indent=2))
        return OK
    for r in rows:
        out("{} {:<8} {:<8} image {:<11} {}".format(
            "*" if r["active"] else " ", r["name"], r["system_type"], r["system_build"] or "?",
            r["images_path"] if r["images_present"] else "IMAGES MISSING"))
    missing = [n for n in profiles.ADDABLE if n not in [r["name"] for r in rows]]
    if missing:
        out("Not added yet: {}  (sudo androix profile add <name>)".format(", ".join(missing)))
    return OK


# --------------------------------------------------------------------------------------
# add (download + verify + init)
# --------------------------------------------------------------------------------------
def download_images(args, name, staging_dir, layout):
    """The engine's own OTA lookup and download (sha256 checked against the channel), aimed at a
    scratch config and directory so that the active profile is not touched."""
    images = os.path.join(staging_dir, "images.new")
    shutil.rmtree(images, ignore_errors=True)
    os.makedirs(images)
    staging_cfg = os.path.join(staging_dir, "staging.cfg")

    cfg = tools.config.load(args)
    for key in profiles.CFG_KEYS:
        cfg.remove_option("waydroid", key)
    with open(staging_cfg, "w") as f:
        cfg.write(f)

    channels = tools.config.load_channels()["channels"]
    sub = argparse.Namespace(**vars(args))
    sub.config = staging_cfg
    sub.images_path = images
    sub.system_channel = getattr(args, "system_channel", None) or channels["system_channel"]
    sub.vendor_channel = getattr(args, "vendor_channel", None) or channels["vendor_channel"]
    sub.rom_type = getattr(args, "rom_type", None) or channels["rom_type"]
    sub.system_type = profiles.ADDABLE[name]
    paths = profiles.root_paths(name, layout)       # images.get() clears this overlay_rw on success
    # preinstalled images are one fixed pair, never a second profile
    with defaults_override(preinstalled_images_paths=[], **paths):
        if not initializer.setup_config(sub):
            raise ProfileError("could not work out the download channels")
        tools.helpers.images.get(sub)
    config = profiles.config_of(sub)
    os.remove(staging_cfg)
    if not have_images(config):
        raise ProfileError("the channel did not provide both system.img and vendor.img")
    return config


def add(args, out=print):
    need_root("add " + args.name)
    name = args.name
    with profiles.locked():
        reg = profiles.adopt(args)
    if reg is None:
        raise ProfileError("run the first setup before adding profiles:  sudo androix init"
                           + (" -s GAPPS" if name == "gapps" else ""))
    if name == reg["active"]:
        raise ProfileError("'{}' is the active profile; update its images with:  sudo androix upgrade".format(name))
    if name in reg["profiles"] and not args.force:
        raise ProfileError("'{}' exists already (use --force to download its images again)".format(name))

    directory = profiles.profile_dir(name)
    os.makedirs(directory, exist_ok=True)
    free = shutil.disk_usage(directory).free
    if free < MIN_FREE:
        raise ProfileError("only {:.1f} GiB free in {}; about {} GiB are needed".format(
            free / 1024 ** 3, directory, MIN_FREE // 1024 ** 3))

    old = reg["profiles"].get(name)
    # --force must keep the layout: it decides where this profile's app data is
    layout = old["layout"] if old else "own"
    out("Downloading the {} images...".format(profiles.ADDABLE[name]))
    config = download_images(args, name, directory, layout)

    with profiles.locked():
        reg = profiles.load_registry()
        if reg["active"] == name:
            raise ProfileError("'{}' became the active profile meanwhile; nothing changed".format(name))
        previous = reg["profiles"].get(name, {}).get("config", {}).get("images_path", "")
        final = os.path.join(directory, "images")
        shutil.rmtree(final, ignore_errors=True)
        os.rename(config["images_path"], final)
        config["images_path"] = final
        reg["profiles"][name] = {"layout": layout, "config": config, "images": profiles.reference_for(config)}
        profiles.save_registry(reg)
        shared = any(p["config"].get("images_path") == previous for p in reg["profiles"].values())
        if previous and not shared and inside(previous, profiles.work_dir()):
            shutil.rmtree(previous, ignore_errors=True)     # replaced by the fresh download
    for home in all_data_homes(reg, args).values() if old is None else []:
        existing = os.path.join(home, profiles.data_suffix(name, "own"))
        if os.path.isdir(existing):
            out("Note: app data from an earlier '{}' profile will be used again: {}".format(name, existing))
    out("Profile '{0}' is ready. Use it with:  sudo androix profile switch {0}".format(name))
    if name == "gapps":
        out("After its first start, register the device:  androix profile certify")
    return OK


# --------------------------------------------------------------------------------------
# switch
# --------------------------------------------------------------------------------------
def remove_desktop_entries(homes):
    """The app icons belong to the profile being left; the engine writes new ones at the next start."""
    for home in homes.values():
        for path in glob.glob(os.path.join(glob.escape(home), "applications", "waydroid.*.desktop")):
            with suppress(OSError):
                os.remove(path)


def switch(args, out=print, ask=input):
    need_root("switch " + args.name)
    name = args.name
    with profiles.locked():
        reg = profiles.adopt(args) or existing_registry(args)
        profiles.repair(args, reg)
        current = reg["active"]
        target = entry_of(reg, name)
        if name == current:
            out("'{}' is already the active profile.".format(name))
            return OK
        require_stopped(args)
        if not have_images(target["config"]):
            raise ProfileError("the images of '{}' are missing; run:  sudo androix profile add {} --force".format(
                name, name))
        out("Switching from '{}' to '{}'.".format(current, name))
        out("Each profile has its OWN apps, accounts and files. Nothing of '{0}' is deleted or copied: "
            "it is all there again when you switch back.".format(current))
        if not args.backup:
            out("For a safety copy of '{}' first, use --backup.".format(current))
        if not confirm(args, "Switch now?", ask):
            out("Nothing changed.")
            return FAIL
        if args.backup:
            out("Backup written to " + make_backup(args, reg, current, out))

        reg["profiles"][current]["config"] = profiles.config_of(args)
        reg.update(active=name, switching=True)
        profiles.save_registry(reg)
        try:
            profiles.write_active_config(args, reg)
        except Exception:
            reg["active"] = current
            profiles.save_registry(reg)     # still "switching": repair() would finish the rollback
            profiles.write_active_config(args, reg)
            reg["switching"] = False
            profiles.save_registry(reg)
            raise
        reg["switching"] = False
        profiles.save_registry(reg)
        remove_desktop_entries(all_data_homes(reg, args))
    out("Active profile: {}. Start it with:  androix start".format(name))
    return OK


# --------------------------------------------------------------------------------------
# verify
# --------------------------------------------------------------------------------------
def verify(args, out=print):
    reg = existing_registry(args)
    name = args.name or reg["active"]
    entry = entry_of(reg, name)
    config = profiles.config_of(args) if name == reg["active"] else entry["config"]
    if not have_images(config):
        out("{}: system.img or vendor.img is missing in {}".format(name, config.get("images_path")))
        return FAIL
    now = profiles.reference_for(config)
    if args.record:
        need_root("verify --record")
        with profiles.locked():
            reg = profiles.adopt(args)
            reg["profiles"][name]["images"] = now
            profiles.save_registry(reg)
        out("{}: recorded the current images as the reference.".format(name))
        return OK
    ref = entry.get("images")
    if not ref or any(ref.get(k) != now.get(k) for k in ("system_datetime", "vendor_datetime")):
        out("{}: UNVERIFIED, no checksum is recorded for this image build "
            "(record one: sudo androix profile verify {} --record)".format(name, name))
        return UNVERIFIED
    bad = [f for f in profiles.IMAGE_FILES if ref.get(f) != now[f]]
    if bad:
        out("{}: CHANGED since it was recorded: {}".format(name, ", ".join(bad)))
        return FAIL
    out("{}: OK, both images match the recorded checksums.".format(name))
    return OK


# --------------------------------------------------------------------------------------
# backup / restore
# --------------------------------------------------------------------------------------
def run_tar(arguments):
    r = subprocess.run(["tar"] + arguments, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if r.returncode != 0:
        raise ProfileError("tar failed: " + r.stdout.decode("utf-8", "replace").strip()[-500:])


# owners, modes, xattrs (overlayfs uses trusted.*) and ACLs all have to survive
TAR_KEEP = ["--numeric-owner", "--xattrs", "--xattrs-include=*", "--acls"]


def sha256_file(path):
    with open(path, "rb") as f:
        return tools.helpers.images.sha256sum(f)


def make_backup(args, reg, name, out=print):
    """Caller holds the lock and has made sure the profile is not running. Returns the directory."""
    entry = entry_of(reg, name)
    user = invoking_user(args)
    sources = {"data": data_dir(data_home_of(reg, user), name, entry["layout"]),
               "overlay_rw": profiles.root_paths(name, entry["layout"])["overlay_rw"]}
    if not os.path.isdir(sources["data"]):
        out("Note: {} has no Android data for '{}' ({})".format(user.pw_name, name, sources["data"]))
    sources = {k: v for k, v in sources.items() if os.path.isdir(v)}
    if not sources:
        raise ProfileError("there is nothing to back up for '{}' yet".format(name))

    root = os.path.abspath(getattr(args, "to", None) or os.path.join(user.pw_dir, "AndroiX-backups"))
    makedirs_owned(root, user)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    final = os.path.join(root, "androix-{}-{}".format(name, stamp))
    suffix = 1
    while os.path.lexists(final):
        suffix += 1
        final = os.path.join(root, "androix-{}-{}-{}".format(name, stamp, suffix))
    partial = final + ".partial"
    os.mkdir(partial, 0o700)
    compress, ext = ("--zstd", "tar.zst") if shutil.which("zstd") else ("--gzip", "tar.gz")
    config = profiles.config_of(args) if name == reg["active"] else entry["config"]
    manifest = {"format": 1, "profile": name, "created": stamp, "uid": user.pw_uid,
                "system_type": profiles.type_from_ota(config.get("system_ota")),
                "system_datetime": config.get("system_datetime"), "files": {}}
    try:
        for part, source in sources.items():
            out("  saving {} ({})".format(part, source))
            filename = "{}.{}".format(part, ext)
            path = os.path.join(partial, filename)
            run_tar(["--create", "--file", path, compress, "--sparse"] + TAR_KEEP + ["-C", source, "."])
            os.chmod(path, 0o600)
            manifest["files"][part] = {"name": filename, "sha256": sha256_file(path)}
        with open(os.path.join(partial, "manifest.json"), "w") as f:
            json.dump(manifest, f, indent=2)
        for item in os.listdir(partial):
            chown(os.path.join(partial, item), user)
        chown(partial, user)
        os.rename(partial, final)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    return final


def backup(args, out=print):
    need_root("backup")
    with profiles.locked():
        reg = profiles.adopt(args) or existing_registry(args)
        name = args.name or reg["active"]
        entry_of(reg, name)
        if name == reg["active"]:
            require_stopped(args)
        path = make_backup(args, reg, name, out)
    out("Backup written to " + path)
    out("It contains your app data, including logins. Keep it private.")
    return OK


def read_manifest(directory):
    try:
        with open(os.path.join(directory, "manifest.json")) as f:
            m = json.load(f)
        assert m["format"] == 1 and m["profile"] in profiles.NAMES and m["files"]
        for part, info in m["files"].items():
            assert part in BACKUP_PARTS and os.path.basename(info["name"]) == info["name"] and info["sha256"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError, AssertionError):
        raise ProfileError("{} is not an AndroiX backup directory".format(directory))
    return m


def restore(args, out=print, ask=input):
    need_root("restore <backup directory>")
    source = os.path.abspath(args.backup_dir)
    manifest = read_manifest(source)
    name = manifest["profile"]
    user = invoking_user(args)
    with profiles.locked():
        reg = profiles.adopt(args) or existing_registry(args)
        entry = entry_of(reg, name)
        if name == reg["active"]:
            require_stopped(args)
        config = profiles.config_of(args) if name == reg["active"] else entry["config"]
        current_type = profiles.type_from_ota(config.get("system_ota"))
        if manifest.get("system_type") != current_type:
            raise ProfileError("the backup is from {} images, the '{}' profile now has {}".format(
                manifest.get("system_type"), name, current_type))
        for info in manifest["files"].values():
            path = os.path.join(source, info["name"])
            if not os.path.isfile(path) or sha256_file(path) != info["sha256"]:
                raise ProfileError("{} is missing or damaged; nothing was changed".format(path))

        targets = {"data": data_dir(data_home_of(reg, user), name, entry["layout"]),
                   "overlay_rw": profiles.root_paths(name, entry["layout"])["overlay_rw"]}
        parts = dict(manifest["files"])
        if "overlay_rw" in parts and manifest.get("system_datetime") != config.get("system_datetime"):
            del parts["overlay_rw"]
            out("The images were updated after this backup: system changes (overlay_rw) are NOT restored.")
        if not parts:
            raise ProfileError("nothing in this backup can be restored onto the current images")
        out("Restoring '{}' for {}: {}".format(name, user.pw_name, ", ".join(sorted(parts))))
        out("What is there now is kept, renamed to *.before-restore-<time>.")
        if not confirm(args, "Restore?", ask):
            out("Nothing changed.")
            return FAIL

        staged = {}
        try:
            for part, info in parts.items():
                target = targets[part]
                if part == "data":
                    makedirs_owned(os.path.dirname(target), user, 0o755)
                else:
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                new = target + ".restore-new"
                shutil.rmtree(new, ignore_errors=True)
                os.mkdir(new, 0o700)
                staged[part] = new
                run_tar(["--extract", "--file", os.path.join(source, info["name"]), "--same-owner",
                         "--same-permissions"] + TAR_KEEP + ["-C", new])
        except BaseException:
            for new in staged.values():
                shutil.rmtree(new, ignore_errors=True)
            raise
        stamp = time.strftime("%Y%m%d-%H%M%S")
        for part, new in staged.items():
            target = targets[part]
            if os.path.lexists(target):
                old = "{}.before-restore-{}".format(target, stamp)
                os.rename(target, old)
                out("  previous {} kept at {}".format(part, old))
            os.rename(new, target)
    out("Restored. Start with:  androix start")
    return OK


# --------------------------------------------------------------------------------------
# remove
# --------------------------------------------------------------------------------------
def inside(path, parent):
    return os.path.realpath(path).startswith(os.path.realpath(parent) + os.sep)


def remove(args, out=print, ask=input):
    need_root("remove " + args.name)
    name = args.name
    with profiles.locked():
        reg = profiles.adopt(args) or existing_registry(args)
        entry = entry_of(reg, name)
        if name == reg["active"]:
            raise ProfileError("'{}' is active; switch to another profile first".format(name))
        layout = entry["layout"]
        doomed = list(profiles.root_paths(name, layout).values())
        images = entry["config"].get("images_path", "")
        shared = any(p["config"].get("images_path") == images for n, p in reg["profiles"].items() if n != name)
        if images and not shared and inside(images, profiles.work_dir()):
            doomed.append(images)       # never preinstalled or user-supplied images elsewhere
        if not args.keep_data:
            doomed += [data_dir(home, name, layout) for home in all_data_homes(reg, args).values()]
        doomed = [p for p in doomed if os.path.isdir(p) and not os.path.islink(p)]
        out("Removing the '{}' profile deletes:".format(name))
        for path in doomed:
            out("  " + path)
        if not args.keep_data:
            out("This includes all its apps, accounts and files. It cannot be undone "
                "(sudo androix profile backup {} makes a copy).".format(name))
        if not confirm(args, "Delete?", ask):
            out("Nothing changed.")
            return FAIL
        del reg["profiles"][name]
        profiles.save_registry(reg)
        for path in doomed:
            shutil.rmtree(path)
        if layout == "own":
            shutil.rmtree(profiles.profile_dir(name), ignore_errors=True)
    out("Removed.")
    return OK


# --------------------------------------------------------------------------------------
# certify (Google Play)
# --------------------------------------------------------------------------------------
def certify(args, out=print):
    from tools.actions import appctl
    reg = existing_registry(args)
    current = profiles.type_from_ota(tools.config.load(args)["waydroid"].get("system_ota"))
    if current != "GAPPS":
        out("Certification is only for Google Services images; the active profile is '{}'.".format(reg["active"]))
        return FAIL
    rc = appctl.ensure_ready(args, out, autostart=False)
    if rc != 0:
        return rc
    try:
        android_id = appctl.package_op("gsf-id")
    except (appctl.Unavailable, appctl.OpError) as e:
        out("Could not read the Google Services Framework ID: {}".format(e))
        out("Let Android finish booting, wait a minute (Play services creates the ID) and try again.")
        return FAIL
    out("Google Services Framework Android ID:  {}".format(android_id))
    out("")
    out("1. Open {} and sign in with the Google account you will use in Android.".format(CERTIFY_URL))
    out("2. Enter the ID above and press Register.")
    out("3. Wait some minutes, then run:  androix restart")
    out("Google decides whether and when the registration takes effect; AndroiX cannot do this step for you.")
    return OK


COMMANDS = {"list": list_profiles, "add": add, "switch": switch, "verify": verify, "backup": backup,
            "restore": restore, "remove": remove, "certify": certify}


def profile_command(args, out=print):
    command = COMMANDS[getattr(args, "subaction", None) or "list"]
    try:
        return command(args, out=out)
    except (ProfileError, PermissionError, ValueError, OSError, configparser.Error) as e:
        out("Error: {}".format(e))
        return FAIL
