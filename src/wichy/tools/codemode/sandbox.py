"""Sandbox seam for Code Mode.

The seam is an event iterator, not a callback: the ``codemode`` tool drives
``run()`` with ``next``/``send`` and owns dispatch, ids, the call counter, and
the in-flight id. The sandbox owns only the child process, the bridge, and the
watchdog.

Event stream from ``Sandbox.run``:
    Event("call", name=..., args=...)   -- tool must ``send(CallResult(...))`` back
    Event("text", value=...)            -- tool appends; ``send(None)`` / ``next``
    Event("done", value=..., error=..., timed_out=...)  -- terminal
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from typing import Any, Generator, Optional, Union, cast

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


@dataclass
class Event:
    kind: str  # "call" | "text" | "done"
    name: str = ""
    args: dict[str, Any] = field(default_factory=dict)
    value: str = ""
    has_value: bool = False
    error: Optional[dict[str, str]] = None
    timed_out: bool = False


@dataclass
class CallResult:
    ok: bool
    value: str = ""
    error: Optional[dict[str, str]] = None


@dataclass
class RunState:
    """One guarded slot the tool writes and the watchdog reads."""

    in_flight_id: Optional[str] = None
    timed_out: bool = False
    rlimit_as: Optional[int] = None
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def set_in_flight(self, call_id: Optional[str]) -> None:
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


class Sandbox:
    """Interface. ``run`` yields events; the caller sends ``CallResult`` back."""

    def run(
        self, code: str, table: list[str], limits: Limit, state: RunState
    ) -> Generator[Event, Any, None]:
        raise NotImplementedError


class NullSandbox(Sandbox):
    """Fails closed when enabled but no backend is wired."""

    def run(
        self, code: str, table: list[str], limits: Limit, state: RunState
    ) -> Generator[Event, Any, None]:
        yield Event(
            kind="done",
            error={"type": "SandboxUnavailable", "message": "no sandbox backend wired"},
        )


class QuickJsSandbox(Sandbox):
    """Spawns the standalone child and bridges JSON lines to it."""

    def _spawn(self, stderr: Any) -> Optional["subprocess.Popen[Any]"]:
        try:
            return subprocess.Popen(
                [sys.executable, _CHILD_PATH],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                start_new_session=True,
            )
        except Exception:
            return None

    def _register_process(self, proc: "subprocess.Popen[Any]") -> None:
        # Register the process so a user kill can reach the group.
        try:
            from wichy.tools.kill_registry import current_record

            record = current_record()
            if record is not None:
                record.set_process(proc)
        except Exception:
            pass

    def _parse_line(
        self, proc: "subprocess.Popen[Any]"
    ) -> tuple[Optional[dict[str, Any]], Optional[Event]]:
        """Read and decode one bridge line.

        Returns ``(frame, None)`` on success, ``(None, None)`` on EOF, and
        ``(None, error_event)`` when the line is oversized or malformed.
        """
        try:
            line = _read_line(proc)
        except ValueError:
            return None, Event(
                kind="done",
                error={"type": "Bridge", "message": "message exceeded size limit"},
            )
        if line is None:
            return None, None
        try:
            frame = json.loads(line)
        except json.JSONDecodeError:
            return None, Event(
                kind="done",
                error={"type": "Bridge", "message": "malformed bridge line"},
            )
        if not isinstance(frame, dict):
            return None, Event(
                kind="done",
                error={"type": "Bridge", "message": "non-object bridge frame"},
            )
        return frame, None

    def _frame_to_event(
        self, frame: dict[str, Any], state: RunState
    ) -> Optional[Event]:
        # stats is a required diagnostic (RLIMIT_AS visibility), not a yielded event.
        ftype = frame.get("type")
        if ftype == "stats":
            state.set_rlimit_as(frame.get("rlimit_as"))
            return None
        if ftype == "text":
            return Event(kind="text", value=str(frame.get("value", "")))
        return None

    def run(
        self, code: str, table: list[str], limits: Limit, state: RunState
    ) -> Generator[Event, Any, None]:
        stderr = tempfile.TemporaryFile(mode="w+", errors="replace")
        proc = self._spawn(stderr)
        if proc is None:
            stderr.close()
            yield Event(
                kind="done",
                error={"type": "ChildStart", "message": "spawn failed"},
            )
            return

        self._register_process(proc)

        finished = threading.Event()
        watchdog = threading.Thread(
            target=_watchdog,
            args=(proc, state, limits.timeout_s, finished),
            daemon=True,
        )
        watchdog.start()

        try:
            _write_frame(
                proc,
                {
                    "table": table,
                    "code": code,
                    "timeout_seconds": limits.timeout_s,
                    "max_output_chars": limits.max_output_chars,
                    "memory_bytes": CODEMODE_CHILD_MEMORY_BYTES,
                },
            )
            max_frames = limits.max_output_chars + limits.max_tool_calls + 16
            frames = 0
            while True:
                frames += 1
                if frames > max_frames:
                    finished.set()
                    yield Event(
                        kind="done",
                        error={"type": "Bridge", "message": "too many bridge frames"},
                    )
                    return
                frame, err_event = self._parse_line(proc)
                if err_event is not None:
                    finished.set()
                    yield err_event
                    return
                if frame is None:
                    break
                ftype = frame.get("type")
                if ftype == "call":
                    args = _parse_args(frame.get("args"))
                    result: Union[CallResult, None] = yield Event(
                        kind="call", name=str(frame.get("name", "")), args=args
                    )
                    if result is None:
                        result = CallResult(
                            ok=False,
                            error={"type": "Bridge", "message": "no result supplied"},
                        )
                    sent = _write_frame(
                        proc,
                        _result_frame(str(frame.get("id", "")), result),
                    )
                    if not sent:
                        break
                elif ftype == "done":
                    finished.set()
                    err = frame.get("error")
                    yield Event(
                        kind="done",
                        value=str(frame.get("value", "")),
                        has_value=bool(frame.get("has_value", False)),
                        error=err if isinstance(err, dict) else None,
                        timed_out=state.is_timed_out(),
                    )
                    return
                else:
                    event = self._frame_to_event(frame, state)
                    if event is not None:
                        yield event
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

        # EOF without a done frame: timeout, crash, or a broken bridge.
        yield Event(
            kind="done",
            error={"type": "ChildCrash", "message": "bridge closed before done"},
            timed_out=state.is_timed_out(),
        )


def _watchdog(
    proc: "subprocess.Popen[Any]",
    state: RunState,
    timeout_s: float,
    finished: threading.Event,
) -> None:
    if finished.wait(max(0.0, timeout_s)):
        return
    state.mark_timed_out()
    _kill_group(proc)
    in_flight = state.get_in_flight()
    if in_flight:
        try:
            from wichy.tools.kill_registry import request_kill

            request_kill(in_flight, "codemode timeout")
        except Exception:
            pass


def _kill_group(proc: "subprocess.Popen[Any]") -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), 9)
    except (ProcessLookupError, PermissionError):
        pass


def _terminate(proc: "subprocess.Popen[Any]") -> None:
    _kill_group(proc)
    try:
        proc.wait(timeout=5)
    except Exception:
        pass
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        try:
            if stream is not None:
                stream.close()
        except Exception:
            pass


def _read_line(proc: "subprocess.Popen[Any]") -> Optional[str]:
    if proc.stdout is None:
        return None
    try:
        line = proc.stdout.readline(CODEMODE_MAX_BRIDGE_BYTES + 1)
    except (ValueError, OSError):
        return None
    if not line:
        return None
    if len(line.encode("utf-8", "replace")) > CODEMODE_MAX_BRIDGE_BYTES:
        raise ValueError("bridge line exceeded limit")
    return cast(str, line)


def _write_frame(proc: "subprocess.Popen[Any]", obj: dict[str, Any]) -> bool:
    if proc.stdin is None:
        return False
    try:
        proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        proc.stdin.flush()
        return True
    except (BrokenPipeError, ValueError, OSError):
        return False


def _parse_args(raw: Any) -> dict[str, Any]:
    """Decode a call frame's args string; anything but an object becomes empty."""
    if not isinstance(raw, str):
        return {}
    try:
        args = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return {}
    return args if isinstance(args, dict) else {}


def _result_frame(call_id: str, result: CallResult) -> dict[str, Any]:
    if result.ok:
        return {"type": "result", "id": call_id, "ok": True, "payload": result.value}
    return {
        "type": "result",
        "id": call_id,
        "ok": False,
        "error": result.error or {"type": "Host", "message": "call failed"},
    }
