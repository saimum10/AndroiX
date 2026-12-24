/* SPDX-License-Identifier: GPL-3.0-or-later
 *
 * AndroiX (Phase 4): the target side of XDND version 5, for text/uri-list only.
 * Enter -> Position (we answer Status) -> Drop (we ask for the XdndSelection) -> SelectionNotify
 * (we read the list, start `androix drop -- FILE...` and answer Finished).
 */
#define _GNU_SOURCE
#include "bridge.h"
#include "dropuri.h"
#include "xdnd.h"

#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>

#define XDND_VERSION 5
#define MAX_LIST_BYTES (256 * 1024)

static struct {
	xcb_atom_t aware, enter, position, status, leave, drop, finished, selection, type_list, copy,
	    uri_list, property;
	xcb_window_t source, target;
	uint32_t version;
	bool has_uris;          /* the current drag offers files */
	bool waiting;           /* dropped; waiting for the selection */
} dnd;

static xcb_atom_t atom(xcb_connection_t *c, const char *name)
{
	xcb_intern_atom_reply_t *r = xcb_intern_atom_reply(c, xcb_intern_atom(c, 0, (uint16_t)strlen(name), name), NULL);
	xcb_atom_t a = r ? r->atom : XCB_ATOM_NONE;

	free(r);
	return a;
}

void xdnd_init(struct x11 *x)
{
	xcb_connection_t *c = x->conn;

	memset(&dnd, 0, sizeof(dnd));
	dnd.aware = atom(c, "XdndAware");
	dnd.enter = atom(c, "XdndEnter");
	dnd.position = atom(c, "XdndPosition");
	dnd.status = atom(c, "XdndStatus");
	dnd.leave = atom(c, "XdndLeave");
	dnd.drop = atom(c, "XdndDrop");
	dnd.finished = atom(c, "XdndFinished");
	dnd.selection = atom(c, "XdndSelection");
	dnd.type_list = atom(c, "XdndTypeList");
	dnd.copy = atom(c, "XdndActionCopy");
	dnd.uri_list = atom(c, "text/uri-list");
	dnd.property = atom(c, "ANDROIX_DROP");
}

void xdnd_advertise(struct x11 *x, xcb_window_t win)
{
	const xcb_atom_t version = XDND_VERSION;

	xcb_change_property(x->conn, XCB_PROP_MODE_REPLACE, win, dnd.aware, XCB_ATOM_ATOM, 32, 1, &version);
}

static void reply(struct x11 *x, xcb_atom_t type, uint32_t flags, uint32_t action)
{
	xcb_client_message_event_t ev;

	memset(&ev, 0, sizeof(ev));
	ev.response_type = XCB_CLIENT_MESSAGE;
	ev.format = 32;
	ev.window = dnd.source;
	ev.type = type;
	ev.data.data32[0] = dnd.target;
	ev.data.data32[1] = flags;
	if (type == dnd.status)
		ev.data.data32[4] = action;
	else
		ev.data.data32[2] = action;
	xcb_send_event(x->conn, 0, dnd.source, XCB_EVENT_MASK_NO_EVENT, (const char *)&ev);
	xcb_flush(x->conn);
}

static void finish(struct x11 *x, bool ok)
{
	reply(x, dnd.finished, ok ? 1 : 0, ok ? dnd.copy : XCB_ATOM_NONE);
	dnd.source = dnd.target = XCB_NONE;
	dnd.has_uris = dnd.waiting = false;
}

static bool offers_uris(struct x11 *x, const xcb_client_message_event_t *e)
{
	bool found = false;
	int i;

	if (!(e->data.data32[1] & 1)) {
		for (i = 2; i < 5; i++)
			found |= e->data.data32[i] == dnd.uri_list;
		return found;
	}
	xcb_get_property_reply_t *r = xcb_get_property_reply(
	    x->conn, xcb_get_property(x->conn, 0, dnd.source, dnd.type_list, XCB_ATOM_ATOM, 0, 256), NULL);

	if (r && r->format == 32) {
		const xcb_atom_t *a = xcb_get_property_value(r);
		int n = xcb_get_property_value_length(r) / 4;

		for (i = 0; i < n; i++)
			found |= a[i] == dnd.uri_list;
	}
	free(r);
	return found;
}

/* `androix drop -- FILE...`, double forked so that the bridge has no child to wait for. */
static void run_handler(char *const *paths, size_t n)
{
	const char *handler = getenv("ANDROIX_DROP_HANDLER");
	const char *argv[DROP_MAX_FILES + 4];
	size_t i;
	pid_t pid;

	if (!handler || !*handler)
		handler = "androix";
	argv[0] = handler;
	argv[1] = "drop";
	argv[2] = "--";
	for (i = 0; i < n; i++)
		argv[3 + i] = paths[i];
	argv[3 + n] = NULL;

	pid = fork();
	if (pid < 0) {
		LOGW("drag and drop: cannot start %s", handler);
		return;
	}
	if (pid == 0) {
		if (fork() == 0) {
			sigset_t none;
			int fd;

			setsid();
			sigemptyset(&none);                 /* the event loop blocks its signals */
			sigprocmask(SIG_SETMASK, &none, NULL);
			signal(SIGPIPE, SIG_DFL);
			for (fd = 3; fd < 1024; fd++)
				close(fd);
			execvp(handler, (char *const *)argv);
			/* stderr is the bridge log */
			dprintf(STDERR_FILENO, "androix-bridge: drag and drop: cannot run %s\n", handler);
			_exit(127);
		}
		_exit(0);
	}
	waitpid(pid, NULL, 0);
}

static void on_data(struct x11 *x, const xcb_selection_notify_event_t *e)
{
	char *paths[DROP_MAX_FILES];
	char host[256] = "";
	size_t n = 0, i;

	if (e->property != XCB_NONE) {
		xcb_get_property_reply_t *r = xcb_get_property_reply(
		    x->conn,
		    xcb_get_property(x->conn, 1, e->requestor, e->property, XCB_GET_PROPERTY_TYPE_ANY, 0,
		                     MAX_LIST_BYTES / 4),
		    NULL);

		if (r && r->format == 8 && r->bytes_after == 0) {
			if (gethostname(host, sizeof(host) - 1) != 0)
				host[0] = '\0';
			n = drop_parse_uri_list(xcb_get_property_value(r), (size_t)xcb_get_property_value_length(r),
			                        host, paths, DROP_MAX_FILES);
		}
		free(r);
	}
	if (n) {
		LOGI("drag and drop: %zu file(s)", n);
		run_handler(paths, n);
	} else {
		LOGW("drag and drop: nothing usable was dropped (only local files can be)");
	}
	for (i = 0; i < n; i++)
		free(paths[i]);
	finish(x, n > 0);
}

bool xdnd_event(struct x11 *x, xcb_generic_event_t *ev)
{
	uint8_t type = ev->response_type & 0x7f;

	if (type == XCB_SELECTION_NOTIFY) {
		const xcb_selection_notify_event_t *e = (const xcb_selection_notify_event_t *)ev;

		if (e->selection != dnd.selection)
			return false;                   /* clipboard or paste: not ours */
		if (dnd.waiting && e->requestor == dnd.target)
			on_data(x, e);
		return true;
	}
	if (type != XCB_CLIENT_MESSAGE)
		return false;

	const xcb_client_message_event_t *e = (const xcb_client_message_event_t *)ev;

	if (e->format != 32 ||
	    (e->type != dnd.enter && e->type != dnd.position && e->type != dnd.leave && e->type != dnd.drop))
		return false;
	if (e->type == dnd.enter) {
		dnd.source = e->data.data32[0];
		dnd.target = e->window;
		dnd.version = e->data.data32[1] >> 24;
		dnd.waiting = false;
		dnd.has_uris = dnd.version >= 3 && offers_uris(x, e);
		return true;
	}
	if (e->data.data32[0] != dnd.source || e->window != dnd.target)
		return true;                            /* not the drag we accepted */
	if (e->type == dnd.position) {
		reply(x, dnd.status, dnd.has_uris ? 1 : 0, dnd.has_uris ? dnd.copy : XCB_ATOM_NONE);
	} else if (e->type == dnd.leave) {
		dnd.source = dnd.target = XCB_NONE;
		dnd.has_uris = false;
	} else if (!dnd.has_uris) {
		finish(x, false);
	} else {
		dnd.waiting = true;
		xcb_convert_selection(x->conn, dnd.target, dnd.selection, dnd.uri_list, dnd.property,
		                      e->data.data32[2]);
		xcb_flush(x->conn);
	}
	return true;
}
