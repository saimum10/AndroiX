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
from tools.helpers import desktop, profiles

INSTALLED_CLI = "/usr/bin/androix"
LOG_BYTES = 64 * 1024
PROFILE_TYPES = ("vanilla", "gapps", "foss", "custom")
TYPE_TEXT = {"vanilla": "Vanilla", "gapps": "Google Apps (GAPPS)", "foss": "FOSS", "custom": "Custom"}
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
    """`androix profile list --json` -> one row per profile."""
    rows = []
    start = output.find("[")
    if start >= 0:
        try:
            rows, _ = json.JSONDecoder().raw_decode(output[start:])
        except ValueError:
            rows = []
    return rows


def profile_argv(action, name, backup=False, active=False):
    """switch, add (reinstall), remove or os-remove."""
    extra = [] if action == "add" else ["-y"]
    if backup and action != "add":
        extra.append("--backup")
    if active:
        extra.append("--active")
    return root_cli("profile", action, name, *extra)


def profile_create_argv(name, ptype, images="", system_channel="", vendor_channel="", force=False):
    extra = []
    if ptype == "custom":
        if images:
            extra = ["--images", images]
        else:
            extra = ["-c", system_channel, "-v", vendor_channel]
    return root_cli("profile", "add", name, "--type", ptype, *extra, *(["--force"] if force else []))


def profile_rename_argv(name, new):
    return root_cli("profile", "rename", name, new)


def profile_form_ready(name, taken, ptype, images="", system_channel="", vendor_channel=""):
    if not profiles.valid_name(name) or name in taken:
        return False
    return ptype != "custom" or bool(images or (system_channel and vendor_channel))


def profile_info_argv(name):
    return cli("profile", "info", name, "--json")


def info_text(output):
    """`androix profile info NAME --json` -> text for the dialog, or None."""
    start = output.find("{")
    if start < 0:
        return None
    try:
        info, _ = json.JSONDecoder().raw_decode(output[start:])
    except ValueError:
        return None
    size = info.get("images_bytes")
    fields = [("Type", TYPE_TEXT.get(info.get("type"))),
              ("Installed", "Yes" if info.get("installed") else "No")]
    if info.get("installed"):
        fields += [("Android version", info.get("android_version")),
                   ("LineageOS version", info.get("lineage_version")),
                   ("Security patch", info.get("security_patch")),
                   ("Image date", info.get("build_date")),
                   ("Image size", "{:.2f} GiB".format(size / 1024 ** 3) if size else None)]
    fields += [("Vendor type", info.get("vendor_type")), ("Location", info.get("images_path"))]
    return "\n".join("{}: {}".format(k, v or "unknown") for k, v in fields)


def gpu_status_argv():
    return cli("display", "gpu", "status", "--json")


def gpu_set_argv(on):
    return root_cli("display", "gpu", "on" if on else "off")


def parse_gpu(output):
    """`androix display gpu status --json` -> dict, or None."""
    start = output.find("{")
    if start < 0:
        return None
    try:
        info, _ = json.JSONDecoder().raw_decode(output[start:])
    except ValueError:
        return None
    return info if info.get("setting") in ("on", "off") else None


# AndroiX (Phase 4): clipboard, drag and drop, USB
def clipboard_argv(on):
    return cli("clipboard", "on" if on else "off")


def drop_default_argv(action):
    return cli("drop", "--default", action)


def usb_list_argv():
    return cli("usb", "list", "--json")


def usb_argv(allow, device, force=False):
    """pkexec asks for the password: that is the user's permission for this device."""
    extra = ["--force"] if force else []
    return root_cli("usb", "allow" if allow else "deny", device, *extra)


def parse_usb(output):
    """`androix usb list --json` -> (rows, error), or None."""
    start = output.find("{")
    if start < 0:
        return None
    try:
        info, _ = json.JSONDecoder().raw_decode(output[start:])
        return info["devices"], info.get("error", "")
    except (ValueError, KeyError, TypeError):
        return None


def usb_subtitle(row):
    state = ("In Android" if row["attached"] else
             "Allowed, waiting for Android" if row["allowed"] and row["connected"] else
             "Allowed, not connected" if row["allowed"] else
             "Not allowed")
    note = "\n" + row["refused"].replace(" (--force)", "") if row.get("refused") else ""
    return "{} · {}{}".format(row["id"], state, note)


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
