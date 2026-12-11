"""Best-effort, process-local JSONL writer for LLM backend log records.

This writer is intentionally **process-local**: one ``JsonlLogWriter`` instance
owns one active path, and the writer keeps all bookkeeping in memory in that
process. Multiple processes sharing the same path are unsupported. There is no
PID-based naming and no file locking; callers must give each process its own
path if they need independent logs.
"""

from __future__ import annotations

import atexit
import gzip
import json
import logging
import os
import queue
import shutil
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Mapping, Optional, Union, cast

from wichy.config import settings

logger = logging.getLogger(__name__)

DEFAULT_QUEUE_SIZE = 256
LOG_FILENAME = "llm_backend.jsonl"
DEFAULT_MAX_FILE_BYTES = 10 * 1024 * 1024
DEFAULT_BACKUP_COUNT = 5
DEFAULT_COMPRESS_ROTATED = True

# How long the worker blocks waiting for the next queue item before checking the
# stop event again. This is an internal poll interval, not a shutdown delay.
_WORKER_POLL_SECONDS = 0.05


@dataclass(frozen=True)
class WriterSettings:
    """Configuration for the process-local JSONL log writer.

    ``directory`` is deliberately optional: YAML callers never supply it, so the
    default writer falls back to ``settings.logs_dir`` when it is ``None``.
    """

    directory: Optional[Path] = None
    filename: str = LOG_FILENAME
    max_queue_size: int = DEFAULT_QUEUE_SIZE
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES
    backup_count: int = DEFAULT_BACKUP_COUNT
    compress_rotated: bool = DEFAULT_COMPRESS_ROTATED


class _FlushRequest:
    """Private queue item asking the worker to acknowledge prior records."""

    __slots__ = ("event",)

    def __init__(self) -> None:
        self.event = threading.Event()


_QueueItem = Union[Mapping[str, Any], _FlushRequest]


class JsonlLogWriter:
    """Append JSONL records from a bounded queue via a single daemon thread."""

    def __init__(
        self,
        path: Path,
        *,
        max_queue_size: int = DEFAULT_QUEUE_SIZE,
        max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
        backup_count: int = DEFAULT_BACKUP_COUNT,
        compress_rotated: bool = DEFAULT_COMPRESS_ROTATED,
    ) -> None:
        if max_queue_size < 1:
            raise ValueError("max_queue_size must be at least 1")
        if max_file_bytes < 1:
            raise ValueError("max_file_bytes must be at least 1")
        if backup_count < 0:
            raise ValueError("backup_count must be non-negative")
        self._path = path
        self._max_file_bytes = max_file_bytes
        self._backup_count = backup_count
        self._compress_rotated = compress_rotated
        self._queue: queue.Queue[_QueueItem] = queue.Queue(maxsize=max_queue_size)
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._worker_running = False
        self._stop_event = threading.Event()
        self._shutdown_complete = threading.Event()
        self._clean_drain = False
        self._stopped = False
        self._writes_disabled = False
        self._dropped_count = 0
        self._size = 0

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def enqueue(self, record: Mapping[str, Any]) -> bool:
        """Accept a record without performing any file I/O.

        Returns ``True`` when the record was accepted into the queue, meaning it
        is *queued for a best-effort write* -- not that it has been durably
        persisted. Returns ``False`` (and counts a drop) when the writer is
        stopped, writes are disabled, the worker cannot start, or the queue is
        full. The stopped check, writes-disabled check, worker start, and
        non-blocking put all happen under the writer lock so an accepted record
        commits before :meth:`close` can mark the writer stopped.
        """

        if record is None:
            return False
        with self._lock:
            if self._stopped or self._writes_disabled:
                self._dropped_count += 1
                return False
            if not self._ensure_worker_locked():
                self._dropped_count += 1
                return False
            try:
                self._queue.put_nowait(record)
            except queue.Full:
                self._dropped_count += 1
                return False
            except Exception:
                logger.debug("Failed to enqueue LLM backend log record", exc_info=True)
                self._dropped_count += 1
                return False
        return True

    def flush(self, timeout: float = 1.0) -> bool:
        """Wait until records accepted before this call are written or dropped.

        Returns ``True`` only when the worker acknowledged the flush request
        within ``timeout``. Returns ``False`` on timeout, a full queue, or when
        no worker is running.
        """

        request = _FlushRequest()
        with self._lock:
            if self._stopped:
                return False
            thread = self._thread
            if thread is None or not thread.is_alive():
                return False
            try:
                self._queue.put_nowait(request)
            except queue.Full:
                return False
            except Exception:
                logger.debug("Failed to enqueue flush request", exc_info=True)
                return False
        return request.event.wait(timeout)

    def close(self, timeout: float = 1.0) -> bool:
        """Stop the worker and wait for it to drain accepted records.

        Idempotent: every caller sets the same stop signal and waits on the
        same shutdown-complete event. Returns ``True`` only when the worker
        completed a *clean* shutdown (the stop was requested and every accepted
        record was written before the queue emptied). Returns ``False`` when the
        wait times out, when called from the worker thread itself, or when the
        worker exited unexpectedly and stranded accepted records (those are
        counted in :attr:`dropped_count`). A second close re-evaluates the same
        flags; it does not blindly return ``True`` just because ``_stopped`` was
        set by an earlier call.
        """

        with self._lock:
            self._stopped = True
            self._stop_event.set()
            thread = self._thread
            if thread is None:
                # No worker ever started, so nothing was accepted and there is
                # nothing left to drain.
                self._shutdown_complete.set()
                self._clean_drain = True
                return True

        if thread is threading.current_thread():
            # Never join ourselves; the worker is by definition still running.
            return False

        # Always wait, even if an earlier close already timed out, so concurrent
        # and repeated callers observe the same final outcome once the worker
        # finishes.
        self._shutdown_complete.wait(timeout)
        with self._lock:
            return self._shutdown_complete.is_set() and self._clean_drain

    @property
    def dropped_count(self) -> int:
        """Number of records that could not be persisted or accepted."""

        with self._lock:
            return self._dropped_count

    @property
    def active_path(self) -> Path:
        """The active JSONL path owned by this writer."""

        return self._path

    # ------------------------------------------------------------------
    # Worker lifecycle
    # ------------------------------------------------------------------
    def _ensure_worker_locked(self) -> bool:
        # Called only with ``self._lock`` held. Use the explicit running flag
        # rather than ``thread.is_alive()`` so the decision is race-free: the
        # flag is set before ``Thread.start()`` and cleared in the worker's
        # ``finally`` block under the same lock.
        if self._worker_running:
            return True
        try:
            self._shutdown_complete.clear()
            self._clean_drain = False
            thread = threading.Thread(
                target=self._worker,
                name=f"llm-backend-log-writer-{self._path.name}",
                daemon=True,
            )
            self._worker_running = True
            self._thread = thread
            thread.start()
        except Exception:
            logger.debug("Failed to start LLM backend log writer", exc_info=True)
            self._worker_running = False
            self._thread = None
            return False
        return True

    def _worker(self) -> None:
        handle: Optional[BinaryIO] = None
        clean = False
        in_flight = False
        try:
            handle = self._open_active_handle()
            while True:
                try:
                    item = self._queue.get(timeout=_WORKER_POLL_SECONDS)
                except queue.Empty:
                    if self._stop_event.is_set():
                        break
                    continue

                if isinstance(item, _FlushRequest):
                    item.event.set()
                    continue

                record = cast(Mapping[str, Any], item)
                in_flight = True
                handle = self._write_record(handle, record)
                in_flight = False
                # Keep looping after stop is set so records accepted before
                # close() are drained rather than stranded in the queue.
        except Exception:
            logger.debug("LLM backend log writer stopped unexpectedly", exc_info=True)
        else:
            # The loop only ends by ``break`` when the stop was requested and the
            # queue was empty (``queue.Empty`` after ``_stop_event`` is set), so
            # every accepted record was written and this is a clean drain.
            clean = True
        finally:
            if handle is not None:
                try:
                    handle.close()
                except Exception:
                    logger.debug("Failed to close LLM backend log file", exc_info=True)
            stranded = self._drain_queue_count()
            if in_flight:
                stranded += 1
            with self._lock:
                self._worker_running = False
                if stranded:
                    # Unexpected exit (or a race that left records behind):
                    # never a clean drain, and account for stranded records.
                    self._dropped_count += stranded
                    clean = False
                self._clean_drain = clean
                self._shutdown_complete.set()

    def _drain_queue_count(self) -> int:
        """Remove and count accepted-but-unwritten records without writing."""

        stranded = 0
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            if isinstance(item, _FlushRequest):
                item.event.set()
                continue
            stranded += 1
        return stranded

    # ------------------------------------------------------------------
    # Record writing
    # ------------------------------------------------------------------
    def _write_record(
        self, handle: Optional[BinaryIO], record: Mapping[str, Any]
    ) -> Optional[BinaryIO]:
        if handle is None or self._writes_disabled:
            self._note_drop()
            return handle

        try:
            line = json.dumps(dict(record), default=str, separators=(",", ":"))
            payload = (line + "\n").encode("utf-8")
        except Exception:
            logger.debug("Failed to serialize LLM backend log record", exc_info=True)
            self._note_drop()
            return handle

        pre_write_offset = self._size
        try:
            handle.write(payload)
            handle.flush()
        except Exception:
            logger.debug("Failed to write LLM backend log record", exc_info=True)
            if not self._rollback(handle, pre_write_offset):
                handle = None
            self._note_drop()
            return handle

        self._size = pre_write_offset + len(payload)
        if self._size >= self._max_file_bytes and not self._stop_event.is_set():
            # Do not start a new rotation once shutdown is requested; the write
            # above is complete and the worker will drain and exit.
            handle = self._rotate(handle)
        return handle

    def _rollback(self, handle: BinaryIO, offset: int) -> bool:
        """Truncate a failed partial write back to ``offset``.

        Returns ``False`` when recovery failed, in which case the handle is
        closed and writes are disabled so the file cannot grow or corrupt.
        """

        try:
            handle.truncate(offset)
            self._size = os.fstat(handle.fileno()).st_size
            return True
        except Exception:
            logger.debug(
                "Failed to roll back partial LLM backend log write", exc_info=True
            )
            try:
                handle.close()
            except Exception:
                logger.debug(
                    "Failed to close corrupt LLM backend log file", exc_info=True
                )
            self._writes_disabled = True
            return False

    def _note_drop(self) -> None:
        with self._lock:
            self._dropped_count += 1

    # ------------------------------------------------------------------
    # Opening, repair, and recovery
    # ------------------------------------------------------------------
    def _ensure_directory(self) -> None:
        # Create each missing ancestor with mode 0700. Pre-existing user
        # directories are deliberately left untouched (no chmod).
        missing: list[Path] = []
        current = self._path.parent
        while not current.exists():
            missing.append(current)
            if current == current.parent:
                break
            current = current.parent
        for directory in reversed(missing):
            try:
                directory.mkdir(mode=0o700)
            except FileExistsError:
                pass
            else:
                try:
                    os.chmod(directory, 0o700)
                except OSError:
                    logger.debug(
                        "Failed to set LLM backend log directory mode",
                        exc_info=True,
                    )

    def _open_with_mode(self, flags: int) -> int:
        fd = os.open(self._path, flags | os.O_CREAT, 0o600)
        try:
            # Explicitly enforce 0600 regardless of umask or prior mode.
            os.fchmod(fd, 0o600)
        except OSError:
            logger.debug(
                "Failed to set LLM backend log file permissions", exc_info=True
            )
        return fd

    def _open_active_handle(self) -> Optional[BinaryIO]:
        try:
            self._ensure_directory()
            self._recover_stale_rotating()
            if not self._repair_active_tail():
                self._writes_disabled = True
                return None

            fd = self._open_with_mode(os.O_WRONLY | os.O_APPEND)
            try:
                handle = os.fdopen(fd, "ab")
            except Exception:
                os.close(fd)
                raise
            # Refresh the tracked size from the reopened file; a new empty
            # active file after rotation must not inherit the old size. If the
            # stat fails, never keep a stale size: treat the active file as
            # already at the limit so the next write triggers a rotation rather
            # than silently exceeding ``max_file_bytes``.
            try:
                self._size = os.fstat(handle.fileno()).st_size
            except Exception:
                logger.debug(
                    "Failed to determine LLM backend log file size", exc_info=True
                )
                self._size = self._max_file_bytes
            return handle
        except Exception:
            logger.debug("Failed to open LLM backend log file", exc_info=True)
            self._writes_disabled = True
            return None

    def _repair_active_tail(self) -> bool:
        """Discard a crash-truncated trailing line before appending."""

        return self._repair_tail(self._path)

    def _repair_tail(self, path: Path) -> bool:
        """Discard a crash-truncated trailing line from ``path``."""

        try:
            fd = self._open_with_mode_for(os.O_RDWR, path)
            try:
                size = os.fstat(fd).st_size
                if size == 0:
                    return True
                if os.pread(fd, 1, size - 1) == b"\n":
                    return True
                newline = self._find_last_newline(fd, size)
                new_size = newline + 1 if newline >= 0 else 0
                os.ftruncate(fd, new_size)
                return True
            finally:
                os.close(fd)
        except Exception:
            logger.debug("Failed to repair LLM backend log file tail", exc_info=True)
            return False

    def _open_with_mode_for(self, flags: int, path: Path) -> int:
        fd = os.open(path, flags | os.O_CREAT, 0o600)
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            logger.debug(
                "Failed to set LLM backend log file permissions", exc_info=True
            )
        return fd

    @staticmethod
    def _find_last_newline(fd: int, size: int) -> int:
        position = size
        while position > 0:
            start = max(0, position - 8192)
            chunk = os.pread(fd, position - start, start)
            index = chunk.rfind(b"\n")
            if index != -1:
                return start + index
            position = start
        return -1

    def _recover_stale_rotating(self) -> None:
        """Reconcile a stale ``.rotating`` working file idempotently.

        The new active file is only ever opened *after* a rotation commits, so
        the presence of the corresponding ``.1`` (compressed or plain) backup
        proves the working file's bytes were already committed. In that case
        the working file is removed instead of being merged, which avoids
        resurrecting duplicates. Otherwise the working bytes are merged into the
        active file atomically. On any failure writes are disabled and the
        active file is left unchanged.
        """

        working = self._working_path()
        if working.exists() or working.is_symlink():
            if self._is_working_committed(working):
                try:
                    working.unlink()
                except FileNotFoundError:
                    pass
                except Exception:
                    # The working bytes are already committed to a ``.1``
                    # backup (or the file is empty), so it cannot duplicate
                    # data. Failing to remove this harmless leftover must not
                    # disable writes; leave it for a later cleanup pass.
                    logger.debug(
                        "Failed to remove committed working log file",
                        exc_info=True,
                    )
                else:
                    self._cleanup_path(self._committed_marker())
            elif not self._path.exists():
                os.replace(working, self._path)
            else:
                # Repair both tails before merging so crash-truncated trailing
                # lines do not leak into the merged active file.
                if not self._repair_tail(self._path):
                    raise OSError("failed to repair active log tail")
                if not self._repair_tail(working):
                    raise OSError("failed to repair stale working log tail")
                self._merge_working_into_active(working)
        self._cleanup_temp_files()

    def _committed_marker(self) -> Path:
        return self._path.with_name(f".{self._path.name}.committed")

    def _is_working_committed(self, working: Path) -> bool:
        marker = self._committed_marker()
        if marker.exists():
            return True
        if working.stat().st_size == 0:
            # A working file emptied by a prior failed unlink carries no data,
            # so removing it can never resurrect committed records.
            return True
        for suffix in (".gz", ""):
            if self._path.with_name(f"{self._path.name}.1{suffix}").exists():
                return True
        return False

    def _merge_working_into_active(self, working: Path) -> None:
        """Atomically append ``working`` to the active file.

        The merged result is built in a 0600 temp file (active then working,
        ensured to end with exactly one newline between them), flushed and
        closed, then swapped in with ``os.replace``. On any failure the temp file
        is removed and the active file is left untouched; the caller disables
        writes.
        """

        temp = self._temp_path()
        try:
            self._compose_merge(self._path, working, temp)
            os.replace(temp, self._path)
        except Exception:
            self._cleanup_path(temp)
            raise
        # The replacement succeeded; the working bytes are now part of active.
        try:
            working.unlink()
        except FileNotFoundError:
            pass
        except Exception:
            logger.debug("Failed to remove merged working log file", exc_info=True)
            try:
                os.truncate(working, 0)
            except Exception:
                logger.debug("Failed to empty merged working log file", exc_info=True)
                try:
                    self._committed_marker().touch(mode=0o600, exist_ok=True)
                except Exception:
                    logger.debug(
                        "Failed to write committed marker for merged file",
                        exc_info=True,
                    )

    def _compose_merge(self, active: Path, working: Path, temp: Path) -> None:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            logger.debug("Failed to set merge temp permissions", exc_info=True)
        try:
            sink = os.fdopen(fd, "wb")
        except Exception:
            os.close(fd)
            raise
        with sink:
            with active.open("rb") as source:
                shutil.copyfileobj(source, sink)
            with working.open("rb") as source:
                first = source.read(1)
                if first == b"":
                    # Nothing to append; still ensure the active tail ends with
                    # a newline so future appends stay line-aligned.
                    self._ensure_trailing_newline(active, sink)
                else:
                    # Ensure exactly one newline boundary between the two
                    # files without inserting a blank line when active already
                    # ends with a newline.
                    self._ensure_trailing_newline(active, sink)
                    sink.write(first)
                    shutil.copyfileobj(source, sink)
            sink.flush()
            os.fsync(sink.fileno())

    @staticmethod
    def _ensure_trailing_newline(active: Path, sink: BinaryIO) -> None:
        try:
            size = active.stat().st_size
        except OSError:
            return
        if size == 0:
            return
        with active.open("rb") as source:
            source.seek(size - 1)
            if source.read(1) != b"\n":
                sink.write(b"\n")

    def _cleanup_path(self, path: Path) -> None:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except Exception:
            logger.debug("Failed to remove merge temp file", exc_info=True)

    # ------------------------------------------------------------------
    # Rotation
    # ------------------------------------------------------------------
    def _working_path(self) -> Path:
        return self._path.with_name(f".{self._path.name}.rotating")

    def _temp_path(self) -> Path:
        return self._path.with_name(f".{self._path.name}.1.tmp")

    def _rotated_path(self, index: int) -> Path:
        suffix = ".gz" if self._compress_rotated else ""
        return self._path.with_name(f"{self._path.name}.{index}{suffix}")

    def _rotate(self, handle: BinaryIO) -> Optional[BinaryIO]:
        try:
            handle.flush()
        except Exception:
            logger.debug("Failed to flush before rotation", exc_info=True)
        try:
            handle.close()
        except Exception:
            logger.debug("Failed to close before rotation", exc_info=True)

        if not self._rotate_files():
            self._writes_disabled = True
            return None
        return self._open_active_handle()

    def _rotate_files(self) -> bool:
        if self._backup_count == 0:
            try:
                os.truncate(self._path, 0)
                return True
            except Exception:
                logger.debug(
                    "Failed to truncate LLM backend log file in place",
                    exc_info=True,
                )
                return False

        working = self._working_path()
        try:
            os.replace(self._path, working)
        except FileNotFoundError:
            return True
        except Exception:
            logger.debug("Failed to move active log file for rotation", exc_info=True)
            return False

        try:
            if self._compress_rotated:
                self._rotate_compressed(working)
            else:
                self._rotate_uncompressed(working)
        except Exception:
            logger.debug("Failed to rotate LLM backend log file", exc_info=True)
            self._cleanup_temp_files()
            self._restore_working(working)
            return False
        return True

    def _rotate_compressed(self, working: Path) -> None:
        temp = self._temp_path()
        try:
            self._compress_to_temp(working, temp)
            self._shift_backups()
            os.replace(temp, self._rotated_path(1))
        except Exception:
            self._cleanup_temp_files()
            raise

        try:
            working.unlink()
        except FileNotFoundError:
            pass
        except Exception:
            logger.debug(
                "Failed to remove rotated working file; emptying it", exc_info=True
            )
            try:
                os.truncate(working, 0)
            except Exception:
                logger.debug("Failed to empty rotated working file", exc_info=True)
                # Last resort: leave a marker so recovery deletes the working
                # file instead of merging already-committed bytes back in.
                try:
                    self._committed_marker().touch(mode=0o600, exist_ok=True)
                except Exception:
                    logger.debug(
                        "Failed to write committed marker for rotated file",
                        exc_info=True,
                    )
        else:
            self._cleanup_path(self._committed_marker())

    def _rotate_uncompressed(self, working: Path) -> None:
        self._shift_backups()
        os.replace(working, self._rotated_path(1))

    def _shift_backups(self) -> None:
        # Descending os.replace never deletes a destination without supplying
        # the replacement from the next-newer backup.
        for index in range(self._backup_count - 1, 0, -1):
            source = self._rotated_path(index)
            target = self._rotated_path(index + 1)
            if source.exists():
                os.replace(source, target)

    def _compress_to_temp(self, source: Path, temp: Path) -> None:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            logger.debug("Failed to set compressed log temp permissions", exc_info=True)
        try:
            raw = os.fdopen(fd, "wb")
        except Exception:
            os.close(fd)
            raise
        with raw:
            with gzip.GzipFile(fileobj=raw, mode="wb") as sink:
                with source.open("rb") as src:
                    shutil.copyfileobj(src, sink)

    def _restore_working(self, working: Path) -> None:
        try:
            if working.exists():
                os.replace(working, self._path)
        except Exception:
            logger.debug(
                "Failed to restore working log file after rotation failure",
                exc_info=True,
            )

    def _cleanup_temp_files(self) -> None:
        try:
            for stale in self._path.parent.glob(f".{self._path.name}.*.tmp"):
                try:
                    stale.unlink()
                except FileNotFoundError:
                    pass
                except Exception:
                    logger.debug("Failed to remove stale log temp file", exc_info=True)
        except Exception:
            logger.debug("Failed to scan for stale log temp files", exc_info=True)


_default_writer: Optional[JsonlLogWriter] = None
_default_writer_lock = threading.Lock()
_default_writer_closing = False
_default_writer_closing_depth = 0


def _get_default_writer(
    writer_settings: Optional[WriterSettings] = None,
) -> Optional[JsonlLogWriter]:
    global _default_writer
    with _default_writer_lock:
        if _default_writer_closing:
            return None
        if _default_writer is None:
            if writer_settings is None:
                writer_settings = WriterSettings()
            directory = (
                writer_settings.directory
                if writer_settings.directory is not None
                else settings.logs_dir
            )
            _default_writer = JsonlLogWriter(
                directory / writer_settings.filename,
                max_queue_size=writer_settings.max_queue_size,
                max_file_bytes=writer_settings.max_file_bytes,
                backup_count=writer_settings.backup_count,
                compress_rotated=writer_settings.compress_rotated,
            )
        return _default_writer


def enqueue_exchange(
    record: Optional[Mapping[str, Any]],
    *,
    writer_settings: Optional[WriterSettings] = None,
) -> bool:
    if record is None:
        return False
    try:
        writer = _get_default_writer(writer_settings)
    except Exception:
        logger.debug("Failed to enqueue LLM backend exchange", exc_info=True)
        return False
    if writer is None:
        # The default writer is being reset/closed; refuse rather than create a
        # second writer on the same path while the old one is still unwinding.
        return False
    return writer.enqueue(record)


def reset_default_writer() -> None:
    """Clear the singleton and close the previous writer outside the lock.

    While the old writer is being closed, a module-level closing flag (guarded
    by ``_default_writer_lock``) makes :func:`_get_default_writer` return
    ``None`` so no new writer can be created on the same path until the close
    completes. The flag is always cleared, even if close raises. Never raises.
    """

    global _default_writer, _default_writer_closing, _default_writer_closing_depth
    old_writer: Optional[JsonlLogWriter]
    try:
        with _default_writer_lock:
            _default_writer_closing_depth += 1
            _default_writer_closing = True
            old_writer = _default_writer
            _default_writer = None
    except Exception:
        logger.debug("Failed to reset LLM backend log writer", exc_info=True)
        with _default_writer_lock:
            _default_writer_closing_depth = max(0, _default_writer_closing_depth - 1)
            _default_writer_closing = _default_writer_closing_depth > 0
        return
    try:
        if old_writer is not None:
            old_writer.close()
    except Exception:
        logger.debug("Error closing LLM backend log writer", exc_info=True)
    finally:
        with _default_writer_lock:
            _default_writer_closing_depth = max(0, _default_writer_closing_depth - 1)
            _default_writer_closing = _default_writer_closing_depth > 0


def _shutdown_default_writer() -> None:
    writer = _default_writer
    if writer is None:
        return
    try:
        writer.close()
    except Exception:
        logger.debug("Error during LLM backend log writer shutdown", exc_info=True)


atexit.register(_shutdown_default_writer)
