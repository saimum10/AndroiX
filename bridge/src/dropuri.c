/* SPDX-License-Identifier: GPL-3.0-or-later
 * AndroiX (Phase 4): text/uri-list -> local paths. */
#include "dropuri.h"

#include <stdbool.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>

static int hexval(char c)
{
	if (c >= '0' && c <= '9')
		return c - '0';
	if (c >= 'a' && c <= 'f')
		return c - 'a' + 10;
	if (c >= 'A' && c <= 'F')
		return c - 'A' + 10;
	return -1;
}

static bool host_is_local(const char *h, size_t n, const char *hostname)
{
	if (n == 0 || (n == 9 && strncasecmp(h, "localhost", 9) == 0))
		return true;
	return hostname && strlen(hostname) == n && strncasecmp(h, hostname, n) == 0;
}

static char *decode_line(const char *s, size_t n, const char *hostname)
{
	const char *slash;
	char *out;
	size_t i, o = 0;

	if (n < 6 || strncasecmp(s, "file:", 5) != 0)
		return NULL;
	s += 5;
	n -= 5;
	if (n >= 2 && s[0] == '/' && s[1] == '/') {
		s += 2;
		n -= 2;
		slash = memchr(s, '/', n);
		if (!slash || !host_is_local(s, (size_t)(slash - s), hostname))
			return NULL;
		n -= (size_t)(slash - s);
		s = slash;
	}
	if (n == 0 || s[0] != '/')
		return NULL;
	out = malloc(n + 1);
	if (!out)
		return NULL;
	for (i = 0; i < n; i++) {
		char c = s[i];

		if (c == '%') {
			int hi = i + 2 < n ? hexval(s[i + 1]) : -1;
			int lo = i + 2 < n ? hexval(s[i + 2]) : -1;

			if (hi < 0 || lo < 0 || (hi == 0 && lo == 0)) {
				free(out);
				return NULL;
			}
			c = (char)(hi * 16 + lo);
			i += 2;
		}
		out[o++] = c;
	}
	out[o] = '\0';
	return out;
}

size_t drop_parse_uri_list(const char *data, size_t len, const char *hostname, char **paths, size_t max)
{
	size_t pos = 0, count = 0;

	while (pos < len && count < max) {
		size_t end = pos;

		while (end < len && data[end] != '\r' && data[end] != '\n' && data[end] != '\0')
			end++;
		if (end > pos && data[pos] != '#') {
			char *p = decode_line(data + pos, end - pos, hostname);

			if (p)
				paths[count++] = p;
		}
		pos = end + 1;
	}
	return count;
}
