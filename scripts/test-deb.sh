#!/bin/sh
# Install -> reinstall -> upgrade -> remove -> purge check. DESTRUCTIVE: use a throwaway VM or container.
# usage: sudo scripts/test-deb.sh androix_X.deb [--force-depends]
set -eu
deb=$(realpath "$1"); shift
work=/var/lib/waydroid
# purge deletes $work, so refuse to run where Android has been set up
if [ -e "$work/waydroid.cfg" ] || [ -e "$work/images" ]; then
    echo "ABORT: $work holds a real installation; run this on a throwaway system" >&2
    exit 1
fi
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
ok() { echo "PASS: $*"; }
dpkg "$@" -i "$deb"; ok install
[ -x /usr/lib/androix/waydroid.py ]; [ -x /usr/lib/androix/data/scripts/waydroid-net.sh ]; ok permissions
androix --help >/dev/null; ok "androix runs"
/usr/lib/androix/bin/androix-bridge --help >/dev/null 2>&1; ok "bridge runs"
dpkg "$@" -i "$deb"; ok reinstall
dpkg-deb -R "$deb" "$tmp/p"
v=$(dpkg-deb -f "$deb" Version)
sed -i "s/^Version: .*/Version: $v+test1/" "$tmp/p/DEBIAN/control"
dpkg-deb --root-owner-group -b "$tmp/p" "$tmp/up.deb" >/dev/null
dpkg "$@" -i "$tmp/up.deb"; ok upgrade
mkdir -p "$work/images" "$work/data"; touch "$work/images/marker"
dpkg -r androix; [ ! -e /usr/bin/androix ]; ok remove
[ -e "$work/images/marker" ]; ok "remove keeps the images"
dpkg -P androix
left=$(find /usr/lib/androix -type f 2>/dev/null | wc -l)
[ "$left" -eq 0 ]; ok "purge leaves no files in /usr/lib/androix"
[ ! -e "$work" ]; ok "purge removes $work"
