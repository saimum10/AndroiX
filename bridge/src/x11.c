/* SPDX-License-Identifier: GPL-3.0-or-later
 *
 * X11 side of androix-bridge: windows (one in desktop mode, one per Android task in multi-window
 * mode), each with a server-side backing pixmap, and two ways to get pixels there (MIT-SHM with
 * the client's own wl_shm pool, or plain PutImage).
 */
#define _GNU_SOURCE
#include "bridge.h"
#include "xdnd.h"

#include <errno.h>
#include <fcntl.h>
#include <setjmp.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>

#include <xcb/randr.h>
#include <xcb/shm.h>
#include <xcb/xcb.h>
#include <xcb/xcb_keysyms.h>
#include <xcb/xcbext.h>
#include <xcb/xproto.h>

#define STAGE_BYTES (1u << 20)

const char *present_mode_name(enum present_mode m)
{
	switch (m) {
	case PRESENT_SHM_FD: return "shm-fd";
	case PRESENT_PUT_IMAGE: return "put-image";
	default: return "auto";
	}
}

/* ---- SIGBUS guard: a client may truncate its shm file while we read it (put-image path) --- */
static sigjmp_buf bus_jmp;
static volatile sig_atomic_t bus_guard;
static void on_sigbus(int sig, siginfo_t *si, void *uc)
{
	(void)si;
	(void)uc;
	if (bus_guard)
		siglongjmp(bus_jmp, 1);
	signal(sig, SIG_DFL);
	raise(sig);
}
static void install_sigbus(void)
{
	static bool done;
	struct sigaction sa;

	if (done)
		return;
	memset(&sa, 0, sizeof(sa));
	sa.sa_sigaction = on_sigbus;
	sa.sa_flags = SA_SIGINFO | SA_NODEFER;
	sigemptyset(&sa.sa_mask);
	sigaction(SIGBUS, &sa, NULL);
	done = true;
}

/* ---- small helpers --------------------------------------------------------------------- */
static xcb_atom_t intern_reply(xcb_connection_t *c, xcb_intern_atom_cookie_t ck)
{
	xcb_intern_atom_reply_t *r = xcb_intern_atom_reply(c, ck, NULL);
	xcb_atom_t a = r ? r->atom : XCB_ATOM_NONE;

	free(r);
	return a;
}

static void intern_all(struct x11 *x)
{
	static const struct { const char *name; size_t off; } t[] = {
		{ "WM_PROTOCOLS", offsetof(struct x11, a_wm_protocols) },
		{ "WM_DELETE_WINDOW", offsetof(struct x11, a_wm_delete) },
		{ "_NET_WM_NAME", offsetof(struct x11, a_net_wm_name) },
		{ "UTF8_STRING", offsetof(struct x11, a_utf8) },
		{ "_NET_WM_STATE", offsetof(struct x11, a_net_wm_state) },
		{ "_NET_WM_STATE_FULLSCREEN", offsetof(struct x11, a_fullscreen) },
		{ "_NET_WM_STATE_MAXIMIZED_HORZ", offsetof(struct x11, a_max_h) },
		{ "_NET_WM_STATE_MAXIMIZED_VERT", offsetof(struct x11, a_max_v) },
		{ "_NET_WM_STATE_HIDDEN", offsetof(struct x11, a_hidden) },
		{ "WM_CHANGE_STATE", offsetof(struct x11, a_wm_change_state) },
		{ "_NET_WM_PID", offsetof(struct x11, a_net_wm_pid) },
		{ "_NET_SUPPORTING_WM_CHECK", offsetof(struct x11, a_net_supporting_wm) },
		{ "_NET_WM_ICON", offsetof(struct x11, a_net_wm_icon) },
		{ "_NET_CLIENT_LIST_STACKING", offsetof(struct x11, a_net_client_list_stacking) },
		{ "_NET_ACTIVE_WINDOW", offsetof(struct x11, a_net_active_window) },
	};
	xcb_intern_atom_cookie_t ck[sizeof(t) / sizeof(t[0])];
	size_t i;

	for (i = 0; i < sizeof(t) / sizeof(t[0]); i++)
		ck[i] = xcb_intern_atom(x->conn, 0, (uint16_t)strlen(t[i].name), t[i].name);
	for (i = 0; i < sizeof(t) / sizeof(t[0]); i++)
		*(xcb_atom_t *)((char *)x + t[i].off) = intern_reply(x->conn, ck[i]);
}

static bool find_visual24(struct x11 *x)
{
	xcb_screen_t *s = x->screen;
	xcb_depth_iterator_t di;
	xcb_visualtype_t *best = NULL;

	for (di = xcb_screen_allowed_depths_iterator(s); di.rem; xcb_depth_next(&di)) {
		xcb_visualtype_iterator_t vi;

		if (di.data->depth != 24)
			continue;
		for (vi = xcb_depth_visuals_iterator(di.data); vi.rem; xcb_visualtype_next(&vi)) {
			xcb_visualtype_t *v = vi.data;

			if (v->_class != XCB_VISUAL_CLASS_TRUE_COLOR || v->red_mask != 0xff0000 ||
			    v->green_mask != 0x00ff00 || v->blue_mask != 0x0000ff)
				continue;
			if (!best || v->visual_id == s->root_visual)
				best = v;
		}
	}
	if (!best)
		return false;
	x->visual = best->visual_id;
	x->depth = 24;
	return true;
}

static bool format24_is_32bpp(xcb_connection_t *c)
{
	const xcb_setup_t *su = xcb_get_setup(c);
	xcb_format_iterator_t fi;

	if (su->image_byte_order != XCB_IMAGE_ORDER_LSB_FIRST)
		return false;
	for (fi = xcb_setup_pixmap_formats_iterator(su); fi.rem; xcb_format_next(&fi))
		if (fi.data->depth == 24)
			return fi.data->bits_per_pixel == 32 && fi.data->scanline_pad == 32;
	return false;
}

static double read_xft_dpi(struct x11 *x)
{
	xcb_get_property_cookie_t ck = xcb_get_property(x->conn, 0, x->screen->root, XCB_ATOM_RESOURCE_MANAGER,
	                                                XCB_ATOM_STRING, 0, 65536 / 4);
	xcb_get_property_reply_t *r = xcb_get_property_reply(x->conn, ck, NULL);
	double dpi = 0.0;

	if (r && xcb_get_property_value_length(r) > 0) {
		int len = xcb_get_property_value_length(r);
		char *txt = malloc((size_t)len + 1);
		char *line, *save = NULL;

		if (txt) {
			memcpy(txt, xcb_get_property_value(r), (size_t)len);
			txt[len] = '\0';
			for (line = strtok_r(txt, "\n", &save); line; line = strtok_r(NULL, "\n", &save)) {
				if (strncmp(line, "Xft.dpi:", 8) == 0) {
					dpi = strtod(line + 8, NULL);
					break;
				}
			}
			free(txt);
		}
	}
	free(r);
	return dpi;
}

static void detect_refresh(struct x11 *x)
{
	xcb_randr_get_screen_resources_current_reply_t *res;
	xcb_randr_crtc_t *crtcs;
	xcb_randr_mode_info_t *modes;
	int i, nc, nm;

	x->refresh_hz = 60.0;
	if (!x->has_randr)
		return;
	free(xcb_randr_query_version_reply(x->conn, xcb_randr_query_version(x->conn, 1, 3), NULL));
	res = xcb_randr_get_screen_resources_current_reply(
	    x->conn, xcb_randr_get_screen_resources_current(x->conn, x->screen->root), NULL);
	if (!res)
		return;
	crtcs = xcb_randr_get_screen_resources_current_crtcs(res);
	nc = xcb_randr_get_screen_resources_current_crtcs_length(res);
	modes = xcb_randr_get_screen_resources_current_modes(res);
	nm = xcb_randr_get_screen_resources_current_modes_length(res);
	for (i = 0; i < nc; i++) {
		xcb_randr_get_crtc_info_reply_t *ci = xcb_randr_get_crtc_info_reply(
		    x->conn, xcb_randr_get_crtc_info(x->conn, crtcs[i], res->config_timestamp), NULL);
		int m;

		if (!ci)
			continue;
		if (ci->mode != 0 && ci->width > 0) {
			for (m = 0; m < nm; m++) {
				if (modes[m].id == ci->mode && modes[m].htotal && modes[m].vtotal && modes[m].dot_clock) {
					double hz = (double)modes[m].dot_clock / ((double)modes[m].htotal * (double)modes[m].vtotal);

					if (hz >= 24.0 && hz <= 360.0)
						x->refresh_hz = hz;
					free(ci);
					free(res);
					return;
				}
			}
		}
		free(ci);
	}
	free(res);
}

static void detect_wm(struct x11 *x)
{
	xcb_get_property_reply_t *r;
	xcb_window_t wm = 0;

	x->wm_name[0] = '\0';
	r = xcb_get_property_reply(x->conn, xcb_get_property(x->conn, 0, x->screen->root, x->a_net_supporting_wm,
	                                                     XCB_ATOM_WINDOW, 0, 1), NULL);
	if (r && xcb_get_property_value_length(r) >= 4)
		memcpy(&wm, xcb_get_property_value(r), 4);
	free(r);
	if (!wm)
		return;
	r = xcb_get_property_reply(x->conn, xcb_get_property(x->conn, 0, wm, x->a_net_wm_name, x->a_utf8, 0, 16), NULL);
	if (r && xcb_get_property_value_length(r) > 0) {
		int n = xcb_get_property_value_length(r);

		if (n > (int)sizeof(x->wm_name) - 1)
			n = (int)sizeof(x->wm_name) - 1;
		memcpy(x->wm_name, xcb_get_property_value(r), (size_t)n);
		x->wm_name[n] = '\0';
	}
	free(r);
}

/* ---- window ---------------------------------------------------------------------------- */
static void fill_black(struct x11 *x, xcb_drawable_t d, int w, int h)
{
	xcb_rectangle_t r = { 0, 0, (uint16_t)w, (uint16_t)h };

	xcb_poly_fill_rectangle(x->conn, d, x->gc, 1, &r);
}

static void create_back(struct xwin *w, int nw, int nh)
{
	struct x11 *x = w->x;
	xcb_pixmap_t np = xcb_generate_id(x->conn);

	xcb_create_pixmap(x->conn, x->depth, np, w->win, (uint16_t)nw, (uint16_t)nh);
	fill_black(x, np, nw, nh);
	if (w->back) {
		int cw = nw < w->width ? nw : w->width;
		int ch = nh < w->height ? nh : w->height;

		xcb_copy_area(x->conn, w->back, np, x->gc, 0, 0, 0, 0, (uint16_t)cw, (uint16_t)ch);
		xcb_free_pixmap(x->conn, w->back);
	}
	w->back = np;
}

static void put_title(struct xwin *w)
{
	struct x11 *x = w->x;

	xcb_change_property(x->conn, XCB_PROP_MODE_REPLACE, w->win, XCB_ATOM_WM_NAME, XCB_ATOM_STRING, 8,
	                    (uint32_t)strlen(w->title), w->title);
	xcb_change_property(x->conn, XCB_PROP_MODE_REPLACE, w->win, x->a_net_wm_name, x->a_utf8, 8,
	                    (uint32_t)strlen(w->title), w->title);
}

static void put_class(struct xwin *w)
{
	static const char legacy[] = "androix\0AndroiX";
	struct x11 *x = w->x;
	char buf[2 * (WIN_ID_MAX + 1)];
	size_t n;

	if (w->legacy_class) {
		xcb_change_property(x->conn, XCB_PROP_MODE_REPLACE, w->win, XCB_ATOM_WM_CLASS, XCB_ATOM_STRING, 8,
		                    sizeof(legacy), legacy);
		return;
	}
	n = winmap_wm_class(&w->ident, buf, sizeof(buf));
	if (n)
		xcb_change_property(x->conn, XCB_PROP_MODE_REPLACE, w->win, XCB_ATOM_WM_CLASS, XCB_ATOM_STRING, 8,
		                    (uint32_t)n, buf);
}

static void put_hints(struct xwin *w)
{
	uint32_t nh[18];

	winmap_size_hints(nh, w->min_w, w->min_h, w->max_w, w->max_h, w->width, w->height);
	xcb_change_property(w->x->conn, XCB_PROP_MODE_REPLACE, w->win, XCB_ATOM_WM_NORMAL_HINTS,
	                    XCB_ATOM_WM_SIZE_HINTS, 32, 18, nh);
}

static void set_wm_properties(struct xwin *w, bool fullscreen)
{
	struct x11 *x = w->x;
	uint32_t pid = (uint32_t)getpid();
	uint32_t hints[9] = { 1u | 2u, 1, 1, 0, 0, 0, 0, 0, 0 };   /* InputHint | StateHint, input, Normal */

	put_title(w);
	put_class(w);
	xcb_change_property(x->conn, XCB_PROP_MODE_REPLACE, w->win, x->a_wm_protocols, XCB_ATOM_ATOM, 32, 1,
	                    &x->a_wm_delete);
	xcb_change_property(x->conn, XCB_PROP_MODE_REPLACE, w->win, x->a_net_wm_pid, XCB_ATOM_CARDINAL, 32, 1, &pid);
	xcb_change_property(x->conn, XCB_PROP_MODE_REPLACE, w->win, XCB_ATOM_WM_HINTS, XCB_ATOM_WM_HINTS, 32, 9, hints);
	put_hints(w);
	if (fullscreen)
		xcb_change_property(x->conn, XCB_PROP_MODE_REPLACE, w->win, x->a_net_wm_state, XCB_ATOM_ATOM, 32, 1,
		                    &x->a_fullscreen);
}

static bool probe_shm_fd(struct x11 *x)
{
	int fd;
	xcb_shm_seg_t seg;
	xcb_void_cookie_t ck;
	xcb_generic_error_t *err;
	const size_t sz = 16 * 16 * 4;
	bool ok = false;

	fd = memfd_create("androix-probe", MFD_CLOEXEC);
	if (fd < 0)
		return false;
	if (ftruncate(fd, (off_t)sz) != 0) {
		close(fd);
		return false;
	}
	seg = x11_shm_attach(x, fd);       /* dups the fd */
	if (seg) {
		ck = xcb_shm_put_image_checked(x->conn, x->scratch, x->gc, 16, 16, 0, 0, 16, 16, 0, 0, x->depth,
		                               XCB_IMAGE_FORMAT_Z_PIXMAP, 0, seg, 0);
		err = xcb_request_check(x->conn, ck);
		ok = (err == NULL);
		free(err);
		x11_shm_detach(x, seg);
	}
	close(fd);
	return ok;
}

int x11_open(struct x11 *x, const struct options *o)
{
	int scr_num = 0, i;
	const char *dn = o->display ? o->display : getenv("DISPLAY");
	xcb_screen_iterator_t si;
	const xcb_query_extension_reply_t *ext;

	memset(x, 0, sizeof(*x));
	x->fd = -1;
	if (!dn || !*dn) {
		LOGE("DISPLAY is not set. Start AndroiX from a graphical X11 session (GNOME on Xorg), "
		     "or pass --display.");
		return -1;
	}
	snprintf(x->display_name, sizeof(x->display_name), "%s", dn);
	x->conn = xcb_connect(dn, &scr_num);
	if (!x->conn || xcb_connection_has_error(x->conn)) {
		LOGE("cannot connect to the X server '%s' (is it running, and is XAUTHORITY correct?)", dn);
		if (x->conn)
			xcb_disconnect(x->conn);
		x->conn = NULL;
		return -1;
	}
	x->fd = xcb_get_file_descriptor(x->conn);
	si = xcb_setup_roots_iterator(xcb_get_setup(x->conn));
	for (i = 0; i < scr_num && si.rem; i++)
		xcb_screen_next(&si);
	x->screen = si.data;
	if (!x->screen) {
		LOGE("X server has no screen %d", scr_num);
		return -1;
	}
	if (!format24_is_32bpp(x->conn)) {
		LOGE("the X server has no little-endian 24-bit/32-bpp pixmap format; androix-bridge cannot show "
		     "wl_shm buffers on it");
		return -1;
	}
	if (!find_visual24(x)) {
		LOGE("the X server offers no 24-bit TrueColor visual (RGB masks ff0000/ff00/ff)");
		return -1;
	}
	x->screen_w = x->screen->width_in_pixels;
	x->screen_h = x->screen->height_in_pixels;
	x->screen_mm_w = x->screen->width_in_millimeters;
	x->screen_mm_h = x->screen->height_in_millimeters;
	x->max_request_bytes = xcb_get_maximum_request_length(x->conn) * 4u;

	intern_all(x);
	xdnd_init(x);

	ext = xcb_get_extension_data(x->conn, &xcb_shm_id);
	x->has_shm = ext && ext->present;
	if (x->has_shm) {
		xcb_shm_query_version_reply_t *r =
		    xcb_shm_query_version_reply(x->conn, xcb_shm_query_version(x->conn), NULL);

		if (r) {
			x->shm_major = r->major_version;
			x->shm_minor = r->minor_version;
			x->shm_shared_pixmaps = r->shared_pixmaps != 0;
			free(r);
		} else {
			x->has_shm = false;
		}
	}
	ext = xcb_get_extension_data(x->conn, &xcb_randr_id);
	x->has_randr = ext && ext->present;

	/* DPI: --dpi > Xft.dpi > core screen millimetres > 96 */
	if (o->dpi > 0) {
		x->dpi = o->dpi;
		x->dpi_source = "option";
	} else if ((x->dpi = read_xft_dpi(x)) >= 40.0) {
		x->dpi_source = "Xft.dpi";
	} else if (x->screen_mm_w > 0 && (x->dpi = (double)x->screen_w * 25.4 / (double)x->screen_mm_w) >= 40.0 &&
	           x->dpi <= 600.0) {
		x->dpi_source = "screen-mm";
	} else {
		x->dpi = 96.0;
		x->dpi_source = "default";
	}
	detect_refresh(x);
	detect_wm(x);

	if (o->probe) {
		/* probe mode needs neither a window nor the SHM test */
		x->mode = x->has_shm && (x->shm_major > 1 || x->shm_minor >= 2) ? PRESENT_SHM_FD : PRESENT_PUT_IMAGE;
		return 0;
	}

	/* what every window shares: colormap, a GC and the pixmap that GC is tied to */
	x->cmap = x->screen->default_colormap;
	if (x->visual != x->screen->root_visual) {
		x->cmap = xcb_generate_id(x->conn);
		xcb_create_colormap(x->conn, XCB_COLORMAP_ALLOC_NONE, x->cmap, x->screen->root, x->visual);
	}
	x->scratch = xcb_generate_id(x->conn);
	xcb_create_pixmap(x->conn, x->depth, x->scratch, x->screen->root, 16, 16);
	x->gc = xcb_generate_id(x->conn);
	{
		uint32_t gcv[2] = { 0, 0 };   /* foreground black, no graphics-exposure events */

		xcb_create_gc(x->conn, x->gc, x->scratch, XCB_GC_FOREGROUND | XCB_GC_GRAPHICS_EXPOSURES, gcv);
	}
	x->keysyms = xcb_key_symbols_alloc(x->conn);
	xcb_flush(x->conn);
	if (xcb_connection_has_error(x->conn)) {
		LOGE("X connection failed while setting up");
		return -1;
	}

	/* choose the present path */
	install_sigbus();
	{
		bool shm_ok = x->has_shm && (x->shm_major > 1 || x->shm_minor >= 2);

		if (o->present == PRESENT_PUT_IMAGE) {
			x->mode = PRESENT_PUT_IMAGE;
		} else {
			x->shm_fd_ok = shm_ok && probe_shm_fd(x);
			if (x->shm_fd_ok) {
				x->mode = PRESENT_SHM_FD;
			} else if (o->present == PRESENT_SHM_FD) {
				LOGE("--present shm-fd was requested, but the X server refused an fd-passed MIT-SHM segment "
				     "(MIT-SHM %s, version %u.%u). Use --present put-image or run on a local X server.",
				     x->has_shm ? "present" : "missing", x->shm_major, x->shm_minor);
				return -1;
			} else {
				x->mode = PRESENT_PUT_IMAGE;
				LOGW("MIT-SHM with fd passing is not usable here; falling back to put-image (slow)");
			}
		}
	}
	LOGI("X11 display %s: screen %dx%d, DPI %.0f (%s), %.1f Hz, window manager: %s, present mode: %s",
	     x->display_name, x->screen_w, x->screen_h, x->dpi, x->dpi_source, x->refresh_hz,
	     x->wm_name[0] ? x->wm_name : "none/unknown", present_mode_name(x->mode));
	return 0;
}

void x11_close(struct x11 *x)
{
	if (!x->conn)
		return;
	while (x->windows) {
		struct xwin *w = x->windows;

		x->windows = w->next;
		free(w);               /* the connection goes away with the windows; no requests needed */
	}
	x->nwindows = 0;
	if (x->keysyms)
		xcb_key_symbols_free(x->keysyms);
	x->keysyms = NULL;
	xcb_disconnect(x->conn);
	x->conn = NULL;
}

void x11_flush(struct x11 *x)
{
	xcb_flush(x->conn);
}

/* ---- windows --------------------------------------------------------------------------- */
struct xwin *x11_window_create(struct x11 *x, const struct xwin_props *p)
{
	struct xwin *w = calloc(1, sizeof(*w));
	struct xwin **tail;
	uint32_t vals[5];
	uint32_t ev_mask;

	if (!w)
		return NULL;
	w->x = x;
	w->stack = -1;
	w->width = p->width > x->screen_w && x->screen_w > 0 ? x->screen_w : p->width;
	w->height = p->height > x->screen_h && x->screen_h > 0 ? x->screen_h : p->height;
	if (w->width < 1) w->width = 1;
	if (w->height < 1) w->height = 1;
	w->min_w = p->min_w; w->min_h = p->min_h; w->max_w = p->max_w; w->max_h = p->max_h;
	if (p->ident) {
		w->ident = *p->ident;
	} else {
		w->legacy_class = true;
	}
	snprintf(w->title, sizeof(w->title), "%s", p->title ? p->title : "AndroiX");
	w->win = xcb_generate_id(x->conn);
	ev_mask = XCB_EVENT_MASK_EXPOSURE | XCB_EVENT_MASK_STRUCTURE_NOTIFY | XCB_EVENT_MASK_PROPERTY_CHANGE |
	          XCB_EVENT_MASK_FOCUS_CHANGE | XCB_EVENT_MASK_KEY_PRESS |
	          XCB_EVENT_MASK_KEY_RELEASE | XCB_EVENT_MASK_BUTTON_PRESS | XCB_EVENT_MASK_BUTTON_RELEASE |
	          XCB_EVENT_MASK_POINTER_MOTION | XCB_EVENT_MASK_ENTER_WINDOW | XCB_EVENT_MASK_LEAVE_WINDOW;
	vals[0] = XCB_BACK_PIXMAP_NONE;
	vals[1] = 0;
	vals[2] = XCB_GRAVITY_NORTH_WEST;
	vals[3] = ev_mask;
	vals[4] = x->cmap;
	xcb_create_window(x->conn, x->depth, w->win, x->screen->root, 0, 0, (uint16_t)w->width, (uint16_t)w->height, 0,
	                  XCB_WINDOW_CLASS_INPUT_OUTPUT, x->visual,
	                  XCB_CW_BACK_PIXMAP | XCB_CW_BORDER_PIXEL | XCB_CW_BIT_GRAVITY | XCB_CW_EVENT_MASK |
	                      XCB_CW_COLORMAP,
	                  vals);
	create_back(w, w->width, w->height);
	set_wm_properties(w, p->fullscreen);
	xdnd_advertise(x, w->win);
	w->fullscreen = p->fullscreen;
	if (p->transient_for)
		x11_window_set_transient(w, p->transient_for);
	if (p->icon && p->icon_words >= 2)
		x11_window_set_icon(w, p->icon, p->icon_words);
	for (tail = &x->windows; *tail; tail = &(*tail)->next)
		;
	*tail = w;
	x->nwindows++;
	xcb_flush(x->conn);
	return w;
}

void x11_window_destroy(struct xwin *w)
{
	struct x11 *x = w->x;
	struct xwin **pp;

	for (pp = &x->windows; *pp; pp = &(*pp)->next)
		if (*pp == w) {
			*pp = w->next;
			x->nwindows--;
			break;
		}
	if (x->conn && !xcb_connection_has_error(x->conn)) {
		if (w->back)
			xcb_free_pixmap(x->conn, w->back);
		if (!w->destroyed)
			xcb_destroy_window(x->conn, w->win);
		xcb_flush(x->conn);
	}
	free(w);
}

void x11_window_set_title(struct xwin *w, const char *title)
{
	if (strcmp(w->title, title) == 0)
		return;
	snprintf(w->title, sizeof(w->title), "%s", title);
	put_title(w);
	xcb_flush(w->x->conn);
}

void x11_window_set_ident(struct xwin *w, const struct win_ident *id)
{
	w->ident = *id;
	w->legacy_class = false;
	put_class(w);
	xcb_flush(w->x->conn);
}

void x11_window_set_icon(struct xwin *w, const uint32_t *words, size_t n_words)
{
	struct x11 *x = w->x;

	if (!words || n_words < 2) {
		if (w->has_icon)
			xcb_delete_property(x->conn, w->win, x->a_net_wm_icon);
		w->has_icon = false;
	} else {
		xcb_change_property(x->conn, XCB_PROP_MODE_REPLACE, w->win, x->a_net_wm_icon, XCB_ATOM_CARDINAL, 32,
		                    (uint32_t)n_words, words);
		w->has_icon = true;
	}
	xcb_flush(x->conn);
}

void x11_window_set_hints(struct xwin *w, int min_w, int min_h, int max_w, int max_h)
{
	if (w->min_w == min_w && w->min_h == min_h && w->max_w == max_w && w->max_h == max_h)
		return;
	w->min_w = min_w; w->min_h = min_h; w->max_w = max_w; w->max_h = max_h;
	put_hints(w);
	xcb_flush(w->x->conn);
}

void x11_window_set_transient(struct xwin *w, struct xwin *parent)
{
	struct x11 *x = w->x;

	if (parent && parent != w)
		xcb_change_property(x->conn, XCB_PROP_MODE_REPLACE, w->win, XCB_ATOM_WM_TRANSIENT_FOR, XCB_ATOM_WINDOW,
		                    32, 1, &parent->win);
	else
		xcb_delete_property(x->conn, w->win, XCB_ATOM_WM_TRANSIENT_FOR);
	xcb_flush(x->conn);
}

void x11_window_show(struct xwin *w)
{
	xcb_map_window(w->x->conn, w->win);
	xcb_flush(w->x->conn);
}

void x11_window_hide(struct xwin *w)
{
	struct x11 *x = w->x;

	/* ICCCM withdraw: unmap, then tell the window manager */
	xcb_unmap_window(x->conn, w->win);
	{
		xcb_unmap_notify_event_t ev;

		memset(&ev, 0, sizeof(ev));
		ev.response_type = XCB_UNMAP_NOTIFY;
		ev.event = x->screen->root;
		ev.window = w->win;
		ev.from_configure = 0;
		xcb_send_event(x->conn, 0, x->screen->root,
		               XCB_EVENT_MASK_SUBSTRUCTURE_REDIRECT | XCB_EVENT_MASK_SUBSTRUCTURE_NOTIFY, (const char *)&ev);
	}
	xcb_flush(x->conn);
}

void x11_window_resize(struct xwin *w, int width, int height)
{
	uint32_t v[2] = { (uint32_t)width, (uint32_t)height };

	xcb_configure_window(w->x->conn, w->win, XCB_CONFIG_WINDOW_WIDTH | XCB_CONFIG_WINDOW_HEIGHT, v);
}

/* Static gravity: the coordinates are the client area's, so a window manager's title bar does not
 * make the window creep with every move. */
void x11_window_move_by(struct xwin *w, int dx, int dy)
{
	struct x11 *x = w->x;
	xcb_translate_coordinates_reply_t *r;
	xcb_intern_atom_reply_t *a;
	xcb_client_message_event_t e;

	if (!dx && !dy)
		return;
	r = xcb_translate_coordinates_reply(x->conn, xcb_translate_coordinates(x->conn, w->win, x->screen->root, 0, 0),
	                                    NULL);
	a = xcb_intern_atom_reply(x->conn, xcb_intern_atom(x->conn, 0, 22, "_NET_MOVERESIZE_WINDOW"), NULL);
	if (r && a) {
		if (x->wm_name[0]) {
			memset(&e, 0, sizeof(e));
			e.response_type = XCB_CLIENT_MESSAGE;
			e.format = 32;
			e.window = w->win;
			e.type = a->atom;
			e.data.data32[0] = 10u | (1u << 8) | (1u << 9) | (1u << 12);
			e.data.data32[1] = (uint32_t)(r->dst_x + dx);
			e.data.data32[2] = (uint32_t)(r->dst_y + dy);
			xcb_send_event(x->conn, 0, x->screen->root,
			               XCB_EVENT_MASK_SUBSTRUCTURE_REDIRECT | XCB_EVENT_MASK_SUBSTRUCTURE_NOTIFY,
			               (const char *)&e);
		} else {
			uint32_t v[2] = { (uint32_t)(r->dst_x + dx), (uint32_t)(r->dst_y + dy) };

			xcb_configure_window(x->conn, w->win, XCB_CONFIG_WINDOW_X | XCB_CONFIG_WINDOW_Y, v);
		}
	}
	free(r);
	free(a);
}

void x11_window_raise(struct xwin *w)
{
	struct x11 *x = w->x;
	xcb_client_message_event_t ev;

	memset(&ev, 0, sizeof(ev));
	ev.response_type = XCB_CLIENT_MESSAGE;
	ev.format = 32;
	ev.window = w->win;
	ev.type = x->a_net_active_window;
	ev.data.data32[0] = 1;   /* source: application */
	xcb_send_event(x->conn, 0, x->screen->root,
	               XCB_EVENT_MASK_SUBSTRUCTURE_REDIRECT | XCB_EVENT_MASK_SUBSTRUCTURE_NOTIFY, (const char *)&ev);
	xcb_flush(x->conn);
}

static void send_wm_state(struct xwin *w, bool add, xcb_atom_t a1, xcb_atom_t a2)
{
	struct x11 *x = w->x;
	xcb_client_message_event_t ev;

	memset(&ev, 0, sizeof(ev));
	ev.response_type = XCB_CLIENT_MESSAGE;
	ev.format = 32;
	ev.window = w->win;
	ev.type = x->a_net_wm_state;
	ev.data.data32[0] = add ? 1 : 0;
	ev.data.data32[1] = a1;
	ev.data.data32[2] = a2;
	ev.data.data32[3] = 1;   /* source: normal application */
	xcb_send_event(x->conn, 0, x->screen->root,
	               XCB_EVENT_MASK_SUBSTRUCTURE_REDIRECT | XCB_EVENT_MASK_SUBSTRUCTURE_NOTIFY, (const char *)&ev);
}

void x11_window_set_fullscreen(struct xwin *w, bool on)
{
	struct x11 *x = w->x;

	if (w->mapped) {
		send_wm_state(w, on, x->a_fullscreen, 0);
	} else if (on) {
		xcb_change_property(x->conn, XCB_PROP_MODE_REPLACE, w->win, x->a_net_wm_state, XCB_ATOM_ATOM, 32, 1,
		                    &x->a_fullscreen);
		w->fullscreen = true;
	} else {
		xcb_delete_property(x->conn, w->win, x->a_net_wm_state);
		w->fullscreen = false;
	}
	xcb_flush(x->conn);
}

void x11_window_set_maximized(struct xwin *w, bool on)
{
	struct x11 *x = w->x;

	if (w->mapped) {
		send_wm_state(w, on, x->a_max_h, x->a_max_v);
	} else if (on) {
		xcb_atom_t a[2] = { x->a_max_h, x->a_max_v };

		xcb_change_property(x->conn, XCB_PROP_MODE_REPLACE, w->win, x->a_net_wm_state, XCB_ATOM_ATOM, 32, 2, a);
		w->maximized = true;
	} else {
		xcb_delete_property(x->conn, w->win, x->a_net_wm_state);
		w->maximized = false;
	}
	xcb_flush(x->conn);
}

void x11_window_minimize(struct xwin *w)
{
	struct x11 *x = w->x;
	xcb_client_message_event_t ev;

	memset(&ev, 0, sizeof(ev));
	ev.response_type = XCB_CLIENT_MESSAGE;
	ev.format = 32;
	ev.window = w->win;
	ev.type = x->a_wm_change_state;
	ev.data.data32[0] = 3;   /* IconicState */
	xcb_send_event(x->conn, 0, x->screen->root,
	               XCB_EVENT_MASK_SUBSTRUCTURE_REDIRECT | XCB_EVENT_MASK_SUBSTRUCTURE_NOTIFY, (const char *)&ev);
	xcb_flush(x->conn);
}

void x11_update_stacking(struct x11 *x)
{
	xcb_get_property_reply_t *r;
	uint32_t ours[64];
	int ranks[64];
	struct xwin *w;
	size_t n = 0, i;

	if (!x->windows)
		return;
	r = xcb_get_property_reply(x->conn, xcb_get_property(x->conn, 0, x->screen->root, x->a_net_client_list_stacking,
	                                                     XCB_ATOM_WINDOW, 0, 4096), NULL);
	for (w = x->windows; w && n < 64; w = w->next)
		ours[n++] = w->win;
	if (r && r->format == 32) {
		winmap_stack_ranks(xcb_get_property_value(r), (size_t)xcb_get_property_value_length(r) / 4, ours, n, ranks);
	} else {
		for (i = 0; i < n; i++)
			ranks[i] = -1;
	}
	free(r);
	for (w = x->windows, i = 0; w && i < n; w = w->next, i++)
		w->stack = ranks[i];
}

/* ---- events ---------------------------------------------------------------------------- */
static struct xwin *find_win(struct x11 *x, xcb_window_t id)
{
	struct xwin *w;

	for (w = x->windows; w; w = w->next)
		if (w->win == id)
			return w;
	return NULL;
}

static void read_wm_state(struct xwin *w)
{
	struct x11 *x = w->x;
	xcb_get_property_reply_t *r = xcb_get_property_reply(
	    x->conn, xcb_get_property(x->conn, 0, w->win, x->a_net_wm_state, XCB_ATOM_ATOM, 0, 32), NULL);
	bool fs = false, mh = false, mv = false, hid = false;

	if (r && r->format == 32) {
		const xcb_atom_t *a = xcb_get_property_value(r);
		int n = xcb_get_property_value_length(r) / 4, i;

		for (i = 0; i < n; i++) {
			if (a[i] == x->a_fullscreen) fs = true;
			else if (a[i] == x->a_max_h) mh = true;
			else if (a[i] == x->a_max_v) mv = true;
			else if (a[i] == x->a_hidden) hid = true;
		}
	}
	free(r);
	w->fullscreen = fs;
	w->maximized = mh && mv;
	w->minimized = hid;
}

static void copy_back_to_window(struct xwin *w, int rx, int ry, int rw, int rh)
{
	if (rw <= 0 || rh <= 0)
		return;
	xcb_copy_area(w->x->conn, w->back, w->win, w->x->gc, (int16_t)rx, (int16_t)ry, (int16_t)rx, (int16_t)ry,
	              (uint16_t)rw, (uint16_t)rh);
}

int x11_dispatch(struct x11 *x, const struct x11_handler *h)
{
	xcb_generic_event_t *ev;

	if (xcb_connection_has_error(x->conn))
		return -1;
	while ((ev = xcb_poll_for_event(x->conn)) != NULL) {
		uint8_t type = ev->response_type & 0x7f;

		if (xdnd_event(x, ev) || (h->event && h->event(h->data, ev))) {
			free(ev);
			continue;
		}
		switch (type) {
		case 0: {
			xcb_generic_error_t *e = (xcb_generic_error_t *)ev;
			static unsigned int nerr;

			if (++nerr <= 10)
				LOGW("X error: code %u, request %u.%u, resource 0x%x%s", e->error_code, e->major_code,
				     e->minor_code, e->resource_id, nerr == 10 ? " (further X errors are not logged)" : "");
			break;
		}
		case XCB_DESTROY_NOTIFY: {
			struct xwin *w = find_win(x, ((xcb_destroy_notify_event_t *)ev)->window);

			if (w) {
				w->destroyed = true;
				w->pend_destroyed = true;
			}
			break;
		}
		case XCB_EXPOSE: {
			xcb_expose_event_t *e = (xcb_expose_event_t *)ev;
			struct xwin *w = find_win(x, e->window);

			if (w)
				copy_back_to_window(w, e->x, e->y, e->width, e->height);
			break;
		}
		case XCB_CONFIGURE_NOTIFY: {
			xcb_configure_notify_event_t *e = (xcb_configure_notify_event_t *)ev;
			struct xwin *w = find_win(x, e->window);

			if (!w)
				break;
			w->pos_x = e->x;
			w->pos_y = e->y;
			if ((e->width != w->width || e->height != w->height) && e->width > 0 && e->height > 0) {
				create_back(w, e->width, e->height);
				w->width = e->width;
				w->height = e->height;
				w->pend_resized = true;
			}
			break;
		}
		case XCB_MAP_NOTIFY: {
			struct xwin *w = find_win(x, ((xcb_map_notify_event_t *)ev)->window);

			if (w) {
				w->mapped = true;
				w->ever_mapped = true;
				w->pend_state = true;
			}
			break;
		}
		case XCB_UNMAP_NOTIFY: {
			struct xwin *w = find_win(x, ((xcb_unmap_notify_event_t *)ev)->window);

			if (w) {
				w->mapped = false;
				w->pend_state = true;
			}
			break;
		}
		case XCB_FOCUS_IN: {
			struct xwin *w = find_win(x, ((xcb_focus_in_event_t *)ev)->event);

			if (w && !w->focused) {
				w->focused = true;
				w->pend_state = true;
			}
			break;
		}
		case XCB_FOCUS_OUT: {
			struct xwin *w = find_win(x, ((xcb_focus_out_event_t *)ev)->event);

			if (w && w->focused) {
				w->focused = false;
				w->pend_state = true;
			}
			break;
		}
		case XCB_PROPERTY_NOTIFY: {
			xcb_property_notify_event_t *e = (xcb_property_notify_event_t *)ev;
			struct xwin *w = find_win(x, e->window);

			if (w && e->atom == x->a_net_wm_state) {
				bool fs = w->fullscreen, mx = w->maximized, mn = w->minimized;

				read_wm_state(w);
				if (fs != w->fullscreen || mx != w->maximized || mn != w->minimized)
					w->pend_state = true;
			}
			break;
		}
		case XCB_CLIENT_MESSAGE: {
			xcb_client_message_event_t *e = (xcb_client_message_event_t *)ev;
			struct xwin *w = find_win(x, e->window);

			if (w && e->type == x->a_wm_protocols && e->format == 32 && e->data.data32[0] == x->a_wm_delete)
				w->pend_close = true;
			break;
		}
		default:
			break;
		}
		free(ev);
	}
	xcb_flush(x->conn);
	if (xcb_connection_has_error(x->conn))
		return -1;

	/* Hand the collected changes to the owner, one window at a time. A handler may destroy the
	 * window it is called for, so the flags are cleared first and the scan restarts at the head. */
	for (;;) {
		struct xwin *w;
		bool destroyed = false, resized, state, close_req;

		for (w = x->windows; w; w = w->next)
			if (w->pend_destroyed || w->pend_resized || w->pend_state || w->pend_close)
				break;
		if (!w)
			break;
		destroyed = w->pend_destroyed;
		resized = w->pend_resized;
		state = w->pend_state;
		close_req = w->pend_close;
		w->pend_destroyed = w->pend_resized = w->pend_state = w->pend_close = false;
		if (destroyed) {
			if (h->destroyed)
				h->destroyed(h->data, w);
			else
				x11_window_destroy(w);
			continue;
		}
		if (resized && h->resized)
			h->resized(h->data, w);
		if (state && h->state_changed)
			h->state_changed(h->data, w);
		if (close_req && h->close_requested)
			h->close_requested(h->data, w);
	}
	return 0;
}

/* ---- presenting ------------------------------------------------------------------------ */
xcb_shm_seg_t x11_shm_attach(struct x11 *x, int fd)
{
	int d = fcntl(fd, F_DUPFD_CLOEXEC, 3);
	xcb_shm_seg_t seg;
	xcb_generic_error_t *err;

	if (d < 0)
		return 0;
	seg = xcb_generate_id(x->conn);
	err = xcb_request_check(x->conn, xcb_shm_attach_fd_checked(x->conn, seg, d, 1));   /* xcb closes d */
	if (err) {
		LOGD("shm attach_fd failed: X error %u", err->error_code);
		free(err);
		return 0;
	}
	return seg;
}

void x11_shm_detach(struct x11 *x, xcb_shm_seg_t seg)
{
	if (seg)
		xcb_shm_detach(x->conn, seg);
}

static bool clip(struct xwin *w, int buf_w, int buf_h, int *dx, int *dy, int *dw, int *dh)
{
	int x1 = *dx, y1 = *dy, x2 = *dx + *dw, y2 = *dy + *dh;

	if (x1 < 0) x1 = 0;
	if (y1 < 0) y1 = 0;
	if (x2 > buf_w) x2 = buf_w;
	if (y2 > buf_h) y2 = buf_h;
	if (x2 > w->width) x2 = w->width;
	if (y2 > w->height) y2 = w->height;
	if (x2 <= x1 || y2 <= y1)
		return false;
	*dx = x1;
	*dy = y1;
	*dw = x2 - x1;
	*dh = y2 - y1;
	return true;
}

int x11_present_shm(struct xwin *w, xcb_shm_seg_t seg, uint32_t offset, int stride, int buf_w, int buf_h,
                    int dx, int dy, int dw, int dh)
{
	struct x11 *x = w->x;

	if (stride % 4 != 0)
		return -1;
	if (!clip(w, buf_w, buf_h, &dx, &dy, &dw, &dh))
		return 0;
	xcb_shm_put_image(x->conn, w->back, x->gc, (uint16_t)(stride / 4), (uint16_t)buf_h, (uint16_t)dx,
	                  (uint16_t)dy, (uint16_t)dw, (uint16_t)dh, (int16_t)dx, (int16_t)dy, x->depth,
	                  XCB_IMAGE_FORMAT_Z_PIXMAP, 0, seg, offset);
	copy_back_to_window(w, dx, dy, dw, dh);
	return dw * dh * 4;
}

/* Kept out of line so that no local of the caller lives across sigsetjmp() (-Wclobbered). */
static __attribute__((noinline)) int copy_rows_guarded(uint8_t *stage, const uint8_t *base, int stride,
                                                       bool contiguous, int dx, int sy, int dw, int n,
                                                       size_t len)
{
	if (sigsetjmp(bus_jmp, 1) != 0) {
		bus_guard = 0;
		return -1;
	}
	bus_guard = 1;
	if (contiguous) {
		memcpy(stage, base + (size_t)sy * (size_t)stride, len);
	} else {
		for (int r = 0; r < n; r++)
			memcpy(stage + (size_t)r * (size_t)dw * 4,
			       base + (size_t)(sy + r) * (size_t)stride + (size_t)dx * 4, (size_t)dw * 4);
	}
	bus_guard = 0;
	return 0;
}

int x11_present_put(struct xwin *w, const uint8_t *base, int stride, int buf_w, int buf_h,
                    int dx, int dy, int dw, int dh)
{
	struct x11 *x = w->x;
	static uint8_t *stage;
	int rows, y, total = 0;
	bool contiguous;

	if (!clip(w, buf_w, buf_h, &dx, &dy, &dw, &dh))
		return 0;
	if (!stage) {
		stage = malloc(STAGE_BYTES);
		if (!stage)
			return -1;
	}
	/* Rows are copied to a private staging buffer first, under the SIGBUS guard: a half-copied
	 * request inside xcb's output buffer would corrupt the whole X connection. */
	contiguous = (dx == 0 && stride == dw * 4);
	rows = contiguous ? (int)(STAGE_BYTES / ((size_t)dw * 4)) : 1;
	if (rows < 1)
		return -1;
	{
		uint32_t cap = x->max_request_bytes > 64 ? x->max_request_bytes - 64 : 0;
		int by_req = (int)(cap / ((size_t)dw * 4));

		if (by_req < 1)
			return -1;
		if (rows > by_req)
			rows = by_req;
	}
	for (y = 0; y < dh; y += rows) {
		int n = dh - y < rows ? dh - y : rows;
		size_t len = (size_t)dw * 4 * (size_t)n;

		if (copy_rows_guarded(stage, base, stride, contiguous, dx, dy + y, dw, n, len) < 0)
			return -1;   /* client truncated its pool */
		xcb_put_image(x->conn, XCB_IMAGE_FORMAT_Z_PIXMAP, w->back, x->gc, (uint16_t)dw, (uint16_t)n,
		              (int16_t)dx, (int16_t)(dy + y), 0, x->depth, (uint32_t)len, stage);
		total += (int)len;
	}
	copy_back_to_window(w, dx, dy, dw, dh);
	return total;
}

unsigned int x11_fence(struct x11 *x)
{
	xcb_get_input_focus_cookie_t c = xcb_get_input_focus(x->conn);

	xcb_flush(x->conn);
	return c.sequence;
}

bool x11_fence_done(struct x11 *x, unsigned int seq)
{
	void *reply = NULL;
	xcb_generic_error_t *err = NULL;

	if (xcb_poll_for_reply(x->conn, seq, &reply, &err)) {
		free(reply);
		free(err);
		return true;
	}
	return false;
}

/* ---- probe ----------------------------------------------------------------------------- */
void x11_print_probe(const struct x11 *x)
{
	printf("{\n");
	printf("  \"bridge_version\": \"%s\",\n", ANDROIX_BRIDGE_VERSION);
	printf("  \"display\": \"%s\",\n", x->display_name);
	printf("  \"screen_width\": %d,\n  \"screen_height\": %d,\n", x->screen_w, x->screen_h);
	printf("  \"screen_mm_width\": %d,\n  \"screen_mm_height\": %d,\n", x->screen_mm_w, x->screen_mm_h);
	printf("  \"dpi\": %.1f,\n  \"dpi_source\": \"%s\",\n", x->dpi, x->dpi_source);
	printf("  \"refresh_hz\": %.2f,\n", x->refresh_hz);
	printf("  \"depth\": %d,\n", x->depth);
	printf("  \"mit_shm\": {\"present\": %s, \"version\": \"%u.%u\", \"fd_passing_version\": %s},\n",
	       x->has_shm ? "true" : "false", x->shm_major, x->shm_minor,
	       (x->has_shm && (x->shm_major > 1 || x->shm_minor >= 2)) ? "true" : "false");
	printf("  \"randr\": %s,\n", x->has_randr ? "true" : "false");
	printf("  \"window_manager\": \"%s\",\n", x->wm_name);
	printf("  \"max_request_bytes\": %u\n", x->max_request_bytes);
	printf("}\n");
}
