"""Real nested-call concurrency tests."""

from __future__ import annotations

import os
import threading
import time
from typing import Any

import pytest

from wichy.tools.base import BaseTool, ParametersModel
from wichy.tools.codemode.access import (
    CodeModeAccess,
    restore_final_tools,
    set_final_tools,
)
from wichy.tools.codemode.config import CodemodeConfig
from wichy.tools.codemode.tool import CodeModeTool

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
    assert CodeModeTool().last_run_outcome.status == "ok"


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
