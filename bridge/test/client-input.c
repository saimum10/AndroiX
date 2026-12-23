/* SPDX-License-Identifier: GPL-3.0-or-later */
#define _GNU_SOURCE
#include "client-input.h"

#include <stdio.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>
#include <xkbcommon/xkbcommon.h>

#include "pointer-constraints-unstable-v1-client-protocol.h"
#include "relative-pointer-unstable-v1-client-protocol.h"

static struct wl_display *dpy;
static struct wl_seat *seat;
static struct wl_pointer *pointer;
static struct wl_keyboard *keyboard;
static struct wl_touch *touch;
static struct wl_data_device_manager *ddm;
static struct wl_data_device *device;
static struct zwp_pointer_constraints_v1 *constraints;
static struct zwp_relative_pointer_manager_v1 *relmgr;
static struct zwp_locked_pointer_v1 *lock;
static struct zwp_relative_pointer_v1 *relptr;

#define EV(...) do { printf("EV " __VA_ARGS__); putchar('\n'); fflush(stdout); } while (0)
#define D(v) wl_fixed_to_double(v)

/* ---- keyboard ---------------------------------------------------------------------------- */
static void k_keymap(void *d, struct wl_keyboard *k, uint32_t format, int32_t fd, uint32_t size)
{
	/* exactly what the hwcomposer does with it */
	char *map = size > 1 ? mmap(NULL, size - 1, PROT_READ, MAP_PRIVATE, fd, 0) : MAP_FAILED;

	(void)d; (void)k;
	if (format == WL_KEYBOARD_KEYMAP_FORMAT_XKB_V1 && map != MAP_FAILED) {
		struct xkb_context *c = xkb_context_new(XKB_CONTEXT_NO_DEFAULT_INCLUDES);
		struct xkb_keymap *km = xkb_keymap_new_from_buffer(c, map, size - 1, XKB_KEYMAP_FORMAT_TEXT_V1, 0);
		const char *name = km ? xkb_keymap_layout_get_name(km, 0) : NULL;

		EV("keymap %s", name ? name : "INVALID");
		xkb_keymap_unref(km);
		xkb_context_unref(c);
		munmap(map, size - 1);
	} else {
		EV("keymap INVALID");
	}
	close(fd);
}
static void k_enter(void *d, struct wl_keyboard *k, uint32_t s, struct wl_surface *sf, struct wl_array *keys)
{ (void)d; (void)k; (void)s; (void)sf; (void)keys; EV("kbd-enter"); }
static void k_leave(void *d, struct wl_keyboard *k, uint32_t s, struct wl_surface *sf)
{ (void)d; (void)k; (void)s; (void)sf; EV("kbd-leave"); }
static void k_key(void *d, struct wl_keyboard *k, uint32_t s, uint32_t t, uint32_t key, uint32_t state)
{ (void)d; (void)k; (void)s; (void)t; EV("key %u %u", key, state); }
static void k_mods(void *d, struct wl_keyboard *k, uint32_t s, uint32_t a, uint32_t b, uint32_t c, uint32_t g)
{ (void)d; (void)k; (void)s; (void)a; (void)b; (void)c; (void)g; }
static void k_repeat(void *d, struct wl_keyboard *k, int32_t r, int32_t delay) { (void)d; (void)k; (void)r; (void)delay; }
static const struct wl_keyboard_listener k_listener = { k_keymap, k_enter, k_leave, k_key, k_mods, k_repeat };

/* ---- pointer ----------------------------------------------------------------------------- */
static void p_enter(void *d, struct wl_pointer *p, uint32_t s, struct wl_surface *sf, wl_fixed_t x, wl_fixed_t y)
{ (void)d; (void)sf; EV("ptr-enter %.0f %.0f", D(x), D(y)); wl_pointer_set_cursor(p, s, NULL, 0, 0); }
static void p_leave(void *d, struct wl_pointer *p, uint32_t s, struct wl_surface *sf)
{ (void)d; (void)p; (void)s; (void)sf; EV("ptr-leave"); }
static void p_motion(void *d, struct wl_pointer *p, uint32_t t, wl_fixed_t x, wl_fixed_t y)
{ (void)d; (void)p; (void)t; EV("motion %.0f %.0f", D(x), D(y)); }
static void p_button(void *d, struct wl_pointer *p, uint32_t s, uint32_t t, uint32_t b, uint32_t state)
{ (void)d; (void)p; (void)s; (void)t; EV("button %u %u", b, state); }
static void p_axis(void *d, struct wl_pointer *p, uint32_t t, uint32_t axis, wl_fixed_t v)
{ (void)d; (void)p; (void)t; EV("axis %u %.0f", axis, D(v)); }
static void p_frame(void *d, struct wl_pointer *p) { (void)d; (void)p; }
static void p_source(void *d, struct wl_pointer *p, uint32_t s) { (void)d; (void)p; EV("axis-source %u", s); }
static void p_stop(void *d, struct wl_pointer *p, uint32_t t, uint32_t a) { (void)d; (void)p; (void)t; (void)a; }
static void p_discrete(void *d, struct wl_pointer *p, uint32_t a, int32_t v) { (void)d; (void)p; EV("axis-discrete %u %d", a, v); }
static const struct wl_pointer_listener p_listener = {
	.enter = p_enter, .leave = p_leave, .motion = p_motion, .button = p_button, .axis = p_axis, .frame = p_frame,
	.axis_source = p_source, .axis_stop = p_stop, .axis_discrete = p_discrete,
};

/* ---- touch ------------------------------------------------------------------------------- */
static void t_down(void *d, struct wl_touch *t, uint32_t s, uint32_t tm, struct wl_surface *sf, int32_t id,
                   wl_fixed_t x, wl_fixed_t y)
{ (void)d; (void)t; (void)s; (void)tm; (void)sf; (void)id; EV("touch-down %.0f %.0f", D(x), D(y)); }
static void t_up(void *d, struct wl_touch *t, uint32_t s, uint32_t tm, int32_t id)
{ (void)d; (void)t; (void)s; (void)tm; (void)id; EV("touch-up"); }
static void t_motion(void *d, struct wl_touch *t, uint32_t tm, int32_t id, wl_fixed_t x, wl_fixed_t y)
{ (void)d; (void)t; (void)tm; (void)id; EV("touch-motion %.0f %.0f", D(x), D(y)); }
static void t_frame(void *d, struct wl_touch *t) { (void)d; (void)t; }
static void t_cancel(void *d, struct wl_touch *t) { (void)d; (void)t; EV("touch-cancel"); }
static const struct wl_touch_listener t_listener = { .down = t_down, .up = t_up, .motion = t_motion,
	.frame = t_frame, .cancel = t_cancel };

/* ---- clipboard (read at once, like WaydroidClipboard) ------------------------------------ */
static void o_offer(void *d, struct wl_data_offer *o, const char *mime) { (void)d; (void)o; (void)mime; }
static void o_actions(void *d, struct wl_data_offer *o, uint32_t a) { (void)d; (void)o; (void)a; }
static const struct wl_data_offer_listener o_listener = { .offer = o_offer, .source_actions = o_actions,
	.action = o_actions };
static void dv_offer(void *d, struct wl_data_device *dv, struct wl_data_offer *o)
{ (void)d; (void)dv; wl_data_offer_add_listener(o, &o_listener, NULL); }
static void dv_selection(void *d, struct wl_data_device *dv, struct wl_data_offer *o)
{
	char buf[8192];
	size_t len = 0;
	ssize_t n;
	int fds[2];

	(void)d; (void)dv;
	if (!o || pipe(fds) != 0)
		return;
	wl_data_offer_receive(o, "text/plain;charset=utf-8", fds[1]);
	close(fds[1]);
	wl_display_roundtrip(dpy);
	while (len < sizeof(buf) - 1 && (n = read(fds[0], buf + len, sizeof(buf) - 1 - len)) > 0)
		len += (size_t)n;
	close(fds[0]);
	buf[len] = '\0';
	wl_data_offer_destroy(o);
	EV("clipboard %s", buf);
}
static void dv_enter(void *d, struct wl_data_device *dv, uint32_t s, struct wl_surface *sf, wl_fixed_t x, wl_fixed_t y,
                     struct wl_data_offer *o)
{ (void)d; (void)dv; (void)s; (void)sf; (void)x; (void)y; (void)o; }
static void dv_leave(void *d, struct wl_data_device *dv) { (void)d; (void)dv; }
static void dv_motion(void *d, struct wl_data_device *dv, uint32_t t, wl_fixed_t x, wl_fixed_t y)
{ (void)d; (void)dv; (void)t; (void)x; (void)y; }
static const struct wl_data_device_listener dv_listener = { dv_offer, dv_enter, dv_leave, dv_motion, dv_leave,
	dv_selection };

/* ---- capture ----------------------------------------------------------------------------- */
static void l_locked(void *d, struct zwp_locked_pointer_v1 *l) { (void)d; (void)l; EV("locked"); }
static void l_unlocked(void *d, struct zwp_locked_pointer_v1 *l) { (void)d; (void)l; EV("unlocked"); }
static const struct zwp_locked_pointer_v1_listener l_listener = { l_locked, l_unlocked };
static void r_motion(void *d, struct zwp_relative_pointer_v1 *r, uint32_t hi, uint32_t lo, wl_fixed_t dx, wl_fixed_t dy,
                     wl_fixed_t udx, wl_fixed_t udy)
{ (void)d; (void)r; (void)hi; (void)lo; (void)udx; (void)udy; EV("rel %.0f %.0f", D(dx), D(dy)); }
static const struct zwp_relative_pointer_v1_listener r_listener = { r_motion };

void cin_lock_pointer(struct wl_surface *surface, bool on)
{
	if (on && !lock && constraints && relmgr && pointer) {
		lock = zwp_pointer_constraints_v1_lock_pointer(constraints, surface, pointer, NULL,
		                                               ZWP_POINTER_CONSTRAINTS_V1_LIFETIME_PERSISTENT);
		zwp_locked_pointer_v1_add_listener(lock, &l_listener, NULL);
		relptr = zwp_relative_pointer_manager_v1_get_relative_pointer(relmgr, pointer);
		zwp_relative_pointer_v1_add_listener(relptr, &r_listener, NULL);
	} else if (!on && lock) {
		zwp_locked_pointer_v1_destroy(lock);
		zwp_relative_pointer_v1_destroy(relptr);
		lock = NULL;
		EV("lock-released-by-app");
	}
}

void cin_global(struct wl_registry *reg, uint32_t name, const char *iface, uint32_t ver)
{
	if (!strcmp(iface, "wl_seat"))
		seat = wl_registry_bind(reg, name, &wl_seat_interface, ver < 5 ? ver : 5);
	else if (!strcmp(iface, "wl_data_device_manager"))
		ddm = wl_registry_bind(reg, name, &wl_data_device_manager_interface, ver < 3 ? ver : 3);
	else if (!strcmp(iface, "zwp_pointer_constraints_v1"))
		constraints = wl_registry_bind(reg, name, &zwp_pointer_constraints_v1_interface, 1);
	else if (!strcmp(iface, "zwp_relative_pointer_manager_v1"))
		relmgr = wl_registry_bind(reg, name, &zwp_relative_pointer_manager_v1_interface, 1);
}

void cin_start(struct wl_display *display)
{
	dpy = display;
	if (!seat) {
		EV("no-seat");
		return;
	}
	pointer = wl_seat_get_pointer(seat);
	wl_pointer_add_listener(pointer, &p_listener, NULL);
	keyboard = wl_seat_get_keyboard(seat);
	wl_keyboard_add_listener(keyboard, &k_listener, NULL);
	touch = wl_seat_get_touch(seat);
	wl_touch_add_listener(touch, &t_listener, NULL);
	if (ddm) {
		device = wl_data_device_manager_get_data_device(ddm, seat);
		wl_data_device_add_listener(device, &dv_listener, NULL);
	}
}
