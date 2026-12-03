"""Focused tests for the pluggable compaction strategies plan."""

import copy
from typing import Any
from unittest.mock import MagicMock, Mock, patch

import pytest

from wichy.hooks.executor import HookExecutionResult
from wichy.hooks.types import HookType
from wichy.root_agent.compaction import (
    COMPACTION_SUMMARY_MARKER,
    select_keep_tail_tail,
)
from wichy.root_agent.root_agent import (
    POST_COMPACTION_NUDGE_DEFAULT,
    ContextResetStrategies,
    RootAgent,
)
from wichy.tools.base import BaseTool, ParametersModel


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


class TestStage1Marker:
    """Verify the compaction summary entry carries an internal marker."""

    def setup_method(self):
        self.messages = [
            {"role": "system", "content": "You are a helpful assistant."},
            {"role": "user", "content": "Tell me about Python."},
            {"role": "assistant", "content": "Python is a programming language..."},
        ]
        self.mock_context = MagicMock()
        self.mock_context.return_value = self.messages
        self.mock_context.context = self.messages
        self.mock_context.append = MagicMock()
        self.mock_context.add = MagicMock()
        self.mock_context.add_log = MagicMock()
        self.mock_context.start_watching = MagicMock()
        self.mock_context.stop_watching = MagicMock()
        self.mock_context.delete = MagicMock()
        self.mock_context.session_id = "test-session"
        self.mock_context.path = MagicMock()

        self.root_agent = RootAgent(
            model_str="ollama/test",
            tools=[MockTool()],
            context=self.mock_context,
            name="test-agent",
            agent_has_first_initiative=False,
        )

    def test_summary_entry_carries_marker(self):
        summary_text = "User asked about Python; assistant explained it."
        mock_response = Mock()
        mock_response.message = Mock()
        mock_response.message.content = summary_text

        with patch("wichy.root_agent.root_agent.call") as mock_call:
            mock_call.return_value = mock_response

            self.root_agent.compact_context()

        raw = self.root_agent.context.context
        assert raw[-1].get("_is_compaction_summary")

        view = self.root_agent.context()
        assert all("_is_compaction_summary" not in entry for entry in view)
        assert view[-1]["role"] == "user"
        assert summary_text in view[-1]["content"]


def _make_agent(messages, **kwargs):
    """Build a RootAgent over a MagicMock context backed by *messages*."""
    mock_context = MagicMock()
    mock_context.context = messages
    mock_context.return_value = messages
    mock_context.append = MagicMock(side_effect=messages.append)
    mock_context.add = MagicMock()
    mock_context.add_log = MagicMock()
    mock_context.start_watching = MagicMock()
    mock_context.stop_watching = MagicMock()
    mock_context.delete = MagicMock()
    mock_context.session_id = "test-session"
    mock_context.path = MagicMock()
    agent = RootAgent(
        model_str="ollama/test",
        tools=[MockTool()],
        context=mock_context,
        name="test-agent",
        agent_has_first_initiative=False,
        **kwargs,
    )
    return agent, mock_context


def _mock_llm_response(content, prompt_tokens, tool_calls=None):
    """Build a mock LLM response carrying usage for threshold checks."""
    response = MagicMock()
    response.message = MagicMock()
    response.message.content = content
    response.message.role = "assistant"
    response.message.reasoning = None
    response.message.finish_reason = "stop" if not tool_calls else "tool_calls"
    response.message.tool_calls = tool_calls
    response.usage = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": 50,
        "total_tokens": prompt_tokens + 50,
    }
    return response


class TestStage2Plumbing:
    """Verify compaction plumbing and guards introduced in Stage 2."""

    def setup_method(self):
        self.messages = [
            {"role": "system", "content": "You are a helpful assistant."},
            {"role": "user", "content": "Tell me about Python."},
            {"role": "assistant", "content": "Python is a programming language..."},
        ]

    def test_compact_empty_context_noop(self):
        agent, mock_context = _make_agent([])
        original = agent.context

        with patch("wichy.root_agent.root_agent.call") as mock_call:
            agent.compact_context()

        mock_call.assert_not_called()
        assert agent.context is original

    def test_reset_empty_context_noop(self):
        agent, _ = _make_agent([])
        strategy = ContextResetStrategies.NUKE

        with (
            patch(
                "wichy.root_agent.root_agent.HookExecutor.run_context_hooks"
            ) as mock_hooks,
            patch.object(agent, "_emit_event") as mock_emit,
        ):
            agent.reset_context(strategy)

        mock_hooks.assert_not_called()
        mock_emit.assert_not_called()

    def test_in_flight_reply_plumbed_to_site2_not_site1(self):
        agent, _ = _make_agent(self.messages, auto_compact_threshold=1000)
        response = _mock_llm_response("Answer.", prompt_tokens=2000)

        with (
            patch("wichy.root_agent.root_agent.call") as mock_call,
            patch.object(agent, "_auto_compact_context") as mock_auto,
        ):
            mock_call.return_value = response
            result = agent.process("Hello")

        assert result == "Answer."
        assert mock_call.call_count == 1
        assert mock_auto.call_count == 1
        assert mock_auto.call_args_list[0].kwargs.get("in_flight_reply") is None

    def test_first_prompt_is_a_copy(self):
        agent, mock_context = _make_agent(list(self.messages))
        original_first = mock_context.context[0]
        mock_response = Mock()
        mock_response.message = Mock()
        mock_response.message.content = "Summary."

        with patch("wichy.root_agent.root_agent.call") as mock_call:
            mock_call.return_value = mock_response
            agent.compact_context()

        new_first = agent.context.context[0]
        assert new_first is not original_first
        original_first["content"] = "mutated"
        assert new_first["content"] == "You are a helpful assistant."

    def test_snapshot_single_source(self):
        agent, mock_context = _make_agent(list(self.messages))
        original_raw = list(self.messages)
        captured = {}

        def reload_then_call(**kwargs):
            captured["context"] = kwargs["context"]
            return Mock(
                message=Mock(content="Summary."),
                usage={"completion_tokens": 10},
            )

        def side_effect(*args, **kwargs):
            mock_context.context = [
                {"role": "system", "content": "reloaded"},
                {"role": "user", "content": "reloaded second"},
            ]
            return reload_then_call(*args, **kwargs)

        with patch("wichy.root_agent.root_agent.call", side_effect=side_effect):
            agent.compact_context()

        scratch = captured["context"]
        assert scratch[0]["content"] == "You are a helpful assistant."
        assert scratch[1]["content"] == original_raw[1]["content"]


class _ListContext:
    """Minimal ContextHandler stand-in that records appended entries."""

    def __init__(self, entries):
        self.context = list(entries)
        self.session_id = "test-session"
        self.path = MagicMock()

    def __call__(self, tick: bool = False):
        return list(self.context)

    def __len__(self):
        return len(self.context)

    def append(self, entry):
        entry.setdefault("_tick", 0)
        self.context.append(entry)

    def add(self, role, content):
        self.append({"role": role, "content": content})

    def add_log(self, entry):
        pass

    def start_watching(self, interval=None):
        pass

    def stop_watching(self):
        pass

    def delete(self):
        pass

    def drop(self):
        pass

    def update_message(self, index, new_msg):
        self.context[index] = dict(new_msg)


def _mk_agent(entries, **kwargs):
    """Build a RootAgent over an in-memory list-backed context."""
    ctx = _ListContext(entries)
    agent = RootAgent(
        model_str="ollama/test",
        tools=[MockTool()],
        context=ctx,
        name="test-agent",
        agent_has_first_initiative=False,
        **kwargs,
    )
    return agent, ctx


def _summary_response(content, completion_tokens=10):
    response = Mock()
    response.message = Mock()
    response.message.content = content
    response.usage = {"completion_tokens": completion_tokens}
    return response


def _turn_response(content, prompt_tokens, completion_tokens=50):
    response = MagicMock()
    response.message = MagicMock()
    response.message.content = content
    response.message.role = "assistant"
    response.message.reasoning = None
    response.message.finish_reason = "stop"
    response.message.tool_calls = None
    response.usage = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
    }
    return response


class TestStage3KeepTail:
    """Verify the keep_tail strategy walker and context assembly."""

    def test_keep_tail_manual_order_system_tail_summary(self):
        entries = [{"role": "system", "content": "System prompt."}] + [
            {"role": "user", "content": f"msg {i}"} for i in range(1, 9)
        ]
        agent, ctx = _mk_agent(entries)
        agent.compaction_strategy = "keep_tail"
        agent.compaction_keep_tail_items = 3

        with patch("wichy.root_agent.root_agent.call") as mock_call:
            mock_call.return_value = _summary_response("Summary.", 10)
            agent.compact_context()

        built = agent.context.context
        assert built[0]["role"] == "system"
        assert [e["content"] for e in built[1:-1]] == ["msg 6", "msg 7", "msg 8"]
        assert built[-1].get(COMPACTION_SUMMARY_MARKER) is True
        assert len(built) == 1 + 3 + 1

    def test_keep_tail_reappend_order_excludes_reply_from_tail(self):
        entries = [
            {"role": "system", "content": "System prompt."},
            {"role": "user", "content": "old user"},
            {"role": "assistant", "content": "old assistant"},
            {"role": "user", "content": "Hello"},
        ]
        agent, ctx = _mk_agent(entries, auto_compact_threshold=1000)
        agent.compaction_strategy = "keep_tail"
        agent.compaction_keep_tail_items = 10
        response = _turn_response("Answer.", prompt_tokens=2000, completion_tokens=100)

        summary_calls = []

        def call_side_effect(*args, **kwargs):
            if not summary_calls:
                summary_calls.append(True)
                return response
            return _summary_response("Summary of the session.", 100)

        with patch("wichy.root_agent.root_agent.call", side_effect=call_side_effect):
            agent._process_turn("Hello")

        built = agent.context.context
        assert built[0]["role"] == "system"
        assert built[-3].get(COMPACTION_SUMMARY_MARKER) is True
        assert built[-2]["role"] == "assistant"
        assert built[-2]["content"] == "Answer."
        assert built[-1]["role"] == "user"
        assert built[-1]["content"] == POST_COMPACTION_NUDGE_DEFAULT
        assert built[-2] is not built[-3]
        assert sum(1 for e in built if e.get("content") == "Answer.") == 1

    def test_keep_tail_excludes_in_flight_reply(self):
        raw = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
            {"role": "assistant", "content": "reply"},
        ]
        reply = {"role": "assistant", "content": "reply"}
        tail = select_keep_tail_tail(raw, 10, reply)
        assert [e["content"] for e in tail] == ["u1", "a1"]

    def test_keep_tail_skips_marker_entries(self):
        raw = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "u1"},
            {"role": "user", "content": "summary", COMPACTION_SUMMARY_MARKER: True},
            {"role": "assistant", "content": "a1"},
        ]
        tail = select_keep_tail_tail(raw, 10, None)
        assert all(not e.get(COMPACTION_SUMMARY_MARKER) for e in tail)
        assert [e["content"] for e in tail] == ["u1", "a1"]

    def test_keep_tail_tool_pair_repair(self):
        raw = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "a"}]},
            {"role": "tool", "content": "result a", "tool_call_id": "a"},
        ]
        tail = select_keep_tail_tail(raw, 1, None)
        assert len(tail) == 2
        assert tail[0]["role"] == "assistant"
        assert tail[1]["tool_call_id"] == "a"

    def test_keep_tail_parallel_tool_batch_repair(self):
        raw = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "u1"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "a"}, {"id": "b"}],
            },
            {"role": "tool", "content": "result a", "tool_call_id": "a"},
            {"role": "tool", "content": "result b", "tool_call_id": "b"},
        ]
        tail = select_keep_tail_tail(raw, 2, None)
        assert len(tail) == 3
        assert tail[0]["role"] == "assistant"
        assert {e["tool_call_id"] for e in tail[1:]} == {"a", "b"}

    def test_keep_tail_batch_repair_reaches_fixpoint(self):
        raw = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "u1"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "a"}, {"id": "b"}],
            },
            {"role": "tool", "content": "result a", "tool_call_id": "a"},
            {"role": "tool", "content": "result b", "tool_call_id": "b"},
            {"role": "user", "content": "u2"},
            {"role": "assistant", "content": "a2"},
        ]
        tail = select_keep_tail_tail(raw, 3, None)
        # Repairing the kept result b appends parent a1; a1's own tool_calls
        # must then pull in result a in a subsequent pass.
        assert any(e.get("tool_calls") for e in tail)
        assert {e["tool_call_id"] for e in tail if e.get("tool_call_id")} == {
            "a",
            "b",
        }
        kept_call_ids = {
            tc.get("id") for e in tail for tc in (e.get("tool_calls") or [])
        }
        kept_result_ids = {e["tool_call_id"] for e in tail if e.get("tool_call_id")}
        assert kept_call_ids == kept_result_ids

    def test_keep_tail_orphan_tool_result_dropped(self):
        raw = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "u1"},
            {"role": "tool", "content": "orphan", "tool_call_id": "zzz"},
        ]
        tail = select_keep_tail_tail(raw, 10, None)
        assert [e["content"] for e in tail] == ["u1"]
        assert all(e.get("tool_call_id") != "zzz" for e in tail)

    def test_keep_tail_empty_candidate_set_returns_empty(self):
        raw = [{"role": "system", "content": "s"}]
        assert select_keep_tail_tail(raw, 10, None) == []
        raw2 = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "m", COMPACTION_SUMMARY_MARKER: True},
        ]
        assert select_keep_tail_tail(raw2, 10, None) == []

    def test_keep_tail_count_boundary_and_exclusion_shrink(self):
        raw = [{"role": "system", "content": "s"}] + [
            {"role": "user", "content": f"m{i}"} for i in range(1, 8)
        ]
        tail = select_keep_tail_tail(raw, 3, None)
        assert len(tail) == 3
        assert [e["content"] for e in tail] == ["m5", "m6", "m7"]

        raw2 = [{"role": "system", "content": "s"}]
        raw2 += [{"role": "user", "content": f"m{i}"} for i in range(1, 6)]
        raw2[5] = {"role": "user", "content": "m5", COMPACTION_SUMMARY_MARKER: True}
        raw2[4] = {"role": "user", "content": "m4", COMPACTION_SUMMARY_MARKER: True}
        tail2 = select_keep_tail_tail(raw2, 3, None)
        assert [e["content"] for e in tail2] == ["m1", "m2", "m3"]

    def test_keep_tail_copy_is_value_copy_and_drops_tick(self):
        raw = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "u1", "_tick": 5},
            {"role": "assistant", "content": "a1", "_tick": 7},
        ]
        tail = select_keep_tail_tail(raw, 10, None)
        assert tail[0] is not raw[1]
        assert tail[1] is not raw[2]
        assert all("_tick" not in e for e in tail)

    def test_keep_tail_reseed_formula(self):
        system = "S" * 40
        entries = [
            {"role": "system", "content": system},
            {"role": "user", "content": "U" * 10},
            {"role": "assistant", "content": "A" * 20},
        ]
        agent, ctx = _mk_agent(entries)
        agent.compaction_strategy = "keep_tail"
        agent.compaction_keep_tail_items = 10

        with patch("wichy.root_agent.root_agent.call") as mock_call:
            mock_call.return_value = _summary_response("Summary.", 100)
            agent.compact_context()

        expected = 100 + (len(system) + len("U" * 10) + len("A" * 20)) // 4
        assert agent.current_prompt_tokens == expected

    def test_keep_tail_reseed_survives_none_content(self):
        entries = [
            {"role": "system", "content": "S" * 40},
            {"role": "user", "content": None},
            {"role": "assistant", "content": "A" * 20},
        ]
        agent, ctx = _mk_agent(entries)
        agent.compaction_strategy = "keep_tail"
        agent.compaction_keep_tail_items = 10

        with patch("wichy.root_agent.root_agent.call") as mock_call:
            mock_call.return_value = _summary_response("Summary.", 100)
            agent.compact_context()

        expected = 100 + (40 + 20) // 4
        assert agent.current_prompt_tokens == expected

    def test_keep_tail_manual_prints_summary_and_stores_raw(self):
        entries = [
            {"role": "system", "content": "System prompt."},
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
        ]
        agent, ctx = _mk_agent(entries)
        agent.compaction_strategy = "keep_tail"

        with patch("wichy.root_agent.root_agent.call") as mock_call:
            mock_call.return_value = _summary_response("Summary.", 10)
            with patch("wichy.root_agent.root_agent.user_console") as mock_console:
                agent.compact_context()
            printed = "".join(
                call.args[0].markup for call in mock_console.print.call_args_list
            )
        assert "Summary of context" in printed
        assert "Summary." in printed

        summary_entry = agent.context.context[-1]
        assert not summary_entry["content"].startswith("---")
        assert summary_entry["content"] == "Summary."

    def test_summary_only_keeps_prefix_and_print(self):
        entries = [
            {"role": "system", "content": "System prompt."},
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
        ]
        agent, ctx = _mk_agent(entries)

        with patch("wichy.root_agent.root_agent.call") as mock_call:
            mock_call.return_value = _summary_response("Summary.", 10)
            agent.compact_context()

        summary_entry = agent.context.context[-1]
        assert summary_entry["content"].startswith(
            "\n\n---\n\n### Summary of context\n\n"
        )

    def test_in_flight_exclusion_by_value_not_identity(self):
        reply = {"role": "assistant", "content": "reply", "reasoning": "why"}
        raw = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "u1"},
            copy.deepcopy(reply),
        ]
        assert raw[2] is not reply
        tail = select_keep_tail_tail(raw, 10, reply)
        assert [e["content"] for e in tail] == ["u1"]


class TestStage5EventsHooksRetarget:
    """Verify Stage 5 event payloads, hook payloads, and retargeting."""

    _ENTRIES = [
        {"role": "system", "content": "System prompt."},
        {"role": "user", "content": "u1"},
        {"role": "user", "content": "u2"},
        {"role": "user", "content": "u3"},
    ]

    def _compact_payloads(
        self, strategy: str, keep_tail_items: int = 2
    ) -> list[dict[str, Any]]:
        agent, _ = _mk_agent([dict(e) for e in self._ENTRIES])
        agent.compaction_strategy = strategy
        agent.compaction_keep_tail_items = keep_tail_items
        with (
            patch("wichy.root_agent.root_agent.call") as mock_call,
            patch.object(agent, "_emit_event") as mock_emit,
        ):
            mock_call.return_value = _summary_response("Summary.", 10)
            agent.compact_context()
        return [
            call.args[1]
            for call in mock_emit.call_args_list
            if call.args[0] == "context_compacted"
        ]

    def test_compact_event_includes_strategy_and_kept_count(self) -> None:
        keep_tail_payloads = self._compact_payloads("keep_tail", keep_tail_items=2)
        assert len(keep_tail_payloads) == 1
        assert keep_tail_payloads[0]["strategy"] == "keep_tail"
        assert keep_tail_payloads[0]["kept_count"] == 2

        summary_payloads = self._compact_payloads("summary_only")
        assert len(summary_payloads) == 1
        assert summary_payloads[0]["strategy"] == "summary_only"
        assert summary_payloads[0]["kept_count"] == 0

    def test_compact_post_hook_includes_strategy(self) -> None:
        agent, _ = _mk_agent([dict(e) for e in self._ENTRIES])
        agent.compaction_strategy = "keep_tail"
        agent.compaction_keep_tail_items = 2
        with (
            patch("wichy.root_agent.root_agent.call") as mock_call,
            patch.object(agent, "_emit_event"),
            patch(
                "wichy.root_agent.root_agent.HookExecutor.run_context_hooks"
            ) as mock_hooks,
        ):
            mock_call.return_value = _summary_response("Summary.", 10)
            agent.compact_context()

        post_calls = [
            call
            for call in mock_hooks.call_args_list
            if call.args[0] == HookType.CONTEXT_COMPACT_POST
        ]
        assert len(post_calls) == 1
        assert post_calls[0].kwargs["extra_event_data"] == {"strategy": "keep_tail"}

    def _run_modified_output(
        self, entries: list[dict[str, Any]], modified: str = "EDITED"
    ) -> tuple[RootAgent, Any, str | None]:
        agent, ctx = _mk_agent(list(entries))

        def hooks_side_effect(
            hook_type: HookType, **kwargs: Any
        ) -> HookExecutionResult:
            if hook_type == HookType.PRE_RESPONSE_TO_USER:
                return HookExecutionResult(modified_output=modified)
            return HookExecutionResult()

        with (
            patch(
                "wichy.root_agent.root_agent.call",
                return_value=_turn_response("Answer.", prompt_tokens=10),
            ),
            patch(
                "wichy.root_agent.root_agent.HookExecutor.run_context_hooks",
                side_effect=hooks_side_effect,
            ),
            patch.object(ctx, "append"),
        ):
            result = agent._process_turn("Hello")
        return agent, ctx, result

    def test_pre_response_retargets_last_assistant(self) -> None:
        entries = [
            {"role": "system", "content": "System prompt."},
            {"role": "user", "content": "summary"},
            {"role": "assistant", "content": "reply"},
        ]
        agent, ctx, result = self._run_modified_output(entries)

        assert result == "EDITED"
        assert ctx.context[0]["content"] == "System prompt."
        assert ctx.context[1]["content"] == "summary"
        assert ctx.context[2]["role"] == "assistant"
        assert ctx.context[2]["content"] == "EDITED"

    def test_pre_response_retargets_after_steer(self) -> None:
        entries = [
            {"role": "system", "content": "System prompt."},
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "reply"},
            {"role": "user", "content": "steer"},
        ]
        agent, ctx = _mk_agent(list(entries))

        def hooks_side_effect(
            hook_type: HookType, **kwargs: Any
        ) -> HookExecutionResult:
            if hook_type == HookType.PRE_RESPONSE_TO_USER:
                return HookExecutionResult(modified_output="EDITED")
            return HookExecutionResult()

        with (
            patch(
                "wichy.root_agent.root_agent.call",
                return_value=_turn_response("Answer.", prompt_tokens=10),
            ),
            patch(
                "wichy.root_agent.root_agent.HookExecutor.run_context_hooks",
                side_effect=hooks_side_effect,
            ),
        ):
            result = agent._process_turn("Hello")

        assert result == "EDITED"
        assert [entry["content"] for entry in ctx.context[:4]] == [
            "System prompt.",
            "hello",
            "reply",
            "steer",
        ]
        assistant_indices = [
            index
            for index, entry in enumerate(ctx.context)
            if entry["role"] == "assistant"
        ]
        edited_index = next(
            index
            for index, entry in enumerate(ctx.context)
            if entry["role"] == "assistant" and entry["content"] == "EDITED"
        )
        assert edited_index == assistant_indices[-1]
        assert edited_index > 3
        assert ctx.context[3]["role"] == "user"
        assert ctx.context[3]["content"] == "steer"

    def test_pre_response_noop_when_no_assistant_entry(self) -> None:
        entries = [
            {"role": "system", "content": "System prompt."},
            {"role": "user", "content": "hello"},
        ]
        agent, ctx = _mk_agent(list(entries))

        def hooks_side_effect(
            hook_type: HookType, **kwargs: Any
        ) -> HookExecutionResult:
            if hook_type == HookType.PRE_RESPONSE_TO_USER:
                return HookExecutionResult(modified_output="EDITED")
            return HookExecutionResult()

        with (
            patch(
                "wichy.root_agent.root_agent.call",
                return_value=_turn_response("Answer.", prompt_tokens=10),
            ),
            patch(
                "wichy.root_agent.root_agent.HookExecutor.run_context_hooks",
                side_effect=hooks_side_effect,
            ),
            patch.object(ctx, "append"),
            patch.object(ctx, "update_message") as mock_update,
            patch("wichy.root_agent.root_agent.console.log") as mock_log,
        ):
            result = agent._process_turn("Hello")

        assert result == "EDITED"
        mock_update.assert_not_called()
        assert [e["content"] for e in ctx.context] == ["System prompt.", "hello"]
        assert any(
            "no assistant entry to update" in str(call.args[0])
            for call in mock_log.call_args_list
        )


class TestScratchCleanup:
    """Verify the temporary summary context is always deleted."""

    def test_scratch_deleted_on_summary_failure(self) -> None:
        entries = [
            {"role": "system", "content": "System prompt."},
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
        ]
        agent, _ = _mk_agent(entries)

        scratch = MagicMock()
        scratch.context = []
        n_ctx = MagicMock()
        n_ctx.context = []

        # Scratch context is created first, then the post-compact context.
        with (
            patch("wichy.root_agent.root_agent.call", side_effect=RuntimeError("boom")),
            patch(
                "wichy.root_agent.root_agent.new_context",
                side_effect=[scratch, n_ctx],
            ) as mock_new_context,
        ):
            with pytest.raises(RuntimeError):
                agent.compact_context()

        assert mock_new_context.call_count == 1
        scratch.delete.assert_called_once_with()
        n_ctx.delete.assert_not_called()
