/* SPDX-License-Identifier: GPL-3.0-or-later */
#define _GNU_SOURCE
#include "dmabuf.h"
#include "pixconv.h"

#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <unistd.h>

#include <linux/dma-buf.h>

#ifdef HAVE_GBM
#include <gbm.h>
#endif

#include "linux-dmabuf-unstable-v1-server-protocol.h"

#define MOD_LINEAR  0ull
#define MOD_INVALID 0x00ffffffffffffffull     /* "implicit": the kernel driver knows the layout */
#define MAX_PLANES  4

static const uint32_t formats[] = { PIX_ARGB8888, PIX_XRGB8888, PIX_ABGR8888, PIX_XBGR8888, PIX_RGB565 };

struct dmabuf_dev {
	char node[64];
	bool mmap_only;
	int fd;
#ifdef HAVE_GBM
	struct gbm_device *gbm;
#endif
	struct dmabuf_handler h;
};

struct dmabuf {
	struct dmabuf_dev *dev;
	int fd, width, height;
	uint32_t format, stride, offset;
	uint64_t modifier;
	bool y_invert, usable;
#ifdef HAVE_GBM
	struct gbm_bo *bo;
#endif
};

struct params {
	struct dmabuf_dev *dev;
	int fd[MAX_PLANES];
	uint32_t offset[MAX_PLANES], stride[MAX_PLANES];
	uint64_t modifier;
};

/* ---- device ------------------------------------------------------------------------------ */
static struct dmabuf_dev *open_node(const char *node, char *why, size_t why_len)
{
	struct dmabuf_dev *dev = calloc(1, sizeof(*dev));

	if (!dev) {
		snprintf(why, why_len, "out of memory");
		return NULL;
	}
	dev->fd = -1;
	snprintf(dev->node, sizeof(dev->node), "%s", node);
	if (strcmp(node, "mmap") == 0) {
		dev->mmap_only = true;
		return dev;
	}
#ifdef HAVE_GBM
	dev->fd = open(node, O_RDWR | O_CLOEXEC);
	if (dev->fd < 0) {
		snprintf(why, why_len, "cannot open %s: %s", node, strerror(errno));
		goto fail;
	}
	dev->gbm = gbm_create_device(dev->fd);
	if (!dev->gbm) {
		snprintf(why, why_len, "%s: GBM cannot use this device", node);
		goto fail;
	}
	return dev;
fail:
	dmabuf_dev_close(dev);
	return NULL;
#else
	snprintf(why, why_len, "this androix-bridge was built without GBM (libgbm-dev)");
	free(dev);
	return NULL;
#endif
}

/* The engine never gives Android an "nvidia" node (tools/helpers/gpu.py): do not pick one either. */
static bool is_nvidia(int minor)
{
	char path[64], target[256];
	const char *name;
	ssize_t n;

	snprintf(path, sizeof(path), "/sys/class/drm/renderD%d/device/driver", minor);
	n = readlink(path, target, sizeof(target) - 1);
	if (n <= 0)
		return false;
	target[n] = '\0';
	name = strrchr(target, '/');
	return strcmp(name ? name + 1 : target, "nvidia") == 0;
}

struct dmabuf_dev *dmabuf_dev_open(const char *node, char *why, size_t why_len)
{
	char path[32];
	int i;

	if (node)
		return open_node(node, why, why_len);
	snprintf(why, why_len, "no /dev/dri/renderD* node");
	for (i = 128; i < 136; i++) {
		struct dmabuf_dev *dev;

		snprintf(path, sizeof(path), "/dev/dri/renderD%d", i);
		if (access(path, F_OK) != 0 || is_nvidia(i))
			continue;
		dev = open_node(path, why, why_len);
		if (dev)
			return dev;
	}
	return NULL;
}

const char *dmabuf_dev_node(const struct dmabuf_dev *dev)
{
	return dev->node;
}

void dmabuf_dev_close(struct dmabuf_dev *dev)
{
	if (!dev)
		return;
#ifdef HAVE_GBM
	if (dev->gbm)
		gbm_device_destroy(dev->gbm);
#endif
	if (dev->fd >= 0)
		close(dev->fd);
	free(dev);
}

/* ---- buffers ----------------------------------------------------------------------------- */
static bool fd_holds(const struct dmabuf *d)
{
	off_t size = lseek(d->fd, 0, SEEK_END);

	return size >= 0 && (uint64_t)size >= (uint64_t)d->offset + (uint64_t)d->stride * (uint64_t)d->height;
}

static bool import(struct dmabuf *d)
{
	if (d->dev->mmap_only)
		return d->modifier == MOD_LINEAR && fd_holds(d);
#ifdef HAVE_GBM
	if (d->modifier != MOD_INVALID) {
		struct gbm_import_fd_modifier_data m;

		memset(&m, 0, sizeof(m));
		m.width = (uint32_t)d->width;
		m.height = (uint32_t)d->height;
		m.format = d->format;
		m.num_fds = 1;
		m.fds[0] = d->fd;
		m.strides[0] = (int)d->stride;
		m.offsets[0] = (int)d->offset;
		m.modifier = d->modifier;
		d->bo = gbm_bo_import(d->dev->gbm, GBM_BO_IMPORT_FD_MODIFIER, &m, GBM_BO_USE_RENDERING);
	}
	/* the old import has no offset or modifier: only right for implicit and linear layouts */
	if (!d->bo && d->offset == 0 && (d->modifier == MOD_INVALID || d->modifier == MOD_LINEAR)) {
		struct gbm_import_fd_data f = { d->fd, (uint32_t)d->width, (uint32_t)d->height, d->stride, d->format };

		d->bo = gbm_bo_import(d->dev->gbm, GBM_BO_IMPORT_FD, &f, GBM_BO_USE_RENDERING);
	}
	return d->bo != NULL;
#else
	return false;
#endif
}

static bool read_linear(struct dmabuf *d, uint32_t *dst, size_t dst_stride, int x, int y, int w, int h)
{
	struct dma_buf_sync sync = { .flags = DMA_BUF_SYNC_START | DMA_BUF_SYNC_READ };
	size_t len = (size_t)d->offset + (size_t)d->stride * (size_t)d->height;
	int top = d->y_invert ? d->height - y - h : y;
	uint8_t *map;

	if (!fd_holds(d))
		return false;
	map = mmap(NULL, len, PROT_READ, MAP_SHARED, d->fd, 0);
	if (map == MAP_FAILED)
		return false;
	(void)ioctl(d->fd, DMA_BUF_IOCTL_SYNC, &sync);    /* fails harmlessly on a test memfd */
	pixconv_rect(dst + (size_t)y * dst_stride + x, dst_stride,
	             map + d->offset + (size_t)top * d->stride + (size_t)x * (size_t)pixconv_bpp(d->format),
	             d->stride, w, h, d->format, d->y_invert);
	sync.flags = DMA_BUF_SYNC_END | DMA_BUF_SYNC_READ;
	(void)ioctl(d->fd, DMA_BUF_IOCTL_SYNC, &sync);
	munmap(map, len);
	return true;
}

bool dmabuf_read(struct dmabuf *d, uint32_t *dst, size_t dst_stride, int x, int y, int w, int h)
{
	if (!d->usable || x < 0 || y < 0 || w <= 0 || h <= 0 || x > d->width - w || y > d->height - h)
		return false;
#ifdef HAVE_GBM
	if (d->bo) {
		int top = d->y_invert ? d->height - y - h : y;
		uint32_t stride = 0;
		void *cookie = NULL;
		void *map = gbm_bo_map(d->bo, (uint32_t)x, (uint32_t)top, (uint32_t)w, (uint32_t)h,
		                       GBM_BO_TRANSFER_READ, &stride, &cookie);

		if (map) {
			pixconv_rect(dst + (size_t)y * dst_stride + x, dst_stride, map, stride, w, h, d->format,
			             d->y_invert);
			gbm_bo_unmap(d->bo, cookie);
			return true;
		}
		if (d->modifier != MOD_LINEAR)
			return false;
	}
#endif
	return read_linear(d, dst, dst_stride, x, y, w, h);
}

int dmabuf_width(const struct dmabuf *d) { return d->width; }
int dmabuf_height(const struct dmabuf *d) { return d->height; }
bool dmabuf_has_alpha(const struct dmabuf *d) { return pixconv_has_alpha(d->format); }
bool dmabuf_usable(const struct dmabuf *d) { return d->usable; }

void dmabuf_destroy(struct dmabuf *d)
{
	if (!d)
		return;
#ifdef HAVE_GBM
	if (d->bo)
		gbm_bo_destroy(d->bo);
#endif
	if (d->fd >= 0)
		close(d->fd);
	free(d);
}

bool dmabuf_dev_selftest(struct dmabuf_dev *dev, char *why, size_t why_len)
{
	if (dev->mmap_only)
		return true;
#ifdef HAVE_GBM
	{
		struct gbm_bo *bo = gbm_bo_create(dev->gbm, 64, 64, PIX_ARGB8888, GBM_BO_USE_RENDERING);
		struct dmabuf *d = calloc(1, sizeof(*d));
		uint32_t *px = calloc(64 * 64, 4);
		bool ok = false;

		if (bo && d && px) {
			d->dev = dev;
			d->width = d->height = 64;
			d->format = PIX_ARGB8888;
			d->stride = gbm_bo_get_stride(bo);
			d->modifier = gbm_bo_get_modifier(bo);
			d->fd = gbm_bo_get_fd(bo);
			d->usable = d->fd >= 0 && import(d);
			ok = d->usable && dmabuf_read(d, px, 64, 0, 0, 64, 64);
		} else if (d) {
			d->fd = -1;
		}
		if (!ok)
			snprintf(why, why_len, "%s: allocating, importing or reading a GPU buffer failed", dev->node);
		dmabuf_destroy(d);
		free(px);
		if (bo)
			gbm_bo_destroy(bo);
		return ok;
	}
#else
	snprintf(why, why_len, "built without GBM");
	return false;
#endif
}

/* ---- zwp_linux_buffer_params_v1 ---------------------------------------------------------- */
static void params_free(struct params *p)
{
	int i;

	if (!p)
		return;
	for (i = 0; i < MAX_PLANES; i++)
		if (p->fd[i] >= 0)
			close(p->fd[i]);
	free(p);
}

static void params_resource_destroy(struct wl_resource *res)
{
	params_free(wl_resource_get_user_data(res));
}

static void destroy_req(struct wl_client *c, struct wl_resource *res)
{
	(void)c;
	wl_resource_destroy(res);
}

static void params_add(struct wl_client *c, struct wl_resource *res, int32_t fd, uint32_t plane,
                       uint32_t offset, uint32_t stride, uint32_t mod_hi, uint32_t mod_lo)
{
	struct params *p = wl_resource_get_user_data(res);

	(void)c;
	if (!p) {
		wl_resource_post_error(res, ZWP_LINUX_BUFFER_PARAMS_V1_ERROR_ALREADY_USED, "params already used");
	} else if (plane >= MAX_PLANES) {
		wl_resource_post_error(res, ZWP_LINUX_BUFFER_PARAMS_V1_ERROR_PLANE_IDX, "plane index %u", plane);
	} else if (p->fd[plane] >= 0) {
		wl_resource_post_error(res, ZWP_LINUX_BUFFER_PARAMS_V1_ERROR_PLANE_SET, "plane %u already set", plane);
	} else {
		p->fd[plane] = fd;
		p->offset[plane] = offset;
		p->stride[plane] = stride;
		p->modifier = ((uint64_t)mod_hi << 32) | mod_lo;
		return;
	}
	close(fd);
}

/* Turns the params into a buffer object. NULL: a protocol error was posted. */
static struct dmabuf *params_take(struct wl_client *c, struct wl_resource *res, int32_t width, int32_t height,
                                  uint32_t format, uint32_t flags)
{
	struct params *p = wl_resource_get_user_data(res);
	struct dmabuf *d;
	int bpp = pixconv_bpp(format);
	bool one_plane;

	if (!p) {
		wl_resource_post_error(res, ZWP_LINUX_BUFFER_PARAMS_V1_ERROR_ALREADY_USED, "params already used");
		return NULL;
	}
	if (p->fd[0] < 0) {
		wl_resource_post_error(res, ZWP_LINUX_BUFFER_PARAMS_V1_ERROR_INCOMPLETE, "plane 0 is missing");
		return NULL;
	}
	if (width <= 0 || height <= 0 || width > PIX_MAX_WIDTH || height > PIX_MAX_WIDTH) {
		wl_resource_post_error(res, ZWP_LINUX_BUFFER_PARAMS_V1_ERROR_INVALID_DIMENSIONS, "bad size %dx%d",
		                       width, height);
		return NULL;
	}
	d = calloc(1, sizeof(*d));
	if (!d) {
		wl_client_post_no_memory(c);
		return NULL;
	}
	one_plane = p->fd[1] < 0 && p->fd[2] < 0 && p->fd[3] < 0;
	d->dev = p->dev;
	d->width = width;
	d->height = height;
	d->format = format;
	d->stride = p->stride[0];
	d->offset = p->offset[0];
	d->modifier = p->modifier;
	d->y_invert = flags & ZWP_LINUX_BUFFER_PARAMS_V1_FLAGS_Y_INVERT;
	d->fd = p->fd[0];
	p->fd[0] = -1;
	d->usable = bpp && one_plane && !(flags & ~(uint32_t)ZWP_LINUX_BUFFER_PARAMS_V1_FLAGS_Y_INVERT) &&
	            (uint64_t)d->stride >= (uint64_t)width * (uint64_t)bpp && import(d);
	/* Waydroid's hwcomposer never destroys its params objects: keep nothing but the resource */
	params_free(p);
	wl_resource_set_user_data(res, NULL);
	return d;
}

static void params_create(struct wl_client *c, struct wl_resource *res, int32_t width, int32_t height,
                          uint32_t format, uint32_t flags)
{
	struct params *p = wl_resource_get_user_data(res);
	struct dmabuf_dev *dev = p ? p->dev : NULL;
	struct dmabuf *d = params_take(c, res, width, height, format, flags);
	struct wl_resource *buf;

	if (!d)
		return;
	if (!d->usable) {
		zwp_linux_buffer_params_v1_send_failed(res);
		dmabuf_destroy(d);
		return;
	}
	buf = dev->h.new_buffer(dev->h.data, c, 0, d);
	if (buf)
		zwp_linux_buffer_params_v1_send_created(res, buf);
}

static void params_create_immed(struct wl_client *c, struct wl_resource *res, uint32_t id, int32_t width,
                                int32_t height, uint32_t format, uint32_t flags)
{
	struct params *p = wl_resource_get_user_data(res);
	struct dmabuf_dev *dev = p ? p->dev : NULL;
	struct dmabuf *d = params_take(c, res, width, height, format, flags);

	if (!d)
		return;
	/* A failed import is not fatal (it would take Android's composer down): the buffer stays empty */
	if (!d->usable)
		zwp_linux_buffer_params_v1_send_failed(res);
	(void)dev->h.new_buffer(dev->h.data, c, id, d);
}

static const struct zwp_linux_buffer_params_v1_interface params_impl = {
	.destroy = destroy_req,
	.add = params_add,
	.create = params_create,
	.create_immed = params_create_immed,
};

/* ---- zwp_linux_dmabuf_v1 ----------------------------------------------------------------- */
static void create_params(struct wl_client *c, struct wl_resource *res, uint32_t id)
{
	struct params *p = calloc(1, sizeof(*p));
	struct wl_resource *r;
	int i;

	if (!p) {
		wl_client_post_no_memory(c);
		return;
	}
	for (i = 0; i < MAX_PLANES; i++)
		p->fd[i] = -1;
	p->dev = wl_resource_get_user_data(res);
	r = wl_resource_create(c, &zwp_linux_buffer_params_v1_interface, wl_resource_get_version(res), id);
	if (!r) {
		free(p);
		wl_client_post_no_memory(c);
		return;
	}
	wl_resource_set_implementation(r, &params_impl, p, params_resource_destroy);
}

static const struct zwp_linux_dmabuf_v1_interface dmabuf_impl = {
	.destroy = destroy_req,
	.create_params = create_params,
};

static void dmabuf_bind(struct wl_client *c, void *data, uint32_t version, uint32_t id)
{
	struct dmabuf_dev *dev = data;
	struct wl_resource *r = wl_resource_create(c, &zwp_linux_dmabuf_v1_interface, (int)version, id);
	size_t i;

	if (!r) {
		wl_client_post_no_memory(c);
		return;
	}
	wl_resource_set_implementation(r, &dmabuf_impl, dev, NULL);
	if (dev->h.bound)
		dev->h.bound(dev->h.data, c, version);
	for (i = 0; i < sizeof(formats) / sizeof(formats[0]); i++) {
		zwp_linux_dmabuf_v1_send_format(r, formats[i]);
		if (version >= ZWP_LINUX_DMABUF_V1_MODIFIER_SINCE_VERSION) {
			zwp_linux_dmabuf_v1_send_modifier(r, formats[i], 0, 0);
			if (!dev->mmap_only)
				zwp_linux_dmabuf_v1_send_modifier(r, formats[i], (uint32_t)(MOD_INVALID >> 32),
				                                  (uint32_t)MOD_INVALID);
		}
	}
}

bool dmabuf_global_create(struct wl_display *display, struct dmabuf_dev *dev, const struct dmabuf_handler *h)
{
	dev->h = *h;
	return wl_global_create(display, &zwp_linux_dmabuf_v1_interface, 3, dev, dmabuf_bind) != NULL;
}
