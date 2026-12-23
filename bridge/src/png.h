/* SPDX-License-Identifier: GPL-3.0-or-later
 *
 * A small PNG decoder (zlib for the deflate part) used to turn Android launcher icons into
 * _NET_WM_ICON data. Non-interlaced PNGs of every standard colour type and bit depth; interlaced
 * (Adam7) files are refused with a message. No Wayland/X11 dependency.
 */
#ifndef ANDROIX_PNG_H
#define ANDROIX_PNG_H

#include <stddef.h>
#include <stdint.h>

/* Decodes to 8-bit RGBA (not premultiplied). On success returns 0 and a malloc'ed w*h*4 buffer;
 * on failure -1 with *err pointing at a static message. Images wider or taller than max_dim are
 * refused (decompression-bomb guard). */
int ax_png_decode(const uint8_t *data, size_t len, uint32_t max_dim, uint32_t *w, uint32_t *h, uint8_t **rgba,
                  const char **err);

#endif
