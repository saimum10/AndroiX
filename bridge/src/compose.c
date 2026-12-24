/* SPDX-License-Identifier: GPL-3.0-or-later */
#include "compose.h"

#include <string.h>

bool crect_intersect(struct crect a, struct crect b, struct crect *out)
{
	int x1 = a.x > b.x ? a.x : b.x, y1 = a.y > b.y ? a.y : b.y;
	int x2 = a.x + a.w < b.x + b.w ? a.x + a.w : b.x + b.w;
	int y2 = a.y + a.h < b.y + b.h ? a.y + a.h : b.y + b.h;

	if (x2 <= x1 || y2 <= y1)
		return false;
	*out = (struct crect){ x1, y1, x2 - x1, y2 - y1 };
	return true;
}

void crect_union(struct crect *acc, struct crect r)
{
	int x2, y2;

	if (r.w <= 0 || r.h <= 0)
		return;
	if (acc->w <= 0 || acc->h <= 0) {
		*acc = r;
		return;
	}
	x2 = acc->x + acc->w > r.x + r.w ? acc->x + acc->w : r.x + r.w;
	y2 = acc->y + acc->h > r.y + r.h ? acc->y + acc->h : r.y + r.h;
	if (r.x < acc->x) acc->x = r.x;
	if (r.y < acc->y) acc->y = r.y;
	acc->w = x2 - acc->x;
	acc->h = y2 - acc->y;
}

static inline uint32_t over(uint32_t s, uint32_t d)
{
	uint32_t ia = 255 - (s >> 24);
	uint32_t rb = (d & 0x00ff00ffu) * ia + 0x00800080u;
	uint32_t g = (d & 0x0000ff00u) * ia + 0x00008000u;

	rb = ((rb + ((rb >> 8) & 0x00ff00ffu)) >> 8) & 0x00ff00ffu;
	g = ((g + ((g >> 8) & 0x0000ff00u)) >> 8) & 0x0000ff00u;
	return 0xff000000u | (((s & 0x00ff00ffu) + rb) & 0x00ff00ffu) | (((s & 0x0000ff00u) + g) & 0x0000ff00u);
}

void compose_layer(uint32_t *dst, int dst_w, int dst_h, struct crect clip, const uint32_t *src, int src_w,
                   int src_h, double sx, double sy, double sw, double sh, struct crect at, bool alpha)
{
	struct crect bounds = { 0, 0, dst_w, dst_h }, r;
	int64_t stepx, stepy, x0, y0;
	int x, y;

	if (!src || src_w <= 0 || src_h <= 0 || at.w <= 0 || at.h <= 0 || sw <= 0 || sh <= 0 ||
	    !crect_intersect(clip, bounds, &r) || !crect_intersect(r, at, &r))
		return;
	stepx = (int64_t)(sw * 65536.0 / at.w);
	stepy = (int64_t)(sh * 65536.0 / at.h);
	x0 = (int64_t)(sx * 65536.0);
	y0 = (int64_t)(sy * 65536.0);
	for (y = r.y; y < r.y + r.h; y++) {
		int64_t fy = y0 + (int64_t)(y - at.y) * stepy;
		int64_t fx = x0 + (int64_t)(r.x - at.x) * stepx;
		int iy = (int)(fy >> 16);
		const uint32_t *row;
		uint32_t *out = dst + (size_t)y * (size_t)dst_w + r.x;

		if (iy < 0) iy = 0;
		if (iy >= src_h) iy = src_h - 1;
		row = src + (size_t)iy * (size_t)src_w;
		if (!alpha && stepx == 65536 && (fx >> 16) >= 0 && (fx >> 16) + r.w <= src_w) {
			memcpy(out, row + (fx >> 16), (size_t)r.w * 4);
			continue;
		}
		for (x = 0; x < r.w; x++, fx += stepx) {
			int ix = (int)(fx >> 16);
			uint32_t p, a;

			if (ix < 0) ix = 0;
			if (ix >= src_w) ix = src_w - 1;
			p = row[ix];
			a = p >> 24;
			if (!alpha || a == 255)
				out[x] = p | 0xff000000u;
			else if (a)
				out[x] = over(p, out[x]);
		}
	}
}

struct crect compose_fit(int cw, int ch, int ww, int wh)
{
	struct crect f = { 0, 0, ww, wh };

	if (cw <= 0 || ch <= 0 || ww <= 0 || wh <= 0)
		return f;
	if ((int64_t)ww * ch <= (int64_t)wh * cw) {
		f.h = (int)(((int64_t)ch * ww + cw / 2) / cw);
	} else {
		f.w = (int)(((int64_t)cw * wh + ch / 2) / ch);
	}
	if (f.w < 1) f.w = 1;
	if (f.h < 1) f.h = 1;
	f.x = (ww - f.w) / 2;
	f.y = (wh - f.h) / 2;
	return f;
}

static inline uint32_t mix(uint32_t a, uint32_t b, uint32_t t)   /* t: 0..256 */
{
	uint32_t rb = (((a & 0x00ff00ffu) * (256 - t) + (b & 0x00ff00ffu) * t) >> 8) & 0x00ff00ffu;
	uint32_t g = (((a & 0x0000ff00u) * (256 - t) + (b & 0x0000ff00u) * t) >> 8) & 0x0000ff00u;

	return 0xff000000u | rb | g;
}

void compose_scale(uint32_t *dst, int dst_w, int dst_h, struct crect clip, const uint32_t *src, int src_w,
                   int src_h, struct crect fit)
{
	struct crect bounds = { 0, 0, dst_w, dst_h }, r;
	int64_t stepx, stepy;
	int x, y;

	if (src_w <= 0 || src_h <= 0 || fit.w <= 0 || fit.h <= 0 || !crect_intersect(clip, bounds, &r))
		return;
	stepx = ((int64_t)src_w << 16) / fit.w;
	stepy = ((int64_t)src_h << 16) / fit.h;
	for (y = r.y; y < r.y + r.h; y++) {
		uint32_t *out = dst + (size_t)y * (size_t)dst_w;
		int64_t fy = (int64_t)(y - fit.y) * stepy + stepy / 2 - 32768;
		const uint32_t *r0, *r1;
		int iy;

		if (fy < 0) fy = 0;
		iy = (int)(fy >> 16);
		if (iy > src_h - 1) iy = src_h - 1;
		r0 = src + (size_t)iy * (size_t)src_w;
		r1 = iy + 1 < src_h ? r0 + src_w : r0;
		for (x = r.x; x < r.x + r.w; x++) {
			int64_t fx;
			int ix, nx;
			uint32_t tx, ty;

			if (x < fit.x || x >= fit.x + fit.w || y < fit.y || y >= fit.y + fit.h) {
				out[x] = 0xff000000u;
				continue;
			}
			fx = (int64_t)(x - fit.x) * stepx + stepx / 2 - 32768;
			if (fx < 0) fx = 0;
			ix = (int)(fx >> 16);
			if (ix > src_w - 1) ix = src_w - 1;
			nx = ix + 1 < src_w ? ix + 1 : ix;
			tx = (uint32_t)(fx >> 8) & 255;
			ty = (uint32_t)(fy >> 8) & 255;
			out[x] = mix(mix(r0[ix], r0[nx], tx), mix(r1[ix], r1[nx], tx), ty);
		}
	}
}
