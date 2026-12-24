# AndroiX (Phase 9, profile management Phase 5): `androix profile` -- add, switch, rename, inspect,
# verify, back up, restore and remove image profiles and their Android OS, and the Google Play certification helper.
# SPDX-License-Identifier: GPL-3.0-or-later
import argparse
import configparser
import glob
import json
import logging
import os
import pwd
import shutil
import stat
import subprocess
import sys
import time
import uuid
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
        installed = have_images(config) and not entry.get("os_removed")
        result.append({
            "name": name,
            "type": profiles.type_of(entry, config),
            "active": name == reg["active"],
            "system_type": profiles.type_from_ota(config.get("system_ota")) or "unknown",
            "layout": entry["layout"],
            "images_path": config.get("images_path"),
            "images_present": installed,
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
    types = [r["type"] for r in rows] + [r["name"] for r in rows]
    missing = [n for n in ("vanilla", "gapps") if n not in types]
    if missing:
        out("Not added yet: {}  (sudo androix profile add <name>)".format(", ".join(missing)))
    return OK


# --------------------------------------------------------------------------------------
# add (download + verify + init)
# --------------------------------------------------------------------------------------
def download_images(args, ptype, key, staging_dir, layout):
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
    sub.system_type = profiles.TYPES[ptype] or "VANILLA"     # custom channels publish VANILLA.json
    paths = profiles.root_paths(key, layout)       # images.get() clears this overlay_rw on success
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


def filesystem_of(f):
    """"ext4", "erofs", "sparse" or None, from the superblock of an open image."""
    head = f.read(1082)
    f.seek(0)
    if head[:4] == b"\x3a\xff\x26\xed":
        return "sparse"
    if head[1080:1082] == b"\x53\xef":
        return "ext4"
    if head[1024:1028] == b"\xe2\xe1\xf5\xe0":
        return "erofs"
    return None


def open_image(path):
    """Root reads a user's folder here: only real files, never links or pipes."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as e:
        raise ProfileError("cannot open {}: {}".format(path, e.strerror))
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ProfileError("{} is not a regular file".format(path))
    return os.fdopen(fd, "rb")


def import_images(args, source, staging_dir, out):
    """Copy the user's own system.img and vendor.img into the profile."""
    paths = [os.path.join(os.path.abspath(source), f) for f in profiles.IMAGE_FILES]
    built = []
    needed = 0
    for path in paths:
        with open_image(path) as f:
            kind = filesystem_of(f)
            if kind == "sparse":
                raise ProfileError("{} is an Android sparse image; convert it first with simg2img".format(path))
            if kind is None:
                raise ProfileError("{} is not an ext4 or erofs file system image".format(path))
            info = os.fstat(f.fileno())
            needed += info.st_size
            built.append(str(int(info.st_mtime)))
    if shutil.disk_usage(staging_dir).free < needed:
        raise ProfileError("not enough free space: {:.1f} GiB are needed".format(needed / 1024 ** 3))
    images = os.path.join(staging_dir, "images.new")
    shutil.rmtree(images, ignore_errors=True)
    os.makedirs(images)
    os.chmod(images, 0o755)
    for path in paths:
        out("  copying " + path)
        target = os.path.join(images, os.path.basename(path))
        with open_image(path) as src, open(target, "xb") as dst:
            shutil.copyfileobj(src, dst, 1024 * 1024)
        os.chmod(target, 0o644)
    vendor_type = tools.config.load(args)["waydroid"].get("vendor_type", "MAINLINE")
    return {"images_path": images, "system_ota": "None", "vendor_ota": "None",
            "system_datetime": built[0], "vendor_datetime": built[1], "vendor_type": vendor_type}


def add(args, out=print):
    need_root("add " + args.name)
    name = args.name
    if not profiles.valid_name(name):
        raise ProfileError("'{}' is not a valid profile name (a-z, 0-9, - and _, at most 32)".format(name))
    with profiles.locked():
        reg = profiles.adopt(args)
    if reg is None:
        raise ProfileError("run the first setup before adding profiles:  sudo androix init"
                           + (" -s GAPPS" if name == "gapps" else ""))
    old = reg["profiles"].get(name)
    removed = bool(old and old.get("os_removed"))
    if name == reg["active"] and not removed:
        raise ProfileError("'{}' is the active profile; update its images with:  sudo androix upgrade".format(name))
    if old and not removed and not args.force:
        raise ProfileError("'{}' exists already (use --force to download its images again)".format(name))
    if name == reg["active"]:
        require_stopped(args)

    wanted = getattr(args, "type", None)
    if old:
        config = profiles.config_of(args) if name == reg["active"] else old["config"]
        ptype = profiles.type_of(old, config)
        if wanted and wanted != ptype:
            raise ProfileError("'{}' is a {} profile and its app data belongs to that; the type cannot be "
                               "changed".format(name, ptype))
    else:
        ptype = wanted or (name if name in ("vanilla", "gapps", "foss") else None)
    if ptype not in profiles.TYPES:
        raise ProfileError("choose the profile type with --type vanilla, gapps, foss or custom")
    source = getattr(args, "images", None)
    if source and ptype != "custom":
        raise ProfileError("--images is only for --type custom")
    channels = (getattr(args, "system_channel", None), getattr(args, "vendor_channel", None))
    if ptype == "custom" and not source:
        # reinstalling a channel based custom profile: the channel URLs are still on record
        if not all(channels) and old and old["config"].get("system_ota", "None") != "None":
            raise ProfileError("give the channels again with -c and -v, or a folder with --images")
        if not all(channels):
            raise ProfileError("a custom profile needs --images DIR, or both -c and -v channel URLs")

    # --force must keep the layout and directory: they decide where this profile's app data is
    layout = old["layout"] if old else "own"
    key = profiles.key_of(name, old) if old else profiles.new_key(reg, name)
    directory = profiles.profile_dir(key)
    os.makedirs(directory, exist_ok=True)
    if source:
        config = import_images(args, source, directory, out)
    else:
        free = shutil.disk_usage(directory).free
        if free < MIN_FREE:
            raise ProfileError("only {:.1f} GiB free in {}; about {} GiB are needed".format(
                free / 1024 ** 3, directory, MIN_FREE // 1024 ** 3))
        out("Downloading the {} images...".format(ptype.upper()))
        config = download_images(args, ptype, key, directory, layout)

    with profiles.locked():
        reg = profiles.load_registry()
        current = reg["profiles"].get(name)
        if ((current is None) != (old is None) or (current and profiles.key_of(name, current) != key)
                or (current is None and profiles.new_key(reg, name) != key)):
            raise ProfileError("the profiles were changed meanwhile; nothing changed, try again")
        if reg["active"] == name:
            if not (current and current.get("os_removed")):
                raise ProfileError("'{}' became the active profile meanwhile; nothing changed".format(name))
            require_stopped(args)
        previous = (current or {}).get("config", {}).get("images_path", "")
        final = os.path.join(directory, "images")
        shutil.rmtree(final, ignore_errors=True)
        os.rename(config["images_path"], final)
        config["images_path"] = final
        entry = {"layout": layout, "dir": key, "type": ptype, "config": config,
                 "id": (current or {}).get("id") or uuid.uuid4().hex,
                 "images": profiles.reference_for(config)}
        reg["profiles"][name] = entry
        if reg["active"] == name:
            reg["switching"] = True         # an interruption here is finished by repair()
            profiles.save_registry(reg)
            profiles.write_active_config(args, reg)
            reg["switching"] = False
        profiles.save_registry(reg)
        shared = any(p["config"].get("images_path") == previous for p in reg["profiles"].values())
        if previous and not shared and inside(previous, profiles.work_dir()):
            shutil.rmtree(previous, ignore_errors=True)     # replaced by the fresh download
    for home in all_data_homes(reg, args).values() if old is None else []:
        existing = os.path.join(home, profiles.data_suffix(key, "own"))
        if os.path.isdir(existing):
            out("Note: app data from an earlier '{}' profile will be used again: {}".format(key, existing))
    if reg["active"] == name:
        out("The Android OS of '{}' is installed again. Start it with:  androix start".format(name))
    else:
        out("Profile '{0}' is ready. Use it with:  sudo androix profile switch {0}".format(name))
    if ptype == "gapps":
        out("After its first start, register the device:  androix profile certify")
    return OK


# --------------------------------------------------------------------------------------
# rename, information
# --------------------------------------------------------------------------------------
def rename(args, out=print):
    need_root("rename {} {}".format(args.name, args.new_name))
    name, new = args.name, args.new_name
    if not profiles.valid_name(new):
        raise ProfileError("'{}' is not a valid profile name (a-z, 0-9, - and _, at most 32)".format(new))
    with profiles.locked():
        reg = profiles.adopt(args) or existing_registry(args)
        profiles.repair(args, reg)
        entry = entry_of(reg, name)
        if new in reg["profiles"]:
            raise ProfileError("there is already a '{}' profile".format(new))
        entry["dir"] = profiles.key_of(name, entry)     # data stays where it is
        reg["profiles"][new] = reg["profiles"].pop(name)
        if reg["active"] == name:
            reg["active"] = new
        profiles.save_registry(reg)
    out("Renamed '{}' to '{}'.".format(name, new))
    return OK


def build_properties(image):
    """build.prop read straight from an ext4 image (no mount, no root); {} when that is not possible."""
    debugfs = shutil.which("debugfs") or "/usr/sbin/debugfs"
    for path in ("/system/build.prop", "/build.prop"):
        try:
            r = subprocess.run([debugfs, "-R", "cat " + path, image], stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            return {}
        lines = r.stdout.decode("utf-8", "replace").splitlines()
        found = dict(line.split("=", 1) for line in lines if "=" in line and not line.startswith("#"))
        if found:
            return found
    return {}


def os_info(args, reg, name):
    entry = entry_of(reg, name)
    config = profiles.config_of(args) if name == reg["active"] else entry["config"]
    images = config.get("images_path", "")
    installed = have_images(config) and not entry.get("os_removed")
    result = {"name": name, "active": name == reg["active"], "type": profiles.type_of(entry, config),
              "installed": installed, "images_path": images, "channel": config.get("system_ota"),
              "vendor_type": config.get("vendor_type")}
    if installed:
        props = build_properties(os.path.join(images, "system.img"))
        built = config.get("system_datetime", "0")
        result.update(
            android_version=props.get("ro.build.version.release"),
            security_patch=props.get("ro.build.version.security_patch"),
            lineage_version=props.get("ro.lineage.version"),
            build_date=time.strftime("%Y-%m-%d", time.gmtime(int(built)))
            if built.isdigit() and int(built) else None,
            images_bytes=sum(os.path.getsize(os.path.join(images, f)) for f in profiles.IMAGE_FILES))
    return result


def info(args, out=print):
    reg = existing_registry(args)
    result = os_info(args, reg, args.name or reg["active"])
    if getattr(args, "json", False):
        out(json.dumps(result, indent=2))
        return OK
    for key, value in result.items():
        if key == "images_bytes":
            key, value = "images_size", "{:.2f} GiB".format(value / 1024 ** 3)
        out("{:<16} {}".format(key.replace("_", " "), "unknown" if value is None else value))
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
        if target.get("os_removed"):
            raise ProfileError("the Android OS of '{0}' was removed; run:  sudo androix profile add {0}".format(name))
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
    key = profiles.key_of(name, entry)
    sources = {"data": data_dir(data_home_of(reg, user), key, entry["layout"]),
               "overlay_rw": profiles.root_paths(key, entry["layout"])["overlay_rw"]}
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
    if not entry.get("id"):
        entry["id"] = uuid.uuid4().hex          # lets restore find the profile after a rename
        profiles.save_registry(reg)
    manifest = {"format": 1, "profile": name, "profile_id": entry["id"], "created": stamp, "uid": user.pw_uid,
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
        assert m["format"] == 1 and profiles.valid_name(m["profile"]) and m["files"]
        for part, info in m["files"].items():
            assert part in BACKUP_PARTS and os.path.basename(info["name"]) == info["name"] and info["sha256"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError, AssertionError):
        raise ProfileError("{} is not an AndroiX backup directory".format(directory))
    return m


def restore(args, out=print, ask=input):
    need_root("restore <backup directory>")
    source = os.path.abspath(args.backup_dir)
    manifest = read_manifest(source)
    into = getattr(args, "into", None)
    name = into or manifest["profile"]
    user = invoking_user(args)
    with profiles.locked():
        reg = profiles.adopt(args) or existing_registry(args)
        renamed = [n for n, e in reg["profiles"].items()
                   if manifest.get("profile_id") and e.get("id") == manifest["profile_id"]]
        name = renamed[0] if renamed and not into else name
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

        key = profiles.key_of(name, entry)
        targets = {"data": data_dir(data_home_of(reg, user), key, entry["layout"]),
                   "overlay_rw": profiles.root_paths(key, entry["layout"])["overlay_rw"]}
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


def mounted_below(path):
    path = os.path.realpath(path)
    try:
        with open("/proc/self/mountinfo") as f:
            points = [line.split()[4] for line in f]
    except OSError:
        return False
    return any(p == path or p.startswith(path + os.sep) for p in points)


def refuse_mounted(paths):
    for path in paths:
        if mounted_below(path):
            raise ProfileError("something is mounted at {}; run:  androix stop".format(path))


def safety_backup(args, reg, name, out):
    entry = entry_of(reg, name)
    key = profiles.key_of(name, entry)
    user = invoking_user(args)
    if any(os.path.isdir(p) for p in (data_dir(data_home_of(reg, user), key, entry["layout"]),
                                      profiles.root_paths(key, entry["layout"])["overlay_rw"])):
        out("Backup written to " + make_backup(args, reg, name, out))
    else:
        out("Nothing to back up for '{}' yet.".format(name))


def os_remove(args, out=print, ask=input):
    """Delete a profile's images and system changes; the profile and its app data stay."""
    need_root("os-remove " + args.name)
    name = args.name
    with profiles.locked():
        reg = profiles.adopt(args) or existing_registry(args)
        profiles.repair(args, reg)
        entry = entry_of(reg, name)
        active = name == reg["active"]
        if entry.get("os_removed"):
            out("The Android OS of '{}' is removed already.".format(name))
            return OK
        config = profiles.config_of(args) if active else entry["config"]
        images = config.get("images_path", "")
        if not images or not inside(images, profiles.work_dir()):
            raise ProfileError("the images in '{}' are provided by the system or by you; AndroiX does not "
                               "delete them".format(images))
        if any(p["config"].get("images_path") == images for n, p in reg["profiles"].items() if n != name):
            raise ProfileError("another profile uses the same images")
        if active:
            if not getattr(args, "active", False):
                raise ProfileError("'{}' is active; add --active to really delete the OS in use".format(name))
            require_stopped(args)
        doomed = [images] + list(profiles.root_paths(profiles.key_of(name, entry), entry["layout"]).values())
        doomed = [p for p in doomed if os.path.isdir(p) and not os.path.islink(p)]
        refuse_mounted(doomed)
        out("Deleting the Android OS of '{}' removes:".format(name))
        for path in doomed:
            out("  " + path)
        out("Apps' data and your files are kept. Changes made to the system itself are lost.")
        if active:
            out("This is the ACTIVE profile: AndroiX will not start until you reinstall it or switch.")
        if not confirm(args, "Delete the Android OS?", ask):
            out("Nothing changed.")
            return FAIL
        if args.backup:
            safety_backup(args, reg, name, out)
        # record first: an interrupted deletion then still reads as "removed"
        entry["type"] = profiles.type_of(entry, config)
        entry["config"] = dict(config, system_datetime="0", vendor_datetime="0")   # download again next time
        entry["os_removed"] = True
        entry.pop("images", None)
        if active:
            cfg = tools.config.load(args)
            cfg["waydroid"]["system_datetime"] = cfg["waydroid"]["vendor_datetime"] = "0"
            tools.config.save(args, cfg)
        profiles.save_registry(reg)
        for path in doomed:
            shutil.rmtree(path)
    out("Removed. Reinstall with:  sudo androix profile add {}".format(name))
    return OK


def remove(args, out=print, ask=input):
    need_root("remove " + args.name)
    name = args.name
    with profiles.locked():
        reg = profiles.adopt(args) or existing_registry(args)
        entry = entry_of(reg, name)
        if name == reg["active"]:
            raise ProfileError("'{}' is active; switch to another profile first".format(name))
        layout = entry["layout"]
        key = profiles.key_of(name, entry)
        doomed = list(profiles.root_paths(key, layout).values())
        images = entry["config"].get("images_path", "")
        shared = any(p["config"].get("images_path") == images for n, p in reg["profiles"].items() if n != name)
        if images and not shared and inside(images, profiles.work_dir()):
            doomed.append(images)       # never preinstalled or user-supplied images elsewhere
        if not args.keep_data:
            doomed += [data_dir(home, key, layout) for home in all_data_homes(reg, args).values()]
        doomed = [p for p in doomed if os.path.isdir(p) and not os.path.islink(p)]
        refuse_mounted(doomed)
        out("Removing the '{}' profile deletes:".format(name))
        for path in doomed:
            out("  " + path)
        if not args.keep_data:
            out("This includes all its apps, accounts and files. It cannot be undone "
                "(sudo androix profile backup {} makes a copy).".format(name))
        if not confirm(args, "Delete?", ask):
            out("Nothing changed.")
            return FAIL
        if getattr(args, "backup", False):
            safety_backup(args, reg, name, out)
        del reg["profiles"][name]
        profiles.save_registry(reg)
        for path in doomed:
            shutil.rmtree(path)
        if layout == "own":
            shutil.rmtree(profiles.profile_dir(key), ignore_errors=True)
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
            "restore": restore, "remove": remove, "certify": certify, "rename": rename, "info": info,
            "os-remove": os_remove}


def profile_command(args, out=print):
    command = COMMANDS[getattr(args, "subaction", None) or "list"]
    try:
        return command(args, out=out)
    except (ProfileError, PermissionError, ValueError, OSError, configparser.Error) as e:
        out("Error: {}".format(e))
        return FAIL
