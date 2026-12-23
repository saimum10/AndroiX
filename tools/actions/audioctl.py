# AndroiX (Phase 7): `androix audio`.
# SPDX-License-Identifier: GPL-3.0-or-later
#
#   androix audio                       the audio server, the socket Android uses, Android's streams
#   androix audio latency --seconds 20  server-reported latency of Android's playback while it plays
#   androix audio test                  a tone through the very socket Android gets
#   androix audio test --mic            two seconds from the default microphone: does it pick anything up?
import json
import os
import shutil
import subprocess
import tempfile
import time

from tools.actions import runtime
from tools.helpers import audio

NO_PACTL = "pactl not found: sudo apt install pulseaudio-utils"


class AudioError(RuntimeError):
    pass


def _environment(env, path):
    """Talk to exactly the socket the container has, in untranslated English."""
    return dict(env, LC_ALL="C", PULSE_SERVER="unix:" + path)


def pactl(env, path, *args, run=subprocess.run):
    if not shutil.which("pactl", path=env.get("PATH")):
        raise AudioError(NO_PACTL)
    try:
        r = run(["pactl", *args], env=_environment(env, path), capture_output=True, text=True, errors="replace",
                timeout=10)
    except (OSError, subprocess.SubprocessError) as e:
        raise AudioError("pactl failed: {}".format(e))
    if r.returncode != 0:
        raise AudioError("pactl {}: {}".format(" ".join(args), (r.stderr or "").strip() or "failed"))
    return r.stdout


def _server_socket(env):
    path = audio.socket_path(env)
    if audio.socket_identity(path) is None:
        raise AudioError("no PulseAudio socket at {} (systemctl --user status pipewire-pulse)".format(path))
    return path


def stale(env, recorded):
    """True if the audio server replaced its socket since the session started; None if unknown."""
    if not recorded:
        return None
    return audio.socket_identity(audio.socket_path(env)) != recorded


def collect(env):
    path = _server_socket(env)
    info = audio.parse_info(pactl(env, path, "info"))
    playback = audio.parse_streams(pactl(env, path, "list", "sink-inputs"), "Sink Input")
    record = audio.parse_streams(pactl(env, path, "list", "source-outputs"), "Source Output")
    session = runtime.read_runtime_file() if runtime.session_state() is not None else {}
    return {
        "socket": path,
        "server": info.get("Server Name"),
        "sink": info.get("Default Sink"),
        "source": info.get("Default Source"),
        "stale": stale(env, session.get("pulse_socket")),
        "playback": playback,
        "record": record,
    }


def _describe(stream):
    parts = [stream["props"].get("application.name") or stream["props"].get("application.process.binary") or "?"]
    if stream["volume"] is not None:
        parts.append("volume {}%".format(stream["volume"]))
    if stream["mute"]:
        parts.append("MUTED")
    if stream["corked"]:
        parts.append("paused")
    ms = audio.latency_ms(stream)
    parts.append("latency {:.0f} ms".format(ms) if ms is not None else "latency not reported")
    return "  #{} {}".format(stream["index"], ", ".join(parts))


def _status(args, env, out):
    data = collect(env)
    if not args.all:
        for key in ("playback", "record"):
            data[key] = [s for s in data[key] if audio.is_android(s)]
    if args.json:
        out(json.dumps(data, indent=2, sort_keys=True))
        return runtime.EXIT_OK
    out("audio server:   {}".format(data["server"] or "?"))
    out("socket:         {}".format(data["socket"]))
    out("speakers:       {}".format(data["sink"] or "none"))
    source = data["source"] or ""
    if not source or source.endswith(".monitor"):
        out("microphone:     none (the default source is not a microphone)")
    else:
        out("microphone:     {}".format(source))
    if data["stale"]:
        out("WARNING: the audio server was restarted after Android started; Android still holds the old")
        out("         socket and will be silent until: androix restart")
    who = "all programs" if args.all else "Android"
    for key, title in (("playback", "playing"), ("record", "recording")):
        out("{} ({}):".format(title, who))
        for stream in data[key]:
            out(_describe(stream))
        if not data[key]:
            out("  nothing")
    return runtime.EXIT_OK


def _latency(args, env, out, sleep=time.sleep, now=time.monotonic):
    if not 1 <= args.seconds <= 600:
        out("Error: --seconds must be 1..600")
        return runtime.EXIT_FAIL
    path = _server_socket(env)
    values, seen, end = [], 0, now() + args.seconds
    out("Watching Android's playback for {} s: play some sound in Android now.".format(args.seconds))
    while True:
        for s in audio.parse_streams(pactl(env, path, "list", "sink-inputs"), "Sink Input"):
            if audio.is_android(s) and not s["corked"]:
                seen += 1
                ms = audio.latency_ms(s)
                if ms is not None:
                    values.append(ms)
        if now() >= end:
            break
        sleep(0.5)
    if not seen:
        out("No Android stream was playing. (`androix audio status --all` lists what the server sees.)")
        return runtime.EXIT_FAIL
    if not values:
        out("Android was playing, but the server reports no latency figure; try `pw-top` (QUANT / RATE).")
        return runtime.EXIT_OK
    out("server-reported latency: min {:.0f}, average {:.0f}, max {:.0f} ms ({} samples)".format(
        min(values), sum(values) / len(values), max(values), len(values)))
    out("This is the sound server's share only; buffering inside Android comes on top.")
    return runtime.EXIT_OK


def _test(args, env, out, run=subprocess.run, popen=subprocess.Popen):
    path = _server_socket(env)
    program = "parecord" if args.mic else "paplay"
    if not shutil.which(program, path=env.get("PATH")):
        raise AudioError("{} not found: sudo apt install pulseaudio-utils".format(program))
    if not args.mic:
        with tempfile.NamedTemporaryFile(suffix=".wav") as f:
            f.write(audio.tone())
            f.flush()
            try:
                r = run(["paplay", f.name], env=_environment(env, path), capture_output=True, text=True, timeout=15)
            except (OSError, subprocess.SubprocessError) as e:
                raise AudioError("paplay failed: {}".format(e))
        if r.returncode != 0:
            raise AudioError("paplay: {}".format((r.stderr or "").strip() or "failed"))
        out("A one second tone was played through {}. No sound: check the output device and volume.".format(path))
        return runtime.EXIT_OK
    out("Recording 2 s from the default source: say something.")
    proc = popen(["parecord", "--raw", "--format=s16le", "--rate=48000", "--channels=1"],
                 env=_environment(env, path), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        pcm, err = proc.communicate(timeout=2.5)
    except subprocess.TimeoutExpired:
        proc.terminate()
        pcm, err = proc.communicate(timeout=10)
    if not pcm:
        raise AudioError("nothing was recorded: {}".format((err or b"").decode(errors="replace").strip() or "no data"))
    peak = audio.peak_dbfs(pcm)
    if peak is None or peak < -60:
        out("Only silence was recorded: the microphone is muted, missing or the wrong source.")
        return runtime.EXIT_FAIL
    out("The PC's microphone works (peak {:.0f} dBFS). Whether Android hears it needs a recording app in "
        "Android; while it records, `androix audio` lists it under \"recording\".".format(peak))
    return runtime.EXIT_OK


def audio_command(args, out=print, env=None):
    env = runtime.user_env() if env is None else env
    action = getattr(args, "audio_action", None) or "status"
    try:
        return {"status": _status, "latency": _latency, "test": _test}[action](args, env, out)
    except AudioError as e:
        out("Error: {}".format(e))
        return runtime.EXIT_FAIL
