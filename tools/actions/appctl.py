# AndroiX (Phase 8): app management, Android Settings, the launcher and opening .apk files.
# SPDX-License-Identifier: GPL-3.0-or-later
#
# install / remove / clear go to the root container service (real error messages from Android's
# package manager); when that path cannot run at all, install and remove fall back to the engine's
# own binder calls (the upstream path).
import json
import logging
import os
import subprocess
import sys
import time
import types
from contextlib import contextmanager, suppress

import dbus

import tools.helpers.ipc
from tools.actions import app_manager, display, runtime
from tools.helpers import apkinfo, bundle, pm
from tools.interfaces import IPlatform

OK, FAIL, NOT_RUNNING = runtime.EXIT_OK, runtime.EXIT_FAIL, runtime.EXIT_NOT_RUNNING
APK_MIME = "application/vnd.android.package-archive"
APK_DESKTOP = "androix.app.install.desktop"
BUNDLE_MIMES = ["application/x-androix-" + e[1:] for e in bundle.EXTENSIONS]

HINTS = {
    "INSTALL_FAILED_VERSION_DOWNGRADE": "The installed version is newer. Remove it first (its data is deleted).",
    "INSTALL_FAILED_UPDATE_INCOMPATIBLE": "The installed app is signed with another key. Remove it first "
                                          "(its data is deleted).",
    "INSTALL_FAILED_NO_MATCHING_ABIS": "The app has no native code for this CPU (for example an ARM-only app on "
                                       "a PC without an ARM translation layer).",
    "INSTALL_FAILED_OLDER_SDK": "The app needs a newer Android than this image has.",
    "INSTALL_FAILED_DEPRECATED_SDK_VERSION": "The app targets an Android version that is too old for this image.",
    "INSTALL_FAILED_INSUFFICIENT_STORAGE": "Not enough free space in Android's data directory.",
    "INSTALL_FAILED_MISSING_SPLIT": "This APK is only one part of a split app.",
    "DELETE_FAILED_INTERNAL_ERROR": "System apps cannot be uninstalled.",
}


class Unavailable(Exception):
    """The root service path cannot be used (old service, or lxc-attach failed)."""


class OpError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def explain(e):
    return "{}\n{}".format(e, HINTS[e.code]) if e.code in HINTS else str(e)


# --------------------------------------------------------------------------------------
# the running session and the root service
# --------------------------------------------------------------------------------------
def ensure_ready(args, out=print, autostart=True):
    """A booted session, starting AndroiX first if allowed."""
    st = runtime.session_state()
    timeout = getattr(args, "wait_timeout", runtime.DEFAULT_START_TIMEOUT)
    if st is None:
        if not autostart:
            out("AndroiX is not running (androix start).")
            return NOT_RUNNING
        out("AndroiX is not running; starting it...")
        return runtime.start(types.SimpleNamespace(headless=False, wait_timeout=timeout,
                                                   verbose=getattr(args, "verbose", False)))
    if st.get("android_ready") == "false":
        return runtime.wait_ready(timeout)
    return OK


def _reply(method, *params):
    try:
        cm = tools.helpers.ipc.DBusContainerService()
        raw = getattr(cm, method)(*params, timeout=pm.INSTALL_TIMEOUT + 30)
    except dbus.DBusException as e:
        if e.get_dbus_name() == "org.freedesktop.DBus.Error.UnknownMethod":
            raise Unavailable("the container service is older than this command; run: "
                              "sudo systemctl restart androix-container")
        raise OpError("DBUS", (e.get_dbus_message() or str(e)).strip().splitlines()[-1])
    reply = json.loads(str(raw))
    if reply.get("ok"):
        return reply.get("data")
    if reply.get("error") == "EXEC":
        raise Unavailable(reply.get("message"))
    raise OpError(reply.get("error"), reply.get("message"))


def package_op(op, arg=""):
    return _reply("PackageOp", op, arg)


def install_file(path):
    with open(path, "rb") as f:
        return _reply("InstallPackage", dbus.types.UnixFd(f.fileno()))


@contextmanager
def awake():
    """Binder calls need a thawed container."""
    cm = tools.helpers.ipc.DBusContainerService()
    frozen = cm.GetSession().get("state") == "FROZEN"
    if frozen:
        cm.Unfreeze()
    try:
        yield
    finally:
        if frozen:
            cm.Freeze()


def platform(args):
    service = IPlatform.get_service(args)
    if not service:
        raise OpError("BINDER", "Android's platform service is not reachable")
    return service


def installed_info(package):
    """dumpsys facts, None when not installed, or False when they cannot be read."""
    try:
        return package_op("info", package)
    except Unavailable as e:
        logging.debug("package info unavailable: %s", e)
        return False


def binder_info(args, package):
    with awake():
        return platform(args).getAppInfo(package)


def wait_for(check, timeout=60.0, now=time.monotonic, sleep=time.sleep):
    deadline = now() + timeout
    while True:
        if check():
            return True
        if now() >= deadline:
            return False
        sleep(1.0)


def install_splits(apks, progress):
    """One session: Android installs every part or none."""
    total = sum(os.path.getsize(path) for _, path, _ in apks)
    session = _reply("InstallBegin", dbus.Int64(total))
    try:
        sent = 0
        for number, (name, path, split) in enumerate(apks, 1):
            progress("Progress: {}% - part {}/{} ({})".format(100 * sent // total, number, len(apks), split or "base"))
            with open(path, "rb") as f:
                _reply("InstallWrite", dbus.types.UnixFd(f.fileno()), dbus.Int32(session), name)
            sent += os.path.getsize(path)
        progress("Progress: 100% - Android is installing...")
        _reply("InstallCommit", dbus.Int32(session))
    except BaseException:
        with suppress(Exception):
            _reply("InstallAbandon", dbus.Int32(session))
        raise


def install_obb(path, package, name):
    with open(path, "rb") as f:
        _reply("ImportObb", dbus.types.UnixFd(f.fileno()), package, name)


def install_bundle(args, path, out=print, update_only=False, autostart=True):
    """.apks / .xapk / .apkm. Returns (exit code, one-line result for a notification)."""
    def fail(text, code=FAIL):
        out("Error: " + text)
        return code, text

    note = [0]          # the id of the progress notification, so that it is replaced, not repeated

    def progress(text):
        out(text)
        with suppress(OSError):
            sys.stdout.flush()      # the Manager reads this through a pipe
        if getattr(args, "notify_progress", False):
            note[0] = notify("Installing " + os.path.basename(path), text, note[0]) or 0

    rc = ensure_ready(args, out, autostart)
    if rc != OK:
        return rc, "AndroiX is not running"
    label = os.path.basename(path)
    try:
        device = package_op("device")
        progress("Reading " + label + "...")
        with bundle.opened(path, device) as pkg:
            label = "{} {}".format(pkg.package, pkg.version_name or pkg.version_code or "")
            before = installed_info(pkg.package)
            if update_only and not before:
                return fail("{} is not installed; use: androix app install".format(pkg.package))
            progress("{} {} ({} APKs)...".format("Updating" if before else "Installing", label, len(pkg.apks)))
            if pkg.skipped:
                out("Not needed on this device: " + ", ".join(pkg.skipped))
            if len(pkg.apks) == 1:
                install_file(pkg.apks[0][1])
            else:
                install_splits(pkg.apks, progress)
            done = "{} {}".format("Updated" if before else "Installed", label)
            for name, source in pkg.obbs:
                progress("Copying game data " + name + "...")
                try:
                    install_obb(source, pkg.package, name)
                except (OpError, Unavailable, dbus.DBusException, OSError) as e:
                    return fail("{}, but its game data ({}) could not be copied: {}".format(done, name, e))
    except apkinfo.ApkError as e:
        return fail("{}: {}".format(os.path.basename(path), e))
    except Unavailable as e:
        return fail("split APKs need the current container service ({}). Run: "
                    "sudo systemctl restart androix-container".format(e))
    except OpError as e:
        return fail("could not install {}: {}".format(label, explain(e)))
    except (dbus.DBusException, OSError) as e:
        return fail(str(e))
    out(done)
    return OK, done


# --------------------------------------------------------------------------------------
# install / update / remove / clear
# --------------------------------------------------------------------------------------
def install_apk(args, path, out=print, update_only=False, autostart=True):
    """Returns (exit code, one-line result for a notification)."""
    def fail(text, code=FAIL):
        out("Error: " + text)
        return code, text

    path = os.path.abspath(path)
    try:
        if bundle.is_bundle(path):
            return install_bundle(args, path, out, update_only, autostart)
        apk = apkinfo.read_apk(path)
    except apkinfo.ApkError as e:
        return fail("{}: {}".format(os.path.basename(path), e))
    package = apk["package"]
    label = "{} {}".format(package, apk["version_name"] or apk["version_code"] or "")
    rc = ensure_ready(args, out, autostart)
    if rc != OK:
        return rc, "AndroiX is not running"
    try:
        before = installed_info(package)
        if update_only:
            present = binder_info(args, package) if before is False else before
            if not present:
                return fail("{} is not installed; use: androix app install".format(package))
        out("{} {}...".format("Updating" if before else "Installing", label))
        try:
            install_file(path)
        except Unavailable as e:
            out("Note: {}. Using the engine's installer.".format(e))
            return _install_by_binder(args, path, package, label, out)
        done = "{} {}".format("Updated" if before else "Installed", label)
        out(done)
        return OK, done
    except OpError as e:
        return fail("could not install {}: {}".format(label, explain(e)))
    except (dbus.DBusException, OSError) as e:
        return fail(str(e))


def _install_by_binder(args, path, package, label, out):
    existed = bool(binder_info(args, package))
    app_manager.install(types.SimpleNamespace(**dict(vars(args), PACKAGE=path)))
    if existed:
        text = "Update of {} was handed to Android; the result cannot be checked this way".format(label)
        out(text)
        return OK, text
    if wait_for(lambda: binder_info(args, package)):
        text = "Installed " + label
        out(text)
        return OK, text
    text = "Android did not report {} as installed (see: sudo androix logcat)".format(package)
    out("Error: " + text)
    return FAIL, text


def remove_app(args, package, out=print):
    pm.check_package(package)
    rc = ensure_ready(args, out, autostart=False)
    if rc != OK:
        return rc
    try:
        try:
            if installed_info(package) is None:
                out("Error: {} is not installed.".format(package))
                return FAIL
            package_op("uninstall", package)
        except Unavailable as e:
            out("Note: {}. Using the engine's uninstaller.".format(e))
            existed = bool(binder_info(args, package))
            app_manager.remove(types.SimpleNamespace(**dict(vars(args), PACKAGE=package)))
            if not existed:      # the engine only describes launcher apps, so nothing can be checked
                out("The request was sent to Android; the result cannot be checked (androix log).")
                return OK
            if not wait_for(lambda: not binder_info(args, package), timeout=20):
                out("Error: {} is still installed (known upstream bug on Android 13 images; "
                    "see: androix log).".format(package))
                return FAIL
    except OpError as e:
        out("Error: could not remove {}: {}".format(package, explain(e)))
        return FAIL
    out("Removed " + package)
    return OK


def clear_data(args, package, out=print, ask=input, interactive=None):
    pm.check_package(package)
    rc = ensure_ready(args, out, autostart=False)
    if rc != OK:
        return rc
    if not getattr(args, "yes", False):
        interactive = sys.stdin.isatty() if interactive is None else interactive
        if not interactive:
            out("Error: clearing data cannot be undone; add --yes to confirm.")
            return FAIL
        answer = ask("Delete ALL data of {} (accounts, settings, files)? [y/N] ".format(package))
        if answer.strip().lower() not in ("y", "yes"):
            out("Nothing was changed.")
            return FAIL
    try:
        if installed_info(package) is None:
            out("Error: {} is not installed.".format(package))
            return FAIL
        package_op("clear", package)
    except (OpError, Unavailable) as e:
        out("Error: could not clear {}: {}".format(package, e))
        return FAIL
    out("Cleared the data of " + package)
    return OK


# --------------------------------------------------------------------------------------
# list / info
# --------------------------------------------------------------------------------------
def list_apps(args, out=print):
    rc = ensure_ready(args, out, autostart=False)
    if rc != OK:
        return rc
    as_json = getattr(args, "json", False)
    try:
        if getattr(args, "user", False):
            apps = package_op("list")
            if as_json:
                out(json.dumps(apps, indent=2))
            else:
                for a in apps:
                    out("{}\t{}".format(a["package"], a["version_code"] or ""))
        elif as_json:
            with awake():
                out(json.dumps(platform(args).getAppsInfo(), indent=2, ensure_ascii=False))
        else:
            app_manager.list(args)          # upstream output, unchanged
    except (OpError, Unavailable, dbus.DBusException) as e:
        out("Error: {}".format(e))
        return FAIL
    return OK


def app_info(args, out=print):
    target = args.PACKAGE
    if target.lower().endswith(".apk") and os.path.isfile(target):    # works without a session
        try:
            apk = apkinfo.read_apk(target)
        except apkinfo.ApkError as e:
            out("Error: {}".format(e))
            return FAIL
        out("Package:\t{package}\nVersion:\t{version_name}\nVersion code:\t{version_code}".format(**apk))
        return OK
    pm.check_package(target)
    rc = ensure_ready(args, out, autostart=False)
    if rc != OK:
        return rc
    try:
        info = installed_info(target)
        entry = binder_info(args, target)
    except (OpError, dbus.DBusException) as e:
        out("Error: {}".format(e))
        return FAIL
    if info is None or (info is False and not entry):
        out("{} is not installed.".format(target))
        return FAIL
    rows = [("Package", target), ("Name", entry["name"] if entry else None)]
    if info:
        rows += [("Version", info["version_name"]), ("Version code", info["version_code"]),
                 ("Updated", info["last_update"]), ("System app", "yes" if info["system"] else "no")]
    for key, value in rows:
        if value is not None:
            out("{}:\t{}".format(key, value))
    return OK


# --------------------------------------------------------------------------------------
# settings / launcher
# --------------------------------------------------------------------------------------
def show_android(args, owner, key, out=print, fallback=None):
    """Show an Android screen, in either window mode. `owner` is what waydroid.active_apps gets."""
    with awake():
        service = platform(args)
        service.setprop("waydroid.active_apps", owner)
        try:
            package_op("start", key)
        except Unavailable as e:
            if fallback is None:
                raise
            logging.debug("using the engine to start %s: %s", key, e)
            fallback(service)
        multi = service.getprop("persist.waydroid.multi_windows", "false") != "false"
        if owner != "Waydroid":
            service.settingsPutString(2, "policy_control", "immersive.full=*" if multi else "immersive.status=*")
    if display.running_bridge_pid():
        with suppress(OSError, display.DisplayError):
            display.show_window()


def settings_command(args, out=print):
    page = getattr(args, "page", None) or "main"
    package = getattr(args, "package", None)
    if package:
        pm.check_package(package)
        key, fallback = "app-details:" + package, None
    else:
        key = "settings:" + page
        fallback = (lambda s: s.launchApp("com.android.settings")) if page == "main" else None
    rc = ensure_ready(args, out)
    if rc != OK:
        return rc
    try:
        show_android(args, "com.android.settings", key, out, fallback)
    except (OpError, Unavailable, dbus.DBusException) as e:
        out("Error: could not open Android Settings: {}".format(e))
        return FAIL
    return OK


def launcher_command(args, out=print):
    action = getattr(args, "launcher_action", None) or "show"
    component = getattr(args, "component", None)
    if action == "set-default" and not component:
        out("Usage: androix launcher set-default <package/activity>   (see: androix launcher list)")
        return FAIL
    rc = ensure_ready(args, out, autostart=action == "show")
    if rc != OK:
        return rc
    try:
        if action == "show":
            with awake():
                app_manager.showFullUINow(args)
            show_android(args, "Waydroid", "home", out,
                         fallback=lambda s: out("Note: Android's UI is shown, but Home could not be pressed."))
            return OK
        found = package_op("homes")
        if action == "list":
            for c in found["homes"]:
                out(c + ("   (default)" if c == found["default"] else ""))
            if not found["homes"]:
                out("No launcher was found.")
            return OK
        if component not in found["homes"]:
            out("Error: {} is not one of the installed launchers (androix launcher list).".format(component))
            return FAIL
        package_op("set-home", component)
        out("Default launcher: " + component)
        return OK
    except (OpError, Unavailable, dbus.DBusException) as e:
        out("Error: {}".format(e))
        return FAIL


# --------------------------------------------------------------------------------------
# .apk "Open with" (desktop entry: no terminal, so the result is a notification)
# --------------------------------------------------------------------------------------
def notify(summary, body="", replaces=0):
    try:
        bus = dbus.SessionBus()
        iface = dbus.Interface(bus.get_object("org.freedesktop.Notifications", "/org/freedesktop/Notifications"),
                               "org.freedesktop.Notifications")
        return int(iface.Notify("AndroiX", dbus.UInt32(replaces), "androix", summary, body,
                                dbus.Array([], signature="s"),
                                dbus.Dictionary({"desktop-entry": "AndroiX"}, signature="sv"), -1))
    except dbus.DBusException as e:
        logging.debug("notification failed: %s", e)


def open_apks(args, out=print, initialized=True):
    if not initialized:
        notify("AndroiX is not initialized", "Run 'Initialize AndroiX' first.")
        out('AndroiX is not initialized, run "androix init"')
        return FAIL
    rc = OK
    args.notify_progress = True
    for path in args.FILES:
        notify("Installing app", os.path.basename(path))
        try:
            code, text = install_apk(args, path, out)
        except Exception as e:            # a double click must never fail silently
            logging.exception("install of %s failed", path)
            code, text = FAIL, str(e)
        notify("AndroiX" if code == OK else "AndroiX could not install the app", text)
        rc = rc or code
    return rc


def set_default_handler(args, out=print, run=subprocess.run):
    try:
        r = run(["xdg-mime", "default", APK_DESKTOP, APK_MIME] + BUNDLE_MIMES)
    except OSError as e:
        out("Error: cannot run xdg-mime: {}".format(e))
        return FAIL
    if r.returncode != 0:
        out("Error: xdg-mime failed ({}).".format(r.returncode))
        return FAIL
    out("AndroiX now opens .apk, .apks, .xapk and .apkm files.")
    return OK


def dispatch(args, out=print):
    sub = args.subaction
    try:
        if sub in ("install", "update"):
            return install_apk(args, args.PACKAGE, out, update_only=sub == "update")[0]
        if sub == "remove":
            return remove_app(args, args.PACKAGE, out)
        if sub == "clear":
            return clear_data(args, args.PACKAGE, out)
        if sub == "list":
            return list_apps(args, out)
        if sub == "info":
            return app_info(args, out)
        if sub == "set-default-handler":
            return set_default_handler(args, out)
    except pm.PmError as e:
        out("Error: {}".format(e))
        return FAIL
    out("Run 'androix app -h' for usage information.")
    return OK
