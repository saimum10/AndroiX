/* SPDX-License-Identifier: GPL-3.0-or-later
 *
 * androix-bridge, Phase 5: the pure part of the Android-task -> X11-window mapping.
 *
 * Everything in winmap.c / png.c has NO dependency on Wayland or X11, so it is compiled and
 * unit-tested on its own (bridge/test/test-winmap.c). What lives here:
 *   - the window mode (full desktop / multi-window),
 *   - cleaning of titles and app ids that Android sends (UTF-8 validation, control characters),
 *   - app_id -> WM_CLASS / package name,
 *   - initial window size, ICCCM size hints, stacking ranks,
 *   - JSON string escaping for the statistics file,
 *   - loading an app icon (PNG from the Waydroid icon directory) as a _NET_WM_ICON array.
 */
#ifndef ANDROIX_WINMAP_H
#define ANDROIX_WINMAP_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

/* ---- mode ---------------------------------------------------------------------------------- */
enum win_mode {
	WIN_MODE_DESKTOP = 0,   /* Android draws its whole desktop into ONE window (Phase 4) */
	WIN_MODE_MULTI,         /* every Android task (xdg_toplevel) gets its own X11 window */
};
const char *win_mode_name(enum win_mode m);
int win_mode_parse(const char *s, enum win_mode *out);          /* 0 = ok, -1 = unknown name */

/* ---- text ---------------------------------------------------------------------------------- */
#define WIN_TITLE_MAX 255      /* bytes, without the terminating NUL */
#define WIN_ID_MAX    255
#define WIN_PKG_MAX   200

/* Copies `in` to `out` (capacity `out_size`, at least 1): control characters are dropped (tab and
 * newlines become a space), invalid UTF-8 becomes U+FFFD, surrounding blanks are trimmed and the
 * text is cut at a character boundary so that it fits. Always NUL terminated. Returns the length. */
size_t winmap_clean_title(const char *in, char *out, size_t out_size);

/* Escapes `in` (already valid UTF-8) for use inside a JSON string. Never splits an escape. */
size_t winmap_json_escape(const char *in, char *out, size_t out_size);

/* ---- identity ------------------------------------------------------------------------------ */
struct win_ident {
	char app_id[WIN_ID_MAX + 1];   /* cleaned app_id exactly as Android sent it */
	char klass[WIN_ID_MAX + 1];    /* WM_CLASS class and instance; matches waydroid.<package>.desktop */
	char pkg[WIN_PKG_MAX + 1];     /* Android package name, "" when app_id is not a package */
};

/* "waydroid.com.x.y" -> pkg "com.x.y", class unchanged.   "com.x.y" -> class "waydroid.com.x.y".
 * Anything else (e.g. "Waydroid") keeps itself as class and has no package. NULL/empty -> "androix". */
void winmap_identify(const char *app_id, struct win_ident *out);

/* Package names become file names (icons): only [A-Za-z0-9._-], no "..", no leading dot. */
bool winmap_pkg_is_safe(const char *pkg);

/* WM_CLASS property value "instance\0class\0". Returns the byte count (0 if it does not fit). */
size_t winmap_wm_class(const struct win_ident *id, char *out, size_t out_size);

/* Title shown by the window manager: Android's title, else the package, else `fallback`. */
void winmap_display_title(const char *clean_title, const struct win_ident *id, const char *fallback,
                          char *out, size_t out_size);

/* ---- geometry ------------------------------------------------------------------------------ */
/* Size (X pixels) of the window for a toplevel whose first buffer is buf_w x buf_h with the given
 * wl_surface buffer scale, on an output of scale `out_scale`; kept inside [min, screen]. */
void winmap_initial_size(int buf_w, int buf_h, int buf_scale, int out_scale, int screen_w, int screen_h,
                         int min_w, int min_h, int *w, int *h);

/* ICCCM WM_NORMAL_HINTS (18 x 32 bit). min/max of 0 mean "no limit"; (w, h) > 0 sets user size. */
void winmap_size_hints(uint32_t out[18], int min_w, int min_h, int max_w, int max_h, int w, int h);

/* Position (0 = bottom) of each of `wins` inside a _NET_CLIENT_LIST_STACKING array, -1 if absent. */
void winmap_stack_ranks(const uint32_t *stacking, size_t n_stacking, const uint32_t *wins, size_t n_wins,
                        int *ranks_out);

/* ---- icons --------------------------------------------------------------------------------- */
#define WIN_ICON_MAX_DIM 128

/* PNG bytes -> _NET_WM_ICON words: width, height, then width*height 0xAARRGGBB (not premultiplied).
 * Larger images are scaled down (area average) to at most max_dim. 0 = ok (caller frees *out). */
int winmap_icon_from_png(const uint8_t *png, size_t len, int max_dim, uint32_t **out, size_t *n_words,
                         const char **err);
/* Reads <icon_dir>/<pkg>.png (files over 4 MiB are refused). */
int winmap_icon_load(const char *icon_dir, const char *pkg, uint32_t **out, size_t *n_words, const char **err);

#endif
