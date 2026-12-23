#!/usr/bin/env python3
"""Install the AndroiX application icon into the hicolor icon theme.

    install-icons.py --src icon.png --dest /usr/share/icons [--name androix]

The source is the `icon.png` in the repository root. It does not have to be
square: transparent margins are trimmed, the picture is centred on a square
transparent canvas (with a small margin) and scaled to the standard hicolor
sizes  ->  <dest>/hicolor/<N>x<N>/apps/<name>.png

Uses Pillow (python3-pil); falls back to ImageMagick (`convert`) if Pillow is
missing. Sizes larger than the source picture are skipped (no upscaling).
"""
import argparse
import math
import os
import shutil
import subprocess
import sys
import tempfile

SIZES = (16, 22, 24, 32, 48, 64, 96, 128, 192, 256, 512)
MARGIN = 0.04  # fraction of the canvas left empty on each side
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def die(msg):
    print(f"install-icons: error: {msg}", file=sys.stderr)
    sys.exit(1)


def out_path(dest, name, size):
    return os.path.join(dest, "hicolor", f"{size}x{size}", "apps", f"{name}.png")


def canvas_side(w, h):
    return int(math.ceil(max(w, h) / (1.0 - 2 * MARGIN)))


def with_pillow(src, dest, name):
    from PIL import Image

    im = Image.open(src).convert("RGBA")
    bbox = im.getchannel("A").getbbox()
    if bbox is None:
        die(f"{src} is completely transparent")
    im = im.crop(bbox)
    side = canvas_side(*im.size)
    canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    canvas.paste(im, ((side - im.width) // 2, (side - im.height) // 2))
    done = []
    for size in SIZES:
        if size > side:
            continue
        path = out_path(dest, name, size)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        canvas.resize((size, size), Image.LANCZOS).save(path, optimize=True)
        done.append(size)
    return done


def with_imagemagick(src, dest, name):
    exe = shutil.which("magick") or shutil.which("convert")
    if not exe:
        die("neither Python Pillow nor ImageMagick found; install python3-pil "
            "(Debian: sudo apt install python3-pil)")
    base = [exe] if os.path.basename(exe) == "convert" else [exe, "convert"]
    with tempfile.TemporaryDirectory() as tmp:
        trimmed = os.path.join(tmp, "trimmed.png")
        subprocess.run(base + [src, "-background", "none", "-trim", "+repage", trimmed], check=True)
        info = subprocess.run(base + [trimmed, "-format", "%w %h", "info:"],
                              check=True, capture_output=True, text=True).stdout.split()
        side = canvas_side(int(info[0]), int(info[1]))
        square = os.path.join(tmp, "square.png")
        subprocess.run(base + [trimmed, "-background", "none", "-gravity", "center",
                               "-extent", f"{side}x{side}", square], check=True)
        done = []
        for size in SIZES:
            if size > side:
                continue
            path = out_path(dest, name, size)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            subprocess.run(base + [square, "-resize", f"{size}x{size}", path], check=True)
            done.append(size)
    return done


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--src", required=True, help="source PNG (repository icon.png)")
    ap.add_argument("--dest", required=True, help="icons directory (e.g. /usr/share/icons)")
    ap.add_argument("--name", default="androix", help="icon name (default: androix)")
    args = ap.parse_args()

    if not os.path.isfile(args.src):
        die(f"{args.src} not found")
    with open(args.src, "rb") as f:
        if f.read(8) != PNG_MAGIC:
            die(f"{args.src} is not a PNG file")

    try:
        import PIL  # noqa: F401
        done = with_pillow(args.src, args.dest, args.name)
    except ImportError:
        done = with_imagemagick(args.src, args.dest, args.name)
    if not done:
        die(f"{args.src} is too small (need at least {SIZES[0]}px)")
    print(f"install-icons: {args.name}.png installed in sizes: " + ", ".join(f"{s}" for s in done))


if __name__ == "__main__":
    main()
