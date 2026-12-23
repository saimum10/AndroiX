/* SPDX-License-Identifier: GPL-3.0-or-later
 *
 * Unit test of the pure Phase 5 code (winmap.c, png.c): no Wayland, no X11, no Android.
 *
 *   test-winmap                 text/identity/geometry checks only
 *   test-winmap CASE_DIR        additionally runs the PNG cases listed in CASE_DIR/cases.txt
 *                               (written by tests/test_winmap.py, which encodes the PNGs itself)
 *
 * cases.txt lines:   ok NAME          NAME.png must decode to exactly NAME.rgba (w*h*4 bytes)
 *                    err NAME TEXT    NAME.png must be refused, the message must contain TEXT
 *                    icon NAME MAXDIM winmap_icon_from_png must give exactly NAME.words (LE uint32)
 *                    iconfile NAME PKG  winmap_icon_load(CASE_DIR, PKG) must give exactly NAME.words
 *                    iconfail PKG       winmap_icon_load(CASE_DIR, PKG) must fail
 */
#define _POSIX_C_SOURCE 200809L
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "png.h"
#include "winmap.h"

static int failures, checks;

#define CHECK(cond) do { checks++; if (!(cond)) { failures++; \
	fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); } } while (0)
#define CHECK_STR(got, want) do { checks++; if (strcmp((got), (want)) != 0) { failures++; \
	fprintf(stderr, "FAIL %s:%d: got \"%s\", want \"%s\"\n", __FILE__, __LINE__, (got), (want)); } } while (0)
#define CHECK_INT(got, want) do { checks++; long g_ = (long)(got), w_ = (long)(want); if (g_ != w_) { failures++; \
	fprintf(stderr, "FAIL %s:%d: %s = %ld, want %ld\n", __FILE__, __LINE__, #got, g_, w_); } } while (0)

static void test_mode(void)
{
	enum win_mode m = WIN_MODE_MULTI;

	CHECK_INT(win_mode_parse("desktop", &m), 0);
	CHECK_INT(m, WIN_MODE_DESKTOP);
	CHECK_INT(win_mode_parse("multi", &m), 0);
	CHECK_INT(m, WIN_MODE_MULTI);
	CHECK_INT(win_mode_parse("window", &m), -1);
	CHECK_INT(win_mode_parse("", &m), -1);
	CHECK_INT(win_mode_parse(NULL, &m), -1);
	CHECK_STR(win_mode_name(WIN_MODE_DESKTOP), "desktop");
	CHECK_STR(win_mode_name(WIN_MODE_MULTI), "multi");
}

static void test_clean_title(void)
{
	char o[64];

	CHECK_INT(winmap_clean_title("Settings", o, sizeof(o)), 8);
	CHECK_STR(o, "Settings");
	winmap_clean_title("  padded \t title\n", o, sizeof(o));
	CHECK_STR(o, "padded   title");
	winmap_clean_title("a\x01" "b\x7f" "c\x1b[31md", o, sizeof(o));
	CHECK_STR(o, "abc[31md");                                   /* controls dropped */
	winmap_clean_title("line1\r\nline2", o, sizeof(o));
	CHECK_STR(o, "line1  line2");
	/* valid multi-byte text survives */
	winmap_clean_title("\xe0\xa6\xac\xe0\xa6\xbe\xe0\xa6\x82\xe0\xa6\xb2\xe0\xa6\xbe", o, sizeof(o));   /* বাংলা */
	CHECK_STR(o, "\xe0\xa6\xac\xe0\xa6\xbe\xe0\xa6\x82\xe0\xa6\xb2\xe0\xa6\xbe");
	winmap_clean_title("x \xf0\x9f\x98\x80 y", o, sizeof(o));                                       /* 4-byte */
	CHECK_STR(o, "x \xf0\x9f\x98\x80 y");
	/* invalid UTF-8 becomes U+FFFD, one per bad byte */
	winmap_clean_title("a\xffz", o, sizeof(o));
	CHECK_STR(o, "a\xef\xbf\xbdz");
	winmap_clean_title("a\xc0\x80z", o, sizeof(o));              /* overlong NUL */
	CHECK_STR(o, "a\xef\xbf\xbd\xef\xbf\xbdz");
	winmap_clean_title("a\xed\xa0\x80z", o, sizeof(o));          /* UTF-16 surrogate */
	CHECK_STR(o, "a\xef\xbf\xbd\xef\xbf\xbd\xef\xbf\xbdz");
	winmap_clean_title("a\xf4\x90\x80\x80z", o, sizeof(o));      /* above U+10FFFF */
	CHECK_STR(o, "a\xef\xbf\xbd\xef\xbf\xbd\xef\xbf\xbd\xef\xbf\xbdz");
	winmap_clean_title("a\xe0\xa6z", o, sizeof(o));              /* truncated sequence */
	CHECK_STR(o, "a\xef\xbf\xbd\xef\xbf\xbdz");
	winmap_clean_title("a\xc2\x85z", o, sizeof(o));              /* C1 control (NEL) dropped */
	CHECK_STR(o, "az");
	/* truncation never splits a character: 3-byte letters, room for 8 bytes -> 2 letters */
	winmap_clean_title("\xe0\xa6\xac\xe0\xa6\xbe\xe0\xa6\x82\xe0\xa6\xb2", o, 8);
	CHECK_STR(o, "\xe0\xa6\xac\xe0\xa6\xbe");
	CHECK_INT(winmap_clean_title("abcdef", o, 4), 3);
	CHECK_STR(o, "abc");
	CHECK_INT(winmap_clean_title("abc", o, 1), 0);
	CHECK_STR(o, "");
	CHECK_INT(winmap_clean_title(NULL, o, sizeof(o)), 0);
	CHECK_INT(winmap_clean_title("   ", o, sizeof(o)), 0);
	CHECK_INT(winmap_clean_title("x", NULL, 0), 0);
	/* long titles are cut to the limit */
	{
		char big[1000], res[WIN_TITLE_MAX + 1];

		memset(big, 'A', sizeof(big) - 1);
		big[sizeof(big) - 1] = '\0';
		CHECK_INT(winmap_clean_title(big, res, sizeof(res)), WIN_TITLE_MAX);
	}
}

static void test_json_escape(void)
{
	char o[64];

	winmap_json_escape("plain", o, sizeof(o));
	CHECK_STR(o, "plain");
	winmap_json_escape("a\"b\\c", o, sizeof(o));
	CHECK_STR(o, "a\\\"b\\\\c");
	winmap_json_escape("t\x01x", o, sizeof(o));
	CHECK_STR(o, "t\\u0001x");
	winmap_json_escape("\xe0\xa6\xac", o, sizeof(o));
	CHECK_STR(o, "\xe0\xa6\xac");
	/* an escape or a character is never cut in half */
	winmap_json_escape("ab\"cd", o, 4);
	CHECK_STR(o, "ab");
	winmap_json_escape("a\xe0\xa6\xac", o, 3);
	CHECK_STR(o, "a");
	winmap_json_escape("a\x01", o, 7);                       /* "a\u0001" needs 7 bytes + the NUL */
	CHECK_STR(o, "a");
	winmap_json_escape("a\x01", o, 8);
	CHECK_STR(o, "a\\u0001");
}

static void test_identity(void)
{
	struct win_ident id;
	char cls[64], t[64];
	size_t n;

	winmap_identify("waydroid.com.android.settings", &id);
	CHECK_STR(id.klass, "waydroid.com.android.settings");
	CHECK_STR(id.pkg, "com.android.settings");
	CHECK_STR(id.app_id, "waydroid.com.android.settings");

	winmap_identify("com.android.settings", &id);
	CHECK_STR(id.klass, "waydroid.com.android.settings");   /* matches waydroid.<pkg>.desktop */
	CHECK_STR(id.pkg, "com.android.settings");

	winmap_identify("Waydroid", &id);
	CHECK_STR(id.klass, "Waydroid");
	CHECK_STR(id.pkg, "");

	winmap_identify(NULL, &id);
	CHECK_STR(id.klass, "androix");
	CHECK_STR(id.pkg, "");
	winmap_identify("", &id);
	CHECK_STR(id.klass, "androix");
	winmap_identify("   ", &id);
	CHECK_STR(id.klass, "androix");

	winmap_identify("my app", &id);                         /* blanks are not allowed in a class */
	CHECK_STR(id.klass, "my_app");
	winmap_identify("../../etc/passwd", &id);               /* never becomes a package (file name!) */
	CHECK_STR(id.pkg, "");
	winmap_identify("waydroid.../x", &id);
	CHECK_STR(id.pkg, "");
	winmap_identify("a.b/c", &id);
	CHECK_STR(id.pkg, "");
	winmap_identify("com.x.", &id);
	CHECK_STR(id.pkg, "");
	winmap_identify("1abc.def", &id);                       /* package names start with a letter */
	CHECK_STR(id.pkg, "");

	CHECK(winmap_pkg_is_safe("com.android.settings"));
	CHECK(winmap_pkg_is_safe("org.a_b-c.D1"));
	CHECK(!winmap_pkg_is_safe(""));
	CHECK(!winmap_pkg_is_safe(NULL));
	CHECK(!winmap_pkg_is_safe(".hidden"));
	CHECK(!winmap_pkg_is_safe("a..b"));
	CHECK(!winmap_pkg_is_safe("a/b"));
	CHECK(!winmap_pkg_is_safe("a b"));
	{
		char longpkg[300];

		memset(longpkg, 'a', sizeof(longpkg));
		longpkg[299] = '\0';
		CHECK(!winmap_pkg_is_safe(longpkg));
	}

	winmap_identify("com.android.settings", &id);
	memset(cls, 'X', sizeof(cls));
	n = winmap_wm_class(&id, cls, sizeof(cls));
	CHECK_INT(n, 2 * (strlen("waydroid.com.android.settings") + 1));
	CHECK_STR(cls, "waydroid.com.android.settings");                                   /* instance */
	CHECK_STR(cls + strlen(cls) + 1, "waydroid.com.android.settings");                 /* class */
	CHECK_INT(winmap_wm_class(&id, cls, 10), 0);                                       /* too small */

	winmap_display_title("Wi-Fi", &id, "AndroiX", t, sizeof(t));
	CHECK_STR(t, "Wi-Fi");
	winmap_display_title("", &id, "AndroiX", t, sizeof(t));
	CHECK_STR(t, "com.android.settings");
	winmap_identify("Waydroid", &id);
	winmap_display_title("", &id, "AndroiX", t, sizeof(t));
	CHECK_STR(t, "AndroiX");
	winmap_display_title(NULL, &id, NULL, t, sizeof(t));
	CHECK_STR(t, "AndroiX");
}

static void test_geometry(void)
{
	int w, h;
	uint32_t hints[18];
	uint32_t stack[5] = { 0x100, 0x200, 0x300, 0x400, 0x500 }, ours[3] = { 0x300, 0x999, 0x100 };
	int ranks[3];

	winmap_initial_size(800, 600, 1, 1, 1600, 900, 100, 60, &w, &h);
	CHECK_INT(w, 800); CHECK_INT(h, 600);
	winmap_initial_size(2000, 1200, 1, 1, 1600, 900, 100, 60, &w, &h);          /* bigger than the screen */
	CHECK_INT(w, 1600); CHECK_INT(h, 900);
	winmap_initial_size(10, 10, 1, 1, 1600, 900, 100, 60, &w, &h);              /* smaller than the minimum */
	CHECK_INT(w, 100); CHECK_INT(h, 60);
	winmap_initial_size(1600, 1200, 2, 2, 3000, 2000, 100, 60, &w, &h);         /* scale 2 buffer on a scale-2 output */
	CHECK_INT(w, 1600); CHECK_INT(h, 1200);
	winmap_initial_size(1600, 1200, 2, 1, 3000, 2000, 100, 60, &w, &h);         /* scale 2 buffer, scale-1 output */
	CHECK_INT(w, 800); CHECK_INT(h, 600);
	winmap_initial_size(0, 0, 1, 1, 1600, 900, 320, 200, &w, &h);               /* no buffer yet */
	CHECK_INT(w, 320); CHECK_INT(h, 200);
	winmap_initial_size(500, 500, 0, 0, 0, 0, 100, 60, &w, &h);                 /* nonsense scales / screen */
	CHECK_INT(w, 500); CHECK_INT(h, 500);
	winmap_initial_size(500, 500, 1, 1, 50, 40, 100, 60, &w, &h);               /* screen smaller than the minimum */
	CHECK_INT(w, 50); CHECK_INT(h, 40);

	winmap_size_hints(hints, 0, 0, 0, 0, 0, 0);
	CHECK_INT(hints[0], 0);
	winmap_size_hints(hints, 200, 100, 0, 0, 640, 480);
	CHECK_INT(hints[0], 2 | 16);
	CHECK_INT(hints[3], 640); CHECK_INT(hints[4], 480); CHECK_INT(hints[5], 200); CHECK_INT(hints[6], 100);
	winmap_size_hints(hints, 200, 100, 400, 0, 0, 0);
	CHECK_INT(hints[0], 16 | 32);
	CHECK_INT(hints[7], 400); CHECK_INT(hints[8], 0x7fffffff);
	winmap_size_hints(hints, 500, 300, 100, 100, 0, 0);                        /* max below min is lifted to min */
	CHECK_INT(hints[7], 500); CHECK_INT(hints[8], 300);
	winmap_size_hints(hints, 0, 50, 0, 0, 0, 0);
	CHECK_INT(hints[5], 1); CHECK_INT(hints[6], 50);

	winmap_stack_ranks(stack, 5, ours, 3, ranks);
	CHECK_INT(ranks[0], 2); CHECK_INT(ranks[1], -1); CHECK_INT(ranks[2], 0);
	winmap_stack_ranks(NULL, 0, ours, 3, ranks);
	CHECK_INT(ranks[0], -1);
}

/* ---- PNG cases from a directory ------------------------------------------------------------ */
static uint8_t *slurp(const char *dir, const char *name, const char *ext, size_t *len)
{
	char path[1024];
	FILE *f;
	uint8_t *buf;
	long n;

	snprintf(path, sizeof(path), "%s/%s.%s", dir, name, ext);
	f = fopen(path, "rb");
	if (!f) {
		fprintf(stderr, "cannot open %s\n", path);
		return NULL;
	}
	fseek(f, 0, SEEK_END);
	n = ftell(f);
	fseek(f, 0, SEEK_SET);
	buf = malloc((size_t)n + 1);
	if (!buf || fread(buf, 1, (size_t)n, f) != (size_t)n) {
		fclose(f);
		free(buf);
		return NULL;
	}
	fclose(f);
	*len = (size_t)n;
	return buf;
}

static void png_cases(const char *dir)
{
	char path[1024], kind[16], name[256], rest[256];
	FILE *f;

	snprintf(path, sizeof(path), "%s/cases.txt", dir);
	f = fopen(path, "r");
	if (!f) {
		fprintf(stderr, "no %s\n", path);
		failures++;
		return;
	}
	while (fscanf(f, "%15s %255s", kind, name) == 2) {
		size_t plen = 0, elen = 0;
		uint8_t *png, *want = NULL;
		uint32_t w, h;
		uint8_t *rgba = NULL;
		const char *err = NULL;
		int rc;

		if (strcmp(kind, "iconfail") == 0) {            /* name is the package here */
			uint32_t *words = NULL;
			size_t nw = 0;

			rc = winmap_icon_load(dir, name, &words, &nw, &err);
			CHECK_INT(rc, -1);
			if (rc == 0)
				free(words);
			continue;
		}
		if (strcmp(kind, "iconfile") == 0) {
			uint32_t *words = NULL;
			size_t nw = 0, i;

			if (fscanf(f, "%255s", rest) != 1)
				break;
			want = slurp(dir, name, "words", &elen);
			rc = winmap_icon_load(dir, rest, &words, &nw, &err);
			CHECK_INT(rc, 0);
			if (rc == 0 && want) {
				CHECK_INT(nw * 4, elen);
				for (i = 0; i < nw && nw * 4 == elen; i++) {
					uint32_t e = (uint32_t)want[i * 4] | (uint32_t)want[i * 4 + 1] << 8 |
					             (uint32_t)want[i * 4 + 2] << 16 | (uint32_t)want[i * 4 + 3] << 24;

					if (words[i] != e) {
						fprintf(stderr, "iconfile %s: word %zu is %08x, want %08x\n", rest, i, words[i], e);
						failures++;
						break;
					}
				}
			}
			free(words);
			free(want);
			continue;
		}
		png = slurp(dir, name, "png", &plen);
		CHECK(png != NULL);
		if (!png) {
			if (fscanf(f, "%255s", rest) != 1) break;
			continue;
		}
		if (strcmp(kind, "ok") == 0) {
			want = slurp(dir, name, "rgba", &elen);
			rc = ax_png_decode(png, plen, 4096, &w, &h, &rgba, &err);
			if (rc != 0)
				fprintf(stderr, "case %s: %s\n", name, err ? err : "?");
			CHECK_INT(rc, 0);
			if (rc == 0 && want) {
				CHECK_INT(elen, (long)w * h * 4);
				CHECK(elen == (size_t)w * h * 4 && memcmp(rgba, want, elen) == 0);
				if (elen == (size_t)w * h * 4 && memcmp(rgba, want, elen) != 0)
					fprintf(stderr, "case %s: pixels differ\n", name);
			}
			free(rgba);
		} else if (strcmp(kind, "err") == 0) {
			if (fscanf(f, " %255[^\n]", rest) != 1)
				rest[0] = '\0';
			rc = ax_png_decode(png, plen, 4096, &w, &h, &rgba, &err);
			CHECK_INT(rc, -1);
			CHECK(err != NULL && strstr(err, rest) != NULL);
			if (!(err && strstr(err, rest)))
				fprintf(stderr, "case %s: message \"%s\" lacks \"%s\"\n", name, err ? err : "(null)", rest);
			if (rc == 0)
				free(rgba);
		} else if (strcmp(kind, "icon") == 0) {
			uint32_t *words = NULL;
			size_t nw = 0, i;
			int maxdim = 0;

			if (fscanf(f, "%d", &maxdim) != 1)
				maxdim = 128;
			want = slurp(dir, name, "words", &elen);
			rc = winmap_icon_from_png(png, plen, maxdim, &words, &nw, &err);
			CHECK_INT(rc, 0);
			if (rc == 0 && want) {
				CHECK_INT(nw * 4, elen);
				if (nw * 4 == elen) {
					for (i = 0; i < nw; i++) {
						uint32_t e = (uint32_t)want[i * 4] | (uint32_t)want[i * 4 + 1] << 8 |
						             (uint32_t)want[i * 4 + 2] << 16 | (uint32_t)want[i * 4 + 3] << 24;

						if (words[i] != e) {
							fprintf(stderr, "case %s: word %zu is %08x, want %08x\n", name, i, words[i], e);
							failures++;
							break;
						}
					}
				}
			}
			free(words);
		} else {
			fprintf(stderr, "unknown case kind %s\n", kind);
			failures++;
		}
		free(png);
		free(want);
	}
	fclose(f);
}

int main(int argc, char **argv)
{
	test_mode();
	test_clean_title();
	test_json_escape();
	test_identity();
	test_geometry();
	if (argc > 1)
		png_cases(argv[1]);
	printf("test-winmap: %d checks, %d failures\n", checks, failures);
	return failures ? 1 : 0;
}
