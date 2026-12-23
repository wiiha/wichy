"""Sandbox seam for Code Mode.

The seam is an event iterator, not a callback: the ``codemode`` tool drives
``run()`` with ``next``/``send`` and owns dispatch, ids, the call counter, and
the in-flight id. The sandbox owns only the child process, the bridge, and the
watchdog.

Event stream from ``Sandbox.run``:
    Event("call", name=..., args=...)   -- tool must ``send(CallResult(...))`` back
    Event("describe", name=...)         -- metadata must ``send(CallResult(...))``
    Event("text", value=...)            -- tool appends; ``send(None)`` / ``next``
    Event("done", value=..., error=..., timed_out=...)  -- terminal

Bridge transport is binary. A frame is one JSON object encoded as UTF-8 followed
by one newline; the newline counts against the same 10 MiB limit in both
directions. The sandbox never clips call arguments or results to make a frame
fit and never drains an unbounded child frame.
"""

from __future__ import annotations

import collections
import errno
import json
import logging
import os
import re
import selectors
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from typing import Any, Generator, Optional

from wichy.tools.codemode.config import (
    CODEMODE_CHILD_MEMORY_BYTES,
    CODEMODE_MAX_BRIDGE_BYTES,
)

_log = logging.getLogger(__name__)

_CHILD_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "child.py")


@dataclass
class Limit:
    timeout_s: float
    max_output_chars: int
    max_tool_calls: int
    max_concurrent_calls: int = 4


@dataclass
class Event:
    kind: str  # "call" | "describe" | "search" | "text" | "done"
    name: str = ""
    options: Any = None
    args: dict[str, Any] = field(default_factory=dict)
    value: str = ""
    has_value: bool = False
    error: Optional[dict[str, str]] = None
    timed_out: bool = False
    cancelled: bool = False
    call_id: str = ""


@dataclass
class CallResult:
    ok: bool
    value: str = ""
    error: Optional[dict[str, str]] = None
    call_id: str = ""
    status: Optional[str] = None
    #: "call" for an execution result; "describe" for metadata. Choosing the
    #: result frame type keeps metadata off the execution result path.
    result_kind: str = "call"


@dataclass
class CallSummary:
    """One admitted call's ordered final summary."""

    token: str
    call_id: str
    name: str
    status: Optional[str] = None
    error: Optional[dict[str, str]] = None


@dataclass
class RunState:
    """Per-run cancellation state shared by the tool, sandbox and watchdog.

    Cancellation is run-wide, not a single in-flight slot. Active nested
    records are tracked by identity so a timeout or outer kill can target
    every admitted call without ever guessing from one shared id.

    The first terminal outcome wins. Once a run is terminal or its call
    summaries are finalized, later events cannot change either.
    """

    timed_out: bool = False
    rlimit_as: Optional[int] = None
    #: Compatibility only: never used for kill targeting.
    in_flight_id: Optional[str] = None
    _cancelled: bool = False
    _cancel_reason: Optional[str] = None
    _active: dict[str, Any] = field(default_factory=dict)
    _cancel_hook: Optional[Any] = None
    _kill_thread_started: bool = False
    _terminal_status: Optional[str] = None
    _terminal_error: Optional[dict[str, str]] = None
    _terminal_truncated: bool = False
    _calls: list[CallSummary] = field(default_factory=list)
    _calls_finalized: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock)

    # -- first-terminal-wins outcome -------------------------------------------

    def set_terminal(
        self,
        status: str,
        error: Optional[dict[str, str]] = None,
        truncated: bool = False,
    ) -> str:
        """Record the first terminal status; later calls cannot replace it."""
        with self._lock:
            if self._terminal_status is None:
                self._terminal_status = status
                self._terminal_error = error
                self._terminal_truncated = truncated
            for summary in self._calls:
                if summary.status is None:
                    summary.status = "timed_out" if status == "timeout" else "cancelled"
            self._calls_finalized = True
            return self._terminal_status

    def terminal_status(self) -> Optional[str]:
        with self._lock:
            return self._terminal_status

    def terminal_error(self) -> Optional[dict[str, str]]:
        with self._lock:
            return self._terminal_error

    def terminal_truncated(self) -> bool:
        with self._lock:
            return self._terminal_truncated

    # -- ordered call summaries -------------------------------------------------

    def admit_call(self, token: str, call_id: str, name: str) -> None:
        with self._lock:
            status = None
            if self._calls_finalized:
                status = "timed_out" if self.timed_out else "cancelled"
            self._calls.append(CallSummary(token, call_id, name, status))

    def resolve_call(
        self, token: str, status: str, error: Optional[dict[str, str]] = None
    ) -> None:
        """Set a call's final status once; finalized summaries never change."""
        with self._lock:
            if self._calls_finalized:
                return
            for summary in self._calls:
                if summary.token == token and summary.status is None:
                    summary.status = status
                    summary.error = error
                    return

    def finalize_calls(self, status: str) -> None:
        """Give every admitted call exactly one final status and lock the list."""
        with self._lock:
            for summary in self._calls:
                if summary.status is None:
                    summary.status = status
            self._calls_finalized = True

    def call_summaries(self) -> list[CallSummary]:
        with self._lock:
            return [
                CallSummary(s.token, s.call_id, s.name, s.status, s.error)
                for s in self._calls
            ]

    def set_in_flight(self, call_id: Optional[str]) -> None:
        # Deprecated compatibility shim; production never targets this slot.
        with self._lock:
            self.in_flight_id = call_id

    def get_in_flight(self) -> Optional[str]:
        with self._lock:
            return self.in_flight_id

    def mark_timed_out(self) -> None:
        with self._lock:
            self.timed_out = True

    def is_timed_out(self) -> bool:
        with self._lock:
            return self.timed_out

    def set_rlimit_as(self, value: Optional[int]) -> None:
        with self._lock:
            self.rlimit_as = value

    # -- active nested records ------------------------------------------------

    def add_active(self, record: Any) -> bool:
        with self._lock:
            if self._cancelled:
                return False
            self._active[record.tool_call_id] = record
            return True

    def retire_active(self, record: Any) -> None:
        with self._lock:
            call_id = record.tool_call_id
            if self._active.get(call_id) is record:
                self._active.pop(call_id, None)

    def active_records(self) -> list[Any]:
        with self._lock:
            return list(self._active.values())

    # -- run cancellation ------------------------------------------------------

    def mark_cancelled(self, reason: Optional[str]) -> None:
        with self._lock:
            self._cancelled = True
            if reason is not None and self._cancel_reason is None:
                self._cancel_reason = reason

    def is_cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    def cancel_reason(self) -> Optional[str]:
        with self._lock:
            return self._cancel_reason

    def set_cancel_hook(self, hook: Any) -> None:
        """Install the sandbox wake/terminate hook, firing a late cancellation."""
        with self._lock:
            self._cancel_hook = hook
            already = self._cancelled
        if already:
            try:
                hook()
            except BaseException:
                pass

    def request_cancel(self, reason: Optional[str], request_kills: bool = True) -> None:
        """Mark the run cancelled, wake the sandbox, request record kills.

        Intended to be safe from a kill-registry outer callback: it holds no
        registry lock, the wake hook is the nonblocking process-group kill,
        and nested kill delivery is handed to a daemon thread so the callback
        never blocks on the registry.
        """
        with self._lock:
            self._cancelled = True
            if reason is not None and self._cancel_reason is None:
                self._cancel_reason = reason
            hook = self._cancel_hook
            records = list(self._active.values())
            start_thread = request_kills and not self._kill_thread_started
            if start_thread:
                self._kill_thread_started = True
        if hook is not None:
            try:
                hook()
            except BaseException:
                pass
        if start_thread and records:
            self._request_kills_async(records, reason)

    def request_active_kills(self, reason: Optional[str]) -> None:
        """Kill every active nested record (never called from a callback)."""
        for record in self.active_records():
            try:
                from wichy.tools.kill_registry import request_kill

                request_kill(record.tool_call_id, reason)
            except BaseException:
                pass

    def _request_kills_async(self, records: list[Any], reason: Optional[str]) -> None:
        def deliver() -> None:
            for record in records:
                try:
                    from wichy.tools.kill_registry import request_kill

                    request_kill(record.tool_call_id, reason)
                except BaseException:
                    pass

        threading.Thread(target=deliver, name="codemode-cancel", daemon=True).start()


class Sandbox:
    """Interface. ``run`` yields events; the caller sends ``CallResult`` back."""

    def preflight(self) -> Optional[str]:
        """Check backend availability before any user script is started."""
        return None

    def run(
        self, code: str, table: list[str], limits: Limit, state: RunState
    ) -> Generator[Event, Any, None]:
        raise NotImplementedError

    def run_concurrent(
        self,
        code: str,
        table: list[str],
        limits: Limit,
        state: RunState,
        on_call: Any,
        on_describe: Any = None,
        on_search: Any = None,
    ) -> Generator[Event, Any, None]:
        """Serial adapter over ``run`` for sandboxes without a coordinator.

        ``describe`` is synchronous metadata: the handler is called on this
        thread and its result goes straight back through the generator. No
        worker, credit, or call admission is involved.
        """
        gen = self.run(code, table, limits, state)
        try:
            event = next(gen)
            while event.kind != "done":
                if event.kind == "search":
                    result = on_search(event) if on_search is not None else None
                    if not isinstance(result, CallResult):
                        result = CallResult(
                            ok=False,
                            error=_bridge_error("no search supplied"),
                            result_kind="search",
                        )
                    result.result_kind = "search"
                    result.call_id = event.call_id
                    event = gen.send(result)
                elif event.kind == "describe":
                    result = None
                    if on_describe is not None:
                        try:
                            result = on_describe(event)
                        except Exception as exc:
                            result = CallResult(
                                ok=False,
                                error={
                                    "type": type(exc).__name__,
                                    "message": _scrub_text(str(exc)),
                                },
                                result_kind="describe",
                            )
                    if not isinstance(result, CallResult):
                        result = CallResult(
                            ok=False,
                            error=_bridge_error("no description supplied"),
                            result_kind="describe",
                        )
                    result.result_kind = "describe"
                    result.call_id = event.call_id
                    event = gen.send(result)
                elif event.kind == "call":
                    done = threading.Event()
                    box: dict[str, CallResult] = {}

                    def callback(
                        result: CallResult,
                        _box: dict[str, CallResult] = box,
                        _done: threading.Event = done,
                    ) -> None:
                        _box["r"] = result
                        _done.set()

                    on_call(event, callback)
                    while not done.wait(0.05):
                        if state.is_cancelled():
                            gen.close()
                            yield Event(
                                kind="done",
                                timed_out=state.is_timed_out(),
                                cancelled=True,
                            )
                            return
                    result = box.get(
                        "r",
                        CallResult(
                            ok=False,
                            error=_bridge_error("no result supplied"),
                        ),
                    )
                    result.call_id = event.call_id
                    event = gen.send(result)
                else:
                    yield event
                    event = next(gen)
            yield event
        except StopIteration:
            yield Event(kind="done", error={"type": "Bridge", "message": "closed"})


class NullSandbox(Sandbox):
    """Fails closed when enabled but no backend is wired."""

    def preflight(self) -> Optional[str]:
        return "sandbox_unavailable"

    def run(
        self, code: str, table: list[str], limits: Limit, state: RunState
    ) -> Generator[Event, Any, None]:
        yield Event(
            kind="done",
            error={
                "type": "sandbox_unavailable",
                "message": "no sandbox backend wired",
            },
        )


class _FrameTooLarge(ValueError):
    """The next complete frame cannot fit within the bridge byte limit."""


class _IncompleteFrame(ValueError):
    """The bridge closed in the middle of a frame."""


class _FrameReader:
    """Buffered byte reader that bounds one frame to the bridge limit.

    It keeps at most ``limit`` bytes buffered while looking for a newline, so an
    oversized frame is rejected without draining an unbounded child write.
    """

    def __init__(self, stream: Any, limit: int) -> None:
        self._stream = stream
        self._limit = limit
        self._buf = bytearray()
        self._eof = False

    def _fill(self) -> bool:
        if self._stream is None or self._eof:
            return False
        size = self._limit - len(self._buf)
        if size <= 0:
            return False
        try:
            chunk = _read_chunk(self._stream, size)
        except (ValueError, OSError):
            self._eof = True
            return False
        if not chunk:
            self._eof = True
            return False
        self._buf.extend(_to_bytes(chunk))
        return True

    def read_frame(self) -> Optional[bytes]:
        """Return one frame without its newline, or ``None`` at clean EOF.

        Raises ``_FrameTooLarge`` when no complete frame fits in ``limit`` bytes
        and ``_IncompleteFrame`` when EOF arrives mid-frame.
        """
        while True:
            newline = self._buf.find(b"\n")
            if newline >= 0:
                frame_len = newline + 1  # include the newline in the limit
                frame = bytes(self._buf[:newline])
                del self._buf[:frame_len]
                if frame_len > self._limit:
                    raise _FrameTooLarge(f"bridge frame exceeded {self._limit} bytes")
                return frame
            if len(self._buf) >= self._limit:
                self._buf.clear()
                raise _FrameTooLarge(f"bridge frame exceeded {self._limit} bytes")
            if not self._fill():
                if not self._buf:
                    return None
                self._buf.clear()
                raise _IncompleteFrame("bridge closed mid-frame")


def _read_chunk(stream: Any, size: int) -> Any:
    read1 = getattr(stream, "read1", None)
    if callable(read1):
        return read1(size)
    return stream.read(size)


def _to_bytes(chunk: Any) -> bytes:
    if isinstance(chunk, bytes):
        return chunk
    if isinstance(chunk, str):
        return chunk.encode("utf-8")
    return bytes(chunk)


def _encode_frame(obj: dict[str, Any]) -> bytes:
    """Serialize one outgoing frame once as UTF-8 JSON plus a newline.

    ``ensure_ascii=False`` keeps multibyte text compact; if a lone surrogate
    cannot be encoded, fall back to ``ensure_ascii=True`` so the escaped ASCII
    form stays valid UTF-8. The returned bytes are used both for the size check
    and for the write.
    """
    try:
        text = json.dumps(obj, ensure_ascii=False)
        data = text.encode("utf-8")
    except UnicodeEncodeError:
        text = json.dumps(obj, ensure_ascii=True)
        data = text.encode("utf-8")
    return data + b"\n"


def _write_bytes(proc: "subprocess.Popen[Any]", data: bytes) -> bool:
    if proc.stdin is None:
        return False
    try:
        proc.stdin.write(data)
        proc.stdin.flush()
        return True
    except (BrokenPipeError, ValueError, OSError):
        return False


def _decode_args(raw: Any) -> Optional[dict[str, Any]]:
    """Decode a call frame's args string; anything but an object is invalid."""
    if not isinstance(raw, str):
        return None
    try:
        args = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    return args if isinstance(args, dict) else None


def _decode_search_options(raw: Any) -> tuple[Any, bool]:
    """Decode a search frame's options JSON text into an object or ``None``.

    Returns ``(options, ok)``. Missing/null options become ``None``. A string
    must contain a JSON object or null; any other transport value is malformed.
    """
    if raw is None:
        return None, True
    if not isinstance(raw, str):
        return None, False
    try:
        decoded = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None, False
    if decoded is None or isinstance(decoded, dict):
        return decoded, True
    return None, False


def _bridge_error(message: str) -> dict[str, str]:
    return {"type": "bridge_error", "message": message}


def _scrub_text(text: str) -> str:
    """Short text with no absolute paths, for bridge-facing failures."""
    return re.sub(r"(/[\w.\-]+){2,}", "<path>", text)[:200]


def _decode_frame(
    raw: bytes,
) -> tuple[Optional[dict[str, Any]], Optional[dict[str, str]]]:
    """Decode and shape-check one child frame.

    Returns ``(frame, None)`` on success or ``(None, error)`` where ``error`` is
    a terminal ``bridge_error`` payload. Malformed bytes, malformed JSON,
    non-objects and invalid bridge shapes all land here, so no tool is
    dispatched and no other call is settled.
    """
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, _bridge_error("bridge frame is not valid UTF-8")
    try:
        frame = json.loads(text)
    except json.JSONDecodeError:
        return None, _bridge_error("malformed bridge frame")
    if not isinstance(frame, dict):
        return None, _bridge_error("non-object bridge frame")

    ftype = frame.get("type")
    if not isinstance(ftype, str):
        return None, _bridge_error("bridge frame missing a string type")

    if ftype == "call":
        if not isinstance(frame.get("id"), str):
            return None, _bridge_error("call frame missing a string id")
        if not isinstance(frame.get("name"), str):
            return None, _bridge_error("call frame missing a string name")
        args = _decode_args(frame.get("args"))
        if args is None:
            return None, _bridge_error("call frame has invalid arguments")
        frame["_args"] = args
    elif ftype == "describe":
        if not isinstance(frame.get("id"), str):
            return None, _bridge_error("describe frame missing a string id")
        if not isinstance(frame.get("name"), str):
            return None, _bridge_error("describe frame missing a string name")
    elif ftype == "search":
        if not isinstance(frame.get("id"), str):
            return None, _bridge_error("search frame missing a string id")
        if not isinstance(frame.get("query"), str):
            return None, _bridge_error("search frame missing a string query")
        if "options" not in frame:
            return None, _bridge_error("search frame missing options")
        options, options_ok = _decode_search_options(frame.get("options"))
        if not options_ok:
            return None, _bridge_error("search frame has invalid options")
        frame["_options"] = options
    elif ftype == "text":
        if not isinstance(frame.get("value"), str):
            return None, _bridge_error("text frame missing a string value")
    elif ftype == "stats":
        rlimit = frame.get("rlimit_as")
        if rlimit is not None and not isinstance(rlimit, int):
            return None, _bridge_error("stats frame has an invalid rlimit_as")
    elif ftype == "done":
        value = frame.get("value", "")
        if not isinstance(value, str):
            return None, _bridge_error("done frame has a non-string value")
        err = frame.get("error")
        if err is not None:
            if not isinstance(err, dict):
                return None, _bridge_error("done frame has an invalid error")
            frame["_error"] = {str(k): str(v) for k, v in err.items()}
    else:
        return None, _bridge_error(f"unknown bridge frame type {ftype!r}")

    return frame, None


class QuickJsSandbox(Sandbox):
    """Spawns the standalone child and bridges binary UTF-8 JSON lines to it."""

    def preflight(self) -> Optional[str]:
        try:
            import importlib.util

            if importlib.util.find_spec("quickjs") is None:
                return "sandbox_unavailable"
        except Exception:
            return "sandbox_unavailable"
        return None

    def _spawn(self, stderr: Any) -> Optional["subprocess.Popen[Any]"]:
        try:
            return subprocess.Popen(
                [sys.executable, _CHILD_PATH],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr,
                start_new_session=True,
            )
        except Exception:
            return None

    def _register_process(self, proc: "subprocess.Popen[Any]") -> None:
        # When an outer-run cancel callback owns cancellation, the callback
        # (via the run-state wake hook) terminates the group. Do not attach
        # the process to the outer record in that case.
        try:
            from wichy.tools.kill_registry import current_record

            record = current_record()
            if record is None:
                return
            if record.outer_run_cancel is not None:
                return
            record.set_process(proc)
        except Exception:
            pass

    def run(
        self, code: str, table: list[str], limits: Limit, state: RunState
    ) -> Generator[Event, Any, None]:
        if state.is_cancelled():
            yield Event(
                kind="done",
                timed_out=state.is_timed_out(),
                cancelled=True,
            )
            return
        stderr = tempfile.TemporaryFile(mode="w+", errors="replace")
        proc = self._spawn(stderr)
        if proc is None:
            stderr.close()
            yield Event(
                kind="done",
                error={"type": "sandbox_unavailable", "message": "spawn failed"},
            )
            return

        self._register_process(proc)

        # Cancellation hook: wake the blocked frame reader by terminating the
        # child process group. Nonblocking; safe to call from a kill callback.
        state.set_cancel_hook(lambda: _wake_and_kill(proc))

        finished = threading.Event()
        watchdog = threading.Thread(
            target=_watchdog,
            args=(proc, state, limits.timeout_s, finished),
            daemon=True,
        )
        watchdog.start()

        reader = _FrameReader(proc.stdout, CODEMODE_MAX_BRIDGE_BYTES)

        try:
            config = _encode_frame(
                {
                    "table": table,
                    "code": code,
                    "timeout_seconds": limits.timeout_s,
                    "max_output_chars": limits.max_output_chars,
                    "memory_bytes": CODEMODE_CHILD_MEMORY_BYTES,
                }
            )
            if len(config) > CODEMODE_MAX_BRIDGE_BYTES:
                finished.set()
                _kill_group(proc)
                yield Event(
                    kind="done",
                    error=_bridge_error("configuration frame exceeded size limit"),
                )
                return
            _write_bytes(proc, config)

            max_frames = limits.max_output_chars + limits.max_tool_calls + 16
            frames = 0
            while True:
                frames += 1
                if frames > max_frames:
                    finished.set()
                    _kill_group(proc)
                    yield Event(
                        kind="done",
                        error=_bridge_error("too many bridge frames"),
                    )
                    return
                try:
                    raw = reader.read_frame()
                except _FrameTooLarge:
                    finished.set()
                    _kill_group(proc)
                    yield Event(
                        kind="done",
                        error={
                            "type": "frame_too_large",
                            "message": (
                                "child bridge frame exceeded "
                                f"{CODEMODE_MAX_BRIDGE_BYTES} bytes"
                            ),
                        },
                    )
                    return
                except _IncompleteFrame:
                    finished.set()
                    yield Event(
                        kind="done",
                        error=_bridge_error("bridge closed mid-frame"),
                    )
                    return
                if raw is None:
                    break

                frame, bridge_err = _decode_frame(raw)
                if bridge_err is not None:
                    finished.set()
                    _kill_group(proc)
                    yield Event(kind="done", error=bridge_err)
                    return
                assert frame is not None

                ftype = frame["type"]
                if ftype == "call":
                    result = yield Event(
                        kind="call",
                        name=frame["name"],
                        args=frame["_args"],
                    )
                    if result is None:
                        result = CallResult(
                            ok=False,
                            error=_bridge_error("no result supplied"),
                        )
                    try:
                        payload = _encode_frame(_result_frame(frame["id"], result))
                    except (TypeError, ValueError):
                        finished.set()
                        _kill_group(proc)
                        yield Event(
                            kind="done",
                            error=_bridge_error("could not encode result frame"),
                        )
                        return
                    if len(payload) > CODEMODE_MAX_BRIDGE_BYTES:
                        finished.set()
                        _kill_group(proc)
                        yield Event(
                            kind="done",
                            error={
                                "type": "frame_too_large",
                                "message": (
                                    "result bridge frame exceeded "
                                    f"{CODEMODE_MAX_BRIDGE_BYTES} bytes"
                                ),
                            },
                        )
                        return
                    if not _write_bytes(proc, payload):
                        break
                elif ftype == "describe":
                    result = yield Event(
                        kind="describe",
                        name=frame["name"],
                        call_id=frame["id"],
                    )
                    if not isinstance(result, CallResult):
                        result = CallResult(
                            ok=False,
                            error=_bridge_error("no description supplied"),
                            result_kind="describe",
                        )
                    result.result_kind = "describe"
                    result.call_id = frame["id"]
                    try:
                        payload = _encode_frame(_result_frame(frame["id"], result))
                    except (TypeError, ValueError):
                        finished.set()
                        _kill_group(proc)
                        yield Event(
                            kind="done",
                            error=_bridge_error("could not encode result frame"),
                        )
                        return
                    if len(payload) > CODEMODE_MAX_BRIDGE_BYTES:
                        finished.set()
                        _kill_group(proc)
                        yield Event(
                            kind="done",
                            error={
                                "type": "frame_too_large",
                                "message": (
                                    "result bridge frame exceeded "
                                    f"{CODEMODE_MAX_BRIDGE_BYTES} bytes"
                                ),
                            },
                        )
                        return
                    if not _write_bytes(proc, payload):
                        break
                elif ftype == "done":
                    finished.set()
                    cancelled = state.is_cancelled()
                    yield Event(
                        kind="done",
                        value="" if cancelled else frame.get("value", ""),
                        has_value=(
                            False if cancelled else bool(frame.get("has_value", False))
                        ),
                        error=None if cancelled else frame.get("_error"),
                        timed_out=state.is_timed_out(),
                        cancelled=cancelled,
                    )
                    return
                elif ftype == "text":
                    yield Event(kind="text", value=frame["value"])
                else:  # stats is a required diagnostic, not a yielded event.
                    state.set_rlimit_as(frame.get("rlimit_as"))
        finally:
            finished.set()
            _terminate(proc)
            try:
                stderr.seek(0)
                tail = stderr.read()
                if tail:
                    _log.warning("codemode child stderr: %s", tail.strip()[-2000:])
            except Exception:
                pass
            stderr.close()

        # EOF without a done frame: timeout, cancellation, crash, or a broken
        # bridge. An outer kill maps to cancellation, never ChildCrash.
        timed_out = state.is_timed_out()
        cancelled = state.is_cancelled() or timed_out
        yield Event(
            kind="done",
            error=(
                None
                if cancelled
                else {"type": "ChildCrash", "message": "bridge closed before done"}
            ),
            timed_out=timed_out,
            cancelled=cancelled,
        )

    def run_concurrent(
        self,
        code: str,
        table: list[str],
        limits: Limit,
        state: RunState,
        on_call: Any,
        on_describe: Any = None,
        on_search: Any = None,
    ) -> Generator[Event, Any, None]:
        if state.is_cancelled():
            yield Event(
                kind="done",
                timed_out=state.is_timed_out(),
                cancelled=True,
            )
            return
        stderr = tempfile.TemporaryFile(mode="w+", errors="replace")
        wake_r, wake_w = os.pipe()
        os.set_blocking(wake_r, False)
        os.set_blocking(wake_w, False)
        proc_holder: dict[str, Any] = {"proc": None}
        closing = threading.Event()

        def wake() -> None:
            if closing.is_set():
                return
            try:
                os.write(wake_w, b"\0")
            except OSError:
                pass

        def cancel_and_wake() -> None:
            proc = proc_holder.get("proc")
            if proc is not None:
                _kill_group(proc)
            wake()

        state.set_cancel_hook(cancel_and_wake)

        try:
            proc = self._spawn(stderr)
        except Exception:
            proc = None
        if proc is None:
            stderr.close()
            _close_pipe(wake_r, wake_w)
            yield Event(
                kind="done",
                error={"type": "sandbox_unavailable", "message": "spawn failed"},
            )
            return

        proc_holder["proc"] = proc
        self._register_process(proc)

        finished = threading.Event()
        watchdog = threading.Thread(
            target=_watchdog_concurrent,
            args=(proc, state, limits.timeout_s, finished, wake),
            daemon=True,
        )
        watchdog.start()

        sel = selectors.DefaultSelector()
        stdin_fd = proc.stdin.fileno() if proc.stdin is not None else None
        stdout_fd = proc.stdout.fileno() if proc.stdout is not None else None
        for fd in (stdin_fd, stdout_fd):
            if fd is not None:
                os.set_blocking(fd, False)
        if stdout_fd is not None:
            sel.register(stdout_fd, selectors.EVENT_READ, "stdout")
        sel.register(wake_r, selectors.EVENT_READ, "wake")

        completions: collections.deque[tuple[str, CallResult]] = collections.deque()
        completion_lock = threading.Lock()
        active_calls: set[str] = set()
        pending_calls: collections.deque[tuple[Event, Any]] = collections.deque()
        stdin_buf = bytearray()
        read_buf = bytearray()
        stdin_registered = False

        def enqueue(call_id: str, result: CallResult) -> None:
            with completion_lock:
                if closing.is_set() or call_id not in active_calls:
                    return
                completions.append((call_id, result))
            wake()

        write_failed = False

        def flush_writes() -> bool:
            nonlocal stdin_registered, write_failed
            while stdin_buf and stdin_fd is not None:
                try:
                    written = os.write(stdin_fd, stdin_buf)
                except BlockingIOError:
                    break
                except OSError as exc:
                    if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                        break
                    write_failed = True
                    return False
                if written <= 0:
                    break
                del stdin_buf[:written]
            if stdin_fd is None:
                return bool(not stdin_buf)
            if stdin_buf and not stdin_registered:
                sel.register(stdin_fd, selectors.EVENT_WRITE, "stdin")
                stdin_registered = True
            elif not stdin_buf and stdin_registered:
                sel.unregister(stdin_fd)
                stdin_registered = False
            return bool(not stdin_buf)

        def queue_frame(obj: dict[str, Any]) -> bool:
            try:
                payload = _encode_frame(obj)
            except (TypeError, ValueError):
                return False
            if len(payload) > CODEMODE_MAX_BRIDGE_BYTES:
                return False
            stdin_buf.extend(payload)
            flush_writes()
            return True

        config = _encode_frame(
            {
                "table": table,
                "code": code,
                "timeout_seconds": limits.timeout_s,
                "max_output_chars": limits.max_output_chars,
                "memory_bytes": CODEMODE_CHILD_MEMORY_BYTES,
                "max_concurrent_calls": limits.max_concurrent_calls,
            }
        )

        def frame_error(err: dict[str, str]) -> Event:
            return Event(kind="done", error=err)

        terminal: Optional[Event] = None
        try:
            if len(config) > CODEMODE_MAX_BRIDGE_BYTES:
                terminal = frame_error(
                    _bridge_error("configuration frame exceeded size limit")
                )
            else:
                stdin_buf.extend(config)
                flush_writes()
                if write_failed or stdin_fd is None:
                    terminal = frame_error(_bridge_error("child stdin unavailable"))

            max_frames = limits.max_output_chars + limits.max_tool_calls + 16
            frames = 0
            while terminal is None:
                if state.is_cancelled():
                    terminal = Event(
                        kind="done",
                        timed_out=state.is_timed_out(),
                        cancelled=True,
                    )
                    break

                while pending_calls and len(active_calls) < limits.max_concurrent_calls:
                    pending_event, pending_callback = pending_calls.popleft()
                    active_calls.add(pending_event.call_id)
                    on_call(pending_event, pending_callback)
                while completions:
                    call_id, result = completions.popleft()
                    active_calls.discard(call_id)
                    if not queue_frame(_result_frame(call_id, result)):
                        terminal = frame_error(
                            {
                                "type": "frame_too_large",
                                "message": (
                                    "result bridge frame exceeded "
                                    f"{CODEMODE_MAX_BRIDGE_BYTES} bytes"
                                ),
                            }
                        )
                        break
                    if write_failed:
                        terminal = frame_error(_bridge_error("child stdin closed"))
                        break
                if terminal is not None:
                    break

                try:
                    ready = sel.select(0.05)
                except (OSError, ValueError):
                    break
                if not ready:
                    continue
                for key, _mask in ready:
                    if key.data == "wake":
                        _drain_fd(wake_r)
                        continue
                    if key.data == "stdin":
                        flush_writes()
                        if write_failed:
                            terminal = frame_error(_bridge_error("child stdin closed"))
                        continue
                    chunk = _read_fd(stdout_fd)
                    if chunk is None:
                        continue
                    if chunk == b"":
                        terminal = self._eof_event(state)
                        break
                    read_buf.extend(chunk)
                    while True:
                        newline = read_buf.find(b"\n")
                        if newline < 0:
                            if len(read_buf) >= CODEMODE_MAX_BRIDGE_BYTES:
                                terminal = frame_error(
                                    {
                                        "type": "frame_too_large",
                                        "message": (
                                            "child bridge frame exceeded "
                                            f"{CODEMODE_MAX_BRIDGE_BYTES} bytes"
                                        ),
                                    }
                                )
                            break
                        raw = bytes(read_buf[:newline])
                        del read_buf[: newline + 1]
                        if len(raw) + 1 > CODEMODE_MAX_BRIDGE_BYTES:
                            terminal = frame_error(
                                {
                                    "type": "frame_too_large",
                                    "message": (
                                        "child bridge frame exceeded "
                                        f"{CODEMODE_MAX_BRIDGE_BYTES} bytes"
                                    ),
                                }
                            )
                            break
                        frames += 1
                        if frames > max_frames:
                            terminal = frame_error(
                                _bridge_error("too many bridge frames")
                            )
                            break
                        frame, bridge_err = _decode_frame(raw)
                        if bridge_err is not None:
                            terminal = frame_error(bridge_err)
                            break
                        assert frame is not None
                        ftype = frame["type"]
                        if ftype == "call":
                            event = Event(
                                kind="call",
                                name=frame["name"],
                                args=frame["_args"],
                                call_id=frame["id"],
                            )
                            pending_calls.append(
                                (
                                    event,
                                    _completion_callback(frame["id"], enqueue),
                                )
                            )
                        elif ftype == "search":
                            event = Event(
                                kind="search",
                                name=frame["query"],
                                options=frame.get("_options"),
                                call_id=frame["id"],
                            )
                            search_result: Optional[CallResult] = None
                            if on_search is not None:
                                try:
                                    search_result = on_search(event)
                                except Exception as exc:
                                    search_result = CallResult(
                                        ok=False,
                                        error={
                                            "type": type(exc).__name__,
                                            "message": _scrub_text(str(exc)),
                                        },
                                        result_kind="search",
                                    )
                            if not isinstance(search_result, CallResult):
                                search_result = CallResult(
                                    ok=False,
                                    error=_bridge_error("no search supplied"),
                                    result_kind="search",
                                )
                            search_result.result_kind = "search"
                            search_result.call_id = frame["id"]
                            if not queue_frame(
                                _result_frame(frame["id"], search_result)
                            ):
                                terminal = frame_error(
                                    {
                                        "type": "frame_too_large",
                                        "message": "result bridge frame exceeded "
                                        + str(CODEMODE_MAX_BRIDGE_BYTES)
                                        + " bytes",
                                    }
                                )
                                break
                            if write_failed:
                                terminal = frame_error(
                                    _bridge_error("child stdin closed")
                                )
                                break
                        elif ftype == "describe":
                            # Metadata is synchronous on the coordinator
                            # thread: it never enters pending_calls or
                            # active_calls, consumes no credit, and is written
                            # directly through the nonblocking queue.
                            event = Event(
                                kind="describe",
                                name=frame["name"],
                                call_id=frame["id"],
                            )
                            description_result: Optional[CallResult] = None
                            if on_describe is not None:
                                try:
                                    description_result = on_describe(event)
                                except Exception as exc:
                                    description_result = CallResult(
                                        ok=False,
                                        error={
                                            "type": type(exc).__name__,
                                            "message": _scrub_text(str(exc)),
                                        },
                                        result_kind="describe",
                                    )
                            if not isinstance(description_result, CallResult):
                                description_result = CallResult(
                                    ok=False,
                                    error=_bridge_error("no description supplied"),
                                    result_kind="describe",
                                )
                            description_result.result_kind = "describe"
                            description_result.call_id = frame["id"]
                            if not queue_frame(
                                _result_frame(frame["id"], description_result)
                            ):
                                terminal = frame_error(
                                    {
                                        "type": "frame_too_large",
                                        "message": (
                                            "result bridge frame exceeded "
                                            f"{CODEMODE_MAX_BRIDGE_BYTES} bytes"
                                        ),
                                    }
                                )
                                break
                            if write_failed:
                                terminal = frame_error(
                                    _bridge_error("child stdin closed")
                                )
                                break
                        elif ftype == "done":
                            cancelled = state.is_cancelled()
                            terminal = Event(
                                kind="done",
                                value="" if cancelled else frame.get("value", ""),
                                has_value=(
                                    False
                                    if cancelled
                                    else bool(frame.get("has_value", False))
                                ),
                                error=None if cancelled else frame.get("_error"),
                                timed_out=state.is_timed_out(),
                                cancelled=cancelled,
                            )
                            break
                        elif ftype == "text":
                            yield Event(kind="text", value=frame["value"])
                        else:
                            state.set_rlimit_as(frame.get("rlimit_as"))
                    if terminal is not None:
                        break

            if terminal is None:
                terminal = self._eof_event(state)
            finished.set()
            yield terminal
        finally:
            finished.set()
            closing.set()
            try:
                os.write(wake_r, b"")
            except OSError:
                pass
            _close_pipe(wake_r, wake_w)
            try:
                sel.close()
            except Exception:
                pass
            _terminate(proc)
            try:
                stderr.seek(0)
                tail = stderr.read()
                if tail:
                    _log.warning("codemode child stderr: %s", tail.strip()[-2000:])
            except Exception:
                pass
            stderr.close()

    @staticmethod
    def _eof_event(state: RunState) -> Event:
        timed_out = state.is_timed_out()
        cancelled = state.is_cancelled() or timed_out
        return Event(
            kind="done",
            error=(
                None
                if cancelled
                else {"type": "ChildCrash", "message": "bridge closed before done"}
            ),
            timed_out=timed_out,
            cancelled=cancelled,
        )


def _completion_callback(call_id: str, enqueue: Any) -> Any:
    def callback(result: Optional[CallResult]) -> None:
        if result is None:
            result = CallResult(ok=False, error=_bridge_error("no result supplied"))
        result.call_id = call_id
        enqueue(call_id, result)

    return callback


def _read_fd(fd: Optional[int]) -> Optional[bytes]:
    if fd is None:
        return b""
    try:
        return os.read(fd, 65536)
    except BlockingIOError:
        return None
    except (OSError, ValueError):
        return b""


def _drain_fd(fd: int) -> None:
    while True:
        try:
            if not os.read(fd, 4096):
                return
        except (BlockingIOError, OSError, ValueError):
            return


def _close_pipe(read_fd: int, write_fd: int) -> None:
    for fd in (read_fd, write_fd):
        try:
            os.close(fd)
        except OSError:
            pass


def _watchdog_concurrent(
    proc: "subprocess.Popen[Any]",
    state: RunState,
    timeout_s: float,
    finished: threading.Event,
    wake: Any,
) -> None:
    if finished.wait(max(0.0, timeout_s)):
        return
    state.mark_timed_out()
    state.mark_cancelled("codemode timeout")
    _kill_group(proc)
    state.request_active_kills("codemode timeout")
    wake()


def _watchdog(
    proc: "subprocess.Popen[Any]",
    state: RunState,
    timeout_s: float,
    finished: threading.Event,
) -> None:
    if finished.wait(max(0.0, timeout_s)):
        return
    state.mark_timed_out()
    state.mark_cancelled("codemode timeout")
    _kill_group(proc)
    state.request_active_kills("codemode timeout")


def _kill_group(proc: "subprocess.Popen[Any]") -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), 9)
    except (ProcessLookupError, PermissionError):
        pass


def _wake_and_kill(proc: "subprocess.Popen[Any]") -> None:
    _kill_group(proc)
    for stream in (proc.stdin, proc.stdout):
        try:
            if stream is not None:
                stream.close()
        except (OSError, ValueError):
            pass


def _terminate(proc: "subprocess.Popen[Any]") -> None:
    _kill_group(proc)
    try:
        # Terminal-path cleanup target: <=1s, never the old 5s wait.
        proc.wait(timeout=1)
    except Exception:
        pass
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        try:
            if stream is not None:
                stream.close()
        except Exception:
            pass


def _read_line(proc: "subprocess.Popen[Any]") -> Optional[str]:
    """Legacy helper: read one newline-terminated frame as text.

    Raises ``ValueError`` (via ``_FrameTooLarge``/``_IncompleteFrame``) when the
    frame is oversized or truncated.
    """
    reader = _FrameReader(getattr(proc, "stdout", None), CODEMODE_MAX_BRIDGE_BYTES)
    raw = reader.read_frame()
    if raw is None:
        return None
    return raw.decode("utf-8", "replace")


def _write_frame(proc: "subprocess.Popen[Any]", obj: dict[str, Any]) -> bool:
    return _write_bytes(proc, _encode_frame(obj))


def _result_frame(call_id: str, result: CallResult) -> dict[str, Any]:
    frame_type = {
        "describe": "describe_result",
        "search": "search_result",
    }.get(result.result_kind, "result")
    if result.ok:
        return {
            "type": frame_type,
            "id": call_id,
            "ok": True,
            "payload": result.value,
        }
    return {
        "type": frame_type,
        "id": call_id,
        "ok": False,
        "error": result.error or {"type": "Host", "message": "call failed"},
    }
