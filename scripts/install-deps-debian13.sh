#!/usr/bin/env bash
# Install AndroiX dependencies on Debian 13 (trixie).
#
#   install-deps-debian13.sh [GROUPS] [OPTIONS]
#
# Groups (default: --runtime):
#   --runtime     what the Waydroid engine + androix CLI need at run time
#   --build       tools to build/test/package AndroiX
#   --bridge-dev  C libraries for the X11 display bridge androix-bridge (Phase 4); needs --build too (meson, ninja)
#   --gui         GTK4/libadwaita typelibs of `androix manager` (also part of --runtime)
#   --pyclip      pyclip into /usr/lib/androix/pylibs via pip. Not needed on X11 since Phase 7 (AndroiX talks to
#                 the clipboard itself); only a session without DISPLAY would use it
#   --all         runtime + build + bridge-dev + gui
# Options:
#   --dry-run     print the commands instead of running them
#   --yes         non-interactive apt (-y)
#   --skip-gbinder  do not stop when python3-gbinder has no apt candidate
#   --force       run on a system that is not Debian 13
#   --list GROUP  print the package list of GROUP (runtime|gbinder|build|bridge-dev|gui) and exit
#
# Environment (for tests): ANDROIX_OS_RELEASE, ANDROIX_APT_CACHE.
set -euo pipefail

RUNTIME_PKGS=(lxc xdg-utils python3 python3-dbus python3-gi python3-gi-cairo gir1.2-gtk-3.0 gir1.2-gtk-4.0 gir1.2-adw-1 dbus polkitd pipewire-pulse
              iptables dnsmasq-base kmod iproute2 libx11-6 pulseaudio-utils ca-certificates)
GBINDER_PKGS=(python3-gbinder libgbinder1)
BUILD_PKGS=(build-essential meson ninja-build pkg-config patch unzip zip python3-pip
            python3-setuptools python3-wheel python3-build python3-pil debhelper dh-python)
BRIDGE_PKGS=(libwayland-dev libwayland-bin wayland-protocols libxcb1-dev libxcb-shm0-dev
             libxcb-randr0-dev libxcb-keysyms1-dev zlib1g-dev
             libxcb-xkb-dev libxkbcommon-dev libxkbcommon-x11-dev libxcb-imdkit-dev libgbm-dev)
GUI_PKGS=(python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1)
PYLIBS_DIR=/usr/lib/androix/pylibs

die()  { echo "error: $*" >&2; exit 1; }
info() { echo "==> $*"; }

G_RUNTIME=0 G_BUILD=0 G_BRIDGE=0 G_GUI=0 G_PYCLIP=0 DRY=0 YES=0 SKIP_GBINDER=0 FORCE=0 ANY=0
while [ $# -gt 0 ]; do
    case "$1" in
        --runtime) G_RUNTIME=1; ANY=1 ;;
        --build) G_BUILD=1; ANY=1 ;;
        --bridge-dev) G_BRIDGE=1; ANY=1 ;;
        --gui) G_GUI=1; ANY=1 ;;
        --pyclip) G_PYCLIP=1; ANY=1 ;;
        --all) G_RUNTIME=1 G_BUILD=1 G_BRIDGE=1 G_GUI=1; ANY=1 ;;
        --dry-run) DRY=1 ;;
        --yes|-y) YES=1 ;;
        --skip-gbinder) SKIP_GBINDER=1 ;;
        --force) FORCE=1 ;;
        --list)
            case "${2:-}" in
                runtime) printf '%s\n' "${RUNTIME_PKGS[@]}" ;;
                gbinder) printf '%s\n' "${GBINDER_PKGS[@]}" ;;
                build) printf '%s\n' "${BUILD_PKGS[@]}" ;;
                bridge-dev) printf '%s\n' "${BRIDGE_PKGS[@]}" ;;
                gui) printf '%s\n' "${GUI_PKGS[@]}" ;;
                *) die "--list needs one of: runtime gbinder build bridge-dev gui" ;;
            esac
            exit 0 ;;
        -h|--help) sed -n '2,23p' "$0"; exit 0 ;;
        *) die "unknown option: $1 (try --help)" ;;
    esac
    shift
done
[ "$ANY" -eq 1 ] || G_RUNTIME=1

# --- OS check -------------------------------------------------------------------------------
OS_RELEASE="${ANDROIX_OS_RELEASE:-/etc/os-release}"
os_id="$(. "$OS_RELEASE" 2>/dev/null; echo "${ID:-unknown}")"
os_ver="$(. "$OS_RELEASE" 2>/dev/null; echo "${VERSION_ID:-unknown}")"
if [ "$os_id" != "debian" ] || [ "$os_ver" != "13" ]; then
    [ "$FORCE" -eq 1 ] || die "this script targets Debian 13 (found: $os_id $os_ver). Use --force to try anyway."
    echo "warning: not Debian 13 ($os_id $os_ver); continuing because of --force" >&2
fi

# --- command runner -------------------------------------------------------------------------
SUDO=""
if [ "$DRY" -eq 0 ] && [ "$(id -u)" -ne 0 ]; then
    command -v sudo >/dev/null 2>&1 || die "run as root or install sudo"
    SUDO="sudo"
fi
run() { if [ "$DRY" -eq 1 ]; then echo "+ $*"; else "$@"; fi; }
APT_FLAGS=(); [ "$YES" -eq 1 ] && APT_FLAGS+=(-y)
apt_install() { run $SUDO apt-get install "${APT_FLAGS[@]}" "$@"; }

APT_CACHE="${ANDROIX_APT_CACHE:-apt-cache}"
policy_candidate() { "$APT_CACHE" policy "$1" 2>/dev/null | awk '/Candidate:/ {print $2; exit}'; }

# --- install --------------------------------------------------------------------------------
PKGS=()
[ "$G_RUNTIME" -eq 1 ] && PKGS+=("${RUNTIME_PKGS[@]}")
[ "$G_BUILD" -eq 1 ]   && PKGS+=("${BUILD_PKGS[@]}")
[ "$G_BRIDGE" -eq 1 ]  && PKGS+=("${BRIDGE_PKGS[@]}")
[ "$G_GUI" -eq 1 ]     && PKGS+=("${GUI_PKGS[@]}")
[ "$G_PYCLIP" -eq 1 ]  && PKGS+=(python3-pip)

if [ "$DRY" -eq 1 ]; then
    echo "+ apt-get update   (not run in dry-run)"
else
    run $SUDO apt-get update
fi
if [ "${#PKGS[@]}" -gt 0 ]; then
    info "Installing: ${PKGS[*]}"
    apt_install "${PKGS[@]}"
fi

if [ "$G_RUNTIME" -eq 1 ]; then
    cand="$(policy_candidate python3-gbinder || true)"
    if [ -n "$cand" ] && [ "$cand" != "(none)" ]; then
        info "python3-gbinder candidate: $cand"
        apt_install "${GBINDER_PKGS[@]}"
    elif [ "$SKIP_GBINDER" -eq 1 ]; then
        echo "warning: python3-gbinder has no apt candidate; skipped (the engine will not work without it)" >&2
    else
        cat >&2 <<MSG
error: python3-gbinder has no installation candidate in the configured apt sources.
       Debian publishes it for trixie through trixie-backports (as far as we could verify).
       Enable backports, then re-run this script:

         echo 'deb http://deb.debian.org/debian trixie-backports main' | sudo tee /etc/apt/sources.list.d/trixie-backports.list
         sudo apt-get update

       (or pass --skip-gbinder to install everything else first)
MSG
        exit 3
    fi
fi

if [ "$G_PYCLIP" -eq 1 ]; then
    info "Installing pyclip into $PYLIBS_DIR (private, does not touch system site-packages)"
    run $SUDO mkdir -p "$PYLIBS_DIR"
    run $SUDO python3 -m pip install --no-compile --target "$PYLIBS_DIR" pyclip
fi
info "Done."
