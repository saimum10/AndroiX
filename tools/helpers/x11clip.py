# AndroiX (Phase 7): the X11 CLIPBOARD from Python, with libX11 through ctypes (no xclip, no pyclip).
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Used by the session's clipboard service (older Android images). One thread owns the Display; it
# serves whoever pastes what we put there, for as long as the session runs. Text only.
#
# Why not pyclip: it picks wl-clipboard whenever WAYLAND_DISPLAY is set, and in an AndroiX session that
# names the bridge's private socket, not a desktop.
import ctypes
import ctypes.util
import logging
import os
import queue
import select
import threading
import time

MAX_BYTES = 1024 * 1024
_Atom = _Window = _Time = ctypes.c_ulong
_Display = ctypes.c_void_p

_PROPERTY_NOTIFY, _SELECTION_CLEAR, _SELECTION_REQUEST, _SELECTION_NOTIFY = 28, 29, 30, 31
_PROPERTY_CHANGE_MASK = 1 << 22
_PROPERTY_NEW_VALUE, _PROPERTY_DELETE = 0, 1
_REPLACE, _APPEND = 0, 2
_XA_ATOM, _XA_INTEGER, _XA_STRING = 4, 19, 31


class ClipboardError(RuntimeError):
    pass


class _Head(ctypes.Structure):
    _fields_ = [("type", ctypes.c_int), ("serial", ctypes.c_ulong), ("send_event", ctypes.c_int),
                ("display", _Display)]


class _Request(ctypes.Structure):
    _fields_ = _Head._fields_ + [("owner", _Window), ("requestor", _Window), ("selection", _Atom),
                                 ("target", _Atom), ("property", _Atom), ("time", _Time)]


class _Notify(ctypes.Structure):
    _fields_ = _Head._fields_ + [("requestor", _Window), ("selection", _Atom), ("target", _Atom),
                                 ("property", _Atom), ("time", _Time)]


class _Clear(ctypes.Structure):
    _fields_ = _Head._fields_ + [("window", _Window), ("selection", _Atom), ("time", _Time)]


class _Property(ctypes.Structure):
    _fields_ = _Head._fields_ + [("window", _Window), ("atom", _Atom), ("time", _Time), ("state", ctypes.c_int)]


class _Event(ctypes.Union):
    _fields_ = [("type", ctypes.c_int), ("request", _Request), ("notify", _Notify), ("clear", _Clear),
                ("prop", _Property), ("pad", ctypes.c_long * 24)]


_ERROR_HANDLER = ctypes.CFUNCTYPE(ctypes.c_int, _Display, ctypes.c_void_p)
_IO_EXIT_HANDLER = ctypes.CFUNCTYPE(None, _Display, ctypes.c_void_p)
# A window that vanished while we answer it must not end the process (Xlib's default handler exits).
_ignore_errors = _ERROR_HANDLER(lambda _d, _e: 0)
_IO_HANDLER = ctypes.CFUNCTYPE(ctypes.c_int, _Display)
# A lost connection: say nothing here; what matters is the exit handler set per display below.
_quiet_io = _IO_HANDLER(lambda _d: 0)


def _load():
    name = ctypes.util.find_library("X11") or "libX11.so.6"
    x = ctypes.CDLL(name)
    P = ctypes.POINTER
    sig = {
        "XOpenDisplay": (_Display, [ctypes.c_char_p]),
        "XCloseDisplay": (ctypes.c_int, [_Display]),
        "XDefaultRootWindow": (_Window, [_Display]),
        "XCreateSimpleWindow": (_Window, [_Display, _Window, ctypes.c_int, ctypes.c_int, ctypes.c_uint,
                                          ctypes.c_uint, ctypes.c_uint, ctypes.c_ulong, ctypes.c_ulong]),
        "XInternAtom": (_Atom, [_Display, ctypes.c_char_p, ctypes.c_int]),
        "XSelectInput": (ctypes.c_int, [_Display, _Window, ctypes.c_long]),
        "XSetSelectionOwner": (ctypes.c_int, [_Display, _Atom, _Window, _Time]),
        "XGetSelectionOwner": (_Window, [_Display, _Atom]),
        "XConvertSelection": (ctypes.c_int, [_Display, _Atom, _Atom, _Atom, _Window, _Time]),
        "XChangeProperty": (ctypes.c_int, [_Display, _Window, _Atom, _Atom, ctypes.c_int, ctypes.c_int,
                                           ctypes.c_void_p, ctypes.c_int]),
        "XDeleteProperty": (ctypes.c_int, [_Display, _Window, _Atom]),
        "XGetWindowProperty": (ctypes.c_int, [_Display, _Window, _Atom, ctypes.c_long, ctypes.c_long,
                                              ctypes.c_int, _Atom, P(_Atom), P(ctypes.c_int), P(ctypes.c_ulong),
                                              P(ctypes.c_ulong), P(ctypes.c_void_p)]),
        "XSendEvent": (ctypes.c_int, [_Display, _Window, ctypes.c_int, ctypes.c_long, P(_Event)]),
        "XPending": (ctypes.c_int, [_Display]),
        "XNextEvent": (ctypes.c_int, [_Display, P(_Event)]),
        "XFlush": (ctypes.c_int, [_Display]),
        "XFree": (ctypes.c_int, [ctypes.c_void_p]),
        "XConnectionNumber": (ctypes.c_int, [_Display]),
        "XMaxRequestSize": (ctypes.c_long, [_Display]),
        "XExtendedMaxRequestSize": (ctypes.c_long, [_Display]),
        "XSetErrorHandler": (ctypes.c_void_p, [_ERROR_HANDLER]),
        "XSetIOErrorHandler": (ctypes.c_void_p, [_IO_HANDLER]),
    }
    for fn, (res, args) in sig.items():
        f = getattr(x, fn)
        f.restype, f.argtypes = res, args
    return x


class X11Clipboard:
    """get_text() / set_text() are safe to call from any thread."""

    def __init__(self, display=None, timeout=1.0, max_bytes=MAX_BYTES, chunk=None):
        try:
            self._x = _load()
        except (OSError, AttributeError) as e:
            raise ClipboardError("cannot load libX11: {}".format(e))
        name = display or os.environ.get("DISPLAY")
        if not name:
            raise ClipboardError("DISPLAY is not set")
        self._x.XSetErrorHandler(_ignore_errors)
        self._d = self._x.XOpenDisplay(name.encode())
        if not self._d:
            raise ClipboardError("cannot open X display {}".format(name))
        self.timeout, self.max_bytes = timeout, max_bytes
        self.broken = False
        # by default Xlib ends the whole process when the X server goes away; the session must survive that
        self._io_exit = _IO_EXIT_HANDLER(lambda _d, _u: setattr(self, "broken", True))
        if hasattr(self._x, "XSetIOErrorExitHandler"):
            self._x.XSetIOErrorHandler(_quiet_io)
            self._x.XSetIOErrorExitHandler.restype = None
            self._x.XSetIOErrorExitHandler.argtypes = [_Display, _IO_EXIT_HANDLER, ctypes.c_void_p]
            self._x.XSetIOErrorExitHandler(self._d, self._io_exit, None)
        root = self._x.XDefaultRootWindow(self._d)
        self._win = self._x.XCreateSimpleWindow(self._d, root, -10, -10, 1, 1, 0, 0, 0)
        self._x.XSelectInput(self._d, self._win, _PROPERTY_CHANGE_MASK)
        def atom(n):
            return self._x.XInternAtom(self._d, n.encode(), 0)
        self._clipboard, self._utf8, self._targets = atom("CLIPBOARD"), atom("UTF8_STRING"), atom("TARGETS")
        self._text, self._text_utf8 = atom("TEXT"), atom("text/plain;charset=utf-8")
        self._text_plain, self._incr = atom("text/plain"), atom("INCR")
        self._props = [atom("ANDROIX_CLIPBOARD_{}".format(i)) for i in range(4)]
        self._n = 0
        # largest property written in one request (the X limit is in 4-byte units)
        size = self._x.XExtendedMaxRequestSize(self._d) or self._x.XMaxRequestSize(self._d)
        self._chunk = chunk or min(size * 4 - 100, 1 << 18)
        self._owned = None                # bytes, while CLIPBOARD is ours
        self._sending = {}                # (requestor, property) -> [type, remaining bytes]
        self._jobs = queue.Queue()
        self._wake_r, self._wake_w = os.pipe()
        os.set_blocking(self._wake_w, False)
        self._closing = False
        self._x.XFlush(self._d)
        self._thread = threading.Thread(target=self._run, name="androix-clipboard", daemon=True)
        self._thread.start()

    # -- public ------------------------------------------------------------------------------
    def get_text(self):
        """The clipboard text, or None (empty, not text, too large, no answer)."""
        return self._call(self._do_get)

    def set_text(self, text):
        try:
            data = text.encode("utf-8")
        except (UnicodeError, AttributeError):
            return False
        if len(data) > self.max_bytes:
            return False
        return bool(self._call(lambda: self._do_set(data)))

    def close(self):
        if self._closing:
            return
        self._closing = True
        self._wake()
        self._thread.join(5)
        if not self._thread.is_alive():
            if not self.broken:
                self._x.XCloseDisplay(self._d)
            os.close(self._wake_r)
            os.close(self._wake_w)

    # -- thread ------------------------------------------------------------------------------
    def _wake(self):
        try:
            os.write(self._wake_w, b".")
        except OSError:
            pass

    def _call(self, fn):
        if self._closing or self.broken:
            return None
        done, box = threading.Event(), []
        self._jobs.put((fn, done, box))
        self._wake()
        done.wait(self.timeout * 3 + 2)
        return box[0] if box else None

    def _run(self):
        fd = self._x.XConnectionNumber(self._d)
        while not self._closing and not self.broken:
            self._drain()
            while not self._jobs.empty():
                fn, done, box = self._jobs.get()
                try:
                    box.append(fn())
                except Exception:
                    logging.exception("clipboard")
                done.set()
            if self.broken:
                break
            self._x.XFlush(self._d)
            if self._x.XPending(self._d):
                continue
            ready = select.select([fd, self._wake_r], [], [], 1.0)[0]
            if self._wake_r in ready:
                os.read(self._wake_r, 4096)
        while not self._jobs.empty():
            self._jobs.get()[1].set()

    def _drain(self):
        ev = _Event()
        while not self.broken and self._x.XPending(self._d):
            self._x.XNextEvent(self._d, ctypes.byref(ev))
            self._handle(ev)

    def _wait(self, match):
        """Handle events until match(ev) is true; None on timeout. Returns a copy of the event."""
        ev = _Event()
        fd = self._x.XConnectionNumber(self._d)
        end = time.monotonic() + self.timeout
        while not self.broken:
            while self._x.XPending(self._d):
                self._x.XNextEvent(self._d, ctypes.byref(ev))
                if match(ev):
                    return _Event.from_buffer_copy(ev)
                self._handle(ev)
            left = end - time.monotonic()
            if left <= 0:
                return None
            select.select([fd], [], [], left)
        return None

    def _handle(self, ev):
        if ev.type == _SELECTION_REQUEST:
            self._serve(ev.request)
        elif ev.type == _SELECTION_CLEAR:
            if ev.clear.window == self._win and ev.clear.selection == self._clipboard:
                self._owned = None
        elif ev.type == _PROPERTY_NOTIFY and ev.prop.state == _PROPERTY_DELETE:
            key = (ev.prop.window, ev.prop.atom)
            job = self._sending.get(key)
            if job:
                part, job[1] = job[1][:self._chunk], job[1][self._chunk:]
                self._put(key[0], key[1], job[0], part)
                if not part:
                    del self._sending[key]

    def _put(self, window, prop, kind, data, mode=_REPLACE):
        self._x.XChangeProperty(self._d, window, prop, kind, 8, mode, data, len(data))

    def _put_longs(self, window, prop, kind, values):
        array = (ctypes.c_ulong * len(values))(*values)          # format 32 is passed as C longs
        self._x.XChangeProperty(self._d, window, prop, kind, 32, _REPLACE, array, len(values))

    def _serve(self, r):
        answer = _Event()
        n = answer.notify
        n.type, n.requestor, n.selection, n.target, n.time = (_SELECTION_NOTIFY, r.requestor, r.selection,
                                                              r.target, r.time)
        n.property = 0
        prop = r.property or r.target
        data = self._owned
        if data is not None and r.selection == self._clipboard:
            if r.target == self._targets:
                self._put_longs(r.requestor, prop, _XA_ATOM, [self._targets, self._utf8, self._text_utf8,
                                                              self._text_plain, self._text, _XA_STRING])
                n.property = prop
            elif r.target in (self._utf8, self._text_utf8, self._text_plain, self._text, _XA_STRING):
                kind = self._utf8 if r.target == self._text else r.target
                if r.target == _XA_STRING:
                    data = data.decode("utf-8").encode("latin-1", "replace")
                if len(data) > self._chunk and r.requestor != self._win:
                    self._x.XSelectInput(self._d, r.requestor, _PROPERTY_CHANGE_MASK)
                    self._sending[(r.requestor, prop)] = [kind, data]
                    self._put_longs(r.requestor, prop, self._incr, [len(data)])
                else:
                    self._put(r.requestor, prop, kind, data)
                n.property = prop
        self._x.XSendEvent(self._d, r.requestor, 0, 0, ctypes.byref(answer))
        self._x.XFlush(self._d)

    def _read_property(self, prop):
        """(type, bytes) of our window's property, deleting it; None if too large or not bytes."""
        kind, fmt, n, after, data = (_Atom(), ctypes.c_int(), ctypes.c_ulong(), ctypes.c_ulong(),
                                     ctypes.c_void_p())
        status = self._x.XGetWindowProperty(self._d, self._win, prop, 0, self.max_bytes // 4 + 1, 1, 0,
                                            ctypes.byref(kind), ctypes.byref(fmt), ctypes.byref(n),
                                            ctypes.byref(after), ctypes.byref(data))
        try:
            if status != 0 or after.value:
                self._x.XDeleteProperty(self._d, self._win, prop)
                return None
            if kind.value == self._incr:
                return kind.value, b""
            if n.value and fmt.value != 8:
                return None
            return kind.value, ctypes.string_at(data, n.value) if n.value else b""
        finally:
            if data:
                self._x.XFree(data)

    def _convert(self, target):
        self._n = (self._n + 1) % len(self._props)
        prop = self._props[self._n]
        self._x.XDeleteProperty(self._d, self._win, prop)
        self._x.XConvertSelection(self._d, self._clipboard, target, prop, self._win, 0)
        ev = self._wait(lambda e: e.type == _SELECTION_NOTIFY and e.notify.requestor == self._win
                        and e.notify.target == target and e.notify.property in (0, prop))
        if ev is None or not ev.notify.property:
            return ev is None, None            # (gave no answer, no data)
        got = self._read_property(prop)
        self._x.XFlush(self._d)
        if got is None:
            return False, None
        kind, data = got
        if kind != self._incr:
            return False, data
        parts, size = [], 0
        while True:
            if not self._wait(lambda e: e.type == _PROPERTY_NOTIFY and e.prop.window == self._win
                              and e.prop.atom == prop and e.prop.state == _PROPERTY_NEW_VALUE):
                return False, None
            got = self._read_property(prop)
            self._x.XFlush(self._d)
            if got is None:
                return False, None
            if not got[1]:
                return False, b"".join(parts)
            parts.append(got[1])
            size += len(got[1])
            if size > self.max_bytes:
                return False, None

    def _do_get(self):
        if self._owned is not None:
            return self._owned.decode("utf-8")
        if not self._x.XGetSelectionOwner(self._d, self._clipboard):
            return None
        silent, data = self._convert(self._utf8)
        latin1 = False
        if data is None and not silent:
            latin1, (silent, data) = True, self._convert(_XA_STRING)
        if data is None or len(data) > self.max_bytes:
            return None
        try:
            text = data.decode("latin-1" if latin1 else "utf-8").rstrip("\0")
        except UnicodeError:
            return None
        return text if text and "\0" not in text else None

    def _do_set(self, data):
        self._owned = data
        self._x.XSetSelectionOwner(self._d, self._clipboard, self._win, 0)
        ours = self._x.XGetSelectionOwner(self._d, self._clipboard) == self._win
        if not ours:
            self._owned = None
        return ours
