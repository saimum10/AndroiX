/* SPDX-License-Identifier: GPL-3.0-or-later
 * Unit test of src/inputmap.c. */
#include <linux/input-event-codes.h>
#include <stdio.h>
#include <string.h>
#include <xkbcommon/xkbcommon.h>

#include "inputmap.h"

static int checks, failed;
#define CHECK(x) do { checks++; if (!(x)) { failed++; printf("FAIL line %d: %s\n", __LINE__, #x); } } while (0)

int main(void)
{
	struct input_cfg c, before;
	struct hotkey h;
	struct btn_map m;
	char err[128], u[4];
	uint32_t code, cp, i;
	bool shift;

	input_cfg_defaults(&c);
	CHECK(c.kbd == KBD_AUTO && c.ptr == PTR_MOUSE && c.paste == PASTE_AUTO && !c.right_is_back);
	CHECK(hotkey_match(&c, HK_ALT, XKB_KEY_Left) == HK_BACK);
	CHECK(hotkey_match(&c, HK_ALT | 0x10 /* NumLock */, XKB_KEY_Home) == HK_HOME);
	CHECK(hotkey_match(&c, 0, XKB_KEY_F11) == HK_FULLSCREEN);
	CHECK(hotkey_match(&c, HK_CTRL | HK_ALT, XKB_KEY_p) == HK_RELEASE);
	CHECK(hotkey_match(&c, 0, XKB_KEY_Left) == -1);
	CHECK(hotkey_match(&c, HK_ALT | HK_SHIFT, XKB_KEY_Left) == -1);

	CHECK(hotkey_parse("Ctrl+Shift+B", &h) == 0 && h.mods == (HK_CTRL | HK_SHIFT) && h.keysym == XKB_KEY_b);
	CHECK(hotkey_parse("super+f5", &h) == 0 && h.mods == HK_SUPER && h.keysym == XKB_KEY_F5);
	CHECK(hotkey_parse("none", &h) == 0 && !h.keysym);
	CHECK(hotkey_parse("", &h) != 0);
	CHECK(hotkey_parse("alt+", &h) != 0);
	CHECK(hotkey_parse("alt", &h) != 0);
	CHECK(hotkey_parse("a+alt", &h) != 0);
	CHECK(hotkey_parse("hyper+a", &h) != 0);
	CHECK(hotkey_parse("alt+NoSuchKey", &h) != 0);

	CHECK(input_cfg_set(&c, "keyboard", "raw", err, sizeof(err)) == 0 && c.kbd == KBD_RAW);
	CHECK(input_cfg_set(&c, "pointer", "touch", err, sizeof(err)) == 0 && c.ptr == PTR_TOUCH);
	CHECK(input_cfg_set(&c, "right-click", "back", err, sizeof(err)) == 0 && c.right_is_back);
	CHECK(input_cfg_set(&c, "paste", "x11", err, sizeof(err)) == 0 && c.paste == PASTE_X11);
	CHECK(input_cfg_set(&c, "hotkey", "back=ctrl+b", err, sizeof(err)) == 0);
	CHECK(hotkey_match(&c, HK_CTRL, XKB_KEY_b) == HK_BACK);
	CHECK(input_cfg_set(&c, "hotkey", "back=none", err, sizeof(err)) == 0);
	CHECK(hotkey_match(&c, HK_CTRL, XKB_KEY_b) == -1);
	CHECK(c.clip == CLIP_BOTH);
	CHECK(input_cfg_set(&c, "clipboard", "to-host", err, sizeof(err)) == 0 && c.clip == CLIP_TO_HOST);
	CHECK(input_cfg_set(&c, "clipboard", "to-android", err, sizeof(err)) == 0 && c.clip == CLIP_TO_ANDROID);
	CHECK(input_cfg_set(&c, "clipboard", "off", err, sizeof(err)) == 0 && c.clip == CLIP_OFF);
	CHECK(input_cfg_set(&c, "clipboard", "both", err, sizeof(err)) == 0 && c.clip == CLIP_BOTH);
	CHECK(input_cfg_set(&c, "clipboard", "sometimes", err, sizeof(err)) != 0 && strstr(err, "clipboard"));
	before = c;
	CHECK(input_cfg_set(&c, "keyboard", "x", err, sizeof(err)) != 0 && strstr(err, "keyboard"));
	CHECK(input_cfg_set(&c, "hotkey", "jump=a", err, sizeof(err)) != 0);
	CHECK(input_cfg_set(&c, "hotkey", "back", err, sizeof(err)) != 0);
	CHECK(input_cfg_set(&c, "volume", "1", err, sizeof(err)) != 0);
	CHECK(input_cfg_set(&c, "pointer", NULL, err, sizeof(err)) != 0);
	CHECK(memcmp(&before, &c, sizeof(c)) == 0);

	input_cfg_defaults(&c);
	m = button_map(&c, 1); CHECK(m.kind == BTN_KIND_BUTTON && m.code == BTN_LEFT);
	m = button_map(&c, 3); CHECK(m.kind == BTN_KIND_BUTTON && m.code == BTN_RIGHT);
	m = button_map(&c, 4); CHECK(m.kind == BTN_KIND_SCROLL && m.axis == 0 && m.dir == -1);
	m = button_map(&c, 7); CHECK(m.kind == BTN_KIND_SCROLL && m.axis == 1 && m.dir == 1);
	m = button_map(&c, 8); CHECK(m.code == BTN_SIDE);
	m = button_map(&c, 12); CHECK(m.kind == BTN_KIND_NONE);
	c.right_is_back = true;
	m = button_map(&c, 3); CHECK(m.kind == BTN_KIND_BACK);

	CHECK(ascii_to_evdev('a', &code, &shift) && code == KEY_A && !shift);
	CHECK(ascii_to_evdev('Z', &code, &shift) && code == KEY_Z && shift);
	CHECK(ascii_to_evdev('0', &code, &shift) && code == KEY_0 && !shift);
	CHECK(ascii_to_evdev('?', &code, &shift) && code == KEY_SLASH && shift);
	CHECK(ascii_to_evdev('"', &code, &shift) && code == KEY_APOSTROPHE && shift);
	CHECK(ascii_to_evdev('\\', &code, &shift) && code == KEY_BACKSLASH && !shift);
	CHECK(ascii_to_evdev('\n', &code, &shift) && code == KEY_ENTER);
	CHECK(!ascii_to_evdev(0x995, &code, &shift) && !ascii_to_evdev(1, &code, &shift) && !ascii_to_evdev(0, &code, &shift));
	for (i = 0x20; i < 0x7f; i++)
		CHECK(ascii_to_evdev(i, &code, &shift) && code > 0 && code < 58);

	CHECK(utf8_encode(0x995, u) == 3 && utf8_next(u, 3, &cp) == 3 && cp == 0x995);
	CHECK(utf8_encode(0x1F600, u) == 4 && utf8_next(u, 4, &cp) == 4 && cp == 0x1F600);
	CHECK(utf8_encode(0xD800, u) == 0 && utf8_encode(0x110000, u) == 0);
	CHECK(utf8_valid("\xe0\xa6\xac\xe0\xa6\xbe", 6));
	CHECK(!utf8_valid("\xe0\xa6", 2) && !utf8_valid("\xc0\xaf", 2) && !utf8_valid("\xed\xa0\x80", 3));
	CHECK(!utf8_valid("a\0b", 3));

	printf("%d checks, %d failed\n", checks, failed);
	return failed != 0;
}
