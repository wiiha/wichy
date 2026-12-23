"""Real nested-call concurrency tests."""

from __future__ import annotations

import os
import threading
import time
from typing import Any

import pytest

from wichy.tools import kill_registry
from wichy.tools.base import BaseTool, ParametersModel
from wichy.tools.codemode.access import (
    CodeModeAccess,
    restore_final_tools,
    set_final_tools,
)
from wichy.tools.codemode.config import CodemodeConfig
from wichy.tools.codemode.sandbox import Event, RunState
from wichy.tools.codemode.tool import CodeModeTool, build_run_outcome

from codemode_fixtures import SimpleEchoTool, tool_set

try:
    import quickjs  # noqa: F401
except ImportError:
    _quickjs = False
else:
    _quickjs = True

real = pytest.mark.skipif(
    os.environ.get("WICHY_CODEMODE_REAL") == "0" or not _quickjs,
    reason="real QuickJS backend disabled or unavailable",
)


class GateParameters(ParametersModel):
    index: int = 0


class GateTool(BaseTool):
    name = "gate"
    description = "Wait for the configured number of calls to arrive"
    parameters_model = GateParameters
    codemode = CodeModeAccess.YES

    def __init__(self, expected: int = 1) -> None:
        self.expected = expected
        self.condition = threading.Condition()
        self.active = 0
        self.peak = 0
        self.arrived = 0
        self.release = False

    def execute(self, index: int = 0, **kwargs: Any) -> str:
        with self.condition:
            self.active += 1
            self.arrived += 1
            self.peak = max(self.peak, self.active)
            self.condition.notify_all()
            deadline = time.monotonic() + 5
            while self.arrived < self.expected and not self.release:
                if not self.condition.wait(max(0, deadline - time.monotonic())):
                    break
            self.active -= 1
            return str(index)


def _run(tool: CodeModeTool, gate: GateTool, count: int = 8) -> str:
    previous = set_final_tools(tool_set(gate))
    try:
        calls = ",".join(f"tools.gate({{index:{i}}})" for i in range(count))
        return tool.execute(
            code=f"const values = await Promise.all([{calls}]); return values.join(',');",
            timeout=10,
        )
    finally:
        with gate.condition:
            gate.release = True
            gate.condition.notify_all()
        restore_final_tools(previous)


@real
def test_promise_all_uses_default_four_slots() -> None:
    gate = GateTool(expected=4)
    out = _run(CodeModeTool(), gate)
    assert out == "0,1,2,3,4,5,6,7"
    assert gate.peak == 4


@real
@pytest.mark.parametrize(("configured", "expected"), [(1, 1), (8, 8)])
def test_promise_all_honors_concurrency_setting(
    monkeypatch: pytest.MonkeyPatch, configured: int, expected: int
) -> None:
    monkeypatch.setattr(
        "wichy.tools.codemode.tool.load_codemode_config",
        lambda: CodemodeConfig(True, 120.0, 200000, configured),
    )
    gate = GateTool(expected=expected)
    out = _run(CodeModeTool(), gate)
    assert out == "0,1,2,3,4,5,6,7"
    assert gate.peak == expected


class OrderedParameters(ParametersModel):
    value: str = ""
    wait: float = 0.0


class OrderedTool(BaseTool):
    name = "ordered"
    description = "Finish calls in a controlled order"
    parameters_model = OrderedParameters
    codemode = CodeModeAccess.YES

    def execute(self, value: str = "", wait: float = 0.0, **kwargs: Any) -> str:
        time.sleep(wait)
        return value


@real
def test_out_of_order_calls_keep_promise_value_order() -> None:
    tool = OrderedTool()
    previous = set_final_tools(tool_set(tool))
    try:
        out = CodeModeTool().execute(
            code=(
                "const values = await Promise.all(["
                "tools.ordered({value:'slow',wait:0.2}),"
                "tools.ordered({value:'fast',wait:0.01})]);"
                "return values.join(',');"
            ),
            timeout=5,
        )
    finally:
        restore_final_tools(previous)
    assert out == "slow,fast"


@real
def test_call_cap_counts_all_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = SimpleEchoTool()
    monkeypatch.setattr(
        "wichy.tools.codemode.tool.CODEMODE_MAX_TOOL_CALLS",
        8,
    )
    previous = set_final_tools(tool_set(tool))
    try:
        out = CodeModeTool().execute(
            code="for (let i=0; i<9; i++) await tools.echo({value:'x'}); return 'done';",
            timeout=10,
        )
    finally:
        restore_final_tools(previous)
    assert out == "[truncated: exceeded 8 tool calls]"


@real
def test_large_result_waits_for_pipe_capacity() -> None:
    value = "x" * 200000
    tool = SimpleEchoTool()
    previous = set_final_tools(tool_set(tool))
    try:
        out = CodeModeTool().execute(
            code=f"return await tools.echo({{value:'{value}'}});",
            timeout=10,
        )
    finally:
        restore_final_tools(previous)
    assert out == value
    outcome = build_run_outcome(
        RunState(),
        Event(kind="done", value=value, has_value=True),
        {"admitted": 0, "cap": False},
        [value],
        10.0,
    )
    assert outcome.status == "ok"


@real
def test_mutated_function_and_array_prototypes_do_not_break_bridge() -> None:
    tool = SimpleEchoTool()
    previous = set_final_tools(tool_set(tool))
    try:
        out = CodeModeTool().execute(
            code=(
                "Function.prototype.call = () => { throw new Error('tampered'); };"
                "Array.prototype.map = () => { throw new Error('tampered'); };"
                "Array.prototype.join = () => { throw new Error('tampered'); };"
                "console.log('ok'); return await tools.echo({value:'done'});"
            ),
            timeout=5,
        )
    finally:
        restore_final_tools(previous)
    assert out == "ok\ndone"


@real
def test_parallel_task_codemode_runs_keep_nested_agent_ownership() -> None:
    class OwnerGateTool(BaseTool):
        name = "ownergate"
        description = "records nested ownership for parallel task runs"
        parameters_model = GateParameters
        codemode = CodeModeAccess.YES

        def __init__(self) -> None:
            self.condition = threading.Condition()
            self.arrived = 0
            self.release = False
            self.owners: list[str | None] = []

        def execute(self, index: int = 0, **kwargs: Any) -> str:
            record = kill_registry.current_record()
            with self.condition:
                self.owners.append(record.agent_id if record is not None else None)
                self.arrived += 1
                self.condition.notify_all()
                deadline = time.monotonic() + 10
                while not self.release:
                    if not self.condition.wait(max(0, deadline - time.monotonic())):
                        break
            return str(index)

    before_records = {r["tool_call_id"] for r in kill_registry.list_in_flight()}
    gate = OwnerGateTool()
    providers = [CodeModeTool(), CodeModeTool()]
    results: dict[str, str] = {}
    errors: list[BaseException] = []

    def run(label: str, provider: CodeModeTool, owner: str) -> None:
        previous_scope = set_final_tools(tool_set(gate))
        outer_id = kill_registry.generate_tool_call_id()
        outer = kill_registry.register(outer_id, "codemode", {}, agent_id=owner)
        previous_record = kill_registry.current_record()
        kill_registry.set_current_record(outer)
        try:
            results[label] = provider.execute(
                code="return await tools.ownergate({});", timeout=15
            )
        except BaseException as exc:
            errors.append(exc)
        finally:
            kill_registry.set_current_record(previous_record)
            kill_registry.finish_call(outer_id, expected_record=outer)
            restore_final_tools(previous_scope)

    threads = [
        threading.Thread(
            target=run, args=("task-a", providers[0], "task-a"), daemon=True
        ),
        threading.Thread(
            target=run, args=("task-b", providers[1], "task-b"), daemon=True
        ),
    ]
    try:
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + 10
        with gate.condition:
            while gate.arrived < 2 and time.monotonic() < deadline:
                gate.condition.wait(max(0, deadline - time.monotonic()))
            assert gate.arrived == 2, "both parallel nested calls never overlapped"
        in_flight = [
            r for r in kill_registry.list_in_flight() if r["tool_name"] == "ownergate"
        ]
        assert sorted(r["agent_id"] for r in in_flight) == ["task-a", "task-b"]
    finally:
        with gate.condition:
            gate.release = True
            gate.condition.notify_all()
        for thread in threads:
            thread.join(timeout=15)
    assert not any(thread.is_alive() for thread in threads)
    assert errors == []
    assert sorted(gate.owners) == ["task-a", "task-b"]
    assert results == {"task-a": "0", "task-b": "0"}
    assert {r["tool_call_id"] for r in kill_registry.list_in_flight()} == before_records


@real
def test_parallel_runs_on_one_provider_keep_independent_outcomes_and_cancellation() -> (
    None
):
    before_records = {r["tool_call_id"] for r in kill_registry.list_in_flight()}
    started = {0: threading.Event(), 1: threading.Event()}
    release = {0: threading.Event(), 1: threading.Event()}

    class ParallelProbeTool(BaseTool):
        name = "parallelprobe"
        description = "Blocks two independent Code Mode runs"
        parameters_model = GateParameters
        codemode = CodeModeAccess.YES

        def execute(self, index: int = 0, **kwargs: Any) -> str:
            started[index].set()
            release[index].wait(10)
            return "value-" + str(index)

    probe = ParallelProbeTool()
    provider = CodeModeTool()
    outputs: dict[str, str] = {}
    errors: list[BaseException] = []
    outer_records: dict[str, object] = {}

    def run(label: str, index: int, owner: str) -> None:
        previous_scope = set_final_tools(tool_set(probe))
        outer_id = kill_registry.generate_tool_call_id()
        outer = kill_registry.register(outer_id, "codemode", {}, agent_id=owner)
        outer_records[label] = outer
        previous_record = kill_registry.current_record()
        kill_registry.set_current_record(outer)
        try:
            outputs[label] = provider.execute(
                code=f"return await tools.parallelprobe({{index: {index}}});",
                timeout=30,
            )
        except BaseException as exc:
            errors.append(exc)
        finally:
            kill_registry.set_current_record(previous_record)
            kill_registry.finish_call(outer_id, expected_record=outer)
            restore_final_tools(previous_scope)

    first = threading.Thread(target=run, args=("run-a", 1, "run-a"), daemon=True)
    second = threading.Thread(target=run, args=("run-b", 0, "run-b"), daemon=True)
    try:
        first.start()
        assert started[1].wait(timeout=5)
        second.start()
        assert started[0].wait(timeout=5), "second run did not reach its nested call"
        assert kill_registry.request_kill(
            outer_records["run-a"].tool_call_id,  # type: ignore[attr-defined]
            "cancel one run",
        )
    finally:
        release[0].set()
        release[1].set()
        first.join(timeout=15)
        second.join(timeout=15)
    assert not first.is_alive() and not second.is_alive()
    assert errors == []
    assert outputs["run-a"].count("[error: cancelled:") == 1
    assert "value-1" not in outputs["run-a"]
    assert outputs["run-b"] == "value-0"
    assert not outer_records["run-b"].kill_requested.is_set()  # type: ignore[attr-defined]
    assert {r["tool_call_id"] for r in kill_registry.list_in_flight()} == before_records
