# AndroiX (Phase 7): an Xvfb server and the independent X11 peer (xpeer.c) for the clipboard tests.
# SPDX-License-Identifier: GPL-3.0-or-later
import os
import pathlib
import subprocess
import time

from tests.test_bridge import start_xvfb

HERE = pathlib.Path(__file__).resolve().parent


class XServer:
    def __init__(self):
        self.proc, display = start_xvfb("800x600x24")
        if not self.proc:
            raise RuntimeError("Xvfb did not start")
        self.env = dict(os.environ, DISPLAY=display)
        self.env.pop("WAYLAND_DISPLAY", None)

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            self.proc.wait(timeout=10)


def build_xpeer(directory):
    exe = os.path.join(directory, "xpeer")
    r = subprocess.run(["gcc", "-std=gnu11", "-O1", "-Wall", "-o", exe, str(HERE / "xpeer.c"), "-lxcb"],
                       capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError("cannot build tests/xpeer.c:\n" + r.stderr)
    return exe


class Peer:
    def __init__(self, exe, env):
        self.exe, self.env, self.owners = exe, env, []

    def set(self, data, *flags):
        if isinstance(data, str):
            data = data.encode()
        p = subprocess.Popen([self.exe, "set", *flags], env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        p.stdin.write(data)
        p.stdin.close()
        if p.stdout.readline().strip() != b"owned":
            raise AssertionError("xpeer could not take the clipboard")
        self.owners.append(p)
        return p

    def get(self, target="UTF8_STRING"):
        r = subprocess.run([self.exe, "get", target], env=self.env, capture_output=True, timeout=10)
        return r.stdout.decode() if r.returncode == 0 else None

    def owner(self):
        r = subprocess.run([self.exe, "owner"], env=self.env, capture_output=True, text=True, timeout=10)
        return int(r.stdout)

    def wait_get(self, text, android=None, timeout=5):
        """True once CLIPBOARD reads `text`; keeps the fake Android answering meanwhile."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if android:
                android.pump(0.05)
            if self.get() == text:
                return True
        raise AssertionError("CLIPBOARD is {!r}, expected {!r}".format(self.get(), text))

    def stop(self):
        for p in self.owners:
            if p.poll() is None:
                p.kill()
            p.wait()
            p.stdout.close()
