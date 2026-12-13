import json
import threading
import urllib.request
from types import SimpleNamespace

from flask import Blueprint, Flask
from werkzeug.serving import make_server

from wichy.config import settings
from wichy.constants import ROLE_ASSISTANT, ROLE_TOOL
from wichy.context.handler import new_context
from wichy.event_log import close_all, get_event_store
from wichy.llm_backend import Message, called_tool, function
from wichy.root_agent.root_agent import RootAgent
from wichy.tools.base import BaseTool, ParametersModel
from wichy.wichy_server.api import register_routes, set_active_session, set_input_queue

from tests.root_agent._fakes import fake_invoker_factory


class _Params(ParametersModel):
    pass


class _GatedTool(BaseTool):
    name: str = "gated_tool"
    description: str = "Gated live test tool"
    parameters_model = _Params

    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()

    def execute(self, **kwargs) -> str:
        self.started.set()
        assert self.release.wait(timeout=5)
        self.finished.set()
        return "live-result"


def _response():
    return SimpleNamespace(
        message=Message(
            role=ROLE_ASSISTANT,
            content="Use the live tool.",
            finish_reason="tool_calls",
            tool_calls=[
                called_tool(
                    id="live-call",
                    type="function",
                    function=function(name="gated_tool", arguments="{}"),
                )
            ],
        ),
        usage=None,
    )


def _post(url):
    request = urllib.request.Request(url, data=b"ignored", method="POST")
    with urllib.request.urlopen(request, timeout=3) as response:
        return response.status, json.loads(response.read())


def _get_json(url):
    with urllib.request.urlopen(url, timeout=3) as response:
        return json.loads(response.read())


def test_live_http_stop_preserves_completed_tool_batch(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "contexts_dir", tmp_path / "contexts")
    monkeypatch.setattr(
        "wichy.event_log.paths.settings",
        SimpleNamespace(events_dir=tmp_path / "events"),
    )
    context = new_context()
    context.start_watching = lambda *args, **kwargs: None
    tool = _GatedTool()
    calls = []
    agent = RootAgent(
        model_str="ollama/test",
        tools=[tool],
        context=context,
        name="live-stop",
        print_info_lines=False,
        agent_has_first_initiative=False,
        llm_invoker_factory=fake_invoker_factory([_response()], calls),
    )
    app = Flask(__name__)
    blueprint = Blueprint("live_stop_test", __name__, url_prefix="/server/api")
    register_routes(blueprint)
    app.register_blueprint(blueprint)
    server = make_server("127.0.0.1", 0, app, threaded=True)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    result = []
    errors = []

    def run_root():
        try:
            result.append(agent.process("Hello"))
        except Exception as error:
            errors.append(error)

    root_thread = threading.Thread(target=run_root)
    base_url = f"http://127.0.0.1:{server.server_port}/server/api"
    try:
        server_thread.start()
        set_active_session(SimpleNamespace(root_agent=agent))
        root_thread.start()
        assert tool.started.wait(timeout=3)
        request_result = []
        request_thread = threading.Thread(
            target=lambda: request_result.append(_post(f"{base_url}/root/stop"))
        )
        request_thread.start()
        request_thread.join(timeout=3)
        assert not request_thread.is_alive()
        assert request_result == [(200, {"status": "ok"})]
        assert root_thread.is_alive()
        assert not tool.finished.is_set()
        tool.release.set()
        root_thread.join(timeout=5)
        assert not root_thread.is_alive()
        assert errors == []
        assert result == [None]
        assert tool.finished.is_set()
        assert len(calls) == 1
        assert agent._last_turn_was_stopped()
        assistant = [e for e in context.context if e.get("tool_calls")]
        tool_results = [e for e in context.context if e.get("role") == ROLE_TOOL]
        assert len(assistant) == len(tool_results) == 1
        assert tool_results[0]["tool_call_id"] == assistant[0]["tool_calls"][0]["id"]
        assert tool_results[0]["content"] == "live-result"
        store = get_event_store(agent.context.session_id)
        assert store.flush(timeout=3)
        deadline = threading.Event()
        waiter = threading.Thread(target=lambda: deadline.wait(timeout=3))
        waiter.start()
        while not deadline.is_set():
            payload = _get_json(f"{base_url}/events?since_id=0&limit=100")
            stopped = [
                event
                for event in payload["events"]
                if event["event_type"] == "turn_stopped"
            ]
            if stopped:
                break
            deadline.wait(timeout=0.01)
        waiter.join(timeout=4)
        assert len(stopped) == 1
        assert stopped[0]["payload"] == {"stopped": True}
        event_types = [event["event_type"] for event in payload["events"]]
        assert "turn_failed" not in event_types
        assert "tool_call_killed" not in event_types
    finally:
        tool.release.set()
        if root_thread.is_alive():
            root_thread.join(timeout=5)
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=3)
        context.stop_watching()
        close_all()
        set_active_session(None)
        set_input_queue(None)
