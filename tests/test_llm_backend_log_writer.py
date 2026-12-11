"""Tests for the process-local LLM backend JSONL log writer.

All tests use ``tmp_path`` and deterministic ``flush()``/``close()`` calls; no
sleeps are used. ``JsonlLogWriter`` is constructed directly rather than through
the module-level default writer.
"""

import gzip
import json
import os
import stat
import threading
from pathlib import Path
from typing import Any, Mapping, Optional

import pytest

from wichy.llm_backend_log_writer import (
    DEFAULT_BACKUP_COUNT,
    DEFAULT_COMPRESS_ROTATED,
    DEFAULT_MAX_FILE_BYTES,
    DEFAULT_QUEUE_SIZE,
    LOG_FILENAME,
    JsonlLogWriter,
    WriterSettings,
    enqueue_exchange,
    reset_default_writer,
)

PAD = "aaaaaaaaaa"


def _record(index: int) -> dict[str, Any]:
    return {"i": index, "pad": PAD}


def _encoded(record: Mapping[str, Any]) -> bytes:
    line = json.dumps(dict(record), default=str, separators=(",", ":"))
    return (line + "\n").encode("utf-8")


def _read_jsonl(path: Path) -> list[Any]:
    assert path.exists(), f"expected active file {path} to exist"
    with path.open("r", encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def _read_gzip_jsonl(path: Path) -> list[Any]:
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def _rotated(directory: Path, name: str = "llm_backend.jsonl") -> list[Path]:
    return sorted(directory.glob(f"{name}.*"))


def _drain(writer: JsonlLogWriter) -> None:
    assert writer.flush(timeout=2.0) is True


class _PartialWriteHandle:
    """Wraps a real binary handle and fails the next write half-way through."""

    def __init__(self, handle: Any) -> None:
        self._handle = handle
        self.fail_next = False

    def write(self, data: bytes) -> int:
        if self.fail_next:
            self.fail_next = False
            self._handle.write(data[: max(1, len(data) // 2)])
            self._handle.flush()
            raise OSError("injected partial write failure")
        return int(self._handle.write(data))

    def flush(self) -> None:
        self._handle.flush()

    def truncate(self, size: Optional[int] = None) -> int:
        return int(self._handle.truncate(size))

    def seek(self, *args: Any) -> int:
        return int(self._handle.seek(*args))

    def fileno(self) -> int:
        return int(self._handle.fileno())

    def close(self) -> None:
        self._handle.close()


class _TellRaisesHandle:
    """Delegates every method except ``tell``, which must never be called."""

    def __init__(self, handle: Any) -> None:
        self._handle = handle

    def write(self, data: bytes) -> int:
        return int(self._handle.write(data))

    def flush(self) -> None:
        self._handle.flush()

    def truncate(self, size: Optional[int] = None) -> int:
        return int(self._handle.truncate(size))

    def seek(self, *args: Any) -> int:
        return int(self._handle.seek(*args))

    def fileno(self) -> int:
        return int(self._handle.fileno())

    def tell(self) -> int:
        raise AssertionError("tell() must not be used for rotation")

    def close(self) -> None:
        self._handle.close()


def test_defaults_for_rotation_constants() -> None:
    assert DEFAULT_MAX_FILE_BYTES == 10 * 1024 * 1024
    assert DEFAULT_BACKUP_COUNT == 5
    assert DEFAULT_COMPRESS_ROTATED is True


def test_default_active_filename() -> None:
    writer = JsonlLogWriter(Path("unused") / LOG_FILENAME)
    assert writer.active_path.name == LOG_FILENAME


# ----------------------------------------------------------------------
# Normal rotation and retention
# ----------------------------------------------------------------------
def test_compressed_rotation_creates_gzip_and_fresh_active(tmp_path: Path) -> None:
    path = tmp_path / "llm_backend.jsonl"
    writer = JsonlLogWriter(
        path, max_file_bytes=1, backup_count=3, compress_rotated=True
    )
    try:
        for index in range(4):
            assert writer.enqueue(_record(index)) is True
        _drain(writer)
    finally:
        assert writer.close(timeout=2.0) is True

    first = path.with_name("llm_backend.jsonl.1.gz")
    assert first.exists()
    assert _read_gzip_jsonl(first) == [_record(3)]
    assert path.exists()
    assert _read_jsonl(path) == []


def test_compressed_rotation_keeps_complete_records_and_exact_retention(
    tmp_path: Path,
) -> None:
    path = tmp_path / "llm_backend.jsonl"
    writer = JsonlLogWriter(
        path, max_file_bytes=1, backup_count=3, compress_rotated=True
    )
    try:
        for index in range(30):
            assert writer.enqueue(_record(index)) is True
        _drain(writer)
    finally:
        assert writer.close(timeout=2.0) is True

    rotated = _rotated(tmp_path)
    assert [item.name for item in rotated] == [
        "llm_backend.jsonl.1.gz",
        "llm_backend.jsonl.2.gz",
        "llm_backend.jsonl.3.gz",
    ]
    records: list[Any] = []
    for item in rotated:
        records.extend(_read_gzip_jsonl(item))
    records.extend(_read_jsonl(path))
    assert sorted(record["i"] for record in records) == [27, 28, 29]
    for record in records:
        assert record == _record(record["i"])


def test_uncompressed_rotation_uses_numbered_names_and_preserves_records(
    tmp_path: Path,
) -> None:
    path = tmp_path / "llm_backend.jsonl"
    writer = JsonlLogWriter(
        path, max_file_bytes=1, backup_count=3, compress_rotated=False
    )
    try:
        for index in range(5):
            assert writer.enqueue(_record(index)) is True
        _drain(writer)
    finally:
        assert writer.close(timeout=2.0) is True

    rotated = _rotated(tmp_path)
    assert [item.name for item in rotated] == [
        "llm_backend.jsonl.1",
        "llm_backend.jsonl.2",
        "llm_backend.jsonl.3",
    ]
    records: list[Any] = []
    for item in rotated:
        records.extend(_read_jsonl(item))
    records.extend(_read_jsonl(path))
    assert sorted(record["i"] for record in records) == [2, 3, 4]


def test_uncompressed_rotation_triggers_at_threshold_with_complete_records(
    tmp_path: Path,
) -> None:
    path = tmp_path / "llm_backend.jsonl"
    payload_size = len(_encoded(_record(0)))
    assert len(_encoded(_record(1))) == payload_size
    writer = JsonlLogWriter(
        path,
        max_file_bytes=2 * payload_size,
        backup_count=5,
        compress_rotated=False,
    )
    try:
        for index in range(4):
            assert writer.enqueue(_record(index)) is True
        _drain(writer)
    finally:
        assert writer.close(timeout=2.0) is True

    first = path.with_name("llm_backend.jsonl.1")
    second = path.with_name("llm_backend.jsonl.2")
    assert _read_jsonl(first) == [_record(2), _record(3)]
    assert _read_jsonl(second) == [_record(0), _record(1)]
    assert _read_jsonl(path) == []


def test_backup_count_zero_truncates_in_place(tmp_path: Path) -> None:
    path = tmp_path / "llm_backend.jsonl"
    writer = JsonlLogWriter(
        path, max_file_bytes=1, backup_count=0, compress_rotated=False
    )
    try:
        for index in range(5):
            assert writer.enqueue(_record(index)) is True
        _drain(writer)
    finally:
        assert writer.close(timeout=2.0) is True

    assert _rotated(tmp_path) == []
    assert path.exists()
    assert _read_jsonl(path) == []


# ----------------------------------------------------------------------
# Failure handling
# ----------------------------------------------------------------------
def test_compression_failure_preserves_backups_and_bounds_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "llm_backend.jsonl"
    backup = path.with_name("llm_backend.jsonl.1.gz")
    with gzip.open(backup, "wt", encoding="utf-8") as handle:
        handle.write(json.dumps(_record(99)) + "\n")

    calls = 0

    def _boom(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        raise OSError("injected compression failure")

    record0 = _record(0)
    payload_size = len(_encoded(record0))
    writer = JsonlLogWriter(
        path,
        max_file_bytes=payload_size,
        backup_count=3,
        compress_rotated=True,
    )
    original = gzip.GzipFile
    monkeypatch.setattr(gzip, "GzipFile", _boom)
    try:
        for index in range(5):
            assert writer.enqueue(_record(index)) is True
        _drain(writer)
        sizes = path.stat().st_size
        dropped = writer.dropped_count
        # Give the worker a chance to (incorrectly) retry via more records.
        for index in range(5, 8):
            assert writer.enqueue(_record(index)) is False
        _drain(writer)
        assert writer.dropped_count > dropped
        assert calls == 1
        assert path.stat().st_size == sizes
    finally:
        monkeypatch.setattr(gzip, "GzipFile", original)
        assert writer.close(timeout=2.0) is True

    assert _read_gzip_jsonl(backup) == [_record(99)]
    assert sizes <= payload_size + payload_size
    assert _read_jsonl(path) == [record0]


def test_rotation_replace_failure_disables_writes_and_bounds_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "llm_backend.jsonl"
    writer = JsonlLogWriter(
        path, max_file_bytes=1, backup_count=3, compress_rotated=False
    )
    real_replace = os.replace

    def _flaky_replace(source: Any, target: Any) -> None:
        if Path(source) == path:
            raise OSError("injected move failure")
        real_replace(source, target)

    monkeypatch.setattr(os, "replace", _flaky_replace)
    try:
        for index in range(4):
            assert writer.enqueue(_record(index)) is True
        _drain(writer)
        sizes = path.stat().st_size
        assert sizes <= len(_encoded(_record(0)))
        dropped = writer.dropped_count
        for index in range(4, 7):
            assert writer.enqueue(_record(index)) is False
        _drain(writer)
        assert writer.dropped_count > dropped
        assert path.stat().st_size == sizes
    finally:
        assert writer.close(timeout=2.0) is True

    assert _read_jsonl(path) == [_record(0)]
    assert _rotated(tmp_path) == []


def test_shift_failure_never_deletes_backup_without_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "llm_backend.jsonl"
    first_backup = path.with_name("llm_backend.jsonl.1")
    second_backup = path.with_name("llm_backend.jsonl.2")
    first_backup.write_bytes(_encoded(_record(1)))
    second_backup.write_bytes(_encoded(_record(2)))

    writer = JsonlLogWriter(
        path, max_file_bytes=1, backup_count=2, compress_rotated=False
    )
    real_replace = os.replace

    def _flaky_replace(source: Any, target: Any) -> None:
        if Path(source) == first_backup:
            raise OSError("injected shift failure")
        real_replace(source, target)

    monkeypatch.setattr(os, "replace", _flaky_replace)
    try:
        assert writer.enqueue(_record(3)) is True
        _drain(writer)
        assert writer.dropped_count == 0
        assert writer.enqueue(_record(4)) is False
        _drain(writer)
        # Only the rejected enqueue counts as dropped; the accepted record was
        # written even though the following rotation failed.
        assert writer.dropped_count == 1
    finally:
        assert writer.close(timeout=2.0) is True

    assert second_backup.exists()
    assert _read_jsonl(second_backup) == [_record(2)]
    assert first_backup.exists()
    assert _read_jsonl(first_backup) == [_record(1)]
    assert _read_jsonl(path) == [_record(3)]


def test_truncate_failure_with_zero_backups_disables_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "llm_backend.jsonl"
    writer = JsonlLogWriter(
        path, max_file_bytes=1, backup_count=0, compress_rotated=False
    )

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise OSError("injected truncate failure")

    monkeypatch.setattr(os, "truncate", _boom)
    try:
        for index in range(3):
            assert writer.enqueue(_record(index)) is True
        _drain(writer)
        sizes = path.stat().st_size
        assert writer.dropped_count == 2
        for index in range(3, 6):
            assert writer.enqueue(_record(index)) is False
        _drain(writer)
        assert writer.dropped_count == 5
        assert path.stat().st_size == sizes
    finally:
        assert writer.close(timeout=2.0) is True

    assert _read_jsonl(path) == [_record(0)]


def test_serialization_failure_increments_dropped_count(tmp_path: Path) -> None:
    path = tmp_path / "llm_backend.jsonl"
    writer = JsonlLogWriter(path, max_file_bytes=10**9)
    handle = writer._open_active_handle()
    assert handle is not None

    class _Unserializable:
        def __str__(self) -> str:
            raise ValueError("cannot stringify")

    try:
        assert writer._write_record(handle, _record(0)) is not None
        writer._write_record(handle, {"bad": _Unserializable()})
        assert writer.dropped_count == 1
    finally:
        handle.close()
        assert writer.close(timeout=2.0) is True
    assert _read_jsonl(path) == [_record(0)]


# ----------------------------------------------------------------------
# Write integrity
# ----------------------------------------------------------------------
def test_partial_write_failure_truncates_and_recovers(tmp_path: Path) -> None:
    path = tmp_path / "llm_backend.jsonl"
    writer = JsonlLogWriter(path, max_file_bytes=10**9)
    handle = writer._open_active_handle()
    assert handle is not None
    wrapper = _PartialWriteHandle(handle)
    try:
        writer._write_record(wrapper, _record(0))  # type: ignore[arg-type]
        wrapper.fail_next = True
        result = writer._write_record(wrapper, _record(1))  # type: ignore[arg-type]
        assert result is wrapper
        assert writer.dropped_count == 1
        writer._write_record(wrapper, _record(2))  # type: ignore[arg-type]
    finally:
        wrapper.close()
        assert writer.close(timeout=2.0) is True

    assert _read_jsonl(path) == [_record(0), _record(2)]
    assert writer.dropped_count == 1


def test_pre_existing_partial_trailing_line_is_repaired(tmp_path: Path) -> None:
    path = tmp_path / "llm_backend.jsonl"
    path.write_bytes(_encoded(_record(0)) + b'{"i":1,"pad":"aa')
    writer = JsonlLogWriter(path, max_file_bytes=10**9)
    try:
        assert writer.enqueue(_record(2)) is True
        _drain(writer)
    finally:
        assert writer.close(timeout=2.0) is True

    assert _read_jsonl(path) == [_record(0), _record(2)]


def test_rotation_uses_byte_counter_not_tell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "llm_backend.jsonl"
    writer = JsonlLogWriter(path, max_file_bytes=1, backup_count=3)
    handle = writer._open_active_handle()
    assert handle is not None
    wrapper = _TellRaisesHandle(handle)
    rotations: list[int] = []

    def _fake_rotate(current: Any) -> Any:
        rotations.append(1)
        return current

    monkeypatch.setattr(writer, "_rotate", _fake_rotate)
    try:
        writer._write_record(wrapper, _record(0))  # type: ignore[arg-type]
        assert rotations == [1]
        assert writer._size == len(_encoded(_record(0)))
        assert path.stat().st_size == writer._size
    finally:
        wrapper.close()
        assert writer.close(timeout=2.0) is True


def test_stale_rotating_file_restored_when_active_absent(tmp_path: Path) -> None:
    path = tmp_path / "llm_backend.jsonl"
    working = tmp_path / ".llm_backend.jsonl.rotating"
    working.write_bytes(_encoded(_record(0)))
    writer = JsonlLogWriter(path, max_file_bytes=10**9)
    handle = writer._open_active_handle()
    assert handle is not None
    try:
        handle.write(_encoded(_record(1)))
        handle.flush()
    finally:
        handle.close()
        assert writer.close(timeout=2.0) is True

    assert not working.exists()
    assert _read_jsonl(path) == [_record(0), _record(1)]


def test_stale_rotating_file_appended_when_both_exist(tmp_path: Path) -> None:
    path = tmp_path / "llm_backend.jsonl"
    path.write_bytes(_encoded(_record(0)))
    working = tmp_path / ".llm_backend.jsonl.rotating"
    working.write_bytes(_encoded(_record(1)) + b'{"partial":')
    writer = JsonlLogWriter(path, max_file_bytes=10**9)
    handle = writer._open_active_handle()
    assert handle is not None
    try:
        handle.write(_encoded(_record(2)))
        handle.flush()
    finally:
        handle.close()
        assert writer.close(timeout=2.0) is True

    assert not working.exists()
    # The appended partial tail is repaired before the new record is written.
    assert _read_jsonl(path) == [_record(0), _record(1), _record(2)]


def test_stale_temp_files_are_removed_on_open(tmp_path: Path) -> None:
    path = tmp_path / "llm_backend.jsonl"
    stale_one = tmp_path / ".llm_backend.jsonl.1.tmp"
    stale_two = tmp_path / ".llm_backend.jsonl.2.tmp"
    stale_one.write_bytes(b"stale")
    stale_two.write_bytes(b"stale")
    writer = JsonlLogWriter(path, max_file_bytes=10**9)
    handle = writer._open_active_handle()
    assert handle is not None
    handle.close()
    assert writer.close(timeout=2.0) is True

    assert not stale_one.exists()
    assert not stale_two.exists()


# ----------------------------------------------------------------------
# Queue, flush, shutdown, and concurrency
# ----------------------------------------------------------------------
def test_flush_waits_for_previously_enqueued_records(tmp_path: Path) -> None:
    path = tmp_path / "llm_backend.jsonl"
    writer = JsonlLogWriter(path, max_file_bytes=10**9)
    try:
        for index in range(20):
            assert writer.enqueue(_record(index)) is True
        assert writer.flush(timeout=2.0) is True
        # No close yet: the flushed records must already be on disk.
        assert _read_jsonl(path) == [_record(index) for index in range(20)]
    finally:
        assert writer.close(timeout=2.0) is True


def test_flush_without_worker_returns_false(tmp_path: Path) -> None:
    path = tmp_path / "llm_backend.jsonl"
    writer = JsonlLogWriter(path)
    assert writer.flush(timeout=0.1) is False
    assert writer.close(timeout=1.0) is True


def test_full_queue_close_stops_worker_and_drops_excess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "llm_backend.jsonl"
    writer = JsonlLogWriter(path, max_queue_size=1, max_file_bytes=10**9)
    gate = threading.Event()
    entered = threading.Event()
    real_write = writer._write_record

    def _gated(handle: Any, record: Any) -> Any:
        entered.set()
        assert gate.wait(5.0)
        return real_write(handle, record)

    monkeypatch.setattr(writer, "_write_record", _gated)
    try:
        assert writer.enqueue(_record(0)) is True
        assert entered.wait(5.0)
        assert writer.enqueue(_record(1)) is True
        assert writer.enqueue(_record(2)) is False
        assert writer.dropped_count == 1

        # Worker is blocked, so close must time out without hanging.
        assert writer.close(timeout=0.05) is False
        gate.set()
        assert writer.close(timeout=5.0) is True
        thread = writer._thread
        assert thread is not None
        assert not thread.is_alive()
    finally:
        gate.set()
        writer.close(timeout=5.0)

    assert _read_jsonl(path) == [_record(0), _record(1)]
    assert writer.enqueue(_record(3)) is False


def test_concurrent_close_callers_wait_on_same_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "llm_backend.jsonl"
    writer = JsonlLogWriter(path, max_file_bytes=10**9)
    gate = threading.Event()
    entered = threading.Event()
    real_write = writer._write_record

    def _gated(handle: Any, record: Any) -> Any:
        entered.set()
        assert gate.wait(5.0)
        return real_write(handle, record)

    monkeypatch.setattr(writer, "_write_record", _gated)
    assert writer.enqueue(_record(0)) is True
    assert entered.wait(5.0)

    results: list[bool] = []

    def _do_close() -> None:
        results.append(writer.close(timeout=5.0))

    closers = [threading.Thread(target=_do_close) for _ in range(3)]
    for closer in closers:
        closer.start()
    gate.set()
    for closer in closers:
        closer.join(5.0)

    assert results == [True, True, True]
    thread = writer._thread
    assert thread is not None
    assert not thread.is_alive()
    assert _read_jsonl(path) == [_record(0)]


def test_concurrent_enqueue_and_close_never_strands_accepted_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "llm_backend.jsonl"
    writer = JsonlLogWriter(path, max_queue_size=512, max_file_bytes=10**9)
    gate = threading.Event()
    entered = threading.Event()
    real_write = writer._write_record

    def _gated(handle: Any, record: Any) -> Any:
        entered.set()
        assert gate.wait(5.0)
        return real_write(handle, record)

    monkeypatch.setattr(writer, "_write_record", _gated)
    accepted: list[int] = []
    accept_lock = threading.Lock()

    def _enqueue_many() -> None:
        for index in range(100):
            if writer.enqueue(_record(index)):
                with accept_lock:
                    accepted.append(index)

    enqueuer = threading.Thread(target=_enqueue_many)
    enqueuer.start()
    assert entered.wait(5.0)
    closer = threading.Thread(target=lambda: writer.close(timeout=5.0))
    closer.start()
    gate.set()
    enqueuer.join(5.0)
    closer.join(5.0)

    assert not enqueuer.is_alive()
    assert not closer.is_alive()
    written = {record["i"] for record in _read_jsonl(path)}
    with accept_lock:
        assert set(accepted) <= written
    assert writer.close(timeout=1.0) is True
    assert writer.enqueue(_record(1000)) is False
    thread = writer._thread
    assert thread is not None
    assert not thread.is_alive()


def test_enqueue_does_no_file_io_after_worker_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "llm_backend.jsonl"
    writer = JsonlLogWriter(path, max_file_bytes=10**9)
    try:
        assert writer.enqueue(_record(0)) is True
        _drain(writer)

        def _forbidden(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("enqueue must not perform file I/O")

        with monkeypatch.context() as patch:
            patch.setattr(Path, "open", _forbidden)
            patch.setattr(os, "open", _forbidden)
            assert writer.enqueue(_record(1)) is True
        _drain(writer)
    finally:
        assert writer.close(timeout=2.0) is True

    assert _read_jsonl(path) == [_record(0), _record(1)]


def test_worker_start_failure_drops_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "llm_backend.jsonl"
    writer = JsonlLogWriter(path)

    def _boom(self: Any) -> None:
        raise RuntimeError("cannot start thread")

    monkeypatch.setattr(threading.Thread, "start", _boom)
    assert writer.enqueue(_record(0)) is False
    assert writer.dropped_count == 1
    assert writer.close(timeout=1.0) is True


# ----------------------------------------------------------------------
# Permissions and validation
# ----------------------------------------------------------------------
@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes only")
def test_active_and_rotated_files_are_mode_0600(tmp_path: Path) -> None:
    directory = tmp_path / "newdir"
    path = directory / "llm_backend.jsonl"
    writer = JsonlLogWriter(
        path, max_file_bytes=1, backup_count=2, compress_rotated=True
    )
    try:
        for index in range(2):
            assert writer.enqueue(_record(index)) is True
        _drain(writer)
    finally:
        assert writer.close(timeout=2.0) is True

    compressed = path.with_name("llm_backend.jsonl.1.gz")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(compressed.stat().st_mode) == 0o600
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700

    uncompressed_dir = tmp_path / "plain"
    plain_path = uncompressed_dir / "llm_backend.jsonl"
    plain_writer = JsonlLogWriter(
        plain_path, max_file_bytes=1, backup_count=2, compress_rotated=False
    )
    try:
        for index in range(2):
            assert plain_writer.enqueue(_record(index)) is True
        _drain(plain_writer)
    finally:
        assert plain_writer.close(timeout=2.0) is True

    rotated = plain_path.with_name("llm_backend.jsonl.1")
    assert stat.S_IMODE(plain_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(rotated.stat().st_mode) == 0o600


def test_invalid_limits_raise_value_error(tmp_path: Path) -> None:
    path = tmp_path / "llm_backend.jsonl"
    with pytest.raises(ValueError):
        JsonlLogWriter(path, max_queue_size=0)
    with pytest.raises(ValueError):
        JsonlLogWriter(path, max_file_bytes=0)
    with pytest.raises(ValueError):
        JsonlLogWriter(path, backup_count=-1)


# ----------------------------------------------------------------------
# Default writer: WriterSettings, enqueue_exchange, reset_default_writer
# ----------------------------------------------------------------------
class _FakeSettings:
    def __init__(self, logs_dir: Path) -> None:
        self.logs_dir = logs_dir


def flush_default_writer() -> bool:
    import wichy.llm_backend_log_writer as writer_module

    writer = writer_module._default_writer
    if writer is None:
        return False
    return writer.flush(timeout=2.0)


@pytest.fixture()
def default_writer_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    import wichy.llm_backend_log_writer as writer_module

    logs_dir = tmp_path / "logs"
    monkeypatch.setattr(writer_module, "settings", _FakeSettings(logs_dir))
    writer_module.reset_default_writer()
    yield logs_dir
    writer_module.reset_default_writer()


def test_writer_settings_defaults() -> None:
    settings = WriterSettings()
    assert settings.directory is None
    assert settings.filename == LOG_FILENAME
    assert settings.max_queue_size == DEFAULT_QUEUE_SIZE
    assert settings.max_file_bytes == DEFAULT_MAX_FILE_BYTES
    assert settings.backup_count == DEFAULT_BACKUP_COUNT
    assert settings.compress_rotated is DEFAULT_COMPRESS_ROTATED


def test_enqueue_exchange_none_returns_false() -> None:
    assert enqueue_exchange(None) is False


def test_enqueue_exchange_uses_writer_settings_directory(
    default_writer_env: Path,
) -> None:
    custom_dir = default_writer_env.parent / "custom"
    settings = WriterSettings(directory=custom_dir, filename="custom.jsonl")
    try:
        assert enqueue_exchange(_record(0), writer_settings=settings) is True
        assert flush_default_writer() is True
    finally:
        reset_default_writer()

    assert _read_jsonl(custom_dir / "custom.jsonl") == [_record(0)]


def test_enqueue_exchange_falls_back_to_settings_logs_dir(
    default_writer_env: Path,
) -> None:
    try:
        assert enqueue_exchange(_record(0), writer_settings=WriterSettings()) is True
        assert flush_default_writer() is True
    finally:
        reset_default_writer()

    assert _read_jsonl(default_writer_env / LOG_FILENAME) == [_record(0)]


def test_default_writer_reused_across_calls(default_writer_env: Path) -> None:
    import wichy.llm_backend_log_writer as writer_module

    first_dir = default_writer_env.parent / "first"
    second_dir = default_writer_env.parent / "second"
    try:
        assert (
            enqueue_exchange(
                _record(0), writer_settings=WriterSettings(directory=first_dir)
            )
            is True
        )
        first_writer = writer_module._default_writer
        # A second call with a different directory must not recreate the writer.
        assert (
            enqueue_exchange(
                _record(1), writer_settings=WriterSettings(directory=second_dir)
            )
            is True
        )
        assert writer_module._default_writer is first_writer
        assert flush_default_writer() is True
    finally:
        reset_default_writer()

    assert _read_jsonl(first_dir / LOG_FILENAME) == [_record(0), _record(1)]
    assert not (second_dir / LOG_FILENAME).exists()


def test_writer_settings_limits_applied(default_writer_env: Path) -> None:
    import wichy.llm_backend_log_writer as writer_module

    settings = WriterSettings(
        directory=default_writer_env,
        max_queue_size=32,
        max_file_bytes=1,
        backup_count=2,
        compress_rotated=False,
    )
    try:
        assert enqueue_exchange(_record(0), writer_settings=settings) is True
        assert flush_default_writer() is True
    finally:
        reset_default_writer()

    writer = writer_module._default_writer
    # Writer is gone after reset; verify rotation happened with the limits.
    rotated = sorted(default_writer_env.glob(f"{LOG_FILENAME}.*"))
    assert [item.name for item in rotated] == [f"{LOG_FILENAME}.1"]
    assert writer is None


def test_reset_default_writer_clears_singleton(default_writer_env: Path) -> None:
    import wichy.llm_backend_log_writer as writer_module

    assert enqueue_exchange(_record(0), writer_settings=WriterSettings()) is True
    assert writer_module._default_writer is not None
    reset_default_writer()
    assert writer_module._default_writer is None


def test_reset_default_writer_idempotent_and_never_raises() -> None:
    reset_default_writer()
    reset_default_writer()


def test_reset_default_writer_closes_writer_outside_lock(
    default_writer_env: Path,
) -> None:
    import wichy.llm_backend_log_writer as writer_module

    assert enqueue_exchange(_record(0), writer_settings=WriterSettings()) is True
    old_writer = writer_module._default_writer
    assert old_writer is not None

    closed: list[bool] = []
    original_close = old_writer.close

    def _tracking_close(*args: Any, **kwargs: Any) -> bool:
        # The singleton must already be cleared before close runs.
        assert writer_module._default_writer is None
        closed.append(True)
        return original_close(*args, **kwargs)

    old_writer.close = _tracking_close  # type: ignore[method-assign]
    reset_default_writer()
    assert closed == [True]


# ----------------------------------------------------------------------
# Second-round recovery / lifecycle hardening
# ----------------------------------------------------------------------
def test_recovery_active_mid_line_with_working_merges_clean_jsonl(
    tmp_path: Path,
) -> None:
    path = tmp_path / "llm_backend.jsonl"
    path.write_bytes(_encoded(_record(0)) + b'{"i":1,"pad":"aa')
    working = tmp_path / ".llm_backend.jsonl.rotating"
    working.write_bytes(_encoded(_record(2)))
    writer = JsonlLogWriter(path, max_file_bytes=10**9)
    try:
        handle = writer._open_active_handle()
        assert handle is not None
        handle.close()
    finally:
        assert writer.close(timeout=2.0) is True
    assert not working.exists()
    assert _read_jsonl(path) == [_record(0), _record(2)]


def test_recovery_committed_backup_removes_working_without_duplicates(
    tmp_path: Path,
) -> None:
    path = tmp_path / "llm_backend.jsonl"
    path.write_bytes(_encoded(_record(1)))
    working = tmp_path / ".llm_backend.jsonl.rotating"
    working.write_bytes(_encoded(_record(0)))
    with gzip.open(
        path.with_name("llm_backend.jsonl.1.gz"), "wt", encoding="utf-8"
    ) as g:
        g.write(json.dumps(_record(0)) + "\n")
    writer = JsonlLogWriter(path, max_file_bytes=10**9)
    try:
        handle = writer._open_active_handle()
        assert handle is not None
        handle.close()
    finally:
        assert writer.close(timeout=2.0) is True
    assert not working.exists()
    assert _read_jsonl(path) == [_record(1)]


def test_recovery_atomic_merge_is_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "llm_backend.jsonl"
    path.write_bytes(_encoded(_record(0)))
    working = tmp_path / ".llm_backend.jsonl.rotating"
    working.write_bytes(_encoded(_record(1)))
    for _ in range(2):
        writer = JsonlLogWriter(path, max_file_bytes=10**9)
        try:
            handle = writer._open_active_handle()
            assert handle is not None
            handle.close()
        finally:
            assert writer.close(timeout=2.0) is True
    assert _read_jsonl(path) == [_record(0), _record(1)]


def test_merge_failure_leaves_active_and_disables_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "llm_backend.jsonl"
    path.write_bytes(_encoded(_record(0)))
    working = tmp_path / ".llm_backend.jsonl.rotating"
    working.write_bytes(_encoded(_record(1)))
    writer = JsonlLogWriter(path, max_file_bytes=10**9)

    def _boom(_working: Path) -> None:
        raise OSError("injected merge failure")

    monkeypatch.setattr(writer, "_merge_working_into_active", _boom)
    assert writer._open_active_handle() is None
    assert writer._writes_disabled is True
    assert _read_jsonl(path) == [_record(0)]
    assert writer.enqueue(_record(2)) is False
    assert writer.dropped_count == 1
    assert writer.close(timeout=1.0) is True


def test_worker_death_counts_stranded_accepted_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "llm_backend.jsonl"
    writer = JsonlLogWriter(path, max_queue_size=16, max_file_bytes=10**9)
    failed = threading.Event()

    def _boom(_handle: Any, _record: Any) -> Any:
        failed.set()
        raise RuntimeError("injected worker death")

    monkeypatch.setattr(writer, "_write_record", _boom)
    for index in range(4):
        assert writer.enqueue(_record(index)) is True
    assert failed.wait(5.0)
    thread = writer._thread
    assert thread is not None
    thread.join(5.0)
    assert writer.close(timeout=5.0) is False
    assert writer.dropped_count >= 4


def test_enqueue_after_disabled_returns_false_and_counts(tmp_path: Path) -> None:
    writer = JsonlLogWriter(tmp_path / "llm_backend.jsonl")
    writer._writes_disabled = True
    assert writer.enqueue(_record(0)) is False
    assert writer.dropped_count == 1
    assert writer.close(timeout=1.0) is True


def test_repeated_close_returns_consistent_true(tmp_path: Path) -> None:
    path = tmp_path / "llm_backend.jsonl"
    writer = JsonlLogWriter(path, max_file_bytes=10**9)
    assert writer.enqueue(_record(0)) is True
    assert writer.close(timeout=2.0) is True
    assert writer.close(timeout=2.0) is True
    assert _read_jsonl(path) == [_record(0)]


def test_fstat_failure_forces_safe_rotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "llm_backend.jsonl"
    writer = JsonlLogWriter(path, max_file_bytes=1, backup_count=2)
    real_fstat = os.fstat
    import fcntl

    def _boom(fd: int) -> Any:
        # Only fail the size stat on the O_WRONLY append handle. The pre-open
        # tail repair opens O_RDWR, so a targeted failure leaves repair intact
        # and proves the post-repair size stat is the one that must be safe.
        flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        if flags & os.O_ACCMODE == os.O_WRONLY:
            raise OSError("injected fstat failure")
        return real_fstat(fd)

    monkeypatch.setattr(os, "fstat", _boom)
    handle = writer._open_active_handle()
    assert handle is not None
    # A failed size stat must never keep a stale (smaller) size: treat the
    # active file as already at the limit so the next write is bounded.
    assert writer._size == writer._max_file_bytes
    monkeypatch.setattr(os, "fstat", real_fstat)
    try:
        handle = writer._write_record(handle, _record(0))
        assert handle is not None
        assert writer._writes_disabled is False
    finally:
        if handle is not None:
            handle.close()
    assert writer.close(timeout=1.0) is True
    # The write crossed the limit and rotated instead of appending unbounded.
    assert _rotated(tmp_path) != []
    active_records = _read_jsonl(path)
    rotated_records: list[Any] = []
    for item in _rotated(tmp_path):
        rotated_records.extend(_read_gzip_jsonl(item))
    assert rotated_records + active_records == [_record(0)]


def test_stop_event_prevents_new_rotation(tmp_path: Path) -> None:
    path = tmp_path / "llm_backend.jsonl"
    writer = JsonlLogWriter(path, max_file_bytes=1, backup_count=2)
    handle = writer._open_active_handle()
    assert handle is not None
    writer._stop_event.set()
    try:
        writer._write_record(handle, _record(0))
    finally:
        handle.close()
    assert _rotated(tmp_path) == []
    assert _read_jsonl(path) == [_record(0)]
    assert writer.close(timeout=1.0) is True


def test_compressed_unlink_failure_is_recoverable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "llm_backend.jsonl"
    writer = JsonlLogWriter(path, max_file_bytes=1, backup_count=5)
    handle = writer._open_active_handle()
    assert handle is not None
    handle = writer._write_record(handle, _record(0))
    assert handle is not None
    working = writer._working_path()
    real_unlink = Path.unlink

    def _flaky(self: Path, *args: Any, **kwargs: Any) -> None:
        if self == working:
            raise OSError("injected unlink failure")
        real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", _flaky)
    try:
        # The rotation commits .1.gz; failure to unlink the now-harmless
        # working file (zeroed after the commit) must not disable writes.
        result = writer._write_record(handle, _record(1))
        assert result is not None
        assert writer._writes_disabled is False
        assert path.with_name(f"{path.name}.1.gz").exists()
        # Active is fresh: the committed record lives only in the backup.
        assert _read_jsonl(path) == []
        # The handle stays usable; another write must succeed and stay bounded.
        result = writer._write_record(result, _record(2))
        assert result is not None
        result.close()
    finally:
        monkeypatch.setattr(Path, "unlink", real_unlink)
        assert writer.close(timeout=2.0) is True

    records: list[Any] = []
    for item in _rotated(tmp_path):
        records.extend(_read_gzip_jsonl(item))
    records.extend(_read_jsonl(path))
    # Every record appears exactly once: the harmless empty working file is not
    # resurrected into the active log.
    assert sorted(record["i"] for record in records) == [0, 1, 2]


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes only")
def test_pre_existing_broad_mode_active_tightened(tmp_path: Path) -> None:
    path = tmp_path / "llm_backend.jsonl"
    path.write_bytes(b"")
    os.chmod(path, 0o644)
    writer = JsonlLogWriter(path, max_file_bytes=10**9)
    handle = writer._open_active_handle()
    assert handle is not None
    handle.close()
    assert writer.close(timeout=1.0) is True
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_reset_default_writer_blocks_new_writer_until_close(
    default_writer_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import wichy.llm_backend_log_writer as writer_module

    assert enqueue_exchange(_record(0), writer_settings=WriterSettings()) is True
    old_writer = writer_module._default_writer
    assert old_writer is not None
    entered = threading.Event()
    release = threading.Event()
    real_close = old_writer.close

    def _blocking_close(*args: Any, **kwargs: Any) -> bool:
        entered.set()
        assert release.wait(5.0)
        return real_close(*args, **kwargs)

    old_writer.close = _blocking_close  # type: ignore[method-assign]
    resetter = threading.Thread(target=reset_default_writer)
    resetter.start()
    assert entered.wait(5.0)
    assert writer_module._default_writer is None
    assert enqueue_exchange(_record(1), writer_settings=WriterSettings()) is False
    assert writer_module._default_writer is None
    release.set()
    resetter.join(5.0)
    assert not resetter.is_alive()
