# Copyright 2021 Erfan Abdi
# SPDX-License-Identifier: GPL-3.0-or-later
import logging
import threading
import tools.config
import tools.helpers.net
from tools.helpers import desktop
from pathlib import Path
from contextlib import suppress
from tools.interfaces import IUserMonitor
from tools.interfaces import IPlatform
from gi.repository import GLib

stopping = False


def start(args, session, unlocked_cb=None):

    apps_dir = Path(session["xdg_data_home"]) / "applications"
    apps_dir.mkdir(0o700, parents=True, exist_ok=True)

    waydroid_user_state_dir = Path(session["waydroid_user_state"])
    waydroid_data_icons_dir = Path(session["waydroid_data"]) / "icons"

    def glib_key_file_get_string_list(key_file, group, key):
        try:
            return key_file.get_string_list(group, key)
        except GLib.GError:
            return []

    # Migrate waydroid user configs after upgrade
    def user_migration():
        if not any(apps_dir.glob('waydroid.*.desktop')):
            # first ever run, no need to migrate
            return

        migrated_main_path = waydroid_user_state_dir / ".migrated-main-desktop-file"
        if not migrated_main_path.exists():
            main_app_path = apps_dir / "Waydroid.desktop"
            main_app_path.unlink(missing_ok=True)
            migrated_main_path.touch()

        migrated_apps_path = waydroid_user_state_dir / ".migrated-app-settings-desktop-action"
        if not migrated_apps_path.exists():
            for app in apps_dir.glob("waydroid.*.desktop"):
                with suppress(GLib.GError):
                    desktop_file = GLib.KeyFile()
                    flags = GLib.KeyFileFlags.KEEP_COMMENTS | GLib.KeyFileFlags.KEEP_TRANSLATIONS
                    desktop_file.load_from_file(str(app), flags)
                    with suppress(GLib.GError):
                        desktop_file.remove_group("Desktop Action app_settings")
                    with suppress(GLib.GError, ValueError):
                        actions = glib_key_file_get_string_list(desktop_file, "Desktop Entry", "Actions")
                        actions.remove("app_settings")
                        desktop_file.set_string_list("Desktop Entry", "Actions", actions)
                    desktop_file.save_to_file(str(app))
            migrated_apps_path.touch()

    # AndroiX (Phase 10): the entries themselves are written by tools.helpers.desktop
    def updateDesktopFile(appInfo):
        try:
            desktop.update_entry(apps_dir, waydroid_data_icons_dir, appInfo)
        except (OSError, GLib.GError) as e:
            logging.warning("desktop entry: {}".format(e))

    def userUnlocked(uid):
        cfg = tools.config.load(args)
        logging.info("Android with user {} is ready".format(uid))
        args.android_ready = True  # AndroiX: reported by SessionManager.GetState()

        user_migration()

        if cfg["waydroid"]["auto_adb"] == "True":
            with suppress(RuntimeError):
                tools.helpers.net.adb_connect(args)

        platformService = IPlatform.get_service(args)
        if platformService:
            desktop.sync(apps_dir, waydroid_data_icons_dir, platformService.getAppsInfo())
        if unlocked_cb:
            unlocked_cb()

    def packageStateChanged(mode, packageName, uid):
        platformService = IPlatform.get_service(args)
        if platformService:
            if mode == IUserMonitor.PACKAGE_REMOVED:
                desktop.remove_entry(apps_dir, packageName)
            else:
                updateDesktopFile(platformService.getAppInfo(packageName))

    def service_thread():
        while not stopping:
            IUserMonitor.add_service(args, userUnlocked, packageStateChanged)

    global stopping
    stopping = False
    args.user_manager = threading.Thread(target=service_thread)
    args.user_manager.start()


def stop(args):
    global stopping
    stopping = True
    try:
        if args.userMonitorLoop:
            args.userMonitorLoop.quit()
    except AttributeError:
        logging.debug("UserMonitor service is not even started")
