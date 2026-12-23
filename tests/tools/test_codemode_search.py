"""Pure unit contracts for local Code Mode catalog search."""

from __future__ import annotations

import json
import os
from typing import Any, Optional

import pytest

from wichy.tools import kill_registry
from wichy.tools.base import BaseTool, ParametersModel
from wichy.tools.codemode.access import (
    CodeModeAccess,
    build_scope,
    restore_final_tools,
    server_execution_scope,
    set_final_tools,
)
from wichy.tools.codemode.config import CodemodeConfig
from wichy.tools.codemode.discovery import (
    SEARCH_DEFAULT_LIMIT,
    build_script_catalog,
    compose_description,
    search_catalog,
)
from wichy.tools.codemode.tool import CodeModeTool


class _Tool:
    codemode = CodeModeAccess.YES
    description = "short description"
    description_long: Optional[str] = None
    is_task_agent_tool = False
    provides_codemode = False

    def __init__(
        self,
        name: str,
        description: Optional[str] = None,
        *,
        access: CodeModeAccess = CodeModeAccess.YES,
        parameters: Optional[dict[str, Any]] = None,
    ) -> None:
        self.name = name
        self.codemode = access
        if description is not None:
            self.description = description
        self._parameters = parameters

    def metadata_parameters_schema(self) -> dict[str, Any]:
        return {} if self._parameters is None else self._parameters

    def metadata_input_schema(self) -> Optional[dict[str, Any]]:
        return None


def _search(tools: list[_Tool], query: Any, options: Any = None) -> dict[str, Any]:
    return search_catalog(build_script_catalog(tools), query, options)


def _aliases(result: dict[str, Any]) -> list[str]:
    return [tool["alias"] for tool in result["tools"]]


def test_exact_result_shape_and_bounded_fields_only():
    tool = _Tool(
        "alpha",
        "a  purpose\nwith whitespace",
        parameters={"secret": "schema"},
    )
    tool.description_long = "LONG SHOULD NOT APPEAR"
    result = _search([tool], "alpha")
    assert set(result) == {"query", "total_matches", "returned", "tools"}
    assert result["query"] == "alpha"
    assert result["total_matches"] == 1
    assert result["returned"] == 1
    item = result["tools"][0]
    assert set(item) == {"alias", "original_name", "access", "description"}
    assert item["alias"] == "alpha"
    assert item["original_name"] == "alpha"
    assert item["access"] == "yes"
    assert item["description"] == "a purpose with whitespace"
    assert "LONG SHOULD NOT APPEAR" not in str(result)
    assert "schema" not in str(result)


def test_ranking_order_all_tiers_and_canonical_tie_break():
    exact = _Tool("Foo")
    case_exact = _Tool("foo")
    prefix = _Tool("foobar")
    substring = _Tool("xfooy")
    desc = _Tool("zzz", "contains foo here")
    tools = [desc, substring, prefix, case_exact, exact]

    result = _search(tools, "foo", {"limit": 20})
    # Exact case-sensitive alias beats the case-insensitive tie, then prefix,
    # substring, and bounded-purpose matches.
    assert _aliases(result) == ["foo", "Foo", "foobar", "xfooy", "zzz"]
    assert result["total_matches"] == 5
    assert result["returned"] == 5

    # Original-name tiers use a query that cannot match the scrubbed aliases.
    original_exact = _Tool("f-oo", "purpose")
    original_prefix = _Tool("f-oo-tail", "purpose")
    original_sub = _Tool("xx-f-oo-yy", "purpose")
    original_desc = _Tool("alias_only", "contains f-oo here")
    originals = [original_desc, original_sub, original_prefix, original_exact]
    original_result = _search(originals, "f-oo", {"limit": 20})
    assert _aliases(original_result) == [
        "f_oo",
        "f_oo_tail",
        "xx_f_oo_yy",
        "alias_only",
    ]
    assert original_result["total_matches"] == 4
    assert original_result["returned"] == 4


def test_case_variants_use_canonical_order_and_determinism():
    tools = [_Tool("foo", "p"), _Tool("Foo", "p"), _Tool("FOO", "p")]
    first = _search(tools, "foo", {"limit": 20})
    second = _search(list(reversed(tools)), "foo", {"limit": 20})
    # Exact case-sensitive alias first; remaining equal-tier matches follow
    # canonical (casefold, name) order: FOO before Foo.
    assert _aliases(first) == ["foo", "FOO", "Foo"]
    assert first == second


def test_empty_query_pages_canonical_order_and_limit():
    tools = [_Tool(f"t{i}", f"p{i}") for i in range(25)]
    all_entries = build_script_catalog(tools)
    first = search_catalog(all_entries, "")
    assert first["query"] == ""
    assert first["total_matches"] == 25
    assert first["returned"] == SEARCH_DEFAULT_LIMIT
    assert _aliases(first) == [e.alias for e in all_entries[:SEARCH_DEFAULT_LIMIT]]
    page2 = search_catalog(all_entries, "   ", {"limit": 5})
    assert page2["returned"] == 5
    assert _aliases(page2) == [e.alias for e in all_entries[:5]]


def test_nonempty_query_reaches_beyond_first_default_page():
    tools = [_Tool(f"a{i:02d}", "p") for i in range(15)] + [_Tool("zz_target", "p")]
    result = _search(tools, "target")
    assert _aliases(result) == ["zz_target"]
    assert result["total_matches"] == 1


def test_long_exact_alias_lookup_is_accepted_but_general_long_query_rejected():
    long_alias = "a" * 250
    tools = [_Tool(long_alias, "long alias purpose"), _Tool("short", "p")]
    entries = build_script_catalog(tools)
    result = search_catalog(entries, long_alias, {"limit": 20})
    assert result["returned"] == 1
    assert result["tools"][0]["alias"] == long_alias
    assert result["tools"][0]["original_name"] == long_alias

    with pytest.raises(ValueError):
        search_catalog(entries, "a" * 201)

    # Whitespace-normalized exact alias is still accepted.
    padded = "  " + "a" * 250 + "  "
    result2 = search_catalog(entries, padded, {"limit": 20})
    assert result2["tools"][0]["alias"] == long_alias


def test_query_normalization_and_200_byte_boundary():
    tools = [_Tool("hello_world", "p")]
    entries = build_script_catalog(tools)
    assert search_catalog(entries, "  hello\tworld  ")["query"] == "hello world"
    exact_200 = "b" * 200
    result = search_catalog(entries, exact_200)
    assert result["total_matches"] == 0
    with pytest.raises(ValueError):
        search_catalog(entries, "b" * 201)
    # Multibyte bytes count: 67 two-byte chars is 134 bytes, 101 is 202.
    assert search_catalog(entries, "é" * 100)["total_matches"] == 0
    with pytest.raises(ValueError):
        search_catalog(entries, "é" * 101)


@pytest.mark.parametrize(
    "query,options",
    [
        (None, None),
        (1, None),
        (True, None),
        ("x", []),
        ("x", "limit"),
        ("x", {"limit": 1, "other": 1}),
        ("x", {"offset": 0}),
        ("x", {"limit": 0}),
        ("x", {"limit": 21}),
        ("x", {"limit": True}),
        ("x", {"limit": False}),
        ("x", {"limit": 1.5}),
        ("x", {"limit": "5"}),
    ],
)
def test_invalid_arguments_reject(query, options):
    entries = build_script_catalog([_Tool("x")])
    with pytest.raises(ValueError):
        search_catalog(entries, query, options)


def test_valid_options_null_omitted_and_limits():
    tools = [_Tool(f"x{i}", "p") for i in range(20)]
    entries = build_script_catalog(tools)
    assert search_catalog(entries, "x", None)["returned"] == 10
    assert search_catalog(entries, "x")["returned"] == 10
    assert search_catalog(entries, "x", {"limit": 1})["returned"] == 1
    assert search_catalog(entries, "x", {"limit": 20})["returned"] == 20
    assert search_catalog(entries, "x", {})["returned"] == 10


def test_search_matches_only_displayed_bounded_purpose():
    long_purpose = "word " * 40 + "hidden_tail"
    tool = _Tool("sample", long_purpose)
    result = _search([tool], "hidden_tail")
    assert result["total_matches"] == 0
    clipped = result = _search([tool], "word word")
    assert clipped["total_matches"] == 1
    assert result["tools"][0]["description"].endswith("...")


def test_access_field_reflects_yes_and_only_and_scope_filtering():
    yes = _Tool("yes_tool", "yes purpose")
    only = _Tool("only_tool", "only purpose", access=CodeModeAccess.ONLY)
    result = _search([yes, only], "tool")
    assert {item["alias"]: item["access"] for item in result["tools"]} == {
        "yes_tool": "yes",
        "only_tool": "only",
    }
    server_entries = build_script_catalog([yes, only], True)
    server_result = search_catalog(server_entries, "tool")
    assert _aliases(server_result) == ["yes_tool"]
    assert server_result["total_matches"] == 1


def test_search_order_is_stable_regardless_of_registry_order():
    tools = [
        _Tool("Foo", "foo purpose"),
        _Tool("foo", "foo purpose"),
        _Tool("bar", "foo purpose"),
        _Tool("baz", "foo purpose"),
    ]
    forward = _search(tools, "foo", {"limit": 20})
    reverse = _search(list(reversed(tools)), "foo", {"limit": 20})
    assert forward == reverse
    # 'foo' exact wins; 'Foo' is the case-insensitive exact tier; 'bar' and
    # 'baz' tie in the description tier and follow canonical order.
    assert _aliases(forward) == ["foo", "Foo", "bar", "baz"]


# ---------------------------------------------------------------------------
# Stage 5: real search/describe scope, search-only, and invalid-form contracts
# ---------------------------------------------------------------------------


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


class _BehaviorTool(BaseTool):
    name = "behavior_placeholder"
    description = "placeholder"
    parameters_model = ParametersModel
    codemode = CodeModeAccess.YES

    def __init__(
        self,
        name: str = "behavior_placeholder",
        description: str = "purpose",
        access: CodeModeAccess = CodeModeAccess.YES,
    ) -> None:
        self.name = name
        self.description = description
        self.codemode = access
        self.executions = 0

    def execute(self, *args: Any, **kwargs: Any) -> str:
        self.executions += 1
        return f"ran:{self.name}:{kwargs.get('value', '')}"


@real
def test_search_only_large_catalog_keeps_every_alias_discoverable_and_callable(
    monkeypatch,
):

    monkeypatch.setattr(
        "wichy.tools.codemode.tool.load_codemode_config",
        lambda *a, **k: CodemodeConfig(True, 60.0, 200000),
    )
    tools = [
        _BehaviorTool(f"tool_{i:03d}", "long purpose " + ("x" * 190))
        for i in range(100)
    ]
    long_alias = "L" * 250
    tools.extend(
        [
            _BehaviorTool(long_alias, "very long alias purpose"),
            _BehaviorTool("CaseOne", "case alias one"),
            _BehaviorTool("caseone", "case alias two"),
        ]
    )
    provider = CodeModeTool()
    final_tools = [*tools, provider]
    composed = compose_description(provider, final_tools, None)
    assert composed.mode == "search"
    assert composed.count == len(tools)
    assert "index omitted" in composed.description
    assert "tool_000" not in composed.description
    assert long_alias not in composed.description

    catalog = build_script_catalog(final_tools)
    aliases = [e.alias for e in catalog]
    assert len(aliases) == len(tools) == composed.count
    assert long_alias in aliases
    assert {"CaseOne", "caseone"}.issubset(aliases)
    expected = {e.alias: e.original_name for e in catalog}

    script = (
        f"const aliases = {json.dumps(aliases)};"
        "const missing = [];"
        "for (const a of aliases) {"
        "  const r = await tools.search(a, {limit: 1});"
        "  if (!r.total_matches || r.tools[0].alias !== a) missing.push(a);"
        "}"
        "const longResult = await tools[aliases.find(a => a.length === 250)]("
        "{value: 'L'});"
        "const caseOne = await tools.CaseOne({value: '1'});"
        "const caseTwo = await tools.caseone({value: '2'});"
        "return JSON.stringify({missing, keys: Object.keys(tools), "
        "longResult, caseOne, caseTwo});"
    )
    prev = set_final_tools(final_tools)
    try:
        out = provider.execute(code=script, timeout=60)
    finally:
        restore_final_tools(prev)
    observed = json.loads(out)
    assert observed["missing"] == []
    assert set(observed["keys"]) - {"call", "describe", "search"} == set(aliases)
    assert observed["longResult"].startswith("ran:" + long_alias)
    assert observed["caseOne"].startswith("ran:CaseOne")
    assert observed["caseTwo"].startswith("ran:caseone")
    for alias in ("CaseOne", "caseone", long_alias):
        assert expected[alias] == alias


@real
def test_agent_and_api_scope_counts_hide_only_from_api(monkeypatch):

    monkeypatch.setattr(
        "wichy.tools.codemode.tool.load_codemode_config",
        lambda *a, **k: CodemodeConfig(True, 30.0, 200000),
    )
    yes = _BehaviorTool("agent_yes", "visible purpose")
    only = _BehaviorTool("agent_only", "secret purpose", CodeModeAccess.ONLY)
    provider = CodeModeTool()
    final_tools = [yes, only, provider]
    server_scope = build_scope(
        tuple(final_tools), provider_present=True, server_execution=True
    )
    agent_composed = compose_description(provider, final_tools, None)
    api_composed = compose_description(provider, final_tools, server_scope)
    assert agent_composed.count == 2
    assert "agent_only" in agent_composed.description
    assert "[ONLY]" in agent_composed.description
    assert api_composed.count == 1
    assert "Script tool catalog (1 tool):" in api_composed.description
    assert "agent_only" not in api_composed.description
    assert "[ONLY]" not in api_composed.description

    agent_script = (
        "const s = await tools.search('', {limit: 20});"
        "const d = await tools.describe('agent_only');"
        "return JSON.stringify({s, d});"
    )
    api_script = (
        "const s = await tools.search('', {limit: 20});"
        "let d; try { await tools.describe('agent_only'); d = 'leaked'; }"
        "catch (e) { d = e.name; }"
        "return JSON.stringify({s, d});"
    )
    prev = set_final_tools(final_tools)
    try:
        agent_out = provider.execute(code=agent_script, timeout=30)
        with server_execution_scope():
            api_out = provider.execute(code=api_script, timeout=30)
    finally:
        restore_final_tools(prev)
    agent = json.loads(agent_out)
    api = json.loads(api_out)
    assert agent["s"]["total_matches"] == 2
    assert {t["alias"] for t in agent["s"]["tools"]} == {"agent_yes", "agent_only"}
    assert {t["access"] for t in agent["s"]["tools"]} == {"yes", "only"}
    assert agent["d"]["original_name"] == "agent_only"
    assert api["s"]["total_matches"] == 1
    assert [t["alias"] for t in api["s"]["tools"]] == ["agent_yes"]
    assert api["d"] == "UnknownTool"
    assert "agent_only" not in json.dumps(api)
    assert "only" not in json.dumps(api).lower()


@real
def test_invalid_real_search_forms_record_nothing_and_valid_helpers_keep_credit(
    monkeypatch,
):

    monkeypatch.setattr(
        "wichy.tools.codemode.tool.load_codemode_config",
        lambda *a, **k: CodemodeConfig(True, 60.0, 200000),
    )
    counted = _BehaviorTool("counted")
    provider = CodeModeTool()
    final_tools = [counted, provider]
    scope = build_scope(tuple(final_tools), provider_present=True)

    before_records = {r["tool_call_id"] for r in kill_registry.list_in_flight()}
    original_pending = kill_registry.register_pending
    registered: list[str] = []

    def spy_pending(tool_call_id, tool_name, *args, **kwargs):
        registered.append(tool_name)
        return original_pending(tool_call_id, tool_name, *args, **kwargs)

    monkeypatch.setattr(kill_registry, "register_pending", spy_pending)
    script = (
        "const bad = [];"
        "const check = async (label, fn) => {"
        "  try { await fn(); bad.push(label + ':ok'); }"
        "  catch (e) { bad.push(label + ':' + e.name); }"
        "};"
        "await check('null', () => tools.search(null));"
        "await check('number', () => tools.search(1));"
        "await check('array', () => tools.search(['x']));"
        "await check('object', () => tools.search({q: 'x'}));"
        "await check('opts-array', () => tools.search('x', []));"
        "await check('opts-string', () => tools.search('x', 'limit'));"
        "await check('opts-extra', () => tools.search('x', "
        "{limit: 1, other: 2}));"
        "await check('limit-zero', () => tools.search('x', {limit: 0}));"
        "await check('limit-high', () => tools.search('x', {limit: 21}));"
        "await check('limit-bool', () => tools.search('x', {limit: true}));"
        "await check('limit-float', () => tools.search('x', {limit: 1.5}));"
        "await check('limit-string', () => tools.search('x', {limit: '5'}));"
        "let valid = 0;"
        "for (let i = 0; i < 30; i++) {"
        "  const s = await tools.search('counted', {limit: 1});"
        "  const d = await tools.describe('counted');"
        "  if (s.total_matches === 1 && d.original_name === 'counted') valid++;"
        "}"
        "const result = await tools.counted({});"
        "return JSON.stringify({bad, valid, result});"
    )
    prev = set_final_tools(scope)
    try:
        out = provider.execute(code=script, timeout=60)
    finally:
        restore_final_tools(prev)
    observed = json.loads(out)
    assert observed["valid"] == 30
    assert observed["result"] == "ran:counted:"
    assert observed["bad"]
    for entry in observed["bad"]:
        label, outcome = entry.split(":", 1)
        assert outcome != "ok", entry
        assert outcome in {"TypeError", "SearchError"}, entry
    assert counted.executions == 1
    assert registered == ["counted"]
    after_records = {r["tool_call_id"] for r in kill_registry.list_in_flight()}
    assert after_records == before_records
