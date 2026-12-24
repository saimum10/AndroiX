/* SPDX-License-Identifier: GPL-3.0-or-later
 *
 * Wayland server side of androix-bridge.
 *
 * Implemented: wl_compositor v4 (surfaces, regions as no-ops), wl_shm v1 with ARGB8888/XRGB8888,
 * xdg_wm_base v5 (toplevels; a popup is dismissed at once), wl_output v3; wl_seat and the other
 * input globals are in input.c (Phase 6); zwp_linux_dmabuf_v1 v3 (GPU buffers) is in dmabuf.c.
 * Frame callbacks are paced by a timer.
 *
 * Two window modes (Phase 5):
 *   desktop  one X11 window; the first xdg_toplevel is shown in it, further ones are ignored.
 *   multi    every xdg_toplevel (= Android task) gets its own X11 window with the title, the
 *            WM_CLASS and the icon of its app; closing the window asks Android to close the task;
 *            the window goes away when the toplevel does.
 *
 * Multi mode also has wl_subcompositor and wp_viewporter. Not implemented on purpose: wl_drm (the
 * legacy Mesa protocol; Waydroid's hwcomposer does not use it) and real xdg popups (it creates
 * toplevels and subsurfaces only).
 */
#define _GNU_SOURCE
#include "bridge.h"
#include "input.h"
#include "compose.h"
#include "dmabuf.h"

#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/timerfd.h>
#include <unistd.h>

#include <wayland-server.h>
#include "xdg-shell-server-protocol.h"
#include "viewporter-server-protocol.h"

#define MAX_INFLIGHT 3

struct rect { int x1, y1, x2, y2; bool valid; };

struct pool {
	struct bridge *b;
	int fd;
	size_t size;
	int refs;
	void *map;             /* put-image path, mapped lazily */
	size_t map_size;
	xcb_shm_seg_t seg;     /* shm-fd path, attached lazily */
	bool seg_failed;
};

struct buffer {
	struct bridge *b;
	struct wl_resource *res;   /* NULL once the client destroyed it */
	struct pool *pool;
	int32_t offset, width, height, stride;
	int users;                 /* pending attach + current content + in-flight X requests */
	bool committed;            /* the client expects a release event */
	bool alpha;                /* ARGB8888 (else XRGB8888) */
	struct dmabuf *dma;        /* GPU buffer; then pool is NULL */
};

/* The picture of one composed (multi-window) toplevel. Refcounted: the X server may still be
 * reading it after the toplevel is gone. */
struct canvas {
	struct bridge *b;
	int refs, busy;            /* busy: X requests in flight */
	int w, h, fd;
	uint32_t *px;
	size_t size;
	xcb_shm_seg_t seg;
};

struct toplevel {
	struct bridge *b;
	struct surface *surface;
	struct wl_resource *res;
	struct wl_list link;           /* bridge.toplevels */
	struct xwin *xw;               /* NULL until the toplevel shows content (and after it lost its window) */
	struct toplevel *parent;
	int cfg_w, cfg_h;
	uint32_t cfg_states;           /* bit mask, see state_bits() */
	bool configured, cfg_pending;
	char title[WIN_TITLE_MAX + 1]; /* as Android sent it, cleaned */
	struct win_ident ident;
	int min_w, min_h, max_w, max_h;
	bool want_fullscreen, want_maximized;   /* requested before the window existed */
	bool user_closed;              /* the user destroyed the window; Android was asked to close */
	bool ignored;                  /* desktop mode: a second toplevel, never shown */
	/* composed toplevels (multi mode, Android draws into subsurfaces) */
	struct crect geo;              /* union of the layers, Android display coordinates */
	struct crect cdmg;             /* damage, same coordinates */
	uint32_t *flat;                /* the layers composited, geo.w x geo.h */
	struct canvas *out;            /* what the X window shows, window sized */
	bool dma_canvas_ok;            /* out holds the previous GPU frame: only damage needs converting */
	bool comp_dirty, comp_full;
	double zoom;                   /* window pixels per Android pixel, as the user left it */
	int req_w[4], req_h[4], req_i; /* sizes we asked the X server for (their echo is not a user resize) */
};

struct surface {
	struct bridge *b;
	struct wl_resource *res;
	struct wl_resource *xdg_res;   /* xdg_surface */
	struct toplevel *tl;
	struct wl_list link;
	struct wl_list frames;         /* committed frame callbacks (struct frame_cb) */
	struct {
		struct buffer *buffer;
		bool attached;
		int32_t scale, transform;
		struct rect dmg_surf, dmg_buf;
		struct wl_list frames;
	} pending;
	struct buffer *content;        /* committed, not yet presented */
	bool dirty;
	int32_t last_w, last_h;
	struct rect dmg;               /* accumulated since last present, buffer pixels */

	/* wl_subcompositor / wp_viewporter (multi mode only) */
	struct surface *parent;
	struct wl_resource *sub_res, *vp_res;
	struct wl_list children;       /* bottom to top, by child_link */
	struct wl_list child_link;
	int x, y, pend_x, pend_y;      /* position in the parent */
	bool sync;
	struct { double sx, sy, sw, sh; int dw, dh; } vp, vp_pend;   /* <= 0: unset */
	uint32_t *px;                  /* private copy of the last applied buffer */
	int px_w, px_h, px_scale;
	bool px_alpha;
	struct {
		bool attached;
		struct buffer *buffer;
		struct rect dmg;
		int scale;
		bool has;
	} cached;
};

struct frame_cb {
	struct wl_resource *res;
	struct wl_list link;
};

struct inflight {
	struct wl_list link;
	unsigned int seq;
	uint64_t t0;
	struct buffer *buf;
	struct canvas *cv;
};

struct bridge {
	struct options opt;
	struct wl_display *display;
	struct wl_event_loop *loop;
	struct x11 x;
	struct stats st;
	struct wl_list surfaces;
	struct wl_list toplevels;
	struct wl_list outputs;        /* output resources (via wl_resource_get_link) */
	struct wl_list inflight;
	int n_inflight;
	struct xwin *desktop_win;      /* desktop mode: the one window */
	struct toplevel *desktop_tl;   /* ... and the toplevel shown in it */
	bool hold_show;                /* --no-show: windows stay unmapped until SIGUSR1 */
	struct wl_event_source *tick_src, *x_src, *stats_src, *run_src, *sig[4];
	int tick_fd;
	bool tick_armed;
	uint64_t last_deadline_ns;
	uint32_t serial;
	bool cfg_dirty, out_dirty;
	bool warned_transform, warned_multi;
	int stats_ticks;
	struct wl_listener client_created;
	struct input *input;
	struct dmabuf_dev *gpu;        /* NULL: wl_shm only */
	int exit_code;
};

#define DESKTOP_MIN_W 320
#define DESKTOP_MIN_H 200
#define MULTI_FLOOR_W 120      /* window-manager hint only: Android's own minimum wins when larger */
#define MULTI_FLOOR_H 80

static bool is_multi(const struct bridge *b)
{
	return b->opt.mode == WIN_MODE_MULTI;
}

static void toplevel_unmap(struct toplevel *t);
static void surface_leave_tree(struct surface *s);
static void mark_cfg(struct bridge *b, struct toplevel *t);
static void arm_tick(struct bridge *b);
static void send_configure(struct bridge *b, struct toplevel *t, bool force);
static void canvas_unref(struct canvas *cv);
static struct canvas *canvas_new(struct bridge *b, int w, int h);
static void tree_commit(struct surface *s);
static void render_toplevel(struct bridge *b, struct toplevel *t);
static void display_title(const struct toplevel *t, char *out, size_t n);
static void load_icon(struct toplevel *t);
static void flush_config(struct bridge *b);

static struct surface *root_of(struct surface *s)
{
	while (s->parent)
		s = s->parent;
	return s;
}

static bool is_composed(const struct toplevel *t)
{
	return t && t->surface && !wl_list_empty(&t->surface->children);
}

/* ======================================================================================== */
/* rectangles                                                                               */
/* ======================================================================================== */
static void rect_union(struct rect *r, int x1, int y1, int x2, int y2)
{
	if (x2 <= x1 || y2 <= y1)
		return;
	if (!r->valid) {
		r->x1 = x1; r->y1 = y1; r->x2 = x2; r->y2 = y2; r->valid = true;
		return;
	}
	if (x1 < r->x1) r->x1 = x1;
	if (y1 < r->y1) r->y1 = y1;
	if (x2 > r->x2) r->x2 = x2;
	if (y2 > r->y2) r->y2 = y2;
}

static int sat_add(int32_t a, int32_t b)
{
	int64_t v = (int64_t)a + (int64_t)b;

	if (v > 1 << 20) return 1 << 20;
	if (v < -(1 << 20)) return -(1 << 20);
	return (int)v;
}

/* ======================================================================================== */
/* pools and buffers                                                                        */
/* ======================================================================================== */
static void pool_unref(struct pool *p)
{
	if (--p->refs > 0)
		return;
	if (p->seg)
		x11_shm_detach(&p->b->x, p->seg);
	if (p->map)
		munmap(p->map, p->map_size);
	close(p->fd);
	free(p);
}

static void buffer_free(struct buffer *bf)
{
	if (bf->pool)
		pool_unref(bf->pool);
	dmabuf_destroy(bf->dma);
	free(bf);
}

static void buffer_unref(struct buffer *bf)
{
	if (--bf->users > 0)
		return;
	if (bf->committed && bf->res)
		wl_buffer_send_release(bf->res);
	bf->committed = false;
	if (!bf->res)
		buffer_free(bf);
}

static void buffer_resource_destroy(struct wl_resource *res)
{
	struct buffer *bf = wl_resource_get_user_data(res);

	bf->res = NULL;
	if (bf->users == 0)
		buffer_free(bf);
}

static void buffer_destroy_req(struct wl_client *c, struct wl_resource *res)
{
	(void)c;
	wl_resource_destroy(res);
}

static const struct wl_buffer_interface buffer_impl = { .destroy = buffer_destroy_req };

static struct wl_resource *dma_new_buffer(void *data, struct wl_client *c, uint32_t id, struct dmabuf *d)
{
	struct bridge *b = data;
	struct buffer *bf = calloc(1, sizeof(*bf));

	if (bf)
		bf->res = wl_resource_create(c, &wl_buffer_interface, 1, id);
	if (!bf || !bf->res) {
		free(bf);
		dmabuf_destroy(d);
		wl_client_post_no_memory(c);
		return NULL;
	}
	bf->b = b;
	bf->dma = d;
	bf->width = dmabuf_width(d);
	bf->height = dmabuf_height(d);
	bf->stride = bf->width * 4;
	bf->alpha = dmabuf_has_alpha(d);
	if (!dmabuf_usable(d) && b->st.dmabuf_failed++ == 0)
		LOGW("could not import a GPU buffer (%dx%d); such frames stay empty. "
		     "'androix display gpu off' switches to software rendering", bf->width, bf->height);
	wl_resource_set_implementation(bf->res, &buffer_impl, bf, buffer_resource_destroy);
	return bf->res;
}

/* What Android really draws with (stats): 1x1 background buffers are not frames. */
static void note_frame(struct bridge *b, const struct buffer *bf)
{
	if (bf->width <= 1 && bf->height <= 1)
		return;
	if (bf->dma)
		b->st.dmabuf_frames++;
	else
		b->st.shm_frames++;
}

static bool dma_read_timed(struct bridge *b, struct dmabuf *d, uint32_t *dst, size_t stride,
                           int x, int y, int w, int h)
{
	uint64_t t0 = now_ns();
	bool ok = dmabuf_read(d, dst, stride, x, y, w, h);

	if (ok) {
		b->st.dmabuf_reads++;
		b->st.dmabuf_read_ns_total += now_ns() - t0;
	}
	return ok;
}

static void pool_create_buffer(struct wl_client *c, struct wl_resource *res, uint32_t id, int32_t offset,
                               int32_t width, int32_t height, int32_t stride, uint32_t format)
{
	struct pool *p = wl_resource_get_user_data(res);
	struct buffer *bf;

	if (format != WL_SHM_FORMAT_ARGB8888 && format != WL_SHM_FORMAT_XRGB8888) {
		wl_resource_post_error(res, WL_SHM_ERROR_INVALID_FORMAT, "unsupported wl_shm format 0x%x", format);
		return;
	}
	if (offset < 0 || width <= 0 || height <= 0 || stride < width * 4 ||
	    (uint64_t)offset + (uint64_t)stride * (uint64_t)height > p->size) {
		wl_resource_post_error(res, WL_SHM_ERROR_INVALID_STRIDE, "invalid buffer geometry");
		return;
	}
	bf = calloc(1, sizeof(*bf));
	if (!bf) {
		wl_client_post_no_memory(c);
		return;
	}
	bf->b = p->b;
	bf->pool = p;
	p->refs++;
	bf->offset = offset;
	bf->width = width;
	bf->height = height;
	bf->stride = stride;
	bf->alpha = format == WL_SHM_FORMAT_ARGB8888;
	bf->res = wl_resource_create(c, &wl_buffer_interface, 1, id);
	if (!bf->res) {
		pool_unref(p);
		free(bf);
		wl_client_post_no_memory(c);
		return;
	}
	wl_resource_set_implementation(bf->res, &buffer_impl, bf, buffer_resource_destroy);
}

static void pool_destroy_req(struct wl_client *c, struct wl_resource *res)
{
	(void)c;
	wl_resource_destroy(res);
}

static void pool_resize(struct wl_client *c, struct wl_resource *res, int32_t size)
{
	struct pool *p = wl_resource_get_user_data(res);

	(void)c;
	if (size < 0 || (size_t)size < p->size) {
		wl_resource_post_error(res, WL_SHM_ERROR_INVALID_FD, "pools can only grow");
		return;
	}
	p->size = (size_t)size;
	/* the X server mapped the old size, and our own mapping is stale as well */
	if (p->seg) {
		x11_shm_detach(&p->b->x, p->seg);
		p->seg = 0;
	}
	if (p->map) {
		munmap(p->map, p->map_size);
		p->map = NULL;
	}
}

static const struct wl_shm_pool_interface pool_impl = {
	.create_buffer = pool_create_buffer,
	.destroy = pool_destroy_req,
	.resize = pool_resize,
};

static void pool_resource_destroy(struct wl_resource *res)
{
	pool_unref(wl_resource_get_user_data(res));
}

static void shm_create_pool(struct wl_client *c, struct wl_resource *res, uint32_t id, int32_t fd, int32_t size)
{
	struct bridge *b = wl_resource_get_user_data(res);
	struct pool *p;
	struct stat st;
	struct wl_resource *pr;

	if (size <= 0) {
		wl_resource_post_error(res, WL_SHM_ERROR_INVALID_STRIDE, "invalid pool size");
		close(fd);
		return;
	}
	if (fstat(fd, &st) != 0 || !S_ISREG(st.st_mode) || st.st_size < size) {
		wl_resource_post_error(res, WL_SHM_ERROR_INVALID_FD, "pool fd is not a regular file of at least the pool size");
		close(fd);
		return;
	}
	p = calloc(1, sizeof(*p));
	if (!p) {
		close(fd);
		wl_client_post_no_memory(c);
		return;
	}
	p->b = b;
	p->fd = fd;
	p->size = (size_t)size;
	p->refs = 1;
	pr = wl_resource_create(c, &wl_shm_pool_interface, wl_resource_get_version(res), id);
	if (!pr) {
		close(fd);
		free(p);
		wl_client_post_no_memory(c);
		return;
	}
	wl_resource_set_implementation(pr, &pool_impl, p, pool_resource_destroy);
}

static const struct wl_shm_interface shm_impl = { .create_pool = shm_create_pool };

static void bind_note(struct bridge *b, struct wl_client *c, const char *iface, uint32_t version)
{
	pid_t pid = 0;
	uid_t uid;
	gid_t gid;

	wl_client_get_credentials(c, &pid, &uid, &gid);
	LOGI("client (pid %d) bound %s v%u", (int)pid, iface, version);
	stats_note_bind(&b->st, iface, version);
}

static void bind_note_dmabuf(void *data, struct wl_client *c, uint32_t version)
{
	bind_note(data, c, "zwp_linux_dmabuf_v1", version);
}

static void shm_bind(struct wl_client *c, void *data, uint32_t version, uint32_t id)
{
	struct wl_resource *r = wl_resource_create(c, &wl_shm_interface, (int)version, id);

	if (!r) {
		wl_client_post_no_memory(c);
		return;
	}
	wl_resource_set_implementation(r, &shm_impl, data, NULL);
	wl_shm_send_format(r, WL_SHM_FORMAT_ARGB8888);
	wl_shm_send_format(r, WL_SHM_FORMAT_XRGB8888);
	bind_note(data, c, "wl_shm", version);
}

/* ======================================================================================== */
/* presenting                                                                               */
/* ======================================================================================== */
static void arm_tick(struct bridge *b)
{
	struct itimerspec its;
	uint64_t now = now_ns(), target;

	if (b->tick_armed)
		return;
	if (b->opt.refresh <= 0.0) {
		target = now + 1000;
	} else {
		uint64_t period = (uint64_t)(1e9 / b->opt.refresh);

		if (now - b->last_deadline_ns >= period)
			target = now + 500000;                       /* idle: show the frame almost at once */
		else
			target = b->last_deadline_ns + period;
	}
	memset(&its, 0, sizeof(its));
	its.it_value.tv_sec = (time_t)(target / 1000000000ull);
	its.it_value.tv_nsec = (long)(target % 1000000000ull);
	if (timerfd_settime(b->tick_fd, TFD_TIMER_ABSTIME, &its, NULL) == 0) {
		b->tick_armed = true;
		b->last_deadline_ns = target;
	}
}

static void process_fences(struct bridge *b)
{
	struct inflight *f, *tmp;

	wl_list_for_each_safe(f, tmp, &b->inflight, link) {
		uint64_t dt;

		if (!x11_fence_done(&b->x, f->seq))
			break;   /* replies arrive in order */
		dt = now_ns() - f->t0;
		b->st.fence_ns_total += dt;
		b->st.fence_count++;
		if (dt > b->st.fence_ns_max)
			b->st.fence_ns_max = dt;
		if (f->buf)
			buffer_unref(f->buf);
		if (f->cv) {
			f->cv->busy--;
			canvas_unref(f->cv);
		}
		wl_list_remove(&f->link);
		free(f);
		b->n_inflight--;
	}
}

static void track_fence(struct bridge *b, struct buffer *keep)
{
	struct inflight *f = calloc(1, sizeof(*f));

	if (!f) {
		/* cannot track: wait for the X server synchronously rather than risk reuse of the buffer */
		unsigned int seq = x11_fence(&b->x);
		int spins = 0;

		while (!x11_fence_done(&b->x, seq) && spins++ < 2000)
			usleep(500);
		return;
	}
	f->seq = x11_fence(&b->x);
	f->t0 = now_ns();
	f->buf = keep;
	if (keep)
		keep->users++;
	wl_list_insert(b->inflight.prev, &f->link);
	b->n_inflight++;
}

/* GPU buffer on a plain toplevel: convert the damage into a shared canvas and show that.
 * Returns like present_buffer. */
static int present_dmabuf(struct bridge *b, struct toplevel *t, struct buffer *bf, struct rect d)
{
	struct canvas *cv = t->out;
	struct inflight *f;
	int dw, dh, r = -1;

	if (cv && cv->busy > 0)
		return -2;                 /* X is still reading it: keep the frame for the next tick */
	if (!cv || cv->w != bf->width || cv->h != bf->height) {
		canvas_unref(cv);
		cv = t->out = canvas_new(b, bf->width, bf->height);
		if (!cv)
			return -1;
		t->dma_canvas_ok = false;
	}
	if (!t->dma_canvas_ok)
		d = (struct rect){ 0, 0, bf->width, bf->height, true };
	dw = d.x2 - d.x1;
	dh = d.y2 - d.y1;
	t->dma_canvas_ok = dma_read_timed(b, bf->dma, cv->px, (size_t)cv->w, d.x1, d.y1, dw, dh);
	if (!t->dma_canvas_ok)
		return -1;
	if (cv->seg)
		r = x11_present_shm(t->xw, cv->seg, 0, cv->w * 4, cv->w, cv->h, d.x1, d.y1, dw, dh);
	if (r >= 0) {
		int before = b->n_inflight;

		track_fence(b, NULL);
		if (b->n_inflight > before) {
			f = wl_container_of(b->inflight.prev, f, link);
			f->cv = cv;
			cv->refs++;
			cv->busy++;
		}
		return r;
	}
	r = x11_present_put(t->xw, (const uint8_t *)cv->px, cv->w * 4, cv->w, cv->h, d.x1, d.y1, dw, dh);
	track_fence(b, NULL);
	return r;
}

/* Returns bytes queued, 0 for nothing to do, -1 on failure, -2 to try again later. */
static int present_buffer(struct bridge *b, struct surface *s, struct buffer *bf)
{
	struct rect d = s->dmg;
	struct pool *p = bf->pool;
	struct xwin *xw = s->tl->xw;
	int dx, dy, dw, dh, r;

	if (b->opt.full_frame || !d.valid) {
		d.x1 = 0; d.y1 = 0; d.x2 = bf->width; d.y2 = bf->height;
	}
	if (d.x1 < 0) d.x1 = 0;
	if (d.y1 < 0) d.y1 = 0;
	if (d.x2 > bf->width) d.x2 = bf->width;
	if (d.y2 > bf->height) d.y2 = bf->height;
	dx = d.x1; dy = d.y1; dw = d.x2 - d.x1; dh = d.y2 - d.y1;
	if (dw <= 0 || dh <= 0)
		return 0;
	if (bf->dma)
		return present_dmabuf(b, s->tl, bf, d);
	s->tl->dma_canvas_ok = false;

	if (b->x.mode == PRESENT_SHM_FD && !p->seg_failed) {
		if (!p->seg) {
			p->seg = x11_shm_attach(&b->x, p->fd);
			if (!p->seg) {
				p->seg_failed = true;
				LOGW("X server refused a client's shm pool; using put-image for that pool");
			}
		}
		if (p->seg) {
			r = x11_present_shm(xw, p->seg, (uint32_t)bf->offset, bf->stride, bf->width, bf->height,
			                    dx, dy, dw, dh);
			if (r >= 0)
				return r;
			p->seg_failed = true;   /* odd stride etc.: copy path for this pool */
		}
	}
	if (!p->map) {
		p->map = mmap(NULL, p->size, PROT_READ, MAP_SHARED, p->fd, 0);
		if (p->map == MAP_FAILED) {
			p->map = NULL;
			LOGW("cannot map a client's shm pool: %s", strerror(errno));
			return -1;
		}
		p->map_size = p->size;
	}
	return x11_present_put(xw, (const uint8_t *)p->map + bf->offset, bf->stride, bf->width, bf->height,
	                       dx, dy, dw, dh);
}

static void present_surface(struct bridge *b, struct surface *s)
{
	struct buffer *bf = s->content;
	uint64_t t0;
	int r;

	if (!bf)
		return;
	t0 = now_ns();
	r = present_buffer(b, s, bf);
	if (r == -2) {
		b->st.stalls++;
		return;                     /* still dirty */
	}
	if (r < 0) {
		b->st.dropped++;
	} else {
		uint64_t dt = now_ns() - t0;

		b->st.presents++;
		b->st.bytes_presented += (uint64_t)r;
		b->st.present_ns_total += dt;
		if (dt > b->st.present_ns_max)
			b->st.present_ns_max = dt;
		/* shm-fd: X still reads the client's memory, so the buffer stays ours until the fence;
		 * put-image: the data is already in the socket buffer, nothing to wait for. */
		if (!bf->dma)               /* present_dmabuf tracks its own canvas */
			track_fence(b, b->x.mode == PRESENT_SHM_FD && bf->pool->seg ? bf : NULL);
	}
	s->content = NULL;
	s->dirty = false;
	s->dmg.valid = false;
	buffer_unref(bf);
}

/* A minimized window gets no frame callbacks: Android then stops drawing for it
 * instead of burning CPU for a window nobody sees. They resume as soon as it is shown again. */
static bool surface_throttled(const struct surface *s)
{
	const struct surface *r = s;

	while (r->parent)
		r = r->parent;
	return r->tl && r->tl->xw && r->tl->xw->minimized;
}

static void fire_frame_callbacks(struct bridge *b)
{
	struct surface *s;
	uint32_t ts = now_ms();

	wl_list_for_each(s, &b->surfaces, link) {
		struct frame_cb *cb, *tmp;

		if (surface_throttled(s))
			continue;
		wl_list_for_each_safe(cb, tmp, &s->frames, link) {
			wl_callback_send_done(cb->res, ts);
			b->st.frame_callbacks++;
			wl_resource_destroy(cb->res);   /* its destroy handler unlinks and frees cb */
		}
	}
}

static bool work_pending(struct bridge *b)
{
	struct surface *s;
	struct toplevel *t;

	wl_list_for_each(t, &b->toplevels, link)
		if (t->comp_dirty && !(t->xw && t->xw->minimized))
			return true;
	wl_list_for_each(s, &b->surfaces, link) {
		if (s->dirty)
			return true;
		if (!wl_list_empty(&s->frames) && !surface_throttled(s))
			return true;
	}
	return false;
}

static int inflight_limit(const struct bridge *b)
{
	return MAX_INFLIGHT + (b->x.nwindows > 1 ? MAX_INFLIGHT : 0);
}

static int tick_cb(int fd, uint32_t mask, void *data)
{
	struct bridge *b = data;
	uint64_t expirations;
	struct surface *s;

	(void)mask;
	if (read(fd, &expirations, sizeof(expirations)) < 0 && errno != EAGAIN)
		LOGD("timerfd read: %s", strerror(errno));
	b->tick_armed = false;

	process_fences(b);
	wl_list_for_each(s, &b->surfaces, link) {
		if (!s->dirty)
			continue;
		if (!s->tl || !s->tl->xw) {
			/* no window (yet, or any more): drop the frame; the frame callback still fires so that
			 * Android does not stall */
			buffer_unref(s->content);
			s->content = NULL;
			s->dirty = false;
			s->dmg.valid = false;
			continue;
		}
		if (b->n_inflight >= inflight_limit(b)) {
			b->st.stalls++;   /* X is behind: keep the newest frame for the next tick */
			continue;
		}
		present_surface(b, s);
	}
	{
		struct toplevel *t;

		wl_list_for_each(t, &b->toplevels, link)
			if (t->comp_dirty && !(t->xw && t->xw->minimized))
				render_toplevel(b, t);
	}
	flush_config(b);
	x11_flush(&b->x);
	fire_frame_callbacks(b);
	if (work_pending(b))
		arm_tick(b);
	return 0;
}

/* ======================================================================================== */
/* outputs and configure                                                                    */
/* ======================================================================================== */
/* What Android sees as its display: the window in desktop mode, the whole X screen in multi-window
 * mode (tasks are windows on that screen). */
static void output_size(const struct bridge *b, int *w, int *h)
{
	if (!is_multi(b) && b->desktop_win) {
		*w = b->desktop_win->width;
		*h = b->desktop_win->height;
	} else {
		*w = b->x.screen_w;
		*h = b->x.screen_h;
	}
}

static void output_send(struct bridge *b, struct wl_resource *o)
{
	int w, h;
	double dpi = b->x.dpi > 0 ? b->x.dpi : 96.0;
	int mm_w, mm_h;
	int32_t mhz = (int32_t)(b->x.refresh_hz * 1000.0 + 0.5);

	output_size(b, &w, &h);
	mm_w = (int)((double)w * 25.4 / dpi + 0.5);
	mm_h = (int)((double)h * 25.4 / dpi + 0.5);
	wl_output_send_geometry(o, 0, 0, mm_w, mm_h, WL_OUTPUT_SUBPIXEL_UNKNOWN, "AndroiX",
	                        is_multi(b) ? "X11 screen" : "X11 window", WL_OUTPUT_TRANSFORM_NORMAL);
	wl_output_send_mode(o, WL_OUTPUT_MODE_CURRENT | WL_OUTPUT_MODE_PREFERRED, w, h, mhz);
	if (wl_resource_get_version(o) >= WL_OUTPUT_SCALE_SINCE_VERSION)
		wl_output_send_scale(o, b->opt.scale);
	if (wl_resource_get_version(o) >= WL_OUTPUT_DONE_SINCE_VERSION)
		wl_output_send_done(o);
}

static void output_release(struct wl_client *c, struct wl_resource *res)
{
	(void)c;
	wl_resource_destroy(res);
}

static const struct wl_output_interface output_impl = { .release = output_release };

static void output_resource_destroy(struct wl_resource *res)
{
	wl_list_remove(wl_resource_get_link(res));
}

static void output_bind(struct wl_client *c, void *data, uint32_t version, uint32_t id)
{
	struct bridge *b = data;
	struct wl_resource *r = wl_resource_create(c, &wl_output_interface, (int)version, id);

	if (!r) {
		wl_client_post_no_memory(c);
		return;
	}
	wl_resource_set_implementation(r, &output_impl, b, output_resource_destroy);
	wl_list_insert(&b->outputs, wl_resource_get_link(r));
	output_send(b, r);
	bind_note(b, c, "wl_output", version);
}

/* The window a toplevel's size and state are taken from: its own, or (desktop mode, before it is
 * bound) the desktop window. NULL = multi-window mode before the window exists. */
static struct xwin *cfg_ref(struct bridge *b, struct toplevel *t)
{
	if (t->xw)
		return t->xw;
	return is_multi(b) ? NULL : b->desktop_win;
}

static uint32_t state_bits(const struct xwin *w)
{
	uint32_t m = 0;

	if (!w)
		return 0;
	if (w->fullscreen) m |= 1u << XDG_TOPLEVEL_STATE_FULLSCREEN;
	if (w->maximized) m |= 1u << XDG_TOPLEVEL_STATE_MAXIMIZED;
	if (w->focused) m |= 1u << XDG_TOPLEVEL_STATE_ACTIVATED;
	return m;
}

static void mark_cfg(struct bridge *b, struct toplevel *t)
{
	t->cfg_pending = true;
	b->cfg_dirty = true;
}

static void mark_all_cfg(struct bridge *b)
{
	struct toplevel *t;

	wl_list_for_each(t, &b->toplevels, link)
		t->cfg_pending = true;
	b->cfg_dirty = true;
}

static void send_configure(struct bridge *b, struct toplevel *t, bool force)
{
	struct xwin *ref = cfg_ref(b, t);
	int scale = b->opt.scale > 0 ? b->opt.scale : 1;
	/* 0x0 = "you choose" (xdg-shell): a multi-window toplevel decides its own first size */
	int w, h;
	uint32_t bits = state_bits(ref);
	struct wl_array states;
	uint32_t *st;
	int i;

	/* In multi-window mode every toplevel shares ONE Android display, and the hwcomposer resizes that
	 * display to whatever size any toplevel is configured with. Composed windows therefore always get
	 * 0x0 ("you choose"); resizing them scales the picture instead. */
	if (ref && is_composed(t)) {
		ref = NULL;
	}
	w = ref ? ref->width / scale : 0;
	h = ref ? ref->height / scale : 0;
	t->cfg_pending = false;
	if (ref) {
		if (w < 1) w = 1;
		if (h < 1) h = 1;
	}
	if (!force && t->configured && t->cfg_w == w && t->cfg_h == h && t->cfg_states == bits)
		return;
	if (!t->surface || !t->surface->xdg_res)
		return;
	wl_array_init(&states);
	for (i = 0; i < 32; i++) {
		if (!(bits & (1u << i)))
			continue;
		st = wl_array_add(&states, sizeof(*st));
		if (st)
			*st = (uint32_t)i;
	}
	xdg_toplevel_send_configure(t->res, w, h, &states);
	xdg_surface_send_configure(t->surface->xdg_res, ++b->serial);
	wl_array_release(&states);
	t->cfg_w = w; t->cfg_h = h; t->cfg_states = bits; t->configured = true;
}

static void flush_config(struct bridge *b)
{
	struct wl_resource *o;
	struct toplevel *t;

	if (!b->cfg_dirty)
		return;
	b->cfg_dirty = false;
	if (b->out_dirty) {
		b->out_dirty = false;
		wl_resource_for_each(o, &b->outputs)
			output_send(b, o);
	}
	wl_list_for_each(t, &b->toplevels, link)
		if (t->cfg_pending)
			send_configure(b, t, false);
}

/* ======================================================================================== */
/* wl_surface / wl_compositor                                                               */
/* ======================================================================================== */
static void frame_cb_destroy(struct wl_resource *res)
{
	struct frame_cb *cb = wl_resource_get_user_data(res);

	wl_list_remove(&cb->link);
	free(cb);
}

static void surface_destroy_req(struct wl_client *c, struct wl_resource *res)
{
	(void)c;
	wl_resource_destroy(res);
}

static void surface_attach(struct wl_client *c, struct wl_resource *res, struct wl_resource *bres, int32_t x, int32_t y)
{
	struct surface *s = wl_resource_get_user_data(res);
	struct buffer *nb = bres ? wl_resource_get_user_data(bres) : NULL;

	(void)c; (void)x; (void)y;
	if (s->pending.buffer)
		buffer_unref(s->pending.buffer);
	s->pending.buffer = nb;
	if (nb)
		nb->users++;
	s->pending.attached = true;
}

static void surface_damage(struct wl_client *c, struct wl_resource *res, int32_t x, int32_t y, int32_t w, int32_t h)
{
	struct surface *s = wl_resource_get_user_data(res);

	(void)c;
	rect_union(&s->pending.dmg_surf, x, y, sat_add(x, w), sat_add(y, h));
}

static void surface_damage_buffer(struct wl_client *c, struct wl_resource *res, int32_t x, int32_t y, int32_t w, int32_t h)
{
	struct surface *s = wl_resource_get_user_data(res);

	(void)c;
	rect_union(&s->pending.dmg_buf, x, y, sat_add(x, w), sat_add(y, h));
}

static void surface_frame(struct wl_client *c, struct wl_resource *res, uint32_t id)
{
	struct surface *s = wl_resource_get_user_data(res);
	struct frame_cb *cb = calloc(1, sizeof(*cb));

	if (!cb) {
		wl_client_post_no_memory(c);
		return;
	}
	cb->res = wl_resource_create(c, &wl_callback_interface, 1, id);
	if (!cb->res) {
		free(cb);
		wl_client_post_no_memory(c);
		return;
	}
	wl_resource_set_implementation(cb->res, NULL, cb, frame_cb_destroy);
	wl_list_insert(s->pending.frames.prev, &cb->link);
}

static void surface_set_region(struct wl_client *c, struct wl_resource *res, struct wl_resource *region)
{
	/* opaque/input regions are only hints; ignored (input goes to the toplevel surface, opaque is handled by the X server) */
	(void)c; (void)res; (void)region;
}

static void surface_set_transform(struct wl_client *c, struct wl_resource *res, int32_t t)
{
	struct surface *s = wl_resource_get_user_data(res);

	(void)c;
	s->pending.transform = t;
}

static void surface_set_scale(struct wl_client *c, struct wl_resource *res, int32_t scale)
{
	struct surface *s = wl_resource_get_user_data(res);

	(void)c;
	if (scale < 1) {
		wl_resource_post_error(res, WL_SURFACE_ERROR_INVALID_SCALE, "buffer scale must be >= 1");
		return;
	}
	s->pending.scale = scale;
}

/* ---- the window of a toplevel -------------------------------------------------------------- */
static void load_icon(struct toplevel *t)
{
	struct bridge *b = t->b;
	uint32_t *words = NULL;
	size_t n = 0;
	const char *err = NULL;

	if (!t->xw || !is_multi(b))
		return;
	if (b->opt.icon_dir && t->ident.pkg[0] && winmap_icon_load(b->opt.icon_dir, t->ident.pkg, &words, &n, &err) == 0) {
		x11_window_set_icon(t->xw, words, n);
		free(words);
		return;
	}
	if (err && strcmp(err, "no icon file") != 0)
		LOGD("no window icon for %s: %s", t->ident.pkg[0] ? t->ident.pkg : "(no package)", err);
	x11_window_set_icon(t->xw, NULL, 0);
}

static void display_title(const struct toplevel *t, char *out, size_t n)
{
	winmap_display_title(t->title, &t->ident, t->b->opt.title ? t->b->opt.title : "AndroiX", out, n);
}

/* Android changed the title / app id of a toplevel that already has its window. Desktop mode keeps
 * the fixed title and class of the desktop window. */
static void refresh_window_text(struct toplevel *t, bool ident_changed)
{
	char title[WIN_TITLE_MAX + 1];

	if (!t->xw || !is_multi(t->b))
		return;
	display_title(t, title, sizeof(title));
	x11_window_set_title(t->xw, title);
	if (ident_changed) {
		x11_window_set_ident(t->xw, &t->ident);
		load_icon(t);
	}
}

static void apply_hints(struct toplevel *t)
{
	int min_w = t->min_w > MULTI_FLOOR_W ? t->min_w : MULTI_FLOOR_W;
	int min_h = t->min_h > MULTI_FLOOR_H ? t->min_h : MULTI_FLOOR_H;

	if (t->xw && is_multi(t->b))
		x11_window_set_hints(t->xw, min_w, min_h, t->max_w, t->max_h);
}

/* Called when a toplevel commits its first buffer: gives it a window. */
static void map_toplevel(struct bridge *b, struct surface *s, int buf_w, int buf_h, int buf_scale)
{
	struct toplevel *t = s->tl;
	struct xwin_props p;
	char title[WIN_TITLE_MAX + 1];
	int w, h, min_w, min_h;

	if (!t || t->xw || t->ignored || t->user_closed)
		return;
	if (is_multi(b) && buf_w <= 1 && buf_h <= 1)
		return;                    /* hwcomposer's 1x1 calibration / background buffer */
	if (!is_multi(b)) {
		if (b->desktop_tl && b->desktop_tl != t) {
			t->ignored = true;
			if (!b->warned_multi) {
				b->warned_multi = true;
				LOGW("a second Android toplevel appeared in desktop mode; only the first is shown "
				     "('androix mode multi' gives every app its own window)");
			}
			return;
		}
		if (!b->desktop_win)
			return;
		b->desktop_tl = t;
		t->xw = b->desktop_win;
		t->xw->user = t;
		LOGI("Android toplevel mapped; showing it in the X11 window");
		if (!b->opt.no_show)
			x11_window_show(t->xw);
		mark_cfg(b, t);
		return;
	}

	min_w = t->min_w > MULTI_FLOOR_W ? t->min_w : MULTI_FLOOR_W;
	min_h = t->min_h > MULTI_FLOOR_H ? t->min_h : MULTI_FLOOR_H;
	winmap_initial_size(buf_w, buf_h, buf_scale, b->opt.scale, b->x.screen_w, b->x.screen_h, min_w, min_h, &w, &h);
	display_title(t, title, sizeof(title));
	memset(&p, 0, sizeof(p));
	p.title = title;
	p.ident = &t->ident;
	p.width = w;
	p.height = h;
	p.fullscreen = t->want_fullscreen;
	p.min_w = min_w;
	p.min_h = min_h;
	p.max_w = t->max_w;
	p.max_h = t->max_h;
	p.transient_for = t->parent ? t->parent->xw : NULL;
	t->xw = x11_window_create(&b->x, &p);
	if (!t->xw) {
		LOGE("cannot create an X11 window for an Android toplevel");
		t->ignored = true;
		return;
	}
	t->xw->user = t;
	load_icon(t);
	if (t->want_maximized)
		x11_window_set_maximized(t->xw, true);
	if (!b->hold_show)
		x11_window_show(t->xw);
	LOGI("Android toplevel '%s' (%s) -> X11 window 0x%x, %dx%d%s", t->title[0] ? t->title : "(untitled)",
	     t->ident.app_id[0] ? t->ident.app_id : "(no app id)", (unsigned)t->xw->win, t->xw->width, t->xw->height,
	     t->xw->has_icon ? ", with icon" : "");
	mark_cfg(b, t);
}

static void surface_commit(struct wl_client *c, struct wl_resource *res)
{
	struct surface *s = wl_resource_get_user_data(res);
	struct bridge *b = s->b;
	bool new_content = false;

	(void)c;
	if (s->parent || !wl_list_empty(&s->children)) {
		tree_commit(s);
		return;
	}
	if (s->pending.attached) {
		struct buffer *nb = s->pending.buffer;

		s->pending.buffer = NULL;      /* the pending reference becomes the content reference */
		s->pending.attached = false;
		if (s->content) {
			if (s->dirty)
				b->st.dropped++;
			buffer_unref(s->content);
		}
		s->content = nb;
		s->dirty = nb != NULL;
		if (nb) {
			struct rect d = { 0, 0, 0, 0, false };
			bool full = (s->pending.transform != 0) || (!s->pending.dmg_surf.valid && !s->pending.dmg_buf.valid) ||
			            nb->width != s->last_w || nb->height != s->last_h;
			int sc = s->pending.scale > 0 ? s->pending.scale : 1;

			if (s->pending.transform != 0 && !b->warned_transform) {
				b->warned_transform = true;
				LOGW("client uses wl_surface.set_buffer_transform(%d); the bridge does not rotate buffers",
				     s->pending.transform);
			}
			if (full) {
				rect_union(&d, 0, 0, nb->width, nb->height);
			} else {
				if (s->pending.dmg_surf.valid)
					rect_union(&d, s->pending.dmg_surf.x1 * sc, s->pending.dmg_surf.y1 * sc,
					           s->pending.dmg_surf.x2 * sc, s->pending.dmg_surf.y2 * sc);
				if (s->pending.dmg_buf.valid)
					rect_union(&d, s->pending.dmg_buf.x1, s->pending.dmg_buf.y1, s->pending.dmg_buf.x2,
					           s->pending.dmg_buf.y2);
			}
			if (d.valid)
				rect_union(&s->dmg, d.x1, d.y1, d.x2, d.y2);
			else
				rect_union(&s->dmg, 0, 0, nb->width, nb->height);
			s->last_w = nb->width;
			s->last_h = nb->height;
			nb->committed = true;
			b->st.commits++;
			note_frame(b, nb);
			new_content = true;
		}
	}
	memset(&s->pending.dmg_surf, 0, sizeof(s->pending.dmg_surf));
	memset(&s->pending.dmg_buf, 0, sizeof(s->pending.dmg_buf));

	/* frame callbacks of this commit fire at the next tick */
	if (!wl_list_empty(&s->pending.frames)) {
		wl_list_insert_list(s->frames.prev, &s->pending.frames);
		wl_list_init(&s->pending.frames);
	}

	/* xdg-shell: the initial commit (no buffer) is answered with the first configure */
	if (s->tl && !s->tl->configured && !new_content)
		send_configure(b, s->tl, true);
	if (new_content && s->content) {
		bool had = s->tl && s->tl->xw;

		map_toplevel(b, s, s->content->width, s->content->height, s->pending.scale > 0 ? s->pending.scale : 1);
		if (!had && s->tl && s->tl->xw)
			input_refresh(b->input);
		flush_config(b);           /* tell the toplevel its real size at once (the X events may come late) */
	}
	if (s->dirty || !wl_list_empty(&s->frames))
		arm_tick(b);
}

static const struct wl_surface_interface surface_impl = {
	.destroy = surface_destroy_req,
	.attach = surface_attach,
	.damage = surface_damage,
	.frame = surface_frame,
	.set_opaque_region = surface_set_region,
	.set_input_region = surface_set_region,
	.commit = surface_commit,
	.set_buffer_transform = surface_set_transform,
	.set_buffer_scale = surface_set_scale,
	.damage_buffer = surface_damage_buffer,
};


/* ======================================================================================== */
/* wl_subcompositor, wp_viewporter and compositing (multi-window mode only)                 */
/*                                                                                          */
/* Waydroid's hwcomposer turns multi-window mode OFF without wl_subcompositor. With it,     */
/* each Android task is one toplevel covering the whole Android display, and the task's     */
/* layers are subsurfaces placed where the task sits on that display. The X window shows    */
/* only the union of those layers.                                                          */
/* ======================================================================================== */
static void canvas_unref(struct canvas *cv)
{
	if (!cv || --cv->refs > 0)
		return;
	if (cv->seg)
		x11_shm_detach(&cv->b->x, cv->seg);
	if (cv->px)
		munmap(cv->px, cv->size);
	if (cv->fd >= 0)
		close(cv->fd);
	free(cv);
}

static struct canvas *canvas_new(struct bridge *b, int w, int h)
{
	struct canvas *cv = calloc(1, sizeof(*cv));

	if (!cv)
		return NULL;
	cv->b = b;
	cv->refs = 1;
	cv->w = w;
	cv->h = h;
	cv->size = (size_t)w * (size_t)h * 4;
	cv->fd = memfd_create("androix-window", MFD_CLOEXEC);
	if (cv->fd < 0 || ftruncate(cv->fd, (off_t)cv->size) != 0)
		goto fail;
	cv->px = mmap(NULL, cv->size, PROT_READ | PROT_WRITE, MAP_SHARED, cv->fd, 0);
	if (cv->px == MAP_FAILED) {
		cv->px = NULL;
		goto fail;
	}
	if (b->x.mode == PRESENT_SHM_FD)
		cv->seg = x11_shm_attach(&b->x, cv->fd);
	return cv;
fail:
	canvas_unref(cv);
	return NULL;
}

/* Size of a surface in its parent's coordinates. */
static void surface_size(const struct surface *s, int *w, int *h)
{
	if (s->vp.dw > 0 && s->vp.dh > 0) {
		*w = s->vp.dw;
		*h = s->vp.dh;
	} else if (s->vp.sw > 0 && s->vp.sh > 0) {
		*w = (int)s->vp.sw;
		*h = (int)s->vp.sh;
	} else {
		*w = s->px_w / s->px_scale;
		*h = s->px_h / s->px_scale;
	}
}

static struct crect surface_rect(const struct surface *s)
{
	struct crect r = { 0, 0, 0, 0 };
	const struct surface *p;

	if (!s->px || !s->parent)
		return r;
	for (p = s; p->parent; p = p->parent) {
		r.x += p->x;
		r.y += p->y;
	}
	surface_size(s, &r.w, &r.h);
	return r;
}

static void tree_damage(struct surface *s, struct crect r)
{
	struct surface *root = root_of(s);

	if (!root->tl || r.w <= 0 || r.h <= 0)
		return;
	crect_union(&root->tl->cdmg, r);
	root->tl->comp_dirty = true;
}

/* Copies the damaged part of a buffer. pread, not mmap: a client that truncates its pool gets a
 * short read instead of crashing the bridge with SIGBUS. */
static bool copy_buffer(struct surface *s, struct buffer *bf, struct rect d)
{
	int y;

	if (!s->px || s->px_w != bf->width || s->px_h != bf->height) {
		uint32_t *n = calloc((size_t)bf->width * (size_t)bf->height, 4);

		if (!n)
			return false;
		free(s->px);
		s->px = n;
		s->px_w = bf->width;
		s->px_h = bf->height;
		d = (struct rect){ 0, 0, bf->width, bf->height, true };
	}
	s->px_alpha = bf->alpha;
	if (!d.valid)
		d = (struct rect){ 0, 0, bf->width, bf->height, true };
	if (d.x1 < 0) d.x1 = 0;
	if (d.y1 < 0) d.y1 = 0;
	if (d.x2 > bf->width) d.x2 = bf->width;
	if (d.y2 > bf->height) d.y2 = bf->height;
	if (bf->dma)
		return d.x2 <= d.x1 || d.y2 <= d.y1 ||
		       dma_read_timed(s->b, bf->dma, s->px, (size_t)s->px_w, d.x1, d.y1, d.x2 - d.x1, d.y2 - d.y1);
	for (y = d.y1; y < d.y2; y++) {
		size_t len = (size_t)(d.x2 - d.x1) * 4;
		off_t at = (off_t)bf->offset + (off_t)y * bf->stride + (off_t)d.x1 * 4;

		if (d.x2 <= d.x1 ||
		    pread(bf->pool->fd, s->px + (size_t)y * (size_t)s->px_w + d.x1, len, at) != (ssize_t)len)
			return false;
	}
	return true;
}

static void drop_cached_buffer(struct surface *s)
{
	if (s->cached.buffer)
		buffer_unref(s->cached.buffer);
	s->cached.buffer = NULL;
	s->cached.attached = false;
}

/* Makes the cached state of s current, then that of its synchronised children. */
static void tree_apply(struct surface *s)
{
	struct crect before = surface_rect(s), after;
	struct surface *k;
	bool content = false;

	if (s->cached.has) {
		s->cached.has = false;
		if (s->cached.scale > 0)
			s->px_scale = s->cached.scale;
		s->vp = s->vp_pend;
		if (s->cached.attached) {
			struct buffer *bf = s->cached.buffer;

			if (!bf) {
				free(s->px);
				s->px = NULL;
				s->px_w = s->px_h = 0;
			} else if (s->parent && !copy_buffer(s, bf, s->cached.dmg)) {
				s->b->st.dropped++;
			}
			if (bf) {
				bf->committed = true;
				s->b->st.commits++;
				note_frame(s->b, bf);
			}
			drop_cached_buffer(s);      /* releases the buffer: we keep our own copy */
			content = true;
		}
		memset(&s->cached.dmg, 0, sizeof(s->cached.dmg));
	}
	after = surface_rect(s);
	if (content || memcmp(&before, &after, sizeof(before)) != 0) {
		tree_damage(s, before);
		tree_damage(s, after);
	}
	wl_list_for_each(k, &s->children, child_link) {
		struct crect was = surface_rect(k), now;

		k->x = k->pend_x;
		k->y = k->pend_y;
		now = surface_rect(k);
		if (memcmp(&was, &now, sizeof(was)) != 0) {
			tree_damage(k, was);
			tree_damage(k, now);
		}
		if (k->sync && k->cached.has)
			tree_apply(k);
	}
}

static void tree_commit(struct surface *s)
{
	struct surface *root = root_of(s), *p;
	bool sync = false;

	/* pending -> cached */
	if (s->pending.attached) {
		drop_cached_buffer(s);
		s->cached.buffer = s->pending.buffer;
		s->cached.attached = true;
		s->pending.buffer = NULL;
		s->pending.attached = false;
	}
	if (s->pending.dmg_surf.valid) {
		int sc = s->pending.scale > 0 ? s->pending.scale : 1;

		/* with a viewport, surface coordinates do not map 1:1 to the buffer: copy everything */
		if (s->vp_pend.dw > 0 || s->vp_pend.sw > 0)
			rect_union(&s->cached.dmg, 0, 0, 16384, 16384);
		else
			rect_union(&s->cached.dmg, s->pending.dmg_surf.x1 * sc, s->pending.dmg_surf.y1 * sc,
			           s->pending.dmg_surf.x2 > 16384 / sc ? 16384 : s->pending.dmg_surf.x2 * sc,
			           s->pending.dmg_surf.y2 > 16384 / sc ? 16384 : s->pending.dmg_surf.y2 * sc);
	}
	if (s->pending.dmg_buf.valid)
		rect_union(&s->cached.dmg, s->pending.dmg_buf.x1, s->pending.dmg_buf.y1, s->pending.dmg_buf.x2,
		           s->pending.dmg_buf.y2);
	s->cached.scale = s->pending.scale;
	s->cached.has = true;
	memset(&s->pending.dmg_surf, 0, sizeof(s->pending.dmg_surf));
	memset(&s->pending.dmg_buf, 0, sizeof(s->pending.dmg_buf));
	if (!wl_list_empty(&s->pending.frames)) {
		wl_list_insert_list(s->frames.prev, &s->pending.frames);
		wl_list_init(&s->pending.frames);
	}
	if (s->tl && !s->tl->configured)
		send_configure(s->b, s->tl, true);
	for (p = s; p->parent; p = p->parent)
		sync = sync || p->sync;
	if (!sync)
		tree_apply(s);
	if ((root->tl && root->tl->comp_dirty) || !wl_list_empty(&s->frames))
		arm_tick(s->b);
}

/* Union of all mapped layers below s. */
static void tree_bounds(const struct surface *s, struct crect *acc)
{
	const struct surface *k;

	wl_list_for_each(k, &s->children, child_link) {
		crect_union(acc, surface_rect(k));
		tree_bounds(k, acc);
	}
}

static void tree_draw(const struct surface *s, uint32_t *dst, struct crect geo, struct crect clip)
{
	const struct surface *k;

	wl_list_for_each(k, &s->children, child_link) {
		struct crect at = surface_rect(k);

		if (at.w > 0) {
			double sx = 0, sy = 0, sw = k->px_w, sh = k->px_h;

			if (k->vp.sw > 0 && k->vp.sh > 0) {
				sx = k->vp.sx * k->px_scale;
				sy = k->vp.sy * k->px_scale;
				sw = k->vp.sw * k->px_scale;
				sh = k->vp.sh * k->px_scale;
			}
			at.x -= geo.x;
			at.y -= geo.y;
			compose_layer(dst, geo.w, geo.h, clip, k->px, k->px_w, k->px_h, sx, sy, sw, sh, at, k->px_alpha);
		}
		tree_draw(k, dst, geo, clip);
	}
}

static void want_size(struct toplevel *t, int w, int h)
{
	t->req_w[t->req_i] = w;
	t->req_h[t->req_i] = h;
	t->req_i = (t->req_i + 1) % 4;
	x11_window_resize(t->xw, w, h);
}

static bool map_composed(struct bridge *b, struct toplevel *t, struct crect g)
{
	struct xwin_props p;
	char title[WIN_TITLE_MAX + 1];
	int w, h, i;

	if (t->ignored || t->user_closed)
		return false;
	t->zoom = 1.0;
	if (g.w > b->x.screen_w * 9 / 10)
		t->zoom = b->x.screen_w * 0.9 / g.w;
	if (g.h * t->zoom > b->x.screen_h * 9 / 10)
		t->zoom = b->x.screen_h * 0.9 / g.h;
	w = (int)(g.w * t->zoom + 0.5);
	h = (int)(g.h * t->zoom + 0.5);
	if (w < MULTI_FLOOR_W) w = MULTI_FLOOR_W;
	if (h < MULTI_FLOOR_H) h = MULTI_FLOOR_H;
	display_title(t, title, sizeof(title));
	memset(&p, 0, sizeof(p));
	p.title = title;
	p.ident = &t->ident;
	p.width = w;
	p.height = h;
	p.fullscreen = t->want_fullscreen;
	p.min_w = MULTI_FLOOR_W;
	p.min_h = MULTI_FLOOR_H;
	t->xw = x11_window_create(&b->x, &p);
	if (!t->xw) {
		LOGE("cannot create an X11 window for an Android task");
		t->ignored = true;
		return false;
	}
	t->xw->user = t;
	for (i = 0; i < 4; i++) {
		t->req_w[i] = w;
		t->req_h[i] = h;
	}
	load_icon(t);
	if (!b->hold_show)
		x11_window_show(t->xw);
	LOGI("Android task '%s' (%s) -> X11 window 0x%x, %dx%d", t->title[0] ? t->title : "(untitled)",
	     t->ident.app_id[0] ? t->ident.app_id : "(no app id)", (unsigned)t->xw->win, w, h);
	mark_cfg(b, t);
	input_refresh(b->input);
	return true;
}

static void render_toplevel(struct bridge *b, struct toplevel *t)
{
	struct crect g = { 0, 0, 0, 0 }, all, clip, fit, dmg;
	struct canvas *cv;
	uint64_t t0 = now_ns();
	bool full = t->comp_full;
	int r;

	t->dma_canvas_ok = false;      /* composing reuses t->out */

	if (!t->surface) {
		t->comp_dirty = false;
		return;
	}
	tree_bounds(t->surface, &g);
	if (g.w <= 0 || g.h <= 0 || g.w > 16384 || g.h > 16384) {
		t->comp_dirty = false;      /* nothing to show: the window keeps its last picture */
		return;
	}
	if (t->xw && t->out && t->out->busy > 0) {
		b->st.stalls++;             /* X is still reading the last frame: try at the next tick */
		return;
	}
	if (memcmp(&g, &t->geo, sizeof(g)) != 0 || !t->flat) {
		struct crect old = t->geo;

		if (g.w != old.w || g.h != old.h || !t->flat) {
			uint32_t *n = calloc((size_t)g.w * (size_t)g.h, 4);

			if (!n)
				return;
			free(t->flat);
			t->flat = n;
			if (t->xw && !t->xw->maximized && !t->xw->fullscreen) {
				int w = (int)(g.w * t->zoom + 0.5), h = (int)(g.h * t->zoom + 0.5);

				want_size(t, w < MULTI_FLOOR_W ? MULTI_FLOOR_W : w, h < MULTI_FLOOR_H ? MULTI_FLOOR_H : h);
			}
		}
		/* the task was moved inside Android (its caption bar): the X window follows */
		if (t->xw && old.w > 0 && g.w == old.w && g.h == old.h && !t->xw->maximized && !t->xw->fullscreen)
			x11_window_move_by(t->xw, (int)((g.x - old.x) * t->zoom), (int)((g.y - old.y) * t->zoom));
		t->geo = g;
		full = true;
	}
	if (!t->xw && !map_composed(b, t, g)) {
		t->comp_dirty = false;
		return;
	}
	all = (struct crect){ 0, 0, g.w, g.h };
	dmg = t->cdmg;
	dmg.x -= g.x;
	dmg.y -= g.y;
	if (full || b->opt.full_frame)
		clip = all;
	else if (dmg.w <= 0 || !crect_intersect(dmg, all, &clip))
		goto done;
	{
		int y;

		for (y = clip.y; y < clip.y + clip.h; y++) {
			uint32_t *row = t->flat + (size_t)y * (size_t)g.w + clip.x;
			int x;

			for (x = 0; x < clip.w; x++)
				row[x] = 0xff000000u;
		}
	}
	tree_draw(t->surface, t->flat, g, clip);

	cv = t->out;
	if (!cv || cv->w != t->xw->width || cv->h != t->xw->height) {
		canvas_unref(cv);
		cv = t->out = canvas_new(b, t->xw->width, t->xw->height);
		if (!cv)
			return;
		clip = all;
		full = true;
	}
	fit = compose_fit(g.w, g.h, cv->w, cv->h);
	if (full) {
		dmg = (struct crect){ 0, 0, cv->w, cv->h };
	} else {
		/* damage in window pixels, one pixel wider for the bilinear filter */
		dmg.x = fit.x + (int)((int64_t)clip.x * fit.w / g.w) - 2;
		dmg.y = fit.y + (int)((int64_t)clip.y * fit.h / g.h) - 2;
		dmg.w = (int)((int64_t)clip.w * fit.w / g.w) + 5;
		dmg.h = (int)((int64_t)clip.h * fit.h / g.h) + 5;
		if (!crect_intersect(dmg, (struct crect){ 0, 0, cv->w, cv->h }, &dmg))
			goto done;
	}
	compose_scale(cv->px, cv->w, cv->h, dmg, t->flat, g.w, g.h, fit);
	r = -1;
	if (cv->seg)
		r = x11_present_shm(t->xw, cv->seg, 0, cv->w * 4, cv->w, cv->h, dmg.x, dmg.y, dmg.w, dmg.h);
	if (r >= 0) {
		struct inflight *f;

		track_fence(b, NULL);
		f = wl_container_of(b->inflight.prev, f, link);
		if (!wl_list_empty(&b->inflight) && !f->cv) {
			f->cv = cv;
			cv->refs++;
			cv->busy++;
		}
	} else {
		r = x11_present_put(t->xw, (const uint8_t *)cv->px, cv->w * 4, cv->w, cv->h, dmg.x, dmg.y, dmg.w, dmg.h);
		track_fence(b, NULL);
	}
	if (r >= 0) {
		uint64_t dt = now_ns() - t0;

		b->st.presents++;
		b->st.bytes_presented += (uint64_t)r;
		b->st.present_ns_total += dt;
		if (dt > b->st.present_ns_max)
			b->st.present_ns_max = dt;
	}
done:
	t->comp_dirty = false;
	t->comp_full = false;
	memset(&t->cdmg, 0, sizeof(t->cdmg));
}

/* ---- wl_subsurface ---------------------------------------------------------------------- */
static void sub_unlink(struct surface *s)
{
	struct crect r;

	if (!s->parent)
		return;
	r = surface_rect(s);
	tree_damage(s, r);
	wl_list_remove(&s->child_link);
	wl_list_init(&s->child_link);
	s->parent = NULL;
	drop_cached_buffer(s);
	s->cached.has = false;
	arm_tick(s->b);
}

static void surface_leave_tree(struct surface *s)
{
	struct surface *k, *tmp;

	sub_unlink(s);
	wl_list_for_each_safe(k, tmp, &s->children, child_link)
		sub_unlink(k);
	if (s->sub_res)
		wl_resource_set_user_data(s->sub_res, NULL);
	if (s->vp_res)
		wl_resource_set_user_data(s->vp_res, NULL);
	drop_cached_buffer(s);
	free(s->px);
	s->px = NULL;
}

static void res_destroy(struct wl_client *c, struct wl_resource *r)
{
	(void)c;
	wl_resource_destroy(r);
}

static void sub_set_position(struct wl_client *c, struct wl_resource *r, int32_t x, int32_t y)
{
	struct surface *s = wl_resource_get_user_data(r);

	(void)c;
	if (s) {
		s->pend_x = sat_add(x, 0);
		s->pend_y = sat_add(y, 0);
	}
}

static void sub_place(struct wl_resource *r, struct wl_resource *sibling, bool above)
{
	struct surface *s = wl_resource_get_user_data(r);
	struct surface *o = wl_resource_get_user_data(sibling);

	if (!s || !o || !s->parent || o == s)
		return;
	if (o != s->parent && o->parent != s->parent) {
		wl_resource_post_error(r, WL_SUBSURFACE_ERROR_BAD_SURFACE, "not a sibling or the parent");
		return;
	}
	wl_list_remove(&s->child_link);
	if (o == s->parent)          /* layers below the parent are not used by the image */
		wl_list_insert(&s->parent->children, &s->child_link);
	else
		wl_list_insert(above ? &o->child_link : o->child_link.prev, &s->child_link);
	tree_damage(s, surface_rect(s));
}

static void sub_place_above(struct wl_client *c, struct wl_resource *r, struct wl_resource *sib)
{ (void)c; sub_place(r, sib, true); }
static void sub_place_below(struct wl_client *c, struct wl_resource *r, struct wl_resource *sib)
{ (void)c; sub_place(r, sib, false); }

static void sub_set_sync(struct wl_client *c, struct wl_resource *r)
{
	struct surface *s = wl_resource_get_user_data(r);

	(void)c;
	if (s)
		s->sync = true;
}

static void sub_set_desync(struct wl_client *c, struct wl_resource *r)
{
	struct surface *s = wl_resource_get_user_data(r);

	(void)c;
	if (!s)
		return;
	s->sync = false;
	if (s->cached.has)
		tree_apply(s);
}

static const struct wl_subsurface_interface sub_impl = {
	.destroy = res_destroy,
	.set_position = sub_set_position,
	.place_above = sub_place_above,
	.place_below = sub_place_below,
	.set_sync = sub_set_sync,
	.set_desync = sub_set_desync,
};

static void sub_gone(struct wl_resource *r)
{
	struct surface *s = wl_resource_get_user_data(r);

	if (s) {
		sub_unlink(s);
		s->sub_res = NULL;
	}
}

static void subcomp_get(struct wl_client *c, struct wl_resource *res, uint32_t id, struct wl_resource *sres,
                        struct wl_resource *pres)
{
	struct surface *s = wl_resource_get_user_data(sres), *p = wl_resource_get_user_data(pres), *a;
	struct wl_resource *r;

	for (a = p; a; a = a->parent)
		if (a == s)
			break;
	if (a || s->sub_res || s->tl || s->xdg_res) {
		wl_resource_post_error(res, WL_SUBCOMPOSITOR_ERROR_BAD_SURFACE, "surface cannot become a subsurface");
		return;
	}
	r = wl_resource_create(c, &wl_subsurface_interface, 1, id);
	if (!r) {
		wl_client_post_no_memory(c);
		return;
	}
	/* the parent is composed from now on: a background buffer it was about to show is not wanted */
	if (p->content) {
		buffer_unref(p->content);
		p->content = NULL;
		p->dirty = false;
		p->dmg.valid = false;
	}
	s->parent = p;
	s->sub_res = r;
	s->sync = true;
	s->x = s->y = s->pend_x = s->pend_y = 0;
	wl_list_insert(p->children.prev, &s->child_link);
	wl_resource_set_implementation(r, &sub_impl, s, sub_gone);
}

static const struct wl_subcompositor_interface subcomp_impl = { .destroy = res_destroy, .get_subsurface = subcomp_get };

static void subcomp_bind(struct wl_client *c, void *data, uint32_t version, uint32_t id)
{
	struct wl_resource *r = wl_resource_create(c, &wl_subcompositor_interface, (int)version, id);

	if (!r) {
		wl_client_post_no_memory(c);
		return;
	}
	wl_resource_set_implementation(r, &subcomp_impl, data, NULL);
	bind_note(data, c, "wl_subcompositor", version);
}

/* ---- wp_viewporter ---------------------------------------------------------------------- */
static void vp_set_source(struct wl_client *c, struct wl_resource *r, wl_fixed_t x, wl_fixed_t y, wl_fixed_t w,
                          wl_fixed_t h)
{
	struct surface *s = wl_resource_get_user_data(r);

	(void)c;
	if (!s)
		return;
	s->vp_pend.sx = wl_fixed_to_double(x);
	s->vp_pend.sy = wl_fixed_to_double(y);
	s->vp_pend.sw = wl_fixed_to_double(w);      /* -1: unset */
	s->vp_pend.sh = wl_fixed_to_double(h);
}

static void vp_set_destination(struct wl_client *c, struct wl_resource *r, int32_t w, int32_t h)
{
	struct surface *s = wl_resource_get_user_data(r);

	(void)c;
	if (!s)
		return;
	s->vp_pend.dw = w > 16384 ? 16384 : w;
	s->vp_pend.dh = h > 16384 ? 16384 : h;
}

static const struct wp_viewport_interface vp_impl = {
	.destroy = res_destroy, .set_source = vp_set_source, .set_destination = vp_set_destination };

static void vp_gone(struct wl_resource *r)
{
	struct surface *s = wl_resource_get_user_data(r);

	if (s) {
		memset(&s->vp_pend, 0, sizeof(s->vp_pend));
		s->vp_res = NULL;
	}
}

static void vper_get(struct wl_client *c, struct wl_resource *res, uint32_t id, struct wl_resource *sres)
{
	struct surface *s = wl_resource_get_user_data(sres);
	struct wl_resource *r;

	if (s->vp_res) {
		wl_resource_post_error(res, WP_VIEWPORTER_ERROR_VIEWPORT_EXISTS, "surface already has a viewport");
		return;
	}
	r = wl_resource_create(c, &wp_viewport_interface, 1, id);
	if (!r) {
		wl_client_post_no_memory(c);
		return;
	}
	s->vp_res = r;
	wl_resource_set_implementation(r, &vp_impl, s, vp_gone);
}

static const struct wp_viewporter_interface vper_impl = { .destroy = res_destroy, .get_viewport = vper_get };

static void vper_bind(struct wl_client *c, void *data, uint32_t version, uint32_t id)
{
	struct wl_resource *r = wl_resource_create(c, &wp_viewporter_interface, (int)version, id);

	if (!r) {
		wl_client_post_no_memory(c);
		return;
	}
	wl_resource_set_implementation(r, &vper_impl, data, NULL);
	bind_note(data, c, "wp_viewporter", version);
}

static void surface_resource_destroy(struct wl_resource *res)
{
	struct surface *s = wl_resource_get_user_data(res);
	struct bridge *b = s->b;
	struct frame_cb *cb, *tmp;

	input_surface_gone(b->input, res);
	surface_leave_tree(s);
	wl_list_for_each_safe(cb, tmp, &s->frames, link)
		wl_resource_destroy(cb->res);
	wl_list_for_each_safe(cb, tmp, &s->pending.frames, link)
		wl_resource_destroy(cb->res);
	if (s->pending.buffer)
		buffer_unref(s->pending.buffer);
	if (s->content)
		buffer_unref(s->content);
	if (s->tl) {
		toplevel_unmap(s->tl);
		s->tl->surface = NULL;
		b->st.toplevels--;
	}
	if (s->xdg_res)   /* the xdg_surface may outlive its wl_surface while a client is torn down */
		wl_resource_set_user_data(s->xdg_res, NULL);
	wl_list_remove(&s->link);
	free(s);
}

static void region_noop1(struct wl_client *c, struct wl_resource *r, int32_t x, int32_t y, int32_t w, int32_t h)
{
	(void)c; (void)r; (void)x; (void)y; (void)w; (void)h;
}

static void region_destroy_req(struct wl_client *c, struct wl_resource *r)
{
	(void)c;
	wl_resource_destroy(r);
}

static const struct wl_region_interface region_impl = {
	.destroy = region_destroy_req, .add = region_noop1, .subtract = region_noop1,
};

static void compositor_create_surface(struct wl_client *c, struct wl_resource *res, uint32_t id)
{
	struct bridge *b = wl_resource_get_user_data(res);
	struct surface *s = calloc(1, sizeof(*s));

	if (!s) {
		wl_client_post_no_memory(c);
		return;
	}
	s->b = b;
	wl_list_init(&s->frames);
	wl_list_init(&s->pending.frames);
	s->pending.scale = 1;
	s->px_scale = 1;
	s->sync = true;
	wl_list_init(&s->children);
	wl_list_init(&s->child_link);
	s->res = wl_resource_create(c, &wl_surface_interface, wl_resource_get_version(res), id);
	if (!s->res) {
		free(s);
		wl_client_post_no_memory(c);
		return;
	}
	wl_resource_set_implementation(s->res, &surface_impl, s, surface_resource_destroy);
	wl_list_insert(&b->surfaces, &s->link);
}

static void compositor_create_region(struct wl_client *c, struct wl_resource *res, uint32_t id)
{
	struct wl_resource *r = wl_resource_create(c, &wl_region_interface, wl_resource_get_version(res), id);

	if (!r) {
		wl_client_post_no_memory(c);
		return;
	}
	wl_resource_set_implementation(r, &region_impl, NULL, NULL);
}

static const struct wl_compositor_interface compositor_impl = {
	.create_surface = compositor_create_surface,
	.create_region = compositor_create_region,
};

static void compositor_bind(struct wl_client *c, void *data, uint32_t version, uint32_t id)
{
	struct wl_resource *r = wl_resource_create(c, &wl_compositor_interface, (int)version, id);

	if (!r) {
		wl_client_post_no_memory(c);
		return;
	}
	wl_resource_set_implementation(r, &compositor_impl, data, NULL);
	bind_note(data, c, "wl_compositor", version);
}

/* ======================================================================================== */
/* xdg-shell (toplevels only)                                                               */
/* ======================================================================================== */
static void toplevel_destroy_req(struct wl_client *c, struct wl_resource *res)
{
	(void)c;
	wl_resource_destroy(res);
}

static void tl_noop_menu(struct wl_client *c, struct wl_resource *r, struct wl_resource *seat, uint32_t serial,
                         int32_t x, int32_t y)
{ (void)c; (void)r; (void)seat; (void)serial; (void)x; (void)y; }
static void tl_noop_move(struct wl_client *c, struct wl_resource *r, struct wl_resource *seat, uint32_t serial)
{ (void)c; (void)r; (void)seat; (void)serial; }
static void tl_noop_resize(struct wl_client *c, struct wl_resource *r, struct wl_resource *seat, uint32_t serial,
                           uint32_t edges)
{ (void)c; (void)r; (void)seat; (void)serial; (void)edges; }

static void tl_set_parent(struct wl_client *c, struct wl_resource *r, struct wl_resource *pres)
{
	struct toplevel *t = wl_resource_get_user_data(r);
	struct toplevel *p = pres ? wl_resource_get_user_data(pres) : NULL;

	(void)c;
	t->parent = (p && p != t) ? p : NULL;
	if (t->xw && is_multi(t->b))
		x11_window_set_transient(t->xw, t->parent ? t->parent->xw : NULL);
}

static void tl_set_title(struct wl_client *c, struct wl_resource *r, const char *title)
{
	struct toplevel *t = wl_resource_get_user_data(r);

	(void)c;
	winmap_clean_title(title, t->title, sizeof(t->title));
	refresh_window_text(t, false);
}

static void tl_set_app_id(struct wl_client *c, struct wl_resource *r, const char *app_id)
{
	struct toplevel *t = wl_resource_get_user_data(r);

	(void)c;
	winmap_identify(app_id, &t->ident);
	refresh_window_text(t, true);
}

static int clamp_hint(int32_t v)
{
	return v > 0 ? (v > 16384 ? 16384 : (int)v) : 0;
}

static void tl_set_min_size(struct wl_client *c, struct wl_resource *r, int32_t w, int32_t h)
{
	struct toplevel *t = wl_resource_get_user_data(r);

	(void)c;
	t->min_w = clamp_hint(w);
	t->min_h = clamp_hint(h);
	apply_hints(t);
}

static void tl_set_max_size(struct wl_client *c, struct wl_resource *r, int32_t w, int32_t h)
{
	struct toplevel *t = wl_resource_get_user_data(r);

	(void)c;
	t->max_w = clamp_hint(w);
	t->max_h = clamp_hint(h);
	apply_hints(t);
}

static void tl_set_maximized(struct wl_client *c, struct wl_resource *r)
{
	struct toplevel *t = wl_resource_get_user_data(r);

	(void)c;
	t->want_maximized = true;
	if (t->xw && !is_composed(t))
		x11_window_set_maximized(t->xw, true);
}

static void tl_unset_maximized(struct wl_client *c, struct wl_resource *r)
{
	struct toplevel *t = wl_resource_get_user_data(r);

	(void)c;
	t->want_maximized = false;
	if (t->xw && !is_composed(t))
		x11_window_set_maximized(t->xw, false);
}

static void tl_set_fullscreen(struct wl_client *c, struct wl_resource *r, struct wl_resource *out)
{
	struct toplevel *t = wl_resource_get_user_data(r);

	(void)c; (void)out;
	t->want_fullscreen = true;
	if (t->xw)
		x11_window_set_fullscreen(t->xw, true);
}

static void tl_unset_fullscreen(struct wl_client *c, struct wl_resource *r)
{
	struct toplevel *t = wl_resource_get_user_data(r);

	(void)c;
	t->want_fullscreen = false;
	if (t->xw)
		x11_window_set_fullscreen(t->xw, false);
}

static void tl_set_minimized(struct wl_client *c, struct wl_resource *r)
{
	struct toplevel *t = wl_resource_get_user_data(r);

	(void)c;
	if (t->xw)
		x11_window_minimize(t->xw);
}

static const struct xdg_toplevel_interface toplevel_impl = {
	.destroy = toplevel_destroy_req,
	.set_parent = tl_set_parent,
	.set_title = tl_set_title,
	.set_app_id = tl_set_app_id,
	.show_window_menu = tl_noop_menu,
	.move = tl_noop_move,             /* the image's hwcomposer never asks */
	.resize = tl_noop_resize,
	.set_max_size = tl_set_max_size,
	.set_min_size = tl_set_min_size,
	.set_maximized = tl_set_maximized,
	.unset_maximized = tl_unset_maximized,
	.set_fullscreen = tl_set_fullscreen,
	.unset_fullscreen = tl_unset_fullscreen,
	.set_minimized = tl_set_minimized,
};

/* The window goes with the toplevel (multi-window mode). The desktop window stays and keeps the
 * last frame, as in Phase 4. Safe to call twice. */
static void toplevel_unmap(struct toplevel *t)
{
	struct bridge *b = t->b;

	if (!t->xw)
		return;
	if (t->xw == b->desktop_win) {
		b->desktop_win->user = NULL;
		if (b->desktop_tl == t)
			b->desktop_tl = NULL;
		LOGI("the Android toplevel went away; the window keeps its last frame");
	} else {
		LOGI("Android toplevel '%s' closed: destroying X11 window 0x%x", t->title[0] ? t->title : "(untitled)",
		     (unsigned)t->xw->win);
		input_window_gone(b->input, t->xw);
		x11_window_destroy(t->xw);
	}
	t->xw = NULL;
	input_refresh(b->input);
}

static void toplevel_resource_destroy(struct wl_resource *res)
{
	struct toplevel *t = wl_resource_get_user_data(res);
	struct bridge *b = t->b;
	struct toplevel *o;

	toplevel_unmap(t);
	free(t->flat);
	canvas_unref(t->out);
	if (t->surface) {
		t->surface->tl = NULL;
		b->st.toplevels--;
	}
	wl_list_for_each(o, &b->toplevels, link)
		if (o->parent == t)
			o->parent = NULL;
	wl_list_remove(&t->link);
	free(t);
}

static void xdg_surface_destroy_req(struct wl_client *c, struct wl_resource *res)
{
	(void)c;
	wl_resource_destroy(res);
}

static void xdg_surface_get_toplevel(struct wl_client *c, struct wl_resource *res, uint32_t id)
{
	struct surface *s = wl_resource_get_user_data(res);
	struct toplevel *t;

	if (!s) {
		wl_resource_post_error(res, XDG_SURFACE_ERROR_DEFUNCT_ROLE_OBJECT, "the wl_surface was destroyed");
		return;
	}
	if (s->tl) {
		wl_resource_post_error(res, XDG_SURFACE_ERROR_ALREADY_CONSTRUCTED, "surface already has a role");
		return;
	}
	t = calloc(1, sizeof(*t));
	if (!t) {
		wl_client_post_no_memory(c);
		return;
	}
	t->res = wl_resource_create(c, &xdg_toplevel_interface, wl_resource_get_version(res), id);
	if (!t->res) {
		free(t);
		wl_client_post_no_memory(c);
		return;
	}
	t->b = s->b;
	t->surface = s;
	winmap_identify(NULL, &t->ident);
	wl_list_insert(&s->b->toplevels, &t->link);
	s->tl = t;
	s->b->st.toplevels++;
	wl_resource_set_implementation(t->res, &toplevel_impl, t, toplevel_resource_destroy);
	if (wl_resource_get_version(t->res) >= XDG_TOPLEVEL_WM_CAPABILITIES_SINCE_VERSION) {
		struct wl_array caps;
		uint32_t *v;

		wl_array_init(&caps);
		v = wl_array_add(&caps, sizeof(*v)); if (v) *v = XDG_TOPLEVEL_WM_CAPABILITIES_FULLSCREEN;
		v = wl_array_add(&caps, sizeof(*v)); if (v) *v = XDG_TOPLEVEL_WM_CAPABILITIES_MAXIMIZE;
		v = wl_array_add(&caps, sizeof(*v)); if (v) *v = XDG_TOPLEVEL_WM_CAPABILITIES_MINIMIZE;
		xdg_toplevel_send_wm_capabilities(t->res, &caps);
		wl_array_release(&caps);
	}
}

static void popup_destroy_req(struct wl_client *c, struct wl_resource *r) { (void)c; wl_resource_destroy(r); }
static void popup_grab(struct wl_client *c, struct wl_resource *r, struct wl_resource *seat, uint32_t serial)
{ (void)c; (void)r; (void)seat; (void)serial; }
static void popup_reposition(struct wl_client *c, struct wl_resource *r, struct wl_resource *pos, uint32_t token)
{ (void)c; (void)r; (void)pos; (void)token; }

static const struct xdg_popup_interface popup_impl = {
	.destroy = popup_destroy_req,
	.grab = popup_grab,
	.reposition = popup_reposition,
};

/* Android draws its menus inside its own surfaces and never asks for a popup. A client that does is
 * told the popup was dismissed, which xdg-shell allows at any time, and stays connected. */
static void xdg_surface_get_popup(struct wl_client *c, struct wl_resource *res, uint32_t id, struct wl_resource *parent,
                                  struct wl_resource *positioner)
{
	struct wl_resource *r = wl_resource_create(c, &xdg_popup_interface, wl_resource_get_version(res), id);

	(void)parent; (void)positioner;
	if (!r) {
		wl_client_post_no_memory(c);
		return;
	}
	wl_resource_set_implementation(r, &popup_impl, NULL, NULL);
	xdg_popup_send_popup_done(r);
}

static void xdg_surface_set_geometry(struct wl_client *c, struct wl_resource *r, int32_t x, int32_t y, int32_t w, int32_t h)
{ (void)c; (void)r; (void)x; (void)y; (void)w; (void)h; }

static void xdg_surface_ack(struct wl_client *c, struct wl_resource *r, uint32_t serial)
{ (void)c; (void)r; (void)serial; }

static const struct xdg_surface_interface xdg_surface_impl = {
	.destroy = xdg_surface_destroy_req,
	.get_toplevel = xdg_surface_get_toplevel,
	.get_popup = xdg_surface_get_popup,
	.set_window_geometry = xdg_surface_set_geometry,
	.ack_configure = xdg_surface_ack,
};

static void xdg_surface_resource_destroy(struct wl_resource *res)
{
	struct surface *s = wl_resource_get_user_data(res);

	if (s)
		s->xdg_res = NULL;
}

static void positioner_destroy_req(struct wl_client *c, struct wl_resource *r) { (void)c; wl_resource_destroy(r); }
static void pos_size(struct wl_client *c, struct wl_resource *r, int32_t w, int32_t h) { (void)c; (void)r; (void)w; (void)h; }
static void pos_rect(struct wl_client *c, struct wl_resource *r, int32_t x, int32_t y, int32_t w, int32_t h)
{ (void)c; (void)r; (void)x; (void)y; (void)w; (void)h; }
static void pos_u32(struct wl_client *c, struct wl_resource *r, uint32_t v) { (void)c; (void)r; (void)v; }
static void pos_off(struct wl_client *c, struct wl_resource *r, int32_t x, int32_t y) { (void)c; (void)r; (void)x; (void)y; }
static void pos_none(struct wl_client *c, struct wl_resource *r) { (void)c; (void)r; }
static void pos_serial(struct wl_client *c, struct wl_resource *r, uint32_t s) { (void)c; (void)r; (void)s; }

static const struct xdg_positioner_interface positioner_impl = {
	.destroy = positioner_destroy_req,
	.set_size = pos_size,
	.set_anchor_rect = pos_rect,
	.set_anchor = pos_u32,
	.set_gravity = pos_u32,
	.set_constraint_adjustment = pos_u32,
	.set_offset = pos_off,
	.set_reactive = pos_none,
	.set_parent_size = pos_size,
	.set_parent_configure = pos_serial,
};

static void wm_base_destroy_req(struct wl_client *c, struct wl_resource *r) { (void)c; wl_resource_destroy(r); }

static void wm_base_create_positioner(struct wl_client *c, struct wl_resource *res, uint32_t id)
{
	struct wl_resource *r = wl_resource_create(c, &xdg_positioner_interface, wl_resource_get_version(res), id);

	if (!r) {
		wl_client_post_no_memory(c);
		return;
	}
	wl_resource_set_implementation(r, &positioner_impl, NULL, NULL);
}

static void wm_base_get_xdg_surface(struct wl_client *c, struct wl_resource *res, uint32_t id, struct wl_resource *sres)
{
	struct surface *s = wl_resource_get_user_data(sres);
	struct wl_resource *r;

	if (s->xdg_res) {
		wl_resource_post_error(res, XDG_WM_BASE_ERROR_ROLE, "wl_surface already has an xdg_surface");
		return;
	}
	r = wl_resource_create(c, &xdg_surface_interface, wl_resource_get_version(res), id);
	if (!r) {
		wl_client_post_no_memory(c);
		return;
	}
	s->xdg_res = r;
	wl_resource_set_implementation(r, &xdg_surface_impl, s, xdg_surface_resource_destroy);
}

static void wm_base_pong(struct wl_client *c, struct wl_resource *r, uint32_t serial) { (void)c; (void)r; (void)serial; }

static const struct xdg_wm_base_interface wm_base_impl = {
	.destroy = wm_base_destroy_req,
	.create_positioner = wm_base_create_positioner,
	.get_xdg_surface = wm_base_get_xdg_surface,
	.pong = wm_base_pong,
};

static void wm_base_bind(struct wl_client *c, void *data, uint32_t version, uint32_t id)
{
	struct wl_resource *r = wl_resource_create(c, &xdg_wm_base_interface, (int)version, id);

	if (!r) {
		wl_client_post_no_memory(c);
		return;
	}
	wl_resource_set_implementation(r, &wm_base_impl, data, NULL);
	bind_note(data, c, "xdg_wm_base", version);
}

/* ======================================================================================== */
/* input (input.c): which surface an X window shows                                         */
/* ======================================================================================== */
static struct wl_resource *h_surface_of(void *data, struct xwin *w, int *scale)
{
	struct bridge *b = data;
	struct toplevel *t = is_multi(b) ? w->user : b->desktop_tl;

	if (!t || !t->surface || t->xw != w)
		return NULL;
	*scale = t->surface->pending.scale;
	return t->surface->res;
}

/* Window pixel -> Android display coordinates, for composed windows. */
static bool h_to_display(void *data, struct xwin *w, double x, double y, double *gx, double *gy, double *zoom)
{
	struct bridge *b = data;
	struct toplevel *t = is_multi(b) ? w->user : NULL;
	struct crect fit;

	if (!t || t->xw != w || !is_composed(t) || t->geo.w <= 0)
		return false;
	fit = compose_fit(t->geo.w, t->geo.h, w->width, w->height);
	*zoom = (double)fit.w / t->geo.w;
	*gx = t->geo.x + (x - fit.x) * t->geo.w / fit.w;
	*gy = t->geo.y + (y - fit.y) * t->geo.h / fit.h;
	return true;
}

static struct surface *hit(struct surface *s, double gx, double gy)
{
	struct surface *k;

	wl_list_for_each_reverse(k, &s->children, child_link) {
		struct surface *sub = hit(k, gx, gy);
		struct crect r = surface_rect(k);

		if (sub)
			return sub;
		if (r.w > 0 && gx >= r.x && gy >= r.y && gx < r.x + r.w && gy < r.y + r.h)
			return k;
	}
	return NULL;
}

/* The layer under a display position of a composed window (NULL: none). */
static struct wl_resource *h_layer_at(void *data, struct xwin *w, double gx, double gy)
{
	struct toplevel *t = w->user;
	struct surface *s;

	(void)data;
	if (!t || !t->surface)
		return NULL;
	s = hit(t->surface, gx, gy);
	return s ? s->res : NULL;
}

static void h_origin(void *data, struct wl_resource *res, int *x, int *y)
{
	struct crect r;

	(void)data;
	r = surface_rect(wl_resource_get_user_data(res));
	*x = r.x;
	*y = r.y;
}

static bool h_event(void *data, xcb_generic_event_t *ev)
{
	return input_x_event(((struct bridge *)data)->input, ev);
}

/* ======================================================================================== */
/* X events, timers, signals                                                                */
/* ======================================================================================== */
static void h_resized(void *data, struct xwin *w)
{
	struct bridge *b = data;
	struct toplevel *t = w->user;

	LOGD("X window 0x%x resized to %dx%d", (unsigned)w->win, w->width, w->height);
	if (!is_multi(b)) {
		b->out_dirty = true;       /* Android's display is the window */
		mark_all_cfg(b);
	} else if (t && is_composed(t)) {
		int i;

		for (i = 0; i < 4; i++)
			if (t->req_w[i] == w->width && t->req_h[i] == w->height)
				break;
		if (i == 4 && !w->maximized && !w->fullscreen && t->geo.w > 0)
			t->zoom = (double)compose_fit(t->geo.w, t->geo.h, w->width, w->height).w / t->geo.w;
		t->comp_full = t->comp_dirty = true;
		arm_tick(b);
	} else if (t) {
		mark_cfg(b, t);
	}
}

static void h_state(void *data, struct xwin *w)
{
	struct bridge *b = data;
	struct toplevel *t = w->user;

	if (!is_multi(b))
		mark_all_cfg(b);           /* the desktop window's state is what every toplevel is told */
	else if (t)
		mark_cfg(b, t);
	if (!w->minimized)
		arm_tick(b);               /* frame callbacks held back while minimized can go out again */
}

static void h_close(void *data, struct xwin *w)
{
	struct bridge *b = data;
	struct toplevel *t = w->user;

	if (!is_multi(b)) {
		LOGI("window closed by the user: hiding it (Android keeps running; SIGUSR1 / 'androix show' brings it back)");
		x11_window_hide(w);
		return;
	}
	if (t && t->res) {
		LOGI("window 0x%x closed by the user: asking Android to close '%s'", (unsigned)w->win,
		     t->title[0] ? t->title : "(untitled)");
		xdg_toplevel_send_close(t->res);
	} else {
		input_window_gone(b->input, w);
		x11_window_destroy(w);
	}
}

static void h_destroyed(void *data, struct xwin *w)
{
	struct bridge *b = data;
	struct toplevel *t = w->user;

	if (!is_multi(b)) {
		LOGE("the X11 window was destroyed by someone else (xkill or a crashed window manager); exiting");
		b->exit_code = 1;
		wl_display_terminate(b->display);
		return;
	}
	LOGW("X11 window 0x%x was destroyed by someone else; asking Android to close its task", (unsigned)w->win);
	if (t) {
		t->xw = NULL;
		t->user_closed = true;
		if (t->res)
			xdg_toplevel_send_close(t->res);
	}
	input_window_gone(b->input, w);
	x11_window_destroy(w);
}

static int x_cb(int fd, uint32_t mask, void *data)
{
	struct bridge *b = data;
	struct x11_handler h = { b, h_event, h_resized, h_state, h_close, h_destroyed };

	(void)fd; (void)mask;
	if (x11_dispatch(&b->x, &h) < 0) {
		LOGE("lost the connection to the X server");
		b->exit_code = 1;
		wl_display_terminate(b->display);
		return 0;
	}
	process_fences(b);
	flush_config(b);
	/* reading those replies may have queued more input: take it now, not at the next wakeup */
	if (x11_dispatch(&b->x, &h) < 0) {
		b->exit_code = 1;
		wl_display_terminate(b->display);
	}
	return 0;
}

static int stats_cb(void *data)
{
	struct bridge *b = data;
	struct wl_client *c;
	int n = 0;

	stats_tick(&b->st);
	wl_client_for_each(c, wl_display_get_client_list(b->display))
		n++;
	b->st.clients = (uint32_t)n;
	if (is_multi(b) && b->opt.stats_file)
		x11_update_stacking(&b->x);
	if (b->opt.stats_file)
		stats_write_json(&b->st, &b->x, &b->opt, b->opt.stats_file);
	b->stats_ticks++;
	if (b->opt.stats_interval > 0 && b->stats_ticks % b->opt.stats_interval == 0)
		stats_log_line(&b->st, &b->x);
	wl_event_source_timer_update(b->stats_src, 1000);
	return 0;
}

static int run_for_cb(void *data)
{
	struct bridge *b = data;

	LOGI("--run-for elapsed, exiting");
	wl_display_terminate(b->display);
	return 0;
}

static int sig_term_cb(int sig, void *data)
{
	struct bridge *b = data;

	LOGI("signal %d: shutting down", sig);
	wl_display_terminate(b->display);
	return 0;
}

static int sig_usr1_cb(int sig, void *data)
{
	(void)sig;
	bridge_show_window(data);
	return 0;
}

static int sig_usr2_cb(int sig, void *data)
{
	(void)sig;
	bridge_dump_stats(data);
	return 0;
}

struct client_watch {
	struct wl_listener destroy;
	struct bridge *b;
};

static void client_watch_destroy(struct wl_listener *l, void *data)
{
	struct client_watch *w = wl_container_of(l, w, destroy);

	(void)data;
	LOGI("a Wayland client disconnected");
	wl_list_remove(&l->link);
	free(w);
}

static void client_created_cb(struct wl_listener *l, void *data)
{
	struct bridge *b = wl_container_of(l, b, client_created);
	struct wl_client *c = data;
	struct client_watch *w = calloc(1, sizeof(*w));
	pid_t pid = 0;
	uid_t uid;
	gid_t gid;

	wl_client_get_credentials(c, &pid, &uid, &gid);
	LOGI("a Wayland client connected (pid %d, uid %d)", (int)pid, (int)uid);
	if (!w)
		return;
	w->b = b;
	w->destroy.notify = client_watch_destroy;
	wl_client_add_destroy_listener(c, &w->destroy);
	b->st.dmabuf_frames = b->st.shm_frames = 0;    /* stats say what Android draws with now */
}

static void wire_logger(void *user, enum wl_protocol_logger_type type, const struct wl_protocol_logger_message *m)
{
	(void)user;
	LOGI("wire %s %s@%u.%s", type == WL_PROTOCOL_LOGGER_REQUEST ? "<-" : "->", wl_resource_get_class(m->resource),
	     wl_resource_get_id(m->resource), m->message->name);
}

/* ======================================================================================== */
/* public API                                                                               */
/* ======================================================================================== */
void bridge_show_window(struct bridge *b)
{
	struct xwin *w;

	LOGI("showing the window%s", is_multi(b) ? "s" : "");
	b->hold_show = false;
	if (!is_multi(b)) {
		if (b->desktop_win)
			x11_window_show(b->desktop_win);
		return;
	}
	for (w = b->x.windows; w; w = w->next) {
		if (!w->mapped)
			x11_window_show(w);
		else
			x11_window_raise(w);
	}
}

void bridge_dump_stats(struct bridge *b)
{
	stats_tick(&b->st);
	stats_log_line(&b->st, &b->x);
}

struct bridge *bridge_create(const struct options *o)
{
	struct bridge *b = calloc(1, sizeof(*b));
	const char *rt = getenv("XDG_RUNTIME_DIR");
	int i;

	if (!b)
		return NULL;
	b->opt = *o;
	b->tick_fd = -1;
	wl_list_init(&b->surfaces);
	wl_list_init(&b->toplevels);
	wl_list_init(&b->outputs);
	wl_list_init(&b->inflight);
	stats_init(&b->st);
	if (!rt || !*rt) {
		LOGE("XDG_RUNTIME_DIR is not set; start AndroiX from a normal login session (not via sudo)");
		goto fail;
	}
	if (x11_open(&b->x, &b->opt) != 0)
		goto fail;
	b->hold_show = b->opt.no_show;
	if (!is_multi(b)) {
		/* desktop mode: the one window exists from the start (unmapped until Android draws) */
		struct xwin_props p;
		char title[WIN_TITLE_MAX + 1];
		int w, h;

		winmap_clean_title(b->opt.title ? b->opt.title : "AndroiX", title, sizeof(title));
		if (!title[0])
			snprintf(title, sizeof(title), "AndroiX");
		winmap_initial_size(b->opt.width, b->opt.height, 1, 1, b->x.screen_w, b->x.screen_h, DESKTOP_MIN_W,
		                    DESKTOP_MIN_H, &w, &h);
		memset(&p, 0, sizeof(p));
		p.title = title;
		p.width = w;
		p.height = h;
		p.fullscreen = b->opt.fullscreen;
		p.min_w = DESKTOP_MIN_W;
		p.min_h = DESKTOP_MIN_H;
		b->desktop_win = x11_window_create(&b->x, &p);
		if (!b->desktop_win) {
			LOGE("cannot create the X11 window");
			goto fail;
		}
	}
	if (b->opt.refresh < 0.0)
		b->opt.refresh = b->x.refresh_hz;   /* default: follow the display */
	b->display = wl_display_create();
	if (!b->display) {
		LOGE("wl_display_create failed");
		goto fail;
	}
	if (wl_display_add_socket(b->display, b->opt.socket_name) != 0) {
		LOGE("cannot create the Wayland socket %s/%s (is another androix-bridge already running?)", rt,
		     b->opt.socket_name);
		goto fail;
	}
	b->loop = wl_display_get_event_loop(b->display);
	if (!wl_global_create(b->display, &wl_compositor_interface, 4, b, compositor_bind) ||
	    !wl_global_create(b->display, &wl_shm_interface, 1, b, shm_bind) ||
	    !wl_global_create(b->display, &xdg_wm_base_interface, 5, b, wm_base_bind) ||
	    !wl_global_create(b->display, &wl_output_interface, 3, b, output_bind)) {
		LOGE("cannot register Wayland globals");
		goto fail;
	}
	/* Multi mode only: desktop mode keeps the direct (zero-copy) path it always had. */
	if (is_multi(b) && (!wl_global_create(b->display, &wl_subcompositor_interface, 1, b, subcomp_bind) ||
	                    !wl_global_create(b->display, &wp_viewporter_interface, 1, b, vper_bind))) {
		LOGE("cannot register Wayland globals");
		goto fail;
	}
	if (!b->opt.no_dmabuf) {
		struct dmabuf_handler handler = { b, dma_new_buffer, bind_note_dmabuf };
		char why[160] = "";

		b->gpu = dmabuf_dev_open(b->opt.gpu_node, why, sizeof(why));
		if (b->gpu && !dmabuf_global_create(b->display, b->gpu, &handler)) {
			dmabuf_dev_close(b->gpu);
			b->gpu = NULL;
			snprintf(why, sizeof(why), "cannot register zwp_linux_dmabuf_v1");
		}
		if (b->gpu) {
			b->st.gpu_node = dmabuf_dev_node(b->gpu);
			LOGI("GPU buffers (linux-dmabuf) enabled on %s", b->st.gpu_node);
		} else {
			LOGI("GPU buffers unavailable (%s): Android has to render in software", why);
		}
	}
	{
		struct input_host host = { b, h_surface_of, h_to_display, h_layer_at, h_origin };

		b->input = input_create(b->display, &b->x, &b->opt, &host);
		if (!b->input) {
			LOGE("cannot set up input");
			goto fail;
		}
		b->st.input = b->input;
	}
	b->client_created.notify = client_created_cb;
	wl_display_add_client_created_listener(b->display, &b->client_created);
	if (b->opt.wire_log)
		wl_display_add_protocol_logger(b->display, wire_logger, b);

	b->tick_fd = timerfd_create(CLOCK_MONOTONIC, TFD_NONBLOCK | TFD_CLOEXEC);
	if (b->tick_fd < 0) {
		LOGE("timerfd_create: %s", strerror(errno));
		goto fail;
	}
	b->tick_src = wl_event_loop_add_fd(b->loop, b->tick_fd, WL_EVENT_READABLE, tick_cb, b);
	b->x_src = wl_event_loop_add_fd(b->loop, b->x.fd, WL_EVENT_READABLE, x_cb, b);
	/* Waiting for a reply elsewhere (frame fences, the pointer grab) moves events into XCB's own queue,
	 * where the fd does not show them: a key release could wait there. Look after every dispatch too. */
	if (b->x_src)
		wl_event_source_check(b->x_src);
	b->stats_src = wl_event_loop_add_timer(b->loop, stats_cb, b);
	if (!b->tick_src || !b->x_src || !b->stats_src) {
		LOGE("cannot create event sources");
		goto fail;
	}
	wl_event_source_timer_update(b->stats_src, 1000);
	if (b->opt.run_for > 0) {
		b->run_src = wl_event_loop_add_timer(b->loop, run_for_cb, b);
		if (b->run_src)
			wl_event_source_timer_update(b->run_src, b->opt.run_for * 1000);
	}
	b->sig[0] = wl_event_loop_add_signal(b->loop, SIGINT, sig_term_cb, b);
	b->sig[1] = wl_event_loop_add_signal(b->loop, SIGTERM, sig_term_cb, b);
	b->sig[2] = wl_event_loop_add_signal(b->loop, SIGUSR1, sig_usr1_cb, b);
	b->sig[3] = wl_event_loop_add_signal(b->loop, SIGUSR2, sig_usr2_cb, b);
	for (i = 0; i < 4; i++)
		if (!b->sig[i]) {
			LOGE("cannot install signal handlers");
			goto fail;
		}
	if (is_multi(b))
		LOGI("listening on %s/%s (multi-window mode: one X11 window per Android task, screen %dx%d, DPI %.0f, "
		     "pacing %.1f Hz, present mode %s)", rt, b->opt.socket_name, b->x.screen_w, b->x.screen_h, b->x.dpi,
		     b->opt.refresh, present_mode_name(b->x.mode));
	else
		LOGI("listening on %s/%s (desktop mode, window %dx%d, DPI %.0f, pacing %.1f Hz, present mode %s)", rt,
		     b->opt.socket_name, b->desktop_win->width, b->desktop_win->height, b->x.dpi, b->opt.refresh,
		     present_mode_name(b->x.mode));
	if (b->opt.stats_file)
		stats_write_json(&b->st, &b->x, &b->opt, b->opt.stats_file);   /* has "gpu": see display.py */
	return b;
fail:
	bridge_destroy(b);
	return NULL;
}

int bridge_run(struct bridge *b)
{
	wl_display_run(b->display);
	if (b->opt.stats_file) {
		stats_tick(&b->st);
		stats_write_json(&b->st, &b->x, &b->opt, b->opt.stats_file);
	}
	return b->exit_code;
}

void bridge_destroy(struct bridge *b)
{
	struct inflight *f, *tmp;

	if (!b)
		return;
	{
		struct wl_event_source *srcs[8] = { b->tick_src, b->x_src, b->stats_src, b->run_src,
			                                b->sig[0], b->sig[1], b->sig[2], b->sig[3] };
		int i;

		for (i = 0; i < 8; i++)
			if (srcs[i])
				wl_event_source_remove(srcs[i]);
	}
	if (b->display)
		wl_display_destroy_clients(b->display);
	wl_list_for_each_safe(f, tmp, &b->inflight, link) {
		if (f->buf)
			buffer_unref(f->buf);
		canvas_unref(f->cv);
		wl_list_remove(&f->link);
		free(f);
	}
	input_destroy(b->input);
	b->input = NULL;
	if (b->display)
		wl_display_destroy(b->display);
	dmabuf_dev_close(b->gpu);
	if (b->tick_fd >= 0)
		close(b->tick_fd);
	x11_close(&b->x);
	free(b);
}
