/* SPDX-License-Identifier: GPL-3.0-or-later
 *
 * androix-bridge: X11 display backend for the AndroiX Android container (Phase 4: one window,
 * Phase 5: optionally one window per Android task).
 *
 * The Android image draws through the Wayland protocol; this process speaks that protocol on a
 * private socket and shows the result in an X11 window. See docs/PHASE4_REPORT.md.
 */
#define _GNU_SOURCE
#include "bridge.h"
#include "dmabuf.h"

#include <errno.h>
#include <getopt.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

static void usage(FILE *out)
{
	fprintf(out,
	"usage: androix-bridge [options]\n"
	"\n"
	"Wayland server on a private socket + one X11 window (AndroiX display backend).\n"
	"\n"
	"  --socket NAME        Wayland socket name in $XDG_RUNTIME_DIR (default androix-0)\n"
	"  --display NAME       X display (default $DISPLAY)\n"
	"  --size WxH           initial window size in pixels (default 1280x720)\n"
	"  --fullscreen         start fullscreen (F11 toggles while the window has focus)\n"
	"  --no-show            do not map the window until SIGUSR1\n"
	"  --title TEXT         title of the desktop window (default AndroiX)\n"
	"  --mode MODE          desktop: one window for Android's desktop (default)\n"
	"                       multi:   one X11 window per Android task, with title, icon and WM_CLASS\n"
	"  --icon-dir DIR       Waydroid icon directory (<package>.png) for the icons of multi-window mode\n"
	"  --keyboard MODE      auto: host input method and non-ASCII layouts (default) | raw: key codes only\n"
	"  --pointer MODE       mouse (default) | touch: the left button is a finger\n"
	"  --right-click WHAT   secondary (default) | back\n"
	"  --paste HOW          how composed text reaches Android: auto (default) | wayland | x11\n"
	"  --clipboard DIR      both (default) | to-android | to-host | off (text only)\n"
	"  --hotkey ACT=COMBO   back, home, recents, menu, fullscreen, release-pointer, game-mode; 'none' disables\n"
	"  --game-joystick X,Y,R   game mode: centre and radius of the WASD stick, percent of the window\n"
	"  --game-key NAME=X,Y     game mode: a key taps here (percent); NAME=none removes it\n"
	"  --game-move DIR=KEYS    joystick keys, e.g. up=i or left=a,left\n"
	"  --game-look X,Y         game mode: where the camera drag starts (percent)\n"
	"  --game-sensitivity N    game mode: camera speed, 10..500 percent\n"
	"  --game-pointer-speed N  mouse speed for apps that lock the pointer, 10..500 percent\n"
	"  --game-mouse MODE       game mode: touch (mouse drags the camera) | pointer (stays a mouse)\n"
	"  --dpi N              DPI reported to clients (default: Xft.dpi, else screen size, else 96)\n"
	"  --scale N            wl_output scale (default 1; Android handles density itself)\n"
	"  --refresh HZ         frame pacing; 'auto' follows the display (default), 0 = unpaced\n"
	"  --present MODE       auto | shm-fd | put-image (default auto)\n"
	"  --full-frame         ignore client damage and present whole buffers (diagnostic)\n"
	"  --stats-file PATH    write JSON statistics there once per second\n"
	"  --stats-interval S   log a statistics line every S seconds (default 0 = off)\n"
	"  --run-for S          exit after S seconds (tests and benchmarks)\n"
	"  --wire-log           log every Wayland request/event (very verbose)\n"
	"  -v, --verbose        debug logging\n"
	"  --probe              print facts about the X display as JSON and exit\n"
	"  --gpu-node PATH      DRM render node for GPU buffers (default: first usable /dev/dri/renderD*)\n"
	"  --no-dmabuf          offer wl_shm only (software rendering)\n"
	"  --probe-gpu          test GPU buffer support, print JSON and exit (needs no X server)\n"
	"  --version, --help\n"
	"\n"
	"Signals: SIGUSR1 shows the window(s), SIGUSR2 logs statistics, SIGTERM/SIGINT quit.\n");
}

/* systemd Type=notify without libsystemd: one datagram to $NOTIFY_SOCKET */
static void notify_ready(const char *status)
{
	const char *path = getenv("NOTIFY_SOCKET");
	struct sockaddr_un sa;
	char msg[256];
	int fd, n;
	socklen_t len;

	if (!path || !*path || (path[0] != '/' && path[0] != '@') || strlen(path) >= sizeof(sa.sun_path))
		return;
	memset(&sa, 0, sizeof(sa));
	sa.sun_family = AF_UNIX;
	strcpy(sa.sun_path, path);
	if (sa.sun_path[0] == '@')
		sa.sun_path[0] = '\0';
	len = (socklen_t)(offsetof(struct sockaddr_un, sun_path) + strlen(path));
	fd = socket(AF_UNIX, SOCK_DGRAM | SOCK_CLOEXEC, 0);
	if (fd < 0)
		return;
	n = snprintf(msg, sizeof(msg), "READY=1\nSTATUS=%s\n", status);
	if (sendto(fd, msg, (size_t)n, 0, (struct sockaddr *)&sa, len) < 0)
		LOGW("sd_notify failed: %s", strerror(errno));
	close(fd);
}

enum {
	OPT_SOCKET = 256, OPT_DISPLAY, OPT_SIZE, OPT_FULLSCREEN, OPT_NO_SHOW, OPT_TITLE, OPT_DPI, OPT_SCALE,
	OPT_REFRESH, OPT_PRESENT, OPT_FULL_FRAME, OPT_STATS_FILE, OPT_STATS_INTERVAL, OPT_RUN_FOR, OPT_WIRE,
	OPT_PROBE, OPT_MODE, OPT_ICON_DIR, OPT_VERSION, OPT_HELP,
	OPT_KEYBOARD, OPT_POINTER, OPT_RIGHT, OPT_PASTE, OPT_CLIPBOARD, OPT_HOTKEY, OPT_GAME_JOY, OPT_GAME_KEY,
	OPT_GAME_LOOK, OPT_GAME_SENS, OPT_GAME_SPEED, OPT_GAME_MOUSE, OPT_GAME_MOVE,
	OPT_GPU_NODE, OPT_NO_DMABUF, OPT_PROBE_GPU,
};

static const struct option long_opts[] = {
	{ "socket", required_argument, 0, OPT_SOCKET },
	{ "display", required_argument, 0, OPT_DISPLAY },
	{ "size", required_argument, 0, OPT_SIZE },
	{ "fullscreen", no_argument, 0, OPT_FULLSCREEN },
	{ "no-show", no_argument, 0, OPT_NO_SHOW },
	{ "title", required_argument, 0, OPT_TITLE },
	{ "dpi", required_argument, 0, OPT_DPI },
	{ "scale", required_argument, 0, OPT_SCALE },
	{ "refresh", required_argument, 0, OPT_REFRESH },
	{ "present", required_argument, 0, OPT_PRESENT },
	{ "full-frame", no_argument, 0, OPT_FULL_FRAME },
	{ "stats-file", required_argument, 0, OPT_STATS_FILE },
	{ "stats-interval", required_argument, 0, OPT_STATS_INTERVAL },
	{ "run-for", required_argument, 0, OPT_RUN_FOR },
	{ "wire-log", no_argument, 0, OPT_WIRE },
	{ "probe", no_argument, 0, OPT_PROBE },
	{ "mode", required_argument, 0, OPT_MODE },
	{ "icon-dir", required_argument, 0, OPT_ICON_DIR },
	{ "keyboard", required_argument, 0, OPT_KEYBOARD },
	{ "pointer", required_argument, 0, OPT_POINTER },
	{ "right-click", required_argument, 0, OPT_RIGHT },
	{ "paste", required_argument, 0, OPT_PASTE },
	{ "clipboard", required_argument, 0, OPT_CLIPBOARD },
	{ "hotkey", required_argument, 0, OPT_HOTKEY },
	{ "game-joystick", required_argument, 0, OPT_GAME_JOY },
	{ "game-key", required_argument, 0, OPT_GAME_KEY },
	{ "game-look", required_argument, 0, OPT_GAME_LOOK },
	{ "game-sensitivity", required_argument, 0, OPT_GAME_SENS },
	{ "game-pointer-speed", required_argument, 0, OPT_GAME_SPEED },
	{ "game-mouse", required_argument, 0, OPT_GAME_MOUSE },
	{ "game-move", required_argument, 0, OPT_GAME_MOVE },
	{ "gpu-node", required_argument, 0, OPT_GPU_NODE },
	{ "no-dmabuf", no_argument, 0, OPT_NO_DMABUF },
	{ "probe-gpu", no_argument, 0, OPT_PROBE_GPU },
	{ "verbose", no_argument, 0, 'v' },
	{ "version", no_argument, 0, OPT_VERSION },
	{ "help", no_argument, 0, OPT_HELP },
	{ 0, 0, 0, 0 },
};

static int parse_double(const char *s, double lo, double hi, double *out)
{
	char *end = NULL;
	double v = strtod(s, &end);

	if (end == s || *end != '\0' || v < lo || v > hi)
		return -1;
	*out = v;
	return 0;
}

/* AndroiX (Phase 4): the saved clipboard setting also applies when systemd starts the bridge without
 * --clipboard. No file: the default. A file that cannot be understood: off. */
static void load_saved_clipboard(struct input_cfg *cfg)
{
	const char *base = getenv("XDG_CONFIG_HOME"), *home = getenv("HOME");
	char path[4096], buf[512], err[128], *p, *end = NULL;
	FILE *f;
	size_t n;

	if (base && *base)
		snprintf(path, sizeof(path), "%s/androix/clipboard.json", base);
	else if (home && *home)
		snprintf(path, sizeof(path), "%s/.config/androix/clipboard.json", home);
	else
		return;
	f = fopen(path, "r");
	if (!f) {
		if (errno != ENOENT)
			input_cfg_set(cfg, "clipboard", "off", err, sizeof(err));
		return;
	}
	n = fread(buf, 1, sizeof(buf) - 1, f);
	fclose(f);
	buf[n] = '\0';
	p = strstr(buf, "\"mode\"");
	if (p) {
		p += 6;
		p += strspn(p, " \t\r\n:");
		if (*p == '"')
			end = strchr(++p, '"');
	}
	if (end)
		*end = '\0';
	if (!end || input_cfg_set(cfg, "clipboard", p, err, sizeof(err)) != 0)
		input_cfg_set(cfg, "clipboard", "off", err, sizeof(err));
}

int main(int argc, char **argv)
{
	struct options o = {
		.socket_name = "androix-0",
		.title = "AndroiX",
		.width = 1280,
		.height = 720,
		.scale = 1,
		.refresh = -1.0,
		.present = PRESENT_AUTO,
	};
	struct bridge *b;
	int c, rc;
	double d;

	signal(SIGPIPE, SIG_IGN);
	input_cfg_defaults(&o.input);
	load_saved_clipboard(&o.input);         /* --clipboard below overrides it */
	while ((c = getopt_long(argc, argv, "hv", long_opts, NULL)) != -1) {
		switch (c) {
		case OPT_SOCKET: o.socket_name = optarg; break;
		case OPT_DISPLAY: o.display = optarg; break;
		case OPT_SIZE:
			if (parse_size(optarg, &o.width, &o.height) != 0) {
				fprintf(stderr, "androix-bridge: bad --size '%s' (use WxH, 16..16384)\n", optarg);
				return 2;
			}
			break;
		case OPT_FULLSCREEN: o.fullscreen = true; break;
		case OPT_NO_SHOW: o.no_show = true; break;
		case OPT_TITLE: o.title = optarg; break;
		case OPT_DPI:
			if (parse_double(optarg, 40, 600, &o.dpi) != 0) {
				fprintf(stderr, "androix-bridge: bad --dpi '%s' (40..600)\n", optarg);
				return 2;
			}
			break;
		case OPT_SCALE:
			if (parse_double(optarg, 1, 8, &d) != 0 || d != (int)d) {
				fprintf(stderr, "androix-bridge: bad --scale '%s' (integer 1..8)\n", optarg);
				return 2;
			}
			o.scale = (int)d;
			break;
		case OPT_REFRESH:
			if (strcmp(optarg, "auto") == 0) {
				o.refresh = -1.0;
			} else if (parse_double(optarg, 0, 1000, &o.refresh) != 0) {
				fprintf(stderr, "androix-bridge: bad --refresh '%s' (auto or 0..1000)\n", optarg);
				return 2;
			}
			break;
		case OPT_PRESENT:
			if (strcmp(optarg, "auto") == 0) o.present = PRESENT_AUTO;
			else if (strcmp(optarg, "shm-fd") == 0) o.present = PRESENT_SHM_FD;
			else if (strcmp(optarg, "put-image") == 0) o.present = PRESENT_PUT_IMAGE;
			else {
				fprintf(stderr, "androix-bridge: bad --present '%s' (auto|shm-fd|put-image)\n", optarg);
				return 2;
			}
			break;
		case OPT_FULL_FRAME: o.full_frame = true; break;
		case OPT_STATS_FILE: o.stats_file = optarg; break;
		case OPT_STATS_INTERVAL:
			if (parse_double(optarg, 0, 3600, &d) != 0) {
				fprintf(stderr, "androix-bridge: bad --stats-interval '%s'\n", optarg);
				return 2;
			}
			o.stats_interval = (int)d;
			break;
		case OPT_RUN_FOR:
			if (parse_double(optarg, 1, 86400, &d) != 0) {
				fprintf(stderr, "androix-bridge: bad --run-for '%s'\n", optarg);
				return 2;
			}
			o.run_for = (int)d;
			break;
		case OPT_WIRE: o.wire_log = true; break;
		case OPT_PROBE: o.probe = true; break;
		case OPT_MODE:
			if (win_mode_parse(optarg, &o.mode) != 0) {
				fprintf(stderr, "androix-bridge: bad --mode '%s' (desktop|multi)\n", optarg);
				return 2;
			}
			break;
		case OPT_ICON_DIR: o.icon_dir = optarg; break;
		case OPT_KEYBOARD: case OPT_POINTER: case OPT_RIGHT: case OPT_PASTE: case OPT_CLIPBOARD:
		case OPT_HOTKEY: case OPT_GAME_JOY: case OPT_GAME_KEY:
		case OPT_GAME_LOOK: case OPT_GAME_SENS: case OPT_GAME_SPEED: case OPT_GAME_MOUSE: case OPT_GAME_MOVE: {
			static const char *const key[] = { "keyboard", "pointer", "right-click", "paste", "clipboard", "hotkey",
			                                   "game-joystick", "game-key", "game-look",
			                                   "game-sensitivity", "game-pointer-speed", "game-mouse", "game-move" };
			char err[128];

			if (input_cfg_set(&o.input, key[c - OPT_KEYBOARD], optarg, err, sizeof(err)) != 0) {
				fprintf(stderr, "androix-bridge: %s\n", err);
				return 2;
			}
			break;
		}
		case OPT_GPU_NODE: o.gpu_node = optarg; break;
		case OPT_NO_DMABUF: o.no_dmabuf = true; break;
		case OPT_PROBE_GPU: o.probe_gpu = true; break;
		case 'v': g_log_level = LOG_DEBUG_; break;
		case OPT_VERSION:
			printf("androix-bridge %s\n", ANDROIX_BRIDGE_VERSION);
			return 0;
		case 'h':
		case OPT_HELP:
			usage(stdout);
			return 0;
		default:
			usage(stderr);
			return 2;
		}
	}
	if (optind < argc) {
		fprintf(stderr, "androix-bridge: unexpected argument '%s'\n", argv[optind]);
		usage(stderr);
		return 2;
	}

	if (o.probe_gpu) {
		char why[160] = "";
		struct dmabuf_dev *dev = dmabuf_dev_open(o.gpu_node, why, sizeof(why));
		bool ok = dev && dmabuf_dev_selftest(dev, why, sizeof(why));
		const char *p;

		printf("{\"dmabuf\": %s, \"node\": \"%s\", \"reason\": \"", ok ? "true" : "false",
		       dev ? dmabuf_dev_node(dev) : "");
		for (p = ok ? "" : why; *p; p++)
			if (*p != '"' && *p != '\\' && (unsigned char)*p >= ' ')
				putchar(*p);
		printf("\"}\n");
		dmabuf_dev_close(dev);
		return 0;
	}

	if (o.probe) {
		struct x11 x;

		if (x11_open(&x, &o) != 0) {
			x11_close(&x);
			return 1;
		}
		x11_print_probe(&x);
		x11_close(&x);
		return 0;
	}

	b = bridge_create(&o);
	if (!b)
		return 1;
	notify_ready("serving Android");
	rc = bridge_run(b);
	bridge_destroy(b);
	return rc;
}
