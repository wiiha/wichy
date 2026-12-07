"""Typed Code Mode settings and the internal limits a script cannot override.

Only ``enabled``, ``timeout_seconds``, ``max_output_chars`` and
``max_concurrent_calls`` come from settings. The remaining limits bound one
script's bridge traffic and memory, so they are constants, not configuration.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from wichy.config import settings

CODEMODE_TIMEOUT_FLOOR = 1.0
CODEMODE_TIMEOUT_CEILING = 600.0
DEFAULT_CODEMODE_TIMEOUT_SECONDS = 120.0
DEFAULT_CODEMODE_MAX_OUTPUT_CHARS = 200000
CODEMODE_MAX_TOOL_CALLS = 1000
CODEMODE_MAX_BRIDGE_BYTES = 10 * 1024 * 1024
CODEMODE_CHILD_MEMORY_BYTES = 512 * 1024 * 1024
DEFAULT_CODEMODE_MAX_CONCURRENT_CALLS = 4
CODEMODE_MIN_CONCURRENT_CALLS = 1
CODEMODE_MAX_CONCURRENT_CALLS = 16


@dataclass(frozen=True)
class CodemodeConfig:
    enabled: bool
    timeout_seconds: float
    max_output_chars: int
    max_concurrent_calls: int = DEFAULT_CODEMODE_MAX_CONCURRENT_CALLS


def clamp_timeout(value: Any, default: float) -> float:
    """Clamp a per-call timeout to [FLOOR, CEILING]; non-finite gives default."""
    try:
        t = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(t):
        return default
    return max(CODEMODE_TIMEOUT_FLOOR, min(CODEMODE_TIMEOUT_CEILING, t))


def _config_timeout(value: Any) -> float:
    try:
        t = float(value)
    except (TypeError, ValueError):
        return DEFAULT_CODEMODE_TIMEOUT_SECONDS
    if not math.isfinite(t) or t <= 0:
        return DEFAULT_CODEMODE_TIMEOUT_SECONDS
    return max(CODEMODE_TIMEOUT_FLOOR, min(CODEMODE_TIMEOUT_CEILING, t))


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() not in ("false", "0", "no", "off", "")
    return bool(value)


def _as_positive_int(value: Any, default: int) -> int:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(number) or number <= 0:
        return default
    return int(number)


def _config_concurrency(value: Any) -> int:
    """Clamp a concurrency setting; invalid or non-finite values use 4."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return DEFAULT_CODEMODE_MAX_CONCURRENT_CALLS
    if not math.isfinite(number):
        return DEFAULT_CODEMODE_MAX_CONCURRENT_CALLS
    calls = int(number)
    return max(CODEMODE_MIN_CONCURRENT_CALLS, min(CODEMODE_MAX_CONCURRENT_CALLS, calls))


def load(settings_obj: Any = None) -> CodemodeConfig:
    """Return codemode settings with defaults and validation applied."""
    if settings_obj is None:
        settings_obj = settings
    try:
        namespace = settings_obj.get_namespace("codemode")
    except AttributeError:
        data: dict[str, Any] = {}
    else:
        data = namespace.data
    return CodemodeConfig(
        enabled=_as_bool(data.get("enabled"), False),
        timeout_seconds=_config_timeout(data.get("timeout_seconds")),
        max_output_chars=_as_positive_int(
            data.get("max_output_chars"), DEFAULT_CODEMODE_MAX_OUTPUT_CHARS
        ),
        max_concurrent_calls=_config_concurrency(data.get("max_concurrent_calls")),
    )
