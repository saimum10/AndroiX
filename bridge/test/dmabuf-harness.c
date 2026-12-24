/* SPDX-License-Identifier: GPL-3.0-or-later
 *
 * Test only: serves zwp_linux_dmabuf_v1 from src/dmabuf.c on a socket and prints, for every buffer
 * a client creates, what the bridge would read from it. tests/test_dmabuf.py plays Android.
 *
 *   androix-dmabuf-harness SOCKET [NODE]      (NODE defaults to "mmap": no GPU needed)
 */
#include "dmabuf.h"

#include <stdio.h>
#include <stdlib.h>

static void buffer_gone(struct wl_resource *r)
{
	dmabuf_destroy(wl_resource_get_user_data(r));
}

static void buffer_destroy_req(struct wl_client *c, struct wl_resource *r)
{
	(void)c;
	wl_resource_destroy(r);
}

static const struct wl_buffer_interface buffer_impl = { .destroy = buffer_destroy_req };

static struct wl_resource *new_buffer(void *data, struct wl_client *c, uint32_t id, struct dmabuf *d)
{
	struct wl_resource *r = wl_resource_create(c, &wl_buffer_interface, 1, id);
	int w = dmabuf_width(d), h = dmabuf_height(d), i;
	uint32_t *px = calloc((size_t)w * (size_t)h, 4);

	(void)data;
	if (!r || !px) {
		free(px);
		dmabuf_destroy(d);
		wl_client_post_no_memory(c);
		return NULL;
	}
	wl_resource_set_implementation(r, &buffer_impl, d, buffer_gone);
	printf("buffer %dx%d usable=%d", w, h, dmabuf_usable(d));
	if (dmabuf_usable(d) && dmabuf_read(d, px, (size_t)w, 0, 0, w, h))
		for (i = 0; i < w * h && i < 8; i++)
			printf(" %08x", (unsigned)px[i]);
	printf("\n");
	fflush(stdout);
	free(px);
	return r;
}

int main(int argc, char **argv)
{
	struct dmabuf_handler handler = { NULL, new_buffer, NULL };
	struct wl_display *display;
	struct dmabuf_dev *dev;
	char why[160] = "";

	if (argc < 2) {
		fprintf(stderr, "usage: %s SOCKET [NODE]\n", argv[0]);
		return 2;
	}
	dev = dmabuf_dev_open(argc > 2 ? argv[2] : "mmap", why, sizeof(why));
	display = wl_display_create();
	if (!dev || !display || wl_display_add_socket(display, argv[1]) != 0 ||
	    !dmabuf_global_create(display, dev, &handler)) {
		fprintf(stderr, "harness: %s\n", why[0] ? why : "cannot start");
		return 1;
	}
	printf("ready\n");
	fflush(stdout);
	wl_display_run(display);
	wl_display_destroy_clients(display);
	wl_display_destroy(display);
	dmabuf_dev_close(dev);
	return 0;
}
