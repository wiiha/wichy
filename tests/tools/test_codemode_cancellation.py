"""Deterministic cancellation tests for Code Mode and generic tool records."""

from __future__ import annotations

import os
import threading
import time
from typing import Iterator

import pytest

from wichy.tools import kill_registry
from wichy.tools.base import BaseTool, ParametersModel
from wichy.tools.codemode.access import (
    CodeModeAccess,
    restore_final_tools,
    set_final_tools,
)
from wichy.tools.codemode.tool import CodeModeTool

from codemode_fixtures import EchoParams, tool_set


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


@pytest.fixture(autouse=True)
def _clean_registry() -> Iterator[None]:
    kill_registry._reset_for_tests()
    yield
    kill_registry._reset_for_tests()


class _EmptyParams(ParametersModel):
    pass


class _BlockingTool(BaseTool):
    name = "blocker"
    description = "Blocks until released"
    parameters_model = EchoParams
    codemode = CodeModeAccess.YES

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.call_id: str | None = None

    def execute(self, *args: object, **kwargs: object) -> str:
        record = kill_registry.current_record()
        if record is not None:
            self.call_id = record.tool_call_id
        self.entered.set()
        self.release.wait(5.0)
        return "late output"


def _wait_record_removed(call_id: str) -> None:
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if kill_registry.get_record(call_id) is None:
            return
        threading.Event().wait(0.01)
    assert kill_registry.get_record(call_id) is None


def test_pre_registered_kill_prevents_body_and_attach_fails() -> None:
    executed: list[bool] = []

    class SideEffectTool(BaseTool):
        name = "side_effect"
        description = "Records execution"
        parameters_model = _EmptyParams

        def execute(self, *args: object, **kwargs: object) -> str:
            executed.append(True)
            return "ran"

    call_id = kill_registry.generate_tool_call_id()
    record = kill_registry.register_pending(call_id, "side_effect", {})
    assert kill_registry.request_kill(call_id, "user stop") is True
    worker = threading.Thread(target=lambda: None)
    assert kill_registry.attach_thread(record, worker) is False

    out = SideEffectTool().validate_and_execute(_registry_record=record)
    assert executed == []
    assert "killed" in out.lower()
    assert kill_registry.get_record(call_id) is None


def test_stale_finish_cannot_remove_replacement_record() -> None:
    call_id = kill_registry.generate_tool_call_id()
    old = kill_registry.register_pending(call_id, "echo", {})
    new = kill_registry.register(call_id, "echo", {})
    kill_registry.finish_call(call_id, expected_record=old)
    assert kill_registry.get_record(call_id) is new
    kill_registry.finish_call(call_id, expected_record=new)
    assert kill_registry.get_record(call_id) is None


def test_late_outer_attach_fires_and_stale_detach_is_noop() -> None:
    call_id = kill_registry.generate_tool_call_id()
    record = kill_registry.register_pending(call_id, "echo", {})
    kill_registry.request_kill(call_id, "stop")
    first_calls: list[str | None] = []

    def first(reason: str | None) -> None:
        first_calls.append(reason)
        assert kill_registry.get_record(call_id) is record

    kill_registry.attach_outer_cancel(record, first)
    assert first_calls == ["stop"]

    def second(reason: str | None) -> None:
        pass

    kill_registry.attach_outer_cancel(record, second)
    kill_registry.detach_outer_cancel(record, first)
    assert record.outer_run_cancel is second
    kill_registry.detach_outer_cancel(record, second)
    assert record.outer_run_cancel is None


def test_pending_kill_does_not_raise_and_worker_gets_identity() -> None:
    call_id = kill_registry.generate_tool_call_id()
    pending = kill_registry.register_pending(call_id, "echo", {})
    kill_registry.request_kill(call_id, "stop")
    threading.Event().wait(0.2)
    assert pending.thread is None
    assert pending.thread_ident == 0

    other_id = kill_registry.generate_tool_call_id()
    record = kill_registry.register_pending(other_id, "echo", {})
    info: dict[str, object] = {}

    def worker_body() -> None:
        current = threading.current_thread()
        info["attached"] = kill_registry.attach_thread(record, current)
        info["same_thread"] = record.thread is current
        info["ident"] = record.thread_ident

    worker = threading.Thread(target=worker_body, daemon=True)
    worker.start()
    worker.join(2.0)
    assert info == {
        "attached": True,
        "same_thread": True,
        "ident": worker.ident,
    }
    kill_registry.finish_call(other_id, expected_record=record)


@real
def test_real_codemode_blocking_tool_timeout() -> None:
    blocker = _BlockingTool()
    tool = CodeModeTool()
    previous_tools = set_final_tools(tool_set(blocker))
    call_id: str | None = None
    try:
        started = time.monotonic()
        out = tool.execute(
            code="text(await tools.blocker({})); return 'done';", timeout=1.0
        )
        elapsed = time.monotonic() - started
        assert blocker.entered.is_set()
        call_id = blocker.call_id
        assert call_id is not None
        assert elapsed < 2.5
        assert out.count("timeout after") == 1
        assert "late output" not in out
        live = kill_registry.get_record(call_id)
        assert live is not None
        assert live.kill_requested.is_set()
    finally:
        blocker.release.set()
        restore_final_tools(previous_tools)
    assert call_id is not None
    _wait_record_removed(call_id)


@real
def test_real_outer_kill_cancels_active_nested_call() -> None:
    blocker = _BlockingTool()
    outer_id = kill_registry.generate_tool_call_id()
    previous_tools = set_final_tools(tool_set(blocker))
    tool = CodeModeTool()
    tool._tools = tool_set(blocker)
    result: dict[str, str] = {}
    outer_box: list[kill_registry.KillRecord] = []

    def run() -> None:
        outer = kill_registry.register(outer_id, "codemode", {})
        outer_box.append(outer)
        previous_record = kill_registry.current_record()
        previous_thread_tools = set_final_tools(tool_set(blocker))
        kill_registry.set_current_record(outer)
        try:
            result["out"] = tool.execute(
                code="text(await tools.blocker({})); return 'done';", timeout=30
            )
        finally:
            kill_registry.set_current_record(previous_record)
            restore_final_tools(previous_thread_tools)

    thread = threading.Thread(target=run, daemon=True)
    try:
        thread.start()
        assert blocker.entered.wait(2.0)
        assert kill_registry.request_kill(outer_id, "user stop") is True
        thread.join(3.0)
        assert not thread.is_alive()
        assert result["out"].count("[error: cancelled:") == 1
        assert blocker.call_id is not None
        nested = kill_registry.get_record(blocker.call_id)
        assert nested is not None
        assert nested.kill_requested.is_set()
    finally:
        blocker.release.set()
        if outer_box:
            kill_registry.finish_call(outer_id, expected_record=outer_box[0])
        restore_final_tools(previous_tools)
    thread.join(3.0)
    if blocker.call_id is not None:
        _wait_record_removed(blocker.call_id)
