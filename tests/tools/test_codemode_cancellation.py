"""Deterministic cancellation tests for Code Mode and generic tool records."""

from __future__ import annotations

import json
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
from wichy.tools.codemode.sandbox import Event
from wichy.tools.codemode.tool import RESERVED_SCRIPT_ARGUMENTS, CodeModeTool

from codemode_fixtures import EchoParams, FakeSandbox, tool_set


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


def test_kill_before_worker_thread_starts_prevents_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executed: list[bool] = []

    class SideEffectTool(BaseTool):
        name = "prestart_effect"
        description = "Records execution"
        parameters_model = EchoParams
        codemode = CodeModeAccess.YES

        def execute(self, *args: object, **kwargs: object) -> str:
            executed.append(True)
            return "ran"

    sb = FakeSandbox(
        [Event(kind="call", name="prestart_effect", args={})], final_value="done"
    )
    tool = CodeModeTool(sandbox=sb)
    previous_tools = set_final_tools(tool_set(SideEffectTool()))

    registrations: list[str] = []
    original_register = kill_registry.register_pending

    def counting_register(*args: object, **kwargs: object):
        registrations.append(str(args[0]))
        return original_register(*args, **kwargs)

    monkeypatch.setattr(kill_registry, "register_pending", counting_register)

    original_start = tool._start_worker
    captured: list[kill_registry.KillRecord] = []

    def start_after_kill(*args: object, **kwargs: object) -> None:
        record = kwargs.get("record", args[7] if len(args) > 7 else None)
        assert isinstance(record, kill_registry.KillRecord)
        # The record already exists and has no worker thread attached yet.
        assert record.thread is None
        captured.append(record)
        assert kill_registry.request_kill(record.tool_call_id, "pre-start stop") is True
        original_start(*args, **kwargs)

    monkeypatch.setattr(tool, "_start_worker", start_after_kill)
    try:
        out = tool.execute(code="x")
    finally:
        restore_final_tools(previous_tools)

    assert executed == []
    assert "pre-start stop" in out
    assert len(registrations) == 1
    assert len(captured) == 1
    assert kill_registry.get_record(captured[0].tool_call_id) is None


def test_nested_ownership_ignores_ambient_agent_stack() -> None:
    seen: list[str | None] = []

    class OwnerTool(BaseTool):
        name = "owner"
        description = "Records nested ownership"
        parameters_model = EchoParams
        codemode = CodeModeAccess.YES

        def execute(self, *args: object, **kwargs: object) -> str:
            record = kill_registry.current_record()
            seen.append(record.agent_id if record is not None else None)
            return "ok"

    sb = FakeSandbox([Event(kind="call", name="owner", args={})], final_value="done")
    tool = CodeModeTool(sandbox=sb)
    previous_tools = set_final_tools(tool_set(OwnerTool()))
    kill_registry.push_agent_id("ambient-task")
    try:
        out = tool.execute(code="x")
    finally:
        kill_registry.pop_agent_id()
        restore_final_tools(previous_tools)
    assert out == "done"
    assert seen == ["root"]


def test_nested_ownership_comes_from_enclosing_record() -> None:
    seen: list[str | None] = []

    class OwnerTool(BaseTool):
        name = "nested_owner"
        description = "Records nested ownership"
        parameters_model = EchoParams
        codemode = CodeModeAccess.YES

        def execute(self, *args: object, **kwargs: object) -> str:
            record = kill_registry.current_record()
            seen.append(record.agent_id if record is not None else None)
            return "ok"

    outer_id = kill_registry.generate_tool_call_id()
    outer = kill_registry.register(outer_id, "codemode", {}, agent_id="task-abc")
    previous_record = kill_registry.current_record()
    kill_registry.set_current_record(outer)
    sb = FakeSandbox(
        [Event(kind="call", name="nested_owner", args={})], final_value="done"
    )
    tool = CodeModeTool(sandbox=sb)
    previous_tools = set_final_tools(tool_set(OwnerTool()))
    kill_registry.push_agent_id("other-ambient")
    try:
        out = tool.execute(code="x")
    finally:
        kill_registry.pop_agent_id()
        kill_registry.set_current_record(previous_record)
        kill_registry.finish_call(outer_id, expected_record=outer)
        restore_final_tools(previous_tools)
    assert out == "done"
    assert seen == ["task-abc"]


@real
def test_real_script_rejects_every_reserved_key_without_records_or_credits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []

    class CountingEchoTool(BaseTool):
        name = "echo_reserved"
        description = "Counts nested executions"
        parameters_model = EchoParams
        codemode = CodeModeAccess.YES

        def execute(self, *args: object, **kwargs: object) -> str:
            calls.append(dict(kwargs))
            return str(kwargs.get("value", ""))

    tool_obj = CountingEchoTool()
    tool = CodeModeTool()
    previous_tools = set_final_tools(tool_set(tool_obj))
    keys = sorted(RESERVED_SCRIPT_ARGUMENTS)
    code = (
        f"const keys = {json.dumps(keys)};"
        "const lines = [];"
        "for (const key of keys) {"
        "  const args = {value: 'forged'}; args[key] = 'forged';"
        "  try { await tools.echo_reserved(args); lines.push(key + '=EXECUTED'); }"
        "  catch (e) { lines.push(key + '=' + String(e && e.message)); }"
        "}"
        "lines.push('final=' + await tools.echo_reserved({value: 'final'}));"
        "text(lines.join('|'));"
        "return 'done';"
    )
    registrations: list[str] = []
    original_register = kill_registry.register_pending

    def counting_register(*args: object, **kwargs: object):
        registrations.append(str(args[0]))
        return original_register(*args, **kwargs)

    monkeypatch.setattr(kill_registry, "register_pending", counting_register)
    monkeypatch.setattr("wichy.tools.codemode.tool.CODEMODE_MAX_TOOL_CALLS", 1)
    try:
        out = tool.execute(code=code, timeout=20)
    finally:
        restore_final_tools(previous_tools)

    lines = out.split("|")
    assert len(lines) == len(keys) + 1
    for key, line in zip(keys, lines):
        assert line.startswith(f"{key}=")
        assert "EXECUTED" not in line
        assert "reserved argument" in line
        assert key in line
    assert lines[-1] == "final=final\ndone"
    assert calls == [{"value": "final"}]
    assert len(registrations) == 1
    assert kill_registry.list_in_flight() == []
