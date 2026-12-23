# AndroiX (Phase 7): sound -- pure helpers around the host's PulseAudio server (PipeWire-pulse on Debian 13).
# SPDX-License-Identifier: GPL-3.0-or-later
#
# AndroiX does not touch the audio path: the container gets the host's PulseAudio socket, and the image's
# audio HAL plays and records through it (ALSA "pulse" device). These helpers only look at that.
import array
import math
import os
import re
import stat
import struct
import sys

# what the image's audio HAL process may be called in the server's stream list
ANDROID_BINARIES = ("android.hardware.audio", "audioserver")


def socket_path(env):
    """The socket the engine hands to the container (tools/config: PULSE_RUNTIME_PATH, else XDG)."""
    base = env.get("PULSE_RUNTIME_PATH")
    if not base:
        runtime = env.get("XDG_RUNTIME_DIR")
        if not runtime:
            return None
        base = os.path.join(runtime, "pulse")
    return os.path.join(base, "native")


def socket_identity(path):
    """[device, inode, mtime_ns] of a socket, or None. A restarted server makes a new one."""
    if not path:
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    if not stat.S_ISSOCK(st.st_mode):
        return None
    return [st.st_dev, st.st_ino, st.st_mtime_ns]


def parse_info(text):
    """`pactl info` (LC_ALL=C) as a dict."""
    out = {}
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if sep and not key.startswith(("\t", " ")):
            out[key.strip()] = value.strip()
    return out


def _microseconds(value):
    m = re.match(r"\s*([0-9]+)\s*usec", value)
    return int(m.group(1)) if m else None


def parse_streams(text, header):
    """`pactl list sink-inputs` (header "Sink Input") or `list source-outputs` ("Source Output")."""
    streams, cur, props = [], None, False
    start = re.compile(r"^{} #([0-9]+)\s*$".format(re.escape(header)))
    for line in text.splitlines():
        m = start.match(line)
        if m:
            cur = {"index": int(m.group(1)), "corked": False, "mute": False, "volume": None,
                   "buffer_us": None, "device_us": None, "props": {}}
            streams.append(cur)
            props = False
            continue
        if cur is None:
            continue
        if props:
            m = re.match(r'^\s+([A-Za-z0-9_.\-]+) = "(.*)"\s*$', line)
            if m:
                cur["props"][m.group(1)] = m.group(2)
            continue
        key, sep, value = line.strip().partition(":")
        if not sep:
            continue
        value = value.strip()
        if key == "Properties":
            props = True
        elif key in ("Corked", "Mute"):
            cur[key.lower()] = value == "yes"
        elif key == "Volume":
            v = re.search(r"([0-9]+)%", value)
            cur["volume"] = int(v.group(1)) if v else None
        elif key == "Buffer Latency":
            cur["buffer_us"] = _microseconds(value)
        elif key in ("Sink Latency", "Source Latency"):
            cur["device_us"] = _microseconds(value)
    return streams


def is_android(stream):
    props = stream.get("props", {})
    names = " ".join(props.get(k, "") for k in ("application.process.binary", "application.name"))
    return any(n in names for n in ANDROID_BINARIES) or props.get("application.process.host") == "waydroid"


def latency_ms(stream):
    """Buffer + device latency as the server reports it; None when it reports nothing (zero)."""
    total = (stream.get("buffer_us") or 0) + (stream.get("device_us") or 0)
    return total / 1000.0 if total > 0 else None


def tone(rate=48000, seconds=1.0, hz=440.0, level=0.25):
    """A mono 16-bit WAV with a short fade at both ends (no click)."""
    n = int(rate * seconds)
    fade = max(1, rate // 100)
    samples = array.array("h", (int(32767 * level * min(1.0, i / fade, (n - 1 - i) / fade)
                                    * math.sin(2 * math.pi * hz * i / rate)) for i in range(n)))
    if sys.byteorder == "big":
        samples.byteswap()
    data = samples.tobytes()
    return (b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt " +
            struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16) + b"data" + struct.pack("<I", len(data)) + data)


def peak_dbfs(pcm):
    """Peak of little-endian 16-bit samples in dB below full scale; None for digital silence or no data."""
    samples = array.array("h")
    samples.frombytes(pcm[:len(pcm) - len(pcm) % 2])
    if sys.byteorder == "big":
        samples.byteswap()
    peak = max((abs(s) for s in samples), default=0)
    return 20 * math.log10(peak / 32768.0) if peak else None
