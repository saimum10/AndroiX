/* SPDX-License-Identifier: GPL-3.0-or-later
 *
 * androix-test-client: a minimal wl_shm + xdg-shell client that stands in for Android.
 *
 * It draws an animated test pattern (with four fixed corner markers) into an xdg_toplevel,
 * follows configure events (resizes), and prints a JSON summary. Use it to check
 * androix-bridge and the X11 window on your own machine without booting Android:
 *
 *     androix display test
 *
 * It says NOTHING about how the real Android image behaves.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <getopt.h>
#include <poll.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

#include <wayland-client.h>
#include "client-input.h"
#include "xdg-shell-client-protocol.h"

#ifndef ANDROIX_BRIDGE_VERSION
#define ANDROIX_BRIDGE_VERSION "0.0.0"
#endif

#define NBUF 2
#define MARK 16

struct cbuf {
	struct wl_buffer *buf;
	bool busy;
	int w, h;
};

struct app {
	struct wl_display *display;
	struct wl_compositor *comp;
	struct wl_shm *shm;
	struct xdg_wm_base *wm;
	struct wl_output *output;
	struct wl_surface *surface;
	struct xdg_surface *xs;
	struct xdg_toplevel *tl;
	struct wl_callback *frame;

	struct wl_shm_pool *pool;
	void *map;
	size_t map_size;
	struct cbuf bufs[NBUF];
	int bw, bh;                 /* current buffer size */
	int want_w, want_h;         /* from configure */

	bool configured, frame_ready, closed;
	int configures, resizes, frames;
	int last_cfg_w, last_cfg_h;
	bool st_fullscreen, st_maximized, st_activated;
	int out_w, out_h, out_scale, out_mm_w, out_mm_h;
	uint32_t serial;
	bool argb;
	bool uncapped;
	bool have_solid;
	uint32_t solid;
	int fullscreen_after;       /* request fullscreen after N frames (0 = never) */
	bool did_fullscreen;
	int minimize_after, maximize_after, title_after;   /* Phase 5: window-manager requests after N frames */
	bool did_minimize, did_maximize, did_title;
	const char *new_title;
	bool log_input;             /* Phase 6: behave like the hwcomposer's input side */
	int lock_after, unlock_after;
	bool ignore_close;          /* keep running when the compositor asks to close (a task that refuses) */
	int close_events;
	uint32_t globals_seen;
	char bound[256];
};

static double now_s(void)
{
	struct timespec ts;

	clock_gettime(CLOCK_MONOTONIC, &ts);
	return (double)ts.tv_sec + (double)ts.tv_nsec / 1e9;
}

/* ---- buffers --------------------------------------------------------------------------- */
static void buf_release(void *data, struct wl_buffer *b)
{
	struct cbuf *cb = data;

	(void)b;
	cb->busy = false;
}
static const struct wl_buffer_listener buf_listener = { .release = buf_release };

static void free_buffers(struct app *a)
{
	int i;

	for (i = 0; i < NBUF; i++) {
		if (a->bufs[i].buf)
			wl_buffer_destroy(a->bufs[i].buf);
		a->bufs[i].buf = NULL;
		a->bufs[i].busy = false;
	}
	if (a->pool)
		wl_shm_pool_destroy(a->pool);
	a->pool = NULL;
	if (a->map)
		munmap(a->map, a->map_size);
	a->map = NULL;
}

static int alloc_buffers(struct app *a, int w, int h)
{
	size_t stride = (size_t)w * 4, one = stride * (size_t)h;
	int fd, i;

	free_buffers(a);
	a->map_size = one * NBUF;
	fd = memfd_create("androix-test-client", MFD_CLOEXEC);
	if (fd < 0 || ftruncate(fd, (off_t)a->map_size) != 0) {
		perror("memfd");
		return -1;
	}
	a->map = mmap(NULL, a->map_size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
	if (a->map == MAP_FAILED) {
		a->map = NULL;
		close(fd);
		return -1;
	}
	a->pool = wl_shm_create_pool(a->shm, fd, (int32_t)a->map_size);
	close(fd);
	for (i = 0; i < NBUF; i++) {
		a->bufs[i].buf = wl_shm_pool_create_buffer(a->pool, (int32_t)(one * (size_t)i), w, h, (int32_t)stride,
		                                           a->argb ? WL_SHM_FORMAT_ARGB8888 : WL_SHM_FORMAT_XRGB8888);
		a->bufs[i].w = w;
		a->bufs[i].h = h;
		wl_buffer_add_listener(a->bufs[i].buf, &buf_listener, &a->bufs[i]);
	}
	if (a->bw != w || a->bh != h)
		a->resizes++;
	a->bw = w;
	a->bh = h;
	return 0;
}

static void fill(uint32_t *p, int stride_px, int x, int y, int w, int h, uint32_t c)
{
	int j, i;

	for (j = 0; j < h; j++)
		for (i = 0; i < w; i++)
			p[(size_t)(y + j) * (size_t)stride_px + (size_t)(x + i)] = c;
}

static void draw(struct app *a, struct cbuf *cb)
{
	size_t idx = (size_t)(cb - a->bufs);
	uint32_t *p = (uint32_t *)((char *)a->map + idx * (size_t)cb->w * 4 * (size_t)cb->h);
	int w = cb->w, h = cb->h;
	uint32_t g = 32 + ((uint32_t)a->frames * 3) % 64;
	uint32_t bg = a->have_solid ? a->solid : (0xff000000u | g << 16 | g << 8 | g);
	int bx = (a->frames * 7) % (w > 64 ? w - 64 : 1);

	fill(p, w, 0, 0, w, h, bg);
	if (!a->have_solid && h > 96)
		fill(p, w, bx, h / 2 - 32, w > 64 ? 64 : w, 64, 0xffffffffu);
	if (w >= 2 * MARK && h >= 2 * MARK) {
		fill(p, w, 0, 0, MARK, MARK, 0xffff0000u);                 /* top-left: red */
		fill(p, w, w - MARK, 0, MARK, MARK, 0xff00ff00u);          /* top-right: green */
		fill(p, w, 0, h - MARK, MARK, MARK, 0xff0000ffu);          /* bottom-left: blue */
		fill(p, w, w - MARK, h - MARK, MARK, MARK, 0xffffffffu);   /* bottom-right: white */
	}
}

/* ---- commit logic ---------------------------------------------------------------------- */
static void frame_done(void *data, struct wl_callback *cb, uint32_t t);
static const struct wl_callback_listener frame_listener = { .done = frame_done };

static void frame_done(void *data, struct wl_callback *cb, uint32_t t)
{
	struct app *a = data;

	(void)t;
	wl_callback_destroy(cb);
	a->frame = NULL;
	a->frame_ready = true;
}

static bool try_draw(struct app *a)
{
	int i, w, h;
	struct cbuf *cb = NULL;

	if (!a->configured || a->closed)
		return false;
	w = a->want_w > 0 ? a->want_w : 1280;
	h = a->want_h > 0 ? a->want_h : 720;
	if (w != a->bw || h != a->bh || !a->pool) {
		for (i = 0; i < NBUF; i++)
			if (a->bufs[i].busy)
				return false;   /* wait for releases before reallocating */
		if (alloc_buffers(a, w, h) != 0)
			return false;
	}
	if (!a->uncapped && !a->frame_ready)
		return false;
	for (i = 0; i < NBUF; i++)
		if (!a->bufs[i].busy) {
			cb = &a->bufs[i];
			break;
		}
	if (!cb)
		return false;
	draw(a, cb);
	wl_surface_attach(a->surface, cb->buf, 0, 0);
	wl_surface_damage_buffer(a->surface, 0, 0, cb->w, cb->h);
	if (!a->uncapped) {
		a->frame = wl_surface_frame(a->surface);
		wl_callback_add_listener(a->frame, &frame_listener, a);
		a->frame_ready = false;
	}
	wl_surface_commit(a->surface);
	cb->busy = true;
	a->frames++;
	if (a->lock_after > 0 && a->frames == a->lock_after)
		cin_lock_pointer(a->surface, true);
	if (a->unlock_after > 0 && a->frames == a->unlock_after)
		cin_lock_pointer(a->surface, false);
	if (a->fullscreen_after > 0 && !a->did_fullscreen && a->frames >= a->fullscreen_after) {
		xdg_toplevel_set_fullscreen(a->tl, NULL);
		a->did_fullscreen = true;
	}
	if (a->maximize_after > 0 && !a->did_maximize && a->frames >= a->maximize_after) {
		xdg_toplevel_set_maximized(a->tl);
		a->did_maximize = true;
	}
	if (a->title_after > 0 && !a->did_title && a->frames >= a->title_after && a->new_title) {
		xdg_toplevel_set_title(a->tl, a->new_title);
		a->did_title = true;
	}
	if (a->minimize_after > 0 && !a->did_minimize && a->frames >= a->minimize_after) {
		xdg_toplevel_set_minimized(a->tl);
		a->did_minimize = true;
	}
	return true;
}

/* ---- xdg-shell ------------------------------------------------------------------------- */
static void wm_ping(void *data, struct xdg_wm_base *wm, uint32_t serial)
{
	(void)data;
	xdg_wm_base_pong(wm, serial);
}
static const struct xdg_wm_base_listener wm_listener = { .ping = wm_ping };

static void xs_configure(void *data, struct xdg_surface *xs, uint32_t serial)
{
	struct app *a = data;

	xdg_surface_ack_configure(xs, serial);
	a->configured = true;
	a->frame_ready = true;
}
static const struct xdg_surface_listener xs_listener = { .configure = xs_configure };

static void tl_configure(void *data, struct xdg_toplevel *tl, int32_t w, int32_t h, struct wl_array *states)
{
	struct app *a = data;
	uint32_t *s;

	(void)tl;
	a->configures++;
	a->last_cfg_w = w;
	a->last_cfg_h = h;
	if (w > 0 && h > 0) {
		a->want_w = w;
		a->want_h = h;
	}
	a->st_fullscreen = a->st_maximized = a->st_activated = false;
	wl_array_for_each(s, states) {
		if (*s == XDG_TOPLEVEL_STATE_FULLSCREEN) a->st_fullscreen = true;
		if (*s == XDG_TOPLEVEL_STATE_MAXIMIZED) a->st_maximized = true;
		if (*s == XDG_TOPLEVEL_STATE_ACTIVATED) a->st_activated = true;
	}
}
static void tl_close(void *data, struct xdg_toplevel *tl)
{
	struct app *a = data;

	(void)tl;
	a->close_events++;
	if (!a->ignore_close)
		a->closed = true;
}
static void tl_bounds(void *data, struct xdg_toplevel *tl, int32_t w, int32_t h) { (void)data; (void)tl; (void)w; (void)h; }
static void tl_caps(void *data, struct xdg_toplevel *tl, struct wl_array *c) { (void)data; (void)tl; (void)c; }
static const struct xdg_toplevel_listener tl_listener = {
	.configure = tl_configure, .close = tl_close, .configure_bounds = tl_bounds, .wm_capabilities = tl_caps,
};

/* ---- output / registry ----------------------------------------------------------------- */
static void out_geometry(void *d, struct wl_output *o, int32_t x, int32_t y, int32_t pw, int32_t ph, int32_t sp,
                         const char *make, const char *model, int32_t tr)
{
	struct app *a = d;

	(void)o; (void)x; (void)y; (void)sp; (void)make; (void)model; (void)tr;
	a->out_mm_w = pw;
	a->out_mm_h = ph;
}
static void out_mode(void *d, struct wl_output *o, uint32_t flags, int32_t w, int32_t h, int32_t r)
{
	struct app *a = d;

	(void)o; (void)r;
	if (flags & WL_OUTPUT_MODE_CURRENT) {
		a->out_w = w;
		a->out_h = h;
	}
}
static void out_done(void *d, struct wl_output *o) { (void)d; (void)o; }
static void out_scale(void *d, struct wl_output *o, int32_t f) { struct app *a = d; (void)o; a->out_scale = f; }
static void out_name(void *d, struct wl_output *o, const char *n) { (void)d; (void)o; (void)n; }
static void out_desc(void *d, struct wl_output *o, const char *n) { (void)d; (void)o; (void)n; }
static const struct wl_output_listener out_listener = {
	.geometry = out_geometry, .mode = out_mode, .done = out_done, .scale = out_scale, .name = out_name,
	.description = out_desc,
};

static void reg_global(void *data, struct wl_registry *reg, uint32_t name, const char *iface, uint32_t ver)
{
	struct app *a = data;

	if (strcmp(iface, "wl_compositor") == 0) {
		a->comp = wl_registry_bind(reg, name, &wl_compositor_interface, ver < 4 ? ver : 4);
	} else if (strcmp(iface, "wl_shm") == 0) {
		a->shm = wl_registry_bind(reg, name, &wl_shm_interface, 1);
	} else if (strcmp(iface, "xdg_wm_base") == 0) {
		a->wm = wl_registry_bind(reg, name, &xdg_wm_base_interface, ver < 5 ? ver : 5);
	} else if (strcmp(iface, "wl_output") == 0) {
		a->output = wl_registry_bind(reg, name, &wl_output_interface, ver < 3 ? ver : 3);
		wl_output_add_listener(a->output, &out_listener, a);
	}
	if (a->log_input)
		cin_global(reg, name, iface, ver);
	if (strlen(a->bound) + strlen(iface) + 2 < sizeof(a->bound)) {
		if (a->bound[0])
			strcat(a->bound, ",");
		strcat(a->bound, iface);
	}
}
static void reg_remove(void *d, struct wl_registry *r, uint32_t n) { (void)d; (void)r; (void)n; }
static const struct wl_registry_listener reg_listener = { .global = reg_global, .global_remove = reg_remove };

/* ---- main ------------------------------------------------------------------------------ */
int main(int argc, char **argv)
{
	struct app a;
	double seconds = 5.0, t0, t_end;
	const char *sock = NULL, *title = "AndroiX test client", *app_id = "androix.test-client";
	int c, w = 0, h = 0, min_w = 0, min_h = 0, max_w = 0, max_h = 0;
	struct wl_registry *reg;
	int fullscreen_after = 0;
	bool json = true;
	static const struct option lo[] = {
		{ "socket", required_argument, 0, 's' }, { "seconds", required_argument, 0, 't' },
		{ "size", required_argument, 0, 'z' }, { "uncapped", no_argument, 0, 'u' },
		{ "solid", required_argument, 0, 'c' }, { "argb", no_argument, 0, 'a' },
		{ "title", required_argument, 0, 'T' }, { "fullscreen-after", required_argument, 0, 'f' },
		{ "app-id", required_argument, 0, 'A' }, { "minimize-after", required_argument, 0, 'm' },
		{ "maximize-after", required_argument, 0, 'M' }, { "title-after", required_argument, 0, 'n' },
		{ "new-title", required_argument, 0, 'N' }, { "ignore-close", no_argument, 0, 'i' },
		{ "min-size", required_argument, 0, 'l' }, { "max-size", required_argument, 0, 'x' },
		{ "log-input", no_argument, 0, 'I' }, { "lock-after", required_argument, 0, 'L' },
		{ "unlock-after", required_argument, 0, 'U' },
		{ "version", no_argument, 0, 'V' }, { "help", no_argument, 0, 'h' }, { 0, 0, 0, 0 },
	};

	memset(&a, 0, sizeof(a));
	while ((c = getopt_long(argc, argv, "h", lo, NULL)) != -1) {
		switch (c) {
		case 's': sock = optarg; break;
		case 't': seconds = atof(optarg); break;
		case 'z':
			if (sscanf(optarg, "%dx%d", &w, &h) != 2 || w < 16 || h < 16) {
				fprintf(stderr, "bad --size\n");
				return 2;
			}
			break;
		case 'u': a.uncapped = true; break;
		case 'c': a.have_solid = true; a.solid = 0xff000000u | (uint32_t)strtoul(optarg, NULL, 16); break;
		case 'a': a.argb = true; break;
		case 'T': title = optarg; break;
		case 'f': fullscreen_after = atoi(optarg); break;
		case 'A': app_id = optarg; break;
		case 'm': a.minimize_after = atoi(optarg); break;
		case 'M': a.maximize_after = atoi(optarg); break;
		case 'n': a.title_after = atoi(optarg); break;
		case 'N': a.new_title = optarg; break;
		case 'i': a.ignore_close = true; break;
		case 'I': a.log_input = true; break;
		case 'L': a.lock_after = atoi(optarg); break;
		case 'U': a.unlock_after = atoi(optarg); break;
		case 'l':
			if (sscanf(optarg, "%dx%d", &min_w, &min_h) != 2) { fprintf(stderr, "bad --min-size\n"); return 2; }
			break;
		case 'x':
			if (sscanf(optarg, "%dx%d", &max_w, &max_h) != 2) { fprintf(stderr, "bad --max-size\n"); return 2; }
			break;
		case 'V': printf("androix-test-client %s\n", ANDROIX_BRIDGE_VERSION); return 0;
		default:
			fprintf(stderr,
			        "usage: androix-test-client [--socket NAME] [--seconds S] [--size WxH] [--uncapped]\n"
			        "                           [--solid RRGGBB] [--argb] [--title T] [--fullscreen-after N]\n"
			        "                           [--app-id ID] [--min-size WxH] [--max-size WxH] [--ignore-close]\n"
			        "                           [--minimize-after N] [--maximize-after N] [--title-after N --new-title T]\n"
			        "                           [--log-input] [--lock-after N] [--unlock-after N]\n"
			        "Connects to $WAYLAND_DISPLAY (default androix-0) and prints a JSON summary.\n");
			return c == 'h' ? 0 : 2;
		}
	}
	a.fullscreen_after = fullscreen_after;
	if (w > 0) {
		a.want_w = w;
		a.want_h = h;
	}
	if (!sock)
		sock = getenv("WAYLAND_DISPLAY") ? getenv("WAYLAND_DISPLAY") : "androix-0";
	a.display = wl_display_connect(sock);
	if (!a.display) {
		fprintf(stderr, "androix-test-client: cannot connect to Wayland socket '%s' (is androix-bridge running?)\n", sock);
		return 1;
	}
	reg = wl_display_get_registry(a.display);
	wl_registry_add_listener(reg, &reg_listener, &a);
	wl_display_roundtrip(a.display);
	wl_display_roundtrip(a.display);
	if (!a.comp || !a.shm || !a.wm) {
		fprintf(stderr, "androix-test-client: the compositor lacks wl_compositor/wl_shm/xdg_wm_base\n");
		return 1;
	}
	xdg_wm_base_add_listener(a.wm, &wm_listener, &a);
	if (a.log_input)
		cin_start(a.display);
	a.surface = wl_compositor_create_surface(a.comp);
	a.xs = xdg_wm_base_get_xdg_surface(a.wm, a.surface);
	xdg_surface_add_listener(a.xs, &xs_listener, &a);
	a.tl = xdg_surface_get_toplevel(a.xs);
	xdg_toplevel_add_listener(a.tl, &tl_listener, &a);
	xdg_toplevel_set_title(a.tl, title);
	xdg_toplevel_set_app_id(a.tl, app_id);
	if (min_w > 0 || min_h > 0)
		xdg_toplevel_set_min_size(a.tl, min_w, min_h);
	if (max_w > 0 || max_h > 0)
		xdg_toplevel_set_max_size(a.tl, max_w, max_h);
	wl_surface_commit(a.surface);   /* initial commit, answered by the first configure */

	t0 = now_s();
	t_end = t0 + seconds;
	while (!a.closed && now_s() < t_end) {
		struct pollfd pfd;
		int timeout = 20;

		while (wl_display_prepare_read(a.display) != 0)
			wl_display_dispatch_pending(a.display);
		wl_display_flush(a.display);
		pfd.fd = wl_display_get_fd(a.display);
		pfd.events = POLLIN;
		pfd.revents = 0;
		if (a.uncapped)
			timeout = 1;
		if (poll(&pfd, 1, timeout) > 0 && (pfd.revents & POLLIN)) {
			if (wl_display_read_events(a.display) < 0)
				break;
		} else {
			wl_display_cancel_read(a.display);
		}
		if (wl_display_dispatch_pending(a.display) < 0)
			break;
		while (try_draw(&a)) {
			if (!a.uncapped)
				break;
			if (now_s() >= t_end)
				break;
		}
	}
	{
		double el = now_s() - t0;

		wl_display_roundtrip(a.display);
		if (json)
			printf("{\"client_version\": \"%s\", \"frames\": %d, \"seconds\": %.3f, \"fps\": %.2f, "
			       "\"configures\": %d, \"resizes\": %d, \"last_configure\": [%d, %d], \"buffer\": [%d, %d], "
			       "\"state\": {\"fullscreen\": %s, \"maximized\": %s, \"activated\": %s}, "
			       "\"output\": {\"width\": %d, \"height\": %d, \"scale\": %d, \"mm_width\": %d, \"mm_height\": %d}, "
			       "\"closed\": %s, \"close_events\": %d, \"globals\": \"%s\"}\n",
			       ANDROIX_BRIDGE_VERSION, a.frames, el, el > 0 ? a.frames / el : 0.0, a.configures, a.resizes,
			       a.last_cfg_w, a.last_cfg_h, a.bw, a.bh, a.st_fullscreen ? "true" : "false",
			       a.st_maximized ? "true" : "false", a.st_activated ? "true" : "false", a.out_w, a.out_h,
			       a.out_scale, a.out_mm_w, a.out_mm_h, a.closed ? "true" : "false", a.close_events, a.bound);
	}
	if (a.frame)
		wl_callback_destroy(a.frame);
	free_buffers(&a);
	xdg_toplevel_destroy(a.tl);
	xdg_surface_destroy(a.xs);
	wl_surface_destroy(a.surface);
	if (a.output)
		wl_output_release(a.output);
	xdg_wm_base_destroy(a.wm);
	wl_shm_destroy(a.shm);
	wl_compositor_destroy(a.comp);
	wl_registry_destroy(reg);
	wl_display_disconnect(a.display);
	return 0;
}
