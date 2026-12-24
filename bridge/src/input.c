/* SPDX-License-Identifier: GPL-3.0-or-later
 *
 * Phase 6: input. X11 events of the bridge's windows become the Wayland input of Android.
 *
 * What the image does with it (Waydroid's hwcomposer, android_hardware_waydroid/hwcomposer):
 *  - wl_keyboard.key: the raw evdev code is written to Android's input pipe; Android's own layout
 *    turns it into a character. wl_keyboard.enter selects the focused task.
 *  - wl_pointer / wl_touch: written to the mouse / touchscreen pipes. Wheel = value/10 clicks.
 *  - pointer capture: the app asks, the hwcomposer locks the pointer (zwp_pointer_constraints) and
 *    reads zwp_relative_pointer.
 *  - wl_data_device selection: read at once into Android's clipboard (newer images). Copy and paste
 *    between Android and X11 over the same interface is clipsync.c (Phase 7).
 *
 * Unicode text (a host IME, or a layout such as Bangla) cannot be expressed as key codes, so it is
 * put on the clipboard and pasted with Ctrl+V. Keys typed meanwhile wait in the same queue, so that
 * the order of the typing is kept.
 */
#define _GNU_SOURCE
#include "input.h"
#include "clipsync.h"
#include "ime.h"
#include "inputmap.h"

#include <errno.h>
#include <fcntl.h>
#include <linux/input-event-codes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>

#include <xcb/xkb.h>
#include <xkbcommon/xkbcommon.h>
#include <xkbcommon/xkbcommon-x11.h>

#include "pointer-constraints-unstable-v1-server-protocol.h"
#include "relative-pointer-unstable-v1-server-protocol.h"

#define HWC_KEY_LIMIT 239     /* the hwcomposer keeps 239 key states and rejects higher codes */
#define TEXT_MAX 4096
#define QUEUE_MAX 1024
#define SCROLL_STEP 10        /* the hwcomposer turns value/10 into wheel clicks */

enum item_kind { IT_KEY, IT_TAP, IT_TEXT };
struct item {
	struct wl_list link;
	enum item_kind kind;
	uint32_t code, mod;       /* IT_KEY: code, mod = pressed; IT_TAP: code with optional modifier */
	char *text;
};

enum q_state { Q_IDLE, Q_WAIT_READ, Q_WAIT_KEY, Q_WAIT_SAVE, Q_WAIT_X };

struct lock {
	struct input *in;
	struct wl_resource *surface;
};

static struct wl_resource *lock_surface(struct wl_resource *r)
{
	return ((struct lock *)wl_resource_get_user_data(r))->surface;
}

struct input {
	struct wl_display *display;
	struct x11 *x;
	struct input_host host;
	struct input_cfg cfg;

	struct wl_list pointers, keyboards, touches, devices, locks, relptrs;
	struct wl_global *globals[4];

	struct xkb_context *xkb;
	struct xkb_keymap *keymap;
	struct xkb_state *state;
	int keymap_fd;
	uint32_t keymap_size;
	char *keymap_text;
	int32_t kbd_device;
	uint8_t xkb_event;

	struct xwin *focus, *last_focus;
	bool remote;                              /* a control command types without X focus */
	struct wl_resource *kbd_surface, *ptr_surface, *touch_surface;
	double last_gx, last_gy, press_gx, press_gy;   /* composed windows, display coordinates */
	int press_rx, press_ry;
	struct xwin *ptr_win;
	uint8_t down[256];                        /* evdev keys held, as far as the typing goes */
	uint8_t sent[256];                        /* evdev keys held, as Android has been told */
	uint8_t swallow[256], textkey[256];       /* X keycodes whose release is not forwarded */
	uint32_t buttons;                         /* bit n: X button n was delivered as pressed */
	bool touch_down;

	/* game mode: mapped keys are virtual fingers (gamemap.c), never keys */
	bool game_on;
	struct game_state game;
	struct xwin *game_win;
	struct wl_resource *game_surface[GAME_FINGERS];
	bool look;                                /* the capture drags the camera (game mode) */
	struct wl_event_source *look_timer;       /* lifts the camera finger when the mouse rests */

	bool captured, capture_released, warp_pending, cap_fresh;
	struct xwin *cap_win;
	int cap_cx, cap_cy, cap_x, cap_y;
	uint16_t warp_seq;
	xcb_cursor_t blank;

	struct ime *ime;
	struct clipsync *clip;

	struct wl_list queue;
	int n_queued;
	enum q_state q;
	struct wl_event_source *timer;
	uint64_t settle_until, restore_at;
	uint32_t offer_gen;
	char *pasting;                            /* the text being delivered */

	xcb_window_t sel_win;
	xcb_atom_t a_clipboard, a_utf8, a_targets, a_text_utf8, a_prop, a_incr;
	bool own_sel, have_saved, sel_typed;
	char *saved, *serving;

	int ctl_fd;
	char ctl_path[108];
	struct wl_event_source *ctl_src;

	unsigned long n_keys, n_buttons, n_texts, n_text_failed;
};

static void pump(struct input *in);
static void capture_update(struct input *in);
static void kbd_sync(struct input *in);
static void game_release(struct input *in);
static void game_set(struct input *in, bool on);
static void game_send(void *data, int id, enum game_phase phase, double fx, double fy);
static void release_buttons(struct input *in);
static void pointer_leave(struct input *in);
static int look_timer_cb(void *data);

static uint32_t next_serial(struct input *in) { return wl_display_next_serial(in->display); }

#define LOOK_IDLE_MS 300

#define for_client_res(r, list, surface) \
	wl_resource_for_each(r, list) \
		if (wl_resource_get_client(r) == wl_resource_get_client(surface))

static struct wl_resource *surface_of(struct input *in, struct xwin *w, int *scale)
{
	int s = 1;
	struct wl_resource *r = w ? in->host.surface_of(in->host.data, w, &s) : NULL;

	if (scale)
		*scale = s > 0 ? s : 1;
	return r;
}

static uint32_t atom_of(xcb_connection_t *c, const char *name)
{
	xcb_intern_atom_reply_t *r = xcb_intern_atom_reply(c, xcb_intern_atom(c, 0, (uint16_t)strlen(name), name), NULL);
	uint32_t a = r ? r->atom : XCB_ATOM_NONE;

	free(r);
	return a;
}

/* ======================================================================================== */
/* keys                                                                                     */
/* ======================================================================================== */
static void send_key(struct input *in, uint32_t code, bool down)
{
	struct wl_resource *r;
	uint32_t serial;

	if (!in->kbd_surface || code >= HWC_KEY_LIMIT || code == KEY_POWER || in->sent[code] == (uint8_t)down)
		return;
	in->sent[code] = down;
	serial = next_serial(in);
	for_client_res(r, &in->keyboards, in->kbd_surface)
		wl_keyboard_send_key(r, serial, now_ms(), code,
		                     down ? WL_KEYBOARD_KEY_STATE_PRESSED : WL_KEYBOARD_KEY_STATE_RELEASED);
	if (down)
		in->n_keys++;
}

static const uint32_t mod_keys[] = { KEY_LEFTSHIFT, KEY_RIGHTSHIFT, KEY_LEFTCTRL, KEY_RIGHTCTRL,
                                     KEY_LEFTALT, KEY_RIGHTALT, KEY_LEFTMETA, KEY_RIGHTMETA };
#define N_MODS (sizeof(mod_keys) / sizeof(mod_keys[0]))

/* what the user physically holds is lifted while a synthetic combination is sent */
static unsigned int lift_mods(struct input *in)
{
	unsigned int i, m = 0;

	for (i = 0; i < N_MODS; i++)
		if (in->sent[mod_keys[i]]) {
			m |= 1u << i;
			send_key(in, mod_keys[i], false);
		}
	return m;
}

static void drop_mods(struct input *in, unsigned int m)
{
	unsigned int i;

	for (i = 0; i < N_MODS; i++)
		if ((m & (1u << i)) && in->down[mod_keys[i]])
			send_key(in, mod_keys[i], true);
}

static void tap(struct input *in, uint32_t code, uint32_t mod)
{
	if (mod)
		send_key(in, mod, true);
	send_key(in, code, true);
	send_key(in, code, false);
	if (mod)
		send_key(in, mod, false);
}

/* ======================================================================================== */
/* queue: keys and text, in order                                                           */
/* ======================================================================================== */
static void item_free(struct input *in, struct item *it)
{
	wl_list_remove(&it->link);
	in->n_queued--;
	free(it->text);
	free(it);
}

static struct item *enqueue(struct input *in, enum item_kind kind, uint32_t code, uint32_t mod)
{
	struct item *it;

	if (in->n_queued >= QUEUE_MAX || !(it = calloc(1, sizeof(*it))))
		return NULL;
	it->kind = kind;
	it->code = code;
	it->mod = mod;
	wl_list_insert(in->queue.prev, &it->link);
	in->n_queued++;
	return it;
}

static void arm_timer(struct input *in, int ms)
{
	wl_event_source_timer_update(in->timer, ms > 0 ? ms : 1);
}

/* while the X clipboard holds typed text, the user's own comes back after a quiet moment */
static void restore_later(struct input *in)
{
	uint64_t now = now_ns();

	if (!in->own_sel || !in->sel_typed)
		return;
	if (!in->restore_at)
		in->restore_at = now + 1500000000u;
	arm_timer(in, in->restore_at > now ? (int)((in->restore_at - now) / 1000000u) + 1 : 1);
}

static void queue_clear(struct input *in)
{
	struct item *it, *tmp;

	wl_list_for_each_safe(it, tmp, &in->queue, link)
		item_free(in, it);
	free(in->pasting);
	in->pasting = NULL;
	in->q = Q_IDLE;
	in->offer_gen++;                  /* offers still out there are stale now */
	restore_later(in);
}

static void emit_key(struct input *in, uint32_t code, bool down)
{
	if (code >= HWC_KEY_LIMIT)
		return;
	in->down[code] = down;
	if (in->q == Q_IDLE && wl_list_empty(&in->queue))
		send_key(in, code, down);
	else
		enqueue(in, IT_KEY, code, down);
}

static void emit_tap(struct input *in, uint32_t code, uint32_t mod)
{
	enqueue(in, IT_TAP, code, mod);
	pump(in);
}

static void emit_text(struct input *in, const char *s, size_t len)
{
	struct item *it;

	if (!len || len > TEXT_MAX || !utf8_valid(s, len)) {
		in->n_text_failed++;
		LOGW("ignoring composed text that is not valid UTF-8 or longer than %d bytes", TEXT_MAX);
		return;
	}
	it = enqueue(in, IT_TEXT, 0, 0);
	if (it && !(it->text = strndup(s, len)))
		item_free(in, it);
	pump(in);
}

/* plain ASCII is typed as keys: no clipboard involved */
static bool type_ascii(struct input *in, const char *s)
{
	const char *p;
	uint32_t code;
	bool shift;
	unsigned int held;

	for (p = s; *p; p++)
		if (!ascii_to_evdev((unsigned char)*p, &code, &shift))
			return false;
	held = lift_mods(in);
	for (p = s; *p; p++) {
		ascii_to_evdev((unsigned char)*p, &code, &shift);
		tap(in, code, shift ? KEY_LEFTSHIFT : 0);
	}
	drop_mods(in, held);
	return true;
}

static void paste_keys(struct input *in)
{
	unsigned int held = lift_mods(in);

	tap(in, KEY_V, KEY_LEFTCTRL);
	drop_mods(in, held);
}

/* ---- Wayland clipboard: the newer hwcomposer reads a new selection at once ------------------ */
struct offer { struct input *in; uint32_t gen; char *text; };

static void offer_accept(struct wl_client *c, struct wl_resource *r, uint32_t serial, const char *mime)
{ (void)c; (void)r; (void)serial; (void)mime; }

static void offer_receive(struct wl_client *c, struct wl_resource *res, const char *mime, int32_t fd)
{
	struct offer *o = wl_resource_get_user_data(res);
	struct input *in = o->in;
	size_t len = strlen(o->text), off = 0;
	int fl = fcntl(fd, F_GETFL);

	(void)c; (void)mime;
	if (fl >= 0)
		fcntl(fd, F_SETFL, fl | O_NONBLOCK);
	while (off < len) {
		ssize_t n = write(fd, o->text + off, len - off);

		if (n <= 0)
			break;       /* TEXT_MAX fits a pipe buffer: only a broken reader gets here */
		off += (size_t)n;
	}
	close(fd);
	if (in->q == Q_WAIT_READ && o->gen == in->offer_gen) {
		in->q = Q_WAIT_KEY;
		arm_timer(in, 40);
	}
}

static void res_destroy_req(struct wl_client *c, struct wl_resource *r) { (void)c; wl_resource_destroy(r); }
static void offer_finish(struct wl_client *c, struct wl_resource *r) { (void)c; (void)r; }
static void offer_actions(struct wl_client *c, struct wl_resource *r, uint32_t a, uint32_t b)
{ (void)c; (void)r; (void)a; (void)b; }

static const struct wl_data_offer_interface offer_impl = {
	.accept = offer_accept, .receive = offer_receive, .destroy = res_destroy_req,
	.finish = offer_finish, .set_actions = offer_actions,
};

static void offer_gone(struct wl_resource *res)
{
	struct offer *o = wl_resource_get_user_data(res);

	free(o->text);
	free(o);
}

static bool offer_wayland(struct input *in, const char *text)
{
	static const char *const mimes[] = { "text/plain;charset=utf-8", "UTF8_STRING", "text/plain" };
	struct wl_resource *dev;
	bool any = false;
	size_t i;

	in->offer_gen++;
	for_client_res(dev, &in->devices, in->kbd_surface) {
		struct wl_resource *r = wl_resource_create(wl_resource_get_client(dev), &wl_data_offer_interface,
		                                           wl_resource_get_version(dev), 0);
		struct offer *o = r ? calloc(1, sizeof(*o)) : NULL;

		if (!o || !(o->text = strdup(text))) {
			free(o);
			if (r)
				wl_resource_destroy(r);
			continue;
		}
		o->in = in;
		o->gen = in->offer_gen;
		wl_resource_set_implementation(r, &offer_impl, o, offer_gone);
		wl_data_device_send_data_offer(dev, r);
		for (i = 0; i < sizeof(mimes) / sizeof(mimes[0]); i++)
			wl_data_offer_send_offer(r, mimes[i]);
		wl_data_device_send_selection(dev, r);
		any = true;
	}
	if (any)
		clipsync_note_typed(in->clip, text);
	return any;
}

/* ---- X11 clipboard: older images ask the host (session clipboard service) when pasting ----- */
static void set_owner(struct input *in, bool on)
{
	xcb_set_selection_owner(in->x->conn, on ? in->sel_win : XCB_NONE, in->a_clipboard, XCB_CURRENT_TIME);
	in->own_sel = on;
}

static void x11_offer_and_paste(struct input *in)
{
	free(in->serving);
	in->serving = strdup(in->pasting);
	in->sel_typed = true;
	in->restore_at = 0;
	set_owner(in, true);
	paste_keys(in);
	in->q = Q_WAIT_X;
	arm_timer(in, 1000);
}

static void x11_start(struct input *in)
{
	if (!in->own_sel) {
		/* remember the user's clipboard text, to put it back afterwards */
		free(in->saved);
		in->saved = NULL;
		in->have_saved = false;
		xcb_convert_selection(in->x->conn, in->sel_win, in->a_clipboard, in->a_utf8, in->a_prop, XCB_CURRENT_TIME);
		in->q = Q_WAIT_SAVE;
		arm_timer(in, 300);
		return;
	}
	x11_offer_and_paste(in);
}

static void restore_clipboard(struct input *in)
{
	in->restore_at = 0;
	in->sel_typed = false;
	if (!in->own_sel)
		return;
	free(in->serving);
	in->serving = in->have_saved ? strdup(in->saved) : NULL;
	if (!in->serving)
		set_owner(in, false);
}

static void text_done(struct input *in, bool ok, int settle_ms)
{
	if (ok)
		in->n_texts++;
	else
		in->n_text_failed++;
	free(in->pasting);
	in->pasting = NULL;
	in->q = Q_IDLE;
	in->settle_until = now_ns() + (uint64_t)settle_ms * 1000000u;
}

static void pump(struct input *in)
{
	while (in->q == Q_IDLE && !wl_list_empty(&in->queue)) {
		struct item *it = wl_container_of(in->queue.next, it, link);
		struct item *nx;

		if (!in->kbd_surface) {
			if (it->kind == IT_TEXT)
				in->n_text_failed++;
			item_free(in, it);
			continue;
		}
		if (it->kind == IT_KEY) {
			send_key(in, it->code, it->mod != 0);
			item_free(in, it);
			continue;
		}
		if (it->kind == IT_TAP) {
			unsigned int held = lift_mods(in);

			tap(in, it->code, it->mod);
			drop_mods(in, held);
			item_free(in, it);
			continue;
		}
		/* text: what has piled up goes in one paste */
		while (it->link.next != &in->queue) {
			char *join;

			nx = wl_container_of(it->link.next, nx, link);
			if (nx->kind != IT_TEXT || strlen(it->text) + strlen(nx->text) > TEXT_MAX)
				break;
			if (asprintf(&join, "%s%s", it->text, nx->text) < 0)
				break;
			free(it->text);
			it->text = join;
			item_free(in, nx);
		}
		if (type_ascii(in, it->text)) {
			in->n_texts++;
			item_free(in, it);
			continue;
		}
		if (in->settle_until > now_ns()) {
			arm_timer(in, (int)((in->settle_until - now_ns()) / 1000000u) + 1);
			return;
		}
		in->pasting = it->text;
		it->text = NULL;
		item_free(in, it);
		if (in->cfg.paste != PASTE_X11 && offer_wayland(in, in->pasting)) {
			in->q = Q_WAIT_READ;
			arm_timer(in, 600);
		} else if (in->cfg.paste != PASTE_WAYLAND) {
			x11_start(in);
		} else {
			text_done(in, false, 0);
		}
	}
	if (in->q == Q_IDLE && wl_list_empty(&in->queue)) {
		restore_later(in);
		if (in->remote && !in->focus) {
			in->remote = false;
			kbd_sync(in);
		}
	}
}

static int timer_cb(void *data)
{
	struct input *in = data;

	switch (in->q) {
	case Q_WAIT_KEY:
		paste_keys(in);
		text_done(in, true, 120);
		break;
	case Q_WAIT_READ:
		if (in->cfg.paste == PASTE_AUTO) {
			x11_start(in);
			return 0;
		}
		LOGW("Android did not read the offered text; it was not pasted");
		text_done(in, false, 0);
		break;
	case Q_WAIT_SAVE:
		x11_offer_and_paste(in);
		return 0;
	case Q_WAIT_X:
		LOGW("nothing asked for the pasted text within a second (see 'androix input' and the Phase 6 notes)");
		text_done(in, false, 250);
		break;
	case Q_IDLE:
		if (in->restore_at && now_ns() + 1000000u >= in->restore_at && wl_list_empty(&in->queue))
			restore_clipboard(in);
		break;
	}
	pump(in);
	xcb_flush(in->x->conn);
	return 0;
}

static void selection_request(struct input *in, const xcb_selection_request_event_t *e)
{
	xcb_connection_t *c = in->x->conn;
	xcb_selection_notify_event_t n;
	xcb_atom_t prop = e->property ? e->property : e->target;

	memset(&n, 0, sizeof(n));
	n.response_type = XCB_SELECTION_NOTIFY;
	n.time = e->time;
	n.requestor = e->requestor;
	n.selection = e->selection;
	n.target = e->target;
	n.property = XCB_NONE;
	if (e->selection == in->a_clipboard && in->serving) {
		if (e->target == in->a_targets) {
			xcb_atom_t t[] = { in->a_targets, in->a_utf8, in->a_text_utf8 };

			xcb_change_property(c, XCB_PROP_MODE_REPLACE, e->requestor, prop, XCB_ATOM_ATOM, 32, 3, t);
			n.property = prop;
		} else if (e->target == in->a_utf8 || e->target == in->a_text_utf8) {
			xcb_change_property(c, XCB_PROP_MODE_REPLACE, e->requestor, prop, e->target, 8,
			                    (uint32_t)strlen(in->serving), in->serving);
			n.property = prop;
		}
	}
	xcb_send_event(c, 0, e->requestor, XCB_EVENT_MASK_NO_EVENT, (const char *)&n);
	if (n.property && e->target != in->a_targets && in->q == Q_WAIT_X) {
		/* clipboard managers read too, so the next text still waits a moment */
		text_done(in, true, 250);
		pump(in);
	}
	xcb_flush(c);
}

static void selection_notify(struct input *in, const xcb_selection_notify_event_t *e)
{
	if (in->q != Q_WAIT_SAVE || e->requestor != in->sel_win)
		return;
	if (e->property) {
		xcb_get_property_reply_t *r = xcb_get_property_reply(
		    in->x->conn,
		    xcb_get_property(in->x->conn, 1, in->sel_win, e->property, XCB_GET_PROPERTY_TYPE_ANY, 0, 16384), NULL);

		if (r && r->format == 8 && r->type != in->a_incr && !r->bytes_after) {
			free(in->saved);
			in->saved = strndup(xcb_get_property_value(r), (size_t)xcb_get_property_value_length(r));
			in->have_saved = in->saved != NULL;
		}
		free(r);
	}
	x11_offer_and_paste(in);
	xcb_flush(in->x->conn);
}

/* ======================================================================================== */
/* keyboard focus and events                                                                */
/* ======================================================================================== */
static struct xwin *remote_target(struct input *in)
{
	struct xwin *w;

	if (surface_of(in, in->last_focus, NULL))
		return in->last_focus;
	for (w = in->x->windows; w; w = w->next)
		if (surface_of(in, w, NULL))
			return w;
	return NULL;
}

static void keyboard_enter(struct input *in, struct wl_resource *r)
{
	struct wl_array keys;

	wl_array_init(&keys);
	wl_keyboard_send_enter(r, next_serial(in), in->kbd_surface, &keys);
	wl_keyboard_send_modifiers(r, next_serial(in), 0, 0, 0, 0);
	wl_array_release(&keys);
}

static void release_keys(struct input *in)
{
	uint32_t i;

	for (i = 0; i < HWC_KEY_LIMIT; i++)
		if (in->sent[i])
			send_key(in, i, false);
	memset(in->down, 0, sizeof(in->down));
}

static void kbd_sync(struct input *in)
{
	struct xwin *w = in->focus ? in->focus : in->remote ? remote_target(in) : NULL;
	struct wl_resource *s = surface_of(in, w, NULL), *r;

	if (s == in->kbd_surface)
		return;
	game_release(in);
	queue_clear(in);              /* typing meant for one app must not end up in another */
	if (in->kbd_surface) {
		release_keys(in);
		for_client_res(r, &in->keyboards, in->kbd_surface)
			wl_keyboard_send_leave(r, next_serial(in), in->kbd_surface);
	}
	in->kbd_surface = s;
	memset(in->sent, 0, sizeof(in->sent));
	memset(in->down, 0, sizeof(in->down));
	if (s) {
		for_client_res(r, &in->keyboards, s)
			keyboard_enter(in, r);
		clipsync_sync(in->clip);      /* like a compositor: the focused client gets the selection */
	}
}

/* the unshifted symbol of the key in any of the configured layouts is what hotkeys are matched on */
static int hotkey_of(struct input *in, xkb_keycode_t kc, uint32_t state)
{
	xkb_layout_index_t l, n;

	if (!in->keymap)
		return -1;
	n = xkb_keymap_num_layouts_for_key(in->keymap, kc);
	for (l = 0; l < n; l++) {
		const xkb_keysym_t *syms;
		int count = xkb_keymap_key_get_syms_by_level(in->keymap, kc, l, 0, &syms);
		int a = count == 1 ? hotkey_match(&in->cfg, state, syms[0]) : -1;

		if (a >= 0)
			return a;
	}
	return -1;
}

static bool has_lock(struct input *in, struct wl_resource *surface)
{
	struct wl_resource *r;

	wl_resource_for_each(r, &in->locks)
		if (surface && lock_surface(r) == surface)
			return true;
	return false;
}

static bool look_wanted(const struct input *in)
{
	return in->game_on && !in->cfg.game.mouse_pointer;
}

static bool run_hotkey(struct input *in, int action)
{
	switch (action) {
	case HK_BACK: emit_tap(in, KEY_BACK, 0); break;
	case HK_HOME: emit_tap(in, KEY_HOMEPAGE, 0); break;
	case HK_MENU: emit_tap(in, KEY_MENU, 0); break;
	case HK_RECENTS: emit_tap(in, KEY_TAB, KEY_LEFTMETA); break;
	case HK_FULLSCREEN:
		if (!in->focus)
			return false;
		x11_window_set_fullscreen(in->focus, !in->focus->fullscreen);
		break;
	case HK_RELEASE:
		if (!look_wanted(in) && !has_lock(in, surface_of(in, in->focus, NULL)))
			return false;           /* nothing captured: the key belongs to the app */
		in->capture_released = in->captured;
		capture_update(in);
		break;
	case HK_GAME:
		game_set(in, !in->game_on);
		break;
	default:
		return false;
	}
	return true;
}

/* true: the key was turned into touch input */
static bool game_take(struct input *in, const xcb_key_press_event_t *e, bool press)
{
	struct xwin *w = in->focus;
	uint32_t code;

	if (!in->game_on || e->detail <= 8 || !w || w->width <= 0 || w->height <= 0)
		return false;
	code = e->detail - 8u;
	/* Alt/Super combinations are shortcuts; a key Android already holds as a key stays one */
	if (press && code < GAME_KEY_LIMIT && !in->game.held[code] &&
	    ((e->state & (HK_ALT | HK_SUPER)) || in->down[code]))
		return false;
	in->game_win = w;
	return game_key(&in->game, &in->cfg.game, code, press, (double)w->height / w->width, game_send, in);
}

/* a key press or release that no hotkey and no input method has taken */
static void plain_key(struct input *in, const xcb_key_press_event_t *e)
{
	bool press = (e->response_type & 0x7f) == XCB_KEY_PRESS;
	uint32_t code;

	if (e->detail <= 8)          /* keycode 8 is not a key (xdotool borrows it for odd symbols) */
		return;
	code = e->detail - 8u;
	if (!press && in->textkey[e->detail]) {
		in->textkey[e->detail] = 0;
		return;
	}
	if (press && in->cfg.kbd == KBD_AUTO && in->state && !(e->state & (HK_CTRL | HK_ALT | HK_SUPER))) {
		uint32_t cp;
		char u[4];

		xkb_state_update_mask(in->state, e->state & 0xff, 0, 0, 0, 0, (e->state >> 13) & 3);
		cp = xkb_state_key_get_utf32(in->state, e->detail);
		if (cp >= 0xa0) {             /* a Bangla (or other non-ASCII) layout */
			int n = utf8_encode(cp, u);

			in->textkey[e->detail] = 1;
			if (n)
				emit_text(in, u, (size_t)n);
			return;
		}
	}
	if (code < HWC_KEY_LIMIT && in->down[code] != (uint8_t)press)   /* X autorepeat: Android repeats itself */
		emit_key(in, code, press);
}

static void key_event(struct input *in, xcb_key_press_event_t *e)
{
	bool press = (e->response_type & 0x7f) == XCB_KEY_PRESS;

	kbd_sync(in);
	if (press) {
		int a = hotkey_of(in, e->detail, e->state);

		if (a >= 0 && (in->swallow[e->detail] || run_hotkey(in, a))) {
			in->swallow[e->detail] = 1;
			return;
		}
	} else if (in->swallow[e->detail]) {
		in->swallow[e->detail] = 0;
		return;
	}
	/* game mode: Escape gives the mouse back; the app does not see that press */
	if (press && in->game_on && in->captured && e->detail == KEY_ESC + 8) {
		in->capture_released = true;
		capture_update(in);
		in->swallow[e->detail] = 1;
		return;
	}
	if (game_take(in, e, press))
		return;
	if (in->cfg.kbd == KBD_AUTO && ime_key(in->ime, e))
		return;                       /* comes back through ime_forward / ime_commit */
	plain_key(in, e);
}

static void ime_forward(void *data, xcb_key_press_event_t *e) { plain_key(data, e); }

static void ime_commit(void *data, const char *utf8, size_t len)
{
	struct input *in = data;

	kbd_sync(in);
	emit_text(in, utf8, len);
}

/* ---- the keymap handed to Android ------------------------------------------------------- */
static void send_keymap(struct input *in, struct wl_resource *r)
{
	if (in->keymap_fd >= 0)
		wl_keyboard_send_keymap(r, WL_KEYBOARD_KEYMAP_FORMAT_XKB_V1, in->keymap_fd, in->keymap_size);
}

static void load_keymap(struct input *in)
{
	struct xkb_keymap *km = NULL;
	struct wl_resource *r;
	char *text;
	int fd;

	if (in->kbd_device >= 0)
		km = xkb_x11_keymap_new_from_device(in->xkb, in->x->conn, in->kbd_device, XKB_KEYMAP_COMPILE_NO_FLAGS);
	if (!km) {
		struct xkb_rule_names names = { .rules = "evdev", .model = "pc105", .layout = "us" };

		km = xkb_keymap_new_from_names(in->xkb, &names, XKB_KEYMAP_COMPILE_NO_FLAGS);
		LOGW("cannot read the X keyboard map; using a US layout");
	}
	if (!km)
		return;
	xkb_state_unref(in->state);
	xkb_keymap_unref(in->keymap);
	in->keymap = km;
	in->state = xkb_state_new(km);
	text = xkb_keymap_get_as_string(km, XKB_KEYMAP_FORMAT_TEXT_V1);
	if (!text || (in->keymap_text && !strcmp(text, in->keymap_text))) {
		free(text);           /* unchanged: Android need not reload it */
		return;
	}
	/* the hwcomposer maps size-1 bytes and parses them without include paths: full text + NUL */
	fd = memfd_create("androix-keymap", MFD_CLOEXEC);
	if (fd >= 0 && write(fd, text, strlen(text) + 1) == (ssize_t)strlen(text) + 1) {
		if (in->keymap_fd >= 0)
			close(in->keymap_fd);
		in->keymap_fd = fd;
		in->keymap_size = (uint32_t)strlen(text) + 1;
		wl_resource_for_each(r, &in->keyboards)
			send_keymap(in, r);
		free(in->keymap_text);
		in->keymap_text = text;
		return;
	}
	if (fd >= 0)
		close(fd);
	free(text);
}

/* ======================================================================================== */
/* pointer, touch, capture                                                                  */
/* ======================================================================================== */
static void frame_pointer(struct wl_resource *r)
{
	if (wl_resource_get_version(r) >= WL_POINTER_FRAME_SINCE_VERSION)
		wl_pointer_send_frame(r);
}

static wl_fixed_t coord(int v, int limit, int scale)
{
	if (v >= limit) v = limit - 1;
	if (v < 0) v = 0;
	return wl_fixed_from_double((double)v / scale);
}

static void pointer_leave(struct input *in)
{
	struct wl_resource *r;

	if (!in->ptr_surface)
		return;
	for_client_res(r, &in->pointers, in->ptr_surface) {
		wl_pointer_send_leave(r, next_serial(in), in->ptr_surface);
		frame_pointer(r);
	}
	in->ptr_surface = NULL;
	in->ptr_win = NULL;
}

/* Where a pointer or finger at window pixel (x,y) goes: the surface and the position on it.
 * In a composed window that is a layer. While a button is down the surface is kept, and the position
 * is tracked by screen movement: Android may move its window (caption drag) and the X window follows,
 * which would otherwise feed back into the window-relative coordinates. */
static struct wl_resource *locate(struct input *in, struct xwin *w, int x, int y, int rx, int ry,
                                  struct wl_resource *held, wl_fixed_t *lx, wl_fixed_t *ly)
{
	int scale = 1, ox, oy;
	struct wl_resource *s = surface_of(in, w, &scale);
	double gx, gy, zoom;

	if (!s)
		return NULL;
	if (!in->host.to_display || !in->host.to_display(in->host.data, w, x, y, &gx, &gy, &zoom)) {
		*lx = coord(x, w->width, scale);
		*ly = coord(y, w->height, scale);
		return held ? held : s;
	}
	if (held) {
		gx = in->press_gx + (rx - in->press_rx) / zoom;
		gy = in->press_gy + (ry - in->press_ry) / zoom;
		s = held;
	} else {
		s = in->host.layer_at(in->host.data, w, gx, gy);
		if (!s)
			return NULL;
	}
	if (gx < 0) gx = 0;
	if (gy < 0) gy = 0;
	in->last_gx = gx;
	in->last_gy = gy;
	in->host.origin(in->host.data, s, &ox, &oy);
	*lx = wl_fixed_from_double(gx - ox);
	*ly = wl_fixed_from_double(gy - oy);
	return s;
}

static void press_anchor(struct input *in, int rx, int ry)
{
	in->press_gx = in->last_gx;
	in->press_gy = in->last_gy;
	in->press_rx = rx;
	in->press_ry = ry;
}

/* gives the pointer to the window's surface and (unless enter_only) reports the position */
static bool pointer_at(struct input *in, struct xwin *w, int x, int y, int rx, int ry, bool enter_only)
{
	struct wl_resource *held = in->buttons && !in->touch_down && in->ptr_win == w ? in->ptr_surface : NULL;
	wl_fixed_t lx, ly;
	struct wl_resource *s = locate(in, w, x, y, rx, ry, held, &lx, &ly), *r;
	bool entered = false;

	if (!s)
		return false;
	if (s != in->ptr_surface) {
		pointer_leave(in);
		in->ptr_surface = s;
		in->ptr_win = w;
		for_client_res(r, &in->pointers, s) {
			wl_pointer_send_enter(r, next_serial(in), s, lx, ly);
			frame_pointer(r);
		}
		entered = true;
	}
	if (enter_only && !entered)
		return true;
	for_client_res(r, &in->pointers, s) {
		wl_pointer_send_motion(r, now_ms(), lx, ly);
		frame_pointer(r);
	}
	return true;
}

/* ---- virtual touches (game mode) -------------------------------------------------------- */
/* Like locate(), for a finger that is not the mouse: a finger that is down stays on its surface. */
static struct wl_resource *game_locate(struct input *in, struct xwin *w, double fx, double fy,
                                       struct wl_resource *held, wl_fixed_t *lx, wl_fixed_t *ly)
{
	int scale = 1, ox, oy, x = (int)(fx * w->width), y = (int)(fy * w->height);
	struct wl_resource *s = surface_of(in, w, &scale);
	double gx, gy, zoom;

	if (!s)
		return NULL;
	if (!in->host.to_display || !in->host.to_display(in->host.data, w, x, y, &gx, &gy, &zoom)) {
		*lx = coord(x, w->width, scale);
		*ly = coord(y, w->height, scale);
		return held ? held : s;
	}
	s = held ? held : in->host.layer_at(in->host.data, w, gx, gy);
	if (!s)
		return NULL;
	in->host.origin(in->host.data, s, &ox, &oy);
	*lx = wl_fixed_from_double(gx > ox ? gx - ox : 0);
	*ly = wl_fixed_from_double(gy > oy ? gy - oy : 0);
	return s;
}

static void game_send(void *data, int id, enum game_phase phase, double fx, double fy)
{
	struct input *in = data;
	struct wl_resource *s = in->game_surface[id], *r;
	wl_fixed_t lx = 0, ly = 0;

	if (phase == GAME_DOWN)
		s = in->game_surface[id] = game_locate(in, in->game_win, fx, fy, NULL, &lx, &ly);
	else if (phase == GAME_MOTION && s && !game_locate(in, in->game_win, fx, fy, s, &lx, &ly))
		return;
	if (!s)
		return;
	for_client_res(r, &in->touches, s) {
		if (phase == GAME_DOWN)
			wl_touch_send_down(r, next_serial(in), now_ms(), s, id, lx, ly);
		else if (phase == GAME_MOTION)
			wl_touch_send_motion(r, now_ms(), id, lx, ly);
		else
			wl_touch_send_up(r, next_serial(in), now_ms(), id);
		wl_touch_send_frame(r);
	}
	if (phase == GAME_UP)
		in->game_surface[id] = NULL;
}

static int look_timer_cb(void *data)
{
	struct input *in = data;

	game_look_end(&in->game, game_send, in);
	return 0;
}

static void game_release(struct input *in)
{
	game_release_all(&in->game, game_send, in);
}

static void game_set(struct input *in, bool on)
{
	if (on == in->game_on)
		return;
	if (on)
		release_keys(in);         /* nothing stays down as a key while its release becomes a touch */
	else
		game_release(in);
	in->game_on = on;
	LOGI("game mode %s", on ? "on" : "off");
	in->capture_released = false;
	capture_update(in);
}

static void touch_send(struct input *in, int phase /* 0 down, 1 motion, 2 up */, struct xwin *w, int x, int y,
                       int rx, int ry)
{
	wl_fixed_t lx = 0, ly = 0;
	struct wl_resource *s = NULL, *r;

	if (phase == 0) {
		s = in->touch_surface = locate(in, w, x, y, rx, ry, NULL, &lx, &ly);
		press_anchor(in, rx, ry);
	} else if (phase == 1 && in->touch_surface) {
		s = locate(in, w, x, y, rx, ry, in->touch_surface, &lx, &ly);
	}
	if (!in->touch_surface || (phase != 2 && !s))
		return;
	for_client_res(r, &in->touches, in->touch_surface) {
		if (phase == 0)
			wl_touch_send_down(r, next_serial(in), now_ms(), s, 0, lx, ly);
		else if (phase == 1)
			wl_touch_send_motion(r, now_ms(), 0, lx, ly);
		else
			wl_touch_send_up(r, next_serial(in), now_ms(), 0);
		wl_touch_send_frame(r);
	}
	in->touch_down = phase != 2;
}

static void send_button(struct input *in, uint32_t code, bool down)
{
	struct wl_resource *r;
	uint32_t serial = next_serial(in);

	if (!in->ptr_surface)
		return;
	for_client_res(r, &in->pointers, in->ptr_surface) {
		wl_pointer_send_button(r, serial, now_ms(), code,
		                       down ? WL_POINTER_BUTTON_STATE_PRESSED : WL_POINTER_BUTTON_STATE_RELEASED);
		frame_pointer(r);
	}
	if (down)
		in->n_buttons++;
}

static void send_scroll(struct input *in, int axis, int dir)
{
	struct wl_resource *r;

	if (!in->ptr_surface)
		return;
	for_client_res(r, &in->pointers, in->ptr_surface) {
		if (wl_resource_get_version(r) >= WL_POINTER_AXIS_SOURCE_SINCE_VERSION) {
			wl_pointer_send_axis_source(r, WL_POINTER_AXIS_SOURCE_WHEEL);
			wl_pointer_send_axis_discrete(r, (uint32_t)axis, dir);
		}
		wl_pointer_send_axis(r, now_ms(), (uint32_t)axis, wl_fixed_from_int(dir * SCROLL_STEP));
		frame_pointer(r);
	}
}

static void warp_center(struct input *in)
{
	xcb_void_cookie_t c;

	in->cap_cx = in->cap_win->width / 2;
	in->cap_cy = in->cap_win->height / 2;
	c = xcb_warp_pointer(in->x->conn, XCB_NONE, in->cap_win->win, 0, 0, 0, 0,
	                                       (int16_t)in->cap_cx, (int16_t)in->cap_cy);

	in->warp_seq = (uint16_t)c.sequence;
	in->warp_pending = true;
}

static void capture_end(struct input *in)
{
	struct wl_resource *r;

	if (!in->captured)
		return;
	xcb_ungrab_pointer(in->x->conn, XCB_CURRENT_TIME);
	in->captured = false;
	in->warp_pending = false;
	if (in->look) {
		static const uint32_t mouse[] = { BTN_LEFT, BTN_RIGHT, BTN_MIDDLE };
		unsigned int i;

		/* the mouse lets go; keys that are held (walking) stay */
		for (i = 0; i < sizeof(mouse) / sizeof(mouse[0]); i++)
			game_key(&in->game, &in->cfg.game, mouse[i], false, 1.0, game_send, in);
		game_look_end(&in->game, game_send, in);
		in->look = false;
	} else {
		wl_resource_for_each(r, &in->locks)
			zwp_locked_pointer_v1_send_unlocked(r);
	}
	in->cap_win = NULL;
	LOGI("pointer capture ended");
}

static void capture_update(struct input *in)
{
	struct wl_resource *s = surface_of(in, in->focus, NULL), *r;
	bool look = look_wanted(in) && s;
	bool want = in->focus && !in->capture_released && (look || has_lock(in, s));
	xcb_grab_pointer_reply_t *g;

	if (in->captured && (!want || in->cap_win != in->focus || in->look != look))
		capture_end(in);
	if (!want || in->captured)
		return;
	g = xcb_grab_pointer_reply(
	    in->x->conn,
	    xcb_grab_pointer(in->x->conn, 0, in->focus->win,
	                     XCB_EVENT_MASK_BUTTON_PRESS | XCB_EVENT_MASK_BUTTON_RELEASE | XCB_EVENT_MASK_POINTER_MOTION,
	                     XCB_GRAB_MODE_ASYNC, XCB_GRAB_MODE_ASYNC, in->focus->win, in->blank, XCB_CURRENT_TIME),
	    NULL);
	if (!g || g->status != XCB_GRAB_STATUS_SUCCESS) {
		free(g);
		return;                       /* something else holds the pointer: retried on the next click */
	}
	free(g);
	in->captured = true;
	in->cap_win = in->focus;
	in->cap_fresh = true;
	in->cap_cx = in->focus->width / 2;
	in->cap_cy = in->focus->height / 2;
	in->cap_x = in->cap_cx;
	in->cap_y = in->cap_cy;
	in->look = look;
	if (look) {
		release_buttons(in);
		pointer_leave(in);              /* no Android mouse cursor in the game */
		in->game_win = in->focus;
		warp_center(in);
		LOGI("pointer captured for the camera (Escape or the release-pointer hotkey frees it)");
		return;
	}
	pointer_at(in, in->focus, in->cap_cx, in->cap_cy, 0, 0, true);
	warp_center(in);
	wl_resource_for_each(r, &in->locks)
		if (lock_surface(r) == s)
			zwp_locked_pointer_v1_send_locked(r);
	LOGI("pointer captured by the app (release with the release-pointer hotkey)");
}

static void captured_motion(struct input *in, const xcb_motion_notify_event_t *e)
{
	struct wl_resource *r, *s = surface_of(in, in->cap_win, NULL);
	uint64_t us = now_ns() / 1000u;
	int dx, dy;

	/* events the server generated after the warp are measured from the centre */
	if (in->warp_pending && (int16_t)(e->sequence - in->warp_seq) >= 0) {
		in->warp_pending = false;
		in->cap_x = in->cap_cx;
		in->cap_y = in->cap_cy;
		in->cap_fresh = false;
	}
	if (in->cap_fresh)
		return;                /* queued from before the pointer was centred */
	dx = e->event_x - in->cap_x;
	dy = e->event_y - in->cap_y;
	in->cap_x = e->event_x;
	in->cap_y = e->event_y;
	if ((!dx && !dy) || !s)
		return;
	if (in->look) {
		if (in->cap_win->width > 0 && in->cap_win->height > 0) {
			in->game_win = in->cap_win;
			game_look(&in->game, &in->cfg.game, (double)dx / in->cap_win->width, (double)dy / in->cap_win->height,
			          game_send, in);
			wl_event_source_timer_update(in->look_timer, LOOK_IDLE_MS);
		}
	} else {
		wl_fixed_t fx = wl_fixed_from_double(dx * (double)in->cfg.game.pointer_speed);
		wl_fixed_t fy = wl_fixed_from_double(dy * (double)in->cfg.game.pointer_speed);

		for_client_res(r, &in->relptrs, s)
			zwp_relative_pointer_v1_send_relative_motion(r, (uint32_t)(us >> 32), (uint32_t)us, fx, fy, fx, fy);
	}
	if (!in->warp_pending)
		warp_center(in);
}

static struct xwin *window_by_id(struct input *in, xcb_window_t id)
{
	struct xwin *w;

	for (w = in->x->windows; w; w = w->next)
		if (w->win == id)
			return w;
	return NULL;
}

static void button_event(struct input *in, const xcb_button_press_event_t *e, bool press)
{
	struct xwin *w = window_by_id(in, e->event);
	struct btn_map m = button_map(&in->cfg, e->detail);
	uint32_t bit = e->detail < 32 ? 1u << e->detail : 0;
	bool finger;

	if (!w)
		return;
	if (in->captured && in->look) {           /* camera capture: the buttons are game actions */
		uint32_t code = e->detail == 1 ? BTN_LEFT : e->detail == 2 ? BTN_MIDDLE : e->detail == 3 ? BTN_RIGHT : 0;

		in->game_win = in->cap_win;
		if (code && in->cap_win->width > 0)
			game_key(&in->game, &in->cfg.game, code, press, (double)in->cap_win->height / in->cap_win->width,
			         game_send, in);
		return;
	}
	/* a grab that failed (title bar click) is retried; after Escape a click is an ordinary click */
	if (press && !in->captured && w == in->focus && look_wanted(in) && !in->capture_released) {
		capture_update(in);
		if (in->captured)
			return;
	}
	if (press && !in->captured && w == in->focus && !look_wanted(in) && has_lock(in, surface_of(in, w, NULL))) {
		in->capture_released = false;
		capture_update(in);
		if (in->captured)
			return;                    /* the click only re-captures */
	}
	finger = in->cfg.ptr == PTR_TOUCH && !in->captured && m.kind == BTN_KIND_BUTTON && m.code == BTN_LEFT;
	if (press) {
		if (in->captured) {
			pointer_at(in, w, in->cap_cx, in->cap_cy, 0, 0, true);
		} else if (!finger && m.kind != BTN_KIND_BACK && !pointer_at(in, w, e->event_x, e->event_y, e->root_x, e->root_y, false)) {
			return;
		}
		if (m.kind == BTN_KIND_SCROLL) {
			send_scroll(in, m.axis, m.dir);
			return;
		}
		if (m.kind == BTN_KIND_BACK) {
			kbd_sync(in);
			emit_tap(in, KEY_BACK, 0);
			return;
		}
		if (finger)
			touch_send(in, 0, w, e->event_x, e->event_y, e->root_x, e->root_y);
		else if (m.kind == BTN_KIND_BUTTON)
			send_button(in, m.code, true);
		if (!finger && !in->buttons)
			press_anchor(in, e->root_x, e->root_y);
		in->buttons |= bit;
		return;
	}
	if (!(in->buttons & bit))
		return;
	in->buttons &= ~bit;
	if (in->touch_down && m.code == BTN_LEFT)
		touch_send(in, 2, w, e->event_x, e->event_y, e->root_x, e->root_y);
	else
		send_button(in, m.code, false);
	/* dragged out of the window and let go there */
	if (!in->buttons && !in->captured &&
	    (e->event_x < 0 || e->event_y < 0 || e->event_x >= w->width || e->event_y >= w->height))
		pointer_leave(in);
}

static void release_buttons(struct input *in)
{
	unsigned int b;

	for (b = 1; b < 32; b++)
		if (in->buttons & (1u << b)) {
			struct btn_map m = button_map(&in->cfg, b);

			if (in->touch_down && m.code == BTN_LEFT)
				touch_send(in, 2, in->ptr_win, 0, 0, 0, 0);
			else
				send_button(in, m.code, false);
		}
	in->buttons = 0;
}

/* ======================================================================================== */
/* X events                                                                                 */
/* ======================================================================================== */
bool input_x_event(struct input *in, xcb_generic_event_t *ev)
{
	uint8_t type = ev->response_type & 0x7f;

	if (!in)
		return false;
	if (ime_filter(in->ime, ev))
		return true;
	if (in->xkb_event && type == in->xkb_event) {
		uint8_t sub = ((xcb_generic_event_t *)ev)->pad0;

		if (sub == XCB_XKB_NEW_KEYBOARD_NOTIFY || sub == XCB_XKB_MAP_NOTIFY)
			load_keymap(in);
		return true;
	}
	if (clipsync_event(in->clip, ev))     /* only events of the clipboard's own window */
		return true;
	switch (type) {
	case XCB_KEY_PRESS:
	case XCB_KEY_RELEASE:
		if (window_by_id(in, ((xcb_key_press_event_t *)ev)->event))
			key_event(in, (xcb_key_press_event_t *)ev);
		return true;
	case XCB_BUTTON_PRESS:
	case XCB_BUTTON_RELEASE:
		button_event(in, (xcb_button_press_event_t *)ev, type == XCB_BUTTON_PRESS);
		return true;
	case XCB_MOTION_NOTIFY: {
		xcb_motion_notify_event_t *e = (xcb_motion_notify_event_t *)ev;
		struct xwin *w = window_by_id(in, e->event);

		if (!w)
			return true;
		if (in->captured) {
			if (w == in->cap_win)
				captured_motion(in, e);
		} else if (in->touch_down) {
			touch_send(in, 1, w, e->event_x, e->event_y, e->root_x, e->root_y);
		} else if (in->cfg.ptr == PTR_MOUSE || in->buttons) {
			pointer_at(in, w, e->event_x, e->event_y, e->root_x, e->root_y, false);
		}
		return true;
	}
	case XCB_LEAVE_NOTIFY: {
		xcb_leave_notify_event_t *e = (xcb_leave_notify_event_t *)ev;

		if (e->mode == XCB_NOTIFY_MODE_NORMAL && !in->buttons && !in->captured && window_by_id(in, e->event) == in->ptr_win)
			pointer_leave(in);
		return true;
	}
	case XCB_FOCUS_IN:
	case XCB_FOCUS_OUT: {
		xcb_focus_in_event_t *e = (xcb_focus_in_event_t *)ev;
		struct xwin *w = window_by_id(in, e->event);

		if (!w || e->detail == XCB_NOTIFY_DETAIL_POINTER)
			return false;
		if (e->mode == XCB_NOTIFY_MODE_GRAB) {
			release_keys(in);        /* a window manager shortcut: nothing may stay stuck */
			game_release(in);
			release_buttons(in);
		} else if (e->mode != XCB_NOTIFY_MODE_UNGRAB) {
			if (type == XCB_FOCUS_IN) {
				in->focus = in->last_focus = w;
				in->capture_released = false;
				ime_focus(in->ime, w->win);
			} else if (in->focus == w) {
				in->focus = NULL;
				release_buttons(in);
				game_release(in);
				ime_focus(in->ime, XCB_NONE);
			}
			memset(in->swallow, 0, sizeof(in->swallow));
			memset(in->textkey, 0, sizeof(in->textkey));
			kbd_sync(in);
			capture_update(in);
		}
		return false;                /* x11.c tracks focus too */
	}
	case XCB_SELECTION_REQUEST:
		selection_request(in, (xcb_selection_request_event_t *)ev);
		return true;
	case XCB_SELECTION_NOTIFY:
		selection_notify(in, (xcb_selection_notify_event_t *)ev);
		return true;
	case XCB_SELECTION_CLEAR:
		if (((xcb_selection_clear_event_t *)ev)->owner == in->sel_win) {
			in->own_sel = false;      /* the user copied something: leave it alone */
			in->have_saved = false;
			in->restore_at = 0;
		}
		return true;
	case XCB_MAPPING_NOTIFY:
		if (((xcb_mapping_notify_event_t *)ev)->request != XCB_MAPPING_POINTER)
			load_keymap(in);
		return false;
	default:
		return false;
	}
}

/* ======================================================================================== */
/* Wayland objects                                                                          */
/* ======================================================================================== */
static void unlink_res(struct wl_resource *r) { wl_list_remove(wl_resource_get_link(r)); }

static struct wl_resource *new_res(struct wl_client *c, const struct wl_interface *i, int version, uint32_t id,
                                   const void *impl, void *data, struct wl_list *list)
{
	struct wl_resource *r = wl_resource_create(c, i, version, id);

	if (!r) {
		wl_client_post_no_memory(c);
		return NULL;
	}
	wl_resource_set_implementation(r, impl, data, list ? unlink_res : NULL);
	if (list)
		wl_list_insert(list, wl_resource_get_link(r));
	return r;
}

static void pointer_set_cursor(struct wl_client *c, struct wl_resource *r, uint32_t serial, struct wl_resource *s,
                               int32_t x, int32_t y)
{ (void)c; (void)r; (void)serial; (void)s; (void)x; (void)y; }    /* the host cursor is shown */

static const struct wl_pointer_interface pointer_impl = { .set_cursor = pointer_set_cursor, .release = res_destroy_req };
static const struct wl_keyboard_interface keyboard_impl = { .release = res_destroy_req };
static const struct wl_touch_interface touch_impl = { .release = res_destroy_req };

static void seat_get_pointer(struct wl_client *c, struct wl_resource *seat, uint32_t id)
{
	struct input *in = wl_resource_get_user_data(seat);

	new_res(c, &wl_pointer_interface, wl_resource_get_version(seat), id, &pointer_impl, in, &in->pointers);
}

static void seat_get_keyboard(struct wl_client *c, struct wl_resource *seat, uint32_t id)
{
	struct input *in = wl_resource_get_user_data(seat);
	struct wl_resource *r = new_res(c, &wl_keyboard_interface, wl_resource_get_version(seat), id, &keyboard_impl,
	                                in, &in->keyboards);

	if (!r)
		return;
	send_keymap(in, r);
	if (wl_resource_get_version(r) >= WL_KEYBOARD_REPEAT_INFO_SINCE_VERSION)
		wl_keyboard_send_repeat_info(r, 25, 400);
	if (in->kbd_surface && wl_resource_get_client(in->kbd_surface) == c)
		keyboard_enter(in, r);
}

static void seat_get_touch(struct wl_client *c, struct wl_resource *seat, uint32_t id)
{
	struct input *in = wl_resource_get_user_data(seat);

	new_res(c, &wl_touch_interface, wl_resource_get_version(seat), id, &touch_impl, in, &in->touches);
}

static const struct wl_seat_interface seat_impl = {
	.get_pointer = seat_get_pointer, .get_keyboard = seat_get_keyboard, .get_touch = seat_get_touch,
	.release = res_destroy_req,
};

static void seat_bind(struct wl_client *c, void *data, uint32_t version, uint32_t id)
{
	struct wl_resource *r = new_res(c, &wl_seat_interface, (int)version, id, &seat_impl, data, NULL);

	if (!r)
		return;
	/* always all three: the image creates and removes its input devices when they change */
	wl_seat_send_capabilities(r, WL_SEAT_CAPABILITY_POINTER | WL_SEAT_CAPABILITY_KEYBOARD | WL_SEAT_CAPABILITY_TOUCH);
	if (version >= WL_SEAT_NAME_SINCE_VERSION)
		wl_seat_send_name(r, "androix-seat0");
}

/* ---- pointer constraints and relative pointer ------------------------------------------- */
static void lock_hint(struct wl_client *c, struct wl_resource *r, wl_fixed_t x, wl_fixed_t y)
{ (void)c; (void)r; (void)x; (void)y; }
static void set_region(struct wl_client *c, struct wl_resource *r, struct wl_resource *reg)
{ (void)c; (void)r; (void)reg; }

static const struct zwp_locked_pointer_v1_interface locked_impl = {
	.destroy = res_destroy_req, .set_cursor_position_hint = lock_hint, .set_region = set_region,
};
static const struct zwp_confined_pointer_v1_interface confined_impl = {
	.destroy = res_destroy_req, .set_region = set_region,
};
static const struct zwp_relative_pointer_v1_interface relptr_impl = { .destroy = res_destroy_req };

static void lock_gone(struct wl_resource *r)
{
	struct lock *l = wl_resource_get_user_data(r);

	wl_list_remove(wl_resource_get_link(r));
	capture_update(l->in);
	free(l);
}

static void constraints_lock(struct wl_client *c, struct wl_resource *mgr, uint32_t id, struct wl_resource *surface,
                             struct wl_resource *pointer, struct wl_resource *region, uint32_t lifetime)
{
	struct input *in = wl_resource_get_user_data(mgr);
	struct lock *l = calloc(1, sizeof(*l));
	struct wl_resource *r = l ? wl_resource_create(c, &zwp_locked_pointer_v1_interface, 1, id) : NULL;

	(void)pointer; (void)region; (void)lifetime;
	if (!r) {
		free(l);
		wl_client_post_no_memory(c);
		return;
	}
	l->in = in;
	l->surface = surface;
	wl_resource_set_implementation(r, &locked_impl, l, lock_gone);
	wl_list_insert(&in->locks, wl_resource_get_link(r));
	capture_update(in);
}

static void constraints_confine(struct wl_client *c, struct wl_resource *mgr, uint32_t id, struct wl_resource *surface,
                                struct wl_resource *pointer, struct wl_resource *region, uint32_t lifetime)
{
	(void)mgr; (void)surface; (void)pointer; (void)region; (void)lifetime;
	new_res(c, &zwp_confined_pointer_v1_interface, 1, id, &confined_impl, NULL, NULL);   /* not used by Android */
}

static const struct zwp_pointer_constraints_v1_interface constraints_impl = {
	.destroy = res_destroy_req, .lock_pointer = constraints_lock, .confine_pointer = constraints_confine,
};

static void constraints_bind(struct wl_client *c, void *data, uint32_t version, uint32_t id)
{
	new_res(c, &zwp_pointer_constraints_v1_interface, (int)version, id, &constraints_impl, data, NULL);
}

static void relmgr_get(struct wl_client *c, struct wl_resource *mgr, uint32_t id, struct wl_resource *pointer)
{
	struct input *in = wl_resource_get_user_data(mgr);

	(void)pointer;
	new_res(c, &zwp_relative_pointer_v1_interface, 1, id, &relptr_impl, in, &in->relptrs);
}

static const struct zwp_relative_pointer_manager_v1_interface relmgr_impl = {
	.destroy = res_destroy_req, .get_relative_pointer = relmgr_get,
};

static void relmgr_bind(struct wl_client *c, void *data, uint32_t version, uint32_t id)
{
	new_res(c, &zwp_relative_pointer_manager_v1_interface, (int)version, id, &relmgr_impl, data, NULL);
}

/* ---- data device: composed text to Android (this file) and the clipboard (clipsync.c) ------ */
static void device_drag(struct wl_client *c, struct wl_resource *r, struct wl_resource *s, struct wl_resource *o,
                        struct wl_resource *i, uint32_t serial)
{ (void)c; (void)r; (void)s; (void)o; (void)i; (void)serial; }

static void device_set_selection(struct wl_client *c, struct wl_resource *r, struct wl_resource *source, uint32_t serial)
{
	struct input *in = wl_resource_get_user_data(r);

	(void)c; (void)serial;   /* the image reuses one serial for every copy, so it is not checked */
	if (in->clip)
		clipsync_android_selection(in->clip, source);
	else if (source)
		wl_data_source_send_cancelled(source);
}

static const struct wl_data_device_interface device_impl = {
	.start_drag = device_drag, .set_selection = device_set_selection, .release = res_destroy_req,
};

static void ddm_source(struct wl_client *c, struct wl_resource *mgr, uint32_t id)
{
	struct input *in = wl_resource_get_user_data(mgr);

	clipsync_new_source(in->clip, c, wl_resource_get_version(mgr), id);
}

static void ddm_device(struct wl_client *c, struct wl_resource *mgr, uint32_t id, struct wl_resource *seat)
{
	struct input *in = wl_resource_get_user_data(mgr);

	(void)seat;
	if (new_res(c, &wl_data_device_interface, wl_resource_get_version(mgr), id, &device_impl, in, &in->devices))
		clipsync_device_added(in->clip);
}

static const struct wl_data_device_manager_interface ddm_impl = {
	.create_data_source = ddm_source, .get_data_device = ddm_device,
};

static void ddm_bind(struct wl_client *c, void *data, uint32_t version, uint32_t id)
{
	new_res(c, &wl_data_device_manager_interface, (int)version, id, &ddm_impl, data, NULL);
}

/* ======================================================================================== */
/* control socket: `androix input ...`                                                      */
/* ======================================================================================== */
static void command(struct input *in, char *cmd)
{
	char *arg = strchr(cmd, ' ');

	if (arg)
		*arg++ = '\0';
	if (!strcmp(cmd, "release-pointer")) {
		in->capture_released = true;
		capture_update(in);
	} else if (!strcmp(cmd, "set") && arg) {
		char *val = strchr(arg, ' '), err[128];

		if (val)
			*val++ = '\0';
		release_buttons(in);
		game_release(in);
		if (!strcmp(arg, "game") && val) {
			if (!strcmp(val, "on") || !strcmp(val, "off"))
				game_set(in, val[1] == 'n');
			else if (!strcmp(val, "toggle"))
				game_set(in, !in->game_on);
			else
				LOGW("control: game (on|off|toggle)");
		} else if (input_cfg_set(&in->cfg, arg, val, err, sizeof(err)) != 0) {
			LOGW("control: %s", err);
		} else {
			LOGI("input setting %s = %s", arg, val);
			clipsync_set_mode(in->clip, in->cfg.clip);
		}
		capture_update(in);
	} else if ((!strcmp(cmd, "key") || !strcmp(cmd, "type")) && arg) {
		in->remote = true;
		kbd_sync(in);
		if (!in->kbd_surface) {
			LOGW("control: there is no Android window to type into");
			in->remote = false;
		} else if (cmd[0] == 't') {
			emit_text(in, arg, strlen(arg));
		} else if (!strcmp(arg, "back")) {
			run_hotkey(in, HK_BACK);
		} else if (!strcmp(arg, "home")) {
			run_hotkey(in, HK_HOME);
		} else if (!strcmp(arg, "recents")) {
			run_hotkey(in, HK_RECENTS);
		} else if (!strcmp(arg, "menu")) {
			run_hotkey(in, HK_MENU);
		} else {
			LOGW("control: unknown key '%.32s'", arg);
		}
		pump(in);
	} else {
		LOGW("control: unknown command '%.32s'", cmd);
	}
}

static int ctl_cb(int fd, uint32_t mask, void *data)
{
	struct input *in = data;
	char buf[TEXT_MAX + 16];
	ssize_t n = recv(fd, buf, sizeof(buf) - 1, MSG_DONTWAIT | MSG_TRUNC);

	(void)mask;
	if (n > 0 && (size_t)n < sizeof(buf)) {
		buf[n] = '\0';
		command(in, buf);
		xcb_flush(in->x->conn);
	}
	return 0;
}

static void ctl_open(struct input *in, const struct options *o)
{
	const char *rt = getenv("XDG_RUNTIME_DIR");
	struct sockaddr_un sa = { .sun_family = AF_UNIX };

	if (!rt || (size_t)snprintf(sa.sun_path, sizeof(sa.sun_path), "%s/%s.ctl", rt, o->socket_name) >= sizeof(sa.sun_path))
		return;
	in->ctl_fd = socket(AF_UNIX, SOCK_DGRAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
	if (in->ctl_fd < 0)
		return;
	unlink(sa.sun_path);          /* we hold the Wayland socket lock of this name */
	if (bind(in->ctl_fd, (struct sockaddr *)&sa, sizeof(sa)) != 0) {
		LOGW("cannot create the control socket %s: %s", sa.sun_path, strerror(errno));
		close(in->ctl_fd);
		in->ctl_fd = -1;
		return;
	}
	chmod(sa.sun_path, 0600);
	strcpy(in->ctl_path, sa.sun_path);
	in->ctl_src = wl_event_loop_add_fd(wl_display_get_event_loop(in->display), in->ctl_fd, WL_EVENT_READABLE, ctl_cb, in);
}

static struct wl_client *keyboard_client(void *data)
{
	struct input *in = data;

	return in->kbd_surface ? wl_resource_get_client(in->kbd_surface) : NULL;
}

/* ======================================================================================== */
/* lifecycle                                                                                */
/* ======================================================================================== */
struct input *input_create(struct wl_display *d, struct x11 *x, const struct options *o, const struct input_host *h)
{
	struct input *in = calloc(1, sizeof(*in));
	xcb_connection_t *c = x->conn;
	uint8_t xkb_event = 0;
	uint16_t major, minor;
	struct ime_callbacks icb;

	if (!in)
		return NULL;
	in->display = d;
	in->x = x;
	in->host = *h;
	in->cfg = o->input;
	in->keymap_fd = in->ctl_fd = -1;
	in->kbd_device = -1;
	wl_list_init(&in->pointers);
	wl_list_init(&in->keyboards);
	wl_list_init(&in->touches);
	wl_list_init(&in->devices);
	wl_list_init(&in->locks);
	wl_list_init(&in->relptrs);
	wl_list_init(&in->queue);
	in->timer = wl_event_loop_add_timer(wl_display_get_event_loop(d), timer_cb, in);
	in->xkb = xkb_context_new(XKB_CONTEXT_NO_FLAGS);
	in->look_timer = wl_event_loop_add_timer(wl_display_get_event_loop(d), look_timer_cb, in);
	if (!in->timer || !in->look_timer || !in->xkb)
		goto fail;
	if (xkb_x11_setup_xkb_extension(c, XKB_X11_MIN_MAJOR_XKB_VERSION, XKB_X11_MIN_MINOR_XKB_VERSION,
	                                XKB_X11_SETUP_XKB_EXTENSION_NO_FLAGS, &major, &minor, &xkb_event, NULL)) {
		xcb_xkb_select_events_details_t details = { 0 };
		uint16_t ev = XCB_XKB_EVENT_TYPE_NEW_KEYBOARD_NOTIFY | XCB_XKB_EVENT_TYPE_MAP_NOTIFY;
		uint16_t parts = XCB_XKB_MAP_PART_KEY_TYPES | XCB_XKB_MAP_PART_KEY_SYMS;

		in->xkb_event = xkb_event;
		in->kbd_device = xkb_x11_get_core_keyboard_device_id(c);
		/* one press per held key instead of press/release pairs */
		free(xcb_xkb_per_client_flags_reply(
		    c, xcb_xkb_per_client_flags(c, XCB_XKB_ID_USE_CORE_KBD, XCB_XKB_PER_CLIENT_FLAG_DETECTABLE_AUTO_REPEAT,
		                                XCB_XKB_PER_CLIENT_FLAG_DETECTABLE_AUTO_REPEAT, 0, 0, 0), NULL));
		if (in->kbd_device >= 0)
			xcb_xkb_select_events_aux(c, (xcb_xkb_device_spec_t)in->kbd_device, ev, 0, ev, parts, parts, &details);
	}
	load_keymap(in);

	in->a_clipboard = atom_of(c, "CLIPBOARD");
	in->a_utf8 = atom_of(c, "UTF8_STRING");
	in->a_targets = atom_of(c, "TARGETS");
	in->a_text_utf8 = atom_of(c, "text/plain;charset=utf-8");
	in->a_prop = atom_of(c, "ANDROIX_SELECTION");
	in->a_incr = atom_of(c, "INCR");
	in->sel_win = xcb_generate_id(c);
	xcb_create_window(c, 0, in->sel_win, x->screen->root, -10, -10, 1, 1, 0, XCB_WINDOW_CLASS_INPUT_ONLY,
	                  XCB_COPY_FROM_PARENT, 0, NULL);
	{                             /* an empty cursor for pointer capture */
		xcb_pixmap_t p = xcb_generate_id(c);
		xcb_gcontext_t gc = xcb_generate_id(c);
		uint32_t zero = 0;
		xcb_rectangle_t all = { 0, 0, 1, 1 };

		xcb_create_pixmap(c, 1, p, x->screen->root, 1, 1);
		xcb_create_gc(c, gc, p, XCB_GC_FOREGROUND, &zero);
		xcb_poly_fill_rectangle(c, p, gc, 1, &all);
		in->blank = xcb_generate_id(c);
		xcb_create_cursor(c, in->blank, p, p, 0, 0, 0, 0, 0, 0, 0, 0);
		xcb_free_gc(c, gc);
		xcb_free_pixmap(c, p);
	}
	icb = (struct ime_callbacks){ in, ime_commit, ime_forward };
	if (getenv("XMODIFIERS") && strstr(getenv("XMODIFIERS"), "@im=")) {
		int screen = 0;
		xcb_screen_iterator_t it = xcb_setup_roots_iterator(xcb_get_setup(c));

		for (; it.rem && it.data->root != x->screen->root; xcb_screen_next(&it))
			screen++;
		in->ime = ime_create(c, screen, &icb);
	} else {
		LOGI("no host input method (XMODIFIERS is not set)");
	}

	{
		struct clipsync_host ch = { in, &in->devices, keyboard_client };

		in->clip = clipsync_create(wl_display_get_event_loop(d), c, x->screen->root, &ch, in->cfg.clip);
		if (!in->clip)
			goto fail;
	}

	in->globals[0] = wl_global_create(d, &wl_seat_interface, 5, in, seat_bind);
	in->globals[1] = wl_global_create(d, &wl_data_device_manager_interface, 3, in, ddm_bind);
	in->globals[2] = wl_global_create(d, &zwp_pointer_constraints_v1_interface, 1, in, constraints_bind);
	in->globals[3] = wl_global_create(d, &zwp_relative_pointer_manager_v1_interface, 1, in, relmgr_bind);
	if (!in->globals[0] || !in->globals[1] || !in->globals[2] || !in->globals[3])
		goto fail;
	ctl_open(in, o);
	xcb_flush(c);
	return in;
fail:
	input_destroy(in);
	return NULL;
}

/* to be called after the clients are gone and before the display and the X connection are */
void input_destroy(struct input *in)
{
	if (!in)
		return;
	ime_destroy(in->ime);
	clipsync_destroy(in->clip);
	in->clip = NULL;
	queue_clear(in);
	if (in->ctl_src)
		wl_event_source_remove(in->ctl_src);
	if (in->timer)
		wl_event_source_remove(in->timer);
	if (in->look_timer)
		wl_event_source_remove(in->look_timer);
	if (in->ctl_fd >= 0) {
		close(in->ctl_fd);
		unlink(in->ctl_path);
	}
	if (in->keymap_fd >= 0)
		close(in->keymap_fd);
	xkb_state_unref(in->state);
	xkb_keymap_unref(in->keymap);
	xkb_context_unref(in->xkb);
	free(in->keymap_text);
	free(in->saved);
	free(in->serving);
	free(in);
}

void input_surface_gone(struct input *in, struct wl_resource *s)
{
	struct wl_resource *r;

	if (!in || !s)
		return;
	{
		bool used = in->kbd_surface == s;
		int i;

		for (i = 0; i < GAME_FINGERS; i++)
			if (in->game_surface[i] == s) {
				in->game_surface[i] = NULL;      /* nothing is sent to a dead surface */
				used = true;
			}
		if (used)
			game_release(in);
	}
	if (in->kbd_surface == s) {
		in->kbd_surface = NULL;
		queue_clear(in);
		memset(in->sent, 0, sizeof(in->sent));
		memset(in->down, 0, sizeof(in->down));
	}
	if (in->ptr_surface == s) {
		in->ptr_surface = NULL;
		in->ptr_win = NULL;
		in->buttons = 0;
	}
	if (in->touch_surface == s) {
		in->touch_surface = NULL;
		in->touch_down = false;
		in->buttons = 0;
	}
	wl_resource_for_each(r, &in->locks)
		if (lock_surface(r) == s) {
			((struct lock *)wl_resource_get_user_data(r))->surface = NULL;
			capture_end(in);
		}
}

void input_window_gone(struct input *in, struct xwin *w)
{
	if (!in || !w)
		return;
	if (in->game_win == w) {
		game_release(in);
		in->game_win = NULL;
	}
	if (in->cap_win == w)
		capture_end(in);
	if (in->focus == w)
		in->focus = NULL;
	if (in->last_focus == w)
		in->last_focus = NULL;
	if (in->ptr_win == w)
		in->ptr_win = NULL;
	ime_window_gone(in->ime, w->win);
}

void input_refresh(struct input *in)
{
	if (!in)
		return;
	kbd_sync(in);
	capture_update(in);
}

void input_write_json(const struct input *in, FILE *f)
{
	static const char *const clip_names[] = { "both", "to-android", "to-host", "off" };
	unsigned long to_android, to_host;

	clipsync_counts(in->clip, &to_android, &to_host);
	fprintf(f, "{\"keyboard\": \"%s\", \"pointer\": \"%s\", \"ime\": %s, \"captured\": %s, \"keys\": %lu, "
	           "\"buttons\": %lu, \"texts\": %lu, \"texts_failed\": %lu, \"clipboard\": \"%s\", "
	           "\"clip_to_android\": %lu, \"clip_to_host\": %lu, \"game\": %s}",
	        in->cfg.kbd == KBD_RAW ? "raw" : "auto", in->cfg.ptr == PTR_TOUCH ? "touch" : "mouse",
	        ime_ready(in->ime) ? "true" : "false", in->captured ? "true" : "false", in->n_keys, in->n_buttons,
	        in->n_texts, in->n_text_failed, clip_names[in->cfg.clip], to_android, to_host,
	        in->game_on ? "true" : "false");
}
