/* SPDX-License-Identifier: GPL-3.0-or-later
 *
 * "Some other X11 program" for the clipboard tests, independent of the code under test:
 *   xpeer set [--incr] [--latin1] [--image] [--mute]   serve stdin on CLIPBOARD until somebody else takes it
 *   xpeer get [TARGET]                                 print CLIPBOARD as TARGET (default UTF8_STRING)
 *   xpeer owner                                        print the owner window of CLIPBOARD (0 = none)
 * set prints "owned" once it owns the selection. get exits 3 if there is nothing for that target.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <poll.h>
#include <xcb/xcb.h>

#define CHUNK 4096

static xcb_connection_t *c;

static xcb_atom_t atom(const char *name)
{
	xcb_intern_atom_reply_t *r = xcb_intern_atom_reply(c, xcb_intern_atom(c, 0, (uint16_t)strlen(name), name), NULL);
	xcb_atom_t a = r ? r->atom : 0;

	free(r);
	return a;
}

static xcb_generic_event_t *next_event(void)
{
	xcb_generic_event_t *ev;
	struct pollfd p = { xcb_get_file_descriptor(c), POLLIN, 0 };

	xcb_flush(c);
	while (!(ev = xcb_poll_for_event(c))) {
		if (xcb_connection_has_error(c) || poll(&p, 1, 4000) <= 0)
			return NULL;
	}
	return ev;
}

int main(int argc, char **argv)
{
	xcb_window_t win;
	xcb_screen_t *screen;
	uint32_t mask = XCB_EVENT_MASK_PROPERTY_CHANGE;
	xcb_atom_t clipboard, prop, incr_atom;
	const char *op = argc > 1 ? argv[1] : "";

	c = xcb_connect(NULL, NULL);
	if (xcb_connection_has_error(c))
		return 1;
	screen = xcb_setup_roots_iterator(xcb_get_setup(c)).data;
	win = xcb_generate_id(c);
	xcb_create_window(c, 0, win, screen->root, -5, -5, 1, 1, 0, XCB_WINDOW_CLASS_INPUT_ONLY, XCB_COPY_FROM_PARENT,
	                  XCB_CW_EVENT_MASK, &mask);
	clipboard = atom("CLIPBOARD");
	prop = atom("XPEER");
	incr_atom = atom("INCR");

	if (!strcmp(op, "owner")) {
		xcb_get_selection_owner_reply_t *r = xcb_get_selection_owner_reply(c, xcb_get_selection_owner(c, clipboard), NULL);

		printf("%u\n", r ? r->owner : 0);
		free(r);
		return 0;
	}
	if (!strcmp(op, "get")) {
		xcb_atom_t target = atom(argc > 2 ? argv[2] : "UTF8_STRING");
		int incr = 0;
		xcb_generic_event_t *ev;

		xcb_convert_selection(c, win, clipboard, target, prop, XCB_CURRENT_TIME);
		while ((ev = next_event()) != NULL) {
			uint8_t type = ev->response_type & 0x7f;
			int go = 0;

			if (type == XCB_SELECTION_NOTIFY) {
				if (!((xcb_selection_notify_event_t *)ev)->property)
					return 3;
				go = 1;
			} else if (type == XCB_PROPERTY_NOTIFY && incr) {
				xcb_property_notify_event_t *p = (xcb_property_notify_event_t *)ev;

				go = p->atom == prop && p->state == XCB_PROPERTY_NEW_VALUE;
			}
			free(ev);
			if (go) {
				xcb_get_property_reply_t *r = xcb_get_property_reply(
				    c, xcb_get_property(c, 1, win, prop, XCB_GET_PROPERTY_TYPE_ANY, 0, 1 << 22), NULL);
				int len = r ? xcb_get_property_value_length(r) : 0;

				if (!r)
					return 1;
				if (r->type == incr_atom) {
					incr = 1;
				} else if (r->type == XCB_ATOM_ATOM) {
					xcb_atom_t *a = xcb_get_property_value(r);
					int i;

					for (i = 0; i < len / 4; i++) {
						xcb_get_atom_name_reply_t *n = xcb_get_atom_name_reply(c, xcb_get_atom_name(c, a[i]), NULL);

						if (n)
							printf("%.*s\n", xcb_get_atom_name_name_length(n), xcb_get_atom_name_name(n));
						free(n);
					}
					return 0;
				} else {
					fwrite(xcb_get_property_value(r), 1, (size_t)len, stdout);
					if (!incr || !len)
						return 0;
				}
				free(r);
			}
		}
		return 2;                 /* the owner did not answer */
	}
	if (!strcmp(op, "set")) {
		static char data[4 << 20];
		size_t len = fread(data, 1, sizeof(data), stdin), off = 0;
		int use_incr = 0, latin1 = 0, image = 0, mute = 0, i;
		xcb_atom_t utf8 = atom("UTF8_STRING"), png = atom("image/png"), dprop = 0, dtarget = 0;
		xcb_window_t req = 0;

		for (i = 2; i < argc; i++) {
			use_incr |= !strcmp(argv[i], "--incr");
			latin1 |= !strcmp(argv[i], "--latin1");
			image |= !strcmp(argv[i], "--image");
			mute |= !strcmp(argv[i], "--mute");
		}
		xcb_set_selection_owner(c, win, clipboard, XCB_CURRENT_TIME);
		free(xcb_get_selection_owner_reply(c, xcb_get_selection_owner(c, clipboard), NULL));
		puts("owned");
		fflush(stdout);
		for (;;) {
			struct pollfd p = { xcb_get_file_descriptor(c), POLLIN, 0 };
			xcb_generic_event_t *ev;

			xcb_flush(c);
			while (!(ev = xcb_poll_for_event(c))) {
				if (xcb_connection_has_error(c))
					return 0;
				poll(&p, 1, -1);
			}
			switch (ev->response_type & 0x7f) {
			case XCB_SELECTION_CLEAR:
				puts("lost");
				return 0;
			case XCB_SELECTION_REQUEST: {
				xcb_selection_request_event_t *e = (xcb_selection_request_event_t *)ev;
				xcb_selection_notify_event_t n = { .response_type = XCB_SELECTION_NOTIFY, .time = e->time,
					.requestor = e->requestor, .selection = e->selection, .target = e->target, .property = 0 };
				xcb_atom_t want = image ? png : latin1 ? XCB_ATOM_STRING : utf8;

				if (mute)
					break;
				if (e->target == want) {
					if (use_incr) {
						uint32_t size = (uint32_t)len;

						req = e->requestor;
						dprop = e->property;
						dtarget = e->target;
						off = 0;
						xcb_change_window_attributes(c, req, XCB_CW_EVENT_MASK, &mask);
						xcb_change_property(c, XCB_PROP_MODE_REPLACE, req, dprop, incr_atom, 32, 1, &size);
					} else {
						xcb_change_property(c, XCB_PROP_MODE_REPLACE, e->requestor, e->property, e->target, 8,
						                    (uint32_t)len, data);
					}
					n.property = e->property;
				}
				xcb_send_event(c, 0, e->requestor, 0, (const char *)&n);
				break;
			}
			case XCB_PROPERTY_NOTIFY: {
				xcb_property_notify_event_t *e = (xcb_property_notify_event_t *)ev;

				if (req && e->window == req && e->atom == dprop && e->state == XCB_PROPERTY_DELETE) {
					size_t part = len - off < CHUNK ? len - off : CHUNK;

					xcb_change_property(c, XCB_PROP_MODE_REPLACE, req, dprop, dtarget, 8, (uint32_t)part, data + off);
					off += part;
					if (!part)
						req = 0;
				}
				break;
			}
			}
			free(ev);
		}
	}
	fprintf(stderr, "usage: xpeer set|get|owner\n");
	return 64;
}
