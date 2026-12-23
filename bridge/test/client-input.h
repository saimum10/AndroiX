/* SPDX-License-Identifier: GPL-3.0-or-later
 * The input side of androix-test-client (--log-input): behaves like the image's hwcomposer and
 * prints one "EV ..." line per event. */
#ifndef ANDROIX_CLIENT_INPUT_H
#define ANDROIX_CLIENT_INPUT_H

#include <stdbool.h>
#include <stdint.h>
#include <wayland-client.h>

void cin_global(struct wl_registry *reg, uint32_t name, const char *iface, uint32_t version);
void cin_start(struct wl_display *display);                       /* after the globals are known */
void cin_lock_pointer(struct wl_surface *surface, bool lock);

#endif
