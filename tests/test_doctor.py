"""`androix doctor`: every check against a fake host, plus the standard-library-only entry path."""
import io
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

import _engine  # noqa: F401  (sys.path / gbinder stub)
from tools import doctor

ROOT = Path(__file__).resolve().parents[1]

CFG = "[waydroid]\nimages_path = /var/lib/waydroid/images\nvendor_type = MAINLINE\n"


class FakeHost(doctor.Host):
    def __init__(self, files=None, paths=(), env=None, run=None, modules=(), tools=(), machine="x86_64",
                 kconfig=None, free=50 * 2**30, uid=1000):
        self.files = dict(files or {})
        self.paths = set(paths) | set(self.files)
        self._env = dict(env or {})
        self._run = dict(run or {})
        self.modules = set(modules)
        self.tools = set(tools)
        self._machine = machine
        self._kconfig = kconfig or {}
        self.free = free
        self._uid = uid

    def read(self, path): return self.files.get(path)
    def exists(self, path): return path in self.paths
    def isdir(self, path): return path in self.paths
    def glob(self, pattern):
        prefix = pattern.rstrip("*")
        return sorted(p for p in self.paths if p.startswith(prefix))
    def env(self, name, default=None): return self._env.get(name, default)
    def which(self, name): return "/usr/bin/" + name if name in self.tools else None
    def run(self, cmd, timeout=10): return self._run.get(tuple(cmd), (None, ""))
    def has_module(self, name): return name in self.modules
    def uname_release(self): return "6.12.0-test"
    def machine(self): return self._machine
    def uid(self): return self._uid
    def disk_free(self, path): return self.free
    def kernel_config(self): return self._kconfig


BRIDGE = "/usr/lib/androix/bin/androix-bridge"
PROBE = {"display": ":0", "screen_width": 1920, "screen_height": 1080, "dpi": 96.0, "refresh_hz": 60.0,
         "mit_shm": {"present": True, "version": "1.2", "fd_passing_version": True}}

ALL_TOOLS = ("lxc-start", "lxc-stop", "lxc-attach", "lxc-info", "lxc-freeze", "lxc-unfreeze", "ip", "dnsmasq",
             "iptables", "modprobe", "pactl", "sudo")


def good_host(**over):
    files = {
        "/etc/os-release": 'PRETTY_NAME="Debian GNU/Linux 13 (trixie)"\nID=debian\nVERSION_ID="13"\n',
        "/proc/cpuinfo": "flags : sse sse2 ssse3 sse4_2\n",
        "/proc/filesystems": "nodev\tproc\nnodev\toverlay\nnodev\tbinder\n",
        "/var/lib/waydroid/waydroid.cfg": CFG,
    }
    paths = ["/run/dbus/system_bus_socket", "/usr/share/dbus-1/system.d/id.waydro.Container.conf",
             "/usr/share/dbus-1/system-services/id.waydro.Container.service",
             "/usr/share/polkit-1/actions/id.waydro.Container.policy",
             "/usr/lib/systemd/system/androix-container.service", "/usr/lib/systemd/user/androix-session.service",
             "/var/lib/waydroid/images/system.img", "/var/lib/waydroid/images/vendor.img",
             "/usr/lib/androix/bin/androix-bridge",
             "/dev/loop-control", "/dev/dri/renderD128", "/run/user/1000", "/run/user/1000/bus",
             "/run/user/1000/pulse/native", "/sys/fs/cgroup/cgroup.controllers"]
    kw = dict(files=files, paths=paths, tools=ALL_TOOLS, modules=("dbus", "gi", "gbinder"),
              env={"XDG_SESSION_TYPE": "x11", "DISPLAY": ":0", "XDG_RUNTIME_DIR": "/run/user/1000"},
              run={("systemctl", "is-active", doctor.CONTAINER_UNIT): (3, "inactive"),
                   ("lxc-info", "--version"): (0, "6.0.4"),
                   (BRIDGE, "--probe"): (0, json.dumps(PROBE))})
    for k, v in over.items():
        if k == "files":
            kw["files"].update(v)
        elif k == "paths":
            kw["paths"] = [p for p in kw["paths"] if p not in v.get("remove", ())] + list(v.get("add", ()))
        elif k == "env":
            kw["env"].update(v)
        elif k == "run":
            kw["run"].update(v)
        else:
            kw[k] = v
    kw["paths"] = list(kw["paths"])
    return FakeHost(**kw)


def result(results, cid):
    return next(r for r in results if r["id"] == cid)


class DoctorChecks(unittest.TestCase):
    def test_healthy_debian13_has_no_fail_or_warn(self):
        res = doctor.run_checks(good_host())
        bad = [(r["id"], r["level"], r["summary"]) for r in res if r["level"] in (doctor.FAIL, doctor.WARN)]
        self.assertEqual(bad, [])
        self.assertEqual(len(res), len(doctor.CHECKS))

    def test_x11_bridge_check(self):
        r = result(doctor.run_checks(good_host()), "x11-bridge")
        self.assertEqual(r["level"], doctor.PASS)
        self.assertIn("zero-copy MIT-SHM", r["summary"])
        self.assertIn("1920x1080", r["summary"])

    def test_x11_bridge_not_installed_warns_with_the_build_hint_and_headless_note(self):
        r = result(doctor.run_checks(good_host(paths={"remove": [BRIDGE]})), "x11-bridge")
        self.assertEqual(r["level"], doctor.WARN)
        self.assertIn("--headless", r["summary"])
        self.assertIn("make bridge", r["hint"])

    def test_x11_bridge_without_display_is_only_info(self):
        host = good_host(env={"DISPLAY": ""})
        host._env.pop("DISPLAY")
        r = result(doctor.run_checks(host), "x11-bridge")
        self.assertEqual(r["level"], doctor.INFO)
        self.assertIn("not probed", r["summary"])

    def test_x11_bridge_unusable_display_and_missing_shm_fd_warn(self):
        r = result(doctor.run_checks(good_host(run={(BRIDGE, "--probe"): (1, "")})), "x11-bridge")
        self.assertEqual(r["level"], doctor.WARN)
        self.assertIn("androix-bridge --probe", r["summary"])
        slow = dict(PROBE, mit_shm={"present": False, "version": "0.0", "fd_passing_version": False})
        r = result(doctor.run_checks(good_host(run={(BRIDGE, "--probe"): (0, json.dumps(slow))})), "x11-bridge")
        self.assertEqual(r["level"], doctor.WARN)
        self.assertIn("PutImage", r["summary"])
        r = result(doctor.run_checks(good_host(run={(BRIDGE, "--probe"): (0, "garbage")})), "x11-bridge")
        self.assertEqual(r["level"], doctor.WARN)

    def test_x11_bridge_env_override(self):
        r = result(doctor.run_checks(good_host(env={"ANDROIX_BRIDGE": "/opt/nope"})), "x11-bridge")
        self.assertEqual(r["level"], doctor.WARN)
        self.assertIn("/opt/nope", r["summary"])

    def test_other_os_warns(self):
        res = doctor.run_checks(good_host(files={"/etc/os-release": 'PRETTY_NAME="Ubuntu 24.04"\nID=ubuntu\nVERSION_ID="24.04"\n'}))
        self.assertEqual(result(res, "os")["level"], doctor.WARN)

    def test_binder_missing_is_fail_and_names_kernel_options(self):
        host = good_host(files={"/proc/filesystems": "nodev\toverlay\n"},
                         kconfig={"CONFIG_ANDROID_BINDER_IPC": "m"})
        r = result(doctor.run_checks(host), "binder")
        self.assertEqual(r["level"], doctor.FAIL)
        self.assertIn("CONFIG_ANDROID_BINDER_IPC=m", r["summary"])
        self.assertIn("CONFIG_ANDROID_BINDERFS", r["hint"])

    def test_binder_via_module_passes(self):
        host = good_host(files={"/proc/filesystems": "nodev\toverlay\n"},
                         run={("modinfo", "binder_linux"): (0, "filename: ...")})
        r = result(doctor.run_checks(host), "binder")
        self.assertEqual(r["level"], doctor.PASS)
        self.assertIn("binder_linux", r["summary"])

    def test_binderfs_word_must_match_exactly(self):
        # a filesystem called "binder_foo" or "nodev binderfs-x" must not count
        host = good_host(files={"/proc/filesystems": "nodev\tbinder_foo\nnodev\toverlay\n"})
        self.assertEqual(result(doctor.run_checks(host), "binder")["level"], doctor.FAIL)

    def test_stock_waydroid_conflicts(self):
        r = result(doctor.run_checks(good_host(paths={"add": ["/usr/bin/waydroid"]})), "conflict")
        self.assertEqual(r["level"], doctor.FAIL)
        self.assertIn("/usr/bin/waydroid", r["summary"])

    def test_not_initialized_and_missing_images(self):
        host = good_host()
        del host.files["/var/lib/waydroid/waydroid.cfg"]
        r = result(doctor.run_checks(host), "initialized")
        self.assertEqual(r["level"], doctor.FAIL)
        self.assertEqual(r["hint"], "sudo androix init")
        host = good_host(paths={"remove": ["/var/lib/waydroid/images/vendor.img"]})
        r = result(doctor.run_checks(host), "initialized")
        self.assertEqual(r["level"], doctor.FAIL)
        self.assertIn("vendor.img", r["summary"])

    def test_custom_images_path_from_config(self):
        host = good_host(files={"/var/lib/waydroid/waydroid.cfg": "[waydroid]\nimages_path = /srv/img\n"},
                         paths={"add": ["/srv/img/system.img", "/srv/img/vendor.img"]})
        self.assertEqual(result(doctor.run_checks(host), "initialized")["level"], doctor.PASS)

    def test_missing_gbinder_is_fail_with_backports_hint(self):
        r = result(doctor.run_checks(good_host(modules=("dbus", "gi"))), "python-modules")
        self.assertEqual(r["level"], doctor.FAIL)
        self.assertIn("gbinder", r["summary"])
        self.assertIn("trixie-backports", r["hint"])

    def test_missing_lxc_and_net_tools(self):
        host = good_host(tools=("modprobe", "sudo", "xclip"))
        res = doctor.run_checks(host)
        self.assertEqual(result(res, "lxc")["level"], doctor.FAIL)
        self.assertEqual(result(res, "net-tools")["level"], doctor.FAIL)
        self.assertIn("dnsmasq", result(res, "net-tools")["summary"])

    def test_session_types(self):
        self.assertEqual(result(doctor.run_checks(good_host(env={"XDG_SESSION_TYPE": "wayland"})), "session-type")["level"], doctor.WARN)
        self.assertEqual(result(doctor.run_checks(good_host(env={"XDG_SESSION_TYPE": "tty"})), "session-type")["level"], doctor.INFO)

    def test_user_session_without_runtime_dir(self):
        host = good_host(env={"XDG_RUNTIME_DIR": ""}, paths={"remove": ["/run/user/1000", "/run/user/1000/bus"]})
        self.assertEqual(result(doctor.run_checks(host), "user-session")["level"], doctor.FAIL)
        host = good_host(env={"XDG_RUNTIME_DIR": ""})  # /run/user/1000 exists: start() can use it
        self.assertEqual(result(doctor.run_checks(host), "user-session")["level"], doctor.WARN)

    def test_missing_dbus_policy_is_fail(self):
        host = good_host(paths={"remove": ["/usr/share/dbus-1/system.d/id.waydro.Container.conf"]})
        self.assertEqual(result(doctor.run_checks(host), "dbus-files")["level"], doctor.FAIL)

    def test_audio_socket_missing_warns(self):
        host = good_host(paths={"remove": ["/run/user/1000/pulse/native"]})
        self.assertEqual(result(doctor.run_checks(host), "audio")["level"], doctor.WARN)

    def test_arch_needs_ssse3(self):
        host = good_host(files={"/proc/cpuinfo": "flags : sse sse2\n"})
        self.assertEqual(result(doctor.run_checks(host), "arch")["level"], doctor.FAIL)
        host = good_host(files={"/proc/cpuinfo": "flags : ssse3\n"})
        self.assertEqual(result(doctor.run_checks(host), "arch")["level"], doctor.INFO)  # x86 fallback image

    def test_low_disk_warns(self):
        self.assertEqual(result(doctor.run_checks(good_host(free=1 * 2**30)), "disk")["level"], doctor.WARN)

    def test_container_unit_states(self):
        host = good_host(run={("systemctl", "is-active", doctor.CONTAINER_UNIT): (3, "failed")})
        r = result(doctor.run_checks(host), "container-unit")
        self.assertEqual(r["level"], doctor.WARN)
        self.assertIn("journalctl", r["hint"])

    def test_a_crashing_check_does_not_hide_the_others(self):
        orig = doctor.CHECKS
        try:
            doctor.CHECKS = [("boom", "x", "Boom", lambda h: 1 / 0)] + list(orig)
            res = doctor.run_checks(good_host())
        finally:
            doctor.CHECKS = orig
        self.assertEqual(res[0]["level"], doctor.WARN)
        self.assertIn("crashed", res[0]["summary"])
        self.assertEqual(len(res), len(orig) + 1)


class DoctorOutput(unittest.TestCase):
    def test_exit_code_and_json(self):
        class A:
            json = True
        out = io.StringIO()
        rc = doctor.run(A, host=good_host(), out=out)
        data = json.loads(out.getvalue())
        self.assertEqual(rc, 0)
        self.assertEqual(data["summary"]["fail"], 0)
        self.assertEqual({r["id"] for r in data["results"]}, {c[0] for c in doctor.CHECKS})
        out = io.StringIO()
        self.assertEqual(doctor.run(A, host=good_host(files={"/proc/filesystems": ""}, modules=("dbus",)), out=out), 1)

    def test_text_shows_hints_only_for_warn_and_fail(self):
        res = doctor.run_checks(good_host(modules=("dbus", "gi")))
        text = doctor.render_text(res)
        self.assertIn("[FAIL] Python modules", text)
        self.assertIn("-> apt install python3-gbinder", text)
        self.assertIn("will stop `androix start`", text)
        self.assertNotIn("\033", text)
        ok_text = doctor.render_text(doctor.run_checks(good_host()))
        self.assertIn("all checks passed", ok_text)
        self.assertNotIn("->", ok_text)

    def test_kernel_config_parser(self):
        class H(doctor.Host):
            def uname_release(self): return "x"
            def exists(self, p): return p == "/boot/config-x"
            def read(self, p): return "# c\nCONFIG_ANDROID_BINDER_IPC=y\nCONFIG_ANDROID_BINDERFS=m\n# CONFIG_FOO is not set\n"
        self.assertEqual(H().kernel_config(), {"CONFIG_ANDROID_BINDER_IPC": "y", "CONFIG_ANDROID_BINDERFS": "m"})


class DoctorWithoutEngine(unittest.TestCase):
    """doctor must run when python3-gbinder (or dbus/gi) cannot be imported at all."""

    def _run(self, *argv):
        code = ("import sys; sys.modules['gbinder'] = None; sys.argv = ['androix'] + %r; "
                "sys.path.insert(0, %r); import tools; sys.exit(tools.main())" % (list(argv), str(ROOT)))
        return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)

    def test_doctor_runs_and_reports_gbinder(self):
        r = self._run("doctor", "--json")
        data = json.loads(r.stdout)
        mod = next(x for x in data["results"] if x["id"] == "python-modules")
        self.assertEqual(mod["level"], "FAIL")
        self.assertIn("gbinder", mod["summary"])
        self.assertEqual(r.returncode, 1)

    def test_other_commands_explain_instead_of_crashing(self):
        r = self._run("start", "--headless")
        self.assertEqual(r.returncode, 1)
        self.assertIn("androix doctor", r.stdout)
        self.assertNotIn("Traceback", r.stderr)


if __name__ == "__main__":
    unittest.main()
