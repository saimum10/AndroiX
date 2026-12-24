/* SPDX-License-Identifier: GPL-3.0-or-later
 *
 * zwp_linux_dmabuf_v1 (version 3): what Waydroid's hwcomposer uses for GPU buffers (gralloc "gbm"
 * and "minigbm_*"). Buffers are imported with GBM and read back into XRGB8888 for X11, so Android
 * renders on the GPU while the last step (bridge -> X) is still a CPU copy: not zero-copy.
 *
 * The device "mmap" is a test backend without a GPU (linear fds mapped directly).
 */
#ifndef ANDROIX_DMABUF_H
#define ANDROIX_DMABUF_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <wayland-server.h>

struct dmabuf_dev;
struct dmabuf;

struct dmabuf_handler {
	void *data;
	/* Creates the wl_buffer for d (id 0: a server side id) and takes ownership of d.
	 * On failure it returns NULL after destroying d. */
	struct wl_resource *(*new_buffer)(void *data, struct wl_client *c, uint32_t id, struct dmabuf *d);
	void (*bound)(void *data, struct wl_client *c, uint32_t version);
};

/* node: a DRM render node, "mmap" (tests), or NULL to try /dev/dri/renderD128..135.
 * Returns NULL and fills why when GPU buffers cannot be displayed. */
struct dmabuf_dev *dmabuf_dev_open(const char *node, char *why, size_t why_len);
/* Allocate, export, import and read one buffer: proves the whole path works on this device. */
bool dmabuf_dev_selftest(struct dmabuf_dev *dev, char *why, size_t why_len);
const char *dmabuf_dev_node(const struct dmabuf_dev *dev);
void dmabuf_dev_close(struct dmabuf_dev *dev);

bool dmabuf_global_create(struct wl_display *display, struct dmabuf_dev *dev, const struct dmabuf_handler *h);

int dmabuf_width(const struct dmabuf *d);
int dmabuf_height(const struct dmabuf *d);
bool dmabuf_has_alpha(const struct dmabuf *d);
bool dmabuf_usable(const struct dmabuf *d);      /* false: the import failed, nothing to show */
/* Converts the rectangle to XRGB8888 at dst + y * dst_stride_px + x (same coordinates as the buffer). */
bool dmabuf_read(struct dmabuf *d, uint32_t *dst, size_t dst_stride_px, int x, int y, int w, int h);
void dmabuf_destroy(struct dmabuf *d);

#endif
