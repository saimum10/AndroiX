/* SPDX-License-Identifier: GPL-3.0-or-later */
#include <linux/input-event-codes.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "gamemap.h"

static int fails;
#define CHECK(x) do { if (!(x)) { fprintf(stderr, "FAIL %d: %s\n", __LINE__, #x); fails++; } } while (0)

static struct { bool down; double x, y; } f[GAME_FINGERS];
static int bad, events;

static void emit(void *d, int id, enum game_phase p, double x, double y)
{
	(void)d;
	events++;
	/* a finger never goes down twice, and only a finger that is down moves or lifts */
	if (id < 0 || id >= GAME_FINGERS || f[id].down != (p != GAME_DOWN)) {
		bad++;
		return;
	}
	f[id].down = p != GAME_UP;
	if (p != GAME_UP) {
		f[id].x = x;
		f[id].y = y;
	}
}

static int fingers(void)
{
	int i, n = 0;

	for (i = 0; i < GAME_FINGERS; i++)
		n += f[i].down;
	return n;
}

#define NEAR(a, b) (fabs((a) - (b)) < 1e-4)

int main(void)
{
	struct game_cfg c;
	struct game_state s;
	const double asp = 9.0 / 16.0;
	int i;

	game_cfg_defaults(&c);
	memset(&s, 0, sizeof(s));
#define KEY(k, p) game_key(&s, &c, (k), (p), asp, emit, NULL)

	CHECK(KEY(KEY_W, true));
	CHECK(f[GAME_JOY_ID].down && NEAR(f[GAME_JOY_ID].x, 0.18) && NEAR(f[GAME_JOY_ID].y, 0.58));
	i = events;
	CHECK(KEY(KEY_W, true) && events == i);                       /* autorepeat */
	CHECK(KEY(KEY_D, true));
	CHECK(NEAR(f[GAME_JOY_ID].x, 0.18 + 0.70710678 * 0.14 * asp) && NEAR(f[GAME_JOY_ID].y, 0.72 - 0.70710678 * 0.14));
	CHECK(KEY(KEY_S, true));                                      /* W+S cancel, D stays */
	CHECK(NEAR(f[GAME_JOY_ID].y, 0.72) && f[GAME_JOY_ID].x > 0.18);
	CHECK(KEY(KEY_SPACE, true) && KEY(KEY_LEFTSHIFT, true) && fingers() == 3);
	CHECK(KEY(KEY_RIGHTSHIFT, true) && fingers() == 3);           /* one button for both */
	CHECK(KEY(KEY_LEFTSHIFT, false) && fingers() == 3);
	CHECK(KEY(KEY_RIGHTSHIFT, false) && fingers() == 2);
	CHECK(KEY(KEY_W, false) && KEY(KEY_S, false) && f[GAME_JOY_ID].down);
	CHECK(KEY(KEY_D, false) && !f[GAME_JOY_ID].down && fingers() == 1);
	CHECK(KEY(KEY_SPACE, false) && fingers() == 0);

	CHECK(KEY(KEY_UP, true) && NEAR(f[GAME_JOY_ID].y, 0.58));
	CHECK(KEY(KEY_W, true) && KEY(KEY_UP, false) && f[GAME_JOY_ID].down);
	CHECK(KEY(KEY_W, false) && fingers() == 0);

	CHECK(!KEY(KEY_M, true) && !KEY(KEY_M, false) && !KEY(KEY_ESC, true));    /* not mapped */
	CHECK(!KEY(KEY_A, false));                                    /* never taken: not ours */

	CHECK(KEY(KEY_A, true) && KEY(KEY_E, true) && KEY(KEY_R, true) && KEY(KEY_LEFTCTRL, true));
	CHECK(fingers() == 4);
	game_release_all(&s, emit, NULL);
	CHECK(fingers() == 0 && !KEY(KEY_A, false));

	CHECK(game_cfg_set_key(&c, "m=50,50") == 0 && KEY(KEY_M, true) && NEAR(f[GAME_FIRST_BUTTON_ID].x, 0.5));
	game_release_all(&s, emit, NULL);
	CHECK(game_cfg_set_key(&c, "w=10,10") == 0 && KEY(KEY_W, true) && !f[GAME_JOY_ID].down);
	game_release_all(&s, emit, NULL);
	CHECK(game_cfg_set_key(&c, "w=none") == 0 && KEY(KEY_W, true) && f[GAME_JOY_ID].down);
	game_release_all(&s, emit, NULL);
	CHECK(game_cfg_set_key(&c, "bogus=1,1") == -1 && game_cfg_set_key(&c, "m=101,1") == -1);
	CHECK(game_cfg_set_key(&c, "m=nan,1") == -1 && game_cfg_set_key(&c, "m=1") == -1);
	CHECK(game_cfg_set_joystick(&c, "50,50,0") == -1 && game_cfg_set_joystick(&c, "50,50,10x") == -1);

	/* more keys than fingers: the extra ones are swallowed, nothing breaks */
	{
		static const int many[] = { KEY_1, KEY_2, KEY_3, KEY_4, KEY_5, KEY_6, KEY_7, KEY_8, KEY_9, KEY_0 };
		char v[16];

		for (i = 0; i < 10; i++) {
			snprintf(v, sizeof(v), "%d=10,10", (i + 1) % 10);
			CHECK(game_cfg_set_key(&c, v) == 0);
		}
		for (i = 0; i < 10; i++)
			CHECK(KEY(many[i], true));
		CHECK(fingers() == GAME_FINGERS - GAME_FIRST_BUTTON_ID);
		for (i = 0; i < 10; i++)
			CHECK(KEY(many[i], false));
		CHECK(fingers() == 0);
	}
	/* mouse buttons are binds like any key */
	game_cfg_defaults(&c);
	CHECK(KEY(BTN_LEFT, true) && KEY(BTN_RIGHT, true) && KEY(BTN_MIDDLE, true) && fingers() == 3);
	CHECK(KEY(BTN_LEFT, false) && KEY(BTN_RIGHT, false) && KEY(BTN_MIDDLE, false) && fingers() == 0);

	/* camera: a drag from the anchor, scaled by the sensitivity */
	game_look(&s, &c, 0.05, -0.02, emit, NULL);
	CHECK(f[GAME_LOOK_ID].down && NEAR(f[GAME_LOOK_ID].x, 0.67) && NEAR(f[GAME_LOOK_ID].y, 0.28));
	game_look_end(&s, emit, NULL);
	CHECK(fingers() == 0);
	CHECK(game_cfg_set_mouse(&c, "sensitivity", "200") == 0);
	game_look(&s, &c, 0.05, 0.0, emit, NULL);
	CHECK(NEAR(f[GAME_LOOK_ID].x, 0.72));
	i = events;
	game_look(&s, &c, 0.5, 0.0, emit, NULL);             /* past the zone: lifted and put back */
	CHECK(events > i + 4 && bad == 0 && f[GAME_LOOK_ID].x <= 0.80 + 1e-4);
	CHECK(KEY(KEY_W, true) && fingers() >= 1);           /* stick and camera together */
	game_look(&s, &c, -0.01, 0.0, emit, NULL);
	CHECK(f[GAME_LOOK_ID].down && f[GAME_JOY_ID].down);
	game_release_all(&s, emit, NULL);
	CHECK(fingers() == 0);
	CHECK(game_cfg_set_mouse(&c, "look", "100,0") == 0);
	game_look(&s, &c, 3.0, -3.0, emit, NULL);            /* an anchor at the edge still works */
	game_release_all(&s, emit, NULL);
	CHECK(fingers() == 0);
	CHECK(game_cfg_set_mouse(&c, "sensitivity", "9") == -1 && game_cfg_set_mouse(&c, "sensitivity", "nan") == -1);
	CHECK(game_cfg_set_mouse(&c, "mouse", "laser") == -1 && game_cfg_set_mouse(&c, "mouse", "pointer") == 0);
	CHECK(bad == 0);
	game_cfg_defaults(&c);                                /* remapped stick */
	CHECK(game_cfg_set_move(&c, "up=i") == 0 && !KEY(KEY_W, true) && KEY(KEY_I, true) && f[GAME_JOY_ID].down);
	CHECK(KEY(KEY_I, false) && fingers() == 0);
	CHECK(game_cfg_set_move(&c, "up=mouse-left") == -1 && game_cfg_set_move(&c, "fly=w") == -1);
	CHECK(game_cfg_set_move(&c, "up=w,i,k") == -1 && game_cfg_set_move(&c, "up=none") == 0);
	CHECK(!KEY(KEY_I, true) && fingers() == 0);
	/* more buttons held than fingers: the waiting one is touched as soon as a finger is free */
	game_cfg_defaults(&c);
	{
		static const uint16_t nine[] = { KEY_SPACE, KEY_LEFTSHIFT, KEY_LEFTCTRL, KEY_ENTER, KEY_E, KEY_R,
		                                 KEY_F, KEY_Q, BTN_LEFT };
		for (i = 0; i < 9; i++)
			KEY(nine[i], true);
		CHECK(fingers() == 8);
		KEY(KEY_SPACE, false);
		CHECK(fingers() == 8);
		for (i = 1; i < 9; i++)
			KEY(nine[i], false);
		CHECK(fingers() == 0 && bad == 0);
	}

	/* stress: keyboard only, mouse only, both; with focus losses. Nothing may stay down. */
	{
		static const uint16_t codes[] = { KEY_W, KEY_A, KEY_S, KEY_D, KEY_UP, KEY_DOWN, KEY_SPACE,
		                                  KEY_LEFTSHIFT, KEY_RIGHTSHIFT, KEY_LEFTCTRL, KEY_E, KEY_R, KEY_F,
		                                  KEY_Q, KEY_ENTER, BTN_LEFT, BTN_RIGHT, BTN_MIDDLE };
		const int n = sizeof(codes) / sizeof(codes[0]), keyboard = 15;
		int mode, k, step;

		srand(1);
		for (mode = 0; mode < 3; mode++) {           /* 0 keyboard, 1 mouse, 2 combined */
			for (step = 0; step < 20000; step++) {
				int what = rand() % 100;

				k = mode == 0 ? rand() % keyboard : mode == 1 ? keyboard + rand() % (n - keyboard)
				                                              : rand() % n;
				if (what == 0)
					game_release_all(&s, emit, NULL);
				else if (mode && what < 30)
					game_look(&s, &c, (rand() % 101 - 50) / 500.0, (rand() % 101 - 50) / 500.0, emit, NULL);
				else
					KEY(codes[k], rand() & 1);
			}
			for (k = 0; k < n; k++)
				KEY(codes[k], false);
			game_look_end(&s, emit, NULL);
			CHECK(fingers() == 0 && bad == 0);
		}
	}
	printf("gamemap: %s\n", fails ? "FAILED" : "ok");
	return fails != 0;
}
