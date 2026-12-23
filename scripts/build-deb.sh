#!/bin/sh
# Builds androix_<version>_<arch>.deb; the file lands next to the source directory.
set -e
cd "$(dirname "$0")/.."
[ -f icon.png ] || echo "note: icon.png missing, the SVG icon will be used" >&2
if ! dpkg-checkbuilddeps; then
    echo "Install the build dependencies first: sudo apt-get build-dep ." >&2
    exit 1
fi
dpkg-buildpackage -us -uc -b
