/* SPDX-License-Identifier: GPL-3.0-or-later
 *
 * Phase 7: the clipboard of Android (wl_data_device, newer images) <-> the X11 CLIPBOARD. Text only:
 * that is all the image's clipboard interface carries.
 *
 * Android -> X11: what Android puts on its selection is read at once and owned on CLIPBOARD.
 * X11 -> Android: read when an Android window gets the keyboard, which is also the moment a Wayland
 * compositor hands a client the selection.
 *
 * (Older images do not use wl_data_device for this; the session's clipboard service serves them,
 * tools/services/clipboard_manager.py.)
 */
#ifndef ANDROIX_CLIPSYNC_H
#define ANDROIX_CLIPSYNC_H

#include <stdbool.h>
#include <stdint.h>
#include <wayland-server.h>
#include <xcb/xcb.h>

#include "inputmap.h"   /* enum clip_mode */

#define CLIP_TEXT_MAX (1024 * 1024)

struct clipsync;

struct clipsync_host {
	void *data;
	struct wl_list *devices;                            /* the wl_data_device resources */
	struct wl_client *(*focused_client)(void *data);    /* who has the keyboard, or NULL */
};

struct clipsync *clipsync_create(struct wl_event_loop *loop, xcb_connection_t *c, xcb_window_t root,
                                 const struct clipsync_host *host, enum clip_mode mode);
/* after the clients are gone, before the event loop and the X connection are */
void clipsync_destroy(struct clipsync *s);
void clipsync_set_mode(struct clipsync *s, enum clip_mode mode);

/* Wayland side */
void clipsync_new_source(struct clipsync *s, struct wl_client *c, int version, uint32_t id);
void clipsync_android_selection(struct clipsync *s, struct wl_resource *source);
void clipsync_device_added(struct clipsync *s);

/* X side */
void clipsync_sync(struct clipsync *s);              /* an Android window has the keyboard */
bool clipsync_event(struct clipsync *s, const xcb_generic_event_t *ev);      /* true: consumed */
/* input.c offered typed text as a selection: ignore its echo and give Android the real clipboard back */
void clipsync_note_typed(struct clipsync *s, const char *text);

void clipsync_counts(const struct clipsync *s, unsigned long *to_android, unsigned long *to_host);

#endif
