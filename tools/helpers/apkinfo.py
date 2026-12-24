# AndroiX (Phase 8): read package name and version from an APK on the host (no aapt needed).
# SPDX-License-Identifier: GPL-3.0-or-later
#
# AndroidManifest.xml inside an APK is Android's binary XML. Only what AndroiX needs is read:
# the attributes of the <manifest> element.
import struct
import zipfile

CHUNK_STRING_POOL = 0x0001
CHUNK_XML = 0x0003
CHUNK_RESOURCE_MAP = 0x0180
CHUNK_START_ELEMENT = 0x0102
RES_VERSION_CODE = 0x0101021b
RES_VERSION_NAME = 0x0101021c
RES_MIN_SDK = 0x0101020c
RES_NAMES = {RES_VERSION_CODE: "versionCode", RES_VERSION_NAME: "versionName", RES_MIN_SDK: "minSdkVersion"}
TYPE_STRING = 0x03
MAX_MANIFEST = 16 * 1024 * 1024


class ApkError(ValueError):
    pass


def _length8(data, off):
    n = data[off]
    if n & 0x80:
        return ((n & 0x7f) << 8) | data[off + 1], off + 2
    return n, off + 1


def _string_pool(data, start):
    header = struct.unpack_from("<H", data, start + 2)[0]
    count, _styles, flags, strings_start = struct.unpack_from("<IIII", data, start + 8)
    if count > len(data) // 4:
        raise ApkError("damaged string pool")
    out = []
    for i in range(count):
        off = start + strings_start + struct.unpack_from("<I", data, start + header + 4 * i)[0]
        if flags & 0x100:                                   # UTF-8
            _chars, off = _length8(data, off)
            size, off = _length8(data, off)
            out.append(data[off:off + size].decode("utf-8", "replace"))
        else:
            size = struct.unpack_from("<H", data, off)[0]
            off += 2
            if size & 0x8000:
                size = ((size & 0x7fff) << 16) | struct.unpack_from("<H", data, off)[0]
                off += 2
            out.append(data[off:off + 2 * size].decode("utf-16-le", "replace"))
    return out


def _attributes(data, ext, strings, resources):
    _name, attr_start, attr_size, count = struct.unpack_from("<4xIHHH", data, ext)
    attrs = {}
    for i in range(count):
        a = ext + attr_start + i * attr_size
        _ns, key, raw, _sz, _res0, dtype, value = struct.unpack_from("<IIIHBBI", data, a)
        res = resources[key] if key < len(resources) else None
        label = RES_NAMES.get(res) or strings[key]
        if raw != 0xFFFFFFFF:
            attrs[label] = strings[raw]
        elif dtype == TYPE_STRING:
            attrs[label] = strings[value]
        else:
            attrs[label] = value
    return attrs


def parse_manifest(data):
    """Attributes of <manifest> as {name: str | int}, plus minSdkVersion from <uses-sdk>."""
    try:
        kind, header = struct.unpack_from("<HH", data, 0)
        if kind != CHUNK_XML:
            raise ApkError("AndroidManifest.xml is not Android binary XML")
        strings, resources, off, manifest = [], [], header, None
        while off + 8 <= len(data):
            kind, header, size = struct.unpack_from("<HHI", data, off)
            if size < 8 or off + size > len(data):
                raise ApkError("damaged AndroidManifest.xml")
            if kind == CHUNK_STRING_POOL:
                strings = _string_pool(data, off)
            elif kind == CHUNK_RESOURCE_MAP:
                resources = list(struct.unpack_from("<{}I".format((size - header) // 4), data, off + header))
            elif kind == CHUNK_START_ELEMENT:
                ext = off + header
                element = strings[struct.unpack_from("<4xI", data, ext)[0]]
                if manifest is None:
                    if element != "manifest":
                        raise ApkError("the first element of AndroidManifest.xml is not <manifest>")
                    manifest = _attributes(data, ext, strings, resources)
                elif element == "uses-sdk":
                    sdk = _attributes(data, ext, strings, resources).get("minSdkVersion")
                    if isinstance(sdk, int):
                        manifest["minSdkVersion"] = sdk
                    return manifest
            off += size
    except (struct.error, IndexError) as e:
        raise ApkError("damaged AndroidManifest.xml ({})".format(e))
    if manifest is not None:
        return manifest
    raise ApkError("AndroidManifest.xml has no <manifest> element")


def read_part(path):
    """{'package', 'version_code', 'version_name', 'split', 'min_sdk'} of one APK, else ApkError."""
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            if "AndroidManifest.xml" not in names:
                if any(n.lower().endswith(".apk") for n in names):
                    raise ApkError("this is a bundle of split APKs, not an APK")
                raise ApkError("not an APK (no AndroidManifest.xml)")
            if z.getinfo("AndroidManifest.xml").file_size > MAX_MANIFEST:
                raise ApkError("AndroidManifest.xml is unreasonably large")
            data = z.read("AndroidManifest.xml")
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError) as e:
        raise ApkError("not a readable APK: {}".format(e))
    except OSError as e:
        raise ApkError(str(e))
    attrs = parse_manifest(data)
    package = attrs.get("package")
    if not isinstance(package, str) or not package:
        raise ApkError("the manifest names no package")
    code = attrs.get("versionCode")
    if isinstance(code, str):
        code = int(code) if code.isdigit() else None
    name = attrs.get("versionName")
    return {"package": package, "version_code": code,
            "version_name": name if isinstance(name, str) else None,
            "split": attrs.get("split") or None, "min_sdk": attrs.get("minSdkVersion")}


def read_apk(path):
    """{'package', 'version_code', 'version_name'} of an installable single APK, else ApkError."""
    info = read_part(path)
    if info.pop("split"):
        raise ApkError("this is one part of a split APK set; it cannot be installed on its own")
    info.pop("min_sdk")
    return info
