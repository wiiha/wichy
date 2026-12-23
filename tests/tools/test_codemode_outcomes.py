"""Structured run and call outcome probes.

The outer ``execute`` string must stay unchanged while the tool exposes one
structured outcome per run with a status for every contract value.
"""

from __future__ import annotations

import pytest

from wichy.tools.codemode.access import restore_final_tools, set_final_tools
from wichy.tools.codemode.sandbox import Event, RunState
from wichy.tools.codemode.tool import (
    CallStatus,
    CodeModeTool,
    RunStatus,
    build_run_outcome,
)

from codemode_fixtures import FakeSandbox, SimpleEchoTool, tool_set

_RUN_STATUSES = {
    "ok",
    "script_error",
    "timeout",
    "cancelled",
    "output_cap",
    "call_cap",
    "frame_too_large",
    "bridge_error",
    "child_crash",
    "sandbox_unavailable",
}

_CALL_STATUSES = {
    "ok",
    "tool_error",
    "unknown_tool",
    "host_fault",
    "cancelled",
    "timed_out",
}


def test_run_status_enum_matches_contract():

    assert {status.value for status in RunStatus} == _RUN_STATUSES


def test_call_status_enum_matches_contract():

    assert {status.value for status in CallStatus} == _CALL_STATUSES


def test_structured_outcome_retains_outer_string():
    sb = FakeSandbox(
        [Event(kind="text", value="hello")], final_value="world", has_value=True
    )
    tool = CodeModeTool(sandbox=sb)
    prev = set_final_tools(tool_set(SimpleEchoTool()))
    try:
        out = tool.execute(code="x")
    finally:
        restore_final_tools(prev)
    assert out == "hello\nworld"
    outcome = build_run_outcome(
        RunState(),
        Event(kind="done", value="world", has_value=True),
        {"admitted": 0, "cap": False},
        ["hello"],
        1.0,
    )
    assert outcome.status == "ok"


@pytest.mark.parametrize(
    ("event", "status"),
    [
        (Event(kind="done", error={"type": "Error", "message": "bad"}), "script_error"),
        (Event(kind="done", timed_out=True), "timeout"),
        (Event(kind="done", cancelled=True), "cancelled"),
        (
            Event(kind="done", error={"type": "OutputCap", "message": "large"}),
            "output_cap",
        ),
        (
            Event(kind="done", error={"type": "frame_too_large", "message": "large"}),
            "frame_too_large",
        ),
        (
            Event(kind="done", error={"type": "bridge_error", "message": "bad"}),
            "bridge_error",
        ),
        (
            Event(kind="done", error={"type": "ChildCrash", "message": "exit"}),
            "child_crash",
        ),
        (
            Event(
                kind="done", error={"type": "sandbox_unavailable", "message": "missing"}
            ),
            "sandbox_unavailable",
        ),
        (
            Event(kind="done", error={"type": "ImportError", "message": "missing"}),
            "sandbox_unavailable",
        ),
    ],
)
def test_run_outcome_maps_every_terminal_status(event, status):
    tool = CodeModeTool(sandbox=FakeSandbox([event]))
    prev = set_final_tools(tool_set(SimpleEchoTool()))
    try:
        out = tool.execute(code="x")
    finally:
        restore_final_tools(prev)
    outcome = build_run_outcome(
        RunState(), event, {"admitted": 0, "cap": False}, [], 1.0
    )
    assert outcome.status == status
    assert out.count("[error:") + out.count("[truncated:") + out.count("[limit:") == 1


def test_run_outcome_has_empty_and_null_values():
    for value in ("", None):
        tool = CodeModeTool(
            sandbox=FakeSandbox(
                [], final_value=value or "", has_value=value is not None
            )
        )
        prev = set_final_tools(tool_set(SimpleEchoTool()))
        try:
            assert tool.execute(code="x") == (value or "")
        finally:
            restore_final_tools(prev)
        outcome = build_run_outcome(
            RunState(),
            Event(kind="done", value=value or "", has_value=value is not None),
            {"admitted": 0, "cap": False},
            [],
            1.0,
        )
        assert outcome.final_value == value


def test_terminal_locks_call_summaries_against_late_success():

    state = RunState()
    state.admit_call("c1", "c1", "echo")
    state.set_terminal("cancelled", {"type": "Cancelled", "message": "stop"})
    state.resolve_call("c1", "ok")
    state.set_terminal("ok")
    assert state.terminal_status() == "cancelled"
    assert [call.status for call in state.call_summaries()] == ["cancelled"]
