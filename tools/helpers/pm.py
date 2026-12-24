# AndroiX (Phase 8): package and activity operations, run by the ROOT container service.
# SPDX-License-Identifier: GPL-3.0-or-later
#
# The session owner reaches these through id.waydro.ContainerManager.PackageOp/InstallPackage.
# Only the fixed operations below exist; arguments are validated and passed as argv (no shell).
import logging
import mimetypes
import os
import re
import stat
import subprocess

import tools.config
import tools.helpers.lxc

PACKAGE_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+\Z")
COMPONENT_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+/\.?[A-Za-z0-9_$.]+\Z")
TIMEOUT = 60
INSTALL_TIMEOUT = 300
MAX_APK = 4 * 1024 ** 3

GSF_DB = "/data/data/com.google.android.gsf/databases/gservices.db"
_HOME = ["-a", "android.intent.action.MAIN", "-c", "android.intent.category.HOME"]

# `androix settings <page>` -> intent action
SETTINGS_PAGES = {
    "main": "android.settings.SETTINGS",
    "wifi": "android.settings.WIFI_SETTINGS",
    "display": "android.settings.DISPLAY_SETTINGS",
    "sound": "android.settings.SOUND_SETTINGS",
    "apps": "android.settings.APPLICATION_SETTINGS",
    "default-apps": "android.settings.MANAGE_DEFAULT_APPS_SETTINGS",
    "language": "android.settings.LOCALE_SETTINGS",
    "keyboard": "android.settings.INPUT_METHOD_SETTINGS",
    "date": "android.settings.DATE_SETTINGS",
    "storage": "android.settings.INTERNAL_STORAGE_SETTINGS",
    "accessibility": "android.settings.ACCESSIBILITY_SETTINGS",
    "developer": "android.settings.APPLICATION_DEVELOPMENT_SETTINGS",
    "about": "android.settings.DEVICE_INFO_SETTINGS",
}


class PmError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def check_package(name):
    if not (len(name) <= 255 and PACKAGE_RE.match(name)):
        raise PmError("BAD_ARGUMENT", "not a package name: {!r}".format(name[:80]))
    return name


def attach_command(args, argv):
    command = ["lxc-attach", "-P", tools.config.defaults["lxc"], "-n", "waydroid", "--clear-env"]
    command.extend(tools.helpers.lxc.android_env_attach_options(args))
    return command + ["--"] + argv


def run_android(args, argv, stdin=None, timeout=TIMEOUT):
    """Run one Android command in the container; returns its combined output."""
    try:
        command = attach_command(args, argv)
    except Exception as e:      # the classpath lookup inside the container failed
        raise PmError("EXEC", "cannot enter the container: {}".format(e))
    try:
        r = subprocess.run(command, stdin=stdin if stdin is not None else subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise PmError("EXEC", "Android did not answer within {} s".format(timeout))
    except OSError as e:
        raise PmError("EXEC", "cannot run lxc-attach: {}".format(e))
    out = r.stdout.decode("utf-8", "replace")
    logging.debug("android %s -> %s: %s", argv, r.returncode, out[-500:])
    if r.returncode != 0 and (out.startswith("lxc-attach:") or not re.search(r"Failure|Failed|Error", out)):
        raise PmError("EXEC", out.strip()[-300:] or "exit code {}".format(r.returncode))
    return out


# --------------------------------------------------------------------------------------
# output parsers
# --------------------------------------------------------------------------------------
def parse_dumpsys_package(text, package):
    """The installed package from `dumpsys package <pkg>`, or None."""
    marker = "Package [{}]".format(package)
    start = text.find(marker)
    if start < 0:
        return None
    block = text[start + len(marker):]
    end = re.search(r"\n\s*Package \[|\n\S", block)      # next package or next top-level section
    block = block[:end.start()] if end else block

    def field(pattern):
        m = re.search(pattern, block, re.M)
        return m.group(1).strip() if m else None

    code = field(r"^\s*versionCode=(\d+)")
    flags = field(r"^\s*(?:pkgFlags|flags)=\[([^\]]*)\]") or ""
    return {"package": package,
            "version_code": int(code) if code else None,
            "version_name": field(r"^\s*versionName=(.*)$"),
            "last_update": field(r"^\s*lastUpdateTime=(.*)$"),
            "system": "SYSTEM" in flags.split()}


def parse_package_list(text):
    out = []
    for m in re.finditer(r"^package:(\S+)(?:\s+versionCode:(\d+))?", text, re.M):
        out.append({"package": m.group(1), "version_code": int(m.group(2)) if m.group(2) else None})
    return sorted(out, key=lambda p: p["package"])


def parse_components(text):
    seen = []
    for line in text.splitlines():
        line = line.strip()
        if COMPONENT_RE.match(line) and line not in seen:
            seen.append(line)
    return seen


def parse_result(text):
    """'Success' or 'Failure [CODE: ...]' of pm."""
    if re.search(r"^Success\b", text, re.M):
        return
    m = re.search(r"Failure\s*\[([A-Z0-9_\-]+)(.*?)\]\s*$", text, re.M | re.S)
    if m:
        raise PmError(m.group(1), (m.group(1) + m.group(2)).strip())
    lines = text.strip().splitlines()
    raise PmError("FAILED", lines[-1] if lines else "no answer from Android")


# --------------------------------------------------------------------------------------
# operations
# --------------------------------------------------------------------------------------
def start_argv(key):
    """argv of `am start` for a fixed key: home | settings:<page> | app-details:<package>."""
    am = ["/system/bin/am", "start"]
    if key == "home":
        return am + _HOME
    kind, _, value = key.partition(":")
    if kind == "settings" and value in SETTINGS_PAGES:
        return am + ["-a", SETTINGS_PAGES[value]]
    if kind == "app-details":
        return am + ["-a", "android.settings.APPLICATION_DETAILS_SETTINGS", "-d", "package:" + check_package(value)]
    raise PmError("BAD_ARGUMENT", "unknown screen: {!r}".format(key[:80]))


def package_op(args, op, arg, run=None):
    run = run or run_android
    if op == "info":
        check_package(arg)
        return parse_dumpsys_package(run(args, ["/system/bin/dumpsys", "package", arg]), arg)
    if op == "list":
        return parse_package_list(run(args, ["/system/bin/pm", "list", "packages", "-3", "--show-versioncode"]))
    if op == "clear":
        parse_result(run(args, ["/system/bin/pm", "clear", check_package(arg)]))
        return None
    if op == "uninstall":
        parse_result(run(args, ["/system/bin/pm", "uninstall", check_package(arg)]))
        return None
    if op == "homes":
        found = parse_components(run(args, ["/system/bin/cmd", "package", "query-activities", "--brief"] + _HOME))
        current = parse_components(run(args, ["/system/bin/cmd", "package", "resolve-activity", "--brief"] + _HOME))
        return {"homes": [c for c in found if not c.endswith("FallbackHome")],
                "default": current[0] if current and not current[0].startswith("android/") else None}
    if op == "device":
        return device_info(args, run)
    if op == "set-home":
        if not (len(arg) <= 512 and COMPONENT_RE.match(arg)):
            raise PmError("BAD_ARGUMENT", "not a component (package/activity): {!r}".format(arg[:80]))
        parse_result(run(args, ["/system/bin/cmd", "package", "set-home-activity", arg]))
        return None
    if op == "start":
        out = run(args, start_argv(arg))
        if re.search(r"^Error\b", out, re.M):
            raise PmError("START_FAILED", out.strip().splitlines()[-1])
        return None
    if op == "gsf-id":      # AndroiX Phase 9: the ID Google asks for when certifying a GApps device
        out = run(args, ["/system/bin/sqlite3", GSF_DB, "select value from main where name = 'android_id';"]).strip()
        if not re.fullmatch(r"\d{6,20}", out):
            raise PmError("NO_ID", "Google Services has not created an ID yet ({})".format(out[-200:] or "empty"))
        return out
    raise PmError("BAD_ARGUMENT", "unknown operation: {!r}".format(op[:40]))


def install_fd(args, fd, run=None):
    """Stream the APK behind `fd` (opened by the user, never a path opened by root) into pm."""
    run = run or run_android
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or not 0 < st.st_size <= MAX_APK:
        raise PmError("BAD_ARGUMENT", "the APK must be a non-empty regular file (at most 4 GiB)")
    os.lseek(fd, 0, os.SEEK_SET)
    parse_result(run(args, ["/system/bin/pm", "install", "-r", "-S", str(st.st_size)],
                     stdin=fd, timeout=INSTALL_TIMEOUT))


# --------------------------------------------------------------------------------------
# split APKs: a package manager session, one file at a time
# --------------------------------------------------------------------------------------
SESSIONS = set()        # created by this service; nothing else can be written, committed or abandoned
PART_RE = re.compile(r"(base|split_\d{1,4})\.apk\Z")


def device_info(args, run):
    def prop(name):
        return run(args, ["/system/bin/getprop", name]).strip()
    sdk = prop("ro.build.version.sdk")
    densities = re.findall(r"density:\s*(\d+)", run(args, ["/system/bin/wm", "density"]))   # override is last
    return {"abis": [a for a in prop("ro.product.cpu.abilist").split(",") if a],
            "sdk": int(sdk) if sdk.isdigit() else None,
            "density": int(densities[-1]) if densities else None}


def install_begin(args, total, run=None):
    run = run or run_android
    if not 0 < total <= 2 * MAX_APK:
        raise PmError("BAD_ARGUMENT", "the app must be at most 8 GiB")
    out = run(args, ["/system/bin/pm", "install-create", "-r", "-S", str(total)])
    m = re.search(r"^Success\b.*\[(\d+)\]", out, re.M)
    if not m:
        parse_result(out)
        raise PmError("FAILED", "Android did not open an install session")
    SESSIONS.add(int(m.group(1)))
    return int(m.group(1))


def check_session(session):
    if session not in SESSIONS:
        raise PmError("BAD_ARGUMENT", "unknown install session")
    return str(session)


def install_write(args, session, name, fd, run=None):
    run = run or run_android
    number = check_session(session)
    st = os.fstat(fd)
    if not PART_RE.match(name) or not stat.S_ISREG(st.st_mode) or not 0 < st.st_size <= MAX_APK:
        raise PmError("BAD_ARGUMENT", "not an APK part")
    os.lseek(fd, 0, os.SEEK_SET)
    parse_result(run(args, ["/system/bin/pm", "install-write", "-S", str(st.st_size), number, name, "-"],
                     stdin=fd, timeout=INSTALL_TIMEOUT))


def install_commit(args, session, run=None):
    run = run or run_android
    number = check_session(session)
    try:
        parse_result(run(args, ["/system/bin/pm", "install-commit", number], timeout=INSTALL_TIMEOUT))
    finally:
        SESSIONS.discard(session)


def install_abandon(args, session, run=None):
    run = run or run_android
    if session in SESSIONS:
        SESSIONS.discard(session)
        run(args, ["/system/bin/pm", "install-abandon", str(session)])


# argv: package, file name; stdin is the file. Owner: the app, group ext_obb_rw.
OBB_SCRIPT = r"""
set -e
uid=$(stat -c %u "/data/data/$1")
dir="/data/media/0/Android/obb/$1"
mkdir -p "$dir"
cat > "$dir/.$2.part" || { rm -f "$dir/.$2.part"; exit 1; }
mv -f "$dir/.$2.part" "$dir/$2"
chown "$uid":1079 "$dir" "$dir/$2"
chmod 2770 "$dir"
chmod 660 "$dir/$2"
echo "ANDROIX_OK $(stat -c %s "$dir/$2")"
"""


def import_obb(args, fd, package, name, run=None):
    run = run or run_android
    check_package(package)
    st = os.fstat(fd)
    if (not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,199}\.obb", name) or not stat.S_ISREG(st.st_mode)
            or st.st_size > MAX_APK):
        raise PmError("BAD_ARGUMENT", "not an expansion (.obb) file")
    os.lseek(fd, 0, os.SEEK_SET)
    out = run(args, ["/system/bin/sh", "-c", OBB_SCRIPT, "sh", package, name], stdin=fd, timeout=INSTALL_TIMEOUT)
    m = re.search(r"^ANDROIX_OK (\d+)$", out, re.M)
    if not m or int(m.group(1)) != st.st_size:
        raise PmError("COPY_FAILED", "the file did not reach Android: " + out.strip()[-200:])


# --------------------------------------------------------------------------------------
# files dropped on the window (AndroiX Phase 4)
# --------------------------------------------------------------------------------------
DROP_DIR = "/data/media/0/Download/AndroiX"
DROP_ACTIONS = ("open", "share", "save")
MIME_RE = re.compile(r"[A-Za-z0-9.+_-]+/[A-Za-z0-9.+_-]+\Z")

# argv: directory, stem, extension. Never overwrites; stdin is the file.
IMPORT_SCRIPT = r"""
set -e
dir=$1
mkdir -p "$dir"
chown 1023:1023 "${dir%/*}" "$dir"
chmod 770 "$dir"
f="$dir/$2$3"
n=0
while [ -e "$f" ]; do
    n=$((n+1))
    f="$dir/$2 ($n)$3"
done
set -C
cat > "$f" || { rm -f "$f"; exit 1; }
chown 1023:1023 "$f"
chmod 660 "$f"
echo "ANDROIX_OK $(stat -c %s "$f") $f"
"""


def safe_name(name):
    """(stem, extension) of a file name that is harmless inside Android."""
    name = os.path.basename(str(name).replace("\\", "/"))
    name = "".join("_" if c in '<>:"|?*' else c for c in name if c.isprintable()).strip().lstrip(".")
    stem, ext = os.path.splitext(name or "file")
    ext = ext if len(ext.encode("utf-8")) <= 20 else ""
    while len(stem.encode("utf-8")) > 200:
        stem = stem[:-1]
    return stem or "file", ext


def import_fd(args, fd, name, action, run=None):
    """Copy the file behind `fd` into Android's Download/AndroiX, then open or share it."""
    run = run or run_android
    if action not in DROP_ACTIONS:
        raise PmError("BAD_ARGUMENT", "unknown drop action: {!r}".format(action[:20]))
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_APK:
        raise PmError("BAD_ARGUMENT", "only regular files of at most 4 GiB can be copied")
    os.lseek(fd, 0, os.SEEK_SET)
    stem, ext = safe_name(name)
    out = run(args, ["/system/bin/sh", "-c", IMPORT_SCRIPT, "sh", DROP_DIR, stem, ext],
              stdin=fd, timeout=INSTALL_TIMEOUT)
    m = re.search(r"^ANDROIX_OK (\d+) (.+)$", out, re.M)
    if not m or int(m.group(1)) != st.st_size:
        raise PmError("COPY_FAILED", "the file did not reach Android: " + out.strip()[-200:])
    path = "/storage/emulated/0" + m.group(2)[len("/data/media/0"):]
    result = {"path": path, "action": "save", "package": None, "note": ""}

    mime = mimetypes.guess_type(stem + ext)[0] or "application/octet-stream"
    if not MIME_RE.match(mime):
        mime = "application/octet-stream"
    try:
        scan = run(args, ["/system/bin/content", "call", "--uri", "content://media", "--method", "scan_file",
                          "--arg", path])
        found = re.search(r"content://media/[^\s}\],]+", scan)
        if action == "save":
            return result
        if not found:
            result["note"] = "Android did not index the file; open it from the Files app."
            return result
        uri = found.group(0)
        order = ["open", "share"] if action == "open" else ["share"]
        for kind in order:
            intent = ["-a", "android.intent.action.VIEW" if kind == "open" else "android.intent.action.SEND",
                      "-d", uri, "-t", mime, "--grant-read-uri-permission"]
            if kind == "share":
                intent += ["--eu", "android.intent.extra.STREAM", uri]
            started = run(args, ["/system/bin/am", "start"] + intent)
            if not re.search(r"^Error\b", started, re.M):
                result["action"] = kind
                resolved = parse_components(run(args, ["/system/bin/cmd", "package", "resolve-activity",
                                                       "--brief"] + intent[:6]))
                result["package"] = resolved[0].split("/")[0] if resolved else None
                return result
        result["note"] = "No Android app can open this type of file."
    except PmError as e:                    # the file is there; only showing it failed
        result["note"] = str(e)
    return result
