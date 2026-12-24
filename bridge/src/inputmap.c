/* SPDX-License-Identifier: GPL-3.0-or-later */
#include "inputmap.h"

#include <linux/input-event-codes.h>
#include <stdio.h>
#include <string.h>
#include <strings.h>
#include <xkbcommon/xkbcommon.h>

static const char *const hk_names[HK_COUNT] = { "back", "home", "recents", "menu", "fullscreen", "release-pointer", "game-mode" };

void input_cfg_defaults(struct input_cfg *c)
{
	static const char *const def[HK_COUNT] = { "alt+Left", "alt+Home", "alt+Up", "alt+Down", "F11", "ctrl+alt+p", "ctrl+alt+g" };
	int i;

	memset(c, 0, sizeof(*c));
	game_cfg_defaults(&c->game);
	for (i = 0; i < HK_COUNT; i++)
		hotkey_parse(def[i], &c->hk[i]);
}

int hotkey_parse(const char *s, struct hotkey *out)
{
	struct hotkey h = { 0, 0 };
	char buf[96], *tok, *save = NULL;
	xkb_keysym_t sym;

	if (!s || !*s || strlen(s) >= sizeof(buf))
		return -1;
	if (strcasecmp(s, "none") == 0) {
		*out = h;
		return 0;
	}
	if (s[strlen(s) - 1] == '+')
		return -1;
	strcpy(buf, s);
	for (tok = strtok_r(buf, "+", &save); tok; tok = strtok_r(NULL, "+", &save)) {
		if (h.keysym)
			return -1;                      /* something follows the key */
		if (!strcasecmp(tok, "ctrl")) h.mods |= HK_CTRL;
		else if (!strcasecmp(tok, "alt")) h.mods |= HK_ALT;
		else if (!strcasecmp(tok, "shift")) h.mods |= HK_SHIFT;
		else if (!strcasecmp(tok, "super")) h.mods |= HK_SUPER;
		else {
			sym = xkb_keysym_from_name(tok, XKB_KEYSYM_NO_FLAGS);
			if (sym == XKB_KEY_NoSymbol)
				sym = xkb_keysym_from_name(tok, XKB_KEYSYM_CASE_INSENSITIVE);
			if (sym == XKB_KEY_NoSymbol)
				return -1;
			h.keysym = xkb_keysym_to_lower(sym);
		}
	}
	if (!h.keysym)
		return -1;
	*out = h;
	return 0;
}

int hotkey_match(const struct input_cfg *c, uint32_t state, uint32_t keysym)
{
	int i;

	if (!keysym)
		return -1;
	for (i = 0; i < HK_COUNT; i++)
		if (c->hk[i].keysym == xkb_keysym_to_lower(keysym) && c->hk[i].mods == (state & HK_MODS))
			return i;
	return -1;
}

static int fail(char *err, size_t n, const char *what, const char *v)
{
	if (err && n)
		snprintf(err, n, "bad %s '%.60s'", what, v ? v : "");
	return -1;
}

int input_cfg_set(struct input_cfg *c, const char *key, const char *value, char *err, size_t errlen)
{
	if (!value)
		return fail(err, errlen, key, value);
	if (!strcmp(key, "keyboard")) {
		if (!strcmp(value, "auto")) c->kbd = KBD_AUTO;
		else if (!strcmp(value, "raw")) c->kbd = KBD_RAW;
		else return fail(err, errlen, "keyboard mode (auto|raw)", value);
	} else if (!strcmp(key, "pointer")) {
		if (!strcmp(value, "mouse")) c->ptr = PTR_MOUSE;
		else if (!strcmp(value, "touch")) c->ptr = PTR_TOUCH;
		else return fail(err, errlen, "pointer mode (mouse|touch)", value);
	} else if (!strcmp(key, "right-click")) {
		if (!strcmp(value, "secondary")) c->right_is_back = false;
		else if (!strcmp(value, "back")) c->right_is_back = true;
		else return fail(err, errlen, "right-click (secondary|back)", value);
	} else if (!strcmp(key, "paste")) {
		if (!strcmp(value, "auto")) c->paste = PASTE_AUTO;
		else if (!strcmp(value, "wayland")) c->paste = PASTE_WAYLAND;
		else if (!strcmp(value, "x11")) c->paste = PASTE_X11;
		else return fail(err, errlen, "paste (auto|wayland|x11)", value);
	} else if (!strcmp(key, "clipboard")) {
		if (!strcmp(value, "both")) c->clip = CLIP_BOTH;
		else if (!strcmp(value, "to-android")) c->clip = CLIP_TO_ANDROID;
		else if (!strcmp(value, "to-host")) c->clip = CLIP_TO_HOST;
		else if (!strcmp(value, "off")) c->clip = CLIP_OFF;
		else return fail(err, errlen, "clipboard (both|to-android|to-host|off)", value);
	} else if (!strcmp(key, "game-joystick")) {
		if (game_cfg_set_joystick(&c->game, value) != 0)
			return fail(err, errlen, "joystick (X,Y,RADIUS in percent)", value);
	} else if (!strcmp(key, "game-key")) {
		if (game_cfg_set_key(&c->game, value) != 0)
			return fail(err, errlen, "game key (NAME=X,Y or NAME=none)", value);
	} else if (!strcmp(key, "game-look") || !strcmp(key, "game-sensitivity") ||
	           !strcmp(key, "game-pointer-speed") || !strcmp(key, "game-mouse")) {
		if (game_cfg_set_mouse(&c->game, key + strlen("game-"), value) != 0)
			return fail(err, errlen, key, value);
	} else if (!strcmp(key, "game-move")) {
		if (game_cfg_set_move(&c->game, value) != 0)
			return fail(err, errlen, "joystick keys (up|left|down|right=KEY[,KEY])", value);
	} else if (!strcmp(key, "game-map")) {
		if (strcmp(value, "default"))
			return fail(err, errlen, "game map (default)", value);
		game_cfg_defaults(&c->game);
	} else if (!strcmp(key, "hotkey")) {
		const char *eq = strchr(value, '=');
		struct hotkey h;
		int i;

		if (!eq)
			return fail(err, errlen, "hotkey (ACTION=COMBO)", value);
		for (i = 0; i < HK_COUNT; i++)
			if (strlen(hk_names[i]) == (size_t)(eq - value) && !strncmp(value, hk_names[i], (size_t)(eq - value)))
				break;
		if (i == HK_COUNT)
			return fail(err, errlen, "hotkey action", value);
		if (hotkey_parse(eq + 1, &h) != 0)
			return fail(err, errlen, "key combination", eq + 1);
		c->hk[i] = h;
	} else {
		return fail(err, errlen, "setting", key);
	}
	return 0;
}

struct btn_map button_map(const struct input_cfg *c, unsigned int b)
{
	struct btn_map m = { BTN_KIND_NONE, 0, 0, 0 };

	switch (b) {
	case 1: m.kind = BTN_KIND_BUTTON; m.code = BTN_LEFT; break;
	case 2: m.kind = BTN_KIND_BUTTON; m.code = BTN_MIDDLE; break;
	case 3:
		m.kind = c->right_is_back ? BTN_KIND_BACK : BTN_KIND_BUTTON;
		m.code = BTN_RIGHT;
		break;
	case 4: case 5: m.kind = BTN_KIND_SCROLL; m.axis = 0; m.dir = b == 4 ? -1 : 1; break;
	case 6: case 7: m.kind = BTN_KIND_SCROLL; m.axis = 1; m.dir = b == 6 ? -1 : 1; break;
	case 8: m.kind = BTN_KIND_BUTTON; m.code = BTN_SIDE; break;
	case 9: m.kind = BTN_KIND_BUTTON; m.code = BTN_EXTRA; break;
	default: break;
	}
	return m;
}

bool ascii_to_evdev(uint32_t ch, uint32_t *code, bool *shift)
{
	/* rows of a US keyboard: plain, shifted, evdev code of the first key */
	static const struct { const char *lo, *hi; uint32_t first; } row[] = {
		{ "1234567890-=", "!@#$%^&*()_+", KEY_1 },
		{ "qwertyuiop[]", "QWERTYUIOP{}", KEY_Q },
		{ "asdfghjkl;'`", "ASDFGHJKL:\"~", KEY_A },
		{ "\\zxcvbnm,./", "|ZXCVBNM<>?", KEY_BACKSLASH },
	};
	size_t i;

	if (ch == ' ' || ch == '\n' || ch == '\t') {
		*code = ch == ' ' ? KEY_SPACE : ch == '\n' ? KEY_ENTER : KEY_TAB;
		*shift = false;
		return true;
	}
	if (ch <= 0x20 || ch >= 0x7f)
		return false;
	for (i = 0; i < sizeof(row) / sizeof(row[0]); i++) {
		const char *p = strchr(row[i].lo, (int)ch);

		*shift = false;
		if (!p) {
			p = strchr(row[i].hi, (int)ch);
			if (!p)
				continue;
			*shift = true;
			*code = row[i].first + (uint32_t)(p - row[i].hi);
		} else {
			*code = row[i].first + (uint32_t)(p - row[i].lo);
		}
		return true;
	}
	return false;
}

int utf8_next(const char *s, size_t len, uint32_t *cp)
{
	const unsigned char *u = (const unsigned char *)s;
	uint32_t v, min;
	int n, i;

	if (!len)
		return 0;
	if (u[0] < 0x80) { *cp = u[0]; return 1; }
	if ((u[0] & 0xe0) == 0xc0) { n = 2; v = u[0] & 0x1f; min = 0x80; }
	else if ((u[0] & 0xf0) == 0xe0) { n = 3; v = u[0] & 0x0f; min = 0x800; }
	else if ((u[0] & 0xf8) == 0xf0) { n = 4; v = u[0] & 0x07; min = 0x10000; }
	else return 0;
	if ((size_t)n > len)
		return 0;
	for (i = 1; i < n; i++) {
		if ((u[i] & 0xc0) != 0x80)
			return 0;
		v = (v << 6) | (u[i] & 0x3f);
	}
	if (v < min || v > 0x10ffff || (v >= 0xd800 && v <= 0xdfff))
		return 0;
	*cp = v;
	return n;
}

int utf8_encode(uint32_t cp, char out[4])
{
	if (cp > 0x10ffff || (cp >= 0xd800 && cp <= 0xdfff))
		return 0;
	if (cp < 0x80) { out[0] = (char)cp; return 1; }
	if (cp < 0x800) {
		out[0] = (char)(0xc0 | (cp >> 6)); out[1] = (char)(0x80 | (cp & 0x3f));
		return 2;
	}
	if (cp < 0x10000) {
		out[0] = (char)(0xe0 | (cp >> 12)); out[1] = (char)(0x80 | ((cp >> 6) & 0x3f));
		out[2] = (char)(0x80 | (cp & 0x3f));
		return 3;
	}
	out[0] = (char)(0xf0 | (cp >> 18)); out[1] = (char)(0x80 | ((cp >> 12) & 0x3f));
	out[2] = (char)(0x80 | ((cp >> 6) & 0x3f)); out[3] = (char)(0x80 | (cp & 0x3f));
	return 4;
}

bool utf8_valid(const char *s, size_t len)
{
	uint32_t cp;

	while (len) {
		int n = utf8_next(s, len, &cp);

		if (!n || !cp)
			return false;
		s += n;
		len -= (size_t)n;
	}
	return true;
}
