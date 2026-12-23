"""End-to-end MCP chain test: discovery over HTTP through to proxy execution."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from typing import Any, Iterator
from unittest.mock import patch

import httpx
import pytest
import uvicorn

from tests.integration import fake_render_server
from wichy.hooks.context_access import set_active_context
from wichy.llm_backend import LLMResponse, Message, called_tool, function
from wichy.mcp_host.async_bridge import mcp_async_bridge
from wichy.mcp_host.config import MCPConfig, MCPServerConfigHttp
import wichy.mcp_host.manager as manager_module
from wichy.mcp_host.manager import MCPManager, _reset_manager
from wichy.tools.codemode.config import CodemodeConfig
from wichy.tools.codemode.tool import CodeModeTool
from wichy.tools.helpers import get_tool_definitions
from wichy.tools.task.base import TaskAgent, TaskAgentDefinitionBase
from wichy.tools.task_tool import TaskAgentTool

SERVER_NAME = "test_render"
READ_PROXY = "test_render_render_list_services"
WRITE_PROXY = "test_render_render_create_service"
MCP_URL_PATH = "/mcp"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
def live_server() -> Iterator[int]:
    """Serve the fake MCP server over HTTP in a background thread."""
    port = _free_port()
    app = fake_render_server.build_mcp_app().http_app(path=MCP_URL_PATH)
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="error",
            lifespan="on",
            ws="websockets-sansio",
        )
    )
    thread = threading.Thread(target=lambda: asyncio.run(server.serve()), daemon=True)
    thread.start()

    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        if not thread.is_alive():
            pytest.fail("fake render server thread exited before becoming ready")
        try:
            httpx.get(
                f"http://127.0.0.1:{port}{MCP_URL_PATH}",
                headers={"Accept": "application/json, text/event-stream"},
                timeout=0.5,
            )
            break
        except httpx.HTTPError:
            time.sleep(0.05)
    else:
        pytest.fail("fake render server did not become ready within 15s")

    yield port

    server.should_exit = True
    thread.join(timeout=5.0)


@pytest.fixture(autouse=True)
def _reset_mcp_singletons(live_server: int) -> Iterator[None]:
    """Reset the manager before the bridge so no live client outlives it."""
    _reset_manager()
    mcp_async_bridge._reset_singleton()
    yield
    _reset_manager()
    mcp_async_bridge._reset_singleton()


@pytest.fixture(autouse=True)
def _isolate_cwd(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(TaskAgent, "_emit_event", lambda self, *a, **k: None)
    yield


@pytest.fixture(autouse=True)
def _clear_invocations() -> Iterator[None]:
    fake_render_server.READ_INVOCATIONS.clear()
    fake_render_server.WRITE_INVOCATIONS.clear()
    yield


@pytest.fixture
def manager(live_server: int) -> MCPManager:
    config = MCPConfig(
        mcpServers={
            SERVER_NAME: MCPServerConfigHttp(
                transport="http",
                url=f"http://127.0.0.1:{live_server}{MCP_URL_PATH}",
            )
        }
    )
    manager = MCPManager(config)
    # The pool assembly reads the singleton, not the local manager.
    manager_module._manager = manager
    return manager


def _definition(
    name: str,
    tools: list[str] | None = None,
    not_tools: list[str] | None = None,
    enable_codemode: bool = False,
) -> TaskAgentDefinitionBase:
    return TaskAgentDefinitionBase(
        name=name,
        description="A render agent",
        tools=tools,
        not_tools=not_tools,
        system_prompt="You are a render agent.",
        enable_codemode=enable_codemode,
    )


def _tool_call_response(name: str, arguments: dict[str, Any]) -> LLMResponse:
    return LLMResponse(
        message=Message(
            content="",
            role="assistant",
            finish_reason="tool_calls",
            tool_calls=[
                called_tool(
                    id="call-1",
                    type="function",
                    function=function(name=name, arguments=json.dumps(arguments)),
                )
            ],
        )
    )


def _final_response(content: str) -> LLMResponse:
    return LLMResponse(
        message=Message(
            content=content, role="assistant", finish_reason="stop", tool_calls=None
        )
    )


def _run_task_tool(
    monkeypatch: pytest.MonkeyPatch,
    definition: TaskAgentDefinitionBase,
    responses: list[LLMResponse],
    captured: dict[str, TaskAgent],
    prompt: str = "list the services",
) -> str:
    monkeypatch.setattr(
        "wichy.tools.task_tool.TASK_AGENT_DEFS", {definition.name: definition}
    )
    monkeypatch.setattr(
        "wichy.tools.task_tool.TaskAgent", _CapturingTaskAgent(captured)
    )
    calls = iter(responses)
    set_active_context(None)
    with patch("wichy.tools.task.base.call", side_effect=lambda *a, **k: next(calls)):
        return TaskAgentTool().execute(
            description="render test",
            prompt=prompt,
            subagent_type=definition.name,
            max_turns=3,
            model_str="test/model",
        )


def _CapturingTaskAgent(captured: dict[str, TaskAgent]) -> type[TaskAgent]:
    class _Capturing(TaskAgent):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            captured["agent"] = self

    return _Capturing


def test_discovery_returns_exactly_the_two_server_proxies(manager: MCPManager) -> None:
    proxies = manager.connect_and_discover(set())

    assert {proxy.name for proxy in proxies} == {READ_PROXY, WRITE_PROXY}
    by_name = {proxy.name: proxy for proxy in proxies}
    assert by_name[READ_PROXY].description == "List the services in a render project."
    assert by_name[WRITE_PROXY].description == "Create a render service."
    read_schema = by_name[READ_PROXY].parameters_model.model_json_schema()
    assert "project" in read_schema["properties"]
    assert read_schema["required"] == ["project"]
    assert manager.discovered_tools() == proxies


def test_read_tool_end_to_end_through_task_agent(
    manager: MCPManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager.connect_and_discover(set())
    definition = _definition("render-reader", tools=[READ_PROXY])
    captured: dict[str, TaskAgent] = {}

    result = _run_task_tool(
        monkeypatch,
        definition,
        [
            _tool_call_response(READ_PROXY, {"project": "alpha"}),
            _final_response("alpha has two services"),
        ],
        captured,
    )

    assert result == "alpha has two services"
    agent = captured["agent"]
    assert [tool.name for tool in agent.tools] == [READ_PROXY]
    assert TaskAgentTool not in [type(tool) for tool in agent.tools]

    retained = manager.discovered_tools()
    expected_read = next(proxy for proxy in retained if proxy.name == READ_PROXY)
    assert any(tool is expected_read for tool in agent.tools)
    assert sum(tool.name == READ_PROXY for tool in agent.tools) == 1
    assert fake_render_server.READ_INVOCATIONS == [{"project": "alpha"}]
    assert fake_render_server.WRITE_INVOCATIONS == []

    tool_messages = [m for m in agent.context() if m["role"] == "tool"]
    assert len(tool_messages) == 1
    payload = json.loads(tool_messages[0]["content"])
    assert [service["id"] for service in payload["services"]] == [
        "srv-alpha",
        "srv-beta",
    ]


def test_not_tools_exclusion_keeps_write_proxy_out_of_agent(
    manager: MCPManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager.connect_and_discover(set())
    definition = _definition("render-writer-excluded", not_tools=[WRITE_PROXY])
    captured: dict[str, TaskAgent] = {}

    result = _run_task_tool(
        monkeypatch,
        definition,
        [_final_response("no tools needed")],
        captured,
    )

    assert result == "no tools needed"
    agent = captured["agent"]
    names = {tool.name for tool in agent.tools}
    assert READ_PROXY in names
    assert WRITE_PROXY not in names

    retained = manager.discovered_tools()
    expected_read = next(proxy for proxy in retained if proxy.name == READ_PROXY)
    assert any(tool is expected_read for tool in agent.tools)
    assert sum(tool.name == READ_PROXY for tool in agent.tools) == 1
    assert not any(tool.name == WRITE_PROXY for tool in agent.tools)


def _set_codemode_enabled(monkeypatch: pytest.MonkeyPatch, enabled: bool) -> None:
    cfg = CodemodeConfig(enabled, 120.0, 200000)
    monkeypatch.setattr("wichy.tools.codemode.config.load", lambda *a, **k: cfg)
    monkeypatch.setattr(
        "wichy.tools.codemode.tool.load_codemode_config", lambda *a, **k: cfg
    )


def test_opted_in_global_disabled_warns_and_retains_direct_mcp_fallback(
    manager: MCPManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager.connect_and_discover(set())
    _set_codemode_enabled(monkeypatch, False)
    printed: list[str] = []
    monkeypatch.setattr(
        "wichy.tools.task.codemode.user_console.print",
        lambda msg, **_: printed.append(str(msg)),
    )
    definition = _definition(
        "render-opted-disabled",
        tools=["test_render_*"],
        enable_codemode=True,
    )
    captured: dict[str, TaskAgent] = {}
    result = _run_task_tool(
        monkeypatch, definition, [_final_response("fallback")], captured
    )
    assert result == "fallback"
    agent = captured["agent"]
    assert not any(getattr(t, "provides_codemode", False) for t in agent.tools)
    assert agent.provider_present is False
    assert any("global codemode.enabled is false" in m for m in printed)
    defs = get_tool_definitions(agent.tools, agent._execution_scope(agent.tools))
    names = [d["function"]["name"] for d in defs]
    assert READ_PROXY in names
    assert WRITE_PROXY in names


def test_opted_in_enabled_exposes_one_provider_and_only_selected_mcp(
    manager: MCPManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager.connect_and_discover(set())
    _set_codemode_enabled(monkeypatch, True)
    definition = _definition(
        "render-opted-enabled",
        tools=["test_render_*"],
        not_tools=[WRITE_PROXY],
        enable_codemode=True,
    )
    captured: dict[str, TaskAgent] = {}
    result = _run_task_tool(monkeypatch, definition, [_final_response("ok")], captured)
    assert result == "ok"
    agent = captured["agent"]
    providers = [t for t in agent.tools if getattr(t, "provides_codemode", False)]
    assert len(providers) == 1
    assert isinstance(providers[0], CodeModeTool)
    assert agent.provider_present is True
    names = {t.name for t in agent.tools}
    assert READ_PROXY in names
    assert WRITE_PROXY not in names
    defs = get_tool_definitions(agent.tools, agent._execution_scope(agent.tools))
    codemode_def = next(d for d in defs if d["function"]["name"] == "codemode")
    description = codemode_def["function"]["description"]
    assert READ_PROXY in description
    assert WRITE_PROXY not in description
