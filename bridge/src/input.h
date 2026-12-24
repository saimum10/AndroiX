/* SPDX-License-Identifier: GPL-3.0-or-later
 * Phase 6: keyboard, mouse, touch, pointer capture and Unicode text, X11 -> Wayland. */
#ifndef ANDROIX_INPUT_H
#define ANDROIX_INPUT_H

#include <wayland-server.h>

#include "bridge.h"

struct input;

struct input_host {
	void *data;
	/* the toplevel surface shown in an X window (NULL: none yet) and its buffer scale */
	struct wl_resource *(*surface_of)(void *data, struct xwin *w, int *scale);
	/* composed multi-window toplevels: pointer and touch go to the layer under them */
	bool (*to_display)(void *data, struct xwin *w, double x, double y, double *gx, double *gy, double *zoom);
	struct wl_resource *(*layer_at)(void *data, struct xwin *w, double gx, double gy);
	void (*origin)(void *data, struct wl_resource *layer, int *x, int *y);
};

/* Registers wl_seat, wl_data_device_manager, pointer constraints and relative pointer globals. */
struct input *input_create(struct wl_display *d, struct x11 *x, const struct options *o, const struct input_host *h);
void input_destroy(struct input *in);
bool input_x_event(struct input *in, xcb_generic_event_t *ev);       /* true: consumed */
void input_surface_gone(struct input *in, struct wl_resource *surface);
void input_window_gone(struct input *in, struct xwin *w);
void input_refresh(struct input *in);                                /* a window got (or lost) its surface */
void input_write_json(const struct input *in, FILE *f);              /* one JSON object */

#endif
