#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Synthetic benchmark of androix-bridge (Phase 4).

Runs androix-bridge together with androix-test-client (a stand-in for Android that just fills
frames) and reports FPS and CPU time. It measures the BRIDGE AND THE X SERVER, not Android and
not any GPU: the test client draws on the CPU. Numbers from `--xvfb` (software X server in a
sandbox/CI) say nothing about your desktop; run it on your own X11 session instead.

  scripts/bench-bridge.py                      # your current $DISPLAY (X server CPU: best effort)
  scripts/bench-bridge.py --xvfb               # private Xvfb, X server CPU measured exactly
  scripts/bench-bridge.py --bin-dir build/bridge --seconds 5 --json out.json
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

HZ = os.sysconf("SC_CLK_TCK")


def cpu_seconds(pid):
    try:
        with open("/proc/%d/stat" % pid) as f:
            fields = f.read().rsplit(")", 1)[1].split()
        return (int(fields[11]) + int(fields[12])) / HZ     # utime + stime
    except (OSError, ValueError, IndexError):
        return None


def find_x_server_pid():
    for name in ("Xorg", "Xwayland", "X"):
        out = subprocess.run(["pgrep", "-xo", name], capture_output=True, text=True).stdout.split()
        if out:
            return int(out[0])
    return None


def run_case(bridge, client, env, xpid, size, present, refresh, uncapped, seconds, workdir):
    stats = os.path.join(workdir, "stats.json")
    sock = "bench-%d" % os.getpid()
    env = dict(env, WAYLAND_DISPLAY=sock)
    b = subprocess.Popen([bridge, "--socket", sock, "--size", size, "--present", present, "--refresh",
                          str(refresh), "--stats-file", stats, "--run-for", str(int(seconds) + 6)],
                         env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.time() + 5
        sockpath = os.path.join(env["XDG_RUNTIME_DIR"], sock)
        while not os.path.exists(sockpath):
            if b.poll() is not None or time.time() > deadline:
                return {"error": "bridge did not start (exit %s)" % b.poll()}
            time.sleep(0.05)
        args = [client, "--seconds", str(seconds), "--size", size]
        if uncapped:
            args.append("--uncapped")
        time.sleep(0.5)
        b0, x0 = cpu_seconds(b.pid), cpu_seconds(xpid) if xpid else None
        t0 = time.time()
        c = subprocess.Popen(args, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        out, _ = c.communicate(timeout=seconds + 15)
        wall = time.time() - t0
        c1 = cpu_seconds(b.pid)
        x1 = cpu_seconds(xpid) if xpid else None
        time.sleep(1.2)   # let the bridge write a final stats file
        res = json.loads(out.strip().splitlines()[-1])
        st = {}
        try:
            with open(stats) as f:
                st = json.load(f)
        except (OSError, ValueError):
            pass
        return {
            "size": size, "present": present, "refresh": refresh, "uncapped": uncapped,
            "client_commits_per_s": round(res["frames"] / res["seconds"], 1),
            "bridge_presents": st.get("presents"), "bridge_dropped": st.get("dropped"),
            "bridge_stalls": st.get("stalls"),
            "present_mode": st.get("present_mode"),
            "bridge_cpu_percent": round((c1 - b0) / wall * 100, 1) if b0 is not None else None,
            "xserver_cpu_percent": round((x1 - x0) / wall * 100, 1) if x0 is not None and x1 is not None else None,
            "xserver_roundtrip_ms_avg": st.get("xserver_roundtrip_ms_avg"),
            "present_ms_avg": st.get("present_ms_avg"),
        }
    finally:
        b.terminate()
        try:
            b.wait(timeout=5)
        except subprocess.TimeoutExpired:
            b.kill()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bin-dir", default=None, help="directory with androix-bridge and androix-test-client")
    ap.add_argument("--seconds", type=float, default=5.0)
    ap.add_argument("--sizes", default="1280x720,1920x1080")
    ap.add_argument("--xvfb", action="store_true", help="start a private Xvfb (software X server)")
    ap.add_argument("--json", help="write the results here")
    a = ap.parse_args()

    bindir = a.bin_dir
    for cand in ([bindir] if bindir else []) + ["/usr/lib/androix/bin", "build/bridge"]:
        if cand and os.path.exists(os.path.join(cand, "androix-bridge")):
            bindir = cand
            break
    else:
        sys.exit("androix-bridge not found; build it first (make bridge) or pass --bin-dir")
    bridge, client = (os.path.join(bindir, n) for n in ("androix-bridge", "androix-test-client"))

    env = dict(os.environ)
    tmp = tempfile.mkdtemp(prefix="androix-bench-")
    xvfb = None
    try:
        env.setdefault("XDG_RUNTIME_DIR", tmp)
        if a.xvfb:
            if not shutil.which("Xvfb"):
                sys.exit("Xvfb not installed")
            env["DISPLAY"] = ":97"
            xvfb = subprocess.Popen(["Xvfb", ":97", "-screen", "0", "2560x1440x24", "-nolisten", "tcp"],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for _ in range(50):
                if subprocess.run(["xdpyinfo", "-display", ":97"], capture_output=True).returncode == 0:
                    break
                time.sleep(0.1)
            xpid = xvfb.pid
        else:
            if not env.get("DISPLAY"):
                sys.exit("DISPLAY is not set (use --xvfb for a private X server)")
            xpid = find_x_server_pid()
        results = []
        for size in a.sizes.split(","):
            for present in ("shm-fd", "put-image"):
                for uncapped, refresh in ((False, 60), (True, 0)):
                    r = run_case(bridge, client, env, xpid, size, present, refresh, uncapped, a.seconds, tmp)
                    results.append(r)
                    print(json.dumps(r), flush=True)
        if a.json:
            with open(a.json, "w") as f:
                json.dump({"x_server": "Xvfb (software)" if a.xvfb else "host X server",
                           "note": "synthetic: test client on CPU, no Android, no GPU measurement",
                           "results": results}, f, indent=2)
        print("\n%-10s %-10s %-9s %9s %9s %9s %9s" % ("size", "present", "mode", "commit/s", "bridge%", "xserver%", "X rt ms"))
        for r in results:
            if "error" in r:
                print("error:", r["error"])
                continue
            print("%-10s %-10s %-9s %9s %9s %9s %9s" % (
                r["size"], r["present"], "uncapped" if r["uncapped"] else "60 Hz", r["client_commits_per_s"],
                r["bridge_cpu_percent"], r["xserver_cpu_percent"], r["xserver_roundtrip_ms_avg"]))
    finally:
        if xvfb:
            xvfb.terminate()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
