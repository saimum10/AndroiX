# Copyright 2021 Oliver Smith
# SPDX-License-Identifier: GPL-3.0-or-later
import argparse

try:
    import argcomplete
except ImportError:
    argcomplete = False

import tools.config

""" This file is about parsing command line arguments passed to waydroid, as
    well as generating the help pages (waydroid -h). All this is done with
    Python's argparse. The parsed arguments get extended and finally stored in
    the "args" variable, which is prominently passed to most functions all
    over the waydroid code base.

    See tools/helpers/args.py for more information about the args variable. """

def arguments_init(subparser):
    ret = subparser.add_parser("init", help="set up androix specific"
                               " configs and install images")
    ret.add_argument("-i", "--images_path",
                        help="custom path to android images (default in"
                             " /var/lib/waydroid/images)")
    ret.add_argument("-f", "--force", action="store_true",
                     help="re-initialize configs and images")
    ret.add_argument("-c", "--system_channel",
                     help="custom system channel (options: OTA channel URL; default is Official OTA server)")
    ret.add_argument("-v", "--vendor_channel",
                     help="custom vendor channel (options: OTA channel URL; default is Official OTA server)")
    ret.add_argument("-r", "--rom_type",
                     help="rom type (options: \"lineage\", \"bliss\" or OTA channel URL; default is LineageOS)")
    ret.add_argument("-s", "--system_type",
                     help="system type (options: VANILLA, FOSS or GAPPS; default is VANILLA)")
    ret.add_argument("--client", help="run as user mode, connecting to the remote initializer service", action="store_true")
    return ret

def arguments_status(subparser):
    ret = subparser.add_parser("status",
                               help="quick check for androix")
    ret.add_argument("--json", action="store_true", help="machine-readable output")
    return ret

def _display_options(ret, restart=False):
    """Options of the X11 display backend (Phase 4), shared by start and restart."""
    g = ret.add_argument_group("display (X11 window)")
    g.add_argument("--size", metavar="WxH", help="initial window size in pixels (default 1280x720)")
    g.add_argument("--fullscreen", action="store_true", help="open the window fullscreen (F11 toggles)")
    g.add_argument("--dpi", type=float, metavar="N",
                   help="override the DPI used for the Android density (default: the X11 DPI)")
    g.add_argument("--density", type=int, metavar="N",
                   help="set Android's lcd density directly (120..640; default: derived from the DPI)")
    g.add_argument("--present", choices=["auto", "shm-fd", "put-image"], default="auto",
                   help="how frames reach the X server (default auto: zero-copy MIT-SHM when possible)")
    g.add_argument("--mode", choices=["desktop", "multi"], default=None,
                   help="window mode: desktop = Android's whole desktop in one window; multi = one window per "
                        "Android app (saved as your choice; default: the saved one, else desktop)")
    g.add_argument("--no-show", action="store_true", dest="no_show",
                   help="start the window hidden; show it later with: androix show")
    g.add_argument("--no-full-ui", action="store_true", dest="no_full_ui",
                   help="do not ask Android to draw its full UI after boot")
    g.add_argument("--no-bridge", action="store_true", dest="no_bridge",
                   help="testing only: use the Wayland socket in $WAYLAND_DISPLAY instead of androix-bridge")

def arguments_mode(subparser):
    ret = subparser.add_parser("mode", help="window mode: full desktop (one window) or multi-window "
                               "(one window per Android app)")
    ret.add_argument("new_mode", nargs="?", choices=["desktop", "multi", "status"], metavar="MODE",
                     help="desktop | multi | status (default: status)")
    ret.add_argument("--no-restart", action="store_true", dest="no_restart",
                     help="only save the mode and set the Android property; restart yourself later")
    ret.add_argument("--timeout", type=int, default=300, dest="wait_timeout", metavar="SECONDS",
                     help="how long to wait for Android to boot again (default 300)")
    return ret

def arguments_windows(subparser):
    ret = subparser.add_parser("windows", help="list the X11 windows shown by the bridge (multi-window mode)")
    ret.add_argument("--json", action="store_true", help="machine-readable output")
    return ret

def arguments_input(subparser):
    ret = subparser.add_parser("input", help="keyboard, mouse and hotkey settings; send keys and text",
                               description="androix input [status] | set KEY VALUE | hotkey ACTION COMBO | reset | "
                                           "key back|home|recents|menu | type TEXT | game on|off|toggle|show|map|unmap|joystick|mouse|look|sensitivity|speed|reset|move|profile")
    ret.add_argument("input_action", nargs="?", choices=["status", "set", "hotkey", "reset", "key", "type", "game"],
                     default="status", metavar="ACTION")
    ret.add_argument("values", nargs="*", metavar="VALUE")
    return ret


def arguments_clipboard(subparser):
    ret = subparser.add_parser("clipboard", help="copy and paste between Android and the PC")
    ret.add_argument("clip_mode", nargs="?", choices=["status", "on", "both", "to-android", "to-host", "off"],
                     default="status", metavar="on|off|both|to-android|to-host")
    return ret


def arguments_drop(subparser):
    ret = subparser.add_parser("drop", help="send files to Android (what drag and drop on the window does)")
    ret.add_argument("FILES", nargs="*", help="APKs are installed, other files are copied to Download/AndroiX")
    how = ret.add_mutually_exclusive_group()
    for name in ("open", "share", "save"):
        how.add_argument("--" + name, dest="drop_action", action="store_const", const=name)
    ret.add_argument("--default", dest="drop_default", choices=["open", "share", "save"],
                     help="what a dropped file does from now on")
    return ret


def arguments_usb(subparser):
    ret = subparser.add_parser("usb", help="USB passthrough: list devices, allow or deny them")
    ret.add_argument("usb_action", nargs="?", choices=["list", "allow", "deny"], default="list", metavar="ACTION")
    ret.add_argument("device", nargs="?", metavar="ID", help="vendor:product[:serial]")
    ret.add_argument("--force", action="store_true", help="allow an input or wireless device")
    ret.add_argument("--json", action="store_true", help="`list`: machine-readable output")
    return ret


def arguments_audio(subparser):
    ret = subparser.add_parser("audio", help="sound: status, latency of Android's streams, test tone and microphone",
                               description="androix audio [status] | latency [--seconds N] | test [--mic]")
    ret.add_argument("audio_action", nargs="?", choices=["status", "latency", "test"], default="status",
                     metavar="ACTION")
    ret.add_argument("--seconds", type=int, default=10, help="how long `latency` watches (1..600)")
    ret.add_argument("--mic", action="store_true", help="`test`: record two seconds from the microphone")
    ret.add_argument("--all", action="store_true", help="`status`: list every stream, not only Android's")
    ret.add_argument("--json", action="store_true", help="`status`: machine-readable output")
    return ret


def arguments_show(subparser):
    return subparser.add_parser("show", help="bring the AndroiX window back (after closing it)")

def arguments_display(subparser):
    ret = subparser.add_parser("display", help="X11 display backend: status, probe, test, rendering mode")
    sub = ret.add_subparsers(title="subaction", dest="subaction")
    st = sub.add_parser("status", help="window, FPS, bridge CPU use and graphics acceleration status")
    st.add_argument("--json", action="store_true", help="machine-readable output")
    pr = sub.add_parser("probe", help="what the X display offers (DPI, MIT-SHM, refresh rate)")
    pr.add_argument("--json", action="store_true", help="machine-readable output")
    t = sub.add_parser("test", help="show a synthetic test window for a few seconds (no Android needed)")
    t.add_argument("--seconds", type=int, default=5, help="duration (default 5)")
    t.add_argument("--size", metavar="WxH", help="window size")
    t.add_argument("--present", choices=["auto", "shm-fd", "put-image"], default="auto")
    t.add_argument("--uncapped", action="store_true", help="draw as fast as possible (throughput test)")
    gp = sub.add_parser("gpu", help="GPU acceleration on/off (root) and whether it is really in use")
    gp.add_argument("mode", choices=["on", "off", "status"])
    gp.add_argument("--json", action="store_true", help="machine-readable output")
    sw = sub.add_parser("software-render",
                        help="force Android's software renderer (root): the plain wl_shm path, no GPU node")
    sw.add_argument("mode", choices=["on", "off", "status"])
    return ret

def arguments_start(subparser):
    ret = subparser.add_parser("start", help="start the session and the Android container, "
                               "wait until Android has booted")
    ret.add_argument("--headless", action="store_true",
                     help="boot Android without any display (default: show it in an X11 window)")
    _display_options(ret)
    ret.add_argument("--no-wait", action="store_true", dest="no_wait",
                     help="return as soon as the session process is started")
    ret.add_argument("--timeout", type=int, default=300, dest="wait_timeout", metavar="SECONDS",
                     help="how long to wait for Android to boot (default 300)")
    return ret

def arguments_stop(subparser):
    ret = subparser.add_parser("stop", help="stop the session and the Android container")
    ret.add_argument("--timeout", type=int, default=90, dest="wait_timeout", metavar="SECONDS",
                     help="how long to wait for the container to stop (default 90)")
    return ret

def arguments_restart(subparser):
    ret = subparser.add_parser("restart", help="stop, then start again (keeps headless mode)")
    ret.add_argument("--headless", action="store_true", help="restart without a display")
    _display_options(ret, restart=True)
    ret.add_argument("--no-wait", action="store_true", dest="no_wait",
                     help="return as soon as the session process is started")
    ret.add_argument("--timeout", type=int, default=300, dest="wait_timeout", metavar="SECONDS",
                     help="how long to wait for Android to boot (default 300)")
    return ret

def arguments_doctor(subparser):
    from tools import doctor
    ret = subparser.add_parser("doctor", help="check kernel (binder), dependencies, services and permissions")
    doctor.add_arguments(ret)
    return ret

def arguments_upgrade(subparser):
    ret = subparser.add_parser("upgrade", help="upgrade images")
    ret.add_argument("-o", "--offline", action="store_true",
                     help="just for updating configs")
    return ret

def arguments_log(subparser):
    ret = subparser.add_parser("log", help="follow the androix logfile")
    ret.add_argument("-n", "--lines", default="60",
                     help="count of initial output lines")
    ret.add_argument("-c", "--clear", help="clear the log",
                     action="store_true", dest="clear_log")
    ret.add_argument("--session", action="store_true", dest="session_log",
                     help="show the session log (~/.local/state/androix/session.log) instead of the engine log")
    ret.add_argument("--no-follow", action="store_true", dest="no_follow",
                     help="print the last lines and exit")
    return ret

def arguments_session(subparser):
    ret = subparser.add_parser("session", help="session controller")
    sub = ret.add_subparsers(title="subaction", dest="subaction")
    start = sub.add_parser("start", help="start session")
    start.add_argument("--headless", action="store_true",
                       help="do not require or bind a display socket (also: ANDROIX_HEADLESS=1)")
    sub.add_parser("stop", help="stop session")
    return ret

def arguments_container(subparser):
    ret = subparser.add_parser("container", help="container controller")
    sub = ret.add_subparsers(title="subaction", dest="subaction")
    sub.add_parser("start", help="start container")
    sub.add_parser("stop", help="stop container")
    sub.add_parser("restart", help="restart container")
    sub.add_parser("freeze", help="freeze container")
    sub.add_parser("unfreeze", help="unfreeze container")
    return ret

def arguments_app(subparser):
    ret = subparser.add_parser("app", help="applications controller")
    sub = ret.add_subparsers(title="subaction", dest="subaction")
    install = sub.add_parser(
        "install", help="install an app: .apk, .apks, .xapk or .apkm")
    install.add_argument('PACKAGE', help="path to the .apk/.apks/.xapk/.apkm file")
    update = sub.add_parser("update", help="install a newer APK over an installed app (keeps its data)")
    update.add_argument('PACKAGE', help="path to the .apk/.apks/.xapk/.apkm file")
    clear = sub.add_parser("clear", help="delete all data of an app")
    clear.add_argument('PACKAGE', help="package name")
    clear.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    info = sub.add_parser("info", help="details of an installed app, or of an .apk file")
    info.add_argument('PACKAGE', help="package name or path to apk file")
    opened = sub.add_parser("open", help="install app files and notify (used by the file manager)")
    opened.add_argument('FILES', nargs="+", help="apk files")
    sub.add_parser("set-default-handler", help="make AndroiX the default program for .apk files")
    remove = sub.add_parser(
        "remove", help="remove single app package from the container")
    remove.add_argument('PACKAGE', help="package name of app to remove")
    launch = sub.add_parser("launch", help="start single application")
    launch.add_argument('PACKAGE', help="package name of app to launch")
    intent = sub.add_parser("intent", help="start single application")
    intent.add_argument('ACTION', help="action name")
    intent.add_argument('URI', help="data uri")
    listing = sub.add_parser("list", help="list installed applications")
    listing.add_argument("--json", action="store_true", help="machine-readable output")
    listing.add_argument("--user", action="store_true",
                         help="every app you installed (also those without a launcher icon)")
    return ret

def arguments_settings(subparser):
    from tools.helpers.pm import SETTINGS_PAGES
    ret = subparser.add_parser("settings", help="open Android Settings")
    ret.add_argument("page", nargs="?", choices=list(SETTINGS_PAGES), default="main", metavar="PAGE",
                     help=" | ".join(SETTINGS_PAGES))
    ret.add_argument("--package", help="open the settings page of this app")
    return ret

def arguments_launcher(subparser):
    ret = subparser.add_parser("launcher", help="show Android's home screen; list or choose the default launcher")
    ret.add_argument("launcher_action", nargs="?", choices=["show", "list", "set-default"], default="show",
                     metavar="ACTION", help="show | list | set-default")
    ret.add_argument("component", nargs="?", help="set-default: package/activity from `launcher list`")
    return ret

def arguments_profile(subparser):
    ret = subparser.add_parser("profile", help="Android OS profiles (vanilla, gapps, foss, custom), each with its "
                               "own apps and data")
    sub = ret.add_subparsers(title="subaction", dest="subaction")
    listing = sub.add_parser("list", help="profiles and which one is active (default)")
    listing.add_argument("--json", action="store_true", help="machine-readable output")
    add = sub.add_parser("add", help="download, verify and set up another profile (root)")
    add.add_argument("name", help="a new name, or an existing profile to reinstall")
    add.add_argument("--type", choices=["vanilla", "gapps", "foss", "custom"],
                     help="needed unless the name is vanilla, gapps or foss")
    add.add_argument("--images", metavar="DIR", help="custom: folder with system.img and vendor.img")
    add.add_argument("-c", "--system_channel", help="custom system OTA channel URL")
    add.add_argument("-v", "--vendor_channel", help="custom vendor OTA channel URL")
    add.add_argument("-r", "--rom_type", help="rom type (default: lineage)")
    add.add_argument("--force", action="store_true", help="download the images of an inactive profile again")
    switch = sub.add_parser("switch", help="make another profile the active one (root, AndroiX stopped)")
    switch.add_argument("name")
    switch.add_argument("--backup", action="store_true", help="back up the profile being left first")
    switch.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    verify = sub.add_parser("verify", help="compare a profile's images with the recorded checksums")
    verify.add_argument("name", nargs="?")
    verify.add_argument("--record", action="store_true", help="record the current images as the reference (root)")
    backup = sub.add_parser("backup", help="save a profile's app data and system changes (root)")
    backup.add_argument("name", nargs="?")
    backup.add_argument("--to", metavar="DIR", help="where to put it (default: ~/AndroiX-backups)")
    restore = sub.add_parser("restore", help="restore a backup; current data is kept aside (root)")
    restore.add_argument("backup_dir", metavar="BACKUP_DIR")
    restore.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    remove = sub.add_parser("remove", help="delete an inactive profile (root)")
    remove.add_argument("name")
    remove.add_argument("--keep-data", action="store_true", dest="keep_data", help="keep the app data")
    remove.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    restore.add_argument("--into", metavar="NAME", help="restore into this profile instead")
    rename = sub.add_parser("rename", help="give a profile another name (root)")
    rename.add_argument("name")
    rename.add_argument("new_name")
    info = sub.add_parser("info", help="the installed Android OS of a profile")
    info.add_argument("name", nargs="?")
    info.add_argument("--json", action="store_true", help="machine-readable output")
    os_remove = sub.add_parser("os-remove", help="delete a profile's Android OS, keep its app data (root)")
    os_remove.add_argument("name")
    os_remove.add_argument("--active", action="store_true", help="allow deleting the OS of the active profile")
    os_remove.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    for command in (remove, os_remove):
        command.add_argument("--backup", action="store_true", help="back up app data and system changes first")
    sub.add_parser("certify", help="Google Services: show the ID to register for Play Protect certification")
    for command in (add, switch, backup, restore, remove, os_remove):
        command.add_argument("--user", help="whose app data (default: the user who ran sudo)")
    return ret

def arguments_manager(subparser):
    return subparser.add_parser("manager", help="open the AndroiX Manager window (GTK4)")

def arguments_desktop(subparser):
    ret = subparser.add_parser("desktop", help="GNOME app icons and autostart")
    sub = ret.add_subparsers(title="subaction", dest="subaction")
    sub.add_parser("sync", help="make the app icons match the apps installed in Android")
    listing = sub.add_parser("list", help="list the app icons")
    listing.add_argument("--json", action="store_true", help="machine-readable output")
    auto = sub.add_parser("autostart", help="start AndroiX when you log in")
    auto.add_argument("state", nargs="?", choices=["on", "off", "status"], default="status")
    return ret

def arguments_prop(subparser):
    ret = subparser.add_parser("prop", help="android properties controller")
    sub = ret.add_subparsers(title="subaction", dest="subaction")
    get = sub.add_parser(
        "get", help="get value of property from container")
    get.add_argument('key', help="key of the property to get")
    set = sub.add_parser(
        "set", help="set value to property on container")
    set.add_argument('key', help="key of the property to set")
    set.add_argument('value', help="value of the property to set")
    return ret

def arguments_fullUI(subparser):
    ret = subparser.add_parser("show-full-ui", help="show android full screen in window")
    return ret

def arguments_firstLaunch(subparser):
    ret = subparser.add_parser("first-launch", help="start androix, prompting to initialize androix first if necessary (default)")
    return ret

def arguments_shell(subparser):
    ret = subparser.add_parser("shell", help="run remote shell command")
    ret.add_argument("-u", "--uid", help="the UID to run as (also sets GID to the same value if -g is not set)")
    ret.add_argument("-g", "--gid", help="the GID to run as")
    ret.add_argument("-s", "--context", help="transition to the specified SELinux or AppArmor security context. No-op if -L is supplied.")
    ret.add_argument("-L", "--nolsm", action="store_true", help="tell LXC not to perform security domain transition related to mandatory access control (e.g. SELinux, AppArmor). If this option is supplied, LXC won't apply a container-wide seccomp filter to the executed program. This is a dangerous option that can result in leaking privileges to the container!!!")
    ret.add_argument("-C", "--allcaps", action="store_true", help="tell LXC not to drop capabilities. This is a dangerous option that can result in leaking privileges to the container!!!")
    ret.add_argument("-G", "--nocgroup", action="store_true", help="tell LXC not to switch to the container cgroup. This is a dangerous option that can result in leaking privileges to the container!!!")
    ret.add_argument('COMMAND', nargs='*', help="command to run")
    return ret

def arguments_logcat(subparser):
    ret = subparser.add_parser("logcat", help="show android logcat")
    ret.add_argument('ARGS', nargs='*', help="arguments to pass to logcat")
    return ret

def arguments_adb(subparser):
    ret = subparser.add_parser("adb", help="manage adb connection")
    sub = ret.add_subparsers(title="subaction", dest="subaction")
    sub.add_parser("connect", help="connect adb to the Android container")
    sub.add_parser("disconnect", help="disconnect adb from the Android container")
    return ret

def arguments_bugreport(subparser):
    ret = subparser.add_parser("bugreport", help="create a bugreport archive interactively")
    return ret

def arguments():
    parser = argparse.ArgumentParser(prog="androix")

    # Other
    parser.add_argument("-V", "--version", action="version",
                        version=tools.config.version)

    # Logging
    parser.add_argument("-l", "--log", dest="log", default=None,
                        help="path to log file")
    parser.add_argument("--details-to-stdout", dest="details_to_stdout",
                        help="print details (e.g. build output) to stdout,"
                             " instead of writing to the log",
                        action="store_true")
    parser.add_argument("-v", "--verbose", dest="verbose",
                        action="store_true", help="write even more to the"
                        " logfiles (this may reduce performance)")
    parser.add_argument("-q", "--quiet", dest="quiet", action="store_true",
                        help="do not output any log messages")

    # Actions
    sub = parser.add_subparsers(title="action", dest="action")

    arguments_start(sub)
    arguments_stop(sub)
    arguments_restart(sub)
    arguments_status(sub)
    arguments_doctor(sub)
    arguments_log(sub)
    arguments_init(sub)
    arguments_upgrade(sub)
    arguments_session(sub)
    arguments_container(sub)
    arguments_app(sub)
    arguments_settings(sub)
    arguments_launcher(sub)
    arguments_profile(sub)
    arguments_manager(sub)
    arguments_desktop(sub)
    arguments_prop(sub)
    arguments_show(sub)
    arguments_mode(sub)
    arguments_windows(sub)
    arguments_input(sub)
    arguments_clipboard(sub)
    arguments_drop(sub)
    arguments_usb(sub)
    arguments_audio(sub)
    arguments_display(sub)
    arguments_fullUI(sub)
    arguments_firstLaunch(sub)
    arguments_shell(sub)
    arguments_logcat(sub)
    arguments_adb(sub)
    arguments_bugreport(sub)

    if argcomplete:
        argcomplete.autocomplete(parser, always_complete_options="long")

    # Parse and extend arguments (also backup unmodified result from argparse)
    args = parser.parse_args()
    return args
