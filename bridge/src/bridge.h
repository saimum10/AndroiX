/* SPDX-License-Identifier: GPL-3.0-or-later
 *
 * androix-bridge: shared declarations.
 *
 * The bridge is a small Wayland *server* (libwayland-server) that the Android image connects to
 * through a private socket, and an X11 *client* (xcb) that shows what Android draws in one X11
 * window. It is not a general compositor: see docs/PHASE4_REPORT.md for what is and is not
 * implemented.
 */
#ifndef ANDROIX_BRIDGE_H
#define ANDROIX_BRIDGE_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <xcb/xcb.h>
#include <xcb/shm.h>

#include <stdio.h>

#include "inputmap.h"
#include "winmap.h"

#ifndef ANDROIX_BRIDGE_VERSION
#define ANDROIX_BRIDGE_VERSION "0.0.0"
#endif

/* ---- logging / time (util.c) ------------------------------------------------------------ */
enum { LOG_ERR_ = 0, LOG_WARN_ = 1, LOG_INFO_ = 2, LOG_DEBUG_ = 3 };
extern int g_log_level;
void blog(int level, const char *fmt, ...) __attribute__((format(printf, 2, 3)));
#define LOGE(...) blog(LOG_ERR_, __VA_ARGS__)
#define LOGW(...) blog(LOG_WARN_, __VA_ARGS__)
#define LOGI(...) blog(LOG_INFO_, __VA_ARGS__)
#define LOGD(...) blog(LOG_DEBUG_, __VA_ARGS__)

uint64_t now_ns(void);
uint32_t now_ms(void);
/* Parses "WxH" (both 16..16384). Returns 0 on success. */
int parse_size(const char *s, int *w, int *h);

/* ---- options (main.c) ------------------------------------------------------------------- */
enum present_mode {
	PRESENT_AUTO = 0,   /* shm-fd when the X server accepts it, else put-image */
	PRESENT_SHM_FD,     /* MIT-SHM, the client's own wl_shm pool is attached to the X server (no copy) */
	PRESENT_PUT_IMAGE,  /* plain PutImage over the X socket (works everywhere, slowest) */
};
const char *present_mode_name(enum present_mode m);

struct options {
	const char *socket_name;   /* Wayland socket in $XDG_RUNTIME_DIR */
	const char *display;       /* X display, NULL = $DISPLAY */
	const char *title;
	const char *stats_file;
	int width, height;         /* initial window client size, X pixels */
	bool fullscreen;
	bool no_show;              /* do not map the window until SIGUSR1 */
	double dpi;                /* 0 = detect */
	int scale;                 /* wl_output scale advertised to clients (>=1) */
	double refresh;            /* frame pacing in Hz; 0 = unpaced (every commit is presented at once) */
	enum present_mode present;
	int stats_interval;        /* seconds between stats log lines, 0 = off */
	int run_for;               /* seconds, 0 = until signalled (for tests/benchmarks) */
	bool wire_log;             /* log every Wayland request */
	bool full_frame;           /* ignore client damage, always present the whole buffer (diagnostic) */
	bool probe;
	bool probe_gpu;
	bool no_dmabuf;            /* do not offer linux-dmabuf (software rendering) */
	const char *gpu_node;      /* DRM render node, NULL = first usable one */
	enum win_mode mode;        /* desktop: one window for Android's desktop; multi: one window per task */
	const char *icon_dir;      /* Waydroid icon directory (<package>.png), NULL = no window icons */
	struct input_cfg input;    /* Phase 6 */
};

struct input;

/* ---- stats (stats.c) -------------------------------------------------------------------- */
#define STATS_MAX_BINDS 16
struct stats {
	uint64_t start_ns;
	uint64_t commits, presents, dropped, stalls, frame_callbacks;
	uint64_t bytes_presented;
	uint64_t present_ns_total, present_ns_max;   /* time the bridge spent issuing X requests */
	uint64_t fence_ns_total, fence_count;        /* issue -> X server finished (round trip) */
	uint64_t fence_ns_max;
	/* sampling window (updated by stats_tick) */
	uint64_t win_ns, win_presents, win_commits;
	double win_cpu_s;
	double fps, commit_fps, cpu_percent;
	struct { char name[48]; uint32_t version; uint32_t count; } binds[STATS_MAX_BINDS];
	int nbinds;
	uint32_t clients;
	const char *gpu_node;                       /* NULL: linux-dmabuf not offered */
	uint64_t dmabuf_frames, shm_frames;         /* buffers Android committed, by kind */
	uint64_t dmabuf_failed, dmabuf_reads, dmabuf_read_ns_total;
	int toplevels;
	const struct input *input;
};
void stats_init(struct stats *s);
void stats_note_bind(struct stats *s, const char *iface, uint32_t version);
void stats_tick(struct stats *s);
double process_cpu_seconds(void);
struct x11;
int stats_write_json(const struct stats *s, const struct x11 *x, const struct options *o, const char *path);
void stats_log_line(const struct stats *s, const struct x11 *x);

/* ---- X11 side (x11.c) ------------------------------------------------------------------- */
struct x11;

/* One X11 window. Desktop mode has exactly one (created at start), multi-window mode one per
 * Android toplevel (created when the toplevel first shows content, destroyed with it). */
struct xwin {
	struct x11 *x;
	struct xwin *next;
	void *user;                   /* the owner (a wl.c toplevel) */
	xcb_window_t win;
	xcb_pixmap_t back;            /* server side copy of the window contents (Expose, damage) */
	int width, height;            /* client size, X pixels */
	int pos_x, pos_y;             /* as last reported by the X server / window manager */
	int min_w, min_h, max_w, max_h;   /* ICCCM size hints (0 = none) */
	bool mapped, ever_mapped, fullscreen, maximized, minimized, focused;
	bool destroyed;               /* somebody else destroyed the X window */
	bool pend_resized, pend_state, pend_close, pend_destroyed;   /* filled by x11_dispatch */
	int stack;                    /* rank in _NET_CLIENT_LIST_STACKING (0 = bottom), -1 unknown */
	char title[WIN_TITLE_MAX + 1];
	struct win_ident ident;
	bool legacy_class;            /* desktop window: WM_CLASS "androix", "AndroiX" (Phase 4) */
	bool has_icon;
};

struct x11 {
	xcb_connection_t *conn;
	xcb_screen_t *screen;
	xcb_gcontext_t gc;            /* shared by every window and backing pixmap (depth 24) */
	xcb_pixmap_t scratch;         /* 16x16 pixmap the GC and the MIT-SHM probe are tied to */
	xcb_colormap_t cmap;
	xcb_visualid_t visual;
	uint8_t depth;
	void *keysyms;                /* xcb_key_symbols_t * */

	/* atoms */
	xcb_atom_t a_wm_protocols, a_wm_delete, a_net_wm_name, a_utf8, a_net_wm_state, a_fullscreen,
	    a_max_h, a_max_v, a_hidden, a_wm_change_state, a_net_wm_pid, a_net_supporting_wm,
	    a_net_wm_icon, a_net_client_list_stacking, a_net_active_window;

	/* capabilities found at startup */
	bool has_shm, shm_fd_ok, has_randr;
	uint16_t shm_major, shm_minor;
	bool shm_shared_pixmaps;
	char wm_name[64];
	enum present_mode mode;       /* the mode actually in use */

	/* geometry / display facts */
	int screen_w, screen_h;       /* root window, pixels */
	int screen_mm_w, screen_mm_h;
	double dpi;                   /* effective DPI (override > Xft.dpi > RandR/core mm > 96) */
	const char *dpi_source;
	double refresh_hz;
	uint32_t max_request_bytes;

	struct xwin *windows;         /* creation order */
	int nwindows;

	int fd;                       /* xcb socket */
	char display_name[64];
};

struct xwin_props {
	const char *title;                 /* UTF-8, already cleaned */
	const struct win_ident *ident;     /* NULL: legacy desktop class */
	int width, height;
	bool fullscreen;
	int min_w, min_h, max_w, max_h;
	struct xwin *transient_for;
	const uint32_t *icon;              /* _NET_WM_ICON words, may be NULL */
	size_t icon_words;
};

struct x11_handler {
	void *data;
	bool (*event)(void *data, xcb_generic_event_t *ev);   /* input; true: consumed */
	void (*resized)(void *data, struct xwin *w);
	void (*state_changed)(void *data, struct xwin *w);   /* fullscreen / maximized / minimized / focus / map */
	void (*close_requested)(void *data, struct xwin *w);
	void (*destroyed)(void *data, struct xwin *w);       /* somebody destroyed the window (xdotool, crashed WM) */
};

int x11_open(struct x11 *x, const struct options *o);
void x11_close(struct x11 *x);
int x11_dispatch(struct x11 *x, const struct x11_handler *h);   /* -1: connection lost */
void x11_flush(struct x11 *x);
/* Probe output (JSON on stdout). */
void x11_print_probe(const struct x11 *x);

struct xwin *x11_window_create(struct x11 *x, const struct xwin_props *p);
/* Removes the window from the list first, so a late DestroyNotify is ignored. */
void x11_window_destroy(struct xwin *w);
void x11_window_set_title(struct xwin *w, const char *title);
void x11_window_set_ident(struct xwin *w, const struct win_ident *id);
void x11_window_set_icon(struct xwin *w, const uint32_t *words, size_t n_words);   /* n_words 0 clears */
void x11_window_set_hints(struct xwin *w, int min_w, int min_h, int max_w, int max_h);
void x11_window_set_transient(struct xwin *w, struct xwin *parent);                /* parent NULL clears */
void x11_window_show(struct xwin *w);
void x11_window_hide(struct xwin *w);
void x11_window_raise(struct xwin *w);
void x11_window_resize(struct xwin *w, int width, int height);
void x11_window_move_by(struct xwin *w, int dx, int dy);
void x11_window_set_fullscreen(struct xwin *w, bool on);
void x11_window_set_maximized(struct xwin *w, bool on);
void x11_window_minimize(struct xwin *w);
/* Reads _NET_CLIENT_LIST_STACKING and fills xwin.stack of every window. */
void x11_update_stacking(struct x11 *x);

/* Zero-copy path: attach a client's wl_shm pool fd to the X server (the fd is duplicated). */
xcb_shm_seg_t x11_shm_attach(struct x11 *x, int fd);
void x11_shm_detach(struct x11 *x, xcb_shm_seg_t seg);
/* Present one rectangle (buffer pixel coordinates) of a 32-bit XRGB/ARGB image into a window.
 * Both functions only queue X requests; x11_fence() tells when the server has consumed them. */
int x11_present_shm(struct xwin *w, xcb_shm_seg_t seg, uint32_t offset, int stride, int buf_w, int buf_h,
                    int dx, int dy, int dw, int dh);
int x11_present_put(struct xwin *w, const uint8_t *base, int stride, int buf_w, int buf_h,
                    int dx, int dy, int dw, int dh);
unsigned int x11_fence(struct x11 *x);                 /* queue a round trip, returns its sequence */
bool x11_fence_done(struct x11 *x, unsigned int seq);

/* ---- Wayland side (wl.c) ---------------------------------------------------------------- */
struct bridge;
/* Opens the X11 connection + window, creates the Wayland socket and the event sources.
 * Returns NULL (after logging the reason) on failure. */
struct bridge *bridge_create(const struct options *o);
int bridge_run(struct bridge *b);           /* returns the process exit code */
void bridge_show_window(struct bridge *b);  /* SIGUSR1: map every window that is not shown */
void bridge_dump_stats(struct bridge *b);   /* SIGUSR2 */
void bridge_destroy(struct bridge *b);

#endif
