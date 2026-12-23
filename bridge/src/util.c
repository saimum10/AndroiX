/* SPDX-License-Identifier: GPL-3.0-or-later */
#define _POSIX_C_SOURCE 200809L
#include "bridge.h"

#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

int g_log_level = LOG_INFO_;

void blog(int level, const char *fmt, ...)
{
	static const char *const tag[] = { "error", "warning", "info", "debug" };
	va_list ap;

	if (level > g_log_level)
		return;
	/* journald and `androix log` add their own timestamps; keep lines short */
	fprintf(stderr, "androix-bridge: %s: ", tag[level < 0 ? 0 : (level > 3 ? 3 : level)]);
	va_start(ap, fmt);
	vfprintf(stderr, fmt, ap);
	va_end(ap);
	fputc('\n', stderr);
}

uint64_t now_ns(void)
{
	struct timespec ts;

	clock_gettime(CLOCK_MONOTONIC, &ts);
	return (uint64_t)ts.tv_sec * 1000000000ull + (uint64_t)ts.tv_nsec;
}

uint32_t now_ms(void)
{
	return (uint32_t)(now_ns() / 1000000ull);
}

int parse_size(const char *s, int *w, int *h)
{
	char *end = NULL;
	long a, b;

	if (!s)
		return -1;
	a = strtol(s, &end, 10);
	if (!end || (*end != 'x' && *end != 'X') || end == s)
		return -1;
	s = end + 1;
	b = strtol(s, &end, 10);
	if (end == s || *end != '\0')
		return -1;
	if (a < 16 || b < 16 || a > 16384 || b > 16384)
		return -1;
	*w = (int)a;
	*h = (int)b;
	return 0;
}
