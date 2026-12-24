# AndroiX (Phase 3, graphics): which rendering the container gets, and whether it can be verified.
# SPDX-License-Identifier: GPL-3.0-or-later
import os
import pathlib
import tempfile
import types
import unittest
from unittest import mock

import tools.config
from tools.actions import display
from tools.gui import model
from tools.helpers import rendering

NODE = "/dev/dri/renderD128"
GPU_BASE = ["ro.adb.secure=1", "gralloc.gbm.device=" + NODE, "ro.hardware.gralloc=gbm", "ro.hardware.egl=mesa",
            "ro.hardware.vulkan=intel"]
SW_BASE = ["ro.adb.secure=1", "ro.hardware.gralloc=default", "ro.hardware.egl=swiftshader"]


def props(lines):
    return dict(line.split("=", 1) for line in lines)


class Resolve(unittest.TestCase):
    def test_off_rewrites_gpu_properties_written_at_init(self):
        lines, mode, reason = rendering.resolve(GPU_BASE, False, NODE, True)
        p = props(lines)
        self.assertEqual((mode, reason), ("software", "gpu-off"))
        self.assertEqual((p["ro.hardware.gralloc"], p["ro.hardware.egl"]), ("default", "swiftshader"))
        self.assertNotIn("gralloc.gbm.device", p)
        self.assertNotIn("ro.hardware.vulkan", p)
        self.assertEqual(p["ro.adb.secure"], "1")

    def test_on_rewrites_software_properties_written_at_init(self):
        lines, mode, _ = rendering.resolve(SW_BASE, True, NODE, True, vulkan="intel")
        p = props(lines)
        self.assertEqual(mode, "hardware")
        self.assertEqual((p["ro.hardware.gralloc"], p["ro.hardware.egl"], p["gralloc.gbm.device"],
                          p["ro.hardware.vulkan"]), ("gbm", "mesa", NODE, "intel"))
        self.assertEqual(sum(line.startswith("ro.hardware.egl=") for line in lines), 1)

    def test_fallback_without_gpu_or_display_support(self):
        self.assertEqual(rendering.resolve(GPU_BASE, True, "", True)[1:], ("software", "no-gpu"))
        self.assertEqual(rendering.resolve(GPU_BASE, True, NODE, False)[1:],
                         ("software", "display-no-gpu-buffers"))

    def test_image_built_for_minigbm(self):
        p = props(rendering.resolve(GPU_BASE, True, NODE, True, image=rendering.MINIGBM)[0])
        self.assertEqual(p["ro.hardware.gralloc"], rendering.MINIGBM)
        self.assertNotIn("gralloc.gbm.device", p)
        kept = rendering.resolve(GPU_BASE, True, NODE, True, image=rendering.MINIGBM,
                                 user={"ro.hardware.gralloc": "gbm"})[0]
        self.assertEqual(props(kept)["ro.hardware.gralloc"], "gbm")          # the user's choice wins

    def test_a_host_gralloc_hal_needs_no_render_node(self):
        base = ["ro.hardware.gralloc=android", "ro.hardware.egl=adreno"]
        lines, mode, _ = rendering.resolve(base, True, "", True)
        self.assertEqual((mode, lines[:2]), ("hardware", base))
        self.assertEqual(rendering.resolve(base, False, "", True)[1], "software")

    def test_applying_twice_changes_nothing(self):
        once = rendering.resolve(GPU_BASE, True, NODE, True)[0]
        self.assertEqual(sorted(rendering.resolve(once, True, NODE, True)[0]), sorted(once))

    def test_image_detection_and_lxc_node(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(rendering.image_gralloc(tmp))
            hw = pathlib.Path(tmp, "vendor/lib64/hw")
            hw.mkdir(parents=True)
            (hw / "android.hardware.graphics.mapper@4.0-impl.minigbm_gbm_mesa.so").touch()
            self.assertEqual(rendering.image_gralloc(tmp), rendering.MINIGBM)
            nodes = pathlib.Path(tmp, "config_nodes")
            nodes.write_text("lxc.mount.entry = tmpfs dev tmpfs nosuid 0 0\n")
            self.assertTrue(rendering.ensure_gpu_node(NODE, str(nodes)))
            self.assertFalse(rendering.ensure_gpu_node(NODE, str(nodes)))
            self.assertEqual(nodes.read_text().count("renderD128 dev/dri/renderD128"), 1)


class Toggle(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)
        self.args = types.SimpleNamespace(config=str(self.tmp / "waydroid.cfg"), work=tmp.name)
        self.prop = str(self.tmp / "waydroid.prop")

    def applied(self, mode, reason):
        pathlib.Path(self.prop).write_text("{}={}\n{}={}\n".format(
            rendering.MODE_PROP, mode, rendering.REASON_PROP, reason))

    def report(self, stats=None):
        with mock.patch.object(display, "running_bridge_pid", return_value=1 if stats else None), \
                mock.patch.object(display, "read_stats", return_value=stats):
            return display.gpu_report(self.args, prop_path=self.prop)

    def set_gpu(self, mode):
        with mock.patch.object(os, "geteuid", return_value=0):
            display.set_gpu(self.args, mode)
        return tools.config.load(self.args)["waydroid"].get("drm_device")

    def test_setting_is_saved_and_a_chosen_node_survives(self):
        pathlib.Path(self.args.config).write_text("[waydroid]\ndrm_device = /dev/dri/renderD129\n")
        self.assertEqual(self.set_gpu("off"), "none")
        self.assertEqual(self.set_gpu("off"), "none")
        self.assertEqual(self.set_gpu("on"), "/dev/dri/renderD129")

    def test_status_separates_setting_applied_and_observed(self):
        self.assertIn("when AndroiX starts", self.report()["verdict"])
        self.applied("hardware", "gpu")
        self.assertIn("no frames seen", self.report()["verdict"])
        ok = self.report({"gpu": {"dmabuf_frames": 5, "shm_frames": 1}})
        self.assertEqual((ok["observed"], ok["restart_needed"]), ("hardware", False))
        self.assertIn("verified", ok["verdict"])
        bad = self.report({"gpu": {"dmabuf_frames": 0, "shm_frames": 9}})
        self.assertIn("MISMATCH", bad["verdict"])
        self.set_gpu("off")
        self.assertTrue(self.report()["restart_needed"])
        self.applied("software", "gpu-off")
        self.assertFalse(self.report()["restart_needed"])
        self.set_gpu("on")
        self.assertTrue(self.report()["restart_needed"])

    def test_bridge_probe_failure_means_software(self):
        reply = types.SimpleNamespace(stdout='{"dmabuf": false, "reason": "x"}')
        with mock.patch.object(display, "engine_gpu_node", return_value=NODE), \
                mock.patch.object(display, "find_binary", return_value="/bin/bridge"):
            self.assertFalse(display.bridge_shows_gpu_buffers(run=lambda *a, **k: reply))
            reply.stdout = "garbage"
            self.assertFalse(display.bridge_shows_gpu_buffers(run=lambda *a, **k: reply))
            reply.stdout = '{"dmabuf": true}'
            self.assertTrue(display.bridge_shows_gpu_buffers(run=lambda *a, **k: reply))

    def test_a_running_bridge_answers_for_itself(self):
        stats = {"pid": 7, "gpu": {"dmabuf": False}}
        with mock.patch.object(display, "read_stats", return_value=stats), \
                mock.patch.object(display, "is_bridge_pid", return_value=True):
            self.assertFalse(display.bridge_shows_gpu_buffers(run=self.fail))
            stats["gpu"]["dmabuf"] = True
            self.assertTrue(display.bridge_shows_gpu_buffers(run=self.fail))

    def test_manager_model(self):
        self.assertEqual(model.gpu_set_argv(False)[-3:], ["display", "gpu", "off"])
        self.assertEqual(model.parse_gpu('log\n{"setting": "on", "verdict": "v"}')["setting"], "on")
        self.assertIsNone(model.parse_gpu("Error: nope"))


if __name__ == "__main__":
    unittest.main()
