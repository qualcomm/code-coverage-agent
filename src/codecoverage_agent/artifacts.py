# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Integrity helpers for persisted input and output artifacts."""

from __future__ import annotations

import hashlib
from pathlib import Path


def sha256_file(path: str | Path) -> str:
    """Return the lowercase SHA-256 digest of a file's bytes."""

    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()
