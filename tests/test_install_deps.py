import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/install-deps-debian13.sh"


class InstallDepsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        tmp = Path(self._tmp.name)
        (tmp / "debian13").write_text('ID=debian\nVERSION_ID="13"\n')
        (tmp / "ubuntu").write_text('ID=ubuntu\nVERSION_ID="24.04"\n')
        for name, cand in (("apt-ok", "1.3.1+ds-1~bpo13+1"), ("apt-none", "(none)")):
            f = tmp / name
            f.write_text(f'#!/bin/sh\necho "python3-gbinder:"\necho "  Candidate: {cand}"\n')
            f.chmod(0o755)
        self.tmp = tmp

    def run_script(self, release, apt, *args):
        env = dict(os.environ, ANDROIX_OS_RELEASE=str(self.tmp / release), ANDROIX_APT_CACHE=str(self.tmp / apt))
        return subprocess.run([str(SCRIPT), *args], capture_output=True, text=True, env=env)

    def test_refuses_other_distros(self):
        r = self.run_script("ubuntu", "apt-ok", "--dry-run")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Debian 13", r.stderr)

    def test_force_allows_other_distros(self):
        self.assertEqual(self.run_script("ubuntu", "apt-ok", "--dry-run", "--force").returncode, 0)

    def test_runtime_dry_run_lists_engine_deps(self):
        r = self.run_script("debian13", "apt-ok", "--dry-run", "--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        for pkg in ("lxc", "python3-dbus", "python3-gi", "dnsmasq-base", "libx11-6", "pulseaudio-utils", "python3-gbinder", "libgbinder1"):
            self.assertIn(pkg, r.stdout)
        self.assertNotIn("meson", r.stdout)

    def test_missing_gbinder_candidate_gives_backports_hint(self):
        r = self.run_script("debian13", "apt-none", "--dry-run")
        self.assertEqual(r.returncode, 3)
        self.assertIn("trixie-backports", r.stderr)

    def test_skip_gbinder_continues(self):
        r = self.run_script("debian13", "apt-none", "--dry-run", "--skip-gbinder")
        self.assertEqual(r.returncode, 0)
        self.assertIn("skipped", r.stderr)

    def test_groups_and_pyclip(self):
        r = self.run_script("debian13", "apt-ok", "--build", "--bridge-dev", "--pyclip", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("meson", r.stdout)
        self.assertIn("libwayland-dev", r.stdout)
        self.assertIn("--target /usr/lib/androix/pylibs pyclip", r.stdout)
        self.assertNotIn("lxc", r.stdout)

    def test_bridge_dev_lists_what_the_bridge_really_needs(self):
        r = self.run_script("debian13", "apt-ok", "--list", "bridge-dev")
        pkgs = r.stdout.split()
        for needed in ("libwayland-dev", "libwayland-bin", "wayland-protocols", "libxcb1-dev", "libxcb-shm0-dev",
                       "libxcb-randr0-dev", "libxcb-keysyms1-dev", "zlib1g-dev"):
            self.assertIn(needed, pkgs)
        self.assertNotIn("libdrm-dev", pkgs)         # not used by the bridge (no dmabuf path)

    def test_list_is_machine_readable(self):
        r = self.run_script("debian13", "apt-ok", "--list", "gbinder")
        self.assertEqual(r.stdout.split(), ["python3-gbinder", "libgbinder1"])


if __name__ == "__main__":
    unittest.main()
