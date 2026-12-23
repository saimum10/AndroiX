"""Phase 5, C part that needs neither Wayland nor X11: bridge/src/winmap.c and bridge/src/png.c.

The C code is compiled here with plain gcc (+ zlib) with strict warnings, and driven by
bridge/test/test-winmap.c. PNG test files are produced by this file with an independent encoder
(all five row filters, every colour type and bit depth) and, where Pillow is installed, by Pillow;
the expected pixels are computed in Python, never by the code under test.

Skipped (never failed) when gcc or the zlib headers are missing."""
import os
import random
import shutil
import struct
import subprocess
import tempfile
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / "bridge"
CAN_BUILD = shutil.which("gcc") is not None and any(
    os.path.exists(os.path.join(d, "zlib.h")) for d in ("/usr/include", "/usr/local/include"))

try:
    from PIL import Image
except ImportError:      # Pillow is optional
    Image = None


# ---------------------------------------------------------------------------------------
# an independent PNG encoder
# ---------------------------------------------------------------------------------------
def chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)


def pack_samples(samples, depth):
    if depth == 8:
        return bytes(samples)
    if depth == 16:
        return b"".join(struct.pack(">H", s) for s in samples)
    bits = "".join(format(s, "0{}b".format(depth)) for s in samples)
    bits += "0" * (-len(bits) % 8)
    return bytes(int(bits[i:i + 8], 2) for i in range(0, len(bits), 8))


def paeth(a, b, c):
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    return a if pa <= pb and pa <= pc else (b if pb <= pc else c)


def filter_row(ftype, row, prev, bpp):
    out = bytearray([ftype])
    for i, x in enumerate(row):
        a = row[i - bpp] if i >= bpp else 0
        b = prev[i] if prev else 0
        c = prev[i - bpp] if prev and i >= bpp else 0
        pred = (0, a, b, (a + b) // 2, paeth(a, b, c))[ftype]
        out.append((x - pred) & 0xFF)
    return bytes(out)


CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}


def make_png(w, h, ctype, depth, rows, filters=(0,), palette=None, trns=None, interlace=0, split_idat=False):
    """rows: list of lists of samples (w * channels each)."""
    bpp = max(1, CHANNELS[ctype] * depth // 8)
    packed = [pack_samples(r, depth) for r in rows]
    raw = b"".join(filter_row(filters[y % len(filters)], packed[y], packed[y - 1] if y else None, bpp)
                   for y in range(h))
    z = zlib.compress(raw)
    out = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, depth, ctype, 0, 0, interlace))
    if palette is not None:
        out += chunk(b"PLTE", b"".join(bytes(c) for c in palette))
    if trns is not None:
        out += chunk(b"tRNS", bytes(trns))
    out += chunk(b"tEXt", b"Comment\0an ignored ancillary chunk")
    if split_idat:
        third = max(1, len(z) // 3)
        out += chunk(b"IDAT", z[:third]) + chunk(b"IDAT", z[third:2 * third]) + chunk(b"IDAT", z[2 * third:])
    else:
        out += chunk(b"IDAT", z)
    return out + chunk(b"IEND", b"")


def scale8(v, depth):
    return v if depth == 8 else (v >> 8 if depth == 16 else v * 255 // ((1 << depth) - 1))


def rand_rows(rng, w, h, channels, depth):
    top = (1 << depth) - 1
    return [[rng.randint(0, top) for _ in range(w * channels)] for _ in range(h)]


def expected_rgba(ctype, depth, rows, w, palette=None, trns=None):
    out = bytearray()
    for r in rows:
        for x in range(w):
            if ctype == 0:
                g = scale8(r[x], depth)
                px = (g, g, g, 255)
            elif ctype == 2:
                px = tuple(scale8(r[x * 3 + i], depth) for i in range(3)) + (255,)
            elif ctype == 3:
                idx = r[x]
                a = trns[idx] if trns is not None and idx < len(trns) else 255
                px = tuple(palette[idx]) + (a,)
            elif ctype == 4:
                g = scale8(r[x * 2], depth)
                px = (g, g, g, scale8(r[x * 2 + 1], depth))
            else:
                px = tuple(scale8(r[x * 4 + i], depth) for i in range(4))
            out += bytes(px)
    return bytes(out)


class Cases:
    def __init__(self, directory):
        self.dir = Path(directory)
        self.lines = []

    def _write(self, name, ext, data):
        (self.dir / "{}.{}".format(name, ext)).write_bytes(data)

    def ok(self, name, png, rgba):
        self._write(name, "png", png)
        self._write(name, "rgba", rgba)
        self.lines.append("ok {}".format(name))

    def err(self, name, png, text):
        self._write(name, "png", png)
        self.lines.append("err {} {}".format(name, text))

    def icon(self, name, png, max_dim, words):
        self._write(name, "png", png)
        self._write(name, "words", struct.pack("<{}I".format(len(words)), *words))
        self.lines.append("icon {} {}".format(name, max_dim))

    def iconfile(self, name, pkg, png, words):
        (self.dir / "{}.png".format(pkg)).write_bytes(png)
        self._write(name, "words", struct.pack("<{}I".format(len(words)), *words))
        self.lines.append("iconfile {} {}".format(name, pkg))

    def iconfail(self, pkg):
        self.lines.append("iconfail {}".format(pkg))

    def finish(self):
        (self.dir / "cases.txt").write_text("\n".join(self.lines) + "\n")


def argb_words(rgba, w, h):
    words = [w, h]
    for i in range(w * h):
        r, g, b, a = rgba[i * 4:i * 4 + 4]
        words.append(a << 24 | r << 16 | g << 8 | b)
    return words


def build_cases(directory):
    rng = random.Random(5)
    c = Cases(directory)

    # every colour type / bit depth, all five row filters in turn (10 rows), odd widths for the padding bits
    combos = [(0, 1), (0, 2), (0, 4), (0, 8), (0, 16), (2, 8), (2, 16), (3, 1), (3, 2), (3, 4), (3, 8),
              (4, 8), (4, 16), (6, 8), (6, 16)]
    for ctype, depth in combos:
        w, h = 11, 10
        rows = rand_rows(rng, w, h, CHANNELS[ctype], depth)
        palette = trns = None
        if ctype == 3:
            n = min(1 << depth, 256)
            palette = [[rng.randint(0, 255) for _ in range(3)] for _ in range(n)]
            trns = [rng.randint(0, 255) for _ in range(max(1, n // 2))]   # shorter than the palette: rest opaque
        png = make_png(w, h, ctype, depth, rows, filters=(0, 1, 2, 3, 4), palette=palette, trns=trns)
        c.ok("t{}d{}".format(ctype, depth), png, expected_rgba(ctype, depth, rows, w, palette, trns))
    # each filter on its own over many rows (prev-row / left-pixel logic), and IDAT split over three chunks
    for ft in range(5):
        rows = rand_rows(rng, 20, 17, 4, 8)
        c.ok("filter{}".format(ft), make_png(20, 17, 6, 8, rows, filters=(ft,), split_idat=(ft == 4)),
             expected_rgba(6, 8, rows, 20))
    rows = rand_rows(rng, 1, 1, 4, 8)
    c.ok("one_pixel", make_png(1, 1, 6, 8, rows), expected_rgba(6, 8, rows, 1))
    rows = rand_rows(rng, 300, 7, 3, 8)
    c.ok("wide", make_png(300, 7, 2, 8, rows, filters=(4, 3)), expected_rgba(2, 8, rows, 300))

    if Image is not None:                       # a second opinion: Pillow's own encoder and decoder
        import io
        for mode in ("RGBA", "RGB", "L", "LA", "P", "1"):
            im = Image.new(mode, (37, 23))
            if mode == "P":
                im.putpalette([rng.randint(0, 255) for _ in range(768)])
                im.putdata([rng.randint(0, 255) for _ in range(37 * 23)])
                im.info["transparency"] = bytes(rng.randint(0, 255) for _ in range(20))
            elif mode == "1":
                im.putdata([rng.randint(0, 1) * 255 for _ in range(37 * 23)])
            else:
                bands = len(mode)
                im.putdata([tuple(rng.randint(0, 255) for _ in range(bands)) if bands > 1 else rng.randint(0, 255)
                            for _ in range(37 * 23)])
            for optimize in (False, True):
                buf = io.BytesIO()
                im.save(buf, "PNG", optimize=optimize, transparency=im.info.get("transparency")) \
                    if mode == "P" else im.save(buf, "PNG", optimize=optimize)
                data = buf.getvalue()
                c.ok("pil_{}_{}".format(mode, int(optimize)), data,
                     Image.open(io.BytesIO(data)).convert("RGBA").tobytes())

    # ---- refusals, each with its own reason
    good_rows = rand_rows(rng, 4, 4, 4, 8)
    good = make_png(4, 4, 6, 8, good_rows)
    c.err("sig", b"GIF89a" + good[6:], "not a PNG")
    c.err("empty", b"", "not a PNG")
    c.err("trunc", good[:len(good) - 40], "truncated")
    bad_crc = bytearray(good)
    bad_crc[20] ^= 0x01                          # inside the IHDR data
    c.err("crc", bytes(bad_crc), "checksum")
    c.err("interlaced", make_png(4, 4, 6, 8, good_rows, interlace=1), "interlaced")
    c.err("huge", b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 100000, 100000, 8, 6, 0, 0, 0)) +
          chunk(b"IDAT", zlib.compress(b"\0")) + chunk(b"IEND", b""), "dimensions")
    c.err("zero", b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 0, 4, 8, 6, 0, 0, 0)) +
          chunk(b"IDAT", zlib.compress(b"\0")) + chunk(b"IEND", b""), "dimensions")
    c.err("combo", b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 4, 4, 4, 2, 0, 0, 0)) +
          chunk(b"IDAT", zlib.compress(b"\0" * 100)) + chunk(b"IEND", b""), "unsupported")
    c.err("noidat", b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 4, 4, 8, 6, 0, 0, 0)) +
          chunk(b"IEND", b""), "no image data")
    c.err("noihdr", b"\x89PNG\r\n\x1a\n" + chunk(b"IDAT", zlib.compress(b"\0" * 10)) + chunk(b"IEND", b""),
          "IHDR")
    short = zlib.compress(b"".join(b"\0" + b"\x11" * 16 for _ in range(3)))        # 3 rows for a 4-row image
    c.err("short", b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 4, 4, 8, 6, 0, 0, 0)) +
          chunk(b"IDAT", short) + chunk(b"IEND", b""), "wrong size")
    bomb = zlib.compress(b"\0" * 20_000_000)                                          # inflates far past the header
    c.err("bomb", b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 2, 8, 6, 0, 0, 0)) +
          chunk(b"IDAT", bomb) + chunk(b"IEND", b""), "corrupt")
    c.err("garbage", b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 4, 4, 8, 6, 0, 0, 0)) +
          chunk(b"IDAT", b"this is not zlib data at all") + chunk(b"IEND", b""), "corrupt")
    # a row with filter type 9
    raw = b"".join((b"\x09" if y == 2 else b"\x00") + bytes(16) for y in range(4))
    c.err("badfilter", b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 4, 4, 8, 6, 0, 0, 0)) +
          chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""), "filter")
    raw = b"".join(b"\x00" + bytes([5, 9, 1, 0]) for _ in range(2))                    # index 9 with 3 palette entries
    c.err("palidx", b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 4, 2, 8, 3, 0, 0, 0)) +
          chunk(b"PLTE", bytes(9)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""), "palette index")
    c.err("nopal", b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 4, 2, 8, 3, 0, 0, 0)) +
          chunk(b"IDAT", zlib.compress(b"\0" * 10)) + chunk(b"IEND", b""), "without a palette")

    # ---- icons: pass-through, scaling with alpha weighting, aspect ratio
    rows = rand_rows(rng, 16, 16, 4, 8)
    rgba = expected_rgba(6, 8, rows, 16)
    c.icon("icon_small", make_png(16, 16, 6, 8, rows), 128, argb_words(rgba, 16, 16))
    red = [[255, 0, 0, 255] * 256 for _ in range(256)]
    c.icon("icon_red256", make_png(256, 256, 6, 8, red), 128,
           [128, 128] + [0xFFFF0000] * (128 * 128))
    wide = [[255, 0, 0, 255] * 200 for _ in range(100)]
    c.icon("icon_wide", make_png(200, 100, 6, 8, wide), 100, [100, 50] + [0xFFFF0000] * (100 * 50))
    # left half opaque green, right half fully transparent (with red rgb): 8x4 scaled to 4x2 by max_dim 4
    half = []
    for _ in range(4):
        half.append([0, 255, 0, 255] * 4 + [255, 0, 0, 0] * 4)
    c.icon("icon_alpha", make_png(8, 4, 6, 8, half), 4,
           [4, 2] + [0xFF00FF00, 0xFF00FF00, 0x00000000, 0x00000000] * 2)
    # a mixed block averages colour weighted by alpha: opaque white + fully transparent black -> half-alpha white
    mix = [[255, 255, 255, 255, 0, 0, 0, 0], [255, 255, 255, 255, 0, 0, 0, 0]]
    c.icon("icon_mix", make_png(2, 2, 6, 8, mix), 1, [1, 1, 0x80FFFFFF])
    rows = rand_rows(rng, 9, 9, 4, 8)
    c.iconfile("file_ok", "org.example.app", make_png(9, 9, 6, 8, rows), argb_words(expected_rgba(6, 8, rows, 9), 9, 9))
    c.iconfail("org.example.missing")
    c.iconfail("../../etc/passwd")
    c.iconfail("a/b")
    c.iconfail(".hidden")
    (Path(directory) / "toobig.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * (5 * 1024 * 1024))
    c.iconfail("toobig")
    (Path(directory) / "notpng.png").write_bytes(b"this is text, not an icon")
    c.iconfail("notpng")
    c.finish()


@unittest.skipUnless(CAN_BUILD, "gcc or the zlib development headers are missing")
class WinmapC(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="androix-winmap-")
        cls.exe = os.path.join(cls.tmp.name, "test-winmap")
        cmd = ["gcc", "-std=gnu11", "-O1", "-g", "-Wall", "-Wextra", "-Wpedantic", "-Wshadow", "-Werror",
               "-I" + str(BRIDGE / "src"), "-o", cls.exe, str(BRIDGE / "test" / "test-winmap.c"),
               str(BRIDGE / "src" / "winmap.c"), str(BRIDGE / "src" / "png.c"), "-lz"]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            raise AssertionError("compiling winmap failed (strict warnings are errors):\n" + r.stderr)
        cls.cases = os.path.join(cls.tmp.name, "cases")
        os.mkdir(cls.cases)
        build_cases(cls.cases)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_text_identity_and_geometry(self):
        r = subprocess.run([self.exe], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(" 0 failures", r.stdout)

    def test_png_decoder_and_icons(self):
        r = subprocess.run([self.exe, self.cases], capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr[-3000:])
        self.assertIn(" 0 failures", r.stdout)

    def test_the_case_set_is_broad(self):
        lines = Path(self.cases, "cases.txt").read_text().splitlines()
        kinds = [line.split()[0] for line in lines]
        self.assertGreaterEqual(kinds.count("ok"), 30)
        self.assertGreaterEqual(kinds.count("err"), 12)
        self.assertGreaterEqual(kinds.count("icon"), 5)

    @unittest.skipUnless(shutil.which("valgrind"), "valgrind not installed")
    def test_no_leaks_or_invalid_accesses(self):
        r = subprocess.run(["valgrind", "--error-exitcode=9", "--leak-check=full", "--errors-for-leak-kinds=definite",
                            self.exe, self.cases], capture_output=True, text=True, timeout=600)
        self.assertEqual(r.returncode, 0, r.stderr[-3000:])

    def test_address_and_undefined_behaviour_sanitizers(self):
        san = os.path.join(self.tmp.name, "test-winmap-san")
        cmd = ["gcc", "-std=gnu11", "-O1", "-g", "-fsanitize=address,undefined", "-fno-sanitize-recover=undefined",
               "-I" + str(BRIDGE / "src"), "-o", san, str(BRIDGE / "test" / "test-winmap.c"),
               str(BRIDGE / "src" / "winmap.c"), str(BRIDGE / "src" / "png.c"), "-lz"]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            self.skipTest("this gcc cannot build with the sanitizers: " + r.stderr[-300:])
        r = subprocess.run([san, self.cases], capture_output=True, text=True, timeout=300,
                           env=dict(os.environ, ASAN_OPTIONS="detect_leaks=1"))
        self.assertEqual(r.returncode, 0, r.stderr[-3000:])
        self.assertIn(" 0 failures", r.stdout)


if __name__ == "__main__":
    unittest.main()
