/* SPDX-License-Identifier: GPL-3.0-or-later */
#include "pixconv.h"

#include <assert.h>
#include <stdio.h>
#include <string.h>

int main(void)
{
	/* bytes in memory: R,G,B,A = 0x11,0x22,0x33,0x44 and a second row */
	const uint8_t rgba[16] = { 0x11, 0x22, 0x33, 0x44, 0x55, 0x66, 0x77, 0x88,
	                           0x99, 0xaa, 0xbb, 0xcc, 0xdd, 0xee, 0xff, 0x00 };
	const uint16_t rgb565[2] = { 0xf800, 0x07e0 };   /* red, green */
	uint32_t out[6];

	pixconv_rect(out, 2, rgba, 8, 2, 2, PIX_ABGR8888, false);
	assert(out[0] == 0x44112233u && out[1] == 0x88556677u && out[2] == 0xcc99aabbu);
	pixconv_rect(out, 2, rgba, 8, 2, 2, PIX_XBGR8888, true);
	assert(out[0] == 0xff99aabbu && out[2] == 0xff112233u);      /* opaque, rows flipped */
	pixconv_rect(out, 2, rgba, 8, 2, 2, PIX_ARGB8888, false);
	assert(out[0] == 0x44332211u);
	pixconv_rect(out, 2, rgba, 8, 2, 2, PIX_XRGB8888, false);
	assert(out[0] == 0xff332211u);
	pixconv_rect(out, 2, (const uint8_t *)rgb565, 4, 2, 1, PIX_RGB565, false);
	assert(out[0] == 0xffff0000u && out[1] == 0xff00ff00u);
	/* a sub-rectangle must not touch pixels outside it */
	memset(out, 0, sizeof(out));
	pixconv_rect(out, 3, rgba, 8, 1, 2, PIX_ARGB8888, false);
	assert(out[0] && !out[1] && !out[2] && out[3] && !out[4]);
	assert(pixconv_bpp(PIX_FOURCC('N', 'V', '1', '2')) == 0);
	puts("pixconv: ok");
	return 0;
}
