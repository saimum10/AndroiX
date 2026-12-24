/* SPDX-License-Identifier: GPL-3.0-or-later */
#include <stdio.h>
#include <stdlib.h>

#include "compose.h"

#define CHECK(x) do { if (!(x)) { fprintf(stderr, "FAIL line %d: %s\n", __LINE__, #x); exit(1); } } while (0)

int main(void)
{
	uint32_t d[16], src[4] = { 0xffff0000u, 0x80008000u, 0x00000000u, 0xff0000ffu }, big[64];
	struct crect all = { 0, 0, 4, 4 }, f;
	int i;

	for (i = 0; i < 16; i++)
		d[i] = 0xff000000u;
	compose_layer(d, 4, 4, all, src, 2, 2, 0, 0, 2, 2, (struct crect){ 1, 1, 2, 2 }, true);
	CHECK(d[5] == 0xffff0000u);                   /* opaque */
	CHECK(d[6] == 0xff008000u);                   /* half green over black */
	CHECK(d[9] == 0xff000000u);                   /* transparent */
	CHECK(d[0] == 0xff000000u);                   /* outside */
	compose_layer(d, 4, 4, all, src, 2, 2, 0, 0, 2, 2, (struct crect){ -1, -1, 2, 2 }, false);
	CHECK(d[0] == 0xff0000ffu);                   /* clipped, XRGB */
	f = compose_fit(100, 50, 200, 200);
	CHECK(f.w == 200 && f.h == 100 && f.x == 0 && f.y == 50);
	compose_scale(big, 8, 8, (struct crect){ 0, 0, 8, 8 }, src, 1, 1, (struct crect){ 0, 2, 8, 4 });
	CHECK(big[0] == 0xff000000u && big[16] == 0xffff0000u);
	return 0;
}
