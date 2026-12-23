"""Tests for the Code Mode access model: NO / YES / ONLY effective exposure."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest

from wichy.agent.core import AgentCore
from wichy.llm_backend import called_tool, function
from wichy.mcp_host.tool_proxy import MCPToolProxy
from wichy.tools.base import BaseTool, ParametersModel
from wichy.tools.bash import BashTool
from wichy.tools.codemode.access import (
    CodeModeAccess,
    CodeModePolicy,
    build_scope,
    current_scope,
    final_tools_scope,
    get_final_tools,
    has_usable_codemode,
    is_direct_exposed,
    is_script_admitted,
    restore_final_tools,
    script_table,
    server_execution_active,
    server_execution_scope,
    set_final_tools,
)
from wichy.tools.codemode.config import CodemodeConfig
from wichy.tools.codemode.discovery import build_script_catalog, compose_description
from wichy.tools.codemode.tool import CodeModeTool
from wichy.tools.execution import child_scope, require_same_tools
from wichy.tools.helpers import get_tool_definitions
from wichy.tools.read_file import ReadFileTool


class _Params(ParametersModel):
    pass


class _Provider(BaseTool):
    """A marked BaseTool provider with controllable availability."""

    name = "access_provider"
    description = "marked Code Mode provider"
    parameters_model = _Params
    provides_codemode = True
    codemode = CodeModeAccess.YES

    @classmethod
    def is_available(cls) -> bool:
        return True

    def __init__(self, available: bool = True) -> None:
        self.is_available = lambda: available

    def execute(self, *args, **kwargs) -> str:
        return "provider"


class _MatrixTool(BaseTool):
    """A tool whose access level is chosen per instance."""

    description = "matrix tool"
    parameters_model = _Params

    def __init__(self, name: str, access: CodeModeAccess) -> None:
        self.name = name
        self.codemode = access
        self.called = False

    def execute(self, *args, **kwargs) -> str:
        self.called = True
        return self.name


class _FakeClient:
    def call_tool(self, tool_name, arguments):
        return "mcp"


def _mcp_proxy() -> MCPToolProxy:
    return MCPToolProxy(
        "render",
        _FakeClient(),
        {"name": "get_service", "description": "get", "inputSchema": {}},
    )


def _proxy_snapshot(proxy: MCPToolProxy):
    return (
        proxy.name,
        proxy.description,
        proxy.description_long,
        proxy.codemode,
        proxy.provides_codemode,
        id(proxy.parameters_model),
    )


# --- real _tool_call dispatch tests (lightweight concrete agent) -------------


class _AccessAgent(AgentCore):
    """Minimal concrete agent, same shape used by test_batch_tool_dispatch."""

    def __init__(self):
        super().__init__()
        self._name = "AccessAgent"
        self.model_str = "test-model"
        self.context = None

    @property
    def name(self) -> str:
        return self._name

    def _log(self, message) -> None:
        pass

    def _log_dict(self, data) -> None:
        pass

    def _execution_scope(self, tools):
        scope = child_scope(
            current_scope(),
            tools,
            policy=getattr(self, "_tool_policy", None),
            model=self.model_str,
        )
        return require_same_tools(scope, self.tools)


def _tool_call(name, call_id, **args):
    return called_tool(
        id=call_id,
        type="function",
        function=function(name=name, arguments=json.dumps(args)),
    )


def test_only_definition_follows_provider_context():
    """The same ONLY instance is hidden with a provider and exposed without one."""
    only = _MatrixTool("only_ctx", CodeModeAccess.ONLY)
    provider = _Provider()

    with_provider = [
        d["function"]["name"]
        for d in get_tool_definitions(
            [only, provider], build_scope([only, provider], provider_present=True)
        )
    ]
    without_provider = [
        d["function"]["name"]
        for d in get_tool_definitions(
            [only], build_scope([only], provider_present=False)
        )
    ]
    failing = _Provider(available=False)
    failing_provider = [
        d["function"]["name"]
        for d in get_tool_definitions(
            [only, failing],
            build_scope([only, failing], provider_present=False),
        )
    ]

    assert only.name not in with_provider
    assert only.name in without_provider
    assert only.name in failing_provider
    assert provider.name in with_provider


def test_unavailable_provider_does_not_count_as_usable():
    provider = _Provider(available=False)
    assert has_usable_codemode([provider]) is False
    assert has_usable_codemode([_Provider()]) is True


def test_only_direct_dispatch_follows_provider_context():
    """One ONLY instance: rejected with a provider, executed without one."""

    only = _MatrixTool("only_direct", CodeModeAccess.ONLY)
    agent = _AccessAgent()

    # Construction snapshot false: the direct fallback executes the instance.
    agent.tools = [only]
    agent._tool_policy = CodeModePolicy(False)
    result, multimodal = agent._tool_call([only], _tool_call(only.name, "c1"))
    assert only.called is True
    assert result["content"] == only.name
    assert multimodal is None

    # Construction snapshot true: the same instance is hidden and rejected,
    # regardless of the provider's current runtime availability.
    only.called = False
    provider = _Provider()
    agent.tools = [only, provider]
    agent._tool_policy = CodeModePolicy(True)
    result, multimodal = agent._tool_call([only, provider], _tool_call(only.name, "c2"))
    assert only.called is False
    assert 'There is no tool called "only_direct"' in result["content"]
    assert multimodal is None

    only.called = False
    unavailable_provider = _Provider(available=False)
    agent.tools = [only, unavailable_provider]
    result, multimodal = agent._tool_call(agent.tools, _tool_call(only.name, "c3"))
    assert only.called is False
    assert "There is no tool called" in result["content"]


def test_exposure_matrix_all_five_rows():
    provider = _Provider()
    rows = [
        (CodeModeAccess.ONLY, [provider], False),
        (CodeModeAccess.ONLY, [], True),
        (CodeModeAccess.YES, [provider], True),
        (CodeModeAccess.YES, [], True),
        (CodeModeAccess.NO, [provider], True),
    ]

    for access, extra, directly_exposed in rows:
        tool = _MatrixTool(f"matrix_{access.value}_{bool(extra)}", access)
        final_tools = [tool, *extra]

        assert is_direct_exposed(tool, final_tools) is directly_exposed
        assert has_usable_codemode(final_tools) is bool(extra)

        if extra:
            table = script_table(final_tools, server_execution=False)
            assert (tool in table) is (access is not CodeModeAccess.NO)
        else:
            # No usable provider means there is no script surface at all.
            assert not has_usable_codemode(final_tools)


def test_script_table_server_execution_excludes_only():
    yes = _MatrixTool("table_yes", CodeModeAccess.YES)
    only = _MatrixTool("table_only", CodeModeAccess.ONLY)
    no = _MatrixTool("table_no", CodeModeAccess.NO)
    tools = [yes, only, no]

    assert script_table(tools, server_execution=False) == [yes, only]
    assert script_table(tools, server_execution=True) == [yes]


def test_script_admission_matches_script_table_and_discovery():

    yes = _MatrixTool("admit_yes", CodeModeAccess.YES)
    only = _MatrixTool("admit_only", CodeModeAccess.ONLY)
    no = _MatrixTool("admit_no", CodeModeAccess.NO)
    task = _MatrixTool("task", CodeModeAccess.YES)
    task_agent = _MatrixTool("admit_task_agent", CodeModeAccess.YES)
    task_agent.is_task_agent_tool = True
    provider = _MatrixTool("admit_provider", CodeModeAccess.YES)
    provider.provides_codemode = True
    tools = [yes, only, no, task, task_agent, provider]

    for server_execution in (False, True):
        admitted = [t for t in tools if is_script_admitted(t, server_execution)]
        assert admitted == script_table(tools, server_execution=server_execution)
        entries = build_script_catalog(tools, server_execution=server_execution)
        assert sorted(t.name for t in admitted) == sorted(
            e.original_name for e in entries
        )


def test_only_present_in_script_table():
    only = _MatrixTool("only_script", CodeModeAccess.ONLY)
    yes = _MatrixTool("yes_script", CodeModeAccess.YES)

    prev = set_final_tools([only, yes, CodeModeTool()])
    try:
        table = CodeModeTool(
            sandbox=__import__("codemode_fixtures").FakeSandbox([], "")
        )._script_table()
    finally:
        restore_final_tools(prev)

    names = [t.name for t in table]
    assert "only_script" in names
    assert "yes_script" in names
    assert "codemode" not in names


def test_thread_local_restored():

    tool = _MatrixTool("tl1", CodeModeAccess.NO)

    assert get_final_tools() is None
    prev = set_final_tools([tool])
    assert get_final_tools() is not None
    restore_final_tools(prev)
    assert get_final_tools() is None


def test_thread_local_no_leak_across_batches():

    seen = {}

    def run_batch(label, tools):
        # Mimic _tool_call: set, then observe inside, then restore in finally.
        prev = None
        try:
            prev = set_final_tools(tools)
            seen[label] = [t.name for t in (get_final_tools() or [])]
        finally:
            restore_final_tools(prev)
        seen[label + "_after"] = get_final_tools()

    a = _MatrixTool("batch_a", CodeModeAccess.YES)
    b = _MatrixTool("batch_b", CodeModeAccess.YES)
    with ThreadPoolExecutor(max_workers=1) as ex:
        ex.submit(run_batch, "one", [a]).result()
        ex.submit(run_batch, "two", [b]).result()

    assert seen["one"] == ["batch_a"]
    assert seen["two"] == ["batch_b"]
    assert seen["one_after"] is None
    assert seen["two_after"] is None


def test_mcp_proxy_default_only():
    assert MCPToolProxy.codemode is CodeModeAccess.ONLY


def test_native_tool_access_split():
    # spot-check the access split (do not assert every class)

    assert ReadFileTool.codemode is CodeModeAccess.YES
    assert BashTool.codemode is CodeModeAccess.YES


def test_final_tools_scope_restores():

    assert get_final_tools() is None
    with final_tools_scope([object()]):
        assert get_final_tools() is not None
    assert get_final_tools() is None


def test_final_tools_scope_nested():

    outer = [object()]
    inner = [object()]
    with final_tools_scope(outer):
        assert get_final_tools() == outer
        with final_tools_scope(inner):
            assert get_final_tools() == inner
        assert get_final_tools() == outer
    assert get_final_tools() is None


def test_shared_proxy_attributes_unchanged_across_scopes():
    """Sequential and concurrent evaluations must not mutate a shared proxy."""
    proxy = _mcp_proxy()
    only = _MatrixTool("scope_only", CodeModeAccess.ONLY)
    provider = _Provider()
    before = _proxy_snapshot(proxy)

    with final_tools_scope([provider, only, proxy]):
        with_provider = [
            d["function"]["name"]
            for d in get_tool_definitions([provider, only, proxy], current_scope())
        ]
    with final_tools_scope([only, proxy]):
        without_provider = [
            d["function"]["name"]
            for d in get_tool_definitions([only, proxy], current_scope())
        ]

    assert only.name not in with_provider
    assert only.name in without_provider
    assert _proxy_snapshot(proxy) == before

    results = {}

    def worker(label, tools):
        with final_tools_scope(tools):
            scope = current_scope()
            results[label] = (
                [d["function"]["name"] for d in get_tool_definitions(tools, scope)],
                [t.name for t in script_table(scope, server_execution_active())],
            )

    with ThreadPoolExecutor(max_workers=2) as ex:
        first = ex.submit(worker, "with", [provider, only, proxy])
        second = ex.submit(worker, "without", [only, proxy])
        first.result()
        second.result()

    assert only.name not in results["with"][0]
    assert only.name in results["without"][0]
    assert proxy.name in results["with"][1]
    assert proxy.name in results["without"][1]
    assert _proxy_snapshot(proxy) == before


def test_server_script_table_excludes_only_tools():

    yes = _MatrixTool("srv_yes", CodeModeAccess.YES)
    only = _MatrixTool("srv_only", CodeModeAccess.ONLY)
    previous = set_final_tools([yes, only])
    try:
        with patch(
            "wichy.tools.codemode.tool.load_codemode_config",
            return_value=CodemodeConfig(True, 120.0, 200000),
        ):
            with server_execution_scope():
                assert CodeModeTool()._script_table() == [yes]
            assert set(CodeModeTool()._script_table()) == {yes, only}
    finally:
        restore_final_tools(previous)


def test_missing_scope_is_distinct_from_explicit_empty_scope():

    assert get_final_tools() is None
    prev = set_final_tools([])
    try:
        assert get_final_tools() == []
        with server_execution_scope():
            assert get_final_tools() == []
    finally:
        restore_final_tools(prev)
    assert get_final_tools() is None


def test_nested_server_scope_restores_both_scope_and_flag_with_tokens():

    prev = set_final_tools([_MatrixTool("tok", CodeModeAccess.ONLY)])
    try:
        with server_execution_scope():
            assert server_execution_active() is True
            assert get_final_tools() is not None
            with server_execution_scope():
                assert server_execution_active() is True
            assert server_execution_active() is True
        assert server_execution_active() is False
        assert get_final_tools() is not None
    finally:
        restore_final_tools(prev)


def test_direct_definitions_preserve_order_and_snapshot_exposure():
    a = _MatrixTool("order_a", CodeModeAccess.NO)
    only = _MatrixTool("order_only", CodeModeAccess.ONLY)
    yes = _MatrixTool("order_yes", CodeModeAccess.YES)
    provider = _Provider()
    scope = build_scope([a, only, yes, provider], provider_present=True)
    names = [d["function"]["name"] for d in get_tool_definitions(scope.tools, scope)]
    assert names == ["order_a", "order_yes", "access_provider"]


def test_server_description_is_yes_only_even_with_only_in_scope():

    provider = _Provider()
    yes = _MatrixTool("desc_yes", CodeModeAccess.YES)
    only = _MatrixTool("desc_only", CodeModeAccess.ONLY)
    scope = build_scope(
        [yes, only, provider], provider_present=True, server_execution=True
    )
    desc = compose_description(provider, scope.tools, scope).description
    assert "desc_yes" in desc
    assert "desc_only" not in desc
    assert "This server surface exposes YES tools only." in desc
    assert "Script tool catalog (1 tool):" in desc


def test_get_tool_definitions_without_scope_is_allow_all_and_stable():
    only = _MatrixTool("snap_only", CodeModeAccess.ONLY)
    provider = _Provider()
    before = [d["function"]["name"] for d in get_tool_definitions([only, provider])]
    assert before == ["snap_only", "access_provider"]
    provider.is_available = lambda: False
    after = [d["function"]["name"] for d in get_tool_definitions([only, provider])]
    assert after == before
    assert [d["function"]["name"] for d in get_tool_definitions([only])] == [
        "snap_only"
    ]


def test_get_tool_definitions_rejects_mismatched_explicit_scope():
    only = _MatrixTool("mismatch_only", CodeModeAccess.ONLY)
    provider = _Provider()
    scope = build_scope([only], provider_present=False)
    with pytest.raises(ValueError):
        get_tool_definitions([only, provider], scope)
    same_shape = build_scope(
        [_MatrixTool("mismatch_only", CodeModeAccess.ONLY)], provider_present=False
    )
    with pytest.raises(ValueError):
        get_tool_definitions([only], same_shape)
