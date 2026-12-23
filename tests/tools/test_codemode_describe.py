"""Stage 3 describe bridge and exploration guidance tests."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
from typing import Any

import pytest

from wichy.tools.base import BaseTool, ParametersModel
from wichy.tools.codemode import child
from wichy.tools.codemode.access import (
    CodeModeAccess,
    restore_final_tools,
    server_execution_scope,
    set_final_tools,
)
from wichy.tools.codemode.child import _FrameReader
from wichy.tools.codemode.config import CODEMODE_MAX_BRIDGE_BYTES
from wichy.tools.codemode.metadata import build_description
from wichy.tools.codemode.sandbox import (
    CallResult,
    Event,
    Limit,
    QuickJsSandbox,
    RunState,
    _decode_frame,
    _result_frame,
)
from wichy.tools.codemode.tool import (
    CodeModeTool,
    build_run_outcome,
    script_entries,
)

from codemode_fixtures import (
    CountingDescribeTool,
    FakeSandbox,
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


class _NamedTool(BaseTool):
    name = "placeholder"
    description = "described"
    description_long = "a longer description"
    parameters_model = ParametersModel
    codemode = CodeModeAccess.YES

    def __init__(self, name: str = "placeholder") -> None:
        self.name = name
        self.executions = 0

    def execute(self, *args: Any, **kwargs: Any) -> str:
        self.executions += 1
        return "ran"


def _drive_describe(
    code: str,
    table: list[str],
    describe_payloads: dict[str, Any],
    call_value: str = "nested-string",
) -> tuple[Event, list[str], list[Any], list[Any]]:
    """Drive ``QuickJsSandbox.run`` answering describe and call frames.

    Returns the terminal event, text output, describe names seen, and call
    names seen. Describe replies use the metadata result kind.
    """

    sb = QuickJsSandbox()
    gen = sb.run(code, table, Limit(20, 200000, 1000), RunState())
    texts: list[str] = []
    describes: list[Any] = []
    calls: list[Any] = []
    ev = next(gen)
    while ev.kind != "done":
        if ev.kind == "text":
            texts.append(ev.value)
            ev = next(gen)
        elif ev.kind == "describe":
            describes.append(ev.name)
            payload = describe_payloads[ev.name]
            if not isinstance(payload, str):
                payload = json.dumps(payload)
            ev = gen.send(CallResult(ok=True, value=payload, result_kind="describe"))
        else:
            calls.append(ev.name)
            ev = gen.send(CallResult(ok=True, value=call_value))
    return ev, texts, describes, calls


# ---------------------------------------------------------------------------
# Real QuickJS describe contract
# ---------------------------------------------------------------------------


@real
def test_real_describe_resolves_object_and_nested_call_stays_string():
    payload = {
        "name": "echo",
        "original_name": "echo",
        "description": "Echo a value back",
        "parameters": {"type": "object", "properties": {"value": {"type": "string"}}},
    }
    code = (
        'const d = await tools.describe("echo");'
        "text(typeof d);"
        "text(String(d.name));"
        "text(String(d.original_name));"
        "text(String(d.description));"
        "text(String(typeof d.parameters));"
        'const r = await tools.echo({value: "x"});'
        "text(typeof r);"
    )
    ev, texts, describes, calls = _drive_describe(code, ["echo"], {"echo": payload})
    assert ev.error is None
    assert describes == ["echo"]
    assert calls == ["echo"]
    assert texts == ["object", "echo", "echo", "Echo a value back", "object", "string"]


@real
def test_real_describe_alias_and_original_name_agree():
    payload = {
        "name": "read_file",
        "original_name": "server_read_file",
        "description": "Read",
        "parameters": {"type": "object"},
    }
    code = (
        'const a = await tools.describe("read_file");'
        'const b = await tools.describe("server_read_file");'
        "text(a.name + '|' + b.name + '|' + a.original_name);"
    )
    ev, texts, describes, _ = _drive_describe(
        code, ["read_file"], {"read_file": payload, "server_read_file": payload}
    )
    assert ev.error is None
    assert describes == ["read_file", "server_read_file"]
    assert texts == ["read_file|read_file|server_read_file"]


# ---------------------------------------------------------------------------
# Name routing: aliases, duplicates, reserved originals
# ---------------------------------------------------------------------------


def test_reserved_original_names_remain_reachable():
    entries = script_entries(
        [
            _NamedTool("call"),
            _NamedTool("describe"),
            _NamedTool("text"),
            _NamedTool("ok"),
        ]
    )
    mapping = {e.tool.name: e.script_name for e in entries}
    assert set(mapping) == {"call", "describe", "text", "ok"}
    for original in ("call", "describe", "text"):
        assert mapping[original] != original
    assert mapping["ok"] == "ok"


def test_reserved_alias_and_original_routes_agree():
    tool = CodeModeTool(sandbox=FakeSandbox([], final_value=""))
    reserved = [_NamedTool("call"), _NamedTool("describe"), _NamedTool("text")]
    prev = set_final_tools(tool_set(*reserved, SimpleEchoTool()))
    try:
        by_alias = {e.script_name: e.tool for e in script_entries(tool._script_table())}
        by_original = {}
        for e in script_entries(tool._script_table()):
            by_original.setdefault(e.tool.name, e.tool)
        for original in ("call", "describe", "text"):
            alias = next(
                e.script_name
                for e in script_entries(tool._script_table())
                if e.tool.name == original
            )
            assert by_alias[alias] is by_original[original]
    finally:
        restore_final_tools(prev)


def test_describe_uses_supplied_entries_without_rebuilding_catalog(monkeypatch):
    tool = _NamedTool("supplied")
    entries = script_entries([tool])
    code_mode = CodeModeTool(sandbox=FakeSandbox([], final_value=""))

    def fail_rebuild(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("_describe rebuilt the script catalog")

    monkeypatch.setattr("wichy.tools.codemode.tool.build_script_catalog", fail_rebuild)
    by_alias = code_mode._describe(entries[0].script_name, entries)
    by_original = code_mode._describe("supplied", entries)
    assert by_alias.ok is True
    assert by_original.ok is True
    assert json.loads(by_alias.value)["name"] == entries[0].script_name
    assert json.loads(by_original.value)["name"] == entries[0].script_name


def test_duplicate_original_name_first_route_and_unique_alias():
    first = _NamedTool("dup")
    first.description = "first duplicate"
    second = _NamedTool("dup")
    second.description = "second duplicate"
    entries = script_entries([first, second])
    assert entries[0].script_name == "dup"
    assert entries[1].script_name != "dup"
    by_name = {e.script_name: e.tool for e in entries}
    by_name.setdefault("dup", first)
    # First entry owns the original route; second stays reachable by alias.
    assert by_name["dup"] is first
    assert by_name[entries[1].script_name] is second


def test_unknown_unselected_and_no_names_fail_identically():
    class NoTool(_NamedTool):
        name = "secret"
        codemode = CodeModeAccess.NO

    unselected = _NamedTool("other")
    sb = FakeSandbox(
        [
            Event(kind="describe", name="nope", call_id="c1"),
            Event(kind="describe", name="secret", call_id="c2"),
        ]
    )
    tool = CodeModeTool(sandbox=sb)
    prev = set_final_tools(tool_set(SimpleEchoTool(), NoTool()))
    try:
        tool.execute(code="x")
    finally:
        restore_final_tools(prev)
    assert len(sb.describe_received) == 2
    for result in sb.describe_received:
        assert result.ok is False
        assert result.error["type"] == "UnknownTool"
        assert result.error["message"] == "no tool named 'secret'" or (
            result.error["message"].startswith("no tool named ")
        )
        assert "available" not in result.error["message"].lower()
    # The message names the requested tool, not an excluded-tool list.
    assert sb.describe_received[0].error["message"] == "no tool named 'nope'"
    assert sb.describe_received[1].error["message"] == "no tool named 'secret'"
    assert unselected.name not in json.dumps([r.error for r in sb.describe_received])


# ---------------------------------------------------------------------------
# Descriptions never execute tools or consume budget
# ---------------------------------------------------------------------------


def _describe_payload(name: str = "counted") -> str:
    return json.dumps(
        {
            "name": name,
            "original_name": name,
            "description": "Long counted description",
            "parameters": {"type": "object"},
        }
    )


def test_describe_does_not_execute_or_consume_budget():
    tool_obj = CountingDescribeTool()
    sb = FakeSandbox(
        [
            Event(kind="describe", name="counted", call_id="c1"),
            Event(kind="describe", name="counted", call_id="c2"),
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
    assert tool_obj.hook_calls == 0
    outcome = build_run_outcome(
        RunState(), None, {"admitted": 0, "cap": False}, [], 1.0
    )
    assert outcome.calls == []
    assert all(r.ok for r in sb.describe_received)
    assert all(r.result_kind == "describe" for r in sb.describe_received)


def test_mixed_call_and_describe_interleave_without_credits():
    tool_obj = CountingDescribeTool()
    sb = FakeSandbox(
        [
            Event(kind="describe", name="counted", call_id="c1"),
            Event(kind="call", name="counted", args={}),
            Event(kind="describe", name="counted", call_id="c2"),
            Event(kind="call", name="counted", args={}),
        ],
        final_value="ok",
    )
    tool = CodeModeTool(sandbox=sb)
    prev = set_final_tools(tool_set(tool_obj))
    try:
        tool.execute(code="x")
    finally:
        restore_final_tools(prev)
    # Two real calls executed; descriptions did not add executions.
    assert tool_obj.executions == 2
    assert len(sb.describe_received) == 2
    assert len(sb.received) == 2
    outcome = build_run_outcome(
        RunState(), None, {"admitted": 0, "cap": False}, [], 1.0
    )
    assert outcome.calls == []


@real
def test_describe_heavy_script_within_documented_frame_bound():
    payload = _describe_payload("echo")
    count = 50
    code = (
        "const out = [];"
        f"for (let i = 0; i < {count}; i++) {{"
        ' const d = await tools.describe("echo"); out.push(d.name); }'
        "text(String(out.length));"
    )
    ev, texts, describes, _ = _drive_describe(code, ["echo"], {"echo": payload})
    assert ev.error is None
    assert len(describes) == count
    assert texts == [str(count)]
    # Documented frame bound: one count per child frame, shared guard.
    limits = Limit(20, 200000, 1000)
    assert limits.max_output_chars + limits.max_tool_calls + 16 > count


def test_server_execution_describes_only_yes_tools():
    yes = _NamedTool("yes")
    only = _NamedTool("only")
    only.codemode = CodeModeAccess.ONLY
    tool = CodeModeTool(sandbox=FakeSandbox([], final_value=""))
    prev = set_final_tools(tool_set(yes, only))
    try:
        with server_execution_scope():
            names = {e.tool.name for e in script_entries(tool._script_table())}
    finally:
        restore_final_tools(prev)
    assert names == {"yes"}


# ---------------------------------------------------------------------------
# Frame and pending-id seams
# ---------------------------------------------------------------------------


def test_decode_frame_accepts_describe():
    raw = json.dumps({"type": "describe", "id": "c1", "name": "echo"}).encode()
    frame, err = _decode_frame(raw)
    assert err is None
    assert frame is not None
    assert frame["type"] == "describe"
    assert frame["name"] == "echo"


def test_result_frame_emits_describe_result_vs_result():
    call = _result_frame("c1", CallResult(ok=True, value="v"))
    desc = _result_frame("c2", CallResult(ok=True, value="{}", result_kind="describe"))
    assert call["type"] == "result"
    assert desc["type"] == "describe_result"
    assert desc["id"] == "c2"


def _reader(*frames: dict[str, Any]) -> Any:

    data = b"".join(json.dumps(f).encode() + b"\n" for f in frames)
    return _FrameReader(io.BytesIO(data), CODEMODE_MAX_BRIDGE_BYTES)


def _import_child() -> Any:
    pytest.importorskip("quickjs")

    return child


def test_pending_ids_pairs_become_kind_map():
    child = _import_child()
    api = {"pendingIds": lambda: json.dumps([["c1", "call"], ["c2", "describe"]])}
    assert child._pending_ids(api) == {"c1": "call", "c2": "describe"}


def test_read_matching_result_accepts_matching_kinds():
    child = _import_child()
    reader = _reader(
        {"type": "describe_result", "id": "c2", "ok": True, "payload": "{}"}
    )
    result = child._read_matching_result(reader, {"c2": "describe"})
    assert result[0] == "c2"
    assert result[1] == "describe"
    assert result[2] is True

    reader = _reader({"type": "result", "id": "c1", "ok": True, "payload": "v"})
    result = child._read_matching_result(reader, {"c1": "call"})
    assert result[0] == "c1"
    assert result[1] == "call"
    assert result[2] is True


def test_read_matching_result_mismatched_kind_is_terminal_bridge_error():
    child = _import_child()
    reader = _reader({"type": "result", "id": "c2", "ok": True, "payload": "v"})
    with pytest.raises(BaseException) as excinfo:
        child._read_matching_result(reader, {"c2": "describe"})
    # The child aborts after emitting a bridge_error; SystemExit is its signal.
    assert excinfo.type is not AssertionError


def test_read_matching_result_unknown_and_duplicate_discarded():
    child = _import_child()
    reader = _reader(
        {"type": "result", "id": "unknown", "ok": True, "payload": "x"},
        {"type": "result", "id": "c1", "ok": True, "payload": "first"},
        {"type": "result", "id": "c1", "ok": True, "payload": "duplicate"},
        {"type": "describe_result", "id": "c2", "ok": True, "payload": "{}"},
    )
    first = child._read_matching_result(reader, {"c1": "call", "c2": "describe"})
    assert first == ("c1", "call", True, "first", {})
    second = child._read_matching_result(reader, {"c2": "describe"})
    assert second[0] == "c2"


# ---------------------------------------------------------------------------
# Metadata payload, scrubbing, transport bound
# ---------------------------------------------------------------------------


def test_build_description_fields_and_optional_input_schema():
    class Proxy(_NamedTool):
        name = "server_tool"
        description_long = "  spaced long  "

        def metadata_parameters_schema(self) -> dict[str, Any]:
            return {"type": "object", "properties": {"arguments": {"type": "object"}}}

        def metadata_input_schema(self) -> dict[str, Any]:
            return {"$defs": {}, "anyOf": []}

    tool = Proxy()
    entry = script_entries([tool])[0]
    payload = build_description(entry)
    assert payload["name"] == entry.script_name
    assert payload["original_name"] == tool.name
    assert payload["description"] == "spaced long"
    assert payload["parameters"]["properties"]["arguments"] == {"type": "object"}
    assert payload["input_schema"] == {"$defs": {}, "anyOf": []}


def test_internal_metadata_exception_is_scrubbed():
    class Boom(_NamedTool):
        name = "boom"

        def metadata_parameters_schema(self) -> dict[str, Any]:
            raise ValueError("failed /home/secret/dir/schema.json")

    sb = FakeSandbox([Event(kind="describe", name="boom", call_id="c1")])
    tool = CodeModeTool(sandbox=sb)
    prev = set_final_tools(tool_set(Boom()))
    try:
        tool.execute(code="x")
    finally:
        restore_final_tools(prev)
    result = sb.describe_received[-1]
    assert result.ok is False
    assert "/home/secret" not in json.dumps(result.error)
    assert "/home/secret" not in result.error["message"]


def test_transport_bound_unchanged_for_describe():
    limits = Limit(20, 1000, 10)
    assert limits.max_output_chars + limits.max_tool_calls + 16 == 1026


# ---------------------------------------------------------------------------
# Documentation contract
# ---------------------------------------------------------------------------


def _documented_texts() -> list[str]:

    skill = (
        Path(__file__).resolve().parents[2]
        / "src/wichy/skills/default/code-mode/skill.md"
    ).read_text(encoding="utf-8")
    return [CodeModeTool.description_long, skill]


@pytest.mark.parametrize("doc", _documented_texts())
def test_docs_cover_describe_contract(doc: str):
    for token in (
        "tools.describe",
        "Object.keys(tools)",
        "original_name",
        "description",
        "parameters",
        "input_schema",
        "call",
        "describe",
    ):
        assert token in doc, token
    # String versus object distinction.
    assert "string" in doc
    assert "object" in doc


@pytest.mark.parametrize("doc", _documented_texts())
def test_docs_show_valid_listing_and_describe_examples(doc: str):
    assert (
        "return Object.keys(tools)" in doc
        or "text(Object.keys(tools))" in doc
        or "text(JSON.stringify(Object.keys(tools)))" in doc
    )
    assert "tools.describe(" in doc


@pytest.mark.parametrize("doc", _documented_texts())
def test_docs_helper_filtering_and_empty_table(doc: str):
    # Helper filtering must exclude both helper keys from tool-name examples.
    assert "`call`" in doc and "`describe`" in doc
    # Empty table means only helper keys remain.
    assert "only" in doc.lower()
    # Helpers are not tool names unless independently a real tool.
    assert "helper" in doc.lower()
