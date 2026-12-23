# AndroiX (Phase 10): what the Manager window knows and does, without any GTK.
# SPDX-License-Identifier: GPL-3.0-or-later
# Every action runs the `androix` command line, so the window and the terminal behave the same.
import json
import os
import shutil
import subprocess
import sys

import tools.config
import tools.actions.runtime
from tools.helpers import desktop

INSTALLED_CLI = "/usr/bin/androix"
LOG_BYTES = 64 * 1024
ADDABLE = ("vanilla", "gapps")
STATE_TEXT = {"unknown": "Checking…", "uninitialized": "Not initialized", "stopped": "Stopped",
              "starting": "Starting…", "running": "Running"}


def script():
    return os.path.join(tools.config.tools_src, "waydroid.py")


def cli(*arguments):
    return [sys.executable, script()] + list(arguments)


def root_cli(*arguments):
    """pkexec shows the system's password dialog; it needs a program, not `python3 script`."""
    program = INSTALLED_CLI if os.path.exists(INSTALLED_CLI) else os.path.realpath(script())
    return [shutil.which("pkexec") or "pkexec", program] + list(arguments)


def run(argv, on_line=None, popen=subprocess.Popen):
    """Runs a command (from a worker thread). Returns (exit code, output)."""
    lines = []
    try:
        proc = popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                     text=True, errors="replace")
    except OSError as e:
        return 127, str(e)
    with proc.stdout:
        for line in proc.stdout:        # universal newlines: progress bars using \r arrive line by line
            line = line.rstrip()
            if not line:
                continue
            lines.append(line)
            del lines[:-200]
            if on_line:
                on_line(line)
    return proc.wait(), "\n".join(lines)


def failure_text(rc, output, root=False):
    if root and rc == 126:
        return "Authentication was cancelled."
    if root and rc == 127 and "Error" not in output:
        return "Not authorized (or pkexec is missing)."
    lines = output.strip().splitlines()
    return lines[-1] if lines else "The command failed (exit code {}).".format(rc)


def parse_status(output):
    """`androix status --json` -> (state, info)."""
    start = output.find("{")
    if start >= 0:
        try:
            info, _ = json.JSONDecoder().raw_decode(output[start:])
        except ValueError:
            return "unknown", {}
        if info.get("session") == "RUNNING":
            return ("running" if info.get("android") == "booted" else "starting"), info
        return "stopped", info
    if "not initialized" in output:
        return "uninitialized", {}
    return "unknown", {}


def allowed(state, busy):
    """Which lifecycle buttons can be pressed."""
    idle = not busy
    return {"start": idle and state == "stopped",
            "stop": idle and state in ("running", "starting"),
            "restart": idle and state == "running"}


def parse_profiles(output):
    """`androix profile list --json` -> one row per existing or addable profile."""
    rows = []
    start = output.find("[")
    if start >= 0:
        try:
            rows, _ = json.JSONDecoder().raw_decode(output[start:])
        except ValueError:
            rows = []
    names = [r["name"] for r in rows]
    if rows:
        rows += [{"name": n, "active": False, "missing": True} for n in ADDABLE if n not in names]
    return rows


def profile_argv(action, name, backup=False):
    if action == "add":
        return root_cli("profile", "add", name)
    extra = ["--backup"] if backup else []
    return root_cli("profile", "switch", name, "-y", *extra)


def tail(path, size=LOG_BYTES):
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            end = f.tell()
            f.seek(max(0, end - size))
            data = f.read()
    except OSError as e:
        return "Cannot read {}: {}".format(path, e.strerror or e)
    if end > size:
        data = data.split(b"\n", 1)[-1]
    return data.decode("utf-8", "replace")


def log_sources():
    return [("Session", tools.actions.runtime.session_log_path()),
            ("Container service", tools.config.defaults["work"] + "/waydroid.log")]


def apps(apps_dir, show_hidden=False):
    return [a for a in desktop.read_entries(apps_dir) if show_hidden or not a["hidden"]]
