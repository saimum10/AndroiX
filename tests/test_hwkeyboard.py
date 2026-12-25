# SPDX-License-Identifier: GPL-3.0-or-later
import os
import tempfile
import unittest
import xml.etree.ElementTree as ET
from unittest import mock

from tests import _engine  # noqa: F401  (stand-in for gbinder, before tools.helpers)
import tools.config
from tools.helpers import hwkeyboard, images, inputcfg


class HardwareKeyboard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.overlay = os.path.join(self.tmp.name, "overlay")
        self.image = os.path.join(self.tmp.name, "rootfs")
        self.path = os.path.join(self.overlay, hwkeyboard.RELATIVE)

    def names(self):
        return [d.get("name") for d in ET.parse(self.path).getroot()]

    def test_off_then_on(self):
        self.assertTrue(hwkeyboard.apply(self.overlay, self.image, False))
        self.assertTrue(hwkeyboard.apply(self.overlay, self.image, False))
        self.assertEqual(self.names(), ["wayland_keyboard"])
        self.assertTrue(hwkeyboard.apply(self.overlay, self.image, True))
        self.assertFalse(os.path.exists(self.path))

    def test_keeps_the_list_of_the_image(self):
        image = os.path.join(self.image, hwkeyboard.RELATIVE)
        os.makedirs(os.path.dirname(image))
        with open(image, "w") as f:
            f.write('<devices>\n<device name="other" />\n</devices>\n')
        hwkeyboard.apply(self.overlay, self.image, False)
        self.assertEqual(self.names(), ["other", "wayland_keyboard"])

    def test_a_file_of_the_user_is_left_alone(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as f:
            f.write("<devices/>")
        for enabled in (False, True):
            hwkeyboard.apply(self.overlay, self.image, enabled)
            with open(self.path) as f:
                self.assertEqual(f.read(), "<devices/>")

    def test_setting_is_saved_and_not_passed_to_the_bridge(self):
        env = {"XDG_CONFIG_HOME": self.tmp.name}
        cfg = inputcfg.load(env)
        inputcfg.check("hardware-keyboard", "off")
        cfg["hardware-keyboard"] = "off"
        inputcfg.save(cfg, env)
        self.assertEqual(inputcfg.load(env)["hardware-keyboard"], "off")
        self.assertEqual(inputcfg.bridge_args(inputcfg.load(env)), [])

    def test_container_start_follows_the_session(self):
        defaults = {"overlay": self.overlay, "rootfs": self.image,
                    "overlay_rw": self.tmp.name, "overlay_work": self.tmp.name}
        with mock.patch.dict(tools.config.defaults, defaults), \
                mock.patch.object(tools.config, "load", return_value={"waydroid": {"mount_overlays": "True"}}), \
                mock.patch.object(images.helpers, "mount"), \
                mock.patch.object(images, "make_prop"):
            args = mock.MagicMock()
            images.mount_rootfs(args, self.tmp.name, {"hardware_keyboard": "off"})
            self.assertEqual(self.names(), ["wayland_keyboard"])
            images.mount_rootfs(args, self.tmp.name, {})
            self.assertFalse(os.path.exists(self.path))


if __name__ == "__main__":
    unittest.main()
