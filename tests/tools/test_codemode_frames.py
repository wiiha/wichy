"""Bridge frame accounting probes.

A frame is one JSON object encoded as UTF-8 plus one trailing newline. These
tests build the actual serialized bytes and exercise both directions of the
bridge at the exact limit and one byte over it, using control characters and
multibyte text.
"""

from __future__ import annotations

import io
import json
import os
from typing import Any, Callable, Iterator

import pytest

from wichy.tools.codemode.config import CODEMODE_MAX_BRIDGE_BYTES
from wichy.tools.codemode.sandbox import (
    CallResult,
    Event,
    Limit,
    QuickJsSandbox,
    RunState,
    _result_frame,
)

_PREFIX = "\u0001\t\u0000\u4e2d\u6587"


def _quickjs_available() -> bool:
    try:
        import quickjs  # noqa: F401

        return True
    except Exception:
        return False


real = pytest.mark.skipif(
    os.environ.get("WICHY_CODEMODE_REAL") == "0" or not _quickjs_available(),
    reason="real backend; install quickjs (or unset WICHY_CODEMODE_REAL=0)",
)


def _line(build: Callable[[str], dict[str, Any]], pad: str) -> str:
    return json.dumps(build(pad), ensure_ascii=False) + "\n"


def _exact_line(
    build: Callable[[str], dict[str, Any]], target_bytes: int
) -> tuple[str, str, dict[str, Any]]:
    """Return a serialized frame of exactly ``target_bytes`` UTF-8 bytes."""

    low, high = 0, target_bytes
    while low < high:
        mid = (low + high + 1) // 2
        size = len(_line(build, "A" * mid).encode("utf-8"))
        if size <= target_bytes:
            low = mid
        else:
            high = mid - 1
    pad = "A" * low
    text = _line(build, pad)
    assert len(text.encode("utf-8")) == target_bytes
    return text, _PREFIX + pad, build(_PREFIX + pad)


class _FakeProc:
    pid = 999999

    def __init__(self, data: str) -> None:
        self.stdout = io.StringIO(data)
        self.stdin = None
        self.stderr = None

    def poll(self) -> int:
        return 0


class _StubSandbox(QuickJsSandbox):
    def __init__(self, data: str) -> None:
        self._data = data

    def _spawn(self, stderr: Any) -> _FakeProc:
        return _FakeProc(self._data)

    def _register_process(self, proc: Any) -> None:
        pass


def _collect(gen: Iterator[Event]) -> list[Event]:
    return list(gen)


def _done_frame(pad: str) -> dict[str, Any]:
    return {
        "type": "done",
        "ok": True,
        "value": _PREFIX + pad,
        "has_value": True,
    }


def test_child_to_parent_exact_limit_frame_accepted():
    line, value, _ = _exact_line(_done_frame, CODEMODE_MAX_BRIDGE_BYTES)
    events = _collect(_StubSandbox(line).run("", [], Limit(1.0, 1000, 10), RunState()))
    done = events[-1]
    assert done.kind == "done"
    assert done.error is None
    assert done.has_value is True
    assert done.value == value


def test_child_to_parent_one_byte_over_rejected():
    line, _, _ = _exact_line(_done_frame, CODEMODE_MAX_BRIDGE_BYTES + 1)
    events = _collect(_StubSandbox(line).run("", [], Limit(1.0, 1000, 10), RunState()))
    done = events[-1]
    assert done.kind == "done"
    assert done.error is not None
    assert done.error["type"] == "frame_too_large"


def _result_build(pad: str) -> dict[str, Any]:
    return _result_frame("c1", CallResult(ok=True, value=_PREFIX + pad))


_EQUAL = (
    'const r = await tools.echo({value: "x"}); text(String(r.length)); return "ok";'
)


def _drive_result(sb: QuickJsSandbox, value: str) -> tuple[Event, list[str], int]:
    gen = sb.run(
        _EQUAL,
        ["echo"],
        Limit(60, CODEMODE_MAX_BRIDGE_BYTES, 1000),
        RunState(),
    )
    texts: list[str] = []
    calls = 0
    ev = next(gen)
    while ev.kind != "done":
        if ev.kind == "text":
            texts.append(ev.value)
            ev = next(gen)
        else:
            calls += 1
            ev = gen.send(CallResult(ok=True, value=value))
    return ev, texts, calls


@real
def test_parent_to_child_exact_limit_frame_accepted():
    _, value, _ = _exact_line(_result_build, CODEMODE_MAX_BRIDGE_BYTES)
    ev, texts, calls = _drive_result(QuickJsSandbox(), value)
    assert ev.error is None
    assert ev.value == "ok"
    assert texts == [str(len(value))]
    assert calls == 1


@real
def test_parent_to_child_one_byte_over_rejected():
    _, value, _ = _exact_line(_result_build, CODEMODE_MAX_BRIDGE_BYTES + 1)
    ev, texts, calls = _drive_result(QuickJsSandbox(), value)
    assert ev.error is not None
    assert ev.error["type"] == "frame_too_large"
    assert ev.has_value is False
    assert calls == 1


@real
def test_oversized_result_frame_cancels_active_call():
    _, value, _ = _exact_line(_result_build, CODEMODE_MAX_BRIDGE_BYTES + 64)
    ev, texts, calls = _drive_result(QuickJsSandbox(), value)
    # The in-flight call is admitted (one call frame) but must never become a
    # success after the oversized result frame; the run ends frame_too_large.
    assert calls == 1
    assert ev.error is not None
    assert ev.error["type"] == "frame_too_large"
    assert ev.has_value is False
    assert texts == []
