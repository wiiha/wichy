"""Tests for the ``codemode`` tool (Increment 1a): dispatch, coercion, offload."""

from __future__ import annotations

import os

import pytest

from wichy.tools.codemode.access import (
    CodeModeAccess,
    restore_final_tools,
    set_final_tools,
)
from wichy.tools.codemode.sandbox import Event, RunState
from wichy.tools.codemode.tool import CodeModeTool

from codemode_fixtures import (
    EchoParams,
    ErrorTool,
    FakeSandbox,
    NoAccessTool,
    SimpleEchoTool,
    tool_set,
)

real = pytest.mark.skipif(
    os.environ.get("WICHY_CODEMODE_REAL") != "1", reason="real backend"
)


def test_text_and_final_value_join():
    sb = FakeSandbox(
        [Event(kind="text", value="first"), Event(kind="text", value="second")],
        final_value="returned",
    )
    tool = CodeModeTool(sandbox=sb)
    prev = set_final_tools(tool_set(SimpleEchoTool()))
    try:
        out = tool.execute(code="x")
    finally:
        restore_final_tools(prev)
    assert out == "first\nsecond\nreturned"


def test_dispatch_coerces_none_to_empty():
    """The dispatch seam coerces None to an empty string even though BaseTool blocks it."""
    from wichy.tools.base import BaseTool

    class NoneReturning(BaseTool):
        name = "none_returning"
        description = "returns None from validate_and_execute"
        parameters_model = EchoParams
        codemode = CodeModeAccess.YES

        def execute(self, *args, **kwargs):
            return ""

        def validate_and_execute(self, **kwargs):  # bypass base, return None
            return None  # type: ignore[return-value]

    tool = CodeModeTool(sandbox=FakeSandbox([], final_value=""))
    result = tool._dispatch(
        {"none_returning": NoneReturning()},
        Event(kind="call", name="none_returning", args={}),
        "root",
        RunState(),
    )
    assert result.ok is True
    assert result.value == ""


def test_nested_error_resolves_ok_true():
    sb = FakeSandbox([Event(kind="call", name="errors", args={})], final_value="v")
    tool = CodeModeTool(sandbox=sb)
    prev = set_final_tools(tool_set(ErrorTool()))
    try:
        out = tool.execute(code="x")
    finally:
        restore_final_tools(prev)
    assert sb.received[-1].ok is True
    assert sb.received[-1].value == "error: it failed"
    assert out == "v"


def test_unknown_tool_is_host_fault():
    sb = FakeSandbox([Event(kind="call", name="nope", args={})], final_value="v")
    tool = CodeModeTool(sandbox=sb)
    prev = set_final_tools(tool_set(SimpleEchoTool()))
    try:
        tool.execute(code="x")
    finally:
        restore_final_tools(prev)
    assert sb.received[-1].ok is False
    assert sb.received[-1].error["type"] == "UnknownTool"


def test_no_access_tool_absent_from_table():
    sb = FakeSandbox([Event(kind="call", name="secret", args={})], final_value="v")
    tool = CodeModeTool(sandbox=sb)
    prev = set_final_tools(tool_set(NoAccessTool()))
    try:
        tool.execute(code="x")
    finally:
        restore_final_tools(prev)
    # secret is NO, so it is not in the table and the call is a host fault.
    assert sb.received[-1].ok is False
    assert sb.received[-1].error["type"] == "UnknownTool"


def test_codemode_excluded_from_own_table():
    tool = CodeModeTool(sandbox=FakeSandbox([], final_value=""))
    prev = set_final_tools(tool_set(tool, SimpleEchoTool()))
    try:
        table = tool._script_table()
    finally:
        restore_final_tools(prev)
    names = [t.name for t in table]
    assert "codemode" not in names
    assert "echo" in names


def test_fanout_cap_fails_run():
    events = [Event(kind="call", name="echo", args={"value": "x"}) for _ in range(1005)]
    sb = FakeSandbox(events, final_value="v")
    tool = CodeModeTool(sandbox=sb)
    prev = set_final_tools(tool_set(SimpleEchoTool()))
    try:
        out = tool.execute(code="x")
    finally:
        restore_final_tools(prev)
    assert "exceeded 1000 tool calls" in out
    assert len(sb.received) == 1000


def test_output_cap():
    sb = FakeSandbox([Event(kind="text", value="A" * 300000)], final_value="")
    tool = CodeModeTool(sandbox=sb)
    prev = set_final_tools(tool_set(SimpleEchoTool()))
    try:
        out = tool.execute(code="x")
    finally:
        restore_final_tools(prev)
    assert len(out) < 300000
    assert out.endswith("chars]")


@real
def test_tools_call_available_real():
    from wichy.tools.codemode.sandbox import QuickJsSandbox, Limit, CallResult

    sb = QuickJsSandbox()
    st = RunState()
    gen = sb.run(
        'const r = await tools.call("my-tool", {a: 1}); return r;',
        ["echo"],
        Limit(10, 200000, 1000),
        st,
    )
    ev = next(gen)
    seen = None
    while ev.kind != "done":
        if ev.kind == "call":
            seen = (ev.name, ev.args)
            ev = gen.send(CallResult(ok=True, value="ok"))
        else:
            ev = next(gen)
    assert seen == ("my-tool", {"a": 1})
    assert ev.value == "ok"


def test_offload_redacts_code():
    # Store plumbing deliberately omitted; the redaction override is the contract.
    from wichy.tools.codemode.tool import CodeModeTool

    t = CodeModeTool(sandbox=FakeSandbox([], final_value=""))
    out = t._offload_input_args({"code": "SECRET_SCRIPT_BODY", "timeout": 5})
    assert out["code"] == "<18 chars of script>"
    assert out["timeout"] == 5
    assert "SECRET_SCRIPT_BODY" not in str(out)


def test_host_fault_message_has_no_path():
    from wichy.tools.base import BaseTool
    from wichy.tools.codemode.access import CodeModeAccess
    from codemode_fixtures import EchoParams, FakeSandbox

    class Boom(BaseTool):
        name = "boom"
        description = "raises with a path"
        parameters_model = EchoParams
        codemode = CodeModeAccess.YES

        def execute(self, *a, **k):
            return ""

        def validate_and_execute(self, **kw):
            raise ValueError("failed opening /home/secret/dir/file.txt")

    tool = CodeModeTool(sandbox=FakeSandbox([], final_value=""))
    r = tool._dispatch(
        {"boom": Boom()}, Event(kind="call", name="boom", args={}), "root", RunState()
    )
    assert r.ok is False
    assert "/home/secret" not in r.error["message"]
    assert r.error["type"] == "ValueError"


def test_nested_large_result_not_offloaded():
    """A nested call returns the full result even when the tool opts into offload."""
    from wichy.tools.base import BaseTool
    from wichy.tools.codemode.access import CodeModeAccess
    from codemode_fixtures import EchoParams, FakeSandbox

    big = "Z" * 50000

    class BigOffloadTool(BaseTool):
        name = "big_offload"
        description = "returns a large string"
        parameters_model = EchoParams
        codemode = CodeModeAccess.YES
        enable_result_offload = True

        def execute(self, *args, **kwargs):
            return big

    sb = FakeSandbox([Event(kind="call", name="big_offload", args={})], final_value="")
    tool = CodeModeTool(sandbox=sb)
    prev = set_final_tools(tool_set(BigOffloadTool()))
    try:
        tool.execute(code="x")
    finally:
        restore_final_tools(prev)
    assert sb.received[-1].ok is True
    assert sb.received[-1].value == big
    assert "[RESULT_OFFLOADED]" not in sb.received[-1].value


def test_unknown_tool_call_rejects_and_named_identifier_is_not_callable():
    """Matches the tip: tools.call rejects, tools.<missing> is not a function."""
    tool = CodeModeTool()
    prev = set_final_tools(tool_set(SimpleEchoTool()))
    try:
        out = tool.execute(
            code=(
                "text(JSON.stringify(Object.keys(tools)));"
                "text(String(Object.isFrozen(tools)));"
                'try { await tools.call("nope", {}); }'
                'catch (e) { text("call-reject"); }'
                "try { await tools.missing({}); }"
                'catch (e) { text("id-type:" + e.name); }'
            )
        )
    finally:
        restore_final_tools(prev)
    assert '"echo"' in out and '"call"' in out
    assert "true" in out
    assert "call-reject" in out
    assert "id-type:TypeError" in out


def test_enabled_native_tools_are_script_callable():
    """Tier-1/2 native tools are YES; note/write/exec tools stay NO or absent."""
    from wichy.tools.codemode.access import CodeModeAccess
    from wichy.tool_manager import ToolManager

    tools = {t.name: t for t in ToolManager().instantiate_all()}
    enabled = {
        "glob",
        "read_file",
        "search_in_files",
        "list_files",
        "duckdb_schema",
        "duckdb_status",
        "duckdb_query",
        "chart_info",
        "web_search",
        "web_fetch",
        "todo",
    }
    for name in enabled:
        assert tools[name].codemode is CodeModeAccess.YES, name
    for name in ("bash", "write_file", "read_note", "task", "ask_user_question"):
        assert tools[name].codemode is CodeModeAccess.NO, name
