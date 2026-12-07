"""Tests for the Code Mode access model (Increment 1b): NO / YES / ONLY."""

from __future__ import annotations

import json

from wichy.agent.core import AgentCore
from wichy.llm_backend import called_tool, function
from wichy.tools.codemode.access import CodeModeAccess


def test_only_hidden_from_definitions():
    from wichy.tools.helpers import get_tool_definitions
    from wichy.tools.base import BaseTool, ParametersModel

    class P(ParametersModel):
        pass

    class OnlyTool(BaseTool):
        name = "onlytool"
        description = "only"
        parameters_model = P
        codemode = CodeModeAccess.ONLY

        def execute(self, *a, **k):
            return "x"

    class NormTool(BaseTool):
        name = "normtool"
        description = "n"
        parameters_model = P
        codemode = CodeModeAccess.NO

        def execute(self, *a, **k):
            return "x"

    defs = get_tool_definitions([OnlyTool(), NormTool()])
    names = [d["function"]["name"] for d in defs]
    assert "onlytool" not in names
    assert "normtool" in names


# --- real _tool_call backstop test (lightweight concrete agent) -------------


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


def test_only_backstop_returns_unknown(monkeypatch):
    """An ONLY tool is never executed directly; it yields the unknown-tool text."""
    from wichy.tools.base import BaseTool, ParametersModel

    class P(ParametersModel):
        pass

    executed = {"called": False}

    class OnlyTool(BaseTool):
        name = "backstop_only"
        description = "only"
        parameters_model = P
        codemode = CodeModeAccess.ONLY

        def execute(self, *a, **k):
            executed["called"] = True
            return "x"

    tool = OnlyTool()
    agent = _AccessAgent()
    result, multimodal = agent._tool_call([tool], _tool_call("backstop_only", "c1"))

    assert executed["called"] is False
    assert 'There is no tool called "backstop_only"' in result["content"]
    assert multimodal is None


def test_only_present_in_script_table():
    from wichy.tools.codemode.access import (
        set_final_tools,
        restore_final_tools,
    )
    from wichy.tools.base import BaseTool, ParametersModel
    from wichy.tools.codemode.tool import CodeModeTool

    class P(ParametersModel):
        pass

    class OnlyTool(BaseTool):
        name = "onlytool2"
        description = "only"
        parameters_model = P
        codemode = CodeModeAccess.ONLY

        def execute(self, *a, **k):
            return "x"

    prev = set_final_tools([OnlyTool(), CodeModeTool()])
    try:
        table = CodeModeTool(
            sandbox=__import__("codemode_fixtures").FakeSandbox([], "")
        )._script_table()
    finally:
        restore_final_tools(prev)
    names = [t.name for t in table]
    assert "onlytool2" in names
    assert "codemode" not in names


def test_thread_local_restored():
    from wichy.tools.codemode.access import (
        set_final_tools,
        get_final_tools,
        restore_final_tools,
    )
    from wichy.tools.base import BaseTool, ParametersModel

    class P(ParametersModel):
        pass

    class T(BaseTool):
        name = "tl1"
        description = "d"
        parameters_model = P

        def execute(self, *a, **k):
            return "x"

    assert get_final_tools() is None
    prev = set_final_tools([T()])
    assert get_final_tools() is not None
    restore_final_tools(prev)
    assert get_final_tools() is None


def test_thread_local_no_leak_across_batches():
    from concurrent.futures import ThreadPoolExecutor
    from wichy.tools.codemode.access import (
        CodeModeAccess,
        set_final_tools,
        restore_final_tools,
        get_final_tools,
    )
    from wichy.tools.base import BaseTool, ParametersModel

    class P(ParametersModel):
        pass

    class A(BaseTool):
        name = "batch_a"
        description = "a"
        parameters_model = P
        codemode = CodeModeAccess.YES

        def execute(self, *a, **k):
            return "a"

    class B(BaseTool):
        name = "batch_b"
        description = "b"
        parameters_model = P
        codemode = CodeModeAccess.YES

        def execute(self, *a, **k):
            return "b"

    seen = {}

    def run_batch(label, tools):
        # Mimic _tool_call: set, then observe inside, then restore in finally.
        prev = None
        try:
            prev = set_final_tools(tools)
            seen[label] = [t.name for t in (get_final_tools() or [])]
        finally:
            restore_final_tools(prev)
        # After restore, a FRESH observation must see the pre-existing value (None).
        seen[label + "_after"] = get_final_tools()

    with ThreadPoolExecutor(max_workers=1) as ex:
        ex.submit(run_batch, "one", [A()]).result()
        ex.submit(run_batch, "two", [B()]).result()

    assert seen["one"] == ["batch_a"]
    assert seen["two"] == ["batch_b"]
    assert seen["one_after"] is None
    assert seen["two_after"] is None


def test_mcp_proxy_default_yes():
    from wichy.mcp_host.tool_proxy import MCPToolProxy
    from wichy.tools.codemode.access import CodeModeAccess

    assert MCPToolProxy.codemode is CodeModeAccess.YES


def test_native_tool_access_split():
    from wichy.tools.codemode.access import CodeModeAccess

    # spot-check the access split (do not assert every class)
    from wichy.tools.read_file import ReadFileTool
    from wichy.tools.bash import BashTool

    assert ReadFileTool.codemode is CodeModeAccess.YES
    assert BashTool.codemode is CodeModeAccess.NO


def test_final_tools_scope_restores():
    from wichy.tools.codemode.access import final_tools_scope, get_final_tools

    assert get_final_tools() is None
    with final_tools_scope([object()]):
        assert get_final_tools() is not None
    assert get_final_tools() is None


def test_final_tools_scope_nested():
    from wichy.tools.codemode.access import final_tools_scope, get_final_tools

    outer = [object()]
    inner = [object()]
    with final_tools_scope(outer):
        assert get_final_tools() == outer
        with final_tools_scope(inner):
            assert get_final_tools() == inner
        assert get_final_tools() == outer
    assert get_final_tools() is None


def test_tool_predicates():
    from wichy.tools.base import BaseTool, ParametersModel
    from wichy.tools.codemode.access import CodeModeAccess

    class P(ParametersModel):
        pass

    class OnlyTool(BaseTool):
        name = "pred_only"
        description = "only"
        parameters_model = P
        codemode = CodeModeAccess.ONLY

        def execute(self, *a, **k):
            return "x"

    class NormTool(BaseTool):
        name = "pred_norm"
        description = "norm"
        parameters_model = P
        codemode = CodeModeAccess.NO

        def execute(self, *a, **k):
            return "x"

    assert OnlyTool.is_visible_to_model() is False
    assert OnlyTool.is_direct_call_target() is False
    assert NormTool.is_visible_to_model() is True
    assert NormTool.is_direct_call_target() is True


def test_server_script_table_excludes_only_tools():
    from wichy.tools.codemode.access import (
        restore_final_tools,
        server_execution_scope,
        set_final_tools,
    )
    from wichy.tools.codemode.tool import CodeModeTool
    from wichy.tools.codemode.config import CodemodeConfig
    from unittest.mock import patch
    from wichy.tools.base import BaseTool, ParametersModel

    class P(ParametersModel):
        pass

    class LocalTool(BaseTool):
        description = "local"
        parameters_model = P

        def __init__(self, name, access):
            self.name = name
            self.codemode = access

        def execute(self, *args, **kwargs):
            return self.name

    yes = LocalTool("yes", CodeModeAccess.YES)
    only = LocalTool("only", CodeModeAccess.ONLY)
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
