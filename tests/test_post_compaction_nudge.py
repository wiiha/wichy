"""Tests for the post-compaction re-priming nudge (Stage 1)."""

import uuid
from unittest.mock import MagicMock, Mock, patch

import pytest

from wichy.agent_builder import AgentBuilder, CompactionConfigError
from wichy.cli_parser import CliConfig
from wichy.context.handler import new_context as real_new_context
from wichy.hooks.executor import HookExecutionResult
from wichy.hooks.types import HookType
from wichy.root_agent.compaction import COMPACTION_SUMMARY_MARKER
from wichy.root_agent.root_agent import POST_COMPACTION_NUDGE_DEFAULT, RootAgent
from wichy.tools.base import BaseTool, ParametersModel

from tests.root_agent._fakes import fake_invoker_factory


def _own_dir(monkeypatch, tmp_path, name):
    d = tmp_path / name
    d.mkdir()
    monkeypatch.chdir(d)


class MockToolParameters(ParametersModel):
    """Parameters model for mock tool."""

    pass


class MockTool(BaseTool):
    """Mock tool for testing."""

    name: str = "mock_tool"
    description: str = "A mock tool for testing"
    parameters_model = MockToolParameters

    def execute(self, **kwargs) -> str:
        return "Mocked result"


def _no_watch_context(monkeypatch):
    def wrapper(*args, **kwargs):
        ctx = real_new_context(*args, **kwargs)
        ctx.start_watching = lambda *a, **k: None
        return ctx

    monkeypatch.setattr("wichy.root_agent.root_agent.new_context", wrapper)


def _real_agent(monkeypatch, **kwargs):
    _no_watch_context(monkeypatch)
    return RootAgent(
        model_str="ollama/test",
        tools=[MockTool()],
        context=None,
        name="test-agent",
        agent_has_first_initiative=False,
        **kwargs,
    )


def _mock_agent(messages, **kwargs):
    mock_context = MagicMock()
    mock_context.return_value = messages
    mock_context.context = messages
    mock_context.__len__ = MagicMock(side_effect=lambda: len(messages))
    mock_context.append = Mock(side_effect=lambda entry: messages.append(entry))
    mock_context.add = MagicMock()
    mock_context.add_log = MagicMock()
    mock_context.start_watching = MagicMock()
    mock_context.stop_watching = MagicMock()
    mock_context.delete = MagicMock()
    mock_context.path = MagicMock()
    mock_context.session_id = "test-session"
    agent = RootAgent(
        model_str="ollama/test",
        tools=[MockTool()],
        context=mock_context,
        name="test-agent",
        agent_has_first_initiative=False,
        **kwargs,
    )
    return agent, mock_context


def _turn_response(content, prompt_tokens, tool_calls=None, completion_tokens=50):
    response = MagicMock()
    response.message = MagicMock()
    response.message.content = content
    response.message.role = "assistant"
    response.message.reasoning = None
    response.message.finish_reason = "tool_calls" if tool_calls else "stop"
    response.message.tool_calls = tool_calls
    response.usage = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
    }
    return response


def _summary_response(content, completion_tokens=10):
    response = Mock()
    response.message = Mock()
    response.message.content = content
    response.usage = {"completion_tokens": completion_tokens}
    return response


def _tool_call():
    mock_tool_call = MagicMock()
    mock_tool_call.id = "call_123"
    mock_tool_call.type = "function"
    mock_tool_call.function = MagicMock()
    mock_tool_call.function.name = "mock_tool"
    mock_tool_call.function.arguments = "{}"
    return mock_tool_call


def _nudges(entries):
    return [
        e
        for e in entries
        if e.get("role") == "user" and e.get("content") == POST_COMPACTION_NUDGE_DEFAULT
    ]


class TestInjectOnly:
    """Test 1: the nudge is injected once as the last entry at both sites."""

    def _run_site1(self, monkeypatch, tmp_path, strategy):
        _own_dir(monkeypatch, tmp_path, f"site1-{strategy}-{uuid.uuid4().hex}")
        agent = _real_agent(
            monkeypatch,
            auto_compact_threshold=1,
            compaction_strategy=strategy,
            compaction_keep_tail_items=10,
        )
        turn = _turn_response("Answer.", 2000)
        agent._llm_invoker_factory = fake_invoker_factory([turn])
        with patch(
            "wichy.root_agent.root_agent.call",
            return_value=_summary_response("Summary of the session."),
        ):
            agent.process("Hello")
        return agent

    def _run_site2(self, monkeypatch, tmp_path, strategy):
        _own_dir(monkeypatch, tmp_path, f"site2-{strategy}-{uuid.uuid4().hex}")
        agent = _real_agent(
            monkeypatch,
            auto_compact_threshold=1,
            compaction_strategy=strategy,
            compaction_keep_tail_items=10,
        )
        tool_turn = _turn_response(
            "I will use a tool.", 2000, tool_calls=[_tool_call()]
        )
        final_turn = _turn_response("Answer.", 500)
        agent._llm_invoker_factory = fake_invoker_factory([tool_turn, final_turn])
        with (
            patch(
                "wichy.root_agent.root_agent.call",
                return_value=_summary_response("Summary of the session."),
            ),
            patch.object(agent, "handle_tools", side_effect=[True, False]),
        ):
            agent.process("Hello")
        return agent

    def _assert_site1(self, agent, strategy):
        built = agent.context.context
        assert _nudges(built)
        assert len(_nudges(built)) == 1
        assert built[-1]["content"] == POST_COMPACTION_NUDGE_DEFAULT
        assert built[-2]["role"] == "assistant"
        assert built[-2]["content"] == "Answer."
        assert any(e.get(COMPACTION_SUMMARY_MARKER) for e in built)
        if strategy == "keep_tail":
            assert built[0]["role"] == "user"
            assert built[0]["content"] == "Hello"
            assert built[1].get(COMPACTION_SUMMARY_MARKER) is True
            assert built[2]["role"] == "assistant"
            assert built[2]["content"] == "Answer."
            assert built[3]["content"] == POST_COMPACTION_NUDGE_DEFAULT
            assert len(built) == 4
        assert agent._nudge_due is False

    def _assert_site2(self, agent, strategy):
        built = agent.context.context
        assert len(_nudges(built)) == 1
        assert built[-1]["content"] == POST_COMPACTION_NUDGE_DEFAULT
        assert built[-2]["role"] == "assistant"
        assert built[-2]["content"] == "Answer."
        assert any(e.get(COMPACTION_SUMMARY_MARKER) for e in built)
        if strategy == "keep_tail":
            assert built[-1]["content"] == POST_COMPACTION_NUDGE_DEFAULT
            assert built[-2]["role"] == "assistant"
            assert built[-2]["content"] == "Answer."
            assert len([e for e in built if e.get(COMPACTION_SUMMARY_MARKER)]) == 1
        assert agent._nudge_due is False

    def test_nudge_injected_once_last_entry_inject_only(self, monkeypatch, tmp_path):
        agent = self._run_site1(monkeypatch, tmp_path, "summary_only")
        self._assert_site1(agent, "summary_only")

        agent = self._run_site1(monkeypatch, tmp_path, "keep_tail")
        self._assert_site1(agent, "keep_tail")

        agent = self._run_site2(monkeypatch, tmp_path, "summary_only")
        self._assert_site2(agent, "summary_only")

        agent = self._run_site2(monkeypatch, tmp_path, "keep_tail")
        self._assert_site2(agent, "keep_tail")


class TestEmptyMessage:
    """Test 2: an empty message disables injection."""

    def test_empty_message_disables(self, monkeypatch, tmp_path):
        _own_dir(monkeypatch, tmp_path, f"empty-message-{uuid.uuid4().hex}")
        agent = _real_agent(monkeypatch, auto_compact_threshold=1)
        agent._post_compaction_message = ""
        agent._llm_invoker_factory = fake_invoker_factory(
            [_turn_response("Answer.", 2000)]
        )
        with patch(
            "wichy.root_agent.root_agent.call",
            return_value=_summary_response("Summary of the session."),
        ):
            agent.process("Hello")

        built = agent.context.context
        assert _nudges(built) == []
        assert built[-1]["content"] == "Answer."


class TestManualCompact:
    """Test 3: a manual compact injects no nudge."""

    def test_manual_compact_no_nudge(self, monkeypatch, tmp_path):
        _own_dir(monkeypatch, tmp_path, f"manual-compact-{uuid.uuid4().hex}")
        agent = _real_agent(monkeypatch)
        agent.context.append({"role": "system", "content": "System prompt."})
        agent.context.append({"role": "user", "content": "Hello"})
        with patch(
            "wichy.root_agent.root_agent.call",
            return_value=_summary_response("Summary."),
        ):
            agent.compact_context()

        assert _nudges(agent.context.context) == []


class TestNudgeDueLifecycle:
    """Test 8: _nudge_due set and clear behavior."""

    def test_site1_success_sets_flag_mid_turn(self):
        messages = [{"role": "system", "content": "system"}]
        agent, _ = _mock_agent(messages, auto_compact_threshold=1000)
        response = _turn_response("Answer.", 2000)
        captured = []
        original_append = agent.context.append

        def capture_append(entry):
            if entry.get("role") == "assistant":
                captured.append(agent._nudge_due)
            return original_append(entry)

        agent._llm_invoker_factory = fake_invoker_factory([response])

        with (
            patch.object(agent, "_auto_compact_context"),
            patch.object(agent.context, "append", side_effect=capture_append),
        ):
            agent.process("Hello")

        assert captured == [True]
        assert agent._nudge_due is False

    def test_site2_failure_does_not_set_flag(self):
        messages = [{"role": "system", "content": "system"}]
        agent, _ = _mock_agent(messages, auto_compact_threshold=1000)
        tool_turn = _turn_response(
            "I will use a tool.", 2000, tool_calls=[_tool_call()]
        )
        final_turn = _turn_response("Answer.", 500)
        agent._llm_invoker_factory = fake_invoker_factory([tool_turn, final_turn])

        with (
            patch.object(agent, "_auto_compact_context", side_effect=Exception("boom")),
            patch.object(agent, "handle_tools", side_effect=[True, False]),
            patch("wichy.root_agent.root_agent.console"),
        ):
            agent.process("Hello")

        assert agent._nudge_due is False
        assert _nudges(messages) == []

    def test_site1_failure_propagates_and_does_not_set_flag(self):
        messages = [{"role": "system", "content": "system"}]
        agent, _ = _mock_agent(messages, auto_compact_threshold=1000)
        response = _turn_response("Answer.", 2000)
        agent._llm_invoker_factory = fake_invoker_factory([response])

        with patch.object(
            agent, "_auto_compact_context", side_effect=RuntimeError("boom")
        ):
            with pytest.raises(RuntimeError):
                agent.process("Hello")

        assert agent._nudge_due is False

    def test_compact_context_entry_clears_flag(self, monkeypatch, tmp_path):
        _own_dir(monkeypatch, tmp_path, f"clears-flag-{uuid.uuid4().hex}")
        agent = _real_agent(monkeypatch)
        agent.context.append({"role": "system", "content": "System prompt."})
        agent.context.append({"role": "user", "content": "Hello"})
        agent._nudge_due = True

        with patch(
            "wichy.root_agent.root_agent.call",
            return_value=_summary_response("Summary."),
        ):
            agent.compact_context()

        assert agent._nudge_due is False


def _builder():
    cli_config = CliConfig(
        show_log=False,
        list_tools=False,
        log_tools=False,
        log_agents=False,
        model_str="",
        tools="",
        not_tools="",
        root_agent_description="test-agent",
        load_ctx=None,
        no_server=False,
    )
    return AgentBuilder(
        cli_config=cli_config,
        tools=[],
        skills={},
        root_agent_descriptions=[],
    )


class TestResolveCompactionSettingsWiring:
    """Test 9: builder resolves and passes the two new settings."""

    def test_defaults(self, monkeypatch):
        monkeypatch.setattr(
            "wichy.agent_builder.resolved_compaction_settings", lambda: None
        )
        result = _builder()._resolve_compaction_settings()
        assert result == (
            "summary_only",
            10,
            POST_COMPACTION_NUDGE_DEFAULT,
            False,
        )

    def test_overrides(self, monkeypatch):
        monkeypatch.setattr(
            "wichy.agent_builder.resolved_compaction_settings",
            lambda: {
                "post_compaction_message": "X",
                "post_compaction_auto_process": True,
            },
        )
        result = _builder()._resolve_compaction_settings()
        assert result[2] == "X"
        assert result[3] is True

    def test_non_bool_auto_process_raises(self, monkeypatch):
        monkeypatch.setattr(
            "wichy.agent_builder.resolved_compaction_settings",
            lambda: {"post_compaction_auto_process": "yes"},
        )
        with pytest.raises(CompactionConfigError):
            _builder()._resolve_compaction_settings()

    def test_agent_carries_attrs(self):
        agent, _ = _mock_agent(
            [],
            post_compaction_message="X",
            post_compaction_auto_process=True,
        )
        assert agent._post_compaction_message == "X"
        assert agent._post_compaction_auto_process is True


class TestAbortPath:
    """Test 10: a tool-handling failure aborts without injecting the nudge."""

    def test_abort_path_no_nudge(self, monkeypatch, tmp_path):
        _own_dir(monkeypatch, tmp_path, f"abort-path-{uuid.uuid4().hex}")
        agent = _real_agent(monkeypatch, auto_compact_threshold=1)
        agent._llm_invoker_factory = fake_invoker_factory(
            [_turn_response("Answer.", 2000, tool_calls=[_tool_call()])]
        )

        with (
            patch(
                "wichy.root_agent.root_agent.call",
                return_value=_summary_response("Summary of the session."),
            ),
            patch.object(agent, "handle_tools", side_effect=RuntimeError("boom")),
        ):
            with pytest.raises(RuntimeError):
                agent.process("Hello")

        assert _nudges(agent.context.context) == []


class TestAutoProcess:
    """Tests 4, 6 and 7: auto-process runs an inner nudge turn."""

    def _auto_agent(self, monkeypatch, tmp_path, name):
        _own_dir(monkeypatch, tmp_path, f"{name}-{uuid.uuid4().hex}")
        return _real_agent(
            monkeypatch,
            auto_compact_threshold=1,
            post_compaction_auto_process=True,
        )

    def test_auto_process_runs_nudge_turn(self, monkeypatch, tmp_path):
        agent = self._auto_agent(monkeypatch, tmp_path, "auto-process")
        agent._llm_invoker_factory = fake_invoker_factory(
            [_turn_response("Answer.", 2000), _turn_response("Nudge done.", 0)]
        )
        with (
            patch(
                "wichy.root_agent.root_agent.call",
                return_value=_summary_response("Summary of the session."),
            ),
            patch.object(agent, "_emit_event") as mock_emit,
        ):
            result = agent.process("Hello")

        built = agent.context.context
        assert result == "Answer."
        assert len(_nudges(built)) == 1
        assert built[-1]["role"] == "assistant"
        assert built[-1]["content"] == "Nudge done."
        assert agent._nudge_depth == 0
        nudge_events = [
            c
            for c in mock_emit.call_args_list
            if c.args
            and c.args[0] == "user_message_received"
            and c.args[1].get("source") == "post_compaction_nudge"
        ]
        assert nudge_events

    def test_nudge_turn_failure_delivers_outer_answer(self, monkeypatch, tmp_path):
        agent = self._auto_agent(monkeypatch, tmp_path, "auto-process-fail")
        agent._llm_invoker_factory = fake_invoker_factory(
            [_turn_response("Answer.", 2000), Exception("boom")]
        )
        with (
            patch(
                "wichy.root_agent.root_agent.call",
                return_value=_summary_response("Summary of the session."),
            ),
            patch("wichy.root_agent.root_agent.console") as mock_console,
        ):
            result = agent.process("Hello")

        assert result == "Answer."
        assert len(_nudges(agent.context.context)) == 1
        assert agent._nudge_depth == 0
        assert any(
            "Post-compaction nudge turn failed" in str(c.args[0])
            for c in mock_console.log.call_args_list
            if c.args
        )

    def test_pre_response_rewrite_targets_outer_reply(self, monkeypatch, tmp_path):
        agent = self._auto_agent(monkeypatch, tmp_path, "auto-process-rewrite")
        agent._llm_invoker_factory = fake_invoker_factory(
            [_turn_response("Answer.", 2000), _turn_response("Nudge done.", 0)]
        )

        def hooks_side_effect(hook_type, **kwargs):
            if (
                hook_type == HookType.PRE_RESPONSE_TO_USER
                and kwargs.get("response_content") == "Answer."
            ):
                return HookExecutionResult(modified_output="EDITED")
            return HookExecutionResult()

        with (
            patch(
                "wichy.root_agent.root_agent.call",
                return_value=_summary_response("Summary of the session."),
            ),
            patch(
                "wichy.root_agent.root_agent.HookExecutor.run_context_hooks",
                side_effect=hooks_side_effect,
            ),
            patch.object(agent, "_emit_event"),
        ):
            result = agent.process("Hello")

        built = agent.context.context
        assert result == "EDITED"
        assistant_entries = [e for e in built if e.get("role") == "assistant"]
        assert len(assistant_entries) == 2
        assert assistant_entries[0]["content"] == "EDITED"
        assert assistant_entries[1]["content"] == "Nudge done."

    def test_inner_compaction_no_recursion_identity_guard(self, monkeypatch, tmp_path):
        _own_dir(monkeypatch, tmp_path, f"inner-compaction-{uuid.uuid4().hex}")
        agent = _real_agent(
            monkeypatch,
            auto_compact_threshold=1,
            compaction_strategy="summary_only",
            post_compaction_auto_process=True,
        )
        turn_calls = []
        agent._llm_invoker_factory = fake_invoker_factory(
            [_turn_response("Answer.", 2000), _turn_response("Inner answer.", 2000)],
            turn_calls,
        )

        hook_inputs = []

        def hooks_side_effect(hook_type, **kwargs):
            if hook_type == HookType.PRE_RESPONSE_TO_USER:
                hook_inputs.append(kwargs.get("response_content"))
                if kwargs.get("response_content") == "Answer.":
                    return HookExecutionResult(modified_output="EDITED")
            return HookExecutionResult()

        summary_queue = iter(
            [
                _summary_response("Outer summary."),
                _summary_response("Inner summary."),
            ]
        )
        summary_calls = []

        def summary_side_effect(*args, **kwargs):
            summary_calls.append(1)
            return next(summary_queue)

        with (
            patch(
                "wichy.root_agent.root_agent.call",
                side_effect=summary_side_effect,
            ),
            patch.object(
                agent, "check_token_threshold", side_effect=[True] * 4
            ) as mock_threshold,
            patch(
                "wichy.root_agent.root_agent.HookExecutor.run_context_hooks",
                side_effect=hooks_side_effect,
            ),
            patch.object(agent, "_emit_event"),
            patch("wichy.root_agent.root_agent.console") as mock_console,
        ):
            result = agent.process("Hello")

        built = agent.context.context
        assert len(turn_calls) == 2
        assert len(summary_calls) == 2
        assert mock_threshold.call_count == 2
        assert hook_inputs == ["Inner answer.", "Answer."]
        assert result == "EDITED"
        assert result != "Inner answer."
        assert agent._nudge_depth == 0
        assert agent._nudge_due is False
        assert any(
            e.get(COMPACTION_SUMMARY_MARKER) and e.get("content") == "Inner summary."
            for e in built
        )
        assert sum(1 for e in built if e.get("content") == "Inner answer.") == 1
        assert not any("Inner answer. EDITED" in str(e.get("content")) for e in built)
        assert not any(e.get("content") == "EDITED" for e in built)
        assert not any(e.get("content") == "Answer." for e in built)
        assert len(_nudges(built)) == 1
        assert built[-1]["content"] == POST_COMPACTION_NUDGE_DEFAULT
        assert any(
            "superseded by a later compaction" in str(c.args[0])
            for c in mock_console.log.call_args_list
            if c.args
        )
        assert any(
            "no assistant entry to update" not in str(c.args[0])
            for c in mock_console.log.call_args_list
            if c.args
        )
