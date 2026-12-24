# AndroiX (Phase 7): a tiny Wayland client speaking the wire protocol, standing in for the image's
# hwcomposer in the clipboard tests. Only what the clipboard needs.
# SPDX-License-Identifier: GPL-3.0-or-later
import array
import os
import select
import socket
import struct
import time


def _string(s):
    b = s.encode() + b"\0"
    return struct.pack("<I", len(b)) + b + b"\0" * (-len(b) % 4)


class Android:
    def __init__(self, path, device=True):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(path)
        self.buf, self.fds = b"", []
        self.next_id = 2
        self.kind = {1: "display"}
        self.globals = {}
        self.offers = {}            # offer id -> [mimes]
        self.selections = []        # offer ids, in the order selection events came
        self.sources = {}           # source id -> {"data": bytes, "sends": [mime], "cancelled": bool}
        self.stall = False          # do not answer `send`
        self.registry = self._new("registry")
        self._send(1, 1, struct.pack("<I", self.registry))
        self.roundtrip()
        self.ddm = self._bind("wl_data_device_manager", 3)
        self.seat = self._bind("wl_seat", 5)
        self.device = None
        if device:
            self.add_device()

    def add_device(self):
        self.device = self._new("device")
        self._send(self.ddm, 1, struct.pack("<II", self.device, self.seat))
        self.roundtrip()

    def _new(self, kind):
        i, self.next_id = self.next_id, self.next_id + 1
        self.kind[i] = kind
        return i

    def _bind(self, iface, version):
        name = self.globals[iface]
        i = self._new(iface)
        self._send(self.registry, 0, struct.pack("<I", name) + _string(iface) + struct.pack("<II", version, i))
        return i

    def _send(self, obj, opcode, body=b"", fds=()):
        msg = struct.pack("<II", obj, ((8 + len(body)) << 16) | opcode) + body
        anc = [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", fds))] if fds else []
        self.sock.sendmsg([msg], anc)

    def roundtrip(self, timeout=5):
        cb = self._new("callback")
        try:
            self._send(1, 0, struct.pack("<I", cb))
        except ConnectionError:
            pass  # the server hung up first (after a protocol error); its reason is still waiting to be read
        end = time.monotonic() + timeout
        while self.kind.get(cb) == "callback":
            if not self.dispatch(end - time.monotonic()):
                raise AssertionError("no answer from the server")

    def dispatch(self, timeout):
        if not select.select([self.sock], [], [], max(0, timeout))[0]:
            return False
        data, anc, _flags, _addr = self.sock.recvmsg(65536, socket.CMSG_SPACE(16 * 4))
        if not data:
            raise AssertionError("the server closed the connection")
        for level, kind, cdata in anc:
            if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                a = array.array("i")
                a.frombytes(cdata[:len(cdata) - len(cdata) % 4])
                self.fds += list(a)
        self.buf += data
        while len(self.buf) >= 8:
            obj, so = struct.unpack_from("<II", self.buf)
            size = so >> 16
            if len(self.buf) < size:
                break
            body, self.buf = self.buf[8:size], self.buf[size:]
            self._event(obj, so & 0xffff, body)
        return True

    def pump(self, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.dispatch(end - time.monotonic())

    def wait(self, predicate, timeout=5):
        end = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() >= end:
                raise AssertionError("timed out")
            self.dispatch(min(0.1, end - time.monotonic()))

    @staticmethod
    def _str_at(body, off=0):
        n = struct.unpack_from("<I", body, off)[0]
        return body[off + 4:off + 4 + n - 1].decode(), off + 4 + (n + 3) // 4 * 4

    def _event(self, obj, op, body):
        kind = self.kind.get(obj)
        if kind == "display" and op == 0:
            _o, code = struct.unpack_from("<II", body)
            raise AssertionError("protocol error {}: {}".format(code, self._str_at(body, 8)[0]))
        if kind == "registry" and op == 0:
            name = struct.unpack_from("<I", body)[0]
            self.globals[self._str_at(body, 4)[0]] = name
        elif kind == "callback":
            self.kind[obj] = "done"
        elif kind == "device" and op == 0:
            i = struct.unpack("<I", body)[0]
            self.kind[i] = "offer"
            self.offers[i] = []
        elif kind == "device" and op == 5:
            self.selections.append(struct.unpack("<I", body)[0])
        elif kind == "offer" and op == 0:
            self.offers[obj].append(self._str_at(body)[0])
        elif kind == "source" and op == 1:
            fd = self.fds.pop(0)
            src = self.sources[obj]
            src["sends"].append(self._str_at(body)[0])
            if self.stall:
                src["held"] = fd
                return
            os.set_blocking(fd, True)
            view = memoryview(src["data"])
            try:
                while view:
                    view = view[os.write(fd, view):]
            except BrokenPipeError:
                pass
            os.close(fd)
        elif kind == "source" and op == 2:
            self.sources[obj]["cancelled"] = True

    # -- what an app does
    def copy(self, data, mimes=("text/plain;charset=utf-8", "text/plain")):
        """Android puts something on its clipboard."""
        sid = self._new("source")
        self.sources[sid] = {"data": data.encode() if isinstance(data, str) else data, "sends": [],
                             "cancelled": False}
        self._send(self.ddm, 0, struct.pack("<I", sid))
        for m in mimes:
            self._send(sid, 0, _string(m))
        self._send(self.device, 1, struct.pack("<II", sid, 1))
        return sid

    def read_offer(self, offer, mime="text/plain;charset=utf-8", timeout=5):
        r, w = os.pipe()
        self._send(offer, 1, _string(mime), fds=[w])
        os.close(w)
        out, end = b"", time.monotonic() + timeout
        try:
            while time.monotonic() < end:
                if select.select([r], [], [], 0.05)[0]:
                    part = os.read(r, 65536)
                    if not part:
                        return out.decode()
                    out += part
            raise AssertionError("the offer was never finished")
        finally:
            os.close(r)

    def paste(self):
        return self.read_offer(self.selections[-1])

    def close(self):
        for s in self.sources.values():
            if "held" in s:
                os.close(s.pop("held"))
        for fd in self.fds:
            os.close(fd)
        self.sock.close()
