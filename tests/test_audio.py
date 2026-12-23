# AndroiX (Phase 7): `androix audio` and `androix clipboard`. pactl/paplay/parecord are stand-in scripts
# that print what a PulseAudio server prints; no sound server is involved.
# SPDX-License-Identifier: GPL-3.0-or-later
import argparse
import importlib
import io
import json
import os
import socket
import tempfile
import types
import unittest
import wave
from unittest import mock

from tests import _engine  # noqa: F401
from tools.actions import audioctl, clipctl, display, runtime
from tools.helpers import audio, clipcfg

INFO = """Server String: unix:/run/user/1000/pulse/native
Server Name: PulseAudio (on PipeWire 1.4.2)
Default Sink: alsa_output.pci.analog-stereo
Default Source: alsa_input.pci.analog-stereo
"""


def stream(header, index, binary, buffer_us=21333, device_us=5000, corked="no", mute="no"):
    kind = "Sink" if header == "Sink Input" else "Source"
    return """{header} #{index}
\tDriver: PipeWire
\tSample Specification: s16le 2ch 48000Hz
\tCorked: {corked}
\tMute: {mute}
\tVolume: front-left: 65536 / 100% / 0.00 dB,   front-right: 65536 / 100% / 0.00 dB
\t        balance 0.00
\tBuffer Latency: {buffer_us} usec
\t{kind} Latency: {device_us} usec
\tProperties:
\t\tapplication.name = "ALSA plug-in [{binary}]"
\t\tapplication.process.binary = "{binary}"
""".format(**locals())


ANDROID = stream("Sink Input", 7, "android.hardware.audio@2.0-service")
BROWSER = stream("Sink Input", 8, "firefox-esr", mute="yes")


class Helpers(unittest.TestCase):
    def test_parse(self):
        info = audio.parse_info(INFO)
        self.assertEqual(info["Server Name"], "PulseAudio (on PipeWire 1.4.2)")
        streams = audio.parse_streams(ANDROID + "\n" + BROWSER, "Sink Input")
        self.assertEqual([s["index"] for s in streams], [7, 8])
        a, b = streams
        self.assertEqual((a["volume"], a["mute"], a["corked"]), (100, False, False))
        self.assertAlmostEqual(audio.latency_ms(a), 26.333)
        self.assertTrue(audio.is_android(a))
        self.assertFalse(audio.is_android(b))
        self.assertTrue(b["mute"])
        self.assertIsNone(audio.latency_ms(audio.parse_streams(
            stream("Source Output", 1, "x", 0, 0), "Source Output")[0]))
        self.assertEqual(audio.parse_streams("garbage\n", "Sink Input"), [])

    def test_socket_path_and_identity(self):
        self.assertEqual(audio.socket_path({"XDG_RUNTIME_DIR": "/r"}), "/r/pulse/native")
        self.assertEqual(audio.socket_path({"XDG_RUNTIME_DIR": "/r", "PULSE_RUNTIME_PATH": "/p"}), "/p/native")
        self.assertIsNone(audio.socket_path({}))
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "native")
            self.assertIsNone(audio.socket_identity(path))
            open(path, "w").close()
            self.assertIsNone(audio.socket_identity(path), "a plain file is not the server")

    def test_tone_and_peak(self):
        data = audio.tone(seconds=0.1)
        with wave.open(io.BytesIO(data)) as w:
            self.assertEqual((w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()),
                             (1, 2, 48000, 4800))
        self.assertAlmostEqual(audio.peak_dbfs(data[44:]), -12.0, delta=0.2)
        self.assertIsNone(audio.peak_dbfs(b"\0" * 100))
        self.assertIsNone(audio.peak_dbfs(b""))


class Command(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.bin = os.path.join(self.dir, "bin")
        os.makedirs(os.path.join(self.dir, "pulse"))
        os.makedirs(self.bin)
        self.sock = os.path.join(self.dir, "pulse", "native")
        self.listen()
        self.env = {"XDG_RUNTIME_DIR": self.dir, "PATH": self.bin + ":/usr/bin:/bin"}
        self.files(info=INFO, sinks=ANDROID + BROWSER, sources="")
        self.script("pactl", '''[ "$LC_ALL" = C ] && [ "$PULSE_SERVER" = "unix:{sock}" ] || exit 9
case "$*" in
  info) cat {d}/info ;;
  "list sink-inputs") cat {d}/sinks ;;
  "list source-outputs") cat {d}/sources ;;
  *) exit 1 ;;
esac''')
        self.script("paplay", 'cp "$1" {d}/played.wav')
        self.script("parecord", 'exec cat {d}/mic')
        self.lines = []
        patches = [mock.patch.object(runtime, "session_state", lambda: None),
                   mock.patch.object(runtime, "read_runtime_file", lambda: {})]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def listen(self):
        s = socket.socket(socket.AF_UNIX)
        s.bind(self.sock)
        self.addCleanup(s.close)

    def files(self, **kw):
        for name, text in kw.items():
            with open(os.path.join(self.dir, name), "w") as f:
                f.write(text)

    def script(self, name, body):
        path = os.path.join(self.bin, name)
        with open(path, "w") as f:
            f.write("#!/bin/sh\n" + body.format(d=self.dir, sock=self.sock) + "\n")
        os.chmod(path, 0o755)

    def run_cmd(self, action="status", **kw):
        args = types.SimpleNamespace(audio_action=action, seconds=kw.get("seconds", 1), mic=kw.get("mic", False),
                                     all=kw.get("all", False), json=kw.get("json", False))
        self.lines = []
        rc = audioctl.audio_command(args, out=self.lines.append, env=self.env)
        return rc, "\n".join(self.lines)

    def test_status(self):
        rc, text = self.run_cmd()
        self.assertEqual(rc, 0, text)
        self.assertIn("PipeWire 1.4.2", text)
        self.assertIn("microphone:     alsa_input.pci.analog-stereo", text)
        self.assertIn("#7", text)
        self.assertIn("latency 26 ms", text)
        self.assertNotIn("firefox", text)
        self.assertIn("recording (Android):\n  nothing", text)
        self.assertIn("firefox", self.run_cmd(all=True)[1])
        data = json.loads(self.run_cmd(json=True)[1])
        self.assertEqual([s["index"] for s in data["playback"]], [7])

    def test_status_without_a_microphone_and_after_a_server_restart(self):
        self.files(info=INFO.replace("alsa_input.pci.analog-stereo", "alsa_output.pci.analog-stereo.monitor"))
        recorded = audio.socket_identity(self.sock)
        with mock.patch.object(runtime, "session_state", lambda: {}), \
                mock.patch.object(runtime, "read_runtime_file", lambda: {"pulse_socket": recorded}):
            text = self.run_cmd()[1]
            self.assertIn("microphone:     none", text)
            self.assertNotIn("WARNING", text)
            os.unlink(self.sock)
            self.listen()                     # a new socket under the same name
            os.utime(self.sock, ns=(1, 1))
            self.assertIn("androix restart", self.run_cmd()[1])

    def test_latency(self):
        rc, text = self.run_cmd("latency")
        self.assertEqual(rc, 0, text)
        self.assertIn("min 26, average 26, max 26 ms", text)
        self.files(sinks=BROWSER)
        self.assertEqual(self.run_cmd("latency")[0], runtime.EXIT_FAIL)
        self.files(sinks=stream("Sink Input", 7, "audioserver", 0, 0))
        self.assertIn("pw-top", self.run_cmd("latency")[1])
        self.assertEqual(self.run_cmd("latency", seconds=0)[0], runtime.EXIT_FAIL)

    def test_tone_goes_to_the_same_socket(self):
        rc, text = self.run_cmd("test")
        self.assertEqual(rc, 0, text)
        with wave.open(os.path.join(self.dir, "played.wav")) as w:
            self.assertEqual(w.getframerate(), 48000)

    def test_microphone(self):
        with open(os.path.join(self.dir, "mic"), "wb") as f:
            f.write(audio.tone(seconds=0.1)[44:])
        rc, text = self.run_cmd("test", mic=True)
        self.assertEqual(rc, 0, text)
        self.assertIn("-12 dBFS", text)
        with open(os.path.join(self.dir, "mic"), "wb") as f:
            f.write(b"\0" * 1000)
        self.assertEqual(self.run_cmd("test", mic=True)[0], runtime.EXIT_FAIL)

    def test_missing_server_tools_and_errors(self):
        self.script("pactl", "echo refused >&2; exit 1")
        rc, text = self.run_cmd()
        self.assertEqual(rc, runtime.EXIT_FAIL)
        self.assertIn("refused", text)
        self.env["PATH"] = os.path.join(self.dir, "nothing")
        self.assertIn("pulseaudio-utils", self.run_cmd()[1])
        os.unlink(self.sock)
        self.assertIn("no PulseAudio socket", self.run_cmd()[1])


class Clipboard(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp.name, "XDG_RUNTIME_DIR": tmp.name})
        p.start()
        self.addCleanup(p.stop)
        self.lines, self.sent = [], []

    def run_cmd(self, mode, pid=None, stats=None):
        with mock.patch.object(display, "running_bridge_pid", lambda: pid), \
                mock.patch.object(display, "read_stats", lambda: stats):
            return clipctl.clipboard_command(types.SimpleNamespace(clip_mode=mode), out=self.lines.append,
                                             send=lambda m: self.sent.append(m) or True)

    def test_set_and_status(self):
        self.assertEqual(self.run_cmd("to-host"), 0)
        self.assertEqual((clipcfg.load(), self.sent), ("to-host", []))
        self.assertEqual(self.run_cmd("off", pid=1), 0)
        self.assertEqual(self.sent, ["set clipboard off"])
        self.assertIn("running display", self.lines[-1])
        self.run_cmd("status", pid=1, stats={"input": {"clipboard": "off", "clip_to_android": 3, "clip_to_host": 4}})
        self.assertIn("3 -> Android, 4 -> PC", self.lines[-1])

    def test_the_bridge_gets_the_setting(self):
        env = {"XDG_RUNTIME_DIR": "/r"}
        self.assertNotIn("--clipboard", display.bridge_command("/b", env, {"clipboard": "both"}))
        self.assertIn("--clipboard", display.bridge_command("/b", env, {"clipboard": "to-host"}))
        clipcfg.save("to-android")
        self.assertEqual(display.options_from_args(types.SimpleNamespace())["clipboard"], "to-android")

    def test_command_line(self):
        arguments = importlib.import_module("tools.helpers.arguments")
        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers(dest="action")
        arguments.arguments_clipboard(sub)
        arguments.arguments_audio(sub)
        self.assertEqual(parser.parse_args(["clipboard"]).clip_mode, "status")
        self.assertEqual(parser.parse_args(["clipboard", "off"]).clip_mode, "off")
        a = parser.parse_args(["audio", "latency", "--seconds", "3"])
        self.assertEqual((a.audio_action, a.seconds), ("latency", 3))
        self.assertTrue(parser.parse_args(["audio", "test", "--mic"]).mic)


if __name__ == "__main__":
    unittest.main()
