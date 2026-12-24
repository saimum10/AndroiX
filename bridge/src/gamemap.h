/* SPDX-License-Identifier: GPL-3.0-or-later
 *
 * Gaming input: keys and mouse -> virtual touches (WASD / arrow joystick, buttons, camera drag).
 * Pure code (no X11, no Wayland), unit tested by test/test-gamemap.c.
 * Positions are fractions of the window (0..1), the joystick radius a fraction of its height.
 */
#ifndef ANDROIX_GAMEMAP_H
#define ANDROIX_GAMEMAP_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define GAME_MAX_BINDS 64         /* at least every name of the key table */
#define GAME_KEY_LIMIT 0x120      /* evdev keys and BTN_LEFT/RIGHT/MIDDLE */
#define GAME_LOOK_ID 0            /* free while the pointer is captured: no mouse finger then */
#define GAME_JOY_ID 1             /* touch id 0 is the mouse finger (pointer mode "touch") */
#define GAME_FIRST_BUTTON_ID 2
#define GAME_FINGERS 10           /* Android side: ids 0..9 */

struct game_bind { uint16_t code, code2; float x, y; };   /* code2: the other Shift/Ctrl, or 0 */

struct game_cfg {
	float joy_x, joy_y, joy_r;
	float look_x, look_y;                     /* where the camera drag starts */
	float sensitivity;                        /* camera finger travel / mouse travel */
	float pointer_speed;                      /* relative motion for apps that lock the pointer */
	bool mouse_pointer;                       /* true: the mouse stays an Android mouse */
	uint16_t move[4][2];                      /* joystick keys: up, left, down, right; 0 = none */
	int nbinds;
	struct game_bind bind[GAME_MAX_BINDS];
};

enum game_phase { GAME_DOWN, GAME_MOTION, GAME_UP };
typedef void (*game_emit_fn)(void *data, int id, enum game_phase phase, double x, double y);

struct game_state {
	uint8_t held[GAME_KEY_LIMIT];             /* evdev codes this layer has taken */
	uint16_t finger[GAME_FINGERS];            /* buttons: key code of the bind, 0 = free */
	bool joy_down;
	double joy_x, joy_y;
	bool look_down;
	double look_x, look_y;
};

void game_cfg_defaults(struct game_cfg *c);
/* "X,Y,RADIUS" in percent. 0 = ok, -1 = rejected (unchanged). */
int game_cfg_set_joystick(struct game_cfg *c, const char *value);
/* "NAME=X,Y" (percent) or "NAME=none". 0 = ok, -1 = rejected (unchanged). */
int game_cfg_set_key(struct game_cfg *c, const char *value);

/* "DIR=NAME[,NAME]" or "DIR=none", DIR: up|left|down|right. 0 = ok, -1 = rejected (unchanged). */
int game_cfg_set_move(struct game_cfg *c, const char *value);

/* name: "look" (X,Y percent), "sensitivity" or "pointer-speed" (10..500 percent), "mouse" (touch|pointer).
 * 0 = ok, -1 = rejected (unchanged). */
int game_cfg_set_mouse(struct game_cfg *c, const char *name, const char *value);

/* Mouse moved by (dx, dy), fractions of the window width / height: drags the camera finger. */
void game_look(struct game_state *s, const struct game_cfg *c, double dx, double dy, game_emit_fn emit, void *data);
void game_look_end(struct game_state *s, game_emit_fn emit, void *data);

/* aspect = window height / width. true: the key belongs to the game layer and must not reach Android as a key. */
bool game_key(struct game_state *s, const struct game_cfg *c, uint32_t code, bool press, double aspect,
              game_emit_fn emit, void *data);
/* lifts every virtual finger and forgets every key */
void game_release_all(struct game_state *s, game_emit_fn emit, void *data);

#endif
