/* SPDX-License-Identifier: GPL-3.0-or-later
 * Stands in for Waydroid's hwcomposer in multi-window mode: two tasks, each one toplevel as large as
 * the display (a transparent 1x1 background scaled by wp_viewport) with one layer as a subsurface.
 * Prints events on stdout. Commands on stdin: "move" (task A moves), "gone" (task B's layer ends). */
#define _GNU_SOURCE
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>

#include <wayland-client.h>
#include "viewporter-client-protocol.h"
#include "xdg-shell-client-protocol.h"

#define EV(...) do { printf(__VA_ARGS__); printf("\n"); fflush(stdout); } while (0)

struct task {
	const char *name;
	int x, y, w, h;
	uint32_t color;
	struct wl_surface *main, *layer;
	struct wl_subsurface *sub;
	struct xdg_surface *xs;
	struct xdg_toplevel *tl;
};

static struct task tasks[2] = { { .name = "A", .x = 100, .y = 100, .w = 300, .h = 200, .color = 0xffff0000u },
                                { .name = "B", .x = 500, .y = 300, .w = 400, .h = 250, .color = 0xff00ff00u } };
static struct wl_compositor *comp;
static struct wl_subcompositor *subcomp;
static struct wl_shm *shm;
static struct wp_viewporter *vper;
static struct xdg_wm_base *wm;
static struct wl_seat *seat;
static const char *ptr_on = "?", *touch_on = "?";

static const char *name_of(struct wl_surface *s)
{
	int i;

	for (i = 0; i < 2; i++) {
		if (s && s == tasks[i].layer) return tasks[i].name;
		if (s && s == tasks[i].main) return i ? "B-main" : "A-main";
	}
	return "?";
}

static struct wl_buffer *solid(int w, int h, uint32_t color)
{
	int fd = memfd_create("sub-client", 0), i;
	uint32_t *p;
	struct wl_shm_pool *pool;
	struct wl_buffer *b;

	if (fd < 0 || ftruncate(fd, (off_t)w * h * 4) != 0) exit(2);
	p = mmap(NULL, (size_t)w * h * 4, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
	if (p == MAP_FAILED) exit(2);
	for (i = 0; i < w * h; i++) p[i] = color;
	munmap(p, (size_t)w * h * 4);
	pool = wl_shm_create_pool(shm, fd, w * h * 4);
	b = wl_shm_pool_create_buffer(pool, 0, w, h, w * 4, WL_SHM_FORMAT_ARGB8888);
	wl_shm_pool_destroy(pool);
	close(fd);
	return b;
}

static void xs_configure(void *d, struct xdg_surface *s, uint32_t serial) { (void)d; xdg_surface_ack_configure(s, serial); }
static const struct xdg_surface_listener xs_l = { xs_configure };
static void tl_configure(void *d, struct xdg_toplevel *t, int32_t w, int32_t h, struct wl_array *st)
{ (void)t; (void)st; EV("configure %s %d %d", ((struct task *)d)->name, w, h); }
static void tl_close(void *d, struct xdg_toplevel *t) { (void)t; EV("close %s", ((struct task *)d)->name); }
static const struct xdg_toplevel_listener tl_l = { .configure = tl_configure, .close = tl_close };

static void p_enter(void *d, struct wl_pointer *p, uint32_t s, struct wl_surface *sf, wl_fixed_t x, wl_fixed_t y)
{ (void)d; (void)p; (void)s; ptr_on = name_of(sf); EV("enter %s %d %d", ptr_on, wl_fixed_to_int(x), wl_fixed_to_int(y)); }
static void p_leave(void *d, struct wl_pointer *p, uint32_t s, struct wl_surface *sf) { (void)d; (void)p; (void)s; (void)sf; }
static void p_motion(void *d, struct wl_pointer *p, uint32_t t, wl_fixed_t x, wl_fixed_t y)
{ (void)d; (void)p; (void)t; EV("motion %s %d %d", ptr_on, wl_fixed_to_int(x), wl_fixed_to_int(y)); }
static void p_button(void *d, struct wl_pointer *p, uint32_t s, uint32_t t, uint32_t b, uint32_t st)
{ (void)d; (void)p; (void)s; (void)t; (void)b; EV("button %s %u", ptr_on, st); }
static void p_axis(void *d, struct wl_pointer *p, uint32_t t, uint32_t a, wl_fixed_t v) { (void)d; (void)p; (void)t; (void)a; (void)v; }
static const struct wl_pointer_listener p_l = { .enter = p_enter, .leave = p_leave, .motion = p_motion,
                                                .button = p_button, .axis = p_axis };
static void k_map(void *d, struct wl_keyboard *k, uint32_t f, int32_t fd, uint32_t n) { (void)d; (void)k; (void)f; (void)n; close(fd); }
static void k_enter(void *d, struct wl_keyboard *k, uint32_t s, struct wl_surface *sf, struct wl_array *a)
{ (void)d; (void)k; (void)s; (void)a; EV("focus %s", name_of(sf)); }
static void k_leave(void *d, struct wl_keyboard *k, uint32_t s, struct wl_surface *sf) { (void)d; (void)k; (void)s; (void)sf; }
static void k_key(void *d, struct wl_keyboard *k, uint32_t s, uint32_t t, uint32_t key, uint32_t st)
{ (void)d; (void)k; (void)s; (void)t; (void)key; (void)st; }
static void k_mods(void *d, struct wl_keyboard *k, uint32_t s, uint32_t a, uint32_t b, uint32_t c, uint32_t g)
{ (void)d; (void)k; (void)s; (void)a; (void)b; (void)c; (void)g; }
static void k_rep(void *d, struct wl_keyboard *k, int32_t r, int32_t l) { (void)d; (void)k; (void)r; (void)l; }
static const struct wl_keyboard_listener k_l = { .keymap = k_map, .enter = k_enter, .leave = k_leave,
                                                 .key = k_key, .modifiers = k_mods,
                                                 .repeat_info = k_rep };
static void t_down(void *d, struct wl_touch *t, uint32_t s, uint32_t time, struct wl_surface *sf, int32_t id, wl_fixed_t x, wl_fixed_t y)
{ (void)d; (void)t; (void)s; (void)time; (void)id; touch_on = name_of(sf); EV("touch %s %d %d", touch_on, wl_fixed_to_int(x), wl_fixed_to_int(y)); }
static void t_up(void *d, struct wl_touch *t, uint32_t s, uint32_t time, int32_t id) { (void)d; (void)t; (void)s; (void)time; (void)id; }
static void t_motion(void *d, struct wl_touch *t, uint32_t time, int32_t id, wl_fixed_t x, wl_fixed_t y)
{ (void)d; (void)t; (void)time; (void)id; EV("touch-move %s %d %d", touch_on, wl_fixed_to_int(x), wl_fixed_to_int(y)); }
static void t_frame(void *d, struct wl_touch *t) { (void)d; (void)t; }
static const struct wl_touch_listener t_l = { .down = t_down, .up = t_up, .motion = t_motion, .frame = t_frame, .cancel = t_frame };

static void reg_global(void *d, struct wl_registry *r, uint32_t name, const char *i, uint32_t v)
{
	(void)d; (void)v;
	if (!strcmp(i, "wl_compositor")) comp = wl_registry_bind(r, name, &wl_compositor_interface, 3);
	else if (!strcmp(i, "wl_subcompositor")) subcomp = wl_registry_bind(r, name, &wl_subcompositor_interface, 1);
	else if (!strcmp(i, "wl_shm")) shm = wl_registry_bind(r, name, &wl_shm_interface, 1);
	else if (!strcmp(i, "wp_viewporter")) vper = wl_registry_bind(r, name, &wp_viewporter_interface, 1);
	else if (!strcmp(i, "xdg_wm_base")) wm = wl_registry_bind(r, name, &xdg_wm_base_interface, 1);
	else if (!strcmp(i, "wl_seat")) seat = wl_registry_bind(r, name, &wl_seat_interface, 4);
}
static void reg_remove(void *d, struct wl_registry *r, uint32_t n) { (void)d; (void)r; (void)n; }
static const struct wl_registry_listener reg_l = { reg_global, reg_remove };

static void draw_layer(struct task *t)
{
	wl_subsurface_set_position(t->sub, t->x, t->y);
	wl_surface_attach(t->layer, solid(t->w, t->h, t->color), 0, 0);
	wl_surface_damage(t->layer, 0, 0, t->w, t->h);
	wl_surface_commit(t->layer);
	wl_surface_commit(t->main);
}

int main(void)
{
	struct wl_display *d = wl_display_connect(NULL);
	struct pollfd fds[2];
	char line[32];
	int i;

	setvbuf(stdin, NULL, _IONBF, 0);
	if (!d) return 2;
	wl_registry_add_listener(wl_display_get_registry(d), &reg_l, NULL);
	wl_display_roundtrip(d);
	if (!subcomp || !vper) { EV("no-subcompositor"); return 3; }
	wl_pointer_add_listener(wl_seat_get_pointer(seat), &p_l, NULL);
	wl_keyboard_add_listener(wl_seat_get_keyboard(seat), &k_l, NULL);
	wl_touch_add_listener(wl_seat_get_touch(seat), &t_l, NULL);
	for (i = 0; i < 2; i++) {
		struct task *t = &tasks[i];
		struct wp_viewport *vp;

		t->main = wl_compositor_create_surface(comp);
		vp = wp_viewporter_get_viewport(vper, t->main);
		t->xs = xdg_wm_base_get_xdg_surface(wm, t->main);
		xdg_surface_add_listener(t->xs, &xs_l, t);
		t->tl = xdg_surface_get_toplevel(t->xs);
		xdg_toplevel_add_listener(t->tl, &tl_l, t);
		xdg_toplevel_set_maximized(t->tl);
		xdg_toplevel_set_title(t->tl, i ? "Task B" : "Task A");
		xdg_toplevel_set_app_id(t->tl, i ? "com.example.b" : "com.example.a");
		wl_surface_commit(t->main);
		wl_display_roundtrip(d);
		wl_surface_attach(t->main, solid(1, 1, 0), 0, 0);
		wp_viewport_set_destination(vp, 800, 600);
		wl_surface_commit(t->main);
		t->layer = wl_compositor_create_surface(comp);
		t->sub = wl_subcompositor_get_subsurface(subcomp, t->layer, t->main);
		draw_layer(t);
	}
	wl_display_roundtrip(d);
	EV("ready");
	fds[0] = (struct pollfd){ wl_display_get_fd(d), POLLIN, 0 };
	fds[1] = (struct pollfd){ 0, POLLIN, 0 };
	for (;;) {
		wl_display_flush(d);
		if (poll(fds, 2, -1) < 0) break;
		if (fds[0].revents && wl_display_dispatch(d) < 0) break;
		if (fds[1].revents) {
			if (!fgets(line, sizeof(line), stdin)) break;
			if (!strncmp(line, "move", 4)) { tasks[0].x += 50; draw_layer(&tasks[0]); }
			if (!strncmp(line, "gone", 4)) {
				xdg_toplevel_destroy(tasks[1].tl);
				xdg_surface_destroy(tasks[1].xs);
				wl_subsurface_destroy(tasks[1].sub);
				wl_surface_destroy(tasks[1].layer);
				wl_surface_destroy(tasks[1].main);
				tasks[1].main = tasks[1].layer = NULL;
			}
			wl_display_roundtrip(d);
			EV("done");
		}
	}
	return 0;
}
