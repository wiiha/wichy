"""Tests for empty-final-response recovery in the task agent loop.

The behavioral tests here are driven through the real ``_process`` loop with
``wichy.tools.task.base.call`` patched, plus direct-invocation unit tests for
the recovery helpers. Some stop/kill branches of the recovery flow cannot be
reached from ``_process`` because earlier checks in the loop guard them; those
branches are covered only by direct unit tests in later stages.
"""

from __future__ import annotations

from typing import Any, Optional
from unittest.mock import MagicMock, patch

import pytest

from wichy.llm_backend import LLMBackendContextLimitReached
from wichy.tools.base import BaseTool, ParametersModel
from wichy.tools.task.base import (
    _AttemptResult,
    _RECOVERY_SUMMARY_PROMPT,
    _RECOVERY_WARNING,
    _TASK_KILLED_RESULT,
    TaskAgent,
    TaskAgentDefinitionBase,
)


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
    """Context/event files are CWD-relative; keep them out of the repo."""
    monkeypatch.chdir(tmp_path)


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
        all_tools_not_instantiated=[],
        max_turns=max_turns,
    )


def _response(
    content: Optional[str],
    finish_reason: str = "stop",
    tool_calls: Optional[list[Any]] = None,
    reasoning: Optional[str] = None,
) -> MagicMock:
    response = MagicMock()
    response.message.content = content
    response.message.reasoning = reasoning
    response.message.tool_calls = tool_calls
    response.message.finish_reason = finish_reason
    return response


def test_path_a_empty_content_triggers_recovery() -> None:
    """An empty final answer on path A is replaced by a recovered answer."""
    agent = _make_agent(max_turns=None)
    responses = [
        _response(content="", finish_reason="stop", tool_calls=None),
        _response(content="recovered answer", finish_reason="stop", tool_calls=None),
    ]
    state = {"n": 0}
    events: list[dict[str, Any]] = []

    def mock_call(*_args: Any, **_kwargs: Any) -> MagicMock:
        response = responses[state["n"]]
        state["n"] += 1
        return response

    def record_event(_self: TaskAgent, event_type: str, payload: dict) -> None:
        events.append({"event": event_type, **payload})

    with (
        patch("wichy.tools.task.base.call", side_effect=mock_call),
        patch.object(TaskAgent, "_emit_event", record_event),
    ):
        result = agent.run()

    assert result == "recovered answer"

    context = agent.context()
    warning = "This answer will be your last. Provide your final answer now."
    warning_index = next(
        i
        for i, msg in enumerate(context)
        if msg["role"] == "user" and msg["content"] == warning
    )
    recovered_index = next(
        i
        for i, msg in enumerate(context)
        if msg["role"] == "assistant" and msg["content"] == "recovered answer"
    )
    assert recovered_index == warning_index + 1
    assert not any(
        msg["role"] == "assistant" and (msg["content"] or "").strip() == ""
        for msg in context
    )


def test_non_empty_final_response_is_unchanged_noop() -> None:
    """A normal final answer is returned untouched with no recovery call."""
    agent = _make_agent(max_turns=None)
    response = _response(content="final answer", finish_reason="stop", tool_calls=None)
    calls: list[Any] = []

    def mock_call(*args: Any, **kwargs: Any) -> MagicMock:
        calls.append((args, kwargs))
        return response

    with patch("wichy.tools.task.base.call", side_effect=mock_call):
        result = agent.run()

    assert result is not None and result == "final answer"
    assert len(calls) == 1

    context = agent.context()
    warning = "This answer will be your last. Provide your final answer now."
    assert not any(
        msg["role"] == "user" and warning in (msg["content"] or "") for msg in context
    )
    assert context[-1]["role"] == "assistant"
    assert context[-1]["content"] == "final answer"


def test_killed_before_forced_attempt_returns_killed_result() -> None:
    agent = _make_agent(max_turns=None)
    agent._killed.set()

    def mock_call(*_args: Any, **_kwargs: Any) -> MagicMock:
        raise AssertionError("call must not happen")

    with patch("wichy.tools.task.base.call", side_effect=mock_call):
        result = agent._recovery_attempt("forced", "path_a")

    assert result == _AttemptResult(True, _TASK_KILLED_RESULT)


def test_killed_during_forced_attempt_returns_killed_result() -> None:
    agent = _make_agent(max_turns=None)

    def mock_call(*_args: Any, **_kwargs: Any) -> MagicMock:
        agent._killed.set()
        return _response(content="mid-kill answer")

    with patch("wichy.tools.task.base.call", side_effect=mock_call):
        result = agent._recovery_attempt("forced", "path_a")

    assert result == _AttemptResult(True, _TASK_KILLED_RESULT)

    context = agent.context()
    warning_index = next(
        i
        for i, msg in enumerate(context)
        if msg["role"] == "user" and msg["content"] == _RECOVERY_WARNING
    )
    assert not any(msg["role"] == "assistant" for msg in context[warning_index + 1 :])


def test_recovery_attempt_stopped_pre_check_returns_coerced_summary() -> None:
    agent = _make_agent(max_turns=None)
    agent._stop_event.set()

    def mock_call(*_args: Any, **_kwargs: Any) -> MagicMock:
        raise AssertionError("call must not happen")

    with (
        patch("wichy.tools.task.base.call", side_effect=mock_call),
        patch.object(TaskAgent, "_gen_summary", return_value="") as gen_summary,
    ):
        result = agent._recovery_attempt("forced", "path_a")

    assert result == _AttemptResult(True, "")
    gen_summary.assert_called_once()


def test_stopped_after_forced_attempt_with_non_empty_returns_recovered_answer() -> None:
    agent = _make_agent(max_turns=None)

    def mock_call(*_args: Any, **_kwargs: Any) -> MagicMock:
        agent._stop_event.set()
        return _response(content="recovered under stop")

    with (
        patch("wichy.tools.task.base.call", side_effect=mock_call),
        patch.object(TaskAgent, "_gen_summary") as gen_summary,
    ):
        result = agent._recovery_attempt("forced", "path_a")

    assert result == _AttemptResult(True, "recovered under stop")

    context = agent.context()
    recovered_index = next(
        i
        for i, msg in enumerate(context)
        if msg["role"] == "assistant" and msg["content"] == "recovered under stop"
    )
    warning_index = next(
        i
        for i, msg in enumerate(context)
        if msg["role"] == "user" and msg["content"] == _RECOVERY_WARNING
    )
    assert recovered_index == warning_index + 1
    gen_summary.assert_not_called()


def test_forced_attempt_also_empty_falls_back_to_summary() -> None:
    agent = _make_agent(max_turns=None)
    responses = [
        _response(content="", finish_reason="stop", tool_calls=None),
        _response(content="summary answer", finish_reason="stop", tool_calls=None),
    ]
    state = {"n": 0}

    def mock_call(*_args: Any, **_kwargs: Any) -> MagicMock:
        response = responses[state["n"]]
        state["n"] += 1
        return response

    with patch("wichy.tools.task.base.call", side_effect=mock_call):
        result = agent._recover_empty_final_response("path_a")

    assert result == "summary answer"
    assert state["n"] == 2

    context = agent.context()
    warning_index = next(
        i
        for i, msg in enumerate(context)
        if msg["role"] == "user" and msg["content"] == _RECOVERY_WARNING
    )
    summary_index = next(
        i
        for i, msg in enumerate(context)
        if msg["role"] == "user" and msg["content"] == _RECOVERY_SUMMARY_PROMPT
    )
    assert warning_index < summary_index


def test_forced_attempt_generic_exception_falls_back_to_summary() -> None:
    agent = _make_agent(max_turns=None)
    calls = {"n": 0}

    def mock_call(*_args: Any, **_kwargs: Any) -> MagicMock:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("backend broke")
        return _response(
            content="summary answer", finish_reason="stop", tool_calls=None
        )

    with patch("wichy.tools.task.base.call", side_effect=mock_call):
        result = agent._recover_empty_final_response("path_a")

    assert result == "summary answer"
    assert calls["n"] == 2


def test_context_limit_on_forced_attempt_ends_recovery_without_summary() -> None:
    agent = _make_agent(max_turns=None)
    calls = {"n": 0}

    def mock_call(*_args: Any, **_kwargs: Any) -> MagicMock:
        calls["n"] += 1
        if calls["n"] == 1:
            raise LLMBackendContextLimitReached()
        raise AssertionError("no summary allowed")

    with patch("wichy.tools.task.base.call", side_effect=mock_call):
        result = agent._recover_empty_final_response("path_a")

    assert result == ""
    assert calls["n"] == 1

    context = agent.context()
    assert not any(
        msg["role"] == "user" and msg["content"] == _RECOVERY_WARNING for msg in context
    )
    assert any(
        msg["role"] == "user" and msg["content"] == "Do something." for msg in context
    )


def test_context_limit_on_summary_attempt_ends_recovery() -> None:
    agent = _make_agent(max_turns=None)
    calls = {"n": 0}

    def mock_call(*_args: Any, **_kwargs: Any) -> MagicMock:
        calls["n"] += 1
        if calls["n"] == 1:
            return _response(content="", finish_reason="stop", tool_calls=None)
        raise LLMBackendContextLimitReached()

    with patch("wichy.tools.task.base.call", side_effect=mock_call):
        result = agent._recover_empty_final_response("path_a")

    assert result == ""
    assert calls["n"] == 2


def test_recovery_calls_pass_none_tool_defs() -> None:
    agent = _make_agent(max_turns=None)
    invocations: list[dict[str, Any]] = []

    sentinel = object()

    def mock_call(_context: Any, tool_defs: Any = sentinel, **kwargs: Any) -> MagicMock:
        invocations.append({**kwargs, "tool_defs": tool_defs})
        return _response(content="", finish_reason="stop", tool_calls=None)

    with patch("wichy.tools.task.base.call", side_effect=mock_call):
        result = agent._recover_empty_final_response("path_a")

    assert len(invocations) == 2
    assert all(invocation["tool_defs"] is None for invocation in invocations)
    assert result == ""


def _agent_with_tools(max_turns: Optional[int]) -> TaskAgent:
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


def _tool_call(call_id: str) -> MagicMock:
    item = MagicMock()
    item.id = call_id
    item.function.name = "echo"
    item.function.arguments = "{}"
    item.model_dump.return_value = {
        "id": call_id,
        "type": "function",
        "function": {"name": "echo", "arguments": "{}"},
    }
    return item


def _record_into(events: list[dict[str, Any]]) -> Any:
    def record_event(_self: TaskAgent, event_type: str, payload: dict) -> None:
        events.append({"type": event_type, **payload})

    return record_event


def test_path_b_empty_tool_calls_triggers_recovery() -> None:
    """Path B empty tool_calls response is recovered and the nudge survives."""
    agent = _agent_with_tools(max_turns=2)
    responses = [
        _response(
            content="",
            finish_reason="tool_calls",
            tool_calls=[_tool_call("call-1")],
        ),
        _response(
            content="",
            finish_reason="tool_calls",
            tool_calls=[_tool_call("call-2")],
        ),
        _response(content="recovered answer", finish_reason="stop", tool_calls=None),
    ]
    state = {"n": 0}
    events: list[dict[str, Any]] = []

    def mock_call(*_args: Any, **_kwargs: Any) -> MagicMock:
        response = responses[state["n"]]
        state["n"] += 1
        return response

    with (
        patch("wichy.tools.task.base.call", side_effect=mock_call),
        patch.object(TaskAgent, "_emit_event", _record_into(events)),
    ):
        result = agent.run()

    assert result == "recovered answer"

    context = agent.context()
    nudge = "No more tool calls are allowed. Provide your final answer."
    nudge_index = next(
        i
        for i, msg in enumerate(context)
        if msg["role"] == "user" and msg["content"] == nudge
    )
    warning_index = next(
        i
        for i, msg in enumerate(context)
        if msg["role"] == "user" and msg["content"] == _RECOVERY_WARNING
    )
    assert warning_index > nudge_index
    assert context[-1]["role"] == "assistant"
    assert context[-1]["content"] == "recovered answer"
    assert not any(
        msg["role"] == "assistant" and msg.get("tool_calls") == [] for msg in context
    )
    recovery = [e for e in events if e["type"] == "task_agent_final_response_recovery"]
    assert recovery[0]["trigger"] == "path_b"


def test_empty_entry_appended_for_bracket_tool_calls_is_dropped() -> None:
    """Path A empty tool_calls=[] appends then drops the empty assistant entry."""
    agent = _agent_with_tools(max_turns=None)
    responses = [
        _response(content="", finish_reason="tool_calls", tool_calls=[]),
        _response(content="recovered answer", finish_reason="stop", tool_calls=None),
    ]
    state = {"n": 0}

    def mock_call(*_args: Any, **_kwargs: Any) -> MagicMock:
        response = responses[state["n"]]
        state["n"] += 1
        return response

    with patch("wichy.tools.task.base.call", side_effect=mock_call):
        result = agent.run()

    assert result == "recovered answer"
    context = agent.context()
    assert not any(
        msg["role"] == "assistant" and (msg["content"] or "").strip() == ""
        for msg in context
    )
    assert state["n"] == 2


def test_tool_calls_finish_reason_with_empty_content_is_path_a() -> None:
    """A reachable tool_calls finish_reason with [] content is classified path A."""
    agent = _make_agent(max_turns=None)
    responses = [
        _response(content="", finish_reason="tool_calls", tool_calls=[]),
        _response(content="recovered answer", finish_reason="stop", tool_calls=None),
    ]
    state = {"n": 0}
    events: list[dict[str, Any]] = []

    def mock_call(*_args: Any, **_kwargs: Any) -> MagicMock:
        response = responses[state["n"]]
        state["n"] += 1
        return response

    with (
        patch("wichy.tools.task.base.call", side_effect=mock_call),
        patch.object(TaskAgent, "_emit_event", _record_into(events)),
    ):
        agent.run()

    recovery = [e for e in events if e["type"] == "task_agent_final_response_recovery"]
    assert recovery[0]["trigger"] == "path_a"


def test_recovery_event_payload_shape() -> None:
    """Exactly one recovery event carries the three documented payload keys."""
    agent = _make_agent(max_turns=None)
    agent.model_str = "test/model"
    responses = [
        _response(content="", finish_reason="stop", tool_calls=None),
        _response(content="recovered answer", finish_reason="stop", tool_calls=None),
    ]
    state = {"n": 0}
    events: list[dict[str, Any]] = []

    def mock_call(*_args: Any, **_kwargs: Any) -> MagicMock:
        response = responses[state["n"]]
        state["n"] += 1
        return response

    with (
        patch("wichy.tools.task.base.call", side_effect=mock_call),
        patch.object(TaskAgent, "_emit_event", _record_into(events)),
    ):
        agent.run()

    recovery = [e for e in events if e["type"] == "task_agent_final_response_recovery"]
    assert len(recovery) == 1
    payload = recovery[0]
    assert payload["attempt"] == "forced"
    assert payload["trigger"] == "path_a"
    assert payload["model_str"] == "test/model"


def test_list_content_is_coerced_to_str() -> None:
    """Non-str non-empty list content is returned through str() without recovery."""
    agent = _make_agent(max_turns=None)
    content = [{"type": "text", "text": "hello"}]
    calls: list[Any] = []
    events: list[dict[str, Any]] = []

    def mock_call(*args: Any, **kwargs: Any) -> MagicMock:
        calls.append((args, kwargs))
        return _response(content=content, finish_reason="stop", tool_calls=None)

    with (
        patch("wichy.tools.task.base.call", side_effect=mock_call),
        patch.object(TaskAgent, "_emit_event", _record_into(events)),
    ):
        result = agent.run()

    assert isinstance(result, str)
    assert result == str([{"type": "text", "text": "hello"}])
    assert not any(e["type"] == "task_agent_final_response_recovery" for e in events)
    assert len(calls) == 1


def test_terminal_return_is_coerced_for_non_recovery_path() -> None:
    """Documents the coercion boundary used for the terminal return."""
    from wichy.tools.task.base import _coerce_final_content

    assert _coerce_final_content(None) == ""
    text = "x"
    assert _coerce_final_content(text) is text
    assert _coerce_final_content("  ") == "  "
    assert _coerce_final_content([{"a": 1}]) == str([{"a": 1}])


def test_recovery_warning_message_exact() -> None:
    """The recovery prompts are exact."""
    assert _RECOVERY_WARNING == (
        "This answer will be your last. Provide your final answer now."
    )
    assert _RECOVERY_SUMMARY_PROMPT.startswith(
        "Your task is ending. Summarize your task result now, focusing on the most "
    )
    assert "No tools are available." in _RECOVERY_SUMMARY_PROMPT


def test_keyboard_interrupt_during_forced_uses_handler_summary() -> None:
    """KeyboardInterrupt during the forced attempt routes to the interrupt summary."""
    agent = _make_agent(max_turns=None)
    calls = {"n": 0}

    def mock_call(*_args: Any, **_kwargs: Any) -> MagicMock:
        calls["n"] += 1
        if calls["n"] == 1:
            return _response(content="", finish_reason="stop", tool_calls=None)
        raise KeyboardInterrupt

    with (
        patch("wichy.tools.task.base.call", side_effect=mock_call),
        patch.object(TaskAgent, "_gen_summary", return_value="handler summary"),
    ):
        result = agent.run()

    assert result == "handler summary"
    assert calls["n"] == 2


def test_kill_during_context_limit_call_returns_killed_result() -> None:
    """Context-limit handler sees stop and returns the coerced summary."""
    agent = _make_agent(max_turns=None)
    calls = {"n": 0}

    def mock_call(*_args: Any, **_kwargs: Any) -> MagicMock:
        calls["n"] += 1
        agent._stop_event.set()
        raise LLMBackendContextLimitReached()

    with (
        patch("wichy.tools.task.base.call", side_effect=mock_call),
        patch.object(TaskAgent, "_gen_summary", return_value="stopped summary"),
    ):
        result = agent._recover_empty_final_response("path_a")

    assert result == "stopped summary"
    assert calls["n"] == 1


def test_path_b_bracket_tool_calls_empty_entry_is_dropped() -> None:
    definition = TaskAgentDefinitionBase(
        name="test-agent",
        description="A test agent",
        system_prompt="You are a test agent.",
    )
    agent = TaskAgent(
        agent_definition=definition,
        prompt="Do something.",
        model="test/model",
        all_tools_not_instantiated=[EchoTool],
        max_turns=1,
    )
    responses = [
        _response(content="", finish_reason="tool_calls", tool_calls=[]),
        _response(content="recovered answer"),
    ]
    state = {"n": 0}
    events: list[dict[str, Any]] = []

    def mock_call(*_args: Any, **_kwargs: Any) -> MagicMock:
        response = responses[state["n"]]
        state["n"] += 1
        return response

    def record_event(_self: TaskAgent, event_type: str, payload: dict) -> None:
        events.append({"type": event_type, **payload})

    with (
        patch("wichy.tools.task.base.call", side_effect=mock_call),
        patch.object(TaskAgent, "_emit_event", record_event),
    ):
        result = agent.run()

    assert result == "recovered answer"
    assert not any(
        msg["role"] == "assistant" and (msg["content"] or "").strip() == ""
        for msg in agent.context()
    )
    recovery = [e for e in events if e["type"] == "task_agent_final_response_recovery"]
    assert recovery[0]["trigger"] == "path_b"


@pytest.mark.parametrize("empty", [None, "   "])
def test_none_and_whitespace_content_are_detected(empty: Optional[str]) -> None:
    agent = _make_agent(None)
    responses = [
        _response(content=empty, finish_reason="stop", tool_calls=None),
        _response(content="recovered answer"),
    ]
    state = {"n": 0}

    def mock_call(*_args: Any, **_kwargs: Any) -> MagicMock:
        response = responses[state["n"]]
        state["n"] += 1
        return response

    with patch("wichy.tools.task.base.call", side_effect=mock_call):
        result = agent.run()

    assert result == "recovered answer"
    assert not any(
        msg["role"] == "assistant" and (msg["content"] or "") == (empty or "")
        for msg in agent.context()
    )


def test_both_attempts_emit_recovery_events() -> None:
    agent = _make_agent(None)
    responses = [_response(content=""), _response(content="summary answer")]
    state = {"n": 0}
    events: list[dict[str, Any]] = []

    def mock_call(*_args: Any, **_kwargs: Any) -> MagicMock:
        response = responses[state["n"]]
        state["n"] += 1
        return response

    def record_event(_self: TaskAgent, event_type: str, payload: dict) -> None:
        events.append({"type": event_type, **payload})

    with (
        patch("wichy.tools.task.base.call", side_effect=mock_call),
        patch.object(TaskAgent, "_emit_event", record_event),
    ):
        result = agent._recover_empty_final_response("path_a")

    recovery = [e for e in events if e["type"] == "task_agent_final_response_recovery"]
    assert len(recovery) == 2
    assert [e["attempt"] for e in recovery] == ["forced", "summary"]
    assert all(e["trigger"] == "path_a" for e in recovery)
    assert result == "summary answer"


def test_context_limit_with_kill_returns_killed_result() -> None:
    agent = _make_agent(None)
    calls = {"n": 0}

    def mock_call(*_args: Any, **_kwargs: Any) -> MagicMock:
        calls["n"] += 1
        agent._killed.set()
        raise LLMBackendContextLimitReached()

    with patch("wichy.tools.task.base.call", side_effect=mock_call):
        result = agent._recover_empty_final_response("path_b")

    assert result == _TASK_KILLED_RESULT
    assert calls["n"] == 1
