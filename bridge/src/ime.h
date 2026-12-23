/* SPDX-License-Identifier: GPL-3.0-or-later
 * Phase 6: client of the host input method (XIM: IBus, Fcitx...), so that Bangla and other composed
 * text typed with a host IME reaches Android. Built only when xcb-imdkit is available. */
#ifndef ANDROIX_IME_H
#define ANDROIX_IME_H

#include <stdbool.h>
#include <xcb/xcb.h>

struct ime;
struct ime_callbacks {
	void *data;
	void (*commit)(void *data, const char *utf8, size_t len);   /* composed text */
	void (*forward)(void *data, xcb_key_press_event_t *ev);    /* a key the IM did not use */
};

struct ime *ime_create(xcb_connection_t *conn, int screen, const struct ime_callbacks *cb);
void ime_destroy(struct ime *m);
bool ime_filter(struct ime *m, xcb_generic_event_t *ev);      /* true: protocol traffic, consumed */
void ime_focus(struct ime *m, xcb_window_t win);              /* XCB_NONE: focus lost */
void ime_window_gone(struct ime *m, xcb_window_t win);
bool ime_key(struct ime *m, xcb_key_press_event_t *ev);       /* false: no IM, handle it yourself */
bool ime_ready(const struct ime *m);

#endif
