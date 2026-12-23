/* SPDX-License-Identifier: GPL-3.0-or-later
 * See clipsync.h. Nothing here blocks the event loop on another program: both directions of every
 * transfer are non-blocking with a time limit. */
#define _GNU_SOURCE
#include "clipsync.h"
#include "bridge.h"

#include <errno.h>
#include <fcntl.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <unistd.h>

#define N_PROPS 4
#define MAX_MIMES 16
#define IO_TIMEOUT_MS 3000
#define X_TIMEOUT_MS 1000
#define ECHO_NS 2000000000ull
#define RESTORE_MS 1500

static const char *const text_mimes[] = { "text/plain;charset=utf-8", "UTF8_STRING", "text/plain" };
#define N_TEXT_MIMES (sizeof(text_mimes) / sizeof(text_mimes[0]))

struct source {
	struct clipsync *s;
	struct wl_resource *res;
	char *mimes[MAX_MIMES];
	int n;
};

struct writer {                       /* text on its way into an Android pipe */
	struct wl_list link;
	int fd;
	struct wl_event_source *io, *timer;
	char *text;
	size_t len, off;
};

enum rstate { R_IDLE, R_WAIT_NOTIFY, R_INCR };

struct clipsync {
	struct wl_event_loop *loop;
	xcb_connection_t *c;
	xcb_window_t win;
	struct clipsync_host host;
	enum clip_mode mode;

	xcb_atom_t a_clipboard, a_utf8, a_targets, a_text, a_text_utf8, a_incr, a_prop[N_PROPS];

	/* we own CLIPBOARD with Android's text */
	bool own;
	char *own_text;

	/* reading the X clipboard */
	enum rstate reading;
	int prop_n;
	xcb_atom_t target;
	char *incr;
	size_t incr_len;
	bool again;
	struct wl_event_source *read_timer;

	/* reading Android's selection */
	struct source *current, *pending;     /* accepted selection; the one being read */
	int in_fd;
	struct wl_event_source *in_io, *in_timer;
	char *in_buf;
	size_t in_len, in_cap;

	/* what has been seen and offered */
	char *seen_host;                      /* the X clipboard text last looked at */
	bool force;                           /* offer it even if unchanged */
	bool typing;                          /* typed text is being pasted: do not offer over it */
	char *last_offered, *typed;
	uint64_t offered_at, typed_at;
	struct wl_event_source *restore_timer;

	struct wl_list writers;
	unsigned long n_to_android, n_to_host;
};

static void set_str(char **slot, const char *value)
{
	char *copy = value ? strdup(value) : NULL;

	free(*slot);
	*slot = copy;
}

static bool utf8_ok(const char *p, size_t len)
{
	const unsigned char *s = (const unsigned char *)p;
	size_t i = 0;

	while (i < len) {
		unsigned char c = s[i];
		uint32_t cp, min;
		size_t n, k;

		if (c < 0x80) {
			if (!c)
				return false;
			i++;
			continue;
		}
		if ((c & 0xe0) == 0xc0) { n = 2; cp = c & 0x1f; min = 0x80; }
		else if ((c & 0xf0) == 0xe0) { n = 3; cp = c & 0x0f; min = 0x800; }
		else if ((c & 0xf8) == 0xf0) { n = 4; cp = c & 0x07; min = 0x10000; }
		else return false;
		if (i + n > len)
			return false;
		for (k = 1; k < n; k++) {
			if ((s[i + k] & 0xc0) != 0x80)
				return false;
			cp = (cp << 6) | (s[i + k] & 0x3f);
		}
		if (cp < min || cp > 0x10ffff || (cp >= 0xd800 && cp <= 0xdfff))
			return false;
		i += n;
	}
	return true;
}

static bool nonblock(int fd)
{
	int fl = fcntl(fd, F_GETFL);

	return fl >= 0 && fcntl(fd, F_SETFL, fl | O_NONBLOCK) == 0;
}

/* ======================================================================================== */
/* offering text to Android                                                                 */
/* ======================================================================================== */
static void writer_free(struct writer *w)
{
	wl_list_remove(&w->link);
	if (w->io)
		wl_event_source_remove(w->io);
	if (w->timer)
		wl_event_source_remove(w->timer);
	close(w->fd);
	free(w->text);
	free(w);
}

/* true: finished (or broken) and freed */
static bool writer_push(struct writer *w)
{
	while (w->off < w->len) {
		ssize_t n = write(w->fd, w->text + w->off, w->len - w->off);

		if (n < 0 && errno == EINTR)
			continue;
		if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK))
			return false;
		if (n <= 0)
			break;
		w->off += (size_t)n;
	}
	writer_free(w);
	return true;
}

static int writer_io(int fd, uint32_t mask, void *data)
{
	(void)fd;
	if (mask & (WL_EVENT_HANGUP | WL_EVENT_ERROR))
		writer_free(data);
	else
		writer_push(data);
	return 0;
}

static int writer_timeout(void *data)
{
	LOGW("clipboard: Android did not take the text in time");
	writer_free(data);
	return 0;
}

struct offer {
	struct clipsync *s;
	char *text;
};

static void offer_accept(struct wl_client *c, struct wl_resource *r, uint32_t serial, const char *mime)
{ (void)c; (void)r; (void)serial; (void)mime; }

static void offer_receive(struct wl_client *c, struct wl_resource *res, const char *mime, int32_t fd)
{
	struct offer *o = wl_resource_get_user_data(res);
	struct clipsync *s = o->s;
	struct writer *w;

	(void)c; (void)mime;
	if (!nonblock(fd) || !(w = calloc(1, sizeof(*w)))) {
		close(fd);
		return;
	}
	w->fd = fd;
	w->len = strlen(o->text);
	w->text = strdup(o->text);
	wl_list_insert(&s->writers, &w->link);
	if (!w->text) {
		writer_free(w);
		return;
	}
	if (writer_push(w))
		return;
	w->io = wl_event_loop_add_fd(s->loop, fd, WL_EVENT_WRITABLE, writer_io, w);
	w->timer = wl_event_loop_add_timer(s->loop, writer_timeout, w);
	if (!w->io || !w->timer) {
		writer_free(w);
		return;
	}
	wl_event_source_timer_update(w->timer, IO_TIMEOUT_MS);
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

static int offer_to(struct clipsync *s, struct wl_client *client, const char *text)
{
	struct wl_resource *dev;
	int sent = 0;
	size_t i;

	wl_resource_for_each(dev, s->host.devices) {
		struct wl_resource *r;
		struct offer *o;

		if (wl_resource_get_client(dev) != client)
			continue;
		r = wl_resource_create(client, &wl_data_offer_interface, wl_resource_get_version(dev), 0);
		o = r ? calloc(1, sizeof(*o)) : NULL;
		if (!o || !(o->text = strdup(text))) {
			free(o);
			if (r)
				wl_resource_destroy(r);
			continue;
		}
		o->s = s;
		wl_resource_set_implementation(r, &offer_impl, o, offer_gone);
		wl_data_device_send_data_offer(dev, r);
		for (i = 0; i < N_TEXT_MIMES; i++)
			wl_data_offer_send_offer(r, text_mimes[i]);
		wl_data_device_send_selection(dev, r);
		sent++;
	}
	if (sent) {
		set_str(&s->last_offered, text);
		s->offered_at = now_ns();
		s->force = false;
	}
	return sent;
}

static struct wl_client *focused_with_device(struct clipsync *s)
{
	struct wl_client *client = s->host.focused_client(s->host.data);
	struct wl_resource *dev;

	if (!client)
		return NULL;
	wl_resource_for_each(dev, s->host.devices)
		if (wl_resource_get_client(dev) == client)
			return client;
	return NULL;                  /* an older image: nothing to hand it to */
}

/* ======================================================================================== */
/* Android's selection                                                                      */
/* ======================================================================================== */
static void cancel_source(struct source *src)
{
	if (src && src->res)
		wl_data_source_send_cancelled(src->res);
}

static void drop_current(struct clipsync *s)
{
	cancel_source(s->current);
	s->current = NULL;
}

static void source_offer(struct wl_client *c, struct wl_resource *r, const char *mime)
{
	struct source *src = wl_resource_get_user_data(r);

	(void)c;
	if (src->n < MAX_MIMES && (src->mimes[src->n] = strdup(mime)))
		src->n++;
}

static void source_actions(struct wl_client *c, struct wl_resource *r, uint32_t a) { (void)c; (void)r; (void)a; }

static const struct wl_data_source_interface source_impl = {
	.offer = source_offer, .destroy = res_destroy_req, .set_actions = source_actions,
};

static void source_gone(struct wl_resource *r)
{
	struct source *src = wl_resource_get_user_data(r);
	struct clipsync *s = src->s;
	int i;

	if (s) {
		if (s->current == src)
			s->current = NULL;
		if (s->pending == src)
			s->pending = NULL;        /* what it has already written is still read */
	}
	for (i = 0; i < src->n; i++)
		free(src->mimes[i]);
	free(src);
}

void clipsync_new_source(struct clipsync *s, struct wl_client *c, int version, uint32_t id)
{
	struct source *src = calloc(1, sizeof(*src));
	struct wl_resource *r = src ? wl_resource_create(c, &wl_data_source_interface, version, id) : NULL;

	if (!r) {
		free(src);
		wl_client_post_no_memory(c);
		return;
	}
	src->s = s;
	src->res = r;
	wl_resource_set_implementation(r, &source_impl, src, source_gone);
}

static const char *pick_mime(const struct source *src)
{
	static const char *const want[] = { "text/plain;charset=utf-8", "UTF8_STRING", "text/plain", "TEXT", "STRING" };
	size_t w;
	int i;

	for (w = 0; w < sizeof(want) / sizeof(want[0]); w++)
		for (i = 0; i < src->n; i++)
			if (!strcasecmp(src->mimes[i], want[w]))
				return src->mimes[i];
	for (i = 0; i < src->n; i++)
		if (!strncmp(src->mimes[i], "text/", 5))
			return src->mimes[i];
	return NULL;
}

static void incoming_close(struct clipsync *s)
{
	if (s->in_io)
		wl_event_source_remove(s->in_io);
	s->in_io = NULL;
	if (s->in_fd >= 0)
		close(s->in_fd);
	s->in_fd = -1;
	if (s->in_timer)
		wl_event_source_timer_update(s->in_timer, 0);
	free(s->in_buf);
	s->in_buf = NULL;
	s->in_len = s->in_cap = 0;
}

static void x_own(struct clipsync *s, const char *text)
{
	set_str(&s->own_text, text);
	if (!s->own_text)
		return;
	xcb_set_selection_owner(s->c, s->win, s->a_clipboard, XCB_CURRENT_TIME);
	xcb_flush(s->c);
	s->own = true;
	set_str(&s->seen_host, text);
	s->n_to_host++;
}

static void x_disown(struct clipsync *s)
{
	if (s->own) {
		xcb_set_selection_owner(s->c, XCB_NONE, s->a_clipboard, XCB_CURRENT_TIME);
		xcb_flush(s->c);
	}
	s->own = false;
	set_str(&s->own_text, NULL);
}

static void android_text(struct clipsync *s, struct source *src, const char *text)
{
	uint64_t now = now_ns();
	struct wl_client *client;

	/* the hwcomposer may set Android's clipboard from our offer and report it back */
	if ((s->last_offered && !strcmp(text, s->last_offered) && now - s->offered_at < ECHO_NS) ||
	    (s->typed && !strcmp(text, s->typed) && now - s->typed_at < ECHO_NS)) {
		LOGD("clipboard: ignoring the echo of what was just offered to Android");
		if (src != s->current)
			cancel_source(src);
		return;
	}
	if (src != s->current) {
		drop_current(s);
		s->current = src;
	}
	if (s->mode == CLIP_BOTH || s->mode == CLIP_TO_HOST)
		x_own(s, text);
	/* a compositor sends the new selection back to the focused client, its owner included */
	client = focused_with_device(s);
	if (client) {
		bool force = s->force;

		offer_to(s, client, text);
		s->force = force;
	}
}

static void incoming_done(struct clipsync *s)
{
	struct source *src = s->pending;
	char *text = s->in_buf;
	size_t len = s->in_len;

	s->pending = NULL;
	s->in_buf = NULL;
	incoming_close(s);
	while (text && len && !text[len - 1])
		len--;
	if (text)
		text[len] = '\0';          /* there is always room for one more byte */
	if (!len || !utf8_ok(text, len)) {
		if (len)
			LOGW("clipboard: Android's text is not valid UTF-8; not copied");
		cancel_source(src);
	} else {
		android_text(s, src, text);
	}
	free(text);
}

static void incoming_abort(struct clipsync *s, const char *why)
{
	if (s->in_fd < 0)
		return;
	if (why)
		LOGW("clipboard: %s", why);
	cancel_source(s->pending);
	s->pending = NULL;
	incoming_close(s);
}

static int incoming_timeout(void *data)
{
	incoming_abort(data, "Android did not send its clipboard text in time");
	return 0;
}

static int incoming_io(int fd, uint32_t mask, void *data)
{
	struct clipsync *s = data;

	(void)mask;
	for (;;) {
		ssize_t n;

		if (s->in_cap - s->in_len < 4097) {
			size_t cap = s->in_cap ? s->in_cap * 2 : 8192;
			char *p = realloc(s->in_buf, cap);

			if (!p) {
				incoming_abort(s, "out of memory");
				return 0;
			}
			s->in_buf = p;
			s->in_cap = cap;
		}
		n = read(fd, s->in_buf + s->in_len, s->in_cap - s->in_len - 1);
		if (n > 0) {
			s->in_len += (size_t)n;
			if (s->in_len > CLIP_TEXT_MAX) {
				incoming_abort(s, "Android's text is larger than 1 MiB; not copied");
				return 0;
			}
			continue;
		}
		if (n == 0) {
			incoming_done(s);
			return 0;
		}
		if (errno == EINTR)
			continue;
		if (errno != EAGAIN && errno != EWOULDBLOCK)
			incoming_abort(s, "cannot read Android's clipboard text");
		return 0;
	}
}

void clipsync_android_selection(struct clipsync *s, struct wl_resource *res)
{
	struct source *src;
	const char *mime;
	int fd[2];

	if (!res)
		return;                    /* Android cleared its clipboard: the host keeps its own */
	src = wl_resource_get_user_data(res);
	if (s->mode == CLIP_OFF) {
		wl_data_source_send_cancelled(res);
		return;
	}
	mime = pick_mime(src);
	if (!mime) {
		LOGI("clipboard: Android offered no text type; only text crosses");
		wl_data_source_send_cancelled(res);
		return;
	}
	if (s->in_fd >= 0 && s->pending == src)
		return;
	incoming_abort(s, NULL);
	if (pipe2(fd, O_CLOEXEC) != 0) {
		wl_data_source_send_cancelled(res);
		return;
	}
	if (!nonblock(fd[0]) ||
	    !(s->in_io = wl_event_loop_add_fd(s->loop, fd[0], WL_EVENT_READABLE, incoming_io, s))) {
		close(fd[0]);
		close(fd[1]);
		wl_data_source_send_cancelled(res);
		return;
	}
	s->in_fd = fd[0];
	s->pending = src;
	wl_data_source_send_send(res, mime, fd[1]);   /* libwayland keeps its own copy of the fd */
	close(fd[1]);
	wl_event_source_timer_update(s->in_timer, IO_TIMEOUT_MS);
}

/* ======================================================================================== */
/* the X11 clipboard                                                                        */
/* ======================================================================================== */
static void read_start(struct clipsync *s, xcb_atom_t target)
{
	s->prop_n = (s->prop_n + 1) % N_PROPS;
	s->target = target;
	s->reading = R_WAIT_NOTIFY;
	xcb_delete_property(s->c, s->win, s->a_prop[s->prop_n]);
	xcb_convert_selection(s->c, s->win, s->a_clipboard, target, s->a_prop[s->prop_n], XCB_CURRENT_TIME);
	xcb_flush(s->c);
	wl_event_source_timer_update(s->read_timer, X_TIMEOUT_MS);
}

static void read_end(struct clipsync *s)
{
	s->reading = R_IDLE;
	wl_event_source_timer_update(s->read_timer, 0);
	free(s->incr);
	s->incr = NULL;
	s->incr_len = 0;
	if (s->again) {
		s->again = false;
		clipsync_sync(s);
	}
}

/* nothing usable there (empty, an image...): Android keeps what it has */
static void read_nothing(struct clipsync *s)
{
	set_str(&s->seen_host, NULL);
	read_end(s);
}

static void read_got(struct clipsync *s, const char *text, size_t len)
{
	struct wl_client *client;
	char *copy;

	while (len && !text[len - 1])
		len--;
	if (!len || len > CLIP_TEXT_MAX || !utf8_ok(text, len) || !(copy = strndup(text, len))) {
		read_nothing(s);
		return;
	}
	client = focused_with_device(s);
	if (client && (s->mode == CLIP_BOTH || s->mode == CLIP_TO_ANDROID) &&
	    (s->force || !s->seen_host || strcmp(copy, s->seen_host))) {
		if (offer_to(s, client, copy)) {
			drop_current(s);
			set_str(&s->seen_host, copy);
			s->n_to_android++;
		}
	}
	free(copy);
	read_end(s);
}

static int read_timeout(void *data)
{
	struct clipsync *s = data;

	if (s->reading != R_IDLE) {
		LOGW("clipboard: the program that owns the X11 clipboard did not answer");
		s->again = false;
		read_nothing(s);
	}
	return 0;
}

static void on_notify(struct clipsync *s, const xcb_selection_notify_event_t *e)
{
	xcb_get_property_reply_t *r;

	if (s->reading != R_WAIT_NOTIFY || e->target != s->target)
		return;
	if (e->property == XCB_NONE) {
		if (s->target == s->a_utf8)
			read_start(s, XCB_ATOM_STRING);
		else
			read_nothing(s);
		return;
	}
	if (e->property != s->a_prop[s->prop_n])
		return;                    /* the late answer to a request given up on */
	r = xcb_get_property_reply(s->c, xcb_get_property(s->c, 1, s->win, e->property, XCB_GET_PROPERTY_TYPE_ANY, 0,
	                                                  CLIP_TEXT_MAX / 4 + 1), NULL);
	xcb_flush(s->c);
	if (r && r->type == s->a_incr) {
		s->reading = R_INCR;       /* deleting the property asked for the first part */
		s->incr_len = 0;
		wl_event_source_timer_update(s->read_timer, X_TIMEOUT_MS);
	} else if (r && r->format == 8 && !r->bytes_after) {
		const unsigned char *p = xcb_get_property_value(r);
		size_t len = (size_t)xcb_get_property_value_length(r), i, n = 0;

		if (r->type == XCB_ATOM_STRING) {          /* ISO 8859-1 */
			char *u = malloc(len * 2 + 1);

			for (i = 0; u && i < len; i++) {
				if (p[i] < 0x80) {
					u[n++] = (char)p[i];
				} else {
					u[n++] = (char)(0xc0 | (p[i] >> 6));
					u[n++] = (char)(0x80 | (p[i] & 0x3f));
				}
			}
			if (u)
				read_got(s, u, n);
			else
				read_nothing(s);
			free(u);
		} else {
			read_got(s, (const char *)p, len);
		}
	} else {
		read_nothing(s);
	}
	free(r);
}

static void on_incr_part(struct clipsync *s)
{
	xcb_get_property_reply_t *r;
	size_t len;

	r = xcb_get_property_reply(s->c, xcb_get_property(s->c, 1, s->win, s->a_prop[s->prop_n], XCB_GET_PROPERTY_TYPE_ANY,
	                                                  0, CLIP_TEXT_MAX / 4 + 1), NULL);
	xcb_flush(s->c);
	len = r ? (size_t)xcb_get_property_value_length(r) : 0;
	if (!r || (len && (r->format != 8 || r->bytes_after || s->incr_len + len > CLIP_TEXT_MAX))) {
		LOGW("clipboard: the X11 clipboard is too large (1 MiB limit) or not text");
		read_nothing(s);
	} else if (len) {
		char *p = realloc(s->incr, s->incr_len + len);

		if (!p) {
			read_nothing(s);
		} else {
			memcpy(p + s->incr_len, xcb_get_property_value(r), len);
			s->incr = p;
			s->incr_len += len;
			wl_event_source_timer_update(s->read_timer, X_TIMEOUT_MS);
		}
	} else {
		char *all = s->incr;
		size_t n = s->incr_len;

		s->incr = NULL;
		if (all)
			read_got(s, all, n);
		else
			read_nothing(s);
		free(all);
	}
	free(r);
}

static void on_request(struct clipsync *s, const xcb_selection_request_event_t *e)
{
	xcb_atom_t prop = e->property ? e->property : e->target;
	xcb_selection_notify_event_t n;

	memset(&n, 0, sizeof(n));
	n.response_type = XCB_SELECTION_NOTIFY;
	n.time = e->time;
	n.requestor = e->requestor;
	n.selection = e->selection;
	n.target = e->target;
	n.property = XCB_NONE;
	if (s->own && s->own_text && e->selection == s->a_clipboard) {
		size_t len = strlen(s->own_text);
		/* request length is in 4-byte units; leave room for the request itself */
		size_t room = (size_t)xcb_get_maximum_request_length(s->c) * 4 - 64;

		if (e->target == s->a_targets) {
			xcb_atom_t t[] = { s->a_targets, s->a_utf8, s->a_text_utf8, s->a_text };

			xcb_change_property(s->c, XCB_PROP_MODE_REPLACE, e->requestor, prop, XCB_ATOM_ATOM, 32, 4, t);
			n.property = prop;
		} else if ((e->target == s->a_utf8 || e->target == s->a_text_utf8 || e->target == s->a_text) && len <= room) {
			xcb_change_property(s->c, XCB_PROP_MODE_REPLACE, e->requestor, prop,
			                    e->target == s->a_text ? s->a_utf8 : e->target, 8, (uint32_t)len, s->own_text);
			n.property = prop;
		}
	}
	xcb_send_event(s->c, 0, e->requestor, XCB_EVENT_MASK_NO_EVENT, (const char *)&n);
	xcb_flush(s->c);
}

bool clipsync_event(struct clipsync *s, const xcb_generic_event_t *ev)
{
	if (!s)
		return false;
	switch (ev->response_type & 0x7f) {
	case XCB_SELECTION_NOTIFY: {
		const xcb_selection_notify_event_t *e = (const xcb_selection_notify_event_t *)ev;

		if (e->requestor != s->win)
			return false;
		on_notify(s, e);
		return true;
	}
	case XCB_SELECTION_REQUEST: {
		const xcb_selection_request_event_t *e = (const xcb_selection_request_event_t *)ev;

		if (e->owner != s->win)
			return false;
		on_request(s, e);
		return true;
	}
	case XCB_SELECTION_CLEAR: {
		const xcb_selection_clear_event_t *e = (const xcb_selection_clear_event_t *)ev;

		if (e->owner != s->win)
			return false;
		s->own = false;            /* somebody else copied: Android's selection is history */
		set_str(&s->own_text, NULL);
		drop_current(s);
		return true;
	}
	case XCB_PROPERTY_NOTIFY: {
		const xcb_property_notify_event_t *e = (const xcb_property_notify_event_t *)ev;

		if (e->window != s->win)
			return false;
		if (s->reading == R_INCR && e->state == XCB_PROPERTY_NEW_VALUE && e->atom == s->a_prop[s->prop_n])
			on_incr_part(s);
		return true;
	}
	default:
		return false;
	}
}

/* ======================================================================================== */
void clipsync_sync(struct clipsync *s)
{
	struct wl_client *client;

	if (!s || s->typing || (s->mode != CLIP_BOTH && s->mode != CLIP_TO_ANDROID))
		return;                    /* restore_timeout() comes back here after typing */
	client = focused_with_device(s);
	if (!client)
		return;
	if (s->own) {                      /* it is Android's own text */
		if (s->force && s->own_text)
			offer_to(s, client, s->own_text);
		return;
	}
	if (s->reading != R_IDLE) {
		s->again = true;
		return;
	}
	read_start(s, s->a_utf8);
}

void clipsync_device_added(struct clipsync *s)
{
	if (!s)
		return;
	s->force = true;
	clipsync_sync(s);
}

void clipsync_note_typed(struct clipsync *s, const char *text)
{
	if (!s)
		return;
	set_str(&s->typed, text);
	s->typed_at = now_ns();
	s->typing = true;
	if (s->reading != R_IDLE) {       /* an answer on its way must not replace the typed text */
		s->again = false;
		read_end(s);
	}
	wl_event_source_timer_update(s->restore_timer, RESTORE_MS);
}

static int restore_timeout(void *data)
{
	struct clipsync *s = data;

	s->typing = false;
	s->force = true;
	clipsync_sync(s);
	return 0;
}

void clipsync_set_mode(struct clipsync *s, enum clip_mode mode)
{
	if (!s || s->mode == mode)
		return;
	s->mode = mode;
	if (mode == CLIP_OFF || mode == CLIP_TO_ANDROID)
		x_disown(s);
	if (mode == CLIP_OFF) {
		incoming_abort(s, NULL);
		drop_current(s);
	}
	s->force = true;
	clipsync_sync(s);
}

void clipsync_counts(const struct clipsync *s, unsigned long *to_android, unsigned long *to_host)
{
	*to_android = s ? s->n_to_android : 0;
	*to_host = s ? s->n_to_host : 0;
}

static xcb_atom_t intern(xcb_connection_t *c, const char *name)
{
	xcb_intern_atom_reply_t *r = xcb_intern_atom_reply(c, xcb_intern_atom(c, 0, (uint16_t)strlen(name), name), NULL);
	xcb_atom_t a = r ? r->atom : XCB_ATOM_NONE;

	free(r);
	return a;
}

struct clipsync *clipsync_create(struct wl_event_loop *loop, xcb_connection_t *c, xcb_window_t root,
                                 const struct clipsync_host *host, enum clip_mode mode)
{
	static const uint32_t mask = XCB_EVENT_MASK_PROPERTY_CHANGE;
	struct clipsync *s = calloc(1, sizeof(*s));
	char name[32];
	int i;

	if (!s)
		return NULL;
	s->loop = loop;
	s->c = c;
	s->host = *host;
	s->mode = mode;
	s->in_fd = -1;
	wl_list_init(&s->writers);
	s->read_timer = wl_event_loop_add_timer(loop, read_timeout, s);
	s->in_timer = wl_event_loop_add_timer(loop, incoming_timeout, s);
	s->restore_timer = wl_event_loop_add_timer(loop, restore_timeout, s);
	if (!s->read_timer || !s->in_timer || !s->restore_timer) {
		clipsync_destroy(s);
		return NULL;
	}
	s->a_clipboard = intern(c, "CLIPBOARD");
	s->a_utf8 = intern(c, "UTF8_STRING");
	s->a_targets = intern(c, "TARGETS");
	s->a_text = intern(c, "TEXT");
	s->a_text_utf8 = intern(c, "text/plain;charset=utf-8");
	s->a_incr = intern(c, "INCR");
	for (i = 0; i < N_PROPS; i++) {
		snprintf(name, sizeof(name), "ANDROIX_CLIPSYNC_%d", i);
		s->a_prop[i] = intern(c, name);
	}
	s->win = xcb_generate_id(c);
	xcb_create_window(c, 0, s->win, root, -10, -10, 1, 1, 0, XCB_WINDOW_CLASS_INPUT_ONLY, XCB_COPY_FROM_PARENT,
	                  XCB_CW_EVENT_MASK, &mask);
	xcb_flush(c);
	return s;
}

void clipsync_destroy(struct clipsync *s)
{
	struct writer *w, *tmp;

	if (!s)
		return;
	s->pending = s->current = NULL;
	wl_list_for_each_safe(w, tmp, &s->writers, link)
		writer_free(w);
	incoming_close(s);
	if (s->read_timer)
		wl_event_source_remove(s->read_timer);
	if (s->in_timer)
		wl_event_source_remove(s->in_timer);
	if (s->restore_timer)
		wl_event_source_remove(s->restore_timer);
	if (s->win) {
		xcb_destroy_window(s->c, s->win);
		xcb_flush(s->c);
	}
	free(s->incr);
	free(s->own_text);
	free(s->seen_host);
	free(s->last_offered);
	free(s->typed);
	free(s);
}
