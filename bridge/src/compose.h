/* SPDX-License-Identifier: GPL-3.0-or-later
 * Pure pixel code for multi-window compositing: no Wayland, no X11 (unit tested). */
#ifndef ANDROIX_COMPOSE_H
#define ANDROIX_COMPOSE_H

#include <stdbool.h>
#include <stdint.h>

struct crect { int x, y, w, h; };

bool crect_intersect(struct crect a, struct crect b, struct crect *out);
void crect_union(struct crect *acc, struct crect r);      /* w <= 0 = empty */

/* Draws the source rectangle (sx,sy,sw,sh) of a premultiplied ARGB image over dst at (at), clipped
 * to clip and to dst. alpha false: the source is XRGB (opaque). */
void compose_layer(uint32_t *dst, int dst_w, int dst_h, struct crect clip, const uint32_t *src, int src_w,
                   int src_h, double sx, double sy, double sw, double sh, struct crect at, bool alpha);

/* Where a cw x ch picture goes in a ww x wh window: scaled to fit, aspect kept, centred. */
struct crect compose_fit(int cw, int ch, int ww, int wh);

/* Bilinear scale of src into the rectangle `fit` of dst; pixels outside `fit` become black. */
void compose_scale(uint32_t *dst, int dst_w, int dst_h, struct crect clip, const uint32_t *src, int src_w,
                   int src_h, struct crect fit);

#endif
