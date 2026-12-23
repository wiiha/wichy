"""Tests for the /server/api/tools endpoints."""

import json
from pathlib import Path
from unittest.mock import Mock, patch

import sys
from types import SimpleNamespace

import pytest
from flask import Blueprint, Flask

import wichy.tools.human_verification as hv
from wichy.config.settings import settings
from wichy.tools import kill_registry
from wichy.tools.base import BaseTool, ParametersModel
from wichy.tools.codemode.access import (
    CodeModeAccess,
    CodeModePolicy,
    final_tools_scope,
    server_execution_scope,
)
from wichy.tools.codemode.config import CodemodeConfig
from wichy.tools.execution import child_scope, current_scope
from wichy.tools.codemode.sandbox import Event as SandboxEvent
from wichy.tools.codemode.tool import CodeModeTool
from wichy.wichy_server import tool_results_store
from wichy.wichy_server.api import register_routes, set_active_session
from wichy.tools.task.base import TaskAgentDefinitionBase
from wichy.root_agent.root_agent import RootAgent

_TOOLS_TEST_DIR = Path(__file__).parent / "tools"
if str(_TOOLS_TEST_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_TEST_DIR))
from codemode_fixtures import FakeSandbox  # noqa: E402


class FakeParams(ParametersModel):
    """Minimal parameters model for a test tool."""

    command: str


class FakeTool(BaseTool):
    """A safe tool that doubles as a test tool."""

    name = "fake_tool"
    description = "A fake tool for testing."
    parameters_model = FakeParams
    needs_verification_in_api = False

    def execute(self, **kwargs) -> str:
        return f"executed with {kwargs}"


class DangerousParams(ParametersModel):
    command: str


class DangerousTool(BaseTool):
    """A tool that inherits the default verification requirement."""

    name = "dangerous_tool"
    description = "A dangerous tool for testing."
    parameters_model = DangerousParams

    def execute(self, **kwargs) -> str:
        return f"dangerous result with {kwargs}"


class OnlyTool(BaseTool):
    name = "only_tool"
    description = "Script only"
    parameters_model = FakeParams
    needs_verification_in_api = True

    codemode = CodeModeAccess.ONLY

    def execute(self, **kwargs) -> str:
        return "executed only"


class ProviderTool(BaseTool):
    """A marked Code Mode provider with controllable availability."""

    name = "provider_tool"
    description = "Usable Code Mode provider."
    parameters_model = FakeParams
    provides_codemode = True

    @classmethod
    def is_available(cls) -> bool:
        return True

    def __init__(self, available: bool = True) -> None:
        self.is_available = lambda: available

    def execute(self, **kwargs) -> str:
        return "provider"


class MockContext:
    def __init__(self, path: Path):
        self._path = path
        self._entries = []
        self._steered = []

    @property
    def path(self) -> Path:
        return self._path

    def get_entries(self) -> list[dict]:
        return list(self._entries)

    def steer(self, role: str, content: str) -> None:
        self._steered.append((role, content))

    def add(self, role: str, content: str) -> None:
        self._entries.append({"role": role, "content": content})


class MockRootAgent:
    def __init__(self, tools=None, provider_present=False):
        self.tools = tools or []
        self._tool_policy = CodeModePolicy(bool(provider_present))
        self.context = MockContext(Path("/tmp/fake_context.json"))
        self._name = "root-agent-basic"
        self._display_name = "Assistant"
        self._model_str = "ollama/kimi-k2.6:cloud"
        self.current_prompt_tokens = 0
        self.auto_compact_threshold = None

    def _execution_scope(self, tools):

        return child_scope(
            current_scope(),
            tools,
            policy=self._tool_policy,
            model=self.model_str,
        )

    def steer(self, role: str, content: str) -> None:
        self.context.steer(role=role, content=content)

    @property
    def name(self):
        return self._name

    @property
    def display_name(self):
        return self._display_name

    @property
    def model_str(self):
        return self._model_str


class MockSession:
    def __init__(self, root_agent=None):
        self.root_agent = root_agent


@pytest.fixture
def client(tmp_path, monkeypatch):
    """Provide a Flask test client with a fresh app and isolated result store."""

    monkeypatch.setattr(
        tool_results_store,
        "_store",
        tool_results_store.ToolResultsStore(tmp_path / "tool_results.db"),
    )

    app = Flask(__name__)
    app.config["TESTING"] = True
    bp = Blueprint("wichy_server_api", __name__, url_prefix="/server/api")
    register_routes(bp)
    app.register_blueprint(bp)
    set_active_session(None)

    with app.test_client() as client:
        yield client

    set_active_session(None)


class TestListTools:
    def test_list_tools_no_session(self, client):
        response = client.get("/server/api/tools")
        assert response.status_code == 503
        data = json.loads(response.data)
        assert data["error"] == "no active root agent"

    def test_list_tools_returns_tools(self, client):
        agent = MockRootAgent(tools=[FakeTool()])
        set_active_session(MockSession(root_agent=agent))

        response = client.get("/server/api/tools")
        assert response.status_code == 200
        data = json.loads(response.data)
        assert "tools" in data
        assert len(data["tools"]) == 1
        assert data["tools"][0]["name"] == "fake_tool"
        assert "schema" in data["tools"][0]
        assert "description" in data["tools"][0]
        assert (
            data["tools"][0]["description_long"]
            == data["tools"][0]["schema"]["function"]["description"]
        )

    def test_list_tools_hides_only_with_usable_provider(self, client):
        set_active_session(
            MockSession(
                root_agent=MockRootAgent(
                    tools=[FakeTool(), OnlyTool(), ProviderTool()],
                    provider_present=True,
                )
            )
        )
        response = client.get("/server/api/tools")
        names = [tool["name"] for tool in response.get_json()["tools"]]
        assert "only_tool" not in names
        assert "fake_tool" in names
        assert "provider_tool" in names

    def test_list_tools_exposes_only_without_usable_provider(self, client):
        set_active_session(
            MockSession(root_agent=MockRootAgent(tools=[FakeTool(), OnlyTool()]))
        )
        response = client.get("/server/api/tools")
        names = [tool["name"] for tool in response.get_json()["tools"]]
        assert "only_tool" in names
        assert "fake_tool" in names


class TestExecuteTool:
    def test_execute_no_session(self, client):
        response = client.post("/server/api/tools/execute", json={"name": "fake_tool"})
        assert response.status_code == 503
        data = json.loads(response.data)
        assert data["error"] == "no active root agent"

    def test_hidden_only_execution_is_unknown_before_verification_with_provider(
        self, client
    ):
        tool = OnlyTool()
        tool.validate_and_execute = Mock(
            side_effect=AssertionError("hidden direct execution must not run")
        )
        set_active_session(
            MockSession(
                root_agent=MockRootAgent(
                    tools=[tool, ProviderTool()], provider_present=True
                )
            )
        )
        response = client.post(
            "/server/api/tools/execute",
            json={"name": "only_tool", "arguments": {"command": "x"}},
        )
        assert response.status_code == 404
        assert response.get_json() == {"error": "tool not found"}
        tool.validate_and_execute.assert_not_called()

    def test_only_execution_requires_verification_without_usable_provider(self, client):
        set_active_session(
            MockSession(
                root_agent=MockRootAgent(tools=[OnlyTool()], provider_present=False)
            )
        )

        unverified = client.post(
            "/server/api/tools/execute",
            json={"name": "only_tool", "arguments": {"command": "x"}},
        )
        assert unverified.status_code == 403
        assert "verification" in unverified.get_json()["error"]

        verified = client.post(
            "/server/api/tools/execute",
            json={
                "name": "only_tool",
                "arguments": {"command": "x"},
                "verified": True,
            },
        )
        assert verified.status_code == 200
        data = verified.get_json()
        assert data["status"] == "ok"
        assert data["tool"] == "only_tool"
        assert data["result"] == "executed only"

    def test_execute_missing_name(self, client):
        agent = MockRootAgent(tools=[FakeTool()])
        set_active_session(MockSession(root_agent=agent))

        response = client.post("/server/api/tools/execute", json={"arguments": {}})
        assert response.status_code == 400
        data = json.loads(response.data)
        assert data["error"] == "tool name is required"

    def test_execute_tool_not_found(self, client):
        agent = MockRootAgent(tools=[FakeTool()])
        set_active_session(MockSession(root_agent=agent))

        response = client.post(
            "/server/api/tools/execute", json={"name": "missing", "arguments": {}}
        )
        assert response.status_code == 404
        data = json.loads(response.data)
        assert data["error"] == "tool not found"

    def test_execute_safe_tool_stores_result(self, client):
        agent = MockRootAgent(tools=[FakeTool()])
        set_active_session(MockSession(root_agent=agent))

        response = client.post(
            "/server/api/tools/execute",
            json={"name": "fake_tool", "arguments": {"command": "hello"}},
        )
        assert response.status_code == 200
        data = json.loads(response.data)
        assert data["status"] == "ok"
        assert data["tool"] == "fake_tool"
        assert "id" in data
        assert "executed with" in data["result"]

        # The result should be retrievable
        results_resp = client.get("/server/api/tools/results")
        assert results_resp.status_code == 200
        results = json.loads(results_resp.data)
        assert len(results["results"]) == 1
        assert results["results"][0]["id"] == data["id"]
        assert results["results"][0]["tool"] == "fake_tool"

    def test_execute_dangerous_tool_without_verified(self, client):
        agent = MockRootAgent(tools=[DangerousTool()])
        set_active_session(MockSession(root_agent=agent))

        response = client.post(
            "/server/api/tools/execute",
            json={"name": "dangerous_tool", "arguments": {"command": "rm -rf /"}},
        )
        assert response.status_code == 403
        data = json.loads(response.data)
        assert "verification" in data["error"]

    def test_execute_dangerous_tool_with_verified(self, client):
        agent = MockRootAgent(tools=[DangerousTool()])
        set_active_session(MockSession(root_agent=agent))

        response = client.post(
            "/server/api/tools/execute",
            json={
                "name": "dangerous_tool",
                "arguments": {"command": "rm -rf /"},
                "verified": True,
            },
        )
        assert response.status_code == 200
        data = json.loads(response.data)
        assert data["status"] == "ok"
        assert data["tool"] == "dangerous_tool"
        assert "id" in data


class TestInjectToolResult:
    def test_inject_no_session(self, client):
        response = client.post("/server/api/tools/inject", json={"id": "abc"})
        assert response.status_code == 503
        data = json.loads(response.data)
        assert data["error"] == "no active root agent"

    def test_inject_requires_id(self, client):
        agent = MockRootAgent()
        set_active_session(MockSession(root_agent=agent))

        response = client.post("/server/api/tools/inject", json={})
        assert response.status_code == 400
        data = json.loads(response.data)
        assert data["error"] == "id is required"

    def test_inject_unknown_id(self, client):
        agent = MockRootAgent()
        set_active_session(MockSession(root_agent=agent))

        response = client.post("/server/api/tools/inject", json={"id": "missing"})
        assert response.status_code == 404
        data = json.loads(response.data)
        assert data["error"] == "result not found"

    def test_inject_uses_stored_result(self, client):
        agent = MockRootAgent(tools=[FakeTool()])
        set_active_session(MockSession(root_agent=agent))

        exec_resp = client.post(
            "/server/api/tools/execute",
            json={"name": "fake_tool", "arguments": {"command": "hello"}},
        )
        exec_data = json.loads(exec_resp.data)
        record_id = exec_data["id"]

        inject_resp = client.post("/server/api/tools/inject", json={"id": record_id})
        assert inject_resp.status_code == 200
        data = json.loads(inject_resp.data)
        assert data["status"] == "ok"

        assert len(agent.context._steered) == 1
        role, content = agent.context._steered[0]
        assert role == "user"
        assert "[SYNTHETIC — Manual API tool execution]" in content
        assert "Tool: fake_tool" in content
        assert '"command": "hello"' in content
        assert "executed with" in content

    def test_inject_after_delete_fails(self, client):
        agent = MockRootAgent(tools=[FakeTool()])
        set_active_session(MockSession(root_agent=agent))

        exec_resp = client.post(
            "/server/api/tools/execute",
            json={"name": "fake_tool", "arguments": {"command": "hello"}},
        )
        record_id = json.loads(exec_resp.data)["id"]

        client.delete(f"/server/api/tools/results/{record_id}")

        inject_resp = client.post("/server/api/tools/inject", json={"id": record_id})
        assert inject_resp.status_code == 404
        assert json.loads(inject_resp.data)["error"] == "result not found"
        assert len(agent.context._steered) == 0

    def test_inject_after_clear_all_fails(self, client):
        agent = MockRootAgent(tools=[FakeTool()])
        set_active_session(MockSession(root_agent=agent))

        exec_resp = client.post(
            "/server/api/tools/execute",
            json={"name": "fake_tool", "arguments": {"command": "hello"}},
        )
        record_id = json.loads(exec_resp.data)["id"]

        client.delete("/server/api/tools/results?confirm=true")

        inject_resp = client.post("/server/api/tools/inject", json={"id": record_id})
        assert inject_resp.status_code == 404
        assert json.loads(inject_resp.data)["error"] == "result not found"
        assert len(agent.context._steered) == 0


class TestListToolResults:
    def test_list_results_empty(self, client):
        agent = MockRootAgent()
        set_active_session(MockSession(root_agent=agent))

        response = client.get("/server/api/tools/results")
        assert response.status_code == 200
        data = json.loads(response.data)
        assert data == {"results": []}

    def test_list_results_after_execute(self, client):
        agent = MockRootAgent(tools=[FakeTool()])
        set_active_session(MockSession(root_agent=agent))

        client.post(
            "/server/api/tools/execute",
            json={"name": "fake_tool", "arguments": {"command": "a"}},
        )
        client.post(
            "/server/api/tools/execute",
            json={"name": "fake_tool", "arguments": {"command": "b"}},
        )

        response = client.get("/server/api/tools/results")
        assert response.status_code == 200
        data = json.loads(response.data)
        assert len(data["results"]) == 2
        assert data["results"][0]["tool"] == "fake_tool"
        assert data["results"][0]["arguments"] == {"command": "b"}
        assert data["results"][1]["arguments"] == {"command": "a"}


class TestDeleteToolResult:
    def test_delete_no_session(self, client):
        response = client.delete("/server/api/tools/results/someid")
        assert response.status_code == 503
        data = json.loads(response.data)
        assert data["error"] == "no active root agent"

    def test_delete_unknown_id(self, client):
        agent = MockRootAgent()
        set_active_session(MockSession(root_agent=agent))

        response = client.delete("/server/api/tools/results/missing")
        assert response.status_code == 404
        data = json.loads(response.data)
        assert data["error"] == "result not found"

    def test_delete_existing_id(self, client):
        agent = MockRootAgent(tools=[FakeTool()])
        set_active_session(MockSession(root_agent=agent))

        exec_resp = client.post(
            "/server/api/tools/execute",
            json={"name": "fake_tool", "arguments": {"command": "hello"}},
        )
        record_id = json.loads(exec_resp.data)["id"]

        del_resp = client.delete(f"/server/api/tools/results/{record_id}")
        assert del_resp.status_code == 200
        assert json.loads(del_resp.data) == {"status": "ok"}

        # Verify it's gone from the list
        list_resp = client.get("/server/api/tools/results")
        results = json.loads(list_resp.data)["results"]
        assert len(results) == 0

    def test_delete_one_of_many(self, client):
        agent = MockRootAgent(tools=[FakeTool()])
        set_active_session(MockSession(root_agent=agent))

        id_a = json.loads(
            client.post(
                "/server/api/tools/execute",
                json={"name": "fake_tool", "arguments": {"command": "a"}},
            ).data
        )["id"]
        id_b = json.loads(
            client.post(
                "/server/api/tools/execute",
                json={"name": "fake_tool", "arguments": {"command": "b"}},
            ).data
        )["id"]

        client.delete(f"/server/api/tools/results/{id_a}")

        results = json.loads(client.get("/server/api/tools/results").data)["results"]
        assert len(results) == 1
        assert results[0]["id"] == id_b

    def test_delete_already_deleted(self, client):
        agent = MockRootAgent(tools=[FakeTool()])
        set_active_session(MockSession(root_agent=agent))

        exec_resp = client.post(
            "/server/api/tools/execute",
            json={"name": "fake_tool", "arguments": {"command": "hello"}},
        )
        record_id = json.loads(exec_resp.data)["id"]

        first = client.delete(f"/server/api/tools/results/{record_id}")
        assert first.status_code == 200

        second = client.delete(f"/server/api/tools/results/{record_id}")
        assert second.status_code == 404
        assert json.loads(second.data)["error"] == "result not found"

    def test_delete_middle_maintains_order(self, client):
        agent = MockRootAgent(tools=[FakeTool()])
        set_active_session(MockSession(root_agent=agent))

        id_a = json.loads(
            client.post(
                "/server/api/tools/execute",
                json={"name": "fake_tool", "arguments": {"command": "a"}},
            ).data
        )["id"]
        id_b = json.loads(
            client.post(
                "/server/api/tools/execute",
                json={"name": "fake_tool", "arguments": {"command": "b"}},
            ).data
        )["id"]
        id_c = json.loads(
            client.post(
                "/server/api/tools/execute",
                json={"name": "fake_tool", "arguments": {"command": "c"}},
            ).data
        )["id"]

        client.delete(f"/server/api/tools/results/{id_b}")

        results = json.loads(client.get("/server/api/tools/results").data)["results"]
        assert len(results) == 2
        assert results[0]["id"] == id_c
        assert results[0]["arguments"] == {"command": "c"}
        assert results[1]["id"] == id_a
        assert results[1]["arguments"] == {"command": "a"}

    def test_delete_preserves_other_result_data(self, client):
        agent = MockRootAgent(tools=[FakeTool()])
        set_active_session(MockSession(root_agent=agent))

        id_a = json.loads(
            client.post(
                "/server/api/tools/execute",
                json={"name": "fake_tool", "arguments": {"command": "alpha"}},
            ).data
        )["id"]
        id_b = json.loads(
            client.post(
                "/server/api/tools/execute",
                json={"name": "fake_tool", "arguments": {"command": "beta"}},
            ).data
        )["id"]

        client.delete(f"/server/api/tools/results/{id_a}")

        results = json.loads(client.get("/server/api/tools/results").data)["results"]
        assert len(results) == 1
        assert results[0]["id"] == id_b
        assert results[0]["tool"] == "fake_tool"
        assert results[0]["arguments"] == {"command": "beta"}
        assert "beta" in results[0]["result"]

    def test_delete_rejects_wrong_methods(self, client):
        agent = MockRootAgent()
        set_active_session(MockSession(root_agent=agent))

        for method in ("get", "post", "put"):
            resp = getattr(client, method)("/server/api/tools/results/someid")
            assert resp.status_code == 405


class TestClearToolResults:
    def test_clear_no_session(self, client):
        response = client.delete("/server/api/tools/results?confirm=true")
        assert response.status_code == 503
        data = json.loads(response.data)
        assert data["error"] == "no active root agent"

    def test_clear_without_confirm(self, client):
        agent = MockRootAgent()
        set_active_session(MockSession(root_agent=agent))

        response = client.delete("/server/api/tools/results")
        assert response.status_code == 400
        data = json.loads(response.data)
        assert data["error"] == "confirm=true is required"

    def test_clear_empty_store(self, client):
        agent = MockRootAgent()
        set_active_session(MockSession(root_agent=agent))

        response = client.delete("/server/api/tools/results?confirm=true")
        assert response.status_code == 200
        data = json.loads(response.data)
        assert data == {"status": "ok", "deleted": 0}

    def test_clear_all(self, client):
        agent = MockRootAgent(tools=[FakeTool()])
        set_active_session(MockSession(root_agent=agent))

        client.post(
            "/server/api/tools/execute",
            json={"name": "fake_tool", "arguments": {"command": "a"}},
        )
        client.post(
            "/server/api/tools/execute",
            json={"name": "fake_tool", "arguments": {"command": "b"}},
        )

        response = client.delete("/server/api/tools/results?confirm=true")
        assert response.status_code == 200
        data = json.loads(response.data)
        assert data == {"status": "ok", "deleted": 2}

        results = json.loads(client.get("/server/api/tools/results").data)["results"]
        assert len(results) == 0

    def test_clear_confirm_variants_rejected(self, client):
        agent = MockRootAgent()
        set_active_session(MockSession(root_agent=agent))

        for variant in ("True", "TRUE", "yes", "1", "false"):
            resp = client.delete(f"/server/api/tools/results?confirm={variant}")
            assert resp.status_code == 400
            assert json.loads(resp.data)["error"] == "confirm=true is required"

    def test_clear_confirm_with_extra_params(self, client):
        agent = MockRootAgent(tools=[FakeTool()])
        set_active_session(MockSession(root_agent=agent))

        client.post(
            "/server/api/tools/execute",
            json={"name": "fake_tool", "arguments": {"command": "a"}},
        )

        response = client.delete("/server/api/tools/results?confirm=true&foo=bar")
        assert response.status_code == 200
        assert json.loads(response.data) == {"status": "ok", "deleted": 1}

    def test_clear_rejects_wrong_methods(self, client):
        agent = MockRootAgent()
        set_active_session(MockSession(root_agent=agent))

        # GET is valid (list route shares this path), but POST and PUT are not
        for method in ("post", "put"):
            resp = getattr(client, method)("/server/api/tools/results?confirm=true")
            assert resp.status_code == 405


class TestDeleteClearInteraction:
    def test_clear_then_delete_specific_id(self, client):
        agent = MockRootAgent(tools=[FakeTool()])
        set_active_session(MockSession(root_agent=agent))

        exec_resp = client.post(
            "/server/api/tools/execute",
            json={"name": "fake_tool", "arguments": {"command": "hello"}},
        )
        record_id = json.loads(exec_resp.data)["id"]

        clear_resp = client.delete("/server/api/tools/results?confirm=true")
        assert json.loads(clear_resp.data) == {"status": "ok", "deleted": 1}

        del_resp = client.delete(f"/server/api/tools/results/{record_id}")
        assert del_resp.status_code == 404
        assert json.loads(del_resp.data)["error"] == "result not found"

    def test_delete_then_clear_remaining(self, client):
        agent = MockRootAgent(tools=[FakeTool()])
        set_active_session(MockSession(root_agent=agent))

        id_a = json.loads(
            client.post(
                "/server/api/tools/execute",
                json={"name": "fake_tool", "arguments": {"command": "a"}},
            ).data
        )["id"]
        client.post(
            "/server/api/tools/execute",
            json={"name": "fake_tool", "arguments": {"command": "b"}},
        )

        client.delete(f"/server/api/tools/results/{id_a}")

        clear_resp = client.delete("/server/api/tools/results?confirm=true")
        assert json.loads(clear_resp.data) == {"status": "ok", "deleted": 1}

        results = json.loads(client.get("/server/api/tools/results").data)["results"]
        assert len(results) == 0


class ServerCodeModeProvider(CodeModeTool):
    name = "codemode"
    description = "code mode"
    description_long = "static instructions"
    parameters_model = FakeParams

    @classmethod
    def is_available(cls) -> bool:
        return True

    def execute(self, **kwargs) -> str:
        return "ok"


def test_server_tools_use_snapshot_not_live_availability(client, monkeypatch):
    monkeypatch.setattr(
        ServerCodeModeProvider, "is_available", classmethod(lambda cls: False)
    )
    agent = MockRootAgent(
        tools=[FakeTool(), OnlyTool(), ServerCodeModeProvider()],
        provider_present=True,
    )
    agent._model_str = "current-model"
    set_active_session(MockSession(root_agent=agent))
    response = client.get("/server/api/tools")
    names = [t["name"] for t in response.get_json()["tools"]]
    assert "only_tool" not in names
    assert "codemode" in names


def test_server_codemode_description_is_yes_only(client):
    only = OnlyTool()
    provider = ServerCodeModeProvider()
    agent = MockRootAgent(tools=[FakeTool(), only, provider], provider_present=True)
    set_active_session(MockSession(root_agent=agent))
    data = client.get("/server/api/tools").get_json()
    entry = [t for t in data["tools"] if t["name"] == "codemode"][0]
    assert entry["description_long"] == entry["schema"]["function"]["description"]
    assert "Script tool catalog (0 tools)" in entry["description_long"]
    assert "only_tool" not in entry["description_long"]
    assert "YES tools only" in entry["description_long"]

    yes = FakeTool()
    yes.codemode = CodeModeAccess.YES
    agent = MockRootAgent(tools=[yes, only, provider], provider_present=True)
    set_active_session(MockSession(root_agent=agent))
    data = client.get("/server/api/tools").get_json()
    entry = [t for t in data["tools"] if t["name"] == "codemode"][0]
    assert "fake_tool" in entry["description_long"]
    assert "only_tool" not in entry["description_long"]


class _ScriptDangerParams(ParametersModel):
    command: str = "x"


class ScriptDangerTool(BaseTool):
    """YES tool whose script call requires human verification."""

    name = "dangerous_script"
    description = "Dangerous script-callable tool"
    parameters_model = _ScriptDangerParams
    codemode = CodeModeAccess.YES

    def __init__(self):
        self.calls = 0

    @hv.require_human_verification
    def execute(self, **kwargs):
        self.calls += 1
        return "script-danger-ran"


class _CaptureTool(BaseTool):
    name = "capture_tool"
    description = "Captures execute arguments"
    parameters_model = FakeParams
    needs_verification_in_api = False

    def execute(self, **kwargs):
        return "captured"


@pytest.fixture(autouse=True)
def _clean_server_grant_state():
    kill_registry._reset_for_tests()
    hv.PIPELINE_MODE = False
    settings.skip_human_verification = False
    yield
    kill_registry._reset_for_tests()
    hv.PIPELINE_MODE = False
    settings.skip_human_verification = False


class TestStrictVerifiedBoolean:
    @pytest.mark.parametrize(
        "value", [None, "true", "false", 0, 1, 1.5, [], {}, ["true"], {"a": 1}]
    )
    def test_non_boolean_verified_is_exact_400_before_execution(self, client, value):
        tool = FakeTool()
        tool.validate_and_execute = Mock(
            side_effect=AssertionError("invalid verified must not execute")
        )
        set_active_session(MockSession(root_agent=MockRootAgent(tools=[tool])))

        response = client.post(
            "/server/api/tools/execute",
            json={
                "name": "fake_tool",
                "arguments": {"command": "x"},
                "verified": value,
            },
        )

        assert response.status_code == 400
        assert response.get_json() == {"error": "verified must be a boolean"}
        tool.validate_and_execute.assert_not_called()

    def test_missing_verified_defaults_false(self, client):
        tool = FakeTool()
        seen = {}

        def capture(**kwargs):
            seen.update(kwargs)
            return "ok"

        tool.validate_and_execute = capture
        set_active_session(MockSession(root_agent=MockRootAgent(tools=[tool])))

        response = client.post(
            "/server/api/tools/execute",
            json={"name": "fake_tool", "arguments": {"command": "x"}},
        )

        assert response.status_code == 200
        assert "_verification_granted" not in seen
        assert seen == {"command": "x"}

    def test_json_true_is_the_only_direct_grant(self, client):
        tool = _CaptureTool()
        calls = []

        def capture(**kwargs):
            calls.append((kwargs, settings.skip_human_verification))
            return "ok"

        tool.validate_and_execute = capture
        set_active_session(MockSession(root_agent=MockRootAgent(tools=[tool])))

        response = client.post(
            "/server/api/tools/execute",
            json={
                "name": "capture_tool",
                "arguments": {"command": "x"},
                "verified": True,
            },
        )

        assert response.status_code == 200
        assert calls == [({"command": "x", "_verification_granted": True}, False)]
        assert settings.skip_human_verification is False


class TestServerErrorPrecedence:
    def test_name_error_precedes_arguments_type_error(self, client):
        set_active_session(MockSession(root_agent=MockRootAgent(tools=[FakeTool()])))
        response = client.post(
            "/server/api/tools/execute", json={"name": "", "arguments": []}
        )
        assert response.status_code == 400
        assert response.get_json() == {"error": "tool name is required"}

    def test_arguments_type_error_precedes_unknown_tool(self, client):
        set_active_session(MockSession(root_agent=MockRootAgent(tools=[FakeTool()])))
        response = client.post(
            "/server/api/tools/execute", json={"name": "missing", "arguments": []}
        )
        assert response.status_code == 400
        assert response.get_json() == {"error": "arguments must be an object"}

    def test_unknown_tool_precedes_reserved_and_invalid_verified(self, client):
        set_active_session(MockSession(root_agent=MockRootAgent(tools=[FakeTool()])))
        response = client.post(
            "/server/api/tools/execute",
            json={
                "name": "missing",
                "arguments": {"_agent_id": "forged"},
                "verified": "yes",
            },
        )
        assert response.status_code == 404
        assert response.get_json() == {"error": "tool not found"}

    def test_hidden_only_remains_unknown_before_reserved_and_verified(self, client):
        set_active_session(
            MockSession(
                root_agent=MockRootAgent(
                    tools=[FakeTool(), OnlyTool(), ProviderTool()],
                    provider_present=True,
                )
            )
        )
        response = client.post(
            "/server/api/tools/execute",
            json={
                "name": "only_tool",
                "arguments": {"_registry_record": "forged"},
                "verified": "yes",
            },
        )
        assert response.status_code == 404
        assert response.get_json() == {"error": "tool not found"}

    def test_reserved_argument_precedes_invalid_verified(self, client):
        set_active_session(MockSession(root_agent=MockRootAgent(tools=[FakeTool()])))
        response = client.post(
            "/server/api/tools/execute",
            json={
                "name": "fake_tool",
                "arguments": {"command": "x", "_model_str": "forged"},
                "verified": "yes",
            },
        )
        assert response.status_code == 400
        assert "reserved argument" in response.get_json()["error"]

    def test_invalid_verified_precedes_verification_403(self, client):
        tool = DangerousTool()
        tool.validate_and_execute = Mock(
            side_effect=AssertionError("verification must precede execution")
        )
        set_active_session(MockSession(root_agent=MockRootAgent(tools=[tool])))
        response = client.post(
            "/server/api/tools/execute",
            json={
                "name": "dangerous_tool",
                "arguments": {"command": "x"},
                "verified": "false",
            },
        )
        assert response.status_code == 400
        assert response.get_json() == {"error": "verified must be a boolean"}
        tool.validate_and_execute.assert_not_called()

    def test_verification_403_precedes_execution(self, client):
        tool = DangerousTool()
        tool.validate_and_execute = Mock(
            side_effect=AssertionError("unverified dangerous tool must not run")
        )
        set_active_session(MockSession(root_agent=MockRootAgent(tools=[tool])))
        response = client.post(
            "/server/api/tools/execute",
            json={
                "name": "dangerous_tool",
                "arguments": {"command": "x"},
                "verified": False,
            },
        )
        assert response.status_code == 403
        tool.validate_and_execute.assert_not_called()

    @pytest.mark.parametrize(
        "reserved",
        [
            "_verification_granted",
            "_model_str",
            "_agent_id",
            "_tool_call_id",
            "_registry_record",
            "_hook_request_stop",
            "_can_query_results",
        ],
    )
    def test_each_reserved_argument_is_rejected_before_execution(
        self, client, reserved
    ):
        tool = FakeTool()
        tool.validate_and_execute = Mock(
            side_effect=AssertionError("reserved input must not execute")
        )
        set_active_session(MockSession(root_agent=MockRootAgent(tools=[tool])))
        response = client.post(
            "/server/api/tools/execute",
            json={
                "name": "fake_tool",
                "arguments": {"command": "x", reserved: "forged"},
                "verified": True,
            },
        )
        assert response.status_code == 400
        assert reserved in response.get_json()["error"]
        tool.validate_and_execute.assert_not_called()

    def test_rejected_http_input_does_not_consume_verification(self, client):
        set_active_session(MockSession(root_agent=MockRootAgent(tools=[FakeTool()])))
        bad = client.post(
            "/server/api/tools/execute",
            json={
                "name": "fake_tool",
                "arguments": {"command": "x"},
                "verified": "true",
            },
        )
        assert bad.status_code == 400
        good = client.post(
            "/server/api/tools/execute",
            json={"name": "fake_tool", "arguments": {"command": "x"}},
        )
        assert good.status_code == 200


class TestVerifiedDirectCallOnly:
    def test_verified_codemode_nested_tool_follows_own_verification(
        self, client, monkeypatch
    ):
        monkeypatch.setattr(
            "wichy.tools.codemode.tool.load_codemode_config",
            lambda *a, **k: CodemodeConfig(True, 120.0, 200000),
        )
        nested = ScriptDangerTool()
        sandbox = FakeSandbox(
            [
                SandboxEvent(
                    kind="call",
                    name="dangerous_script",
                    args={"command": "x"},
                )
            ],
            final_value="script-done",
        )
        codemode = CodeModeTool(sandbox=sandbox)
        agent = MockRootAgent(tools=[nested, codemode], provider_present=True)
        set_active_session(MockSession(root_agent=agent))

        with patch.object(hv, "prompt_session") as session:
            session.prompt.return_value = "n"
            response = client.post(
                "/server/api/tools/execute",
                json={
                    "name": "codemode",
                    "arguments": {"code": "return await tools.dangerous_script({});"},
                    "verified": True,
                },
            )

        assert response.status_code == 200
        data = response.get_json()
        assert data["status"] == "ok"
        assert data["result"] == "script-done"
        assert nested.calls == 0
        assert session.prompt.call_count == 1

    def test_verified_direct_task_descendant_denied(self, client, monkeypatch):

        inner = ScriptDangerTool()

        class FakeTask:
            def __init__(self, **kwargs):
                self.context = SimpleNamespace(custom_suffix="fake-task-000001")

            def pre_register(self):
                return self.context.custom_suffix

            def run(self):
                return inner.validate_and_execute(command="x")

        definition = TaskAgentDefinitionBase(
            name="descendant-task",
            description="descendant",
            system_prompt="You are a test.",
        )
        monkeypatch.setattr("wichy.tools.task_tool.TaskAgent", FakeTask)
        monkeypatch.setattr(
            "wichy.tools.task_tool.TASK_AGENT_DEFS",
            {definition.name: definition},
        )
        monkeypatch.setattr("wichy.tools.task_tool.get_all_tools", lambda: [])
        monkeypatch.setattr("wichy.tools.task_tool.get_active_context", lambda: None)
        tool = __import__(
            "wichy.tools.task_tool", fromlist=["TaskAgentTool"]
        ).TaskAgentTool()
        set_active_session(MockSession(root_agent=MockRootAgent(tools=[tool])))

        with patch.object(hv, "prompt_session") as session:
            session.prompt.return_value = "n"
            response = client.post(
                "/server/api/tools/execute",
                json={
                    "name": "task",
                    "arguments": {
                        "description": "descendant",
                        "prompt": "run it",
                        "subagent_type": "descendant-task",
                        "model_str": "test/model",
                    },
                    "verified": True,
                },
            )

        assert response.status_code == 200
        result = response.get_json()["result"]
        assert "denied" in result.lower()
        assert inner.calls == 0
        assert session.prompt.call_count == 1


class TestServerCodeModeNestedRestrictions:
    def test_http_codemode_nested_parallel_calls_keep_only_hidden(
        self, client, monkeypatch
    ):
        monkeypatch.setattr(
            "wichy.tools.codemode.tool.load_codemode_config",
            lambda *a, **k: CodemodeConfig(True, 120.0, 200000),
        )
        yes = FakeTool()
        yes.codemode = CodeModeAccess.YES
        only = OnlyTool()
        only.execute = Mock(side_effect=AssertionError("ONLY must not execute"))

        sandbox = FakeSandbox(
            [
                SandboxEvent(kind="call", name="only_tool", args={"command": "x"}),
                SandboxEvent(kind="call", name="fake_tool", args={"command": "yes"}),
            ],
            final_value="nested-complete",
        )
        provider = CodeModeTool(sandbox=sandbox)
        agent = MockRootAgent(tools=[yes, only, provider], provider_present=True)
        set_active_session(MockSession(root_agent=agent))

        response = client.post(
            "/server/api/tools/execute",
            json={
                "name": "codemode",
                "arguments": {
                    "code": (
                        "const results = await Promise.all(["
                        "tools.call('only_tool', {command:'x'}),"
                        "tools.call('fake_tool', {command:'yes'})]);"
                        "return results.join(',');"
                    )
                },
                "verified": True,
            },
        )

        assert response.status_code == 200
        assert response.get_json()["result"] == "nested-complete"
        only.execute.assert_not_called()
        assert len(sandbox.received) == 2
        assert sandbox.received[0].ok is False
        assert sandbox.received[0].error["type"] == "UnknownTool"
        assert sandbox.received[1].ok is True
        assert "executed with" in sandbox.received[1].value

        with final_tools_scope([yes, only]):
            with server_execution_scope():
                with server_execution_scope():
                    table = CodeModeTool(sandbox=sandbox)._script_table()
        assert table == [yes]


class TestServerCodeModeConstructionSnapshot:
    def test_enabled_construction_representation_survives_runtime_disable(
        self, client, monkeypatch, tmp_path
    ):

        monkeypatch.chdir(tmp_path)
        enabled = CodemodeConfig(True, 120.0, 200000)
        monkeypatch.setattr(
            "wichy.tools.codemode.tool.load_codemode_config",
            lambda *a, **k: enabled,
        )

        yes = FakeTool()
        yes.codemode = CodeModeAccess.YES
        yes.execute = Mock(side_effect=AssertionError("disabled must not execute"))
        sandbox = FakeSandbox(
            [SandboxEvent(kind="call", name="fake_tool", args={"command": "x"})],
            final_value="must-not-run",
        )
        provider = CodeModeTool(sandbox=sandbox)
        root = RootAgent(
            model_str="test-model",
            tools=[yes, provider],
            print_info_lines=False,
        )
        set_active_session(MockSession(root_agent=root))

        first = client.get("/server/api/tools")
        first_bytes = first.data
        entry = [t for t in first.get_json()["tools"] if t["name"] == "codemode"][0]
        assert root.provider_present is True
        assert "fake_tool" in entry["description_long"]
        assert "Script tool catalog (1 tool)" in entry["description_long"]
        assert entry["description_long"] == entry["schema"]["function"]["description"]
        definitions = root._get_tool_definitions()
        definitions_bytes = json.dumps(definitions, sort_keys=True).encode()

        disabled = CodemodeConfig(False, 120.0, 200000)
        monkeypatch.setattr(
            "wichy.tools.codemode.tool.load_codemode_config",
            lambda *a, **k: disabled,
        )
        executed = client.post(
            "/server/api/tools/execute",
            json={
                "name": "codemode",
                "arguments": {"code": "return await tools.fake_tool({});"},
                "verified": True,
            },
        )

        assert executed.status_code == 200
        assert (
            executed.get_json()["result"]
            == "[error: CodeModeUnavailable: Code Mode is unavailable.]"
        )
        yes.execute.assert_not_called()
        assert sandbox.received == []
        assert root.provider_present is True
        assert root._get_tool_definitions() == definitions
        assert json.dumps(root._get_tool_definitions(), sort_keys=True).encode() == (
            definitions_bytes
        )
        assert client.get("/server/api/tools").data == first_bytes
