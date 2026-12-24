# AndroiX (Phase 4): USB passthrough -- which host devices exist, which the user allowed, what Android gets.
# SPDX-License-Identifier: GPL-3.0-or-later
#
# A device reaches Android only after `sudo androix usb allow ID` (or the Manager, which asks for the
# password). The root container service then creates its /dev/bus/usb node inside the container.
# Everything here works on sysfs and plain files, so it can be tested without hardware.
import json
import os
import re
import tempfile

SYSFS = "/sys/bus/usb/devices"
NODE_ROOT = "/dev/bus/usb"
CONFIG_NAME = "androix-usb.json"
STATE_NAME = "androix-usb.state.json"
FEATURE_NAME = "androix-usb-host.xml"
FEATURE_XML = """<?xml version="1.0" encoding="utf-8"?>
<permissions>
    <feature name="android.hardware.usb.host" />
</permissions>
"""
AID_USB = 1018                      # Android's "usb" group; system_server is a member

ID_RE = re.compile(r"([0-9a-fA-F]{4}):([0-9a-fA-F]{4})(?::(.{1,126}))?\Z", re.S)

# Run inside the container by `sh -c SYNC_SCRIPT sh ROOT [bus dev major minor]...`.
# Afterwards ROOT holds exactly the listed nodes. The bus directory is setgid "usb", so a new node has
# the right group from the moment Android's inotify watch sees it.
SYNC_SCRIPT = r"""
set -e
umask 0
root=$1
shift
mkdir -p "$root"
keep=" "
while [ $# -ge 4 ]; do
    d="$root/$1"
    n="$d/$2"
    mkdir -p "$d"
    chown 0:1018 "$d"
    chmod 2755 "$d"
    if ! { [ -c "$n" ] && [ "$(stat -c %t:%T "$n")" = "$(printf %x:%x "$3" "$4")" ] &&
           [ "$(stat -c %g:%a "$n")" = 1018:660 ]; }; then
        rm -f "$n"
        mknod -m 660 "$n" c "$3" "$4"
    fi
    keep="$keep$n "
    shift 4
done
for n in "$root"/*/*; do
    [ -e "$n" ] || continue
    case "$keep" in
        *" $n "*) ;;
        *) rm -f "$n" ;;
    esac
done
echo ANDROIX_OK
"""


class UsbError(Exception):
    pass


def _read(path):
    try:
        with open(path, "r", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return ""


def _clean(text):
    """A device describes itself; keep its strings printable and short."""
    return "".join(c for c in text if c.isprintable())[:126]


def block_devices(path):
    """(name, "major:minor") of every disk and partition below a sysfs device directory."""
    found = []
    for top, dirs, files in os.walk(os.path.realpath(path)):
        if "dev" in files and (os.path.basename(os.path.dirname(top)) == "block" or "partition" in files):
            holders = os.path.join(top, "holders")
            found.append((os.path.basename(top), _read(os.path.join(top, "dev"))))
            if os.path.isdir(holders):      # LUKS, LVM, md on top of it
                for name in os.listdir(holders):
                    found.append((name, _read(os.path.join(holders, name, "dev"))))
    return found


def in_use_by_host(blocks, mountinfo="/proc/self/mountinfo", swaps="/proc/swaps"):
    numbers, names = set(), set()
    for line in _read(mountinfo).splitlines():
        fields = line.split()
        if len(fields) > 4:
            numbers.add(fields[2])
        if " - " in line:
            source = line.split(" - ", 1)[1].split()
            if len(source) > 1 and source[1].startswith("/dev/"):
                names.add(os.path.basename(os.path.realpath(source[1])))
    for line in _read(swaps).splitlines()[1:]:
        names.add(os.path.basename(os.path.realpath(line.split()[0])))
    return any(number in numbers or name in names for name, number in blocks)


def scan(sysfs=SYSFS, mounted=in_use_by_host):
    """Connected devices (hubs included, so that they can be refused by name)."""
    devices = []
    try:
        entries = sorted(os.listdir(sysfs))
    except OSError:
        return devices
    for name in entries:
        if ":" in name:                          # an interface, not a device
            continue
        path = os.path.join(sysfs, name)
        vendor, product = _read(path + "/idVendor"), _read(path + "/idProduct")
        try:
            bus, dev = int(_read(path + "/busnum")), int(_read(path + "/devnum"))
            major, minor = (int(v) for v in _read(path + "/dev").split(":"))
        except ValueError:
            continue
        if not vendor or not product:
            continue
        classes = {_read(path + "/bDeviceClass")}
        for child in os.listdir(path):
            if child.startswith(name + ":"):
                classes.add(_read(os.path.join(path, child, "bInterfaceClass")))
        blocks = block_devices(path) if "08" in classes else []
        devices.append({
            "port": name, "vendor": vendor.lower(), "product": product.lower(),
            "serial": _clean(_read(path + "/serial")),
            "name": _clean(" ".join(filter(None, (_read(path + "/manufacturer"), _read(path + "/product")))))
                    or "USB device",
            "bus": bus, "dev": dev, "major": major, "minor": minor,
            "classes": sorted(c for c in classes if c),
            "hub": _read(path + "/bDeviceClass") == "09",
            "mounted": bool(blocks) and mounted(blocks),
        })
    return devices


def refusal(device, force=False):
    """Why this device must not go to Android, or None."""
    if device["hub"]:
        return "it is a USB hub"
    if device["mounted"]:
        return "the PC is using its storage; unmount it first"
    if not force:
        if "03" in device["classes"]:
            return "it is an input device (keyboard, mouse, security key); the PC may lose it (--force)"
        if "e0" in device["classes"]:
            return "it is a wireless adapter (Bluetooth, Wi-Fi); the PC may lose it (--force)"
    return None


def parse_id(text):
    m = ID_RE.match(text or "")
    if not m:
        raise UsbError("not a USB ID (use vendor:product or vendor:product:serial, see: androix usb)")
    return m.group(1).lower(), m.group(2).lower(), m.group(3) or ""


def format_id(entry):
    text = "{}:{}".format(entry["vendor"], entry["product"])
    return text + (":" + entry["serial"] if entry.get("serial") else "")


def matches(entry, device):
    return entry["vendor"] == device["vendor"] and entry["product"] == device["product"] and \
        (not entry.get("serial") or entry["serial"] == device["serial"])


def load(work):
    """The allow list. A missing or damaged file allows nothing."""
    try:
        with open(os.path.join(work, CONFIG_NAME)) as f:
            raw = json.load(f)["allowed"]
        result = []
        for item in raw:
            vendor, product, _ = parse_id("{}:{}".format(item["vendor"], item["product"]))
            result.append({"vendor": vendor, "product": product, "serial": str(item.get("serial") or ""),
                           "force": item.get("force") is True})
        return result
    except (OSError, ValueError, KeyError, TypeError, AttributeError, UsbError):
        return []


def write_json(path, value):
    """Atomic and world readable: the Manager (not root) shows these files."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".usb.")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(value, f)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def allow(work, text, devices, force=False):
    """Returns the stored entry. The device has to be connected, so that it can be checked."""
    vendor, product, serial = parse_id(text)
    wanted = {"vendor": vendor, "product": product, "serial": serial}
    found = [d for d in devices if matches(wanted, d)]
    if not found:
        raise UsbError("no connected device has the ID {} (see: androix usb)".format(text))
    for device in found:
        reason = refusal(device, force)
        if reason:
            raise UsbError("{} is refused: {}".format(device["name"], reason))
    if not serial and len(found) == 1:
        wanted["serial"] = found[0]["serial"]      # this one, not every device of the same model
    wanted["force"] = bool(force)
    entries = [e for e in load(work) if (e["vendor"], e["product"], e["serial"]) !=
               (wanted["vendor"], wanted["product"], wanted["serial"])]
    write_json(os.path.join(work, CONFIG_NAME), {"allowed": entries + [wanted]})
    return wanted


def deny(work, text):
    """Removes the matching entries; returns how many."""
    vendor, product, serial = parse_id(text)
    entries = load(work)
    kept = [e for e in entries
            if not (e["vendor"] == vendor and e["product"] == product and (not serial or e["serial"] == serial))]
    if len(kept) != len(entries):
        write_json(os.path.join(work, CONFIG_NAME), {"allowed": kept})
    return len(entries) - len(kept)


def desired(devices, entries):
    """The connected devices Android should have. Safety is re-checked on every plug-in."""
    return [d for d in devices
            if any(matches(e, d) and refusal(d, e["force"]) is None for e in entries)]


def sync_argv(devices, root=NODE_ROOT):
    argv = ["/system/bin/sh", "-c", SYNC_SCRIPT, "sh", root]
    for d in sorted(devices, key=lambda d: (d["bus"], d["dev"])):
        argv += ["{:03d}".format(d["bus"]), "{:03d}".format(d["dev"]), str(d["major"]), str(d["minor"])]
    return argv


def set_feature(directory, enabled):
    """Android only starts its USB host service when this feature is declared at boot."""
    path = os.path.join(directory, FEATURE_NAME)
    if enabled:
        os.makedirs(directory, exist_ok=True)
        with open(path, "w") as f:
            f.write(FEATURE_XML)
        os.chmod(path, 0o644)
    elif os.path.exists(path):
        os.unlink(path)


def read_state(work):
    try:
        with open(os.path.join(work, STATE_NAME)) as f:
            state = json.load(f)
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}
