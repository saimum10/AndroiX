# Copyright 2021 Erfan Abdi
# SPDX-License-Identifier: GPL-3.0-or-later
#
# AndroiX (Phase 7): the host side of Android's `waydroidclipboard` binder service (older images; newer
# ones use the Wayland clipboard, which androix-bridge serves). On X11 it talks to CLIPBOARD itself
# (tools/helpers/x11clip.py); pyclip is only used when there is no X display, as upstream does.
import logging
import os
import threading
from tools.interfaces import IClipboard
from tools.helpers import clipcfg, x11clip

stopping = False


class _PyClip:
    def __init__(self):
        import pyclip                          # raises when there is no usable backend
        self._pyclip = pyclip

    def get_text(self):
        value = self._pyclip.paste()
        return value.decode("utf-8") if isinstance(value, bytes) else value

    def set_text(self, value):
        self._pyclip.copy(value)

    def close(self):
        pass


def make_backend(environ=None):
    environ = os.environ if environ is None else environ
    try:
        if environ.get("DISPLAY"):
            return x11clip.X11Clipboard(environ["DISPLAY"])
        return _PyClip()
    except Exception as e:                      # no clipboard must never stop the session
        logging.warning("Clipboard is not available: {}".format(e))
        return None


class Relay:
    """What Android's two calls do, given the user's direction setting."""

    def __init__(self, backend, mode=clipcfg.load):
        self.backend, self.mode = backend, mode
        self.from_android = ""

    def send(self, value):                      # Android copied
        try:
            if self.mode() == "off" or not value:
                return                          # an empty Android clipboard leaves the host's alone
            if len(value.encode("utf-8")) > x11clip.MAX_BYTES:
                logging.warning("Clipboard: Android's text is larger than 1 MiB; not copied")
                return
            self.from_android = value
            if self.mode() == "to-android":
                return
            # if the host already has exactly this, leave its owner (and its richer formats) alone
            if self.backend.get_text() != value:
                self.backend.set_text(value)
        except Exception as e:
            logging.debug(str(e))

    def get(self):                              # Android pastes
        try:
            mode = self.mode()
            if mode == "off":
                return ""
            if mode == "to-host":
                return self.from_android        # Android's own clipboard keeps working
            return self.backend.get_text() or ""
        except Exception as e:
            logging.debug(str(e))
        return ""


def start(args):
    global stopping
    backend = make_backend()
    if backend is None:
        return
    relay = Relay(backend)
    args.clipboard_backend = backend

    def service_thread():
        while not stopping:
            IClipboard.add_service(args, relay.send, relay.get)

    stopping = False
    args.clipboard_manager = threading.Thread(target=service_thread)
    args.clipboard_manager.start()


def stop(args):
    global stopping
    stopping = True
    try:
        if args.clipboardLoop:
            args.clipboardLoop.quit()
    except AttributeError:
        logging.debug("Clipboard service is not even started")
    backend = getattr(args, "clipboard_backend", None)
    if backend is not None:
        backend.close()
