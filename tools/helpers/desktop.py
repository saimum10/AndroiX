# AndroiX (Phase 10): the per-app .desktop entries (GNOME icons) and the autostart entry.
# SPDX-License-Identifier: GPL-3.0-or-later
# Only GLib is needed, so the session, the CLI and the manager share this one implementation.
import logging
import os
import re
from contextlib import suppress
from pathlib import Path

from gi.repository import GLib

PREFIX = "waydroid."          # kept: the bridge sets WM_CLASS=waydroid.<package> on every app window
GROUP = "Desktop Entry"
SETTINGS_ACTION = "Desktop Action app-settings"
LAUNCHER_CATEGORY = "android.intent.category.LAUNCHER"
PACKAGE_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)*")
AUTOSTART_NAME = "androix-autostart.desktop"

SYSTEM_APPS = (
    "com.android.calculator2", "com.android.camera2", "com.android.contacts", "com.android.deskclock",
    "com.android.documentsui", "com.android.email", "com.android.gallery3d", "com.android.inputmethod.latin",
    "com.android.settings", "com.google.android.gms", "org.lineageos.aperture", "org.lineageos.eleven",
    "org.lineageos.etar", "org.lineageos.jelly", "org.lineageos.recorder")


def valid_package(name):
    """The name comes from Android and ends up in a file name and an Exec line."""
    return isinstance(name, str) and len(name) <= 255 and PACKAGE_RE.fullmatch(name) is not None


def entry_path(apps_dir, package):
    return Path(apps_dir) / "{}{}.desktop".format(PREFIX, package)


def _load(path):
    key_file = GLib.KeyFile()
    flags = GLib.KeyFileFlags.KEEP_COMMENTS | GLib.KeyFileFlags.KEEP_TRANSLATIONS
    with suppress(GLib.GError):
        key_file.load_from_file(str(path), flags)
    return key_file


def _string_list(key_file, group, key):
    try:
        return key_file.get_string_list(group, key)
    except GLib.GError:
        return []


def _prepend(key_file, group, key, values):
    current = _string_list(key_file, group, key)
    key_file.set_string_list(group, key, [v for v in values if v not in current] + current)


def _has(key_file, group, key):
    try:
        key_file.get_value(group, key)
        return True
    except GLib.GError:
        return False


def remove_entry(apps_dir, package):
    if not valid_package(package):
        return False
    try:
        entry_path(apps_dir, package).unlink()
        return True
    except FileNotFoundError:
        return False


def update_entry(apps_dir, icons_dir, app):
    """Creates/updates the entry of a launchable app, removes it otherwise. Edits the user made to
    other keys (NoDisplay, translations, ...) are kept. Returns "written", "removed" or None."""
    if not app:
        return None
    package = app.get("packageName")
    if not valid_package(package):
        logging.warning("desktop entry: ignoring odd package name %r", package)
        return None
    if LAUNCHER_CATEGORY not in [c.strip() for c in app.get("categories", [])]:
        return "removed" if remove_entry(apps_dir, package) else None

    path = entry_path(apps_dir, package)
    icons = Path(icons_dir)
    key_file = _load(path)
    key_file.set_string(GROUP, "Type", "Application")
    key_file.set_string(GROUP, "Name", app.get("name") or package)
    key_file.set_string(GROUP, "Exec", f"androix app launch {package}")
    key_file.set_string(GROUP, "TryExec", "androix")     # menus hide it once the package is removed
    key_file.set_string(GROUP, "Icon", str(icons / f"{package}.png"))
    # GNOME matches a window to its dock/overview icon by WM_CLASS
    key_file.set_string(GROUP, "StartupWMClass", PREFIX + package)
    _prepend(key_file, GROUP, "Categories", ["X-WayDroid-App"])
    key_file.set_string_list(GROUP, "X-Purism-FormFactor", ["Workstation", "Mobile"])
    _prepend(key_file, GROUP, "Actions", ["app-settings"])
    if package in SYSTEM_APPS and not _has(key_file, GROUP, "NoDisplay"):
        key_file.set_boolean(GROUP, "NoDisplay", True)
    key_file.set_string(SETTINGS_ACTION, "Name", "App Settings")
    key_file.set_string(SETTINGS_ACTION, "Exec",
                        f"androix app intent android.settings.APPLICATION_DETAILS_SETTINGS package:{package}")
    key_file.set_string(SETTINGS_ACTION, "Icon", str(icons / "com.android.settings.png"))
    key_file.save_to_file(str(path))        # g_file_set_contents: atomic
    return "written"


def installed_packages(apps_dir):
    names = [p.name[len(PREFIX):-len(".desktop")] for p in Path(apps_dir).glob(PREFIX + "*.desktop")]
    return sorted(n for n in names if valid_package(n))


def sync(apps_dir, icons_dir, apps):
    """Makes the entries match Android's app list. Returns (written, removed)."""
    Path(apps_dir).mkdir(0o700, parents=True, exist_ok=True)
    written = removed = 0
    for app in apps:
        try:
            result = update_entry(apps_dir, icons_dir, app)
        except (OSError, GLib.GError) as e:
            logging.warning("desktop entry of %s: %s", app.get("packageName"), e)
            continue
        written += result == "written"
        removed += result == "removed"
    # Android always has some apps: an empty list is a failed query, not "everything was uninstalled"
    if apps:
        known = {a.get("packageName") for a in apps}
        for package in installed_packages(apps_dir):
            if package not in known:
                removed += remove_entry(apps_dir, package)
    return written, removed


def read_entries(apps_dir):
    """[{package, name, icon, hidden}] sorted by name; works while AndroiX is stopped."""
    result = []
    for package in installed_packages(apps_dir):
        key_file = _load(entry_path(apps_dir, package))
        try:
            name = key_file.get_string(GROUP, "Name")
        except GLib.GError:
            continue
        entry = {"package": package, "name": name, "icon": "", "hidden": False}
        with suppress(GLib.GError):
            entry["icon"] = key_file.get_string(GROUP, "Icon")
        with suppress(GLib.GError):
            entry["hidden"] = key_file.get_boolean(GROUP, "NoDisplay")
        result.append(entry)
    return sorted(result, key=lambda e: (e["name"].casefold(), e["package"]))


# -- autostart (XDG, runs when the desktop session starts) ------------------------------------
def autostart_path(config_home=None):
    return Path(config_home or GLib.get_user_config_dir()) / "autostart" / AUTOSTART_NAME


def autostart_enabled(config_home=None):
    path = autostart_path(config_home)
    if not path.is_file():
        return False
    key_file = _load(path)
    with suppress(GLib.GError):
        if key_file.get_boolean(GROUP, "Hidden"):
            return False
    with suppress(GLib.GError):
        return key_file.get_boolean(GROUP, "X-GNOME-Autostart-enabled")
    return True


def set_autostart(enabled, config_home=None):
    path = autostart_path(config_home)
    if not enabled:
        with suppress(FileNotFoundError):
            path.unlink()
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("[Desktop Entry]\nType=Application\nName=Start AndroiX\nExec=androix start\n"
                    "Icon=androix\nTerminal=false\nX-GNOME-Autostart-enabled=true\n")
