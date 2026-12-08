"""Tests for the Code Mode access model: NO / YES / ONLY effective exposure."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from wichy.agent.core import AgentCore
from wichy.llm_backend import called_tool, function
from wichy.mcp_host.tool_proxy import MCPToolProxy
from wichy.tools.base import BaseTool, ParametersModel
from wichy.tools.codemode.access import (
    CodeModeAccess,
    final_tools_scope,
    has_usable_codemode,
    is_direct_exposed,
    restore_final_tools,
    script_table,
    server_execution_active,
    server_execution_scope,
    set_final_tools,
)
from wichy.tools.codemode.tool import CodeModeTool
from wichy.tools.helpers import get_tool_definitions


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
        d["function"]["name"] for d in get_tool_definitions([only, provider])
    ]
    without_provider = [d["function"]["name"] for d in get_tool_definitions([only])]
    failing_provider = [
        d["function"]["name"]
        for d in get_tool_definitions([only, _Provider(available=False)])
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

    # No usable provider: the direct fallback executes the same instance.
    result, multimodal = agent._tool_call([only], _tool_call(only.name, "c1"))
    assert only.called is True
    assert result["content"] == only.name
    assert multimodal is None

    # Passing provider: the same instance is hidden and rejected.
    only.called = False
    result, multimodal = agent._tool_call(
        [only, _Provider()], _tool_call(only.name, "c2")
    )
    assert only.called is False
    assert 'There is no tool called "only_direct"' in result["content"]
    assert multimodal is None

    # Availability-failing provider: fallback applies again.
    only.called = False
    result, multimodal = agent._tool_call(
        [only, _Provider(available=False)], _tool_call(only.name, "c3")
    )
    assert only.called is True
    assert result["content"] == only.name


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
    from wichy.tools.codemode.access import get_final_tools

    tool = _MatrixTool("tl1", CodeModeAccess.NO)

    assert get_final_tools() is None
    prev = set_final_tools([tool])
    assert get_final_tools() is not None
    restore_final_tools(prev)
    assert get_final_tools() is None


def test_thread_local_no_leak_across_batches():
    from wichy.tools.codemode.access import get_final_tools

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
    from wichy.tools.read_file import ReadFileTool
    from wichy.tools.bash import BashTool

    assert ReadFileTool.codemode is CodeModeAccess.YES
    assert BashTool.codemode is CodeModeAccess.NO


def test_final_tools_scope_restores():
    from wichy.tools.codemode.access import get_final_tools

    assert get_final_tools() is None
    with final_tools_scope([object()]):
        assert get_final_tools() is not None
    assert get_final_tools() is None


def test_final_tools_scope_nested():
    from wichy.tools.codemode.access import get_final_tools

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
            d["function"]["name"] for d in get_tool_definitions([provider, only, proxy])
        ]
    with final_tools_scope([only, proxy]):
        without_provider = [
            d["function"]["name"] for d in get_tool_definitions([only, proxy])
        ]

    assert only.name not in with_provider
    assert only.name in without_provider
    assert _proxy_snapshot(proxy) == before

    results = {}

    def worker(label, tools):
        with final_tools_scope(tools):
            results[label] = (
                [d["function"]["name"] for d in get_tool_definitions(tools)],
                [t.name for t in script_table(tools, server_execution_active())],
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
    from wichy.tools.codemode.config import CodemodeConfig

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
