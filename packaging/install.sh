#!/bin/sh
# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

# Install CodeCoverageAgent from this package with a Python 3.11 or newer.
# Set PYTHON to choose the interpreter; options are passed to install.py
# (run with --help to list them).
set -eu
here=$(cd "$(dirname "$0")" && pwd)
check='import sys; sys.exit(sys.version_info < (3, 11))'
if [ -n "${PYTHON:-}" ]; then
  exec "$PYTHON" "$here/install.py" "$@"
fi
for candidate in python3.14 python3.13 python3.12 python3.11 python3 python; do
  if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c "$check" 2>/dev/null; then
    exec "$candidate" "$here/install.py" "$@"
  fi
done
echo "CodeCoverageAgent needs Python 3.11 or newer; install it or set PYTHON to its path." >&2
exit 1
