# AndroiX: hardware / software rendering, decided every time the container starts.
# SPDX-License-Identifier: GPL-3.0-or-later
#
# The engine writes the graphics properties into waydroid_base.prop only at `init` / `upgrade`, so
# changing `drm_device` alone did not change how Android renders. apply() rewrites them in
# waydroid.prop (the file the container reads) from the current setting and records the outcome there.
import logging
import os
from contextlib import suppress

import tools.config
import tools.helpers.gpu
import tools.helpers.lxc

MODE_PROP = "waydroid.androix.render"            # hardware | software
REASON_PROP = "waydroid.androix.render_reason"
REASON_TEXT = {
    "gpu": "Android renders on the GPU",
    "gpu-off": "GPU acceleration is turned off",
    "no-gpu": "no usable GPU render node (none, or NVIDIA's proprietary driver)",
    "display-no-gpu-buffers": "the display bridge cannot show GPU buffers",
}
GRAPHICS_KEYS = ("ro.hardware.gralloc", "ro.hardware.egl", "ro.hardware.vulkan", "gralloc.gbm.device")
MINIGBM = "minigbm_gbm_mesa"


def image_gralloc(rootfs):
    """The gralloc the vendor image is built around, when it says so (needs the image mounted).

    Newer images allocate minigbm buffers; telling Android's composer "gbm" then crashes it
    (waydroid/waydroid#2457)."""
    for lib in ("lib64", "lib"):
        mapper = "{}/vendor/{}/hw/android.hardware.graphics.mapper@4.0-impl.{}.so".format(rootfs, lib, MINIGBM)
        if os.path.exists(mapper):
            return MINIGBM
    return None


def resolve(lines, want_gpu, node, display_ok, image=None, vulkan="", user=None):
    """Pure: waydroid.prop lines -> (new lines, mode, reason). user: the [properties] set in
    waydroid.cfg: hardware mode applies them as they are, software mode has to override them."""
    props = dict(line.split("=", 1) for line in lines if "=" in line)
    user = {k: v for k, v in (user or {}).items() if k in GRAPHICS_KEYS}
    gralloc = props.get("ro.hardware.gralloc", "default")
    # a gralloc HAL of the host's own (libhybris devices) works without a DRM render node
    vendor_hal = gralloc not in ("default", "gbm") and not gralloc.startswith("minigbm")
    if not want_gpu:
        reason = "gpu-off"
    elif not node and not (vendor_hal and display_ok):
        reason = "no-gpu"
    elif not display_ok:
        reason = "display-no-gpu-buffers"
    else:
        reason = "gpu"
    mode = "hardware" if reason == "gpu" else "software"

    new, drop = {}, set()
    if mode == "software":
        new.update({"ro.hardware.gralloc": "default", "ro.hardware.egl": "swiftshader",
                    "debug.stagefright.ccodec": "0"})
        drop.update(GRAPHICS_KEYS)
    elif node:
        if gralloc == "default" or props.get("ro.hardware.egl") == "swiftshader":
            gralloc = image or "gbm"               # base props were generated without a GPU
            new["ro.hardware.egl"] = "mesa"
        elif gralloc == "gbm" and image:
            gralloc = image
        gralloc = user.get("ro.hardware.gralloc", gralloc)
        new["ro.hardware.gralloc"] = gralloc
        if gralloc == "gbm":
            new["gralloc.gbm.device"] = node
        else:
            drop.add("gralloc.gbm.device")
        if vulkan and not props.get("ro.hardware.vulkan"):
            new["ro.hardware.vulkan"] = vulkan
        new.update(user)

    drop |= set(new) | {MODE_PROP, REASON_PROP}
    out = [line for line in lines if line.split("=", 1)[0] not in drop]
    out += ["{}={}".format(k, v) for k, v in new.items()]
    out += ["{}={}".format(MODE_PROP, mode), "{}={}".format(REASON_PROP, reason)]
    return out, mode, reason


def ensure_gpu_node(node, config_nodes):
    """The LXC node list is also written only at init/upgrade: add the render node if it is missing
    (e.g. initialized while GPU acceleration was off)."""
    try:
        with open(config_nodes) as f:
            text = f.read()
    except OSError:
        return False
    entry = []
    tools.helpers.lxc.add_node_entry(entry, node, None, "none", "bind,create=file,optional 0 0", False)
    if "= {} ".format(node) in text:
        return False
    with open(config_nodes, "a") as f:
        f.write(("" if not text or text.endswith("\n") else "\n") + entry[0] + "\n")
    return True


def apply(args, session, prop_path):
    """Called by the container service after waydroid.prop was written. Returns (mode, reason)."""
    cfg = tools.config.load(args)
    want_gpu = cfg["waydroid"].get("drm_device") != "none"
    node = ""
    if want_gpu:
        try:
            node = tools.helpers.gpu.getDriNode(args)[0]
        except OSError as e:
            logging.warning("GPU acceleration: {}".format(e))
    with open(prop_path) as f:
        lines = f.read().splitlines()
    vulkan = ""
    if node and not any(line.startswith("ro.hardware.vulkan=") for line in lines):
        with suppress(Exception):
            vulkan = tools.helpers.gpu.getVulkanDriver(args, os.path.basename(node))
    lines, mode, reason = resolve(lines, want_gpu, node, session.get("gpu_display") != "none",
                                  image_gralloc(tools.config.defaults["rootfs"]), vulkan,
                                  dict(cfg["properties"]))
    with open(prop_path, "w") as f:
        f.writelines(line + "\n" for line in lines)
    if mode == "hardware" and node:
        ensure_gpu_node(node, os.path.join(tools.config.defaults["lxc"], "waydroid", "config_nodes"))
    logging.info("Rendering: {} ({})".format(mode, REASON_TEXT[reason]))
    return mode, reason


def applied(prop_path=None):
    """(mode, reason) of the last container start, or (None, None)."""
    found = {}
    with suppress(OSError):
        with open(prop_path or tools.config.defaults["work"] + "/waydroid.prop") as f:
            for line in f.read().splitlines():
                key, _, value = line.partition("=")
                found[key] = value
    return found.get(MODE_PROP), found.get(REASON_PROP)
