"""Tests for the LLM backend log settings reader.

All tests use a fake settings object exposing ``get_namespace``; no global YAML
files are patched or read.
"""

from typing import Any, Optional

from wichy.llm_backend_log_config import (
    LogRun,
    create_log_run,
    load_log_settings,
)
from wichy.llm_backend_log_writer import (
    DEFAULT_BACKUP_COUNT,
    DEFAULT_COMPRESS_ROTATED,
    DEFAULT_MAX_FILE_BYTES,
    DEFAULT_QUEUE_SIZE,
    LOG_FILENAME,
    WriterSettings,
)
from wichy.llm_backend_logging import DEFAULT_MAX_BODY_BYTES, LogCaptureSettings


class _Namespace:
    def __init__(self, data: Any) -> None:
        self._data = data

    @property
    def data(self) -> Any:
        return self._data


class _FakeSettings:
    """Minimal stand-in for the project settings singleton."""

    def __init__(self, namespaces: Optional[dict[str, Any]] = None) -> None:
        self._namespaces = namespaces or {}

    def get_namespace(self, name: str) -> _Namespace:
        if name not in self._namespaces:
            raise AttributeError(name)
        return _Namespace(self._namespaces[name])


def _with_log(log: Any) -> _FakeSettings:
    return _FakeSettings({"llm_backend": {"log": log}})


class TestMissingSettings:
    def test_none_settings_returns_disabled_defaults(self) -> None:
        capture, writer = load_log_settings(None)
        assert capture == LogCaptureSettings()
        assert capture.enabled is False
        assert writer == WriterSettings()

    def test_missing_namespace_returns_defaults(self) -> None:
        capture, writer = load_log_settings(_FakeSettings())
        assert capture == LogCaptureSettings()
        assert writer == WriterSettings()

    def test_missing_log_key_returns_defaults(self) -> None:
        capture, writer = load_log_settings(_FakeSettings({"llm_backend": {}}))
        assert capture == LogCaptureSettings()
        assert writer == WriterSettings()

    def test_non_mapping_log_returns_defaults(self) -> None:
        capture, writer = load_log_settings(_with_log(["not", "a", "map"]))
        assert capture == LogCaptureSettings()
        assert writer == WriterSettings()

    def test_get_namespace_raising_is_swallowed(self) -> None:
        class _Raising:
            def get_namespace(self, name: str) -> Any:
                raise RuntimeError("boom")

        capture, writer = load_log_settings(_Raising())
        assert capture == LogCaptureSettings()
        assert writer == WriterSettings()


class TestNestedMapping:
    def test_full_mapping_parsed(self) -> None:
        settings_obj = _with_log(
            {
                "request": True,
                "response": True,
                "max_body_bytes": 2048,
                "max_file_bytes": 4096,
                "backup_count": 2,
                "compress_rotated": False,
                "max_queue_size": 64,
            }
        )
        capture, writer = load_log_settings(settings_obj)
        assert capture == LogCaptureSettings(
            request=True, response=True, max_body_bytes=2048
        )
        assert writer == WriterSettings(
            directory=None,
            filename=LOG_FILENAME,
            max_queue_size=64,
            max_file_bytes=4096,
            backup_count=2,
            compress_rotated=False,
        )

    def test_defaults_for_unspecified_fields(self) -> None:
        capture, writer = load_log_settings(_with_log({"request": True}))
        assert capture.request is True
        assert capture.response is False
        assert capture.max_body_bytes == DEFAULT_MAX_BODY_BYTES
        assert writer == WriterSettings()

    def test_directory_and_filename_not_read_from_yaml(self) -> None:
        settings_obj = _with_log(
            {"request": True, "directory": "/tmp/elsewhere", "filename": "x.jsonl"}
        )
        _, writer = load_log_settings(settings_obj)
        assert writer.directory is None
        assert writer.filename == LOG_FILENAME


class TestIndependentSwitches:
    def test_request_only(self) -> None:
        capture, _ = load_log_settings(_with_log({"request": True}))
        assert capture.request is True
        assert capture.response is False

    def test_response_only(self) -> None:
        capture, _ = load_log_settings(_with_log({"response": True}))
        assert capture.request is False
        assert capture.response is True


class TestInvalidValuesFallback:
    def test_bool_as_int_rejected_for_max_body_bytes(self) -> None:
        # ``True`` is an int subclass and must not be accepted as a byte count.
        capture, _ = load_log_settings(_with_log({"max_body_bytes": True}))
        assert capture.max_body_bytes == DEFAULT_MAX_BODY_BYTES

    def test_negative_max_body_bytes_falls_back(self) -> None:
        capture, _ = load_log_settings(_with_log({"max_body_bytes": -5}))
        assert capture.max_body_bytes == DEFAULT_MAX_BODY_BYTES

    def test_non_numeric_string_falls_back(self) -> None:
        capture, _ = load_log_settings(_with_log({"max_body_bytes": "not-a-number"}))
        assert capture.max_body_bytes == DEFAULT_MAX_BODY_BYTES

    def test_malformed_writer_values_fall_back(self) -> None:
        settings_obj = _with_log(
            {
                "max_queue_size": 0,
                "max_file_bytes": -1,
                "backup_count": -3,
                "compress_rotated": "definitely",
            }
        )
        _, writer = load_log_settings(settings_obj)
        assert writer.max_queue_size == DEFAULT_QUEUE_SIZE
        assert writer.max_file_bytes == DEFAULT_MAX_FILE_BYTES
        assert writer.backup_count == DEFAULT_BACKUP_COUNT
        assert writer.compress_rotated is DEFAULT_COMPRESS_ROTATED

    def test_bool_as_int_rejected_for_writer_ints(self) -> None:
        settings_obj = _with_log(
            {
                "max_queue_size": True,
                "max_file_bytes": False,
                "backup_count": True,
            }
        )
        _, writer = load_log_settings(settings_obj)
        assert writer.max_queue_size == DEFAULT_QUEUE_SIZE
        assert writer.max_file_bytes == DEFAULT_MAX_FILE_BYTES
        assert writer.backup_count == DEFAULT_BACKUP_COUNT

    def test_boolean_strings_coerced(self) -> None:
        capture, writer = load_log_settings(
            _with_log({"request": "true", "response": "OFF", "compress_rotated": "no"})
        )
        assert capture.request is True
        assert capture.response is False
        assert writer.compress_rotated is False

    def test_integer_strings_coerced(self) -> None:
        capture, writer = load_log_settings(
            _with_log({"max_body_bytes": "1024", "backup_count": "7"})
        )
        assert capture.max_body_bytes == 1024
        assert writer.backup_count == 7


class TestCreateLogRun:
    def test_disabled_returns_none(self) -> None:
        assert create_log_run(_FakeSettings()) is None
        assert create_log_run(_with_log({})) is None
        assert create_log_run(_with_log({"request": False, "response": False})) is None

    def test_enabled_returns_run_with_call_id_and_settings(self) -> None:
        settings_obj = _with_log({"response": True, "max_body_bytes": 512})
        run = create_log_run(settings_obj)
        assert isinstance(run, LogRun)
        assert run.call_id
        assert len(run.call_id) == 32
        assert run.capture == LogCaptureSettings(
            request=False, response=True, max_body_bytes=512
        )
        assert run.writer == WriterSettings()

    def test_call_ids_are_unique(self) -> None:
        settings_obj = _with_log({"request": True})
        first = create_log_run(settings_obj)
        second = create_log_run(settings_obj)
        assert first is not None and second is not None
        assert first.call_id != second.call_id

    def test_none_settings_disabled(self) -> None:
        assert create_log_run(None) is None


class TestIntegerBooleans:
    def test_int_one_zero_for_bool_switches(self) -> None:
        capture, writer = load_log_settings(
            _with_log({"request": 1, "response": 0, "compress_rotated": 1})
        )
        assert capture.request is True
        assert capture.response is False
        assert writer.compress_rotated is True


class TestUpperBounds:
    def test_max_body_bytes_over_limit_falls_back(self) -> None:
        capture, _ = load_log_settings(
            _with_log({"max_body_bytes": 16 * 1024 * 1024 + 1})
        )
        assert capture.max_body_bytes == DEFAULT_MAX_BODY_BYTES

    def test_writer_values_over_limit_fall_back(self) -> None:
        _, writer = load_log_settings(
            _with_log(
                {
                    "max_queue_size": 100_001,
                    "max_file_bytes": 1024 * 1024 * 1024 + 1,
                    "backup_count": 101,
                }
            )
        )
        assert writer.max_queue_size == DEFAULT_QUEUE_SIZE
        assert writer.max_file_bytes == DEFAULT_MAX_FILE_BYTES
        assert writer.backup_count == DEFAULT_BACKUP_COUNT

    def test_at_limit_accepted(self) -> None:
        capture, writer = load_log_settings(
            _with_log(
                {
                    "max_body_bytes": 16 * 1024 * 1024,
                    "max_queue_size": 100_000,
                    "max_file_bytes": 1024 * 1024 * 1024,
                    "backup_count": 100,
                }
            )
        )
        assert capture.max_body_bytes == 16 * 1024 * 1024
        assert writer.max_queue_size == 100_000
        assert writer.max_file_bytes == 1024 * 1024 * 1024
        assert writer.backup_count == 100

    def test_zero_negative_and_overlimit_fall_back(self) -> None:
        # 0 is a valid lower bound for max_body_bytes (capture no body).
        capture, _ = load_log_settings(_with_log({"max_body_bytes": 0}))
        assert capture.max_body_bytes == 0
        for value in (-1, -100):
            capture, _ = load_log_settings(_with_log({"max_body_bytes": value}))
            assert capture.max_body_bytes == DEFAULT_MAX_BODY_BYTES
        _, writer = load_log_settings(_with_log({"max_queue_size": 0}))
        assert writer.max_queue_size == DEFAULT_QUEUE_SIZE
        _, writer = load_log_settings(_with_log({"max_queue_size": -5}))
        assert writer.max_queue_size == DEFAULT_QUEUE_SIZE
        _, writer = load_log_settings(_with_log({"max_file_bytes": 0}))
        assert writer.max_file_bytes == DEFAULT_MAX_FILE_BYTES
        _, writer = load_log_settings(_with_log({"backup_count": -1}))
        assert writer.backup_count == DEFAULT_BACKUP_COUNT


class TestIndependentSections:
    def test_invalid_capture_does_not_reset_writer(self) -> None:
        capture, writer = load_log_settings(
            _with_log(
                {
                    "max_body_bytes": "bad",
                    "max_queue_size": 32,
                    "max_file_bytes": 2048,
                    "backup_count": 2,
                }
            )
        )
        assert capture.max_body_bytes == DEFAULT_MAX_BODY_BYTES
        assert writer.max_queue_size == 32
        assert writer.max_file_bytes == 2048
        assert writer.backup_count == 2

    def test_invalid_writer_does_not_reset_capture(self) -> None:
        capture, writer = load_log_settings(
            _with_log(
                {
                    "request": True,
                    "max_body_bytes": 1024,
                    "max_queue_size": "bad",
                    "backup_count": "nope",
                }
            )
        )
        assert capture.request is True
        assert capture.max_body_bytes == 1024
        assert writer.max_queue_size == DEFAULT_QUEUE_SIZE
        assert writer.backup_count == DEFAULT_BACKUP_COUNT


class TestDataNotMapping:
    def test_magicmock_settings_leaves_logging_disabled(self) -> None:
        from unittest.mock import MagicMock

        mock = MagicMock()
        # .data on a MagicMock is itself a MagicMock, not a Mapping.
        capture, writer = load_log_settings(mock)
        assert capture == LogCaptureSettings()
        assert writer == WriterSettings()
        assert create_log_run(mock) is None

    def test_fake_namespace_with_real_dict_enables(self) -> None:
        class _SimpleNamespace:
            def __init__(self) -> None:
                self.data = {"log": {"request": True}}

        class _SimpleSettings:
            def get_namespace(self, name: str) -> _SimpleNamespace:
                return _SimpleNamespace()

        capture, _ = load_log_settings(_SimpleSettings())
        assert capture.request is True
        run = create_log_run(_SimpleSettings())
        assert run is not None
