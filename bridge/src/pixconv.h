/* SPDX-License-Identifier: GPL-3.0-or-later
 *
 * DRM fourcc pixel formats -> the XRGB8888/ARGB8888 the X11 side draws. No Wayland, X11 or GPU
 * headers: test/test-pixconv.c covers it on any machine.
 */
#ifndef ANDROIX_PIXCONV_H
#define ANDROIX_PIXCONV_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define PIX_FOURCC(a, b, c, d) \
	((uint32_t)(a) | ((uint32_t)(b) << 8) | ((uint32_t)(c) << 16) | ((uint32_t)(d) << 24))
#define PIX_ARGB8888 PIX_FOURCC('A', 'R', '2', '4')
#define PIX_XRGB8888 PIX_FOURCC('X', 'R', '2', '4')
#define PIX_ABGR8888 PIX_FOURCC('A', 'B', '2', '4')   /* Android's RGBA_8888 */
#define PIX_XBGR8888 PIX_FOURCC('X', 'B', '2', '4')   /* Android's RGBX_8888 */
#define PIX_RGB565   PIX_FOURCC('R', 'G', '1', '6')

#define PIX_MAX_WIDTH 16384

int pixconv_bpp(uint32_t fourcc);             /* bytes per pixel, 0 = unsupported */
bool pixconv_has_alpha(uint32_t fourcc);

/* Converts a w x h block (w <= PIX_MAX_WIDTH). flip: the source rows are stored bottom-up.
 * Formats without alpha come out opaque. */
void pixconv_rect(uint32_t *dst, size_t dst_stride_px, const uint8_t *src, size_t src_stride,
                  int w, int h, uint32_t fourcc, bool flip);

#endif
