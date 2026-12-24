/* SPDX-License-Identifier: GPL-3.0-or-later
 * Test only: the drag source side of XDND. `androix-xdnd-source WINDOW URI-LIST` drops URI-LIST on
 * WINDOW and prints "accepted" or "rejected". */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <xcb/xcb.h>

static xcb_connection_t *c;
static xcb_window_t me, target;

static xcb_atom_t atom(const char *n)
{
	xcb_intern_atom_reply_t *r = xcb_intern_atom_reply(c, xcb_intern_atom(c, 0, (uint16_t)strlen(n), n), NULL);
	xcb_atom_t a = r ? r->atom : 0;

	free(r);
	return a;
}

static void send(const char *type, uint32_t d1, uint32_t d2, uint32_t d3, uint32_t d4)
{
	xcb_client_message_event_t e;

	memset(&e, 0, sizeof(e));
	e.response_type = XCB_CLIENT_MESSAGE;
	e.format = 32;
	e.window = target;
	e.type = atom(type);
	e.data.data32[0] = me;
	e.data.data32[1] = d1;
	e.data.data32[2] = d2;
	e.data.data32[3] = d3;
	e.data.data32[4] = d4;
	xcb_send_event(c, 0, target, 0, (const char *)&e);
	xcb_flush(c);
}

int main(int argc, char **argv)
{
	xcb_screen_t *s;
	xcb_generic_event_t *ev;
	int tries;

	if (argc != 3)
		return 2;
	c = xcb_connect(NULL, NULL);
	if (xcb_connection_has_error(c))
		return 2;
	s = xcb_setup_roots_iterator(xcb_get_setup(c)).data;
	target = (xcb_window_t)strtoul(argv[1], NULL, 0);
	me = xcb_generate_id(c);
	xcb_create_window(c, 0, me, s->root, 0, 0, 1, 1, 0, XCB_WINDOW_CLASS_INPUT_ONLY, 0, 0, NULL);
	xcb_set_selection_owner(c, me, atom("XdndSelection"), XCB_CURRENT_TIME);
	send("XdndEnter", 5u << 24, atom("text/uri-list"), 0, 0);
	send("XdndPosition", 0, 0, XCB_CURRENT_TIME, atom("XdndActionCopy"));
	for (tries = 0; tries < 500; tries++) {
		ev = xcb_poll_for_event(c);
		if (!ev) {
			usleep(10000);
			continue;
		}
		if ((ev->response_type & 0x7f) == XCB_CLIENT_MESSAGE) {
			xcb_client_message_event_t *m = (xcb_client_message_event_t *)ev;

			if (m->type == atom("XdndStatus")) {
				if (!(m->data.data32[1] & 1))
					break;
				send("XdndDrop", 0, XCB_CURRENT_TIME, 0, 0);
			} else if (m->type == atom("XdndFinished")) {
				puts(m->data.data32[1] & 1 ? "accepted" : "rejected");
				return 0;
			}
		} else if ((ev->response_type & 0x7f) == XCB_SELECTION_REQUEST) {
			xcb_selection_request_event_t *q = (xcb_selection_request_event_t *)ev;
			xcb_selection_notify_event_t n;

			xcb_change_property(c, XCB_PROP_MODE_REPLACE, q->requestor, q->property, q->target, 8,
			                    (uint32_t)strlen(argv[2]), argv[2]);
			memset(&n, 0, sizeof(n));
			n.response_type = XCB_SELECTION_NOTIFY;
			n.requestor = q->requestor;
			n.selection = q->selection;
			n.target = q->target;
			n.property = q->property;
			xcb_send_event(c, 0, q->requestor, 0, (const char *)&n);
			xcb_flush(c);
		}
		free(ev);
	}
	puts("rejected");
	return 1;
}
