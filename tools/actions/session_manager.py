# Copyright 2021 Erfan Abdi
# SPDX-License-Identifier: GPL-3.0-or-later
import logging
import os
import signal
import sys
import tools.helpers.inputcfg
import tools.config
import tools.helpers.ipc
import tools.helpers.profiles
from tools import services
import dbus
import dbus.service
import dbus.exceptions
from gi.repository import GLib
import copy

class DbusSessionManager(dbus.service.Object):
    def __init__(self, looper, bus, object_path, args):
        self.args = args
        self.looper = looper
        dbus.service.Object.__init__(self, bus, object_path)

    @dbus.service.method("id.waydro.SessionManager", in_signature='', out_signature='')
    def Stop(self):
        do_stop(self.args, self.looper)
        stop_container(quit_session=False)

    # AndroiX: lets `androix start/status/restart` read the session state without
    # blocking on binder (IPlatform.get_service() can wait for minutes).
    @dbus.service.method("id.waydro.SessionManager", in_signature='', out_signature='a{ss}')
    def GetState(self):
        return {
            "pid": str(os.getpid()),
            "headless": "true" if getattr(self.args, "headless", False) else "false",
            "android_ready": "true" if getattr(self.args, "android_ready", False) else "false",
        }

def handle_disconnect(args, looper):
    do_stop(args, looper)
    stop_container(quit_session=False)

def service(args, looper):
    bus = dbus.SessionBus()
    bus.set_exit_on_disconnect(False)
    bus.add_signal_receiver(lambda: handle_disconnect(args, looper),
                            signal_name='Disconnected',
                            dbus_interface='org.freedesktop.DBus.Local')
    _session_manager = DbusSessionManager(looper, dbus.SessionBus(), '/SessionManager', args)
    looper.run()

def is_headless(args):
    """AndroiX: a headless session has no display attached (`session start --headless`
    or ANDROIX_HEADLESS=1). Android boots, but nothing is drawn anywhere."""
    return bool(getattr(args, "headless", False)) or os.environ.get("ANDROIX_HEADLESS") == "1"

def start(args, unlocked_cb=None, background=True):
    try:
        _name = dbus.service.BusName("id.waydro.Session", dbus.SessionBus(), do_not_queue=True)
    except dbus.exceptions.NameExistsException:
        logging.error("Session is already running")
        if unlocked_cb:
            unlocked_cb()
        return

    # AndroiX Phase 9: each image profile has its own Android data directory
    try:
        tools.helpers.profiles.apply()
    except tools.helpers.profiles.ProfileError as e:
        logging.error(str(e))
        sys.exit(1)
    session = copy.copy(tools.config.session_defaults)

    args.headless = is_headless(args)
    args.android_ready = False
    session["headless"] = "true" if args.headless else "false"

    if args.headless:
        logging.info("Headless session: no display is attached (Android boots, nothing is drawn)")
    else:
        # TODO: also support WAYLAND_SOCKET?
        wayland_display = session["wayland_display"]
        if wayland_display == "None" or not wayland_display:
            logging.warning('WAYLAND_DISPLAY is not set, defaulting to "wayland-0"')
            wayland_display = session["wayland_display"] = "wayland-0"

        if os.path.isabs(wayland_display):
            wayland_socket_path = wayland_display
        else:
            xdg_runtime_dir = session["xdg_runtime_dir"]
            if xdg_runtime_dir == "None" or not xdg_runtime_dir:
                logging.error("XDG_RUNTIME_DIR is not set; please don't start an AndroiX session with 'sudo'!")
                sys.exit(1)
            wayland_socket_path = os.path.join(xdg_runtime_dir, wayland_display)
        if not os.path.exists(wayland_socket_path):
            logging.error(f"Wayland socket '{wayland_socket_path}' doesn't exist. Start AndroiX with "
                          "'androix start' (it starts the X11 bridge), or 'androix start --headless' to boot "
                          "Android without a display.")
            sys.exit(1)

        # AndroiX: tell the container whether this display can show GPU buffers. Only the AndroiX
        # bridge is asked; any other Wayland compositor supports linux-dmabuf itself.
        from tools.actions import display
        if os.path.basename(wayland_socket_path) == display.SOCKET_NAME:
            session["gpu_display"] = "dmabuf" if display.bridge_shows_gpu_buffers(args) else "none"

    waydroid_data = session["waydroid_data"]
    if not os.path.isdir(waydroid_data):
        os.makedirs(waydroid_data)

    # AndroiX: `androix start` derives the Android density from the X11 DPI and passes it here.
    dpi = os.environ.get("ANDROIX_LCD_DENSITY", "")
    if not (dpi.isdigit() and 72 <= int(dpi) <= 1000):
        dpi = tools.helpers.props.host_get(args, "ro.sf.lcd_density")
    if dpi == "":
        dpi = os.getenv("GRID_UNIT_PX")
        if dpi is not None:
            dpi = str(int(dpi) * 20)
        else:
            dpi = "0"
    session["lcd_density"] = dpi

    session["background_start"] = "true" if background else "false"

    # AndroiX: the root container service cannot read the user's settings, so they go with the session
    session["hardware_keyboard"] = tools.helpers.inputcfg.load().get("hardware-keyboard", "on")

    # AndroiX Phase 5: `androix start` passes the window mode (desktop | multi); Android reads it as
    # persist.waydroid.multi_windows. Absent = leave whatever Android has.
    wmode = os.environ.get("ANDROIX_MODE", "")
    if wmode in ("desktop", "multi"):
        session["multi_windows"] = "true" if wmode == "multi" else "false"

    mainloop = GLib.MainLoop()

    def sigint_handler(data):
        do_stop(args, mainloop)
        stop_container(quit_session=False)

    def sigusr_handler(data):
        do_stop(args, mainloop)

    GLib.unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGHUP, sigint_handler, None)
    GLib.unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGINT, sigint_handler, None)
    GLib.unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGTERM, sigint_handler, None)
    GLib.unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGUSR1, sigusr_handler, None)
    try:
        tools.helpers.ipc.DBusContainerService().Start(session)
    except dbus.DBusException as e:
        logging.debug(e)
        if e.get_dbus_name().startswith("org.freedesktop.DBus.Python"):
            logging.error(e.get_dbus_message().splitlines()[-1])
        else:
            logging.error("AndroiX container service is not listening")
        sys.exit(1)

    services.user_manager.start(args, session, unlocked_cb)
    services.clipboard_manager.start(args)
    services.notification_manager.start(args, session)
    service(args, mainloop)

def do_stop(args, looper):
    services.user_manager.stop(args)
    services.clipboard_manager.stop(args)
    services.notification_manager.stop(args)
    looper.quit()

def stop(args):
    try:
        tools.helpers.ipc.DBusSessionService().Stop()
    except dbus.DBusException:
        stop_container(quit_session=True)

def stop_container(quit_session):
    try:
        tools.helpers.ipc.DBusContainerService().Stop(quit_session)
    except dbus.DBusException:
        pass
