#!/usr/bin/env python3
# Copyright 2021 Oliver Smith
# SPDX-License-Identifier: GPL-3.0-or-later
# PYTHON_ARGCOMPLETE_OK
import os
import sys

# AndroiX: the .deb bundles gbinder here; a system python3-gbinder, if present, is used first.
_pylibs = os.path.join(os.path.dirname(os.path.realpath(__file__)), "pylibs")
if os.path.isdir(_pylibs):
    sys.path.append(_pylibs)

import tools  # noqa: E402

if __name__ == "__main__":
    os.umask(0o0022)
    sys.exit(tools.main())
