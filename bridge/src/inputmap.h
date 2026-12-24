/* SPDX-License-Identifier: GPL-3.0-or-later
 *
 * Phase 6: the parts of input handling that need neither X11 nor Wayland (configuration, hotkeys,
 * button mapping, ASCII -> evdev keys, UTF-8). Unit tested by test/test-inputmap.c.
 */
#ifndef ANDROIX_INPUTMAP_H
#define ANDROIX_INPUTMAP_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "gamemap.h"

enum kbd_mode { KBD_AUTO = 0, KBD_RAW };               /* auto: host IME / Unicode layouts are honoured */
enum ptr_mode { PTR_MOUSE = 0, PTR_TOUCH };            /* touch: the left button is a finger */
enum paste_mode { PASTE_AUTO = 0, PASTE_WAYLAND, PASTE_X11 };
/* Phase 7: which way the clipboard crosses between Android and X11 */
enum clip_mode { CLIP_BOTH = 0, CLIP_TO_ANDROID, CLIP_TO_HOST, CLIP_OFF };

enum hk_action { HK_BACK, HK_HOME, HK_RECENTS, HK_MENU, HK_FULLSCREEN, HK_RELEASE, HK_GAME, HK_COUNT };

/* modifier bits of a hotkey, same values as the X core state mask */
#define HK_SHIFT 0x01u
#define HK_CTRL  0x04u
#define HK_ALT   0x08u
#define HK_SUPER 0x40u
#define HK_MODS  (HK_SHIFT | HK_CTRL | HK_ALT | HK_SUPER)

struct hotkey { uint32_t mods; uint32_t keysym; };     /* keysym 0 = disabled */

struct input_cfg {
	enum kbd_mode kbd;
	enum ptr_mode ptr;
	enum paste_mode paste;
	bool right_is_back;
	enum clip_mode clip;
	struct hotkey hk[HK_COUNT];
	struct game_cfg game;                   /* keys -> touches while game mode is on */
};

void input_cfg_defaults(struct input_cfg *c);
/* key: "keyboard", "pointer", "right-click", "paste", "clipboard", "game-joystick", "game-key", "game-map" (value "default"),
 * "game-look", "game-sensitivity", "game-pointer-speed", "game-mouse", "hotkey" (value "ACTION=COMBO" or "ACTION=none").
 * 0 = ok, -1 = rejected (the configuration is unchanged, err says why). */
int input_cfg_set(struct input_cfg *c, const char *key, const char *value, char *err, size_t errlen);
int hotkey_parse(const char *s, struct hotkey *out);
/* -1 = no hotkey matches */
int hotkey_match(const struct input_cfg *c, uint32_t state, uint32_t keysym);

enum btn_kind { BTN_KIND_NONE, BTN_KIND_BUTTON, BTN_KIND_SCROLL, BTN_KIND_BACK };
struct btn_map {
	enum btn_kind kind;
	uint32_t code;            /* BUTTON: linux BTN_* */
	int axis, dir;            /* SCROLL: wl axis (0 vertical, 1 horizontal), -1 / +1 */
};
struct btn_map button_map(const struct input_cfg *c, unsigned int x_button);

/* US-layout key for a printable ASCII character (or '\n', '\t'). */
bool ascii_to_evdev(uint32_t ch, uint32_t *code, bool *shift);
/* Decodes one UTF-8 character. Returns its length in bytes, 0 if invalid. */
int utf8_next(const char *s, size_t len, uint32_t *cp);
int utf8_encode(uint32_t cp, char out[4]);
bool utf8_valid(const char *s, size_t len);

#endif
