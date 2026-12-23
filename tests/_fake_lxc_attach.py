#!/usr/bin/env python3
"""Stands in for lxc-attach: a tiny fake package manager. State: $FAKE_PM_STATE (JSON)."""
import io
import json
import os
import sys
import zipfile

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)) if "FAKE_ROOT" not in os.environ
                else os.environ["FAKE_ROOT"] + "/tests")
sys.path.insert(0, os.environ["FAKE_ROOT"] + "/tools/helpers")
import apkinfo  # noqa: E402

argv = sys.argv[sys.argv.index("--") + 1:]
path = os.environ["FAKE_PM_STATE"]
state = json.load(open(path))
state["log"].append(argv)
apps = state["apps"]
tool, rest = os.path.basename(argv[0]), argv[1:]
if tool == "dumpsys":
    pkg = rest[1]
    if pkg in apps:
        print("Packages:\n  Package [{}] (1):\n    versionCode={} minSdk=21\n    versionName={}\n"
              "    flags=[ HAS_CODE ]\n    lastUpdateTime=2026-01-01 10:00:00".format(pkg, apps[pkg], apps[pkg]))
    else:
        print("Unable to find package: " + pkg)
elif tool == "pm" and rest[0] == "install":
    data = sys.stdin.buffer.read()
    assert len(data) == int(rest[rest.index("-S") + 1]), "size mismatch"
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        info = apkinfo.parse_manifest(z.read("AndroidManifest.xml"))
    pkg, code = info["package"], info["versionCode"]
    if apps.get(pkg, 0) > code:
        print("Failure [INSTALL_FAILED_VERSION_DOWNGRADE: Downgrade detected]")
    else:
        apps[pkg] = code
        print("Success")
elif tool == "pm" and rest[0] in ("uninstall", "clear"):
    if rest[1] in apps:
        if rest[0] == "uninstall":
            del apps[rest[1]]
        print("Success")
    else:
        print("Failure [DELETE_FAILED_INTERNAL_ERROR]" if rest[0] == "uninstall" else "Failed")
elif tool == "pm" and rest[0] == "list":
    for pkg, code in apps.items():
        print("package:{} versionCode:{}".format(pkg, code))
elif tool == "cmd" and rest[1] == "query-activities":
    print("2 activities found:\n  Activity #0:\n    priority=0\n    com.android.launcher3/.Launcher\n"
          "  Activity #1:\n    com.android.settings/.FallbackHome")
elif tool == "cmd" and rest[1] == "resolve-activity":
    print("priority=0\ncom.android.launcher3/.Launcher")
elif tool == "cmd" and rest[1] == "set-home-activity":
    print("Success")
elif tool == "am":
    print("Starting: Intent { }")
json.dump(state, open(path, "w"))
