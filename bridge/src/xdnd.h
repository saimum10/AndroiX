/* SPDX-License-Identifier: GPL-3.0-or-later
 * AndroiX (Phase 4): drop target (XDND) for the bridge's windows. Dropped files are handed to
 * `androix drop`; the bridge itself never opens them. */
#ifndef ANDROIX_XDND_H
#define ANDROIX_XDND_H

#include <stdbool.h>
#include <xcb/xcb.h>

struct x11;

void xdnd_init(struct x11 *x);                               /* after intern_all() */
void xdnd_advertise(struct x11 *x, xcb_window_t win);        /* every new top level window */
bool xdnd_event(struct x11 *x, xcb_generic_event_t *ev);     /* true: it was a drag and drop event */

#endif
