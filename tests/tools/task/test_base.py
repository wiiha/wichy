"""Tests for TaskAgent turn-count messaging, driven through the real loop."""

from __future__ import annotations

import json
import os
from typing import Any, Optional
from unittest.mock import MagicMock, Mock, patch

from pydantic import ConfigDict

import pytest

from wichy.tools.base import BaseTool, ParametersModel
from wichy.tools.codemode.access import (
    CodeModeAccess,
    build_scope,
    scope_context,
)
from wichy.tools.codemode.config import CodemodeConfig
from wichy.tools.codemode.tool import CodeModeTool, RESERVED_SCRIPT_ARGUMENTS
from wichy.tools.helpers import get_tool_definitions
from wichy.mcp_host.tool_proxy import MCPToolProxy
from wichy.tools.task.agent_definitions import (
    bash_agent,
    explore_agent,
    general_purpose_agent,
    web_research_agent,
)
from wichy.tools.task.base import TaskAgent, TaskAgentDefinitionBase
from wichy.tools.task.codemode import (
    add_opted_in_codemode,
    remove_codemode_providers,
)
from wichy.tools.task.data_analysis_agent import data_analysis_agent
import wichy.tools.task.base as task_base


class EchoParams(ParametersModel):
    pass


class EchoTool(BaseTool):
    name = "echo"
    description = "returns a fixed string"
    parameters_model = EchoParams

    def execute(self, **kwargs: Any) -> str:
        return "echoed"


@pytest.fixture(autouse=True)
def _isolate_cwd(tmp_path, monkeypatch):
    """Context/event files are CWD-relative; keep them out of the repo, and
    silence the event log (this file tests turn messaging, not events)."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(TaskAgent, "_emit_event", lambda self, *a, **k: None)


def _make_agent(max_turns: Optional[int]) -> TaskAgent:
    definition = TaskAgentDefinitionBase(
        name="test-agent",
        description="A test agent",
        system_prompt="You are a test agent.",
    )
    return TaskAgent(
        agent_definition=definition,
        prompt="Do something.",
        model="test/model",
        all_tools_not_instantiated=[EchoTool],
        max_turns=max_turns,
    )


def _response(with_tool_call: bool) -> MagicMock:
    response = MagicMock()
    response.message.content = "ok"
    response.message.reasoning = None
    if with_tool_call:
        item = MagicMock()
        item.id = "call-1"
        item.function.name = "echo"
        item.function.arguments = json.dumps({})
        response.message.tool_calls = [item]
        response.message.finish_reason = "tool_calls"
    else:
        response.message.tool_calls = None
        response.message.finish_reason = "stop"
    return response


def _drive(max_turns: int) -> TaskAgent:
    """Run the real loop, replying with a tool call until the last turn.

    The loop asks for tools on every round except the final tool-free one, so
    the reminder path executes for real instead of being re-implemented here.
    """
    agent = _make_agent(max_turns)
    state = {"n": 0}

    def mock_call(*_args: Any, **_kwargs: Any) -> MagicMock:
        n = state["n"]
        state["n"] += 1
        return _response(with_tool_call=n < max_turns - 1)

    with patch("wichy.tools.task.base.call", side_effect=mock_call):
        agent._process()
    return agent


def _reminders(agent: TaskAgent) -> list[str]:
    return [
        msg["content"]
        for msg in agent.context()
        if msg["role"] == "user" and "turns remaining" in msg["content"]
    ]


def test_initial_system_prompt_states_total_turns() -> None:
    """When max_turns is set, the system prompt mentions the total once."""
    agent = _make_agent(max_turns=10)
    system_message = agent.context()[0]
    assert system_message["role"] == "system"
    assert "You have 10 turns available for this task." in system_message["content"]


def test_initial_system_prompt_no_turns_when_unlimited() -> None:
    """When max_turns is None, no turn count text appears in system prompt."""
    agent = _make_agent(max_turns=None)
    assert "turns" not in agent.context()[0]["content"].lower()


@pytest.mark.parametrize(
    "max_turns,expected_remaining",
    [
        (2, [1]),
        (3, [2, 1]),
        (4, [3, 2, 1]),
        (6, [5, 4, 3, 2, 1]),
        (7, [5, 4, 3, 2, 1]),
        (10, [5, 4, 3, 2, 1]),
    ],
)
def test_the_loop_injects_one_reminder_per_late_turn(
    max_turns: int, expected_remaining: list[int]
) -> None:
    """The real loop reminds exactly on the turns at or below the threshold."""
    agent = _drive(max_turns)
    assert _reminders(agent) == [
        f"You have {n} turns remaining for this task." for n in expected_remaining
    ]
    assert all("You have 0 turns remaining" not in m for m in _reminders(agent))


def test_the_loop_leaves_the_system_prompt_untouched() -> None:
    """Late reminders are appended; the initial system message never changes."""
    agent = _make_agent(max_turns=5)
    original = agent.context()[0]["content"]

    state = {"n": 0}

    def mock_call(*_args: Any, **_kwargs: Any) -> MagicMock:
        n = state["n"]
        state["n"] += 1
        return _response(with_tool_call=n < 4)

    with patch("wichy.tools.task.base.call", side_effect=mock_call):
        agent._process()

    assert agent.context()[0]["content"] == original
    assert _reminders(agent) != []


_WARNING = "This is your last turn with tools available"


def _turn_messages(agent: TaskAgent) -> list[str]:
    return [
        msg["content"]
        for msg in agent.context()
        if msg["role"] == "user"
        and ("turns remaining" in msg["content"] or _WARNING in msg["content"])
    ]


def test_last_turn_warning_precedes_the_last_tool_enabled_call() -> None:
    """The warning fires once, before the final tool-enabled call's reminder."""
    agent = _drive(3)
    messages = _turn_messages(agent)
    assert messages[0].startswith(_WARNING)
    assert sum(_WARNING in m for m in messages) == 1
    assert messages == [
        messages[0],
        "You have 2 turns remaining for this task.",
        "You have 1 turns remaining for this task.",
    ]


def test_last_turn_warning_absent_without_a_penultimate_turn() -> None:
    """max_turns=2 has no separate last-tool-enabled turn, so no warning."""
    agent = _drive(2)
    assert all(_WARNING not in m for m in _turn_messages(agent))


def test_single_turn_tool_call_falls_back_to_summary() -> None:
    """max_turns=1 with a tool call still makes the tool-free final call."""
    agent = _make_agent(1)
    final = _response(with_tool_call=False)
    final.message.content = "final answer"
    responses = [_response(with_tool_call=True), final]
    state = {"n": 0}
    calls: list[Any] = []

    def mock_call(*args: Any, **kwargs: Any) -> MagicMock:
        calls.append(kwargs.get("tool_defs", args[1] if len(args) > 1 else None))
        response = responses[state["n"]]
        state["n"] += 1
        return response

    with patch("wichy.tools.task.base.call", side_effect=mock_call):
        result = agent._process()

    assert result == "final answer"
    assert len(calls) == 2
    assert calls[0] is not None
    assert calls[1] is None
    contents = [msg["content"] for msg in agent.context() if msg["role"] == "user"]
    assert any("No more tool calls are allowed" in c for c in contents)


def _make_agent_with_tools(tools: Any) -> TaskAgent:
    definition = TaskAgentDefinitionBase(
        name="test-agent",
        description="A test agent",
        system_prompt="You are a test agent.",
    )
    return TaskAgent(
        agent_definition=definition,
        prompt="Do something.",
        model="test/model",
        all_tools_not_instantiated=tools,
    )


def test_tool_class_entries_are_instantiated() -> None:
    """A bare class entry is constructed as before."""
    agent = _make_agent_with_tools([EchoTool])
    assert len(agent.tools) == 1
    assert isinstance(agent.tools[0], EchoTool)


def test_tool_instance_entries_keep_identity() -> None:
    """A ready instance is used as-is, not reconstructed."""
    instance = EchoTool()
    agent = _make_agent_with_tools([instance])
    assert agent.tools[0] is instance


def test_tool_factory_entries_are_called() -> None:
    """A zero-argument factory is invoked to build the tool."""
    agent = _make_agent_with_tools([lambda: EchoTool()])
    assert len(agent.tools) == 1
    assert isinstance(agent.tools[0], EchoTool)


def test_mock_class_entry_flows_through_without_type_check() -> None:
    """A Mock class is callable and its result is accepted untyped."""

    mock_tool = Mock()
    mock_tool.name = "test_tool"
    agent = _make_agent_with_tools([mock_tool.__class__])

    assert len(agent.tools) == 1
    assert isinstance(agent.tools[0], Mock)


def test_task_scope_inherits_server_restriction_and_uses_own_snapshot():

    agent = _make_agent(max_turns=1)
    parent = build_scope(
        [], provider_present=False, server_execution=True, model="parent-model"
    )
    with scope_context(parent):
        child = agent._execution_scope(agent.tools)
    assert child.server_execution is True
    assert child.policy.provider_present is False
    assert child.model == agent.model_str
    assert child.tools == tuple(agent.tools)


class _AlphaTool(BaseTool):
    name = "quux_alpha"
    description = "alpha only"
    parameters_model = EchoParams
    codemode = CodeModeAccess.YES

    def execute(self, **kwargs: Any) -> str:
        return "alpha"


class _BetaTool(BaseTool):
    name = "zorp_beta"
    description = "beta only"
    parameters_model = EchoParams
    codemode = CodeModeAccess.YES

    def execute(self, **kwargs: Any) -> str:
        return "beta"


def _set_codemode_enabled(monkeypatch: pytest.MonkeyPatch, enabled: bool) -> None:
    cfg = CodemodeConfig(enabled, 120.0, 200000)
    monkeypatch.setattr("wichy.tools.codemode.config.load", lambda *a, **k: cfg)
    monkeypatch.setattr(
        "wichy.tools.codemode.tool.load_codemode_config", lambda *a, **k: cfg
    )


def _make_agent_from_definition(
    definition: TaskAgentDefinitionBase, tools: Any
) -> TaskAgent:
    return TaskAgent(
        agent_definition=definition,
        prompt="Do something.",
        model="test/model",
        all_tools_not_instantiated=tools,
    )


def _capture_user_console(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    printed: list[str] = []
    monkeypatch.setattr(
        "wichy.tools.task.codemode.user_console.print",
        lambda msg, **_: printed.append(str(msg)),
    )
    return printed


class _SnapshotProvider(BaseTool):
    name = "prov"
    description = "provider"
    parameters_model = EchoParams
    provides_codemode = True

    @classmethod
    def is_available(cls) -> bool:
        return True

    def execute(self, **kwargs: Any) -> str:
        return "ok"


def test_opted_in_task_captures_fresh_provider_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_codemode_enabled(monkeypatch, True)
    definition = TaskAgentDefinitionBase(
        name="snapshot-agent",
        description="snapshot",
        system_prompt="You are a test agent.",
        enable_codemode=True,
    )
    agent = _make_agent_from_definition(definition, [EchoTool])
    providers = [t for t in agent.tools if getattr(t, "provides_codemode", False)]
    assert len(providers) == 1
    assert isinstance(providers[0], CodeModeTool)
    assert agent.provider_present is True
    _set_codemode_enabled(monkeypatch, False)
    assert agent._execution_scope(agent.tools).policy.provider_present is True


def test_non_opted_task_explicitly_removes_provider_candidates() -> None:
    definition = TaskAgentDefinitionBase(
        name="non-opted-removal",
        description="non opted",
        system_prompt="You are a test agent.",
        tools=["echo"],
    )
    agent = _make_agent_from_definition(definition, [_SnapshotProvider(), EchoTool])
    assert [t.name for t in agent.tools] == ["echo"]
    assert agent.provider_present is False


def test_opted_in_global_disabled_warns_and_keeps_direct_mcp_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    class _Client:
        def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> str:
            return "mcp"

    proxy = MCPToolProxy(
        "srv", _Client(), {"name": "get", "description": "get", "inputSchema": {}}
    )
    _set_codemode_enabled(monkeypatch, False)
    printed = _capture_user_console(monkeypatch)
    definition = TaskAgentDefinitionBase(
        name="disabled-cm",
        description="disabled",
        system_prompt="You are a test agent.",
        enable_codemode=True,
    )
    agent = _make_agent_from_definition(definition, [EchoTool, proxy])
    assert not any(getattr(t, "provides_codemode", False) for t in agent.tools)
    assert agent.provider_present is False
    assert any("global codemode.enabled is false" in m for m in printed)
    defs = get_tool_definitions(agent.tools, agent._execution_scope(agent.tools))
    assert proxy.name in [d["function"]["name"] for d in defs]


def test_opted_in_not_tools_exclusion_warns_and_inserts_no_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_codemode_enabled(monkeypatch, True)
    printed = _capture_user_console(monkeypatch)
    definition = TaskAgentDefinitionBase(
        name="excluded-cm",
        description="excluded",
        system_prompt="You are a test agent.",
        enable_codemode=True,
        not_tools=["CODE*"],
    )
    agent = _make_agent_from_definition(definition, [EchoTool])
    assert not any(getattr(t, "provides_codemode", False) for t in agent.tools)
    assert agent.provider_present is False
    assert any("not_tools excludes codemode" in m for m in printed)


def test_codemode_allowlist_has_no_missing_tool_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logged: list[str] = []
    monkeypatch.setattr(
        task_base.console_task_agents, "log", lambda msg: logged.append(str(msg))
    )
    definition = TaskAgentDefinitionBase(
        name="allow-codemode",
        description="allow",
        system_prompt="You are a test agent.",
        tools=["codemode"],
    )
    agent = _make_agent_from_definition(definition, [EchoTool])
    assert not any(getattr(t, "provides_codemode", False) for t in agent.tools)
    assert not any("codemode" in m and "does not exist" in m for m in logged), logged


def test_provider_removal_cannot_expand_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_codemode_enabled(monkeypatch, True)
    definition = TaskAgentDefinitionBase(
        name="no-expand",
        description="no expand",
        system_prompt="You are a test agent.",
        tools=["echo"],
        enable_codemode=True,
    )
    agent = _make_agent_from_definition(
        definition, [_SnapshotProvider(), EchoTool, _AlphaTool]
    )
    assert [t.name for t in agent.tools] == ["echo", "codemode"]
    assert agent.provider_present is True


def test_opted_in_task_gets_exactly_one_fresh_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_codemode_enabled(monkeypatch, True)
    candidate = CodeModeTool()
    definition = TaskAgentDefinitionBase(
        name="fresh-provider",
        description="fresh",
        system_prompt="You are a test agent.",
        enable_codemode=True,
    )
    first = _make_agent_from_definition(definition, [candidate, EchoTool])
    second = _make_agent_from_definition(definition, [candidate, EchoTool])
    first_providers = [t for t in first.tools if getattr(t, "provides_codemode", False)]
    second_providers = [
        t for t in second.tools if getattr(t, "provides_codemode", False)
    ]
    assert len(first_providers) == 1 and len(second_providers) == 1
    assert first_providers[0] is not candidate
    assert second_providers[0] is not candidate
    assert first_providers[0] is not second_providers[0]


def test_opted_in_task_indexes_only_its_own_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_codemode_enabled(monkeypatch, True)
    alpha_definition = TaskAgentDefinitionBase(
        name="alpha-index",
        description="alpha",
        system_prompt="You are a test agent.",
        tools=["quux_alpha"],
        enable_codemode=True,
    )
    beta_definition = TaskAgentDefinitionBase(
        name="beta-index",
        description="beta",
        system_prompt="You are a test agent.",
        tools=["zorp_beta"],
        enable_codemode=True,
    )
    alpha = _make_agent_from_definition(alpha_definition, [_AlphaTool(), _BetaTool()])
    beta = _make_agent_from_definition(beta_definition, [_AlphaTool(), _BetaTool()])
    alpha_defs = get_tool_definitions(alpha.tools, alpha._execution_scope(alpha.tools))
    beta_defs = get_tool_definitions(beta.tools, beta._execution_scope(beta.tools))
    alpha_index = next(d for d in alpha_defs if d["function"]["name"] == "codemode")[
        "function"
    ]["description"]
    beta_index = next(d for d in beta_defs if d["function"]["name"] == "codemode")[
        "function"
    ]["description"]
    assert "quux_alpha" in alpha_index and "zorp_beta" not in alpha_index
    assert "zorp_beta" in beta_index and "quux_alpha" not in beta_index


def test_builtin_definitions_default_off_and_non_opted_definitions_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    for definition in (
        bash_agent,
        explore_agent,
        general_purpose_agent,
        web_research_agent,
        data_analysis_agent,
    ):
        assert definition.enable_codemode is False

    _set_codemode_enabled(monkeypatch, True)
    definition = TaskAgentDefinitionBase(
        name="non-opted-unchanged",
        description="unchanged",
        system_prompt="You are a test agent.",
        tools=["echo"],
    )
    agent = _make_agent_from_definition(
        definition, [EchoTool, CodeModeTool(), _AlphaTool()]
    )
    assert [t.name for t in agent.tools] == ["echo"]
    defs = get_tool_definitions(agent.tools, agent._execution_scope(agent.tools))
    assert [d["function"]["name"] for d in defs] == ["echo"]


def _quickjs_available() -> bool:
    try:
        import quickjs  # noqa: F401

        return True
    except Exception:
        return False


_real = pytest.mark.skipif(
    os.environ.get("WICHY_CODEMODE_REAL") == "0" or not _quickjs_available(),
    reason="real QuickJS backend disabled or unavailable",
)


@_real
def test_task_nested_model_aware_tool_gets_host_model_and_rejects_script_reserved_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    class StrictModelParams(ParametersModel):
        model_config = ConfigDict(extra="forbid")
        value: str = ""

    seen: list[dict[str, Any]] = []

    class ModelAwareNestedTool(BaseTool):
        name = "model_probe"
        description = "Records the host model passed by the task agent"
        parameters_model = StrictModelParams
        model_aware = True
        codemode = CodeModeAccess.YES

        def execute(self, **kwargs: Any) -> str:
            seen.append(dict(kwargs))
            return "host-model=" + str(kwargs.get("model_str"))

    _set_codemode_enabled(monkeypatch, True)
    definition = TaskAgentDefinitionBase(
        name="model-aware-task",
        description="model aware nested call",
        system_prompt="You are a test agent.",
        tools=["model_probe"],
        enable_codemode=True,
    )
    agent = _make_agent_from_definition(definition, [ModelAwareNestedTool()])
    agent.model_str = "host/model-selection"
    keys = sorted(RESERVED_SCRIPT_ARGUMENTS)
    code = (
        f"const keys = {json.dumps(keys)};"
        "const out = [];"
        "for (const key of keys) {"
        "  const args = {value: 'forged'}; args[key] = 'forged';"
        "  try { await tools.model_probe(args); out.push(key + '=EXECUTED'); }"
        "  catch (e) { out.push(key + '=' + String(e && e.message)); }"
        "}"
        "const host = await tools.model_probe({value: 'ok'});"
        "out.push('host=' + host);"
        "return out.join('|');"
    )
    item = MagicMock()
    item.id = "call-codemode-model"
    item.function.name = "codemode"
    item.function.arguments = json.dumps({"code": code, "timeout": 20})
    first = _response(with_tool_call=False)
    first.message.finish_reason = "tool_calls"
    first.message.tool_calls = [item]
    final = _response(with_tool_call=False)
    final.message.content = "finished"
    state = {"n": 0}

    def mock_call(*_args: Any, **_kwargs: Any) -> MagicMock:
        state["n"] += 1
        return first if state["n"] == 1 else final

    with patch("wichy.tools.task.base.call", side_effect=mock_call):
        assert agent._process() == "finished"

    assert seen == [{"value": "ok", "model_str": "host/model-selection"}]
    tool_results = [msg["content"] for msg in agent.context() if msg["role"] == "tool"]
    assert tool_results
    lines = tool_results[-1].split("|")
    assert len(lines) == len(keys) + 1
    for key, line in zip(keys, lines):
        assert line.startswith(f"{key}=")
        assert "EXECUTED" not in line
        assert "reserved argument" in line
        assert key in line
    assert lines[-1] == "host=host-model=host/model-selection"


def test_base_tool_does_not_forward_host_model_to_arbitrary_kwargs_tool() -> None:
    seen: list[dict[str, Any]] = []

    class OpaqueProxyLikeParams(ParametersModel):
        value: str = ""

    class OpaqueProxyLikeTool(BaseTool):
        name = "opaque_proxy"
        description = "Accepts arbitrary kwargs but is not model-aware"
        parameters_model = OpaqueProxyLikeParams

        def execute(self, **kwargs: Any) -> str:
            seen.append(dict(kwargs))
            return "ok"

    tool = OpaqueProxyLikeTool()
    assert tool.validate_and_execute(value="alpha", _model_str="host/model") == "ok"
    assert seen == [{"value": "alpha"}]
    schema = tool.metadata_parameters_schema()
    assert "model_str" not in schema.get("properties", {})
    assert "model_str" not in json.dumps(tool.to_function_definition())


def test_adapter_removes_candidates_and_adds_one_opted_in_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    _set_codemode_enabled(monkeypatch, True)
    definition = TaskAgentDefinitionBase(
        name="adapter-boundary",
        description="adapter",
        system_prompt="You are a test agent.",
        tools=["echo", "codemode"],
        enable_codemode=True,
    )
    candidates = remove_codemode_providers([_SnapshotProvider(), EchoTool()])
    result = add_opted_in_codemode(
        candidates, definition, task_base._matches_tool_patterns
    )
    assert [t.name for t in result] == ["echo", "codemode"]
    assert len([t for t in result if getattr(t, "provides_codemode", False)]) == 1


def test_task_agent_preserves_generic_missing_tool_warning() -> None:
    logged: list[str] = []
    with patch.object(task_base.console_task_agents, "log", logged.append):
        agent = TaskAgent(
            agent_definition=TaskAgentDefinitionBase(
                name="adapter-warning",
                description="adapter",
                system_prompt="You are a test agent.",
                tools=["missing_tool"],
            ),
            prompt="Do something.",
            model="test/model",
            all_tools_not_instantiated=[EchoTool],
        )
    assert agent.tools == []
    assert any("missing_tool" in m and "does not exist" in m for m in logged)
