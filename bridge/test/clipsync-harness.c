/* SPDX-License-Identifier: GPL-3.0-or-later
 *
 * Test server for src/clipsync.c: a Wayland display with only a seat and wl_data_device_manager, plus
 * the X11 connection. tests/test_clipsync.py plays Android on the socket and controls it over stdin:
 *   focus | blur | typed TEXT | mode both|to-android|to-host|off | counts | quit
 * Every command is answered with "ok ..." on stdout.
 */
#define _GNU_SOURCE
#include "clipsync.h"
#include "bridge.h"

#include <signal.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static struct wl_list devices;
static struct clipsync *clip;
static struct wl_display *display;
static xcb_connection_t *conn;
static bool focused, running = true;

static struct wl_client *focused_client(void *data)
{
	struct wl_resource *dev;

	(void)data;
	if (focused)
		wl_resource_for_each(dev, &devices)
			return wl_resource_get_client(dev);
	return NULL;
}

static void destroy_req(struct wl_client *c, struct wl_resource *r) { (void)c; wl_resource_destroy(r); }
static void unlink_res(struct wl_resource *r) { wl_list_remove(wl_resource_get_link(r)); }

static void start_drag(struct wl_client *c, struct wl_resource *r, struct wl_resource *s, struct wl_resource *o,
                       struct wl_resource *i, uint32_t serial)
{ (void)c; (void)r; (void)s; (void)o; (void)i; (void)serial; }

static void set_selection(struct wl_client *c, struct wl_resource *r, struct wl_resource *source, uint32_t serial)
{
	(void)c; (void)r; (void)serial;
	clipsync_android_selection(clip, source);
}

static const struct wl_data_device_interface device_impl = {
	.start_drag = start_drag, .set_selection = set_selection, .release = destroy_req,
};

static void create_source(struct wl_client *c, struct wl_resource *mgr, uint32_t id)
{
	clipsync_new_source(clip, c, wl_resource_get_version(mgr), id);
}

static void get_device(struct wl_client *c, struct wl_resource *mgr, uint32_t id, struct wl_resource *seat)
{
	struct wl_resource *r = wl_resource_create(c, &wl_data_device_interface, wl_resource_get_version(mgr), id);

	(void)seat;
	if (!r)
		return;
	wl_resource_set_implementation(r, &device_impl, NULL, unlink_res);
	wl_list_insert(&devices, wl_resource_get_link(r));
	clipsync_device_added(clip);
}

static const struct wl_data_device_manager_interface ddm_impl = {
	.create_data_source = create_source, .get_data_device = get_device,
};

static void ddm_bind(struct wl_client *c, void *data, uint32_t version, uint32_t id)
{
	struct wl_resource *r = wl_resource_create(c, &wl_data_device_manager_interface, (int)version, id);

	if (r)
		wl_resource_set_implementation(r, &ddm_impl, data, NULL);
}

static void seat_bind(struct wl_client *c, void *data, uint32_t version, uint32_t id)
{
	(void)data;
	wl_resource_create(c, &wl_seat_interface, (int)version, id);
}

static void drain_x(void)
{
	xcb_generic_event_t *ev;

	while ((ev = xcb_poll_for_event(conn)) != NULL) {
		clipsync_event(clip, ev);
		free(ev);
	}
	if (xcb_connection_has_error(conn))
		running = false;
}

static int x_cb(int fd, uint32_t mask, void *data)
{
	(void)fd; (void)mask; (void)data;
	drain_x();
	return 0;
}

static void command(char *line)
{
	unsigned long a, h;
	static const char *const modes[] = { "both", "to-android", "to-host", "off" };
	int i;

	if (!strcmp(line, "focus")) {
		focused = true;
		clipsync_sync(clip);
	} else if (!strcmp(line, "blur")) {
		focused = false;
	} else if (!strncmp(line, "typed ", 6)) {
		clipsync_note_typed(clip, line + 6);
	} else if (!strncmp(line, "mode ", 5)) {
		for (i = 0; i < 4; i++)
			if (!strcmp(line + 5, modes[i]))
				clipsync_set_mode(clip, (enum clip_mode)i);
	} else if (!strcmp(line, "quit")) {
		running = false;
	}
	clipsync_counts(clip, &a, &h);
	printf("ok %lu %lu\n", a, h);
	fflush(stdout);
}

static int stdin_cb(int fd, uint32_t mask, void *data)
{
	static char buf[4096];
	static size_t len;
	ssize_t n;
	char *nl;

	(void)mask; (void)data;
	n = read(fd, buf + len, sizeof(buf) - 1 - len);
	if (n <= 0) {
		running = false;
		return 0;
	}
	len += (size_t)n;
	buf[len] = '\0';
	while ((nl = strchr(buf, '\n')) != NULL) {
		*nl = '\0';
		command(buf);
		len -= (size_t)(nl + 1 - buf);
		memmove(buf, nl + 1, len + 1);
	}
	return 0;
}

int main(int argc, char **argv)
{
	const char *socket = argc > 1 ? argv[1] : "clip-test";
	struct wl_event_loop *loop;
	struct clipsync_host host = { NULL, &devices, focused_client };
	xcb_screen_t *screen;
	struct wl_event_source *x_src, *in_src;

	signal(SIGPIPE, SIG_IGN);
	wl_list_init(&devices);
	conn = xcb_connect(NULL, NULL);
	if (xcb_connection_has_error(conn)) {
		fprintf(stderr, "harness: no X display\n");
		return 1;
	}
	screen = xcb_setup_roots_iterator(xcb_get_setup(conn)).data;
	display = wl_display_create();
	if (!display || wl_display_add_socket(display, socket) != 0) {
		fprintf(stderr, "harness: cannot create the Wayland socket %s\n", socket);
		return 1;
	}
	loop = wl_display_get_event_loop(display);
	clip = clipsync_create(loop, conn, screen->root, &host, CLIP_BOTH);
	if (!clip)
		return 1;
	wl_global_create(display, &wl_data_device_manager_interface, 3, NULL, ddm_bind);
	wl_global_create(display, &wl_seat_interface, 5, NULL, seat_bind);
	x_src = wl_event_loop_add_fd(loop, xcb_get_file_descriptor(conn), WL_EVENT_READABLE, x_cb, NULL);
	in_src = wl_event_loop_add_fd(loop, STDIN_FILENO, WL_EVENT_READABLE, stdin_cb, NULL);
	printf("ready\n");
	fflush(stdout);
	while (running) {
		drain_x();           /* events a blocking reply may already have queued */
		xcb_flush(conn);
		wl_display_flush_clients(display);
		if (wl_event_loop_dispatch(loop, 100) < 0)
			break;
	}
	wl_display_destroy_clients(display);
	clipsync_destroy(clip);
	wl_event_source_remove(x_src);
	wl_event_source_remove(in_src);
	wl_display_destroy(display);
	xcb_disconnect(conn);
	return 0;
}
