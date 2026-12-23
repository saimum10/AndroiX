/* SPDX-License-Identifier: GPL-3.0-or-later
 *
 * See winmap.h. No Wayland, no X11: unit-tested on its own (bridge/test/test-winmap.c).
 */
#define _POSIX_C_SOURCE 200809L
#include "winmap.h"
#include "png.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>

#define ICON_FILE_MAX (4u * 1024u * 1024u)
#define PNG_MAX_DIM 4096u

/* ---- mode ---------------------------------------------------------------------------------- */
const char *win_mode_name(enum win_mode m)
{
	return m == WIN_MODE_MULTI ? "multi" : "desktop";
}

int win_mode_parse(const char *s, enum win_mode *out)
{
	if (!s)
		return -1;
	if (strcmp(s, "desktop") == 0)
		*out = WIN_MODE_DESKTOP;
	else if (strcmp(s, "multi") == 0)
		*out = WIN_MODE_MULTI;
	else
		return -1;
	return 0;
}

/* ---- text ---------------------------------------------------------------------------------- */
size_t winmap_clean_title(const char *in, char *out, size_t out_size)
{
	static const unsigned char repl[3] = { 0xEF, 0xBF, 0xBD };   /* U+FFFD */
	static const unsigned char space = ' ';
	const unsigned char *p = (const unsigned char *)in;
	size_t o = 0, lead = 0;

	if (!out || out_size == 0)
		return 0;
	out[0] = '\0';
	if (!in)
		return 0;
	while (*p) {
		unsigned c = *p;
		size_t used = 1, elen = 1;
		const unsigned char *emit = p;

		if (c < 0x80) {
			if (c == '\t' || c == '\n' || c == '\r') {
				emit = &space;
			} else if (c < 0x20 || c == 0x7f) {
				p++;
				continue;
			}
		} else {
			size_t need = 0, k;
			unsigned lo = 0x80, hi = 0xBF;
			bool valid;

			if (c >= 0xC2 && c <= 0xDF) {
				need = 1;
			} else if (c >= 0xE0 && c <= 0xEF) {
				need = 2;
				if (c == 0xE0) lo = 0xA0;      /* no overlong forms */
				if (c == 0xED) hi = 0x9F;      /* no surrogates */
			} else if (c >= 0xF0 && c <= 0xF4) {
				need = 3;
				if (c == 0xF0) lo = 0x90;
				if (c == 0xF4) hi = 0x8F;      /* nothing above U+10FFFF */
			}
			valid = need > 0;
			for (k = 1; valid && k <= need; k++) {
				unsigned cc = p[k];
				unsigned l = k == 1 ? lo : 0x80, h = k == 1 ? hi : 0xBF;

				if (cc < l || cc > h)
					valid = false;
			}
			if (valid) {
				used = elen = need + 1;
				if (c == 0xC2 && p[1] <= 0x9F) {   /* C1 control characters */
					p += used;
					continue;
				}
			} else {
				emit = repl;
				elen = 3;
				used = 1;
			}
		}
		if (o + elen > out_size - 1)
			break;
		memcpy(out + o, emit, elen);
		o += elen;
		p += used;
	}
	out[o] = '\0';
	while (o > 0 && out[o - 1] == ' ')
		out[--o] = '\0';
	while (lead < o && out[lead] == ' ')
		lead++;
	if (lead) {
		memmove(out, out + lead, o - lead + 1);
		o -= lead;
	}
	return o;
}

size_t winmap_json_escape(const char *in, char *out, size_t out_size)
{
	const unsigned char *p = (const unsigned char *)in;
	size_t o = 0;

	if (!out || out_size == 0)
		return 0;
	out[0] = '\0';
	if (!in)
		return 0;
	while (*p) {
		unsigned char c = *p;
		char tmp[8];
		size_t n = 0, used = 1;

		if (c == '"' || c == '\\') {
			tmp[0] = '\\';
			tmp[1] = (char)c;
			n = 2;
		} else if (c < 0x20 || c == 0x7f) {
			n = (size_t)snprintf(tmp, sizeof(tmp), "\\u%04x", c);
		} else if (c >= 0x80) {
			size_t seq = c >= 0xF0 ? 4 : c >= 0xE0 ? 3 : c >= 0xC0 ? 2 : 1, k;

			for (k = 1; k < seq; k++)
				if (p[k] == '\0')
					break;
			used = k;
			if (o + used > out_size - 1)
				break;
			memcpy(out + o, p, used);
			o += used;
			p += used;
			continue;
		} else {
			tmp[0] = (char)c;
			n = 1;
		}
		if (o + n > out_size - 1)
			break;
		memcpy(out + o, tmp, n);
		o += n;
		p += used;
	}
	out[o] = '\0';
	return o;
}

/* ---- identity ------------------------------------------------------------------------------ */
static void copy_str(char *dst, size_t size, const char *src)
{
	size_t n = strlen(src);

	if (n > size - 1)
		n = size - 1;
	memcpy(dst, src, n);
	dst[n] = '\0';
}

static bool pkg_char(unsigned char c)
{
	return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == '.' || c == '_' ||
	       c == '-';
}

bool winmap_pkg_is_safe(const char *pkg)
{
	size_t i, n;

	if (!pkg || !*pkg)
		return false;
	n = strlen(pkg);
	if (n > WIN_PKG_MAX || pkg[0] == '.' || strstr(pkg, "..") != NULL)
		return false;
	for (i = 0; i < n; i++)
		if (!pkg_char((unsigned char)pkg[i]))
			return false;
	return true;
}

static bool looks_like_package(const char *s)
{
	size_t n = strlen(s);
	unsigned char first = (unsigned char)s[0];

	return winmap_pkg_is_safe(s) && strchr(s, '.') != NULL && s[n - 1] != '.' &&
	       ((first >= 'a' && first <= 'z') || (first >= 'A' && first <= 'Z'));
}

void winmap_identify(const char *app_id, struct win_ident *out)
{
	char clean[WIN_ID_MAX + 1];
	size_t i, n;

	memset(out, 0, sizeof(*out));
	n = winmap_clean_title(app_id, clean, sizeof(clean));
	for (i = 0; i < n; i++)
		if (clean[i] == ' ')
			clean[i] = '_';
	if (n == 0) {
		copy_str(out->klass, sizeof(out->klass), "androix");
		return;
	}
	copy_str(out->app_id, sizeof(out->app_id), clean);
	if (strncmp(clean, "waydroid.", 9) == 0 && clean[9] != '\0') {
		copy_str(out->klass, sizeof(out->klass), clean);
		if (winmap_pkg_is_safe(clean + 9))
			copy_str(out->pkg, sizeof(out->pkg), clean + 9);
	} else if (looks_like_package(clean)) {
		if (n + 9 <= WIN_ID_MAX) {
			memcpy(out->klass, "waydroid.", 9);
			memcpy(out->klass + 9, clean, n + 1);
		} else {
			copy_str(out->klass, sizeof(out->klass), clean);
		}
		copy_str(out->pkg, sizeof(out->pkg), clean);
	} else {
		copy_str(out->klass, sizeof(out->klass), clean);
	}
}

size_t winmap_wm_class(const struct win_ident *id, char *out, size_t out_size)
{
	size_t n = strlen(id->klass);

	if (n == 0 || 2 * (n + 1) > out_size)
		return 0;
	memcpy(out, id->klass, n + 1);
	memcpy(out + n + 1, id->klass, n + 1);
	return 2 * (n + 1);
}

void winmap_display_title(const char *clean_title, const struct win_ident *id, const char *fallback, char *out,
                          size_t out_size)
{
	if (out_size == 0)
		return;
	if (clean_title && *clean_title)
		copy_str(out, out_size, clean_title);
	else if (id && id->pkg[0])
		copy_str(out, out_size, id->pkg);
	else
		copy_str(out, out_size, fallback ? fallback : "AndroiX");
}

/* ---- geometry ------------------------------------------------------------------------------ */
void winmap_initial_size(int buf_w, int buf_h, int buf_scale, int out_scale, int screen_w, int screen_h,
                         int min_w, int min_h, int *w, int *h)
{
	int cw, ch;

	if (buf_scale < 1)
		buf_scale = 1;
	if (out_scale < 1)
		out_scale = 1;
	cw = buf_w > 0 ? (buf_w + buf_scale - 1) / buf_scale * out_scale : min_w;
	ch = buf_h > 0 ? (buf_h + buf_scale - 1) / buf_scale * out_scale : min_h;
	if (cw < min_w) cw = min_w;
	if (ch < min_h) ch = min_h;
	if (screen_w > 0 && cw > screen_w) cw = screen_w;     /* the screen wins over the minimum */
	if (screen_h > 0 && ch > screen_h) ch = screen_h;
	if (cw < 1) cw = 1;
	if (ch < 1) ch = 1;
	*w = cw;
	*h = ch;
}

void winmap_size_hints(uint32_t out[18], int min_w, int min_h, int max_w, int max_h, int w, int h)
{
	memset(out, 0, 18 * sizeof(uint32_t));
	if (w > 0 && h > 0) {
		out[0] |= 2u;                       /* USSize */
		out[3] = (uint32_t)w;
		out[4] = (uint32_t)h;
	}
	if (min_w > 0 || min_h > 0) {
		out[0] |= 16u;                      /* PMinSize */
		out[5] = (uint32_t)(min_w > 0 ? min_w : 1);
		out[6] = (uint32_t)(min_h > 0 ? min_h : 1);
	}
	if (max_w > 0 || max_h > 0) {
		uint32_t mw = max_w > 0 ? (uint32_t)max_w : 0x7fffffffu;
		uint32_t mh = max_h > 0 ? (uint32_t)max_h : 0x7fffffffu;

		out[0] |= 32u;                      /* PMaxSize */
		out[7] = mw < out[5] ? out[5] : mw;     /* never smaller than the minimum */
		out[8] = mh < out[6] ? out[6] : mh;
	}
}

void winmap_stack_ranks(const uint32_t *stacking, size_t n_stacking, const uint32_t *wins, size_t n_wins,
                        int *ranks_out)
{
	size_t i, k;

	for (i = 0; i < n_wins; i++) {
		ranks_out[i] = -1;
		for (k = 0; k < n_stacking; k++)
			if (stacking[k] == wins[i]) {
				ranks_out[i] = (int)k;
				break;
			}
	}
}

/* ---- icons --------------------------------------------------------------------------------- */
/* area average with alpha weighting (no dark fringes around transparent edges) */
static uint8_t *scale_down(const uint8_t *src, uint32_t sw, uint32_t sh, uint32_t dw, uint32_t dh)
{
	uint8_t *dst = malloc((size_t)dw * dh * 4);
	uint32_t dx, dy;

	if (!dst)
		return NULL;
	for (dy = 0; dy < dh; dy++) {
		uint32_t y0 = (uint32_t)((uint64_t)dy * sh / dh), y1 = (uint32_t)((uint64_t)(dy + 1) * sh / dh);

		if (y1 <= y0) y1 = y0 + 1;
		for (dx = 0; dx < dw; dx++) {
			uint32_t x0 = (uint32_t)((uint64_t)dx * sw / dw), x1 = (uint32_t)((uint64_t)(dx + 1) * sw / dw);
			uint64_t sr = 0, sg = 0, sb = 0, sa = 0, cnt = 0;
			uint32_t x, y;
			uint8_t *o = dst + ((size_t)dy * dw + dx) * 4;

			if (x1 <= x0) x1 = x0 + 1;
			for (y = y0; y < y1 && y < sh; y++)
				for (x = x0; x < x1 && x < sw; x++) {
					const uint8_t *s = src + ((size_t)y * sw + x) * 4;

					sr += (uint64_t)s[0] * s[3];
					sg += (uint64_t)s[1] * s[3];
					sb += (uint64_t)s[2] * s[3];
					sa += s[3];
					cnt++;
				}
			if (cnt == 0 || sa == 0) {
				o[0] = o[1] = o[2] = o[3] = 0;
			} else {
				o[0] = (uint8_t)((sr + sa / 2) / sa);
				o[1] = (uint8_t)((sg + sa / 2) / sa);
				o[2] = (uint8_t)((sb + sa / 2) / sa);
				o[3] = (uint8_t)((sa + cnt / 2) / cnt);
			}
		}
	}
	return dst;
}

int winmap_icon_from_png(const uint8_t *png, size_t len, int max_dim, uint32_t **out, size_t *n_words,
                         const char **err)
{
	uint32_t w, h, ow, oh, i;
	uint8_t *rgba = NULL, *scaled = NULL;
	const uint8_t *px;
	uint32_t *words;

	if (max_dim < 1)
		max_dim = WIN_ICON_MAX_DIM;
	if (ax_png_decode(png, len, PNG_MAX_DIM, &w, &h, &rgba, err) != 0)
		return -1;
	ow = w;
	oh = h;
	px = rgba;
	if (w > (uint32_t)max_dim || h > (uint32_t)max_dim) {
		double f = (double)(w > h ? w : h) / (double)max_dim;

		ow = (uint32_t)((double)w / f + 0.5);
		oh = (uint32_t)((double)h / f + 0.5);
		if (ow < 1) ow = 1;
		if (oh < 1) oh = 1;
		if (ow > (uint32_t)max_dim) ow = (uint32_t)max_dim;
		if (oh > (uint32_t)max_dim) oh = (uint32_t)max_dim;
		scaled = scale_down(rgba, w, h, ow, oh);
		if (!scaled) {
			free(rgba);
			if (err)
				*err = "out of memory";
			return -1;
		}
		px = scaled;
	}
	words = malloc(((size_t)ow * oh + 2) * sizeof(uint32_t));
	if (!words) {
		free(rgba);
		free(scaled);
		if (err)
			*err = "out of memory";
		return -1;
	}
	words[0] = ow;
	words[1] = oh;
	for (i = 0; i < ow * oh; i++) {
		const uint8_t *s = px + (size_t)i * 4;

		words[2 + i] = (uint32_t)s[3] << 24 | (uint32_t)s[0] << 16 | (uint32_t)s[1] << 8 | (uint32_t)s[2];
	}
	free(rgba);
	free(scaled);
	*out = words;
	*n_words = (size_t)ow * oh + 2;
	return 0;
}

int winmap_icon_load(const char *icon_dir, const char *pkg, uint32_t **out, size_t *n_words, const char **err)
{
	char path[4096];
	struct stat st;
	FILE *f;
	uint8_t *buf;
	size_t got;
	int rc;

	if (!icon_dir || !*icon_dir || !winmap_pkg_is_safe(pkg)) {
		if (err)
			*err = "no icon directory or unusable package name";
		return -1;
	}
	if ((size_t)snprintf(path, sizeof(path), "%s/%s.png", icon_dir, pkg) >= sizeof(path)) {
		if (err)
			*err = "icon path too long";
		return -1;
	}
	f = fopen(path, "rb");
	if (!f) {
		if (err)
			*err = "no icon file";
		return -1;
	}
	if (fstat(fileno(f), &st) != 0 || !S_ISREG(st.st_mode) || st.st_size <= 0 || (uint64_t)st.st_size > ICON_FILE_MAX) {
		fclose(f);
		if (err)
			*err = "icon file is not a regular file of a sensible size";
		return -1;
	}
	buf = malloc((size_t)st.st_size);
	if (!buf) {
		fclose(f);
		if (err)
			*err = "out of memory";
		return -1;
	}
	got = fread(buf, 1, (size_t)st.st_size, f);
	fclose(f);
	if (got != (size_t)st.st_size) {
		free(buf);
		if (err)
			*err = "short read on icon file";
		return -1;
	}
	rc = winmap_icon_from_png(buf, got, WIN_ICON_MAX_DIM, out, n_words, err);
	free(buf);
	return rc;
}
