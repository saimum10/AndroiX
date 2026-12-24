/* SPDX-License-Identifier: GPL-3.0-or-later */
#include "gamemap.h"

#include <linux/input-event-codes.h>
#include <stdio.h>
#include <string.h>
#include <strings.h>

/* keep the names in step with GAME_KEYS in tools/helpers/inputcfg.py */
static const struct { const char *name; uint16_t code, code2; } keys[] = {
	{ "a", KEY_A, 0 }, { "b", KEY_B, 0 }, { "c", KEY_C, 0 }, { "d", KEY_D, 0 }, { "e", KEY_E, 0 },
	{ "f", KEY_F, 0 }, { "g", KEY_G, 0 }, { "h", KEY_H, 0 }, { "i", KEY_I, 0 }, { "j", KEY_J, 0 },
	{ "k", KEY_K, 0 }, { "l", KEY_L, 0 }, { "m", KEY_M, 0 }, { "n", KEY_N, 0 }, { "o", KEY_O, 0 },
	{ "p", KEY_P, 0 }, { "q", KEY_Q, 0 }, { "r", KEY_R, 0 }, { "s", KEY_S, 0 }, { "t", KEY_T, 0 },
	{ "u", KEY_U, 0 }, { "v", KEY_V, 0 }, { "w", KEY_W, 0 }, { "x", KEY_X, 0 }, { "y", KEY_Y, 0 },
	{ "z", KEY_Z, 0 },
	{ "0", KEY_0, 0 }, { "1", KEY_1, 0 }, { "2", KEY_2, 0 }, { "3", KEY_3, 0 }, { "4", KEY_4, 0 },
	{ "5", KEY_5, 0 }, { "6", KEY_6, 0 }, { "7", KEY_7, 0 }, { "8", KEY_8, 0 }, { "9", KEY_9, 0 },
	{ "space", KEY_SPACE, 0 }, { "enter", KEY_ENTER, KEY_KPENTER }, { "tab", KEY_TAB, 0 },
	{ "backspace", KEY_BACKSPACE, 0 },
	{ "shift", KEY_LEFTSHIFT, KEY_RIGHTSHIFT }, { "ctrl", KEY_LEFTCTRL, KEY_RIGHTCTRL },
	{ "up", KEY_UP, 0 }, { "down", KEY_DOWN, 0 }, { "left", KEY_LEFT, 0 }, { "right", KEY_RIGHT, 0 },
	{ "mouse-left", BTN_LEFT, 0 }, { "mouse-right", BTN_RIGHT, 0 }, { "mouse-middle", BTN_MIDDLE, 0 },
};

/* joystick directions, the order of game_cfg.move */
static const char *const dirs[4] = { "up", "left", "down", "right" };

static int find_bind(const struct game_cfg *c, uint32_t code)
{
	int i;

	for (i = 0; i < c->nbinds; i++)
		if (c->bind[i].code == code || (c->bind[i].code2 && c->bind[i].code2 == code))
			return i;
	return -1;
}

static bool pct(float v) { return v >= 0.0f && v <= 100.0f; }     /* false for NaN */

int game_cfg_set_joystick(struct game_cfg *c, const char *value)
{
	float x, y, r;
	char tail;

	if (!value || sscanf(value, "%f,%f,%f%c", &x, &y, &r, &tail) != 3 || !pct(x) || !pct(y) || !pct(r) || r < 1.0f)
		return -1;
	c->joy_x = x / 100.0f;
	c->joy_y = y / 100.0f;
	c->joy_r = r / 100.0f;
	return 0;
}

int game_cfg_set_key(struct game_cfg *c, const char *value)
{
	const char *eq = value ? strchr(value, '=') : NULL;
	size_t i, n;
	float x, y;
	char tail;
	int b;

	if (!eq)
		return -1;
	n = (size_t)(eq - value);
	for (i = 0; i < sizeof(keys) / sizeof(keys[0]); i++)
		if (strlen(keys[i].name) == n && !strncasecmp(keys[i].name, value, n))
			break;
	if (i == sizeof(keys) / sizeof(keys[0]))
		return -1;
	b = find_bind(c, keys[i].code);
	if (!strcmp(eq + 1, "none")) {
		if (b >= 0)
			c->bind[b] = c->bind[--c->nbinds];
		return 0;
	}
	if (sscanf(eq + 1, "%f,%f%c", &x, &y, &tail) != 2 || !pct(x) || !pct(y))
		return -1;
	if (b < 0) {
		if (c->nbinds == GAME_MAX_BINDS)
			return -1;
		b = c->nbinds++;
	}
	c->bind[b] = (struct game_bind){ keys[i].code, keys[i].code2, x / 100.0f, y / 100.0f };
	return 0;
}

static int key_index(const char *name, size_t n)
{
	size_t i;

	for (i = 0; i < sizeof(keys) / sizeof(keys[0]); i++)
		if (strlen(keys[i].name) == n && !strncasecmp(keys[i].name, name, n))
			return (int)i;
	return -1;
}

int game_cfg_set_move(struct game_cfg *c, const char *value)
{
	const char *p = value ? strchr(value, '=') : NULL;
	uint16_t code[2] = { 0, 0 };
	int d, i, count = 0;

	if (!p)
		return -1;
	for (d = 0; d < 4; d++)
		if (strlen(dirs[d]) == (size_t)(p - value) && !strncmp(dirs[d], value, (size_t)(p - value)))
			break;
	if (d == 4)
		return -1;
	if (strcmp(++p, "none")) {
		for (;;) {
			size_t n = strcspn(p, ",");

			i = key_index(p, n);
			if (i < 0 || count == 2 || keys[i].code >= BTN_LEFT)
				return -1;
			code[count++] = keys[i].code;
			if (!p[n])
				break;
			p += n + 1;
		}
	}
	c->move[d][0] = code[0];
	c->move[d][1] = code[1];
	return 0;
}

int game_cfg_set_mouse(struct game_cfg *c, const char *name, const char *value)
{
	float x, y;
	char tail;

	if (!name || !value)
		return -1;
	if (!strcmp(name, "mouse")) {
		if (strcmp(value, "touch") && strcmp(value, "pointer"))
			return -1;
		c->mouse_pointer = value[0] == 'p';
		return 0;
	}
	if (!strcmp(name, "look")) {
		if (sscanf(value, "%f,%f%c", &x, &y, &tail) != 2 || !pct(x) || !pct(y))
			return -1;
		c->look_x = x / 100.0f;
		c->look_y = y / 100.0f;
		return 0;
	}
	if (sscanf(value, "%f%c", &x, &tail) != 1 || !(x >= 10.0f && x <= 500.0f))
		return -1;
	if (!strcmp(name, "sensitivity"))
		c->sensitivity = x / 100.0f;
	else if (!strcmp(name, "pointer-speed"))
		c->pointer_speed = x / 100.0f;
	else
		return -1;
	return 0;
}

void game_cfg_defaults(struct game_cfg *c)
{
	/* keep in step with GAME_DEFAULT_KEYS in tools/helpers/inputcfg.py */
	static const char *const def[] = { "space=88,72", "shift=76,86", "ctrl=90,89", "enter=93,50",
	                                   "e=77,58", "r=82,42", "f=69,72", "q=66,56",
	                                   "mouse-left=87,60", "mouse-right=94,34", "mouse-middle=72,40" };
	size_t i;

	memset(c, 0, sizeof(*c));
	game_cfg_set_joystick(c, "18,72,14");
	game_cfg_set_mouse(c, "look", "62,30");
	game_cfg_set_mouse(c, "sensitivity", "100");
	game_cfg_set_mouse(c, "pointer-speed", "100");
	for (i = 0; i < sizeof(def) / sizeof(def[0]); i++)
		game_cfg_set_key(c, def[i]);
	game_cfg_set_move(c, "up=w,up");
	game_cfg_set_move(c, "left=a,left");
	game_cfg_set_move(c, "down=s,down");
	game_cfg_set_move(c, "right=d,right");
}

static void button_update(struct game_state *s, const struct game_bind *b, game_emit_fn emit, void *data)
{
	bool want = s->held[b->code] || (b->code2 && s->held[b->code2]);
	int id, mine = -1, spare = -1;

	for (id = GAME_FIRST_BUTTON_ID; id < GAME_FINGERS; id++) {
		if (s->finger[id] == b->code)
			mine = id;
		else if (!s->finger[id] && spare < 0)
			spare = id;
	}
	if (want && mine < 0 && spare >= 0) {
		s->finger[spare] = b->code;
		emit(data, spare, GAME_DOWN, b->x, b->y);
	} else if (!want && mine >= 0) {
		s->finger[mine] = 0;
		emit(data, mine, GAME_UP, b->x, b->y);
	}
}

static void joystick_update(struct game_state *s, const struct game_cfg *c, double aspect,
                            game_emit_fn emit, void *data)
{
	bool dir[4] = { false, false, false, false }, any = false;
	double dx, dy, len, x, y;
	int i, k;

	for (i = 0; i < 4; i++)
		for (k = 0; k < 2; k++)
			if (c->move[i][k] && s->held[c->move[i][k]] && find_bind(c, c->move[i][k]) < 0)
				dir[i] = any = true;
	if (!any) {
		if (s->joy_down) {
			s->joy_down = false;
			emit(data, GAME_JOY_ID, GAME_UP, s->joy_x, s->joy_y);
		}
		return;
	}
	if (!s->joy_down) {                /* games take the first contact as the stick's origin */
		s->joy_down = true;
		s->joy_x = c->joy_x;
		s->joy_y = c->joy_y;
		emit(data, GAME_JOY_ID, GAME_DOWN, s->joy_x, s->joy_y);
	}
	dx = (double)dir[3] - (double)dir[1];
	dy = (double)dir[2] - (double)dir[0];
	len = (dx != 0.0 && dy != 0.0) ? 0.70710678 : 1.0;      /* diagonals stay on the circle */
	x = c->joy_x + dx * len * c->joy_r * aspect;
	y = c->joy_y + dy * len * c->joy_r;
	x = x < 0.0 ? 0.0 : x > 1.0 ? 1.0 : x;
	y = y < 0.0 ? 0.0 : y > 1.0 ? 1.0 : y;
	if (x != s->joy_x || y != s->joy_y) {
		s->joy_x = x;
		s->joy_y = y;
		emit(data, GAME_JOY_ID, GAME_MOTION, x, y);
	}
}

bool game_key(struct game_state *s, const struct game_cfg *c, uint32_t code, bool press, double aspect,
              game_emit_fn emit, void *data)
{
	int b, i;
	bool moves = false;

	if (!code || code >= GAME_KEY_LIMIT)
		return false;
	b = find_bind(c, code);
	for (i = 0; i < 4; i++)
		if (c->move[i][0] == code || c->move[i][1] == code)
			moves = true;
	if (b < 0 && !moves)
		return false;
	if (press) {
		if (s->held[code])
			return true;               /* autorepeat */
	} else if (!s->held[code]) {
		return false;                      /* pressed before this layer was on: Android has the key */
	}
	s->held[code] = press;
	if (b >= 0) {
		button_update(s, &c->bind[b], emit, data);
		if (!press)         /* a finger is free: a held button that found none gets it */
			for (i = 0; i < c->nbinds; i++)
				button_update(s, &c->bind[i], emit, data);
	} else {
		joystick_update(s, c, aspect, emit, data);
	}
	return true;
}

/* how far the camera finger may travel from its start before it is lifted and put back */
#define LOOK_RANGE_X 0.18
#define LOOK_RANGE_Y 0.25

static double clampd(double v, double lo, double hi) { return v < lo ? lo : v > hi ? hi : v; }

void game_look_end(struct game_state *s, game_emit_fn emit, void *data)
{
	if (!s->look_down)
		return;
	s->look_down = false;
	emit(data, GAME_LOOK_ID, GAME_UP, s->look_x, s->look_y);
}

void game_look(struct game_state *s, const struct game_cfg *c, double dx, double dy, game_emit_fn emit, void *data)
{
	const double ax = clampd(c->look_x, 0.1, 0.9), ay = clampd(c->look_y, 0.1, 0.9);
	const double lx = clampd(ax - LOOK_RANGE_X, 0.01, 0.99), hx = clampd(ax + LOOK_RANGE_X, 0.01, 0.99);
	const double ly = clampd(ay - LOOK_RANGE_Y, 0.01, 0.99), hy = clampd(ay + LOOK_RANGE_Y, 0.01, 0.99);
	int n;

	dx *= c->sensitivity;
	dy *= c->sensitivity;
	/* a long flick is several strokes, so none of it is lost */
	for (n = 0; n < 8 && (dx != 0.0 || dy != 0.0); n++) {
		double t = 1.0, x, y;

		if (!s->look_down) {
			s->look_down = true;
			s->look_x = ax;
			s->look_y = ay;
			emit(data, GAME_LOOK_ID, GAME_DOWN, ax, ay);
		}
		if (dx > 0.0 && (hx - s->look_x) / dx < t) t = (hx - s->look_x) / dx;
		if (dx < 0.0 && (lx - s->look_x) / dx < t) t = (lx - s->look_x) / dx;
		if (dy > 0.0 && (hy - s->look_y) / dy < t) t = (hy - s->look_y) / dy;
		if (dy < 0.0 && (ly - s->look_y) / dy < t) t = (ly - s->look_y) / dy;
		if (t < 0.0) t = 0.0;
		x = s->look_x + dx * t;
		y = s->look_y + dy * t;
		if (x != s->look_x || y != s->look_y) {
			s->look_x = x;
			s->look_y = y;
			emit(data, GAME_LOOK_ID, GAME_MOTION, x, y);
		}
		dx -= dx * t;
		dy -= dy * t;
		if (t < 1.0)
			game_look_end(s, emit, data);
	}
}

void game_release_all(struct game_state *s, game_emit_fn emit, void *data)
{
	int id;

	game_look_end(s, emit, data);
	if (s->joy_down)
		emit(data, GAME_JOY_ID, GAME_UP, s->joy_x, s->joy_y);
	for (id = GAME_FIRST_BUTTON_ID; id < GAME_FINGERS; id++)
		if (s->finger[id])
			emit(data, id, GAME_UP, 0.0, 0.0);
	memset(s, 0, sizeof(*s));
}
