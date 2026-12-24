/* SPDX-License-Identifier: GPL-3.0-or-later
 *
 * Counters behind `androix display status` and the FPS / CPU numbers in the Phase 4 report.
 * What is measured here: how many frames Android committed, how many reached the X window, and
 * what that cost the *bridge process*. It does not measure the X server's or the GPU's load.
 */
#define _POSIX_C_SOURCE 200809L
#include "bridge.h"
#include "input.h"

#include <stdio.h>
#include <string.h>
#include <sys/resource.h>
#include <unistd.h>

void stats_init(struct stats *s)
{
	memset(s, 0, sizeof(*s));
	s->start_ns = s->win_ns = now_ns();
	s->win_cpu_s = process_cpu_seconds();
}

double process_cpu_seconds(void)
{
	struct rusage ru;

	if (getrusage(RUSAGE_SELF, &ru) != 0)
		return 0.0;
	return (double)ru.ru_utime.tv_sec + (double)ru.ru_utime.tv_usec / 1e6 +
	       (double)ru.ru_stime.tv_sec + (double)ru.ru_stime.tv_usec / 1e6;
}

void stats_note_bind(struct stats *s, const char *iface, uint32_t version)
{
	int i;

	for (i = 0; i < s->nbinds; i++) {
		if (strcmp(s->binds[i].name, iface) == 0) {
			s->binds[i].count++;
			if (version > s->binds[i].version)
				s->binds[i].version = version;
			return;
		}
	}
	if (s->nbinds >= STATS_MAX_BINDS)
		return;
	snprintf(s->binds[s->nbinds].name, sizeof(s->binds[0].name), "%s", iface);
	s->binds[s->nbinds].version = version;
	s->binds[s->nbinds].count = 1;
	s->nbinds++;
}

/* Called about once a second: derives FPS and CPU% of the last interval. */
void stats_tick(struct stats *s)
{
	uint64_t now = now_ns();
	double dt = (double)(now - s->win_ns) / 1e9;
	double cpu = process_cpu_seconds();

	if (dt <= 0.0)
		return;
	s->fps = (double)(s->presents - s->win_presents) / dt;
	s->commit_fps = (double)(s->commits - s->win_commits) / dt;
	s->cpu_percent = (cpu - s->win_cpu_s) / dt * 100.0;
	s->win_ns = now;
	s->win_presents = s->presents;
	s->win_commits = s->commits;
	s->win_cpu_s = cpu;
}

static double ms(uint64_t ns)
{
	return (double)ns / 1e6;
}

static void write_windows(FILE *f, const struct x11 *x)
{
	const struct xwin *w;
	char title[6 * WIN_TITLE_MAX + 1], app[6 * WIN_ID_MAX + 1], klass[6 * WIN_ID_MAX + 1], pkg[6 * WIN_PKG_MAX + 1];
	int n = 0;

	fprintf(f, "  \"windows\": [");
	for (w = x->windows; w; w = w->next, n++) {
		winmap_json_escape(w->title, title, sizeof(title));
		winmap_json_escape(w->ident.app_id, app, sizeof(app));
		winmap_json_escape(w->legacy_class ? "androix" : w->ident.klass, klass, sizeof(klass));
		winmap_json_escape(w->ident.pkg, pkg, sizeof(pkg));
		fprintf(f, "%s\n    {\"id\": \"0x%x\", \"title\": \"%s\", \"app_id\": \"%s\", \"wm_class\": \"%s\", "
		           "\"package\": \"%s\", \"width\": %d, \"height\": %d, \"x\": %d, \"y\": %d, "
		           "\"mapped\": %s, \"minimized\": %s, \"maximized\": %s, \"fullscreen\": %s, "
		           "\"focused\": %s, \"stack\": %d, \"icon\": %s}",
		        n ? "," : "", (unsigned)w->win, title, app, klass, pkg, w->width, w->height, w->pos_x, w->pos_y,
		        w->mapped ? "true" : "false", w->minimized ? "true" : "false", w->maximized ? "true" : "false",
		        w->fullscreen ? "true" : "false", w->focused ? "true" : "false", w->stack,
		        w->has_icon ? "true" : "false");
	}
	fprintf(f, "%s],\n", n ? "\n  " : "");
}

int stats_write_json(const struct stats *s, const struct x11 *x, const struct options *o, const char *path)
{
	char tmp[4096];
	FILE *f;
	double up = (double)(now_ns() - s->start_ns) / 1e9;
	double avg_fps = up > 0 ? (double)s->presents / up : 0.0;
	int i;

	if (!path)
		return 0;
	snprintf(tmp, sizeof(tmp), "%s.tmp", path);
	f = fopen(tmp, "w");
	if (!f)
		return -1;
	fprintf(f, "{\n");
	fprintf(f, "  \"version\": \"%s\",\n", ANDROIX_BRIDGE_VERSION);
	fprintf(f, "  \"pid\": %d,\n", (int)getpid());
	fprintf(f, "  \"uptime_s\": %.1f,\n", up);
	fprintf(f, "  \"present_mode\": \"%s\",\n", present_mode_name(x->mode));
	fprintf(f, "  \"requested_present_mode\": \"%s\",\n", present_mode_name(o->present));
	fprintf(f, "  \"fps\": %.2f,\n  \"fps_avg\": %.2f,\n  \"commit_fps\": %.2f,\n", s->fps, avg_fps, s->commit_fps);
	fprintf(f, "  \"commits\": %llu,\n  \"presents\": %llu,\n  \"dropped\": %llu,\n  \"stalls\": %llu,\n",
	        (unsigned long long)s->commits, (unsigned long long)s->presents,
	        (unsigned long long)s->dropped, (unsigned long long)s->stalls);
	fprintf(f, "  \"frame_callbacks\": %llu,\n  \"bytes_presented\": %llu,\n",
	        (unsigned long long)s->frame_callbacks, (unsigned long long)s->bytes_presented);
	fprintf(f, "  \"present_ms_avg\": %.3f,\n  \"present_ms_max\": %.3f,\n",
	        s->presents ? ms(s->present_ns_total) / (double)s->presents : 0.0, ms(s->present_ns_max));
	fprintf(f, "  \"xserver_roundtrip_ms_avg\": %.3f,\n  \"xserver_roundtrip_ms_max\": %.3f,\n",
	        s->fence_count ? ms(s->fence_ns_total) / (double)s->fence_count : 0.0, ms(s->fence_ns_max));
	fprintf(f, "  \"bridge_cpu_percent\": %.2f,\n  \"bridge_cpu_seconds\": %.3f,\n",
	        s->cpu_percent, process_cpu_seconds());
	{
		const struct xwin *w0 = x->windows;   /* the desktop window, or the oldest one in multi-window mode */

		fprintf(f, "  \"mode\": \"%s\",\n", win_mode_name(o->mode));
		fprintf(f, "  \"window\": {\"width\": %d, \"height\": %d, \"mapped\": %s, \"fullscreen\": %s, "
		           "\"maximized\": %s, \"focused\": %s},\n",
		        w0 ? w0->width : 0, w0 ? w0->height : 0, w0 && w0->mapped ? "true" : "false",
		        w0 && w0->fullscreen ? "true" : "false", w0 && w0->maximized ? "true" : "false",
		        w0 && w0->focused ? "true" : "false");
	}
	write_windows(f, x);
	if (s->input) {
		fprintf(f, "  \"input\": ");
		input_write_json(s->input, f);
		fprintf(f, ",\n");
	}
	fprintf(f, "  \"dpi\": %.1f,\n  \"dpi_source\": \"%s\",\n  \"output_scale\": %d,\n  \"refresh_hz\": %.2f,\n",
	        x->dpi, x->dpi_source ? x->dpi_source : "?", o->scale, o->refresh > 0 ? o->refresh : 0.0);
	fprintf(f, "  \"clients\": %u,\n  \"toplevels\": %d,\n", s->clients, s->toplevels);
	fprintf(f, "  \"gpu\": {\"dmabuf\": %s, \"node\": \"%s\", \"dmabuf_frames\": %llu, \"shm_frames\": %llu, "
	           "\"import_failed\": %llu, \"read_ms_avg\": %.3f},\n",
	        s->gpu_node ? "true" : "false", s->gpu_node ? s->gpu_node : "",
	        (unsigned long long)s->dmabuf_frames, (unsigned long long)s->shm_frames,
	        (unsigned long long)s->dmabuf_failed,
	        s->dmabuf_reads ? ms(s->dmabuf_read_ns_total) / (double)s->dmabuf_reads : 0.0);
	fprintf(f, "  \"bound_globals\": {");
	for (i = 0; i < s->nbinds; i++)
		fprintf(f, "%s\"%s\": {\"version\": %u, \"binds\": %u}", i ? ", " : "", s->binds[i].name,
		        s->binds[i].version, s->binds[i].count);
	fprintf(f, "}\n}\n");
	if (fclose(f) != 0)
		return -1;
	return rename(tmp, path);
}

void stats_log_line(const struct stats *s, const struct x11 *x)
{
	LOGI("%.1f fps presented (%.1f committed), %llu dropped, bridge CPU %.1f%%, X round trip %.2f ms, "
	     "%d window(s), mode %s",
	     s->fps, s->commit_fps, (unsigned long long)s->dropped, s->cpu_percent,
	     s->fence_count ? ms(s->fence_ns_total) / (double)s->fence_count : 0.0, x->nwindows,
	     present_mode_name(x->mode));
}
