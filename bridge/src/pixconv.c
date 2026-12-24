/* SPDX-License-Identifier: GPL-3.0-or-later */
#include "pixconv.h"

#include <string.h>

int pixconv_bpp(uint32_t f)
{
	switch (f) {
	case PIX_ARGB8888:
	case PIX_XRGB8888:
	case PIX_ABGR8888:
	case PIX_XBGR8888:
		return 4;
	case PIX_RGB565:
		return 2;
	default:
		return 0;
	}
}

bool pixconv_has_alpha(uint32_t f)
{
	return f == PIX_ARGB8888 || f == PIX_ABGR8888;
}

void pixconv_rect(uint32_t *dst, size_t dst_stride_px, const uint8_t *src, size_t src_stride,
                  int w, int h, uint32_t f, bool flip)
{
	/* GPU mappings can be uncached: fetch a whole row with memcpy, then convert from cached memory */
	static uint32_t line[PIX_MAX_WIDTH];
	int bpp = pixconv_bpp(f), x, y;
	uint32_t opaque = pixconv_has_alpha(f) ? 0 : 0xff000000u;

	if (!bpp || w <= 0 || h <= 0 || w > PIX_MAX_WIDTH)
		return;
	for (y = 0; y < h; y++) {
		const uint8_t *row = src + (size_t)(flip ? h - 1 - y : y) * src_stride;
		uint32_t *out = dst + (size_t)y * dst_stride_px;

		memcpy(line, row, (size_t)w * (size_t)bpp);
		switch (f) {
		case PIX_ARGB8888:
		case PIX_XRGB8888:
			for (x = 0; x < w; x++)
				out[x] = line[x] | opaque;
			break;
		case PIX_ABGR8888:
		case PIX_XBGR8888:
			for (x = 0; x < w; x++) {
				uint32_t v = line[x];

				out[x] = (v & 0xff00ff00u) | ((v & 0xffu) << 16) | ((v >> 16) & 0xffu) | opaque;
			}
			break;
		default: {   /* RGB565 */
			const uint16_t *in = (const uint16_t *)line;

			for (x = 0; x < w; x++) {
				uint32_t v = in[x], r = v >> 11, g = (v >> 5) & 0x3f, b = v & 0x1f;

				out[x] = 0xff000000u | (((r << 3) | (r >> 2)) << 16) | (((g << 2) | (g >> 4)) << 8) |
				         ((b << 3) | (b >> 2));
			}
			break;
		}
		}
	}
}
