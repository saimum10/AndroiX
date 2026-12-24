# AndroiX (Phase 9): image profiles (Vanilla / GApps) -- state and path resolution.
# SPDX-License-Identifier: GPL-3.0-or-later
#
# A profile = its own images + its own overlay_rw (system changes) + its own Android user data.
# Switching never moves or deletes anything: it only changes which directories the unchanged engine
# is pointed at.
#
#   <work>/androix-profiles.json       the registry (root writes, everyone reads)
#   "legacy" layout (the install that existed before profiles): the engine's original paths
#       <work>/images  <work>/overlay_rw  <work>/overlay_work  ~/.local/share/waydroid/data
#   "own" layout (added with `androix profile add`):
#       <work>/profiles/<name>/{images,overlay_rw,overlay_work}
#       ~/.local/share/waydroid/profiles/<name>/data
import fcntl
import json
import logging
import os
import re
from contextlib import contextmanager, suppress

import tools.config
import tools.helpers.images
import tools.helpers.lxc

# Profile type -> the engine's system type ("custom": the user's own images or channels)
TYPES = {"vanilla": "VANILLA", "gapps": "GAPPS", "foss": "FOSS", "custom": None}
SYSTEM_TYPES = {"VANILLA": "vanilla", "GAPPS": "gapps", "FOSS": "foss"}
NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")     # also a safe directory name
# waydroid.cfg keys that belong to a profile
CFG_KEYS = ("images_path", "system_ota", "vendor_ota", "system_datetime", "vendor_datetime", "vendor_type")
IMAGE_FILES = ("system.img", "vendor.img")


class ProfileError(RuntimeError):
    pass


def work_dir():
    return tools.config.defaults["work"]


def registry_path():
    return os.path.join(work_dir(), "androix-profiles.json")


def profile_dir(key):
    return os.path.join(work_dir(), "profiles", key)


def valid_name(name):
    return isinstance(name, str) and NAME_RE.fullmatch(name) is not None


def key_of(name, entry):
    """The directory key of a profile. It never changes, so renaming moves no data."""
    return entry.get("dir") or name


def new_key(reg, name):
    """A directory key that no registered profile uses (a renamed profile keeps its old one)."""
    used = {key_of(n, e) for n, e in reg["profiles"].items()}
    key, number = name, 1
    while key in used:
        number += 1
        key = "{}-{}".format(name, number)
    return key


def type_of(entry, config):
    return entry.get("type") or SYSTEM_TYPES.get(type_from_ota(config.get("system_ota")), "custom")


def type_from_ota(url):
    """.../waydroid_x86_64/GAPPS.json -> "GAPPS"; None for preinstalled or unknown channels."""
    base = os.path.basename(str(url or "")).upper()
    if base.endswith(".JSON") and base[:-5] in SYSTEM_TYPES:
        return base[:-5]
    return None


def root_paths(name, layout):
    base = work_dir() if layout == "legacy" else profile_dir(name)
    return {"overlay_rw": os.path.join(base, "overlay_rw"),
            "overlay_work": os.path.join(base, "overlay_work")}


def data_suffix(name, layout):
    """Android user data, relative to XDG_DATA_HOME."""
    if layout == "legacy":
        return "waydroid/data"
    return "waydroid/profiles/{}/data".format(name)


# --------------------------------------------------------------------------------------
# registry
# --------------------------------------------------------------------------------------
def load_registry():
    """The registry, or None when profiles were never used. A damaged file is an error: guessing
    could mount one profile's data under the other profile's images."""
    try:
        with open(registry_path()) as f:
            reg = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise ProfileError("cannot read {}: {}".format(registry_path(), e))
    profiles = reg.get("profiles") if isinstance(reg, dict) else None
    ok = isinstance(profiles, dict) and reg.get("active") in profiles and all(
        valid_name(name) and isinstance(p, dict) and valid_name(p.get("dir") or name) and p.get("layout") in ("legacy", "own")
        and isinstance(p.get("config"), dict) for name, p in profiles.items())
    if not ok:
        raise ProfileError("{} is damaged (unexpected content)".format(registry_path()))
    return reg


def save_registry(reg):
    path = registry_path()
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(reg, f, indent=2, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o644)        # the user's session reads it
    os.replace(tmp, path)


@contextmanager
def locked(wait=True):
    """One writer at a time: profile commands and the container start."""
    fd = os.open(os.path.join(work_dir(), "androix-profiles.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            raise ProfileError("a profile operation (switch, backup, restore or remove) is in progress")
        yield
    finally:
        os.close(fd)


def config_of(args):
    cfg = tools.config.load(args)
    return {k: cfg["waydroid"][k] for k in CFG_KEYS if k in cfg["waydroid"]}


def initial_registry(args):
    """A registry describing the existing (pre-profile) install; None when not initialized."""
    if not (os.path.isfile(args.config) and os.path.isdir(tools.config.defaults["rootfs"])):
        return None
    config = config_of(args)
    config.setdefault("images_path", tools.config.defaults["images_path"])
    name = SYSTEM_TYPES.get(type_from_ota(config.get("system_ota")), "custom")
    return {"version": 1, "active": name, "switching": False, "users": {},
            "profiles": {name: {"layout": "legacy", "config": config}}}


def adopt(args):
    """Load the registry, creating it from the existing install on first use (root)."""
    reg = load_registry()
    if reg is None:
        reg = initial_registry(args)
        if reg is not None:
            save_registry(reg)
    return reg


# --------------------------------------------------------------------------------------
# pointing the engine at the active profile
# --------------------------------------------------------------------------------------
def use_paths(name, layout):
    tools.config.defaults.update(root_paths(name, layout))
    session = tools.config.session_defaults
    session["waydroid_data"] = os.path.join(session["xdg_data_home"], data_suffix(name, layout))


def active_data_suffix():
    """For readers that only need to look into the active profile's data (window icons)."""
    try:
        reg = load_registry()
    except ProfileError:
        reg = None
    if reg is None:
        return data_suffix("", "legacy")
    entry = reg["profiles"][reg["active"]]
    return data_suffix(key_of(reg["active"], entry), entry["layout"])


def apply():
    """Point the engine at the active profile; returns its name (None: profiles never used)."""
    reg = load_registry()
    if reg is None:
        return None
    name = reg["active"]
    entry = reg["profiles"][name]
    use_paths(key_of(name, entry), entry["layout"])
    return name


def make_overlay_dirs():
    for part in ("system", "vendor"):
        os.makedirs(os.path.join(tools.config.defaults["overlay_rw"], part), exist_ok=True)


def write_active_config(args, reg):
    """Copy the active profile's keys into waydroid.cfg and regenerate waydroid_base.prop."""
    entry = reg["profiles"][reg["active"]]
    cfg = tools.config.load(args)
    for key in CFG_KEYS:
        if key in entry["config"]:
            cfg["waydroid"][key] = entry["config"][key]
        else:
            cfg.remove_option("waydroid", key)
    tools.config.save(args, cfg)
    use_paths(key_of(reg["active"], entry), entry["layout"])
    make_overlay_dirs()
    for key in ("arch", "vendor_type", "images_path", "system_ota", "vendor_ota"):
        setattr(args, key, cfg["waydroid"].get(key, "None"))
    tools.helpers.lxc.make_base_props(args)


def repair(args, reg):
    """Finish a switch that was interrupted (power cut, kill) between its writes."""
    if reg and reg.get("switching"):
        logging.warning("Finishing an interrupted switch to the '%s' profile", reg["active"])
        write_active_config(args, reg)
        reg["switching"] = False
        save_registry(reg)


def before_container_start(args, session):
    """Root service: use the active profile and refuse a session prepared for another one."""
    with locked(wait=False):
        reg = load_registry()
        if reg is None:
            return
        repair(args, reg)
        name = apply()
        entry = reg["profiles"][name]
        if entry.get("os_removed"):
            raise ProfileError("the Android OS of the '{0}' profile was removed; reinstall it (sudo androix "
                               "profile add {0}) or switch to another profile".format(name))
        data_home = str(session.get("xdg_data_home", ""))
        expected = os.path.join(data_home, data_suffix(key_of(name, entry), entry["layout"]))
        if str(session.get("waydroid_data", "")) != expected:
            raise ProfileError("this session was prepared for another profile; "
                               "run 'androix stop' and 'androix start' again")
        make_overlay_dirs()
        uid = str(session.get("user_id", ""))
        if uid.isdigit() and reg.setdefault("users", {}).get(uid) != data_home:
            reg["users"][uid] = data_home       # backup/remove need to find a custom XDG_DATA_HOME
            save_registry(reg)


# --------------------------------------------------------------------------------------
# keeping the registry in step with `init` and `upgrade`
# --------------------------------------------------------------------------------------
def image_hashes(images_path):
    result = {}
    for name in IMAGE_FILES:
        with open(os.path.join(images_path, name), "rb") as f:
            result[name] = tools.helpers.images.sha256sum(f)
    return result


def reference_for(config):
    """sha256 of the images now on disk, tagged with the build they belong to."""
    ref = image_hashes(config["images_path"])
    ref.update({k: config.get(k) for k in ("system_datetime", "vendor_datetime")})
    return ref


def refresh_active(args):
    """After `init` / `upgrade`: copy waydroid.cfg into the active profile and re-record hashes.
    Never fails the caller."""
    try:
        with locked():
            reg = adopt(args)
            if reg is None:
                return
            entry = reg["profiles"][reg["active"]]
            entry["config"] = config_of(args)
            with suppress(OSError):
                entry["images"] = reference_for(entry["config"])
                entry.pop("os_removed", None)       # both images are on disk again
            save_registry(reg)
    except Exception as e:
        logging.warning("Could not update the profile record: %s", e)


def guard_init(args):
    """`androix init` on an initialized install must not put other images under the existing data."""
    reg = load_registry() or initial_registry(args)
    if reg is None:
        return
    name = reg["active"]
    entry = reg["profiles"][name]
    if entry.get("type") == "custom":
        raise ProfileError("'{}' uses custom images; `init` would replace them with other ones. Add a new "
                           "profile instead (sudo androix profile add NAME --type ...)".format(name))
    current = type_from_ota(tools.config.load(args)["waydroid"].get("system_ota"))
    wanted = getattr(args, "system_type", None)
    if current:
        if not wanted:
            args.system_type = current      # `init -f` without -s keeps the profile's type
        elif wanted.upper() != current:
            other = SYSTEM_TYPES.get(wanted.upper(), "gapps")
            raise ProfileError(
                "AndroiX is initialized as '{0}'. Installing {1} images over it would reuse {0}'s app data. "
                "Use a separate profile instead:  sudo androix profile add {2}  &&  "
                "sudo androix profile switch {2}".format(name, wanted.upper(), other))
    images = entry["config"].get("images_path", "")
    managed = images.startswith(os.path.join(work_dir(), "profiles") + os.sep)
    if (entry["layout"] == "own" or managed) and not getattr(args, "images_path", None):
        args.images_path = images
