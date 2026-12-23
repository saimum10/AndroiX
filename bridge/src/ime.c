/* SPDX-License-Identifier: GPL-3.0-or-later */
#include "ime.h"
#include "bridge.h"

#include <stdlib.h>

#ifdef HAVE_XIM
#include <xcb-imdkit/encoding.h>
#include <xcb-imdkit/imclient.h>
#include <xcb-imdkit/ximproto.h>
#include <xkbcommon/xkbcommon.h>

#include "inputmap.h"

#define IME_MAX_IC 64

struct ime {
	xcb_xim_t *im;
	xcb_connection_t *conn;
	struct ime_callbacks cb;
	bool open;
	struct { xcb_window_t win; xcb_xic_t ic; bool ready; } ic[IME_MAX_IC];
	xcb_window_t focus;
	bool creating;
	xcb_window_t creating_win;
};

static int find_ic(const struct ime *m, xcb_window_t win)
{
	int i;

	for (i = 0; i < IME_MAX_IC; i++)
		if (m->ic[i].win == win && m->ic[i].ready)
			return i;
	return -1;
}

static void want_ic(struct ime *m);

static void ic_created(xcb_xim_t *im, xcb_xic_t ic, void *data)
{
	struct ime *m = data;
	int i;

	m->creating = false;
	if (!ic)
		return;
	for (i = 0; i < IME_MAX_IC; i++)
		if (!m->ic[i].ready)
			break;
	if (i == IME_MAX_IC || m->creating_win == XCB_NONE) {
		xcb_xim_destroy_ic(im, ic, NULL, NULL);
		return;
	}
	m->ic[i].win = m->creating_win;
	m->ic[i].ic = ic;
	m->ic[i].ready = true;
	if (m->focus == m->creating_win)
		xcb_xim_set_ic_focus(im, ic);
	else
		want_ic(m);
}

/* one input context per window, created on first focus */
static void want_ic(struct ime *m)
{
	uint32_t style = XCB_IM_PreeditNothing | XCB_IM_StatusNothing;

	if (!m->open || m->creating || m->focus == XCB_NONE || find_ic(m, m->focus) >= 0)
		return;
	m->creating = true;
	m->creating_win = m->focus;
	if (!xcb_xim_create_ic(m->im, ic_created, m, XCB_XIM_XNInputStyle, &style, XCB_XIM_XNClientWindow,
	                       &m->creating_win, XCB_XIM_XNFocusWindow, &m->creating_win, NULL))
		m->creating = false;
}

static void on_open(xcb_xim_t *im, void *data)
{
	struct ime *m = data;

	(void)im;
	m->open = true;
	LOGI("connected to the host input method (XIM)");
	want_ic(m);
}

static void on_disconnected(xcb_xim_t *im, void *data)
{
	struct ime *m = data;
	int i;

	(void)im;
	m->open = false;
	m->creating = false;
	for (i = 0; i < IME_MAX_IC; i++)
		m->ic[i].ready = false;
	LOGW("the host input method went away; typing continues without it");
	xcb_xim_open(m->im, on_open, true, m);
}

static void on_commit(xcb_xim_t *im, xcb_xic_t ic, uint32_t flag, char *str, uint32_t length, uint32_t *keysym,
                      size_t n_keysym, void *data)
{
	struct ime *m = data;

	(void)ic;
	if ((flag & XCB_XIM_LOOKUP_CHARS) && str && length) {
		if (xcb_xim_get_encoding(im) == XCB_XIM_UTF8_STRING) {
			m->cb.commit(m->cb.data, str, length);
		} else {
			size_t n = 0;
			char *u = xcb_compound_text_to_utf8(str, length, &n);

			if (u) {
				m->cb.commit(m->cb.data, u, n);
				free(u);
			}
		}
	} else if ((flag & XCB_XIM_LOOKUP_KEYSYM) && keysym && n_keysym) {
		uint32_t cp = xkb_keysym_to_utf32(keysym[0]);
		char u[4];
		int n = cp ? utf8_encode(cp, u) : 0;

		if (n)
			m->cb.commit(m->cb.data, u, (size_t)n);
	}
}

static void on_forward(xcb_xim_t *im, xcb_xic_t ic, xcb_key_press_event_t *ev, void *data)
{
	struct ime *m = data;

	(void)im; (void)ic;
	m->cb.forward(m->cb.data, ev);
}

static const xcb_xim_im_callback callbacks = {
	.forward_event = on_forward,
	.commit_string = on_commit,
	.disconnected = on_disconnected,
};

struct ime *ime_create(xcb_connection_t *conn, int screen, const struct ime_callbacks *cb)
{
	static bool ct_init;
	struct ime *m = calloc(1, sizeof(*m));

	if (!m)
		return NULL;
	if (!ct_init) {
		xcb_compound_text_init();
		ct_init = true;
	}
	m->conn = conn;
	m->cb = *cb;
	m->im = xcb_xim_create(conn, screen, NULL);   /* NULL: take the server name from $XMODIFIERS */
	if (!m->im) {
		free(m);
		return NULL;
	}
	xcb_xim_set_im_callback(m->im, &callbacks, m);
	xcb_xim_set_use_utf8_string(m->im, true);
	xcb_xim_set_use_compound_text(m->im, true);
	xcb_xim_open(m->im, on_open, true, m);       /* auto_connect: also picks up an IM started later */
	return m;
}

void ime_destroy(struct ime *m)
{
	if (!m)
		return;
	xcb_xim_close(m->im);
	xcb_xim_destroy(m->im);
	free(m);
}

bool ime_filter(struct ime *m, xcb_generic_event_t *ev)
{
	return m && xcb_xim_filter_event(m->im, ev);
}

void ime_focus(struct ime *m, xcb_window_t win)
{
	int i;

	if (!m || m->focus == win)
		return;
	i = find_ic(m, m->focus);
	if (m->open && i >= 0)
		xcb_xim_unset_ic_focus(m->im, m->ic[i].ic);
	m->focus = win;
	i = find_ic(m, win);
	if (m->open && i >= 0)
		xcb_xim_set_ic_focus(m->im, m->ic[i].ic);
	else
		want_ic(m);
}

void ime_window_gone(struct ime *m, xcb_window_t win)
{
	int i;

	if (!m)
		return;
	i = find_ic(m, win);
	if (i >= 0) {
		if (m->open)
			xcb_xim_destroy_ic(m->im, m->ic[i].ic, NULL, NULL);
		m->ic[i].ready = false;
	}
	if (m->creating_win == win)
		m->creating_win = XCB_NONE;
	if (m->focus == win)
		m->focus = XCB_NONE;
}

bool ime_key(struct ime *m, xcb_key_press_event_t *ev)
{
	int i;

	if (!m || !m->open)
		return false;
	i = find_ic(m, m->focus);
	if (i < 0)
		return false;
	return xcb_xim_forward_event(m->im, m->ic[i].ic, ev);
}

bool ime_ready(const struct ime *m)
{
	return m && m->open;
}

#else /* built without xcb-imdkit: no host IME, everything else works */

struct ime *ime_create(xcb_connection_t *c, int s, const struct ime_callbacks *cb)
{ (void)c; (void)s; (void)cb; LOGW("built without xcb-imdkit: host input methods are not used"); return NULL; }
void ime_destroy(struct ime *m) { (void)m; }
bool ime_filter(struct ime *m, xcb_generic_event_t *ev) { (void)m; (void)ev; return false; }
void ime_focus(struct ime *m, xcb_window_t w) { (void)m; (void)w; }
void ime_window_gone(struct ime *m, xcb_window_t w) { (void)m; (void)w; }
bool ime_key(struct ime *m, xcb_key_press_event_t *ev) { (void)m; (void)ev; return false; }
bool ime_ready(const struct ime *m) { (void)m; return false; }
#endif
