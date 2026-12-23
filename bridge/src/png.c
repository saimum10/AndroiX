/* SPDX-License-Identifier: GPL-3.0-or-later
 *
 * Minimal PNG decoder, see png.h. Chunks are CRC-checked, IDAT data is inflated with zlib into a
 * buffer of exactly the size the header promises (so a hostile file cannot make us allocate more
 * than max_dim x max_dim allows), then un-filtered and converted to RGBA8.
 */
#define _POSIX_C_SOURCE 200809L
#include "png.h"

#include <stdbool.h>
#include <stdlib.h>
#include <string.h>
#include <zlib.h>

#define MAX_RAW_BYTES (128u * 1024u * 1024u)

static uint32_t be32(const uint8_t *p)
{
	return (uint32_t)p[0] << 24 | (uint32_t)p[1] << 16 | (uint32_t)p[2] << 8 | (uint32_t)p[3];
}

static int fail(const char **err, const char *msg)
{
	if (err)
		*err = msg;
	return -1;
}

static int paeth(int a, int b, int c)
{
	int p = a + b - c;
	int pa = p > a ? p - a : a - p;
	int pb = p > b ? p - b : b - p;
	int pc = p > c ? p - c : c - p;

	if (pa <= pb && pa <= pc)
		return a;
	return pb <= pc ? b : c;
}

/* one sample of a (de-filtered) row; 16-bit samples are reduced to their high byte */
static unsigned sample(const uint8_t *row, size_t idx, unsigned depth)
{
	size_t bit;

	if (depth == 8)
		return row[idx];
	if (depth == 16)
		return row[idx * 2];
	bit = idx * depth;
	return (unsigned)(row[bit >> 3] >> (8 - depth - (bit & 7))) & ((1u << depth) - 1u);
}

static bool combo_ok(unsigned ctype, unsigned depth)
{
	switch (ctype) {
	case 0: return depth == 1 || depth == 2 || depth == 4 || depth == 8 || depth == 16;
	case 2: case 4: case 6: return depth == 8 || depth == 16;
	case 3: return depth == 1 || depth == 2 || depth == 4 || depth == 8;
	default: return false;
	}
}

int ax_png_decode(const uint8_t *data, size_t len, uint32_t max_dim, uint32_t *w, uint32_t *h, uint8_t **rgba,
                  const char **err)
{
	static const uint8_t sig[8] = { 0x89, 'P', 'N', 'G', 0x0d, 0x0a, 0x1a, 0x0a };
	uint32_t width = 0, height = 0;
	unsigned depth = 0, ctype = 0, interlace = 0, channels, bpp_bits, bpp;
	bool have_ihdr = false;
	uint8_t pal[256 * 3];
	uint8_t pal_a[256];
	size_t pal_n = 0, pos = 8;
	uint8_t *idat = NULL, *raw = NULL, *out = NULL;
	size_t idat_len = 0, idat_cap = 0, rowbytes;
	uint64_t raw_size;
	uLongf dest_len;
	uint32_t y, x;
	int rc = -1;

	if (!data || len < 8 + 12 || memcmp(data, sig, 8) != 0)
		return fail(err, "not a PNG file");
	memset(pal, 0, sizeof(pal));
	memset(pal_a, 255, sizeof(pal_a));

	while (pos + 12 <= len) {
		uint32_t clen = be32(data + pos);
		const uint8_t *type = data + pos + 4, *cd = data + pos + 8;
		uLong crc;

		if (clen > len - pos - 12) {
			fail(err, "truncated PNG file");
			goto done;
		}
		crc = crc32(0L, Z_NULL, 0);
		crc = crc32(crc, type, 4);
		crc = crc32(crc, cd, clen);
		if ((uint32_t)crc != be32(cd + clen)) {
			fail(err, "PNG chunk checksum mismatch");
			goto done;
		}
		if (memcmp(type, "IHDR", 4) == 0) {
			if (have_ihdr || clen != 13 || pos != 8) {
				fail(err, "bad PNG header");
				goto done;
			}
			width = be32(cd);
			height = be32(cd + 4);
			depth = cd[8];
			ctype = cd[9];
			interlace = cd[12];
			if (cd[10] != 0 || cd[11] != 0) {
				fail(err, "unknown PNG compression or filter method");
				goto done;
			}
			have_ihdr = true;
		} else if (!have_ihdr) {
			fail(err, "PNG file does not start with IHDR");
			goto done;
		} else if (memcmp(type, "PLTE", 4) == 0) {
			if (clen % 3 != 0 || clen > 768 || clen == 0) {
				fail(err, "bad PNG palette");
				goto done;
			}
			memcpy(pal, cd, clen);
			pal_n = clen / 3;
		} else if (memcmp(type, "tRNS", 4) == 0) {
			if (ctype == 3) {
				size_t i;

				for (i = 0; i < clen && i < 256; i++)
					pal_a[i] = cd[i];
			}
			/* colour-key transparency of grey/RGB images is not supported: those pixels stay opaque */
		} else if (memcmp(type, "IDAT", 4) == 0) {
			if (idat_len + clen > len) {
				fail(err, "bad PNG data size");
				goto done;
			}
			if (idat_len + clen > idat_cap) {
				size_t ncap = idat_cap ? idat_cap * 2 : 4096;
				uint8_t *n;

				while (ncap < idat_len + clen)
					ncap *= 2;
				n = realloc(idat, ncap);
				if (!n) {
					fail(err, "out of memory");
					goto done;
				}
				idat = n;
				idat_cap = ncap;
			}
			memcpy(idat + idat_len, cd, clen);
			idat_len += clen;
		} else if (memcmp(type, "IEND", 4) == 0) {
			break;
		}
		pos += 12 + (size_t)clen;
	}

	if (!have_ihdr || idat_len == 0) {
		fail(err, "PNG file has no image data");
		goto done;
	}
	if (width == 0 || height == 0 || width > max_dim || height > max_dim) {
		fail(err, "PNG image has unusable dimensions");
		goto done;
	}
	if (!combo_ok(ctype, depth)) {
		fail(err, "unsupported PNG colour type / bit depth");
		goto done;
	}
	if (interlace != 0) {
		fail(err, "interlaced PNG files are not supported");
		goto done;
	}
	if (ctype == 3 && pal_n == 0) {
		fail(err, "PNG palette image without a palette");
		goto done;
	}
	channels = ctype == 0 ? 1 : ctype == 2 ? 3 : ctype == 3 ? 1 : ctype == 4 ? 2 : 4;
	bpp_bits = channels * depth;
	bpp = (bpp_bits + 7) / 8;
	rowbytes = ((size_t)width * bpp_bits + 7) / 8;
	raw_size = (uint64_t)height * (rowbytes + 1);
	if (raw_size > MAX_RAW_BYTES) {
		fail(err, "PNG image is too large");
		goto done;
	}
	raw = malloc((size_t)raw_size);
	out = malloc((size_t)width * height * 4);
	if (!raw || !out) {
		fail(err, "out of memory");
		goto done;
	}
	dest_len = (uLongf)raw_size;
	if (uncompress(raw, &dest_len, idat, (uLong)idat_len) != Z_OK) {
		fail(err, "corrupt PNG image data");
		goto done;
	}
	if (dest_len != raw_size) {
		fail(err, "PNG image data has the wrong size");
		goto done;
	}

	/* undo the row filters in place */
	for (y = 0; y < height; y++) {
		uint8_t *row = raw + (size_t)y * (rowbytes + 1);
		const uint8_t *prev = y ? row - (rowbytes + 1) + 1 : NULL;
		unsigned ft = row[0];
		size_t i;

		row++;
		if (ft > 4) {
			fail(err, "bad PNG filter type");
			goto done;
		}
		for (i = 0; i < rowbytes; i++) {
			int a = i >= bpp ? row[i - bpp] : 0;
			int b = prev ? prev[i] : 0;
			int c = (prev && i >= bpp) ? prev[i - bpp] : 0;

			switch (ft) {
			case 1: row[i] = (uint8_t)(row[i] + a); break;
			case 2: row[i] = (uint8_t)(row[i] + b); break;
			case 3: row[i] = (uint8_t)(row[i] + ((a + b) >> 1)); break;
			case 4: row[i] = (uint8_t)(row[i] + paeth(a, b, c)); break;
			default: break;
			}
		}
	}

	/* convert to RGBA8 */
	for (y = 0; y < height; y++) {
		const uint8_t *row = raw + (size_t)y * (rowbytes + 1) + 1;
		uint8_t *o = out + (size_t)y * width * 4;
		unsigned maxv = depth < 8 ? (1u << depth) - 1u : 255u;

		for (x = 0; x < width; x++, o += 4) {
			unsigned v, r, g, b, a = 255;

			switch (ctype) {
			case 0:
				v = sample(row, x, depth);
				r = g = b = depth < 8 ? v * 255u / maxv : v;
				break;
			case 2:
				r = sample(row, (size_t)x * 3, depth);
				g = sample(row, (size_t)x * 3 + 1, depth);
				b = sample(row, (size_t)x * 3 + 2, depth);
				break;
			case 3:
				v = sample(row, x, depth);
				if (v >= pal_n) {
					fail(err, "PNG palette index out of range");
					goto done;
				}
				r = pal[v * 3];
				g = pal[v * 3 + 1];
				b = pal[v * 3 + 2];
				a = pal_a[v];
				break;
			case 4:
				r = g = b = sample(row, (size_t)x * 2, depth);
				a = sample(row, (size_t)x * 2 + 1, depth);
				break;
			default:
				r = sample(row, (size_t)x * 4, depth);
				g = sample(row, (size_t)x * 4 + 1, depth);
				b = sample(row, (size_t)x * 4 + 2, depth);
				a = sample(row, (size_t)x * 4 + 3, depth);
				break;
			}
			o[0] = (uint8_t)r;
			o[1] = (uint8_t)g;
			o[2] = (uint8_t)b;
			o[3] = (uint8_t)a;
		}
	}
	*w = width;
	*h = height;
	*rgba = out;
	out = NULL;
	rc = 0;
done:
	free(idat);
	free(raw);
	free(out);
	return rc;
}
