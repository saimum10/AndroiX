# AndroiX: bridge/src/dmabuf.c (zwp_linux_dmabuf_v1) with real libwayland. tests/_wl_wire.py's wire code
# plays the hwcomposer; the harness uses the "mmap" test backend, so this needs no GPU and says nothing
# about GBM.
# SPDX-License-Identifier: GPL-3.0-or-later
import os
import pathlib
import select
import socket
import struct
import subprocess
import tempfile
import time
import unittest

from tests._wl_wire import Android, _string

ROOT = pathlib.Path(__file__).resolve().parents[1]


def fourcc(text):
    return struct.unpack("<I", text.encode())[0]


def find_harness():
    for p in (os.environ.get("ANDROIX_DMABUF_HARNESS"), str(ROOT / "build/bridge/androix-dmabuf-harness")):
        if p and os.access(p, os.X_OK):
            return p
    return None


class Composer(Android):
    def __init__(self, path):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(path)
        self.buf, self.fds = b"", []
        self.next_id, self.kind, self.globals, self.sources = 2, {1: "display"}, {}, {}
        self.formats, self.events = set(), []
        self.registry = self._new("registry")
        self._send(1, 1, struct.pack("<I", self.registry))
        self.roundtrip()
        self.dmabuf = self._bind("zwp_linux_dmabuf_v1", 3)
        self.roundtrip()

    def _event(self, obj, op, body):
        kind = self.kind.get(obj)
        if kind == "zwp_linux_dmabuf_v1":
            self.formats.add(struct.unpack_from("<I", body)[0])
        elif kind == "params":
            self.events.append((obj, ("created", "failed")[op]))
        else:
            super()._event(obj, op, body)

    def buffer(self, data, width, height, stride, fmt, flags=0, immed=True):
        params = self._new("params")
        self._send(self.dmabuf, 1, struct.pack("<I", params))
        fd = os.memfd_create("fake-dmabuf")
        try:
            os.write(fd, data)
            self._send(params, 1, struct.pack("<IIIII", 0, 0, stride, 0, 0), fds=[fd])
        finally:
            os.close(fd)
        if immed:
            wl_buffer = self._new("buffer")
            self._send(params, 3, struct.pack("<IiiII", wl_buffer, width, height, fmt, flags))
        else:
            self._send(params, 2, struct.pack("<iiII", width, height, fmt, flags))
        return params


@unittest.skipUnless(find_harness(), "needs `make bridge` (androix-dmabuf-harness)")
class Dmabuf(unittest.TestCase):
    def setUp(self):
        run = tempfile.TemporaryDirectory()
        self.addCleanup(run.cleanup)
        env = dict(os.environ, XDG_RUNTIME_DIR=run.name)
        self.h = subprocess.Popen([find_harness(), "dmabuf-test"], env=env, stdout=subprocess.PIPE, bufsize=0)
        self.addCleanup(self._stop)
        self.assertEqual(self._line(), "ready")
        self.c = Composer(os.path.join(run.name, "dmabuf-test"))
        self.addCleanup(self.c.close)

    def _stop(self):
        self.assertIsNone(self.h.poll(), "the harness crashed")
        self.h.terminate()
        self.h.wait(timeout=5)
        self.h.stdout.close()

    def _line(self, timeout=5):
        self.assertTrue(select.select([self.h.stdout], [], [], timeout)[0], "harness silent")
        return self.h.stdout.readline().decode().strip()

    def test_android_formats_are_offered_and_converted(self):
        for name in ("AR24", "XR24", "AB24", "XB24", "RG16"):
            self.assertIn(fourcc(name), self.c.formats)
        self.c.buffer(bytes((0x11, 0x22, 0x33, 0x44, 0x55, 0x66, 0x77, 0x88)), 2, 1, 8, fourcc("AB24"))
        self.c.roundtrip()
        self.assertEqual(self._line(), "buffer 2x1 usable=1 44112233 88556677")

    def test_create_answers_created(self):
        params = self.c.buffer(bytes(16), 2, 2, 8, fourcc("XR24"), immed=False)
        self.c.roundtrip()
        self.assertIn((params, "created"), self.c.events)

    def test_an_unusable_buffer_is_not_fatal(self):
        bad = [self.c.buffer(bytes(16), 2, 2, 8, fourcc("NV12")),          # format
               self.c.buffer(bytes(8), 2, 2, 8, fourcc("XR24")),           # fd too small
               self.c.buffer(bytes(16), 2, 2, 4, fourcc("XR24"))]          # stride too small
        self.c.roundtrip()                                                  # raises on a protocol error
        for params in bad:
            self.assertIn((params, "failed"), self.c.events)
            self.assertIn("usable=0", self._line())

    def test_bad_dimensions_are_a_protocol_error(self):
        self.c.buffer(bytes(16), -1, -1, 8, fourcc("XR24"))
        with self.assertRaisesRegex(AssertionError, "protocol error 5"):
            self.c.roundtrip()

    def test_using_params_twice_is_a_protocol_error(self):
        params = self.c.buffer(bytes(16), 2, 2, 8, fourcc("XR24"))
        self.c._send(params, 2, struct.pack("<iiII", 2, 2, fourcc("XR24"), 0))
        with self.assertRaisesRegex(AssertionError, "protocol error 0"):
            self.c.roundtrip()


if __name__ == "__main__":
    unittest.main()
