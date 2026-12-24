# AndroiX: split APK packages (.apks, .xapk, .apkm) -- find the base APK and the splits this device
# needs. Runs as the user; nothing here talks to Android.
# SPDX-License-Identifier: GPL-3.0-or-later
import os
import re
import shutil
import tempfile
import types
import zipfile
from contextlib import contextmanager

from tools.helpers import apkinfo

EXTENSIONS = (".apks", ".xapk", ".apkm")
MAX_PARTS = 400
MAX_TOTAL = 8 * 1024 ** 3
ABIS = {"arm64_v8a": "arm64-v8a", "armeabi_v7a": "armeabi-v7a", "armeabi": "armeabi", "x86": "x86",
        "x86_64": "x86_64", "mips": "mips", "mips64": "mips64"}
DENSITIES = {"ldpi": 120, "mdpi": 160, "tvdpi": 213, "hdpi": 240, "xhdpi": 320, "xxhdpi": 480, "xxxhdpi": 640}
CONFIG_RE = re.compile(r"(?:(.+)\.)?config\.(.+)\Z")
OBB_RE = re.compile(r"[A-Za-z0-9._-]{1,200}\.obb\Z")


class BundleError(apkinfo.ApkError):
    pass


def is_bundle(path):
    """By content: a zip without a manifest of its own that holds APKs. An APK is never one."""
    named = path.lower().endswith(EXTENSIONS)
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
    except (OSError, zipfile.BadZipFile):
        if named:       # old APKMirror files are encrypted, not zip archives
            raise BundleError("this file is not a zip archive: it is damaged, or an encrypted (old format) "
                              ".apkm, which only APKMirror's own installer can open")
        return False
    if "AndroidManifest.xml" in names:
        return False
    found = any(n.lower().endswith(".apk") for n in names)
    if named and not found:
        raise BundleError("there is no APK inside this file")
    return found


def apk_entries(z):
    entries = [i for i in z.infolist() if not i.is_dir() and i.filename.lower().endswith(".apk")]
    # bundletool's .apks also carries fat APKs for old Android versions
    usable = [i for i in entries if i.filename.split("/")[0] not in ("standalones", "instant")]
    splits = [i for i in usable if i.filename.split("/")[0] in ("splits", "asset-slices")]
    if splits:
        return splits
    universal = [i for i in usable if i.filename == "universal.apk"]
    if universal:
        return universal
    if not usable:
        raise BundleError("this bundle only has APKs for Android 4 (standalones)")
    return usable


def extract(z, info, target):
    with z.open(info) as src, open(target, "xb") as dst:
        shutil.copyfileobj(src, dst, 1024 * 1024)


def variant(filename):
    """bundletool numbers the variants of one split: base-master.apk, base-master_2.apk."""
    stem = os.path.splitext(os.path.basename(filename))[0].replace("x86_64", "x64")
    m = re.search(r"_(\d+)\Z", stem)
    return int(m.group(1)) if m else 0


def one_variant(parts, sdk):
    fitting = [p for p in parts if not (sdk and p["min_sdk"] and p["min_sdk"] > sdk)]
    if not fitting:
        raise BundleError("the app needs a newer Android than this image has")
    return max(fitting, key=lambda p: (p["min_sdk"] or 0, variant(p["source"])))


def select(parts, device):
    """(the parts to install, base first; the names of those left out)."""
    groups = {}
    for p in parts:
        groups.setdefault(p["split"], []).append(p)
    if None not in groups:
        raise BundleError("there is no base APK in this bundle")
    if len({p["package"] for p in parts}) != 1:
        raise BundleError("the APKs in this file belong to different apps")
    chosen = {name: one_variant(found, device.get("sdk")) for name, found in groups.items()}
    if len({p["version_code"] for p in chosen.values()}) != 1:
        raise BundleError("the APKs in this bundle have different versions")

    abi_splits, density_splits = {}, {}
    for name in chosen:
        m = CONFIG_RE.match(name or "")
        if not m:
            continue
        module, value = m.group(1) or "", m.group(2)
        if value in ABIS:
            abi_splits.setdefault(module, {})[ABIS[value]] = name
        elif value in DENSITIES:
            density_splits.setdefault(module, {})[DENSITIES[value]] = name

    drop = set()
    for found in abi_splits.values():
        best = next((a for a in device.get("abis", []) if a in found), None)
        if best is None:
            raise BundleError("the app has no native code for this CPU (it has {}; this Android runs {})".format(
                ", ".join(sorted(found)), ", ".join(device.get("abis", [])) or "unknown"))
        drop.update(n for a, n in found.items() if a != best)
    wanted = device.get("density") or 160
    for found in density_splits.values():
        above = [d for d in found if d >= wanted]
        best = min(above) if above else max(found)
        drop.update(n for d, n in found.items() if d != best)
    # language splits are all kept: Android's language can be changed later

    base = chosen.pop(None)
    keep = [base] + [p for name, p in sorted(chosen.items()) if name not in drop]
    return keep, sorted(drop)


def obb_entries(z, package):
    found = []
    for info in z.infolist():
        if info.is_dir() or not info.filename.lower().endswith(".obb"):
            continue
        folders = info.filename.split("/")[:-1]
        name = os.path.basename(info.filename)
        if not OBB_RE.match(name) or (folders[:2] == ["Android", "obb"] and folders[2:] != [package]):
            raise BundleError("unexpected expansion file: " + info.filename[:100])
        found.append((name, info))
    return found


@contextmanager
def opened(path, device, parent=None):
    """The chosen APKs (and OBB files) of a bundle, extracted to a temporary directory."""
    if parent is None:
        parent = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "androix")
    os.makedirs(parent, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="bundle-", dir=parent) as tmp:
        try:
            with zipfile.ZipFile(path) as z:
                entries = apk_entries(z)
                if len(entries) > MAX_PARTS:
                    raise BundleError("too many files in this bundle")
                expansions = [i for i in z.infolist() if i.filename.lower().endswith(".obb")]
                needed = sum(i.file_size for i in entries + expansions)
                if needed > MAX_TOTAL:
                    raise BundleError("the bundle unpacks to more than 8 GiB")
                if needed > shutil.disk_usage(tmp).free:
                    raise BundleError("not enough free space to unpack ({:.1f} GiB needed in {})".format(
                        needed / 1024 ** 3, parent))
                parts = []
                for number, info in enumerate(entries):
                    target = os.path.join(tmp, "{}.apk".format(number))     # never a name from the archive
                    extract(z, info, target)
                    part = apkinfo.read_part(target)
                    part.update(path=target, source=info.filename)
                    parts.append(part)
                keep, skipped = select(parts, device)
                base = keep[0]
                obbs = []
                for number, (name, info) in enumerate(obb_entries(z, base["package"])):
                    target = os.path.join(tmp, "{}.obb".format(number))
                    extract(z, info, target)
                    obbs.append((name, target))
        except (zipfile.BadZipFile, NotImplementedError, RuntimeError, OSError) as e:
            raise BundleError("cannot unpack the bundle: {}".format(e))
        apks = [("base.apk" if p["split"] is None else "split_{}.apk".format(n), p["path"], p["split"])
                for n, p in enumerate(keep)]
        yield types.SimpleNamespace(package=base["package"], version_code=base["version_code"],
                                    version_name=base["version_name"], apks=apks, obbs=obbs, skipped=skipped)
