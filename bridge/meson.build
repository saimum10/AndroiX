# androix-bridge: the X11 display backend: a Wayland protocol server on a private socket that
# shows what Android draws in X11 windows (Phase 4: one window; Phase 5: optionally one per task).
# Build deps (Debian 13): scripts/install-deps-debian13.sh --bridge-dev
project('androix-bridge', 'c',
  version : '0.7.0',
  license : 'GPL-3.0-or-later',
  meson_version : '>= 1.0.0',
  # werror is off for users (a newer compiler must not break their build); CI builds with -Dwerror=true
  default_options : ['c_std=gnu11', 'warning_level=3', 'werror=false'])

wl_server  = dependency('wayland-server')
wl_client  = dependency('wayland-client')
wl_scanner = find_program('wayland-scanner', native : true)
zlib       = dependency('zlib')   # PNG icons (png.c)
wl_protos  = dependency('wayland-protocols', version : '>= 1.25')
xcb_deps   = [dependency('xcb'), dependency('xcb-shm'), dependency('xcb-randr'),
              dependency('xcb-keysyms')]
# Phase 6: input
xkb_deps   = [dependency('xkbcommon'), dependency('xkbcommon-x11'), dependency('xcb-xkb')]
# the host input method (IBus, Fcitx): optional, everything else works without it
xim        = dependency('xcb-imdkit', required : get_option('xim'))

xdg_xml = wl_protos.get_variable('pkgdatadir') / 'stable' / 'xdg-shell' / 'xdg-shell.xml'

ptr_protos = []
ptr_code = []
foreach p : ['pointer-constraints', 'relative-pointer']
  xml = wl_protos.get_variable('pkgdatadir') / 'unstable' / p / (p + '-unstable-v1.xml')
  ptr_protos += custom_target(p + '-server-header', input : xml, output : p + '-unstable-v1-server-protocol.h',
    command : [wl_scanner, 'server-header', '@INPUT@', '@OUTPUT@'])
  ptr_code += custom_target(p + '-code', input : xml, output : p + '-unstable-v1-protocol.c',
    command : [wl_scanner, 'private-code', '@INPUT@', '@OUTPUT@'])
endforeach
ptr_lib = static_library('pointer-protocols', ptr_code, ptr_protos, dependencies : [wl_server], c_args : ['-w'])

xdg_server_h = custom_target('xdg-shell-server-header',
  input : xdg_xml, output : 'xdg-shell-server-protocol.h',
  command : [wl_scanner, 'server-header', '@INPUT@', '@OUTPUT@'])
xdg_client_h = custom_target('xdg-shell-client-header',
  input : xdg_xml, output : 'xdg-shell-client-protocol.h',
  command : [wl_scanner, 'client-header', '@INPUT@', '@OUTPUT@'])
xdg_code = custom_target('xdg-shell-code',
  input : xdg_xml, output : 'xdg-shell-protocol.c',
  command : [wl_scanner, 'private-code', '@INPUT@', '@OUTPUT@'])

# generated protocol code is compiled with relaxed warnings (not our code)
xdg_lib = static_library('xdg-shell-protocol', xdg_code, xdg_server_h,
  dependencies : [wl_server], c_args : ['-w'])

bridge_inc = include_directories('src')
bridge_args = ['-DANDROIX_BRIDGE_VERSION="' + meson.project_version() + '"']

# Phase 5: the parts that know nothing about Wayland or X11 (window identity, sizes, PNG icons)
winmap_lib = static_library('androix-winmap', ['src/winmap.c', 'src/png.c'],
  include_directories : bridge_inc, dependencies : [zlib])

inputmap_lib = static_library('androix-inputmap', 'src/inputmap.c', include_directories : bridge_inc,
  dependencies : xkb_deps)

executable('androix-bridge',
  ['src/main.c', 'src/util.c', 'src/stats.c', 'src/x11.c', 'src/wl.c', 'src/input.c', 'src/ime.c',
   'src/clipsync.c',
   xdg_server_h] + ptr_protos,
  c_args : bridge_args + (xim.found() ? ['-DHAVE_XIM'] : []),
  link_with : [xdg_lib, ptr_lib, winmap_lib, inputmap_lib],
  dependencies : [wl_server] + xcb_deps + xkb_deps + (xim.found() ? [xim] : []),
  install : true,
  install_dir : get_option('prefix') / 'lib' / 'androix' / 'bin')

# A small wl_shm/xdg-shell client that stands in for Android: lets you check the bridge, the
# X11 window and the FPS numbers on your machine without booting Android.
xdg_client_lib = static_library('xdg-shell-client-protocol', xdg_code, xdg_client_h,
  dependencies : [wl_client], c_args : ['-w'])
ptr_client = []
foreach p : ['pointer-constraints', 'relative-pointer']
  xml = wl_protos.get_variable('pkgdatadir') / 'unstable' / p / (p + '-unstable-v1.xml')
  ptr_client += custom_target(p + '-client-header', input : xml, output : p + '-unstable-v1-client-protocol.h',
    command : [wl_scanner, 'client-header', '@INPUT@', '@OUTPUT@'])
endforeach

executable('androix-test-client',
  ['test/shm-client.c', 'test/client-input.c', xdg_client_h] + ptr_client,
  c_args : bridge_args,
  link_with : [xdg_client_lib, ptr_lib],
  dependencies : [wl_client, dependency('xkbcommon')],
  install : true,
  install_dir : get_option('prefix') / 'lib' / 'androix' / 'bin')

# Test-only server around the clipboard module (tests/test_clipsync.py plays Android); not installed
executable('androix-clipsync-harness', ['test/clipsync-harness.c', 'src/clipsync.c', 'src/util.c'],
  include_directories : bridge_inc, dependencies : [wl_server, dependency('xcb'), dependency('xcb-shm')])

# Unit test of the pure code: `meson test -C build` (tests/test_winmap.py drives it with PNG files too)
test_winmap = executable('test-winmap', ['test/test-winmap.c'],
  include_directories : bridge_inc, link_with : winmap_lib, dependencies : [zlib])
test('winmap', test_winmap)

test_inputmap = executable('test-inputmap', 'test/test-inputmap.c',
  include_directories : bridge_inc, link_with : inputmap_lib, dependencies : xkb_deps)
test('inputmap', test_inputmap)
