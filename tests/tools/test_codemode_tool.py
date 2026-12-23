"""Tests for the ``codemode`` tool (Increment 1a): dispatch, coercion, offload."""

from __future__ import annotations

import json
import os
import re

import pytest

from wichy.tool_manager import ToolManager
from wichy.tools import kill_registry
from wichy.tools.base import BaseTool
from wichy.tools.codemode import access
from wichy.tools.codemode import tool as codemode_tool
from wichy.tools.codemode.access import (
    CodeModeAccess,
    build_scope,
    current_scope,
    restore_final_tools,
    script_table,
    server_execution_active,
    server_execution_scope,
    set_final_tools,
)
from wichy.tools.codemode.config import CodemodeConfig
from wichy.tools.codemode.discovery import build_script_catalog
from wichy.tools.codemode.sandbox import (
    CallResult,
    Event,
    Limit,
    NullSandbox,
    QuickJsSandbox,
    RunState,
)
from wichy.tools.codemode.tool import CodeModeTool, build_run_outcome, script_entries
from wichy.tools.helpers import get_tool_definitions

from codemode_fixtures import (
    CountingDescribeTool,
    EchoParams,
    ErrorTool,
    FakeSandbox,
    NoAccessTool,
    SimpleEchoTool,
    tool_set,
)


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


def test_large_output_returned_whole_for_offload():
    sb = FakeSandbox([Event(kind="text", value="A" * 300000)], final_value="")
    tool = CodeModeTool(sandbox=sb)
    prev = set_final_tools(tool_set(SimpleEchoTool()))
    try:
        out = tool.execute(code="x")
    finally:
        restore_final_tools(prev)
    assert out.count("A") == 300000
    assert "[truncated" not in out


def test_output_cap_marker_appended():
    sb = FakeSandbox(
        [
            Event(kind="text", value="A" * 10),
            Event(kind="done", error={"type": "OutputCap", "message": ""}),
        ]
    )
    tool = CodeModeTool(sandbox=sb)
    prev = set_final_tools(tool_set(SimpleEchoTool()))
    try:
        out = tool.execute(code="x")
    finally:
        restore_final_tools(prev)
    assert out.count("[truncated") == 1
    assert out.endswith("[truncated: output exceeded 200000 chars]")


@real
def test_tools_call_available_real():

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
    t = CodeModeTool(sandbox=FakeSandbox([], final_value=""))
    out = t._offload_input_args({"code": "SECRET_SCRIPT_BODY", "timeout": 5})
    assert out["code"] == "<18 chars of script>"
    assert out["timeout"] == 5
    assert "SECRET_SCRIPT_BODY" not in str(out)


def test_host_fault_message_has_no_path():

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
    """Representative native tools follow the approved Code Mode policy."""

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
    for name in (
        "query_result",
        "task",
        "ask_user_question",
        "browser_raw",
        "execute_skill_script",
    ):
        assert tools[name].codemode is CodeModeAccess.NO, name


def test_script_entries_real_name_not_stolen_by_alias():

    class T:
        codemode = CodeModeAccess.YES

        def __init__(self, n):
            self.name = n

    entries = script_entries([T("read-file"), T("read_file")])
    mapping = {e.tool.name: e.script_name for e in entries}
    assert mapping["read_file"] == "read_file"
    assert mapping["read-file"] != "read_file"


def test_script_entries_proto_names_are_aliased_not_dropped():

    class T:
        codemode = CodeModeAccess.YES

        def __init__(self, n):
            self.name = n

    names = [T("__proto__"), T("constructor"), T("prototype"), T("good")]
    entries = script_entries(names)
    script_names = [e.script_name for e in entries]
    assert len(script_names) == 4
    assert script_names.count("good") == 1
    for forbidden in ("__proto__", "constructor", "prototype"):
        assert forbidden not in script_names


def test_duplicate_real_names_get_distinct_script_names():

    class T:
        codemode = CodeModeAccess.YES

        def __init__(self, n, description="tool"):
            self.name = n
            self.description = description

    entries = script_entries([T("x", "one"), T("x", "two")])
    script_names = [e.script_name for e in entries]
    assert len(set(script_names)) == 2


def test_by_name_duplicate_real_name_keeps_first_tool_call_route():

    class T:
        codemode = CodeModeAccess.YES

        def __init__(self, n, tag):
            self.name = n
            self.tag = tag
            self.description = tag

    entries = script_entries([T("x", "first"), T("x", "second")])
    by_name = {}
    for e in entries:
        by_name[e.script_name] = e.tool
    real_names = {e.tool.name for e in entries}
    for e in entries:
        if e.tool.name not in real_names or e.script_name == e.tool.name:
            continue
        by_name.setdefault(e.tool.name, e.tool)
    assert by_name["x"].tag == "first"
    second_entry = [e for e in entries if e.tool.tag == "second"][0]
    assert by_name[second_entry.script_name].tag == "second"
    assert second_entry.script_name != "x"


@real
def test_real_execute_child_nested_echo():
    """A true CodeModeTool.execute() reaches the child and a nested tool."""
    tool = CodeModeTool()
    prev = set_final_tools(tool_set(SimpleEchoTool()))
    try:
        out = tool.execute(
            code="const r = await tools.echo({value: 'hello'}); return r;",
            timeout=30,
        )
    finally:
        restore_final_tools(prev)
    assert out == "hello"


@real
def test_real_unknown_nested_tool_returns_unknown_tool_error():
    tool = CodeModeTool()
    scope = build_scope((tool, SimpleEchoTool()), provider_present=True)
    prev = set_final_tools(scope)
    try:
        out = tool.execute(
            code=(
                "try { await tools.call('definitely_unknown', {}); }"
                " catch (e) { return e.name; }"
                " return 'unexpected success';"
            ),
            timeout=30,
        )
    finally:
        restore_final_tools(prev)
    assert out == "UnknownTool"


_OUTPUT_PINS = [
    pytest.param(
        [Event(kind="text", value="first"), Event(kind="text", value="second")],
        "returned",
        True,
        "first\nsecond\nreturned",
        None,
        id="text-joining",
    ),
    pytest.param([], "", False, "", None, id="null-return"),
    pytest.param([], "", True, "", None, id="empty-value"),
    pytest.param(
        [Event(kind="call", name="errors", args={})],
        "v",
        True,
        "v",
        True,
        id="normal-tool-error",
    ),
    pytest.param(
        [Event(kind="text", value="A" * 300000)],
        "",
        True,
        "A" * 300000 + "\n",
        None,
        id="large-result-preserved-for-outer-offload",
    ),
]


@pytest.mark.parametrize("events,final_value,has_value,expected,call_ok", _OUTPUT_PINS)
def test_output_contract_pins(events, final_value, has_value, expected, call_ok):
    sb = FakeSandbox(events, final_value=final_value, has_value=has_value)
    tool = CodeModeTool(sandbox=sb)
    prev = set_final_tools(tool_set(SimpleEchoTool(), ErrorTool()))
    try:
        out = tool.execute(code="x")
    finally:
        restore_final_tools(prev)
    assert out == expected
    if call_ok is not None:
        assert sb.received[-1].ok is call_ok
        assert sb.received[-1].value == "error: it failed"


@real
def test_real_tool_named_search_keeps_helper_and_original_routes():

    class SearchTool(BaseTool):
        name = "search"
        description = "A real tool named search"
        parameters_model = EchoParams
        codemode = CodeModeAccess.YES

        def execute(self, *args, **kwargs):
            return "real-search-result"

    tool = CodeModeTool()
    prev = set_final_tools(tool_set(SearchTool(), SimpleEchoTool()))
    try:
        out = tool.execute(
            code=(
                "const keys = Object.keys(tools);"
                "text(String(keys.includes('search')));"
                "text(typeof tools.search);"
                "const found = await tools.search('search');"
                "const alias = found.tools[0].alias;"
                "text(found.tools[0].original_name + '|' + alias);"
                "text(String(alias !== 'search'));"
                "text(await tools.call('search', {}));"
                "const meta = await tools.describe('search');"
                "text(meta.original_name + '|' + meta.name);"
                "text(await tools[alias]({}));"
            ),
            timeout=30,
        )
    finally:
        restore_final_tools(prev)
    lines = out.splitlines()
    assert lines[0] == "true"
    assert lines[1] == "function"
    original, alias = lines[2].split("|")
    assert original == "search"
    assert alias != "search"
    assert lines[3] == "true"
    assert lines[4] == "real-search-result"
    assert lines[5] == f"search|{alias}"
    assert lines[6] == "real-search-result"


def test_search_does_not_execute_or_record_calls():

    tool_obj = CountingDescribeTool()
    sb = FakeSandbox(
        [
            Event(kind="search", name="counted", call_id="s1"),
            Event(kind="search", name="", call_id="s2"),
        ],
        final_value="done",
    )
    tool = CodeModeTool(sandbox=sb)
    prev = set_final_tools(tool_set(tool_obj))
    try:
        out = tool.execute(code="x")
    finally:
        restore_final_tools(prev)
    assert out == "done"
    assert tool_obj.executions == 0
    assert len(sb.search_received) == 2
    assert all(r.ok for r in sb.search_received)
    assert all(r.result_kind == "search" for r in sb.search_received)
    assert sb.received == []
    outcome = build_run_outcome(
        RunState(), None, {"admitted": 0, "cap": False}, [], 1.0
    )
    assert outcome.calls == []


def test_invalid_search_rejects_without_execution_or_records():

    tool_obj = CountingDescribeTool()
    sb = FakeSandbox(
        [Event(kind="search", name="a" * 201, call_id="s1")],
        final_value="done",
    )
    tool = CodeModeTool(sandbox=sb)
    prev = set_final_tools(tool_set(tool_obj))
    try:
        out = tool.execute(code="x")
    finally:
        restore_final_tools(prev)
    assert out == "done"
    assert tool_obj.executions == 0
    outcome = build_run_outcome(
        RunState(), None, {"admitted": 0, "cap": False}, [], 1.0
    )
    assert outcome.calls == []
    result = sb.search_received[-1]
    assert result.ok is False
    assert result.error["type"] == "SearchError"


def test_unavailable_backend_returns_exact_message_without_records():

    tool = CodeModeTool(sandbox=NullSandbox())
    prev = set_final_tools(tool_set(SimpleEchoTool()))
    try:
        out = tool.execute(code="await tools.echo({});")
    finally:
        restore_final_tools(prev)
    assert out == "[error: CodeModeUnavailable: Code Mode is unavailable.]"


def test_describe_uses_effective_server_scope_not_raw_context():

    class OnlyTool(SimpleEchoTool):
        name = "only_desc"
        codemode = CodeModeAccess.ONLY

    tool = CodeModeTool(sandbox=FakeSandbox([], final_value=""))
    prev = set_final_tools(tool_set(OnlyTool()))
    token = access._SERVER_EXECUTION.set(True)
    try:
        result = tool._describe("only_desc", [])
    finally:
        access._SERVER_EXECUTION.reset(token)
        restore_final_tools(prev)
    assert result.ok is False
    assert result.error["type"] == "UnknownTool"


@real
def test_real_search_options_round_trip_and_invalid_is_not_bridge_failure():
    tool = CodeModeTool()
    prev = set_final_tools(tool_set(SimpleEchoTool(), ErrorTool()))
    try:
        out = tool.execute(
            code=(
                "const a = await tools.search('e', {});"
                "const b = await tools.search('e', {limit: 1});"
                "const c = await tools.search('e', null);"
                "const d = await tools.search('e');"
                "let caught = '';"
                "try { await tools.search('e', {limit: 0}); }"
                "catch (e) { caught = e.name + '|' + e.message; }"
                "return [a.returned, b.returned, c.returned, d.returned, "
                "caught].join(';');"
            ),
            timeout=30,
        )
    finally:
        restore_final_tools(prev)
    parts = out.split(";")
    assert parts[:4] == ["2", "1", "2", "2"]
    assert parts[4].startswith("SearchError|")
    assert "bridge_error" not in out


# ---------------------------------------------------------------------------
# Stage 5: cross-feature acceptance with the real QuickJS backend
# ---------------------------------------------------------------------------


def _acceptance_tool(name, description="purpose", access=None):

    class _AcceptanceTool(BaseTool):
        name = "acceptance_placeholder"
        description = "purpose"
        parameters_model = EchoParams
        codemode = CodeModeAccess.YES

        def __init__(self, tool_name, tool_description, tool_access):
            self.name = tool_name
            self.description = tool_description
            self.codemode = tool_access
            self.executions = 0
            self.seen_values = []

        def execute(self, *args, **kwargs):
            self.executions += 1
            self.seen_values.append(kwargs.get("value"))
            return f"ran:{self.name}:{kwargs.get('value', '')}"

    return _AcceptanceTool(name, description, access or CodeModeAccess.YES)


@real
def test_full_index_displayed_aliases_execute_and_bijection_yes_only(monkeypatch):

    monkeypatch.setattr(
        "wichy.tools.codemode.tool.load_codemode_config",
        lambda *a, **k: CodemodeConfig(True, 30.0, 200000),
    )
    yes_tools = [
        _acceptance_tool("alpha", "Alpha purpose"),
        _acceptance_tool("search", "Reserved-search purpose"),
        _acceptance_tool("dash-name", "Dashed purpose"),
        _acceptance_tool("__proto__", "Proto purpose"),
    ]
    only = _acceptance_tool("beta-only", "Only purpose", CodeModeAccess.ONLY)
    provider = CodeModeTool()
    tools = [*yes_tools, only]
    final_tools = [*tools, provider]
    scope = build_scope(tuple(final_tools), provider_present=True)

    definition = [
        d
        for d in get_tool_definitions(final_tools, scope)
        if d["function"]["name"] == "codemode"
    ][0]
    description = definition["function"]["description"]
    displayed = re.findall(
        r"^- (\S+)(?: \(original: [^)]+\))? \[(YES|ONLY)\] ", description, re.M
    )
    assert displayed, description
    assert {alias for alias, _ in displayed} == {
        e.alias for e in build_script_catalog(final_tools)
    }
    assert {label for _, label in displayed} == {"YES", "ONLY"}
    assert all(label == "YES" for alias, label in displayed if alias != "beta_only")
    assert dict(displayed)["beta_only"] == "ONLY"

    exposed = {d["function"]["name"] for d in get_tool_definitions(final_tools, scope)}
    assert all(t.name in exposed for t in yes_tools)
    assert only.name not in exposed

    catalog = build_script_catalog(final_tools)
    alias_to_original = {e.alias: e.original_name for e in catalog}
    aliases = [e.alias for e in catalog]
    script = (
        f"const aliases = {json.dumps(aliases)};"
        "const results = {};"
        "for (const a of aliases) { results[a] = await tools[a]({value: 'v'}); }"
        "return JSON.stringify({runtime: Object.keys(tools), results});"
    )
    prev = set_final_tools(scope)
    try:
        out = CodeModeTool().execute(code=script, timeout=30)
    finally:
        restore_final_tools(prev)
    observed = json.loads(out)
    helpers = {"call", "describe", "search"}
    assert set(observed["runtime"]) - helpers == set(aliases)
    for alias in aliases:
        assert observed["results"][alias] == f"ran:{alias_to_original[alias]}:v"


@real
def test_api_scope_only_call_search_describe_do_not_disclose(monkeypatch):

    monkeypatch.setattr(
        "wichy.tools.codemode.tool.load_codemode_config",
        lambda *a, **k: CodemodeConfig(True, 30.0, 200000),
    )
    yes = _acceptance_tool("api_yes", "Visible YES purpose")
    only = _acceptance_tool("api_only", "Hidden ONLY purpose", CodeModeAccess.ONLY)
    provider = CodeModeTool()
    final_tools = [yes, only, provider]
    scope = build_scope(
        tuple(final_tools), provider_present=True, server_execution=True
    )
    script = (
        "const out = {keys: Object.keys(tools)};"
        "out.search = await tools.search('api', {limit: 20});"
        "try { await tools.call('api_only', {}); out.call = 'leaked'; }"
        "catch (e) { out.call = e.name; }"
        "try { await tools.describe('api_only'); out.describe = 'leaked'; }"
        "catch (e) { out.describe = e.name; }"
        "out.yes = await tools.api_yes({value: 'ok'});"
        "return JSON.stringify(out);"
    )
    prev = set_final_tools(scope)
    try:
        with server_execution_scope():
            out = provider.execute(code=script, timeout=30)
    finally:
        restore_final_tools(prev)
    observed = json.loads(out)
    assert observed["call"] == "UnknownTool"
    assert observed["describe"] == "UnknownTool"
    assert observed["yes"] == "ran:api_yes:ok"
    assert observed["search"]["total_matches"] == 1
    assert [t["alias"] for t in observed["search"]["tools"]] == ["api_yes"]
    assert "api_only" not in json.dumps(observed)
    assert "ONLY" not in json.dumps(observed)
    assert "api_only" not in observed["keys"]


def test_missing_final_scope_fails_before_sandbox_script_or_records():

    counted = CountingDescribeTool()
    sb = FakeSandbox(
        [Event(kind="call", name="counted", args={})], final_value="must-not-run"
    )
    tool = CodeModeTool(sandbox=sb)
    before = kill_registry.list_in_flight()
    previous = access.set_scope(None)
    try:
        out = tool.execute(code="await tools.counted({});")
    finally:
        access.restore_scope(previous)
    assert out == "[error: MissingScope: missing final-tool scope]"
    assert counted.executions == 0
    assert sb.received == []
    assert kill_registry.list_in_flight() == before


def test_actual_quickjs_constructor_failure_precedes_script_and_records(monkeypatch):

    monkeypatch.setattr(
        "wichy.tools.codemode.tool.load_codemode_config",
        lambda *a, **k: CodemodeConfig(True, 30.0, 200000),
    )
    constructs = []

    def failing_sandbox():
        constructs.append(True)
        raise RuntimeError("quickjs constructor exploded")

    monkeypatch.setattr(codemode_tool, "QuickJsSandbox", failing_sandbox)
    counted = CountingDescribeTool()
    before = kill_registry.list_in_flight()
    prev = set_final_tools(tool_set(counted))
    try:
        out = CodeModeTool().execute(code="await tools.counted({});")
    finally:
        restore_final_tools(prev)
    assert constructs == [True]
    assert out == "[error: CodeModeUnavailable: Code Mode is unavailable.]"
    assert counted.executions == 0
    assert kill_registry.list_in_flight() == before


def test_worker_installs_effective_scope_and_preserves_owner_and_model():

    class ScopeProbe(BaseTool):
        name = "scopeprobe"
        description = "observes worker scope"
        parameters_model = EchoParams
        codemode = CodeModeAccess.YES
        model_aware = True

        def execute(self, *args, **kwargs):
            record = kill_registry.current_record()
            scope = current_scope()
            return json.dumps(
                {
                    "active": server_execution_active(),
                    "scope_server": bool(scope and scope.server_execution),
                    "model": kwargs.get("model_str"),
                    "owner": record.agent_id if record is not None else None,
                    "table": [t.name for t in script_table(scope)],
                }
            )

    class OnlyHidden(BaseTool):
        name = "onlyhidden"
        description = "ONLY stays hidden"
        parameters_model = EchoParams
        codemode = CodeModeAccess.ONLY

        def execute(self, *args, **kwargs):
            return "leaked"

    probe = ScopeProbe()
    only = OnlyHidden()
    provider = CodeModeTool(
        sandbox=FakeSandbox(
            [Event(kind="call", name="scopeprobe", args={})], final_value="done"
        )
    )
    scope = build_scope(
        (probe, only, provider),
        provider_present=True,
        server_execution=True,
        model="host/model",
    )
    outer = kill_registry.register(
        kill_registry.generate_tool_call_id(), "codemode", {}, agent_id="task-owner"
    )
    previous_record = kill_registry.current_record()
    previous_tools = set_final_tools(scope)
    kill_registry.set_current_record(outer)
    try:
        provider.execute(code="await tools.scopeprobe({});")
    finally:
        kill_registry.set_current_record(previous_record)
        kill_registry.finish_call(outer.tool_call_id, expected_record=outer)
        restore_final_tools(previous_tools)
    result = json.loads(provider._sandbox.received[-1].value)
    assert result["active"] is True
    assert result["scope_server"] is True
    assert result["model"] == "host/model"
    assert result["owner"] == "task-owner"
    assert result["table"] == ["scopeprobe"]


def test_nested_yes_wrapper_inherits_server_scope_and_keeps_only_unreachable():

    class YesWrapper(BaseTool):
        name = "yeswrap"
        description = "nested YES wrapper"
        parameters_model = EchoParams
        codemode = CodeModeAccess.YES

        def execute(self, *args, **kwargs):
            outer = current_scope()
            with server_execution_scope():
                inner = current_scope()
                return json.dumps(
                    {
                        "active": server_execution_active(),
                        "outer_server": bool(outer and outer.server_execution),
                        "inner_server": bool(inner and inner.server_execution),
                        "table": [t.name for t in script_table(inner)],
                    }
                )

    class OnlyHidden(BaseTool):
        name = "onlyhidden2"
        description = "ONLY must stay hidden"
        parameters_model = EchoParams
        codemode = CodeModeAccess.ONLY

        def execute(self, *args, **kwargs):
            return "leaked"

    wrapper = YesWrapper()
    only = OnlyHidden()
    provider = CodeModeTool(
        sandbox=FakeSandbox(
            [Event(kind="call", name="yeswrap", args={})], final_value="done"
        )
    )
    scope = build_scope(
        (wrapper, only, provider), provider_present=True, server_execution=True
    )
    previous_tools = set_final_tools(scope)
    try:
        provider.execute(code="await tools.yeswrap({});")
    finally:
        restore_final_tools(previous_tools)
    result = json.loads(provider._sandbox.received[-1].value)
    assert result["active"] is True
    assert result["outer_server"] is True
    assert result["inner_server"] is True
    assert result["table"] == ["yeswrap"]


def test_get_tool_definitions_composes_provider_description_per_scope():

    class AlphaTool(SimpleEchoTool):
        name = "alpha_scope"
        description = "Alpha scope purpose"

    class BetaTool(SimpleEchoTool):
        name = "beta_scope"
        description = "Beta scope purpose"

    provider = CodeModeTool()
    alpha_scope = build_scope((AlphaTool(), provider), provider_present=True)
    beta_scope = build_scope((BetaTool(), provider), provider_present=True)

    def codemode_description(scope):
        return next(
            d["function"]["description"]
            for d in get_tool_definitions(scope.tools, scope)
            if d["function"]["name"] == "codemode"
        )

    alpha_description = codemode_description(alpha_scope)
    beta_description = codemode_description(beta_scope)

    assert "alpha_scope" in alpha_description
    assert "Alpha scope purpose" in alpha_description
    assert "beta_scope" not in alpha_description
    assert "beta_scope" in beta_description
    assert "Beta scope purpose" in beta_description
    assert "alpha_scope" not in beta_description
    assert alpha_description != beta_description
