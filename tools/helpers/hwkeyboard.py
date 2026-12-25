# AndroiX: "hardware-keyboard off". Android's input service ignores the devices listed in
# /system/etc/excluded-input-devices.xml; the file is put into the overlay of the system image.
# SPDX-License-Identifier: GPL-3.0-or-later
import logging
import os

# the keyboard the Waydroid hwcomposer creates from the Wayland seat
DEVICE = "wayland_keyboard"
RELATIVE = os.path.join("system", "etc", "excluded-input-devices.xml")
MARKER = "<!-- AndroiX: hardware-keyboard off -->"


def _read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except FileNotFoundError:
        return None


def content(image_xml=None):
    """The list of the image (if it has one) plus the Wayland keyboard."""
    entry = '    {}\n    <device name="{}" />\n'.format(MARKER, DEVICE)
    if image_xml and "</devices>" in image_xml:
        head, _, tail = image_xml.rpartition("</devices>")
        return head + entry + "</devices>" + tail
    return '<?xml version="1.0" encoding="utf-8"?>\n<devices>\n' + entry + "</devices>\n"


def apply(overlay_dir, image_dir, enabled):
    """enabled: Android may use the keyboard. False if a file that is not ours is in the way."""
    path = os.path.join(overlay_dir, RELATIVE)
    old = _read(path)
    ours = old is not None and MARKER in old
    if enabled:
        if ours:
            os.remove(path)
        return True
    if old is not None and not ours:
        logging.warning("hardware-keyboard off not applied: %s exists and was not written by AndroiX", path)
        return False
    folder = overlay_dir
    for part in os.path.dirname(RELATIVE).split(os.sep):
        folder = os.path.join(folder, part)
        if not os.path.isdir(folder):
            os.makedirs(folder)
            os.chmod(folder, 0o755)     # an overlay directory's mode is what Android sees
    with open(path, "w", encoding="utf-8") as f:
        f.write(content(_read(os.path.join(image_dir, RELATIVE))))
    os.chmod(path, 0o644)
    return True
