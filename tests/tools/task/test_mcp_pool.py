"""Tests for MCP proxy pool assembly in the `task` tool."""

import json
from types import SimpleNamespace
from typing import Any

import pytest

from wichy.hooks.context_access import set_active_context
from wichy.mcp_host.manager import get_mcp_manager
from wichy.mcp_host.tool_proxy import MCPToolProxy
from wichy.tools.base import BaseTool, ParametersModel
from wichy.tools.registry import get_all_tools
from wichy.tools.task.base import TaskAgent, TaskAgentDefinitionBase
from wichy.tools.task_tool import TaskAgentTool
from wichy.tools.codemode.config import CodemodeConfig
from wichy.tools.codemode.tool import CodeModeTool
from wichy.llm_backend import called_tool, function
from wichy.tools.codemode.access import (
    current_scope,
    final_tools_scope,
    has_usable_codemode,
)
from wichy.tools.helpers import get_tool_definitions
import wichy.tools.task.base as task_base


class _ProxyClient:
    """Minimal MCP client stand-in; the pool tests never call tools."""

    def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> str:
        return "ok"


class _NativeParams(ParametersModel):
    pass


class _EchoParams(ParametersModel):
    pass


class _EchoTool(BaseTool):
    name = "echo"
    description = "returns a fixed string"
    parameters_model = _EchoParams

    def execute(self, **kwargs: Any) -> str:
        return "echoed"


def _proxy(server: str, tool: str) -> MCPToolProxy:
    return MCPToolProxy(
        server,
        _ProxyClient(),
        {"name": tool, "description": tool, "inputSchema": {}},
    )


def _definition(
    name: str,
    tools: list[str] | None = None,
    not_tools: list[str] | None = None,
) -> TaskAgentDefinitionBase:
    return TaskAgentDefinitionBase(
        name=name,
        description="A pool test agent",
        tools=tools,
        not_tools=not_tools,
        system_prompt="You are a test agent.",
    )


def _patch_task_agent(monkeypatch: pytest.MonkeyPatch) -> list[list[Any]]:
    captured: list[list[Any]] = []

    class SpyTaskAgent:
        def __init__(self, **kwargs: Any) -> None:
            captured.append(list(kwargs["all_tools_not_instantiated"]))
            self.context = SimpleNamespace(custom_suffix="spy-agent-000000")

        def pre_register(self) -> str:
            return self.context.custom_suffix

        def run(self) -> str:
            return "done"

    monkeypatch.setattr("wichy.tools.task_tool.TaskAgent", SpyTaskAgent)
    return captured


def _execute(
    monkeypatch: pytest.MonkeyPatch, definition: TaskAgentDefinitionBase
) -> str:
    monkeypatch.setattr(
        "wichy.tools.task_tool.TASK_AGENT_DEFS",
        {definition.name: definition},
    )
    set_active_context(None)
    tool = TaskAgentTool()
    result: str = tool.execute(
        description="pool test",
        prompt="say hello",
        subagent_type=definition.name,
        max_turns=2,
        model_str="test/model",
    )
    return result


def _seed_proxies(proxies: list[MCPToolProxy]) -> None:
    get_mcp_manager()._discovered_tools = list(proxies)


def _real_agent(definition: TaskAgentDefinitionBase, pool: list[Any]) -> TaskAgent:
    return TaskAgent(
        agent_definition=definition,
        prompt="say hello",
        model="test/model",
        all_tools_not_instantiated=pool,
    )


@pytest.fixture(autouse=True)
def _isolate_cwd(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.chdir(tmp_path)
    yield


def test_native_only_definition_injects_no_proxies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_proxies([_proxy("render", "get_service")])
    captured = _patch_task_agent(monkeypatch)

    _execute(monkeypatch, _definition("native-only", tools=["echo"]))

    assert captured[0] == [t for t in get_all_tools() if t is not TaskAgentTool]


def test_opt_in_via_tools_injects_only_matching_proxies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_proxies(
        [
            _proxy("render", "get_service"),
            _proxy("render", "list_services"),
            _proxy("render", "create_web_service"),
        ]
    )
    captured = _patch_task_agent(monkeypatch)
    definition = _definition("tools-opt-in", tools=["render_get_*", "render_list_*"])

    _execute(monkeypatch, definition)

    injected = [t for t in captured[0] if isinstance(t, BaseTool)]
    assert {t.name for t in injected} == {
        "render_get_service",
        "render_list_services",
        "render_create_web_service",
    }

    agent = _real_agent(definition, captured[0])
    assert [t.name for t in agent.tools] == [
        "render_get_service",
        "render_list_services",
    ]


def test_opt_in_via_not_tools_only_injects_all_matching_proxies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_proxies(
        [
            _proxy("render", "get_service"),
            _proxy("render", "list_services"),
            _proxy("render", "create_web_service"),
        ]
    )
    captured = _patch_task_agent(monkeypatch)
    definition = _definition("not-tools-opt-in", not_tools=["render_create_*"])

    _execute(monkeypatch, definition)

    injected = [t for t in captured[0] if isinstance(t, BaseTool)]
    assert {t.name for t in injected} == {
        "render_get_service",
        "render_list_services",
        "render_create_web_service",
    }

    agent = _real_agent(definition, captured[0])
    tool_names = {t.name for t in agent.tools}
    assert "render_create_web_service" not in tool_names
    assert "render_get_service" in tool_names
    assert "render_list_services" in tool_names


def test_native_tool_wins_over_proxy_with_same_name(
    monkeypatch: pytest.MonkeyPatch, isolated_tool_registry: Any
) -> None:
    class _NativeRenderGet(BaseTool):
        name = "render_get_service"
        description = "native render get"
        parameters_model = _NativeParams

        def execute(self, **kwargs: Any) -> str:
            return "native"

    _seed_proxies(
        [
            _proxy("render", "get_service"),
            _proxy("render", "list_services"),
        ]
    )
    captured = _patch_task_agent(monkeypatch)

    _execute(
        monkeypatch,
        _definition("native-precedence", tools=["render_get_*", "render_list_*"]),
    )

    pool = captured[0]
    proxy_names = [t.name for t in pool if isinstance(t, BaseTool)]
    assert proxy_names == ["render_list_services"]
    assert sum(t is _NativeRenderGet for t in pool) == 1


def test_first_discovered_proxy_wins_on_case_insensitive_duplicate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = _proxy("srv", "dup")
    second = _proxy("srv", "Dup")
    _seed_proxies([first, second])
    captured = _patch_task_agent(monkeypatch)

    _execute(monkeypatch, _definition("proxy-dedupe", tools=["srv_dup"]))

    injected = [t for t in captured[0] if isinstance(t, BaseTool)]
    assert injected == [first]
    assert first.name.lower() == second.name.lower()


def test_task_agent_tool_never_enters_the_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_proxies([_proxy("render", "get_service")])
    captured = _patch_task_agent(monkeypatch)

    _execute(monkeypatch, _definition("exclusion", tools=["render_*"]))

    assert TaskAgentTool not in captured[0]


def test_empty_manager_pool_is_exactly_registry_minus_task_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _patch_task_agent(monkeypatch)

    _execute(monkeypatch, _definition("parity", tools=["render_*"]))

    expected = [t for t in get_all_tools() if t is not TaskAgentTool]
    assert len(captured[0]) == len(expected)
    assert all(a is b for a, b in zip(captured[0], expected))


def test_missing_tool_still_warns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "wichy.tools.task_tool.TASK_AGENT_DEFS",
        {"warning-agent": _definition("warning-agent", tools=["missing_tool"])},
    )
    monkeypatch.setattr(TaskAgent, "run", lambda self: "done")
    logged: list[str] = []
    monkeypatch.setattr(
        task_base.console_task_agents, "log", lambda message: logged.append(message)
    )
    set_active_context(None)
    tool = TaskAgentTool()

    result = tool.execute(
        description="warning test",
        prompt="say hello",
        subagent_type="warning-agent",
        max_turns=2,
        model_str="test/model",
    )

    assert result == "done"
    assert any("missing_tool" in message for message in logged)


def test_fully_absent_tool_fields_inject_no_proxies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_proxies([_proxy("render", "get_service")])
    captured = _patch_task_agent(monkeypatch)

    _execute(monkeypatch, _definition("absent-fields"))

    assert captured[0] == [t for t in get_all_tools() if t is not TaskAgentTool]


def test_native_only_not_tools_injects_no_proxies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_proxies(
        [
            _proxy("render", "get_service"),
            _proxy("render", "list_services"),
        ]
    )
    captured = _patch_task_agent(monkeypatch)

    _execute(monkeypatch, _definition("native-not-tools", not_tools=["write_file"]))

    assert not any(isinstance(t, MCPToolProxy) for t in captured[0])


def test_not_tools_does_not_warn_about_tool_present_before_filtering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "wichy.tools.task_tool.TASK_AGENT_DEFS",
        {
            "echo-warning": _definition(
                "echo-warning", tools=["echo"], not_tools=["echo"]
            )
        },
    )
    created: list[TaskAgent] = []

    def fake_run(self: TaskAgent) -> str:
        created.append(self)
        return "done"

    monkeypatch.setattr(TaskAgent, "run", fake_run)
    logged: list[str] = []
    monkeypatch.setattr(
        task_base.console_task_agents, "log", lambda message: logged.append(message)
    )
    set_active_context(None)

    result = TaskAgentTool().execute(
        description="warning test",
        prompt="say hello",
        subagent_type="echo-warning",
        max_turns=2,
        model_str="test/model",
    )

    assert result == "done"
    assert all(t.name != "echo" for t in created[0].tools)
    assert not any(
        "echo" in message and "does not exist" in message for message in logged
    )


def test_native_tool_wins_over_case_variant_proxy(
    monkeypatch: pytest.MonkeyPatch, isolated_tool_registry: Any
) -> None:
    class _NativeCaseRenderGet(BaseTool):
        name = "Render_Get_Service"
        description = "native render get with different case"
        parameters_model = _NativeParams

        def execute(self, **kwargs: Any) -> str:
            return "native"

    _seed_proxies([_proxy("render", "get_service")])
    captured = _patch_task_agent(monkeypatch)
    definition = _definition("case-collision", tools=["render_get_service"])

    _execute(monkeypatch, definition)

    pool = captured[0]
    assert not any(isinstance(t, MCPToolProxy) for t in pool)
    assert sum(t is _NativeCaseRenderGet for t in pool) == 1

    agent = _real_agent(definition, pool)
    matches = [t for t in agent.tools if t.name.lower() == "render_get_service"]
    assert len(matches) == 1
    assert isinstance(matches[0], _NativeCaseRenderGet)


def test_manager_failure_falls_back_to_native_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_manager() -> Any:
        raise RuntimeError("mcp manager unavailable")

    monkeypatch.setattr("wichy.mcp_host.get_mcp_manager", fail_manager)
    captured = _patch_task_agent(monkeypatch)

    result = _execute(monkeypatch, _definition("mcp-unavailable", tools=["render_*"]))

    assert result == "done"
    assert captured[0] == [t for t in get_all_tools() if t is not TaskAgentTool]
    assert not any(isinstance(t, MCPToolProxy) for t in captured[0])


class _TaskProvider(BaseTool):
    """A marked Code Mode provider used only in the outer root scope."""

    name = "task_test_provider"
    description = "usable Code Mode provider"
    parameters_model = _NativeParams
    provides_codemode = True

    @classmethod
    def is_available(cls) -> bool:
        return True

    def __init__(self, available: bool = True) -> None:
        self.is_available = lambda: available

    def execute(self, **kwargs: Any) -> str:
        return "provider"


class _RecordingClient:
    """Fake MCP client with a controlled execute path; no network."""

    def __init__(self, result: str = "mcp result") -> None:
        self.result = result
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> str:
        self.calls.append((tool_name, dict(arguments)))
        return self.result


def _task_call(name: str, call_id: str = "task-call-1", **args: Any):
    return called_tool(
        id=call_id,
        type="function",
        function=function(name=name, arguments=json.dumps(args)),
    )


def _task_pool(proxies: list[MCPToolProxy]) -> list[Any]:
    native = [t for t in get_all_tools() if t is not TaskAgentTool]
    return native + list(proxies)


def _selected_task(
    definition: TaskAgentDefinitionBase, proxies: list[MCPToolProxy]
) -> TaskAgent:
    return _real_agent(definition, _task_pool(proxies))


def _direct_task_call(agent: TaskAgent, name: str):
    return agent._tool_call(
        agent.tools, _task_call(name), scope=agent._execution_scope(agent.tools)
    )


def test_real_task_agent_exposes_exact_selected_proxy_without_own_codemode() -> None:
    client = _RecordingClient("mcp exact")
    proxy = MCPToolProxy(
        "render",
        client,
        {"name": "get_service", "description": "get", "inputSchema": {}},
    )
    provider = _TaskProvider()

    # Outer root scope: usable Code Mode provider plus the selected proxy.
    with final_tools_scope([provider, proxy]):
        root_names = [
            d["function"]["name"]
            for d in get_tool_definitions([provider, proxy], current_scope())
        ]
        assert proxy.name not in root_names

        definition = _definition("real-exact", tools=[proxy.name])
        agent = _selected_task(definition, [proxy])

        assert provider not in agent.tools
        assert has_usable_codemode(agent.tools) is False

        task_names = [
            d["function"]["name"]
            for d in get_tool_definitions(
                agent.tools, agent._execution_scope(agent.tools)
            )
        ]
        assert proxy.name in task_names

        result, multimodal = _direct_task_call(agent, proxy.name)
        assert multimodal is None
        assert result["content"] == "mcp exact"
        assert client.calls and client.calls[0][0] == "get_service"


def test_real_task_agent_wildcard_selection_exposes_selected_proxy() -> None:
    get_service = _proxy("render", "get_service")
    list_services = _proxy("render", "list_services")
    provider = _TaskProvider()

    with final_tools_scope([provider, get_service, list_services]):
        definition = _definition("real-wildcard", tools=["render_get_*"])
        agent = _selected_task(definition, [get_service, list_services])

        names = {t.name for t in agent.tools}
        assert "render_get_service" in names
        assert "render_list_services" not in names

        task_names = [
            d["function"]["name"]
            for d in get_tool_definitions(
                agent.tools, agent._execution_scope(agent.tools)
            )
        ]
        assert "render_get_service" in task_names
        assert "render_list_services" not in task_names

        result, multimodal = _direct_task_call(agent, "render_get_service")
        assert multimodal is None
        assert result["content"] == "ok"


def test_real_task_agent_not_tools_excludes_selected_proxy() -> None:
    proxy = _proxy("render", "get_service")
    provider = _TaskProvider()

    with final_tools_scope([provider, proxy]):
        definition = _definition("real-not-tools", not_tools=["render_get_*"])
        agent = _selected_task(definition, [proxy])

        assert proxy.name not in {t.name for t in agent.tools}
        task_names = [
            d["function"]["name"]
            for d in get_tool_definitions(
                agent.tools, agent._execution_scope(agent.tools)
            )
        ]
        assert proxy.name not in task_names

        result, multimodal = _direct_task_call(agent, proxy.name)
        assert multimodal is None
        assert 'There is no tool called "render_get_service"' in result["content"]


def test_explicit_codemode_allowlist_is_recognized_without_missing_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "wichy.tools.task_tool.TASK_AGENT_DEFS",
        {"allow-codemode": _definition("allow-codemode", tools=["codemode"])},
    )
    monkeypatch.setattr(TaskAgent, "run", lambda self: "done")
    logged: list[str] = []
    monkeypatch.setattr(
        task_base.console_task_agents, "log", lambda message: logged.append(message)
    )
    set_active_context(None)
    result = TaskAgentTool().execute(
        description="allow codemode",
        prompt="say hello",
        subagent_type="allow-codemode",
        max_turns=2,
        model_str="test/model",
    )
    assert result == "done"
    assert not any(
        "codemode" in message and "does not exist" in message for message in logged
    )


def test_opted_in_pool_removes_provider_candidates_and_inserts_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    cfg = CodemodeConfig(True, 120.0, 200000)
    monkeypatch.setattr("wichy.tools.codemode.config.load", lambda *a, **k: cfg)
    monkeypatch.setattr(
        "wichy.tools.codemode.tool.load_codemode_config", lambda *a, **k: cfg
    )
    captured = _patch_task_agent(monkeypatch)
    definition = TaskAgentDefinitionBase(
        name="opted-pool",
        description="opted",
        system_prompt="You are a test agent.",
        tools=["echo"],
        enable_codemode=True,
    )
    _execute(monkeypatch, definition)
    agent = _real_agent(definition, captured[0])
    providers = [t for t in agent.tools if getattr(t, "provides_codemode", False)]
    assert len(providers) == 1
    assert isinstance(providers[0], CodeModeTool)
    assert [t.name for t in agent.tools] == ["echo", "codemode"]
