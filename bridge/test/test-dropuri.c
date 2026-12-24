/* SPDX-License-Identifier: GPL-3.0-or-later */
#undef NDEBUG
#include <assert.h>
#include <stdlib.h>
#include <string.h>

#include "dropuri.h"

static size_t parse(const char *s, char **out)
{
	return drop_parse_uri_list(s, strlen(s), "myhost", out, DROP_MAX_FILES);
}

int main(void)
{
	char *p[DROP_MAX_FILES];
	size_t n, i;

	n = parse("# c\r\nfile:///tmp/a%20b.apk\r\nfile://localhost/x\nfile://MyHost/y\nfile:/z\r\n", p);
	assert(n == 4);
	assert(strcmp(p[0], "/tmp/a b.apk") == 0 && strcmp(p[1], "/x") == 0);
	assert(strcmp(p[2], "/y") == 0 && strcmp(p[3], "/z") == 0);
	for (i = 0; i < n; i++)
		free(p[i]);

	assert(parse("http://example.com/a\nfile://other/etc/passwd\nfile:relative\n", p) == 0);
	assert(parse("file:///a%00b\nfile:///a%2\nfile:///a%zz\nfile://nohostslash\n", p) == 0);
	assert(parse("", p) == 0);
	return 0;
}
