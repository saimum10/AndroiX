"""Builds a small Android binary XML manifest + APK for tests (synthetic, not produced by aapt)."""
import struct
import zipfile

ANDROID_IDS = {"versionCode": 0x0101021b, "versionName": 0x0101021c}


def _pool(strings, utf8):
    blobs, offsets, pos = [], [], 0
    for s in strings:
        if utf8:
            raw = s.encode()
            b = bytes([len(s), len(raw)]) + raw + b"\0"
        else:
            b = struct.pack("<H", len(s)) + s.encode("utf-16-le") + b"\0\0"
        offsets.append(pos)
        blobs.append(b)
        pos += len(b)
    data = b"".join(blobs)
    data += b"\0" * (-len(data) % 4)
    start = 28 + 4 * len(strings)
    head = struct.pack("<HHIIIIII", 1, 28, start + len(data), len(strings), 0, 0x100 if utf8 else 0, start, 0)
    return head + struct.pack("<{}I".format(len(offsets)), *offsets) + data


def manifest(package="org.example.app", code=7, name="1.2", utf8=True, split=None, blank_names=False,
             min_sdk=None):
    keys = ["versionCode", "versionName", "package"] + (["split"] if split else [])
    shown = ["" if blank_names and k in ANDROID_IDS else k for k in keys]   # obfuscators blank these
    strings = shown + ["manifest", package, name] + ([split] if split else [])
    if min_sdk:
        strings += ["uses-sdk", "minSdkVersion"]
    at = {s: i for i, s in enumerate(strings) if s}
    none = 0xFFFFFFFF
    attrs = [(0, none, 0x10, code), (1, at[name], 0x03, at[name]), (2, at[package], 0x03, at[package])]
    if split:
        attrs.append((3, at[split], 0x03, at[split]))
    body = struct.pack("<IIHHHHHH", none, at["manifest"], 20, 20, len(attrs), 0, 0, 0)
    for key, raw, dtype, value in attrs:
        body += struct.pack("<IIIHBBI", none, key, raw, 8, 0, dtype, value)
    element = struct.pack("<HHIII", 0x0102, 16, 16 + len(body), 1, none) + body
    resources = struct.pack("<HHIII", 0x0180, 8, 16, ANDROID_IDS["versionCode"], ANDROID_IDS["versionName"])
    inner = _pool(strings, utf8) + resources + element
    if min_sdk:     # found by name: the resource map above only covers the <manifest> attributes
        sdk = struct.pack("<IIHHHHHH", none, at["uses-sdk"], 20, 20, 1, 0, 0, 0)
        sdk += struct.pack("<IIIHBBI", none, at["minSdkVersion"], none, 8, 0, 0x10, min_sdk)
        inner += struct.pack("<HHIII", 0x0102, 16, 16 + len(sdk), 2, none) + sdk
    return struct.pack("<HHI", 3, 8, 8 + len(inner)) + inner


def apk(path, **kw):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("AndroidManifest.xml", manifest(**kw))
    return str(path)
