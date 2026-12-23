#!/bin/sh
# Install -> upgrade -> remove -> purge check. DESTRUCTIVE: use a throwaway VM or container.
# usage: sudo scripts/test-deb.sh androix_X.deb [--force-depends]
set -eu
deb=$(realpath "$1"); shift
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
ok() { echo "PASS: $*"; }
dpkg "$@" -i "$deb"; ok install
androix --help >/dev/null; ok "androix runs"
/usr/lib/androix/bin/androix-bridge --help >/dev/null 2>&1; ok "bridge runs"
dpkg-deb -R "$deb" "$tmp/p"
v=$(dpkg-deb -f "$deb" Version)
sed -i "s/^Version: .*/Version: $v+test1/" "$tmp/p/DEBIAN/control"
dpkg-deb --root-owner-group -b "$tmp/p" "$tmp/up.deb" >/dev/null
dpkg "$@" -i "$tmp/up.deb"; ok upgrade
dpkg -r androix; [ ! -e /usr/bin/androix ]; ok remove
dpkg -P androix
left=$(find /usr/lib/androix -type f 2>/dev/null | wc -l)
[ "$left" -eq 0 ]; ok "purge leaves no files in /usr/lib/androix"
