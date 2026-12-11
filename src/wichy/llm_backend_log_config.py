"""Settings reader for opt-in LLM backend logging.

This module is the only settings reader for the logging stack: the lower-level
:mod:`wichy.llm_backend_logging` and :mod:`wichy.llm_backend_log_writer` modules
never import it. It turns the ``llm_backend.log`` YAML namespace into immutable
:class:`LogCaptureSettings` / :class:`WriterSettings` value objects.

Everything here is best-effort: loading settings must never raise. Invalid or
missing values fall back to safe defaults (logging disabled).
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Tuple

from wichy.llm_backend_log_writer import WriterSettings
from wichy.llm_backend_logging import LogCaptureSettings

logger = logging.getLogger(__name__)

_NAMESPACE = "llm_backend"
_LOG_KEY = "log"

_TRUE_STRINGS = {"true", "yes", "on", "1"}
_FALSE_STRINGS = {"false", "no", "off", "0"}

# Sane upper bounds. Values above these fall back to the defaults so a typo or
# hostile config cannot exhaust memory or disk.
MAX_BODY_BYTES_LIMIT = 16 * 1024 * 1024
MAX_QUEUE_SIZE_LIMIT = 100_000
MAX_FILE_BYTES_LIMIT = 1024 * 1024 * 1024
MAX_BACKUP_COUNT_LIMIT = 100


@dataclass(frozen=True)
class LogRun:
    """A single logging-enabled run: identity plus resolved settings."""

    call_id: str
    capture: LogCaptureSettings
    writer: WriterSettings


def _coerce_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        # YAML ``1`` / ``0`` (and any other int) map to True/False. Note this is
        # only used for boolean switches; integer size fields use
        # :func:`_coerce_int`, which explicitly rejects bools.
        return value != 0
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in _TRUE_STRINGS:
            return True
        if normalized in _FALSE_STRINGS:
            return False
    return default


def _coerce_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return default
    return default


def _load_log_mapping(settings_obj: Any) -> Mapping[str, Any]:
    """Return the ``llm_backend.log`` mapping, or an empty mapping."""

    try:
        if settings_obj is None:
            from wichy.config import settings as project_settings

            settings_obj = project_settings
        namespace = settings_obj.get_namespace(_NAMESPACE)
    except Exception:
        return {}
    try:
        data = namespace.data
    except Exception:
        return {}
    if not isinstance(data, Mapping):
        return {}
    log_mapping = data.get(_LOG_KEY)
    if not isinstance(log_mapping, Mapping):
        return {}
    return log_mapping


def load_log_settings(
    settings_obj: Any = None,
) -> Tuple[LogCaptureSettings, WriterSettings]:
    """Load capture and writer settings, never raising.

    Missing namespace, missing ``log`` section, wrong types, and out-of-range
    values all fall back to defaults. ``WriterSettings.directory`` is always left
    as ``None`` and the filename keeps its default; neither is read from YAML.
    """

    try:
        log_mapping = _load_log_mapping(settings_obj)
    except Exception:
        return LogCaptureSettings(), WriterSettings()

    capture_defaults = LogCaptureSettings()
    writer_defaults = WriterSettings()

    try:
        request = _coerce_bool(log_mapping.get("request"), capture_defaults.request)
        response = _coerce_bool(log_mapping.get("response"), capture_defaults.response)
        max_body_bytes = _coerce_int(
            log_mapping.get("max_body_bytes"), capture_defaults.max_body_bytes
        )
        if max_body_bytes < 0 or max_body_bytes > MAX_BODY_BYTES_LIMIT:
            max_body_bytes = capture_defaults.max_body_bytes
    except Exception:
        request = capture_defaults.request
        response = capture_defaults.response
        max_body_bytes = capture_defaults.max_body_bytes

    try:
        max_queue_size = _coerce_int(
            log_mapping.get("max_queue_size"), writer_defaults.max_queue_size
        )
        if max_queue_size < 1 or max_queue_size > MAX_QUEUE_SIZE_LIMIT:
            max_queue_size = writer_defaults.max_queue_size

        max_file_bytes = _coerce_int(
            log_mapping.get("max_file_bytes"), writer_defaults.max_file_bytes
        )
        if max_file_bytes < 1 or max_file_bytes > MAX_FILE_BYTES_LIMIT:
            max_file_bytes = writer_defaults.max_file_bytes

        backup_count = _coerce_int(
            log_mapping.get("backup_count"), writer_defaults.backup_count
        )
        if backup_count < 0 or backup_count > MAX_BACKUP_COUNT_LIMIT:
            backup_count = writer_defaults.backup_count

        compress_rotated = _coerce_bool(
            log_mapping.get("compress_rotated"), writer_defaults.compress_rotated
        )
    except Exception:
        max_queue_size = writer_defaults.max_queue_size
        max_file_bytes = writer_defaults.max_file_bytes
        backup_count = writer_defaults.backup_count
        compress_rotated = writer_defaults.compress_rotated

    capture = LogCaptureSettings(
        request=request,
        response=response,
        max_body_bytes=max_body_bytes,
    )
    writer = WriterSettings(
        directory=None,
        max_queue_size=max_queue_size,
        max_file_bytes=max_file_bytes,
        backup_count=backup_count,
        compress_rotated=compress_rotated,
    )
    return capture, writer


def create_log_run(settings_obj: Any = None) -> Optional[LogRun]:
    """Return a :class:`LogRun` when logging is enabled, else ``None``.

    Never raises.
    """

    try:
        capture, writer = load_log_settings(settings_obj)
        if not capture.enabled:
            return None
        return LogRun(call_id=uuid.uuid4().hex, capture=capture, writer=writer)
    except Exception:
        logger.debug("Failed to create LLM backend log run", exc_info=True)
        return None
