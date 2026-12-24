/* SPDX-License-Identifier: GPL-3.0-or-later
 * AndroiX (Phase 4): text/uri-list -> local paths. Pure code, no X11. */
#ifndef ANDROIX_DROPURI_H
#define ANDROIX_DROPURI_H

#include <stddef.h>

#define DROP_MAX_FILES 32

/* Fills `paths` (each malloc'ed) with the absolute paths of the file:// entries of a text/uri-list.
 * Entries for other hosts or schemes, and ones with a bad escape or %00, are skipped.
 * `hostname` (may be NULL) is accepted as "this machine". Returns how many were stored (<= max). */
size_t drop_parse_uri_list(const char *data, size_t len, const char *hostname, char **paths, size_t max);

#endif
