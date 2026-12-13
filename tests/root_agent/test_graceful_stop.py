"""Stage 1 graceful root-loop stop tests.

Use a real ContextHandler (with watching disabled), real BaseTool subclasses
for the gated batches, tmp event/context dirs, and deterministic
``threading.Event`` gates with bounded joins. No ``time.sleep`` loops.
"""

import threading

import pytest

from wichy.config import settings
from wichy.constants import ROLE_ASSISTANT, ROLE_TOOL, ROLE_USER
from wichy.context.handler import new_context
from wichy.event_log import close_all
from wichy.llm_backend import Message, called_tool, function
from wichy.root_agent.root_agent import (
    RootAgent,
    _COMPACTION_WARNING_MESSAGE,
    _TurnStopState,
)
from wichy.tools.base import BaseTool, ParametersModel

from tests.root_agent._fakes import fake_invoker_factory, make_response


class _Params(ParametersModel):
    pass


class _GatedTool(BaseTool):
    """A tool that blocks until released, recording that it ran."""

    name: str = "gated_tool"
    description: str = "gated tool"
    parameters_model = _Params

    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()

    def execute(self, **kwargs) -> str:
        self.started.set()
        self.release.wait(timeout=10)
        self.finished.set()
        return "real-result"


class _PlainTool(BaseTool):
    name: str = "plain_tool"
    description: str = "plain tool"
    parameters_model = _Params
    calls: int = 0

    def execute(self, **kwargs) -> str:
        type(self).calls += 1
        return "plain-result"


def _tool_call(cid="call_1", name="gated_tool"):
    return called_tool(
        id=cid,
        type="function",
        function=function(name=name, arguments="{}"),
    )


def _tool_response(calls, content="I will use a tool."):
    return type(
        "Resp",
        (object,),
        {
            "message": Message(
                role=ROLE_ASSISTANT,
                content=content,
                finish_reason="tool_calls",
                tool_calls=calls,
            ),
            "usage": None,
        },
    )()


_OPEN_CONTEXTS = []


@pytest.fixture
def env(monkeypatch, tmp_path):
    contexts = tmp_path / "contexts"
    events = tmp_path / "events"
    contexts.mkdir()
    events.mkdir()
    monkeypatch.setattr(settings, "contexts_dir", contexts)
    monkeypatch.setattr(
        "wichy.event_log.paths.settings",
        type("EventSettings", (), {"events_dir": events})(),
    )
    yield tmp_path
    for ctx in _OPEN_CONTEXTS:
        try:
            ctx.stop_watching()
        except Exception:
            pass
    _OPEN_CONTEXTS.clear()
    close_all()


def _real_context(args, kwargs):
    ctx = new_context(*args, **kwargs)
    ctx.start_watching = lambda *a, **k: None
    return ctx


def _make_agent(monkeypatch, tools, **kwargs):
    monkeypatch.setattr(
        "wichy.root_agent.root_agent.new_context",
        lambda *a, **k: _real_context(a, k),
    )
    ctx = new_context()
    _OPEN_CONTEXTS.append(ctx)
    agent = RootAgent(
        model_str="ollama/test",
        tools=tools,
        context=ctx,
        name="test-agent",
        print_info_lines=False,
        agent_has_first_initiative=False,
        **kwargs,
    )
    ctx.stop_watching()
    return agent, ctx


def _entries(ctx):
    return ctx.context


def _assistant_tool_entries(ctx):
    return [
        e for e in ctx.context if e.get("role") == ROLE_ASSISTANT and "tool_calls" in e
    ]


def _tool_entries(ctx):
    return [e for e in ctx.context if e.get("role") == ROLE_TOOL]


def _warning_entries(ctx):
    return [
        e
        for e in ctx.context
        if e.get("role") == ROLE_USER
        and e.get("content") == _COMPACTION_WARNING_MESSAGE
    ]


@pytest.fixture
def events(monkeypatch):
    recorded = []

    def fake_emit(self, event_type, payload):
        recorded.append((event_type, payload))

    monkeypatch.setattr(RootAgent, "_emit_event", fake_emit)
    return recorded


def _stop_after_batch(agent):
    orig = agent.handle_tools

    def wrapped(tools, message):
        r = orig(tools, message)
        agent.request_stop()
        return r

    return wrapped


def _fail_compaction(*args, **kwargs):
    raise RuntimeError("compaction disabled in test")


class TestBoundary1:
    def test_initial_tool_call_stop_no_tools(self, env, monkeypatch, events):
        tool = _GatedTool()
        agent, ctx = _make_agent(monkeypatch, [tool])
        resp = _tool_response([_tool_call()])
        calls = []
        agent._llm_invoker_factory = fake_invoker_factory([resp], calls)
        orig = agent._process_turn_inner

        def pre_set(line, turn_state=None, **kw):
            agent.request_stop()
            return orig(line, turn_state, **kw)

        with monkeypatch.context() as m:
            m.setattr(agent, "_process_turn_inner", pre_set)
            result = agent.process("Hello")

        assert result is None
        assert not tool.started.is_set()
        assert _assistant_tool_entries(ctx) == []
        assert _tool_entries(ctx) == []
        assert _warning_entries(ctx) == []
        assert agent._last_turn_was_stopped() is True
        stopped = [e for e in events if e[0] == "turn_stopped"]
        assert len(stopped) == 1 and stopped[0][1] == {"stopped": True}

    def test_subsequent_tool_call_stop(self, env, monkeypatch, events):
        tool = _PlainTool()
        _PlainTool.calls = 0
        agent, ctx = _make_agent(monkeypatch, [tool])
        first = _tool_response([_tool_call(name="plain_tool")])
        second = _tool_response([_tool_call(cid="call_2", name="plain_tool")])
        calls = []
        agent._llm_invoker_factory = fake_invoker_factory([first, second], calls)
        orig_handle = agent.handle_tools

        def handle_then_stop(tools, message):
            r = orig_handle(tools, message)
            agent.request_stop()
            return r

        agent.handle_tools = handle_then_stop

        result = agent.process("Hello")
        assert result is None
        assert _PlainTool.calls == 1  # only the first batch ran
        assert len(_assistant_tool_entries(ctx)) == 1
        assert len(_tool_entries(ctx)) == 1
        assert len(calls) == 1


class TestBatchCompletion:
    def test_sequential_batch_finishes_and_stops(self, env, monkeypatch, events):
        monkeypatch.setattr(settings, "parallel_exec", False)
        tool = _GatedTool()
        agent, ctx = _make_agent(monkeypatch, [tool])
        resp = _tool_response([_tool_call("c1"), _tool_call("c2")])
        calls = []
        agent._llm_invoker_factory = fake_invoker_factory([resp], calls)
        agent.handle_tools = _stop_after_batch(agent)

        holder = {}
        t = threading.Thread(target=lambda: holder.setdefault("r", agent.process("Hi")))
        t.start()
        assert tool.started.wait(timeout=5)
        agent.request_stop()
        tool.release.set()
        t.join(timeout=10)
        assert not t.is_alive()
        assert holder["r"] is None
        assert len(_tool_entries(ctx)) == 2
        assert all(e["content"] == "real-result" for e in _tool_entries(ctx))
        assert len(calls) == 1

    def test_parallel_batch_finishes_and_stops(self, env, monkeypatch, events):
        monkeypatch.setattr(settings, "parallel_exec", True)
        tool = _GatedTool()
        agent, ctx = _make_agent(monkeypatch, [tool])
        resp = _tool_response([_tool_call("c1"), _tool_call("c2")])
        calls = []
        agent._llm_invoker_factory = fake_invoker_factory([resp], calls)
        agent.handle_tools = _stop_after_batch(agent)

        holder = {}
        t = threading.Thread(target=lambda: holder.setdefault("r", agent.process("Hi")))
        t.start()
        assert tool.started.wait(timeout=5)
        agent.request_stop()
        tool.release.set()
        t.join(timeout=10)
        assert not t.is_alive()
        assert holder["r"] is None
        assert len(_tool_entries(ctx)) == 2
        assert len(calls) == 1


class TestFinalAnswerUnaffected:
    def test_final_no_tool_answer_with_pending_request(self, env, monkeypatch, events):
        agent, ctx = _make_agent(monkeypatch, [])
        calls = []
        agent._llm_invoker_factory = fake_invoker_factory(
            [make_response("the answer")], calls
        )
        orig = agent._process_turn_inner

        def pre_set(line, turn_state=None, **kw):
            agent.request_stop()
            return orig(line, turn_state, **kw)

        with monkeypatch.context() as m:
            m.setattr(agent, "_process_turn_inner", pre_set)
            result = agent.process("Hello")

        assert result == "the answer"
        assert agent._last_turn_was_stopped() is False
        assert not [e for e in events if e[0] == "turn_stopped"]


class TestIdleResetCleanup:
    def test_idle_and_repeated_requests_noop(self, env, monkeypatch):
        agent, ctx = _make_agent(monkeypatch, [])
        agent.request_stop()
        agent.request_stop()
        agent._llm_invoker_factory = fake_invoker_factory([make_response("ok")])
        assert agent.process("Hello") == "ok"
        assert agent._last_turn_was_stopped() is False

    def test_next_turn_resets_completed_state(self, env, monkeypatch, events):
        agent, ctx = _make_agent(monkeypatch, [])
        # Force a stopped turn.
        agent._llm_invoker_factory = fake_invoker_factory(
            [_tool_response([_tool_call()])]
        )
        orig = agent._process_turn_inner

        def pre_set(line, turn_state=None, **kw):
            agent.request_stop()
            return orig(line, turn_state, **kw)

        with monkeypatch.context() as m:
            m.setattr(agent, "_process_turn_inner", pre_set)
            agent.process("Hello")
        assert agent._last_turn_was_stopped() is True

        agent._llm_invoker_factory = fake_invoker_factory([make_response("fresh")])
        assert agent.process("Again") == "fresh"
        assert agent._last_turn_was_stopped() is False

    def test_failure_cleanup_removes_current(self, env, monkeypatch):
        agent, ctx = _make_agent(monkeypatch, [])
        agent._llm_invoker_factory = fake_invoker_factory([Exception("boom")])
        with pytest.raises(Exception):
            agent.process("Hello")
        assert agent._turn_stop_current is None

    def test_late_identity_cleanup_preserves_newer_state(self, env, monkeypatch):
        agent, ctx = _make_agent(monkeypatch, [])
        newer = _TurnStopState()
        completed = _TurnStopState()

        def swap_in_newer(line, turn_state=None, **kw):
            # Another turn's state is installed before this turn's finally
            # runs; the identity check must preserve both slots.
            agent._turn_stop_current = newer
            agent._turn_stop_completed = completed
            return "done"

        agent._process_turn_inner = swap_in_newer
        assert agent.process("Hello") == "done"
        assert agent._turn_stop_current is newer
        assert agent._turn_stop_completed is completed


class TestStrayToolCalls:
    def test_finish_stop_with_stray_tool_calls_not_stopped(
        self, env, monkeypatch, events
    ):
        agent, ctx = _make_agent(monkeypatch, [])
        resp = type(
            "Resp",
            (object,),
            {
                "message": Message(
                    role=ROLE_ASSISTANT,
                    content="final",
                    finish_reason="stop",
                    tool_calls=[_tool_call()],
                ),
                "usage": None,
            },
        )()
        agent._llm_invoker_factory = fake_invoker_factory([resp])
        orig = agent._process_turn_inner

        def pre_set(line, turn_state=None, **kw):
            agent.request_stop()
            return orig(line, turn_state, **kw)

        with monkeypatch.context() as m:
            m.setattr(agent, "_process_turn_inner", pre_set)
            result = agent.process("Hello")
        assert result == "final"
        assert not [e for e in events if e[0] == "turn_stopped"]


class TestWarningOrdering:
    def test_warning_follows_results_and_survives_stop(self, env, monkeypatch, events):
        tool = _PlainTool()
        _PlainTool.calls = 0
        agent, ctx = _make_agent(monkeypatch, [tool], auto_compact_threshold=1)
        agent.current_prompt_tokens = 1
        resp = _tool_response([_tool_call(name="plain_tool")])
        calls = []
        agent._llm_invoker_factory = fake_invoker_factory([resp], calls)
        agent.handle_tools = _stop_after_batch(agent)
        result = agent.process("Hello")
        assert result is None
        assert _assistant_tool_entries(ctx)
        assert _tool_entries(ctx)
        # warning is final entry
        assert ctx.context[-1]["content"] == _COMPACTION_WARNING_MESSAGE
        assert len(_warning_entries(ctx)) == 1
        assert len(calls) == 1

    def test_two_tool_rounds_one_warning(self, env, monkeypatch, events):
        tool = _PlainTool()
        _PlainTool.calls = 0
        agent, ctx = _make_agent(monkeypatch, [tool], auto_compact_threshold=1)
        agent.check_token_threshold = lambda: True
        first = _tool_response([_tool_call(name="plain_tool")])
        second = _tool_response([_tool_call("c2", name="plain_tool")])
        final = make_response("done")
        calls = []
        agent._llm_invoker_factory = fake_invoker_factory([first, second, final], calls)
        agent._auto_compact_context = _fail_compaction
        result = agent.process("Hello")
        assert result == "done"
        assert len(_warning_entries(ctx)) == 1
        assert len(_tool_entries(ctx)) == 2

    def test_two_deferred_turns_duplicate_warnings(self, env, monkeypatch, events):
        tool = _PlainTool()
        _PlainTool.calls = 0
        agent, ctx = _make_agent(monkeypatch, [tool], auto_compact_threshold=1)
        agent.check_token_threshold = lambda: True
        for _ in range(2):
            resp = _tool_response([_tool_call(name="plain_tool")])
            agent._llm_invoker_factory = fake_invoker_factory([resp])
            agent.handle_tools = _stop_after_batch(agent)
            agent.process("Hello")
        assert len(_warning_entries(ctx)) == 2


class TestCompactionStopTiming:
    def test_stop_during_immediate_compaction_not_honored(
        self, env, monkeypatch, events
    ):
        agent, ctx = _make_agent(monkeypatch, [], auto_compact_threshold=1)
        agent.current_prompt_tokens = 1
        calls = []
        agent._llm_invoker_factory = fake_invoker_factory(
            [make_response("the answer")], calls
        )
        compacted = []

        def compact_then_stop(in_flight_reply=None):
            compacted.append(in_flight_reply)
            agent.request_stop()

        agent._auto_compact_context = compact_then_stop

        result = agent.process("Hello")

        assert result == "the answer"
        assert len(compacted) == 1
        assert not [e for e in events if e[0] == "turn_stopped"]
        assert agent._last_turn_was_stopped() is False

        # The request retained from the completed turn cannot leak into the
        # next turn.
        agent.current_prompt_tokens = 0
        calls.clear()
        agent._llm_invoker_factory = fake_invoker_factory(
            [make_response("second answer")], calls
        )
        assert agent.process("Again") == "second answer"
        assert len(calls) == 1
        assert not [e for e in events if e[0] == "turn_stopped"]
        assert agent._last_turn_was_stopped() is False

    def test_stop_during_deferred_end_of_turn_compaction_not_honored(
        self, env, monkeypatch, events
    ):
        tool = _PlainTool()
        _PlainTool.calls = 0
        agent, ctx = _make_agent(monkeypatch, [tool], auto_compact_threshold=1)
        agent.check_token_threshold = lambda: True
        first = _tool_response([_tool_call(name="plain_tool")])
        final = make_response("the final answer")
        calls = []
        agent._llm_invoker_factory = fake_invoker_factory([first, final], calls)
        captured = []

        def capture_then_stop(in_flight_reply=None):
            captured.append(in_flight_reply)
            agent.request_stop()

        agent._auto_compact_context = capture_then_stop

        result = agent.process("Hello")

        assert result == "the final answer"
        assert len(calls) == 2
        assert _PlainTool.calls == 1
        assistant_tools = _assistant_tool_entries(ctx)
        tool_entries = _tool_entries(ctx)
        assert len(assistant_tools) == 1
        assert len(tool_entries) == 1
        assert assistant_tools[0].get("tool_calls")
        assert tool_entries[0]["content"] == "plain-result"
        assert len(captured) == 1
        assert captured[0]["role"] == ROLE_ASSISTANT
        assert captured[0]["content"] == "the final answer"
        assert not [e for e in events if e[0] == "turn_stopped"]
        assert agent._last_turn_was_stopped() is False


class TestNoticeEventFailures:
    def test_notice_failure_isolated(self, env, monkeypatch, events):
        tool = _PlainTool()
        _PlainTool.calls = 0
        agent, ctx = _make_agent(monkeypatch, [tool])
        resp = _tool_response([_tool_call(name="plain_tool")])
        agent._llm_invoker_factory = fake_invoker_factory([resp])

        def stop_after_start(agent_obj):
            agent_obj.request_stop()

        agent._llm_invoker_factory = fake_invoker_factory(
            lambda agent_obj: (stop_after_start(agent_obj), resp)[1]
        )
        real_print = __import__(
            "wichy.root_agent.root_agent", fromlist=["user_console"]
        ).user_console.print

        def fail_notice(text):
            if "Stopped." in str(text):
                raise RuntimeError("console")
            return real_print(text)

        monkeypatch.setattr(
            "wichy.root_agent.root_agent.user_console.print", fail_notice
        )
        assert agent.process("Hello") is None
        assert [e for e in events if e[0] == "turn_stopped"]

    def test_event_failure_isolated(self, env, monkeypatch):
        tool = _PlainTool()
        _PlainTool.calls = 0
        agent, ctx = _make_agent(monkeypatch, [tool])
        resp = _tool_response([_tool_call(name="plain_tool")])
        agent._llm_invoker_factory = fake_invoker_factory([resp])
        agent.handle_tools = _stop_after_batch(agent)

        def boom(self, event_type, payload):
            if event_type == "turn_stopped":
                raise RuntimeError("event")

        monkeypatch.setattr(RootAgent, "_emit_event", boom)
        assert agent.process("Hello") is None


class TestBoundaryHelper:
    def test_two_calls_one_notice_event(self, env, monkeypatch, events):
        agent, ctx = _make_agent(monkeypatch, [])
        state = _TurnStopState()
        state.requested.set()
        assert agent._observe_stop(state, False) is True
        assert agent._observe_stop(state, False) is True
        stopped = [e for e in events if e[0] == "turn_stopped"]
        assert len(stopped) == 1


class TestNudgeDisabled:
    def test_nudge_with_outer_request_no_stop(self, env, monkeypatch, events):
        agent, ctx = _make_agent(monkeypatch, [])
        outer = _TurnStopState()
        outer.requested.set()
        agent._turn_stop_current = outer
        # Nudge internal stops are disabled even though outer requested is set.
        assert agent._observe_stop(outer, True) is False

    def test_nudge_warning_same_timing(self, env, monkeypatch, events):
        tool = _PlainTool()
        _PlainTool.calls = 0
        agent, ctx = _make_agent(monkeypatch, [tool], auto_compact_threshold=1)
        resp = _tool_response([_tool_call(name="plain_tool")])
        seen = []
        count = [0]

        def behavior(agent_obj):
            count[0] += 1
            if count[0] == 1:
                return resp
            seen.append(list(ctx.context))
            raise RuntimeError("stop probe")

        agent._llm_invoker_factory = fake_invoker_factory(behavior)
        outer = _TurnStopState()
        outer.requested.set()
        agent._turn_stop_current = outer
        agent.current_prompt_tokens = 1
        with pytest.raises(RuntimeError):
            agent._process_turn_inner("nudge", outer, nudge_turn=True)
        # Warning is the final entry seen by the next LLM call, and the
        # outer request did not stop the nudge turn.
        assert seen[0][-1]["content"] == _COMPACTION_WARNING_MESSAGE
        assert len(_warning_entries(ctx)) == 1
        assert _tool_entries(ctx)
        assert not [e for e in events if e[0] == "turn_stopped"]


class TestObserversAndEvents:
    def test_no_failure_events_and_turn_end_runs(self, env, monkeypatch, events):
        tool = _PlainTool()
        _PlainTool.calls = 0
        agent, ctx = _make_agent(monkeypatch, [tool])
        resp = _tool_response([_tool_call(name="plain_tool")])
        agent._llm_invoker_factory = fake_invoker_factory([resp])
        agent.handle_tools = _stop_after_batch(agent)
        ended = []
        orig_scope = agent.turn_scope

        class Scope:
            def __enter__(self_inner):
                self_inner.scope = orig_scope()
                return self_inner.scope.__enter__()

            def __exit__(self_inner, *exc):
                ended.append(True)
                return self_inner.scope.__exit__(*exc)

        monkeypatch.setattr(agent, "turn_scope", lambda: Scope())
        assert agent.process("Hello") is None
        assert ended == [True]
        types = [e[0] for e in events]
        assert "turn_failed" not in types
        assert "root_agent_response_ready" not in types


class TestHookRequestedStop:
    @pytest.fixture(autouse=True)
    def isolate_hooks(self):
        from wichy.hooks.registry import clear_hooks

        clear_hooks()
        yield
        clear_hooks()

    @pytest.mark.parametrize("parallel", [False, True])
    @pytest.mark.parametrize("post", [False, True])
    def test_tool_hooks_request_stop(self, env, monkeypatch, parallel, post):
        from wichy.hooks.decorators import post_tool, pre_tool
        from wichy.hooks.result import HookResult

        monkeypatch.setattr(settings, "parallel_exec", parallel)
        tool = _PlainTool()
        _PlainTool.calls = 0
        agent, ctx = _make_agent(monkeypatch, [tool])
        agent._llm_invoker_factory = fake_invoker_factory(
            [_tool_response([_tool_call(name="plain_tool")])]
        )
        decorator = post_tool if post else pre_tool

        @decorator("plain_tool")
        def stop_hook(hook_ctx):
            hook_ctx.request_stop()
            return HookResult.approve()

        assert agent.process("Hello") is None
        assert _PlainTool.calls == 1
        assert len(_tool_entries(ctx)) == 1
        assert agent._last_turn_was_stopped()

    def test_pre_user_hook_requests_stop(self, env, monkeypatch):
        from wichy.hooks.decorators import pre_user_message
        from wichy.hooks.result import HookResult

        tool = _PlainTool()
        _PlainTool.calls = 0
        agent, ctx = _make_agent(monkeypatch, [tool])
        agent._llm_invoker_factory = fake_invoker_factory(
            [_tool_response([_tool_call(name="plain_tool")])]
        )

        @pre_user_message
        def stop_hook(hook_ctx):
            hook_ctx.request_stop()
            return HookResult.approve()

        assert agent.process("Hello") is None
        assert _PlainTool.calls == 0
        assert _assistant_tool_entries(ctx) == []

    def test_hook_error_does_not_undo_request(self, env, monkeypatch):
        from wichy.hooks.decorators import pre_tool

        tool = _PlainTool()
        _PlainTool.calls = 0
        agent, ctx = _make_agent(monkeypatch, [tool])
        agent._llm_invoker_factory = fake_invoker_factory(
            [_tool_response([_tool_call(name="plain_tool")])]
        )

        @pre_tool("plain_tool")
        def stop_hook(hook_ctx):
            hook_ctx.request_stop()
            raise RuntimeError("hook failed")

        assert agent.process("Hello") is None
        assert _PlainTool.calls == 1

    def test_nudge_tool_hooks_are_noop(self, env, monkeypatch):
        from wichy.hooks.decorators import post_tool, pre_tool
        from wichy.hooks.result import HookResult

        tool = _PlainTool()
        _PlainTool.calls = 0
        agent, ctx = _make_agent(monkeypatch, [tool])
        outer = _TurnStopState()
        agent._turn_stop_current = outer
        agent._nudge_depth = 1
        seen = []

        @pre_tool("plain_tool")
        def pre(hook_ctx):
            seen.append(hook_ctx._request_stop)
            hook_ctx.request_stop()
            return HookResult.approve()

        @post_tool("plain_tool")
        def post(hook_ctx):
            seen.append(hook_ctx._request_stop)
            hook_ctx.request_stop()
            return HookResult.approve()

        agent.handle_tools(
            [tool], _tool_response([_tool_call(name="plain_tool")]).message
        )
        assert seen == [None, None]
        assert not outer.requested.is_set()

    def test_retained_callback_cannot_stop_later_turn(self, env, monkeypatch):
        from wichy.hooks.decorators import pre_user_message
        from wichy.hooks.result import HookResult
        from wichy.hooks.registry import clear_hooks

        agent, ctx = _make_agent(monkeypatch, [])
        captured = []

        @pre_user_message
        def capture(hook_ctx):
            captured.append(hook_ctx._request_stop)
            return HookResult.approve()

        agent._llm_invoker_factory = fake_invoker_factory([make_response("one")])
        assert agent.process("one") == "one"
        clear_hooks()
        observed = []

        @pre_user_message
        def use_old(hook_ctx):
            captured[0]()
            observed.append(agent._turn_stop_current.requested.is_set())
            return HookResult.approve()

        agent._llm_invoker_factory = fake_invoker_factory([make_response("two")])
        assert agent.process("two") == "two"
        assert observed == [False]
        assert not agent._last_turn_was_stopped()

    def test_stopped_turn_skips_error_and_response_hooks(self, env, monkeypatch):
        from unittest.mock import patch

        from wichy.hooks.types import HookType

        tool = _PlainTool()
        _PlainTool.calls = 0
        agent, ctx = _make_agent(monkeypatch, [tool])
        agent._llm_invoker_factory = fake_invoker_factory(
            [_tool_response([_tool_call(name="plain_tool")])]
        )
        agent.handle_tools = _stop_after_batch(agent)
        hook_types = []
        original = agent._on_turn_error

        def track_error(error):
            hook_types.append(HookType.ON_TURN_ERROR)
            return original(error)

        with (
            patch.object(agent, "_on_turn_error", side_effect=track_error),
            patch(
                "wichy.root_agent.root_agent.HookExecutor.run_context_hooks",
                side_effect=lambda hook_type, **kwargs: hook_types.append(hook_type),
            ),
        ):
            assert agent.process("Hello") is None
        assert HookType.ON_TURN_ERROR not in hook_types
        assert HookType.PRE_RESPONSE_TO_USER not in hook_types
        assert all("[TOOL_KILLED]" not in str(e.get("content")) for e in ctx.context)

    def test_code_mode_nested_tool_has_no_stop_callback(self, env, monkeypatch):
        from wichy.hooks.decorators import pre_tool
        from wichy.hooks.registry import clear_hooks

        clear_hooks()
        seen = []

        @pre_tool("plain_tool")
        def observe(hook_ctx):
            seen.append(hook_ctx._request_stop)

        assert _PlainTool().validate_and_execute() == "plain-result"
        assert seen == [None]
        clear_hooks()
