# Copyright 2021 Oliver Smith
# SPDX-License-Identifier: GPL-3.0-or-later
# PYTHON_ARGCOMPLETE_OK
import sys
import logging
import os
import traceback

from . import config

# AndroiX: the engine needs python3-dbus, python3-gi and python3-gbinder. When one of them is
# missing, `androix doctor` must still run and say what to install, so these imports are guarded.
try:
    import dbus.mainloop.glib
    import dbus
    import dbus.exceptions

    from . import actions
    from . import helpers
    from .helpers import logging as tools_logging
    from . import doctor
    _engine_import_error = None
except (ImportError, ValueError) as _e:
    _engine_import_error = _e

def engine_unavailable(argv):
    if argv[:1] == ["doctor"]:
        from . import doctor
        return doctor.main(argv[1:])
    print("AndroiX cannot start: a required Python module is missing ({}).".format(_engine_import_error))
    print("Run 'androix doctor' to see everything that is missing, "
          "or scripts/install-deps-debian13.sh --runtime.")
    return 1

def prep_args(args):
    args.cache = {}
    args.work = config.defaults["work"]
    args.config = args.work + "/waydroid.cfg"
    args.log = args.work + "/waydroid.log"
    args.sudo_timer = True
    args.timeout = 1800

def main():
    def actionNeedRoot(action):
        if os.geteuid() != 0:
            raise RuntimeError(
                "Action \"{}\" needs root access, run: sudo androix {}".format(
                    action, " ".join(sys.argv[1:])))

    if _engine_import_error is not None:
        return engine_unavailable(sys.argv[1:])

    # Wrap everything to display nice error messages
    args = None
    rc = 0
    try:
        # Parse arguments, set up logging
        args = helpers.arguments()
        prep_args(args)

        if os.geteuid() == 0:
            if not os.path.exists(args.work):
                os.mkdir(args.work)
        elif not os.path.exists(args.log):
            args.log = "/tmp/tools.log"

        tools_logging.init(args)

        # AndroiX (Phase 9): point the engine at the active image profile
        try:
            helpers.profiles.apply()
        except helpers.profiles.ProfileError as e:
            logging.warning("Profiles: {}".format(e))     # start/switch check again and refuse

        dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
        dbus.mainloop.glib.threads_init()

        if args.action is None:
            args.action = "first-launch"

        # Opened from the app menu (no terminal): a printed message would be invisible,
        # so show the first-time setup window and start once it has finished.
        if args.action == "start" and not actions.initializer.is_initialized(args) and \
                os.environ.get("DISPLAY") and not sys.stdout.isatty():
            actions.remote_init_client(args)

        if not actions.initializer.is_initialized(args) and \
                args.action not in ("init", "container", "first-launch", "log", "bugreport", "doctor", "display", "show", "mode", "windows", "input", "clipboard", "drop", "usb", "audio", "manager", "desktop") \
                and not (args.action == "app" and args.subaction in ("open", "set-default-handler", "info")):
            print('AndroiX is not initialized, run "androix init"')
            return 0

        if args.action == "init":
            if args.client:
                actions.remote_init_client(args)
            else:
                actionNeedRoot(args.action)
                actions.init(args)
        elif args.action == "upgrade":
            actionNeedRoot(args.action)
            actions.upgrade(args)
        elif args.action == "session":
            if args.subaction == "start":
                # AndroiX: `androix start` / the desktop unit set ANDROIX_SHOW_FULL_UI=1 so that Android draws
                # its full UI (what `show-full-ui` does) as soon as it has booted.
                show_ui = os.environ.get("ANDROIX_SHOW_FULL_UI") == "1" and \
                    not actions.session_manager.is_headless(args)
                actions.session_manager.start(
                    args, unlocked_cb=(lambda: actions.app_manager.showFullUINow(args)) if show_ui else None)
            elif args.subaction == "stop":
                actions.session_manager.stop(args)
            else:
                logging.info(
                    "Run waydroid {} -h for usage information.".format(args.action))
        elif args.action == "container":
            actionNeedRoot(args.action)
            if args.subaction == "start":
                actions.container_manager.start(args)
            elif args.subaction == "stop":
                actions.container_manager.stop(args)
            elif args.subaction == "restart":
                actions.container_manager.restart(args)
            elif args.subaction == "freeze":
                actions.container_manager.freeze(args)
            elif args.subaction == "unfreeze":
                actions.container_manager.unfreeze(args)
            else:
                logging.info(
                    "Run waydroid {} -h for usage information.".format(args.action))
        elif args.action == "app":
            # AndroiX (Phase 8): launch/intent stay upstream's; the rest is in actions.appctl
            if args.subaction == "launch":
                actions.app_manager.launch(args)
            elif args.subaction == "intent":
                actions.app_manager.intent(args)
            elif args.subaction == "open":
                rc = actions.appctl.open_apks(args, initialized=actions.initializer.is_initialized(args))
            else:
                rc = actions.appctl.dispatch(args)
        elif args.action == "profile":
            rc = actions.profilectl.profile_command(args)
        elif args.action == "manager":
            from .gui import app as manager_app
            rc = manager_app.run()
        elif args.action == "desktop":
            from .actions import desktopctl
            rc = desktopctl.desktop_command(args)
        elif args.action == "settings":
            rc = actions.appctl.settings_command(args)
        elif args.action == "launcher":
            rc = actions.appctl.launcher_command(args)
        elif args.action == "prop":
            if args.subaction == "get":
                actions.prop.get(args)
            elif args.subaction == "set":
                actions.prop.set(args)
            else:
                logging.info(
                    "Run waydroid {} -h for usage information.".format(args.action))
        elif args.action == "shell":
            actionNeedRoot(args.action)
            helpers.lxc.shell(args)
        elif args.action == "logcat":
            actionNeedRoot(args.action)
            helpers.lxc.logcat(args)
        elif args.action == "show-full-ui":
            actions.app_manager.showFullUI(args)
        elif args.action == "first-launch":
            if not actions.initializer.is_initialized(args):
                actions.remote_init_client(args)
            if actions.initializer.is_initialized(args):
                actions.app_manager.showFullUI(args)
        elif args.action == "status":
            rc = actions.runtime.print_status(args)
        elif args.action == "start":
            rc = actions.runtime.start(args)
        elif args.action == "stop":
            rc = actions.runtime.stop(args)
        elif args.action == "restart":
            rc = actions.runtime.restart(args)
        elif args.action == "doctor":
            rc = doctor.run(args)
        elif args.action == "show":
            rc = actions.display.show(args)
        elif args.action == "mode":
            rc = actions.windows.mode_command(args)
        elif args.action == "input":
            rc = actions.inputctl.input_command(args)
        elif args.action == "clipboard":
            rc = actions.clipctl.clipboard_command(args)
        elif args.action == "drop":
            rc = actions.dropctl.drop_command(args)
        elif args.action == "usb":
            rc = actions.usbctl.usb_command(args)
        elif args.action == "audio":
            rc = actions.audioctl.audio_command(args)
        elif args.action == "windows":
            rc = actions.windows.windows_command(args)
        elif args.action == "display":
            rc = actions.display.dispatch(args)
        elif args.action == "adb":
            if args.subaction == "connect":
                helpers.net.adb_connect(args)
            elif args.subaction == "disconnect":
                helpers.net.adb_disconnect(args)
            else:
                logging.info("Run waydroid {} -h for usage information.".format(args.action))
        elif args.action == "log":
            log_path = actions.runtime.session_log_path() if args.session_log else args.log
            if args.session_log and not os.path.exists(log_path):
                print("No session log yet ({}); it is created by 'androix start'.".format(log_path))
            else:
                if args.clear_log:
                    helpers.run.user(args, ["truncate", "-s", "0", log_path])
                try:
                    if args.no_follow:
                        helpers.run.user(
                            args, ["tail", "-n", args.lines, log_path], output="stdout")
                    else:
                        helpers.run.user(
                            args, ["tail", "-n", args.lines, "-F", log_path], output="tui")
                except KeyboardInterrupt:
                    pass
        elif args.action == "bugreport":
            actions.bugreport(args)
        else:
            logging.info("Run waydroid -h for usage information.")

        #logging.info("Done")
        return rc

    except KeyboardInterrupt:
        print("\nAborted.")
        return 1
    except Exception as e:
        # Dump log to stdout when args (and therefore logging) init failed
        if not args:
            logging.getLogger().setLevel(logging.DEBUG)

        logging.info("ERROR: " + str(e))
        logging.info("See also: <https://github.com/waydroid>")
        logging.debug(traceback.format_exc())

        if args and args.details_to_stdout:
            return 1

        # Hints about the log file (print to stdout only)
        log_hint = "Run 'androix log' for details."
        if not args or not os.path.exists(args.log) or not args.action == "container":
            log_hint = ("Use '--details-to-stdout' to get more details:\n"
                         f"  {sys.argv[0]} --details-to-stdout {' '.join(sys.argv[1:])}")
        print(log_hint)
        return 1


if __name__ == "__main__":
    sys.exit(main())
