# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Small, centralized redaction helpers for logs and error surfaces."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

_SENSITIVE_KEY_PARTS = (
    "password",
    "token",
    "secret",
    "session",
    "cookie",
    "authorization",
    "apikey",
)
_KEY_VALUE_PATTERN = re.compile(
    r"(?i)(\b(?:password|token|secret|api[_-]?key|session(?:[_-]?id)?|cookie|authorization)\b\s*[=:]\s*)([^\s&;,]+)"
)


def redact_structure(value: Any) -> Any:
    """Copy a structured value while removing credential-like values."""

    if isinstance(value, Mapping):
        return {
            str(key): "[REDACTED]" if _is_sensitive_key(str(key)) else redact_structure(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_structure(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_structure(item) for item in value)
    return value


def redact_log_text(value: object) -> str:
    """Redact common key=value credential fragments before emitting text."""

    return _KEY_VALUE_PATTERN.sub(r"\1[REDACTED]", str(value))


def _is_sensitive_key(key: str) -> bool:
    normalized = key.lower().replace("-", "").replace("_", "")
    return any(part in normalized for part in _SENSITIVE_KEY_PARTS)
