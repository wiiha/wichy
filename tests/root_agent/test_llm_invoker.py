"""Exercise LlmInvoker's call ritual through its public callable interface."""

import pytest

from wichy.llm_backend import (
    LLMBackendMultimodalNotSupported,
    LLMResponse,
    Message,
    called_tool,
    function,
)
from wichy.root_agent.llm_invoker import LlmInvoker


class _FakeContext:
    """Duck-typed stand-in for ContextHandler where tick() grows the context."""

    def __init__(self, messages=None):
        self.context = list(messages or [])
        self.tick_count = 0

    def tick(self):
        self.tick_count += 1
        self.context.append({"role": "user", "content": f"tick-{self.tick_count}"})

    def __call__(self, tick=False):
        if tick:
            self.tick()
        return [dict(m) for m in self.context]

    def __len__(self):
        return len(self.context)


class _StubAgent:
    """Minimal agent carrying only the attributes LlmInvoker touches."""

    def __init__(self, model_str="model-x", messages=None):
        self.model_str = model_str
        self.context = _FakeContext(messages)
        self.events = []
        self.failed_events = []
        self.token_updates = []
        self.fix_result = True
        self.fix_calls = 0

    def _emit_event(self, event_type, payload):
        self.events.append((event_type, payload))

    def _emit_llm_call_failed(self, exc, message_count, tool_count):
        self.failed_events.append((exc, message_count, tool_count))

    def _fix_multimodal_context(self):
        self.fix_calls += 1
        return self.fix_result

    def _update_token_counts(self, usage):
        self.token_updates.append(usage)


def _response(finish_reason="stop", tool_calls=None, reasoning=None, usage=None):
    return LLMResponse(
        message=Message(
            role="assistant",
            content="reply",
            finish_reason=finish_reason,
            tool_calls=tool_calls,
            reasoning=reasoning,
        ),
        usage=usage,
    )


def _events_of(agent, event_type):
    return [payload for name, payload in agent.events if name == event_type]


def _event_names(agent):
    return [name for name, _ in agent.events]


def test_success_emits_started_then_completed_with_pre_tick_count():
    usage = {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}
    calls = []

    def call_fn(*, context, tool_defs, model_str):
        calls.append(
            {"context": context, "tool_defs": tool_defs, "model_str": model_str}
        )
        return _response(
            finish_reason="tool_calls",
            tool_calls=[
                called_tool(
                    id="1", type="function", function=function(name="t", arguments="{}")
                )
            ],
            reasoning="thinking",
            usage=usage,
        )

    agent = _StubAgent(messages=[{"role": "user", "content": "hi"}])
    response = LlmInvoker(agent, [{"name": "t"}], call_fn=call_fn)()

    assert _event_names(agent) == ["llm_call_started", "llm_call_completed"]
    started = _events_of(agent, "llm_call_started")[0]
    completed = _events_of(agent, "llm_call_completed")[0]
    assert started["message_count"] == 1
    assert len(agent.context.context) == 2
    assert completed["model_str"] == "model-x"
    assert completed["finish_reason"] == "tool_calls"
    assert completed["has_tool_calls"] is True
    assert completed["has_reasoning"] is True
    assert completed["usage"] == usage
    assert response.message.content == "reply"
    assert agent.token_updates == [usage]
    assert calls[0]["context"] == agent.context.context
    assert calls[0]["context"][-1]["content"] == "tick-1"


def test_generic_failure_emits_failed_then_reraises_same_exception():
    boom = RuntimeError("boom")

    def call_fn(**kwargs):
        raise boom

    agent = _StubAgent()
    tool_defs = [{"name": "a"}, {"name": "b"}]
    with pytest.raises(RuntimeError) as info:
        LlmInvoker(agent, tool_defs, call_fn=call_fn)()

    assert info.value is boom
    assert len(agent.failed_events) == 1
    exc, message_count, tool_count = agent.failed_events[0]
    assert exc is boom
    assert message_count == len(agent.context.context)
    assert tool_count == 2
    assert _events_of(agent, "llm_call_completed") == []
    assert agent.token_updates == []


def test_multimodal_fixed_retry_succeeds_without_failed_event():
    retry_usage = {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3}
    retry_response = _response(usage=retry_usage)
    calls = []

    def call_fn(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise LLMBackendMultimodalNotSupported()
        return retry_response

    agent = _StubAgent(messages=[{"role": "user", "content": "img"}])
    agent.fix_result = True
    result = LlmInvoker(agent, [], call_fn=call_fn)()

    assert result is retry_response
    assert len(calls) == 2
    assert agent.fix_calls == 1
    assert agent.failed_events == []
    assert _event_names(agent) == ["llm_call_started", "llm_call_completed"]
    assert len(_events_of(agent, "llm_call_started")) == 1
    assert agent.token_updates == [retry_usage]


def test_multimodal_fixed_retry_failing_propagates_without_failed_event():
    retry_error = RuntimeError("retry boom")
    calls = []

    def call_fn(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise LLMBackendMultimodalNotSupported()
        raise retry_error

    agent = _StubAgent()
    agent.fix_result = True
    with pytest.raises(RuntimeError) as info:
        LlmInvoker(agent, [], call_fn=call_fn)()

    assert info.value is retry_error
    assert agent.failed_events == []
    assert _events_of(agent, "llm_call_completed") == []
    assert len(calls) == 2


def test_multimodal_unfixable_reraises_original_without_retry():
    original = LLMBackendMultimodalNotSupported("nope")
    calls = []

    def call_fn(**kwargs):
        calls.append(kwargs)
        raise original

    agent = _StubAgent()
    agent.fix_result = False
    with pytest.raises(LLMBackendMultimodalNotSupported) as info:
        LlmInvoker(agent, [], call_fn=call_fn)()

    assert info.value is original
    assert agent.failed_events == []
    assert len(calls) == 1
    assert agent.fix_calls == 1


def test_model_str_read_at_call_time():
    seen = []

    def call_fn(**kwargs):
        seen.append(kwargs["model_str"])
        return _response()

    agent = _StubAgent(model_str="old-model")
    invoker = LlmInvoker(agent, [], call_fn=call_fn)
    agent.model_str = "new-model"
    invoker()

    assert seen == ["new-model"]
    assert _events_of(agent, "llm_call_started")[0]["model_str"] == "new-model"
    assert _events_of(agent, "llm_call_completed")[0]["model_str"] == "new-model"


def test_repeated_invocation_emits_pair_each_time_and_tracks_growth():
    calls = []

    def call_fn(**kwargs):
        calls.append(kwargs)
        return _response()

    agent = _StubAgent(messages=[{"role": "user", "content": "first"}])
    invoker = LlmInvoker(agent, [], call_fn=call_fn)

    invoker()
    agent.context.context.append({"role": "user", "content": "second"})
    expected_second_count = len(agent.context.context)
    invoker()

    assert len(calls) == 2
    assert _event_names(agent) == [
        "llm_call_started",
        "llm_call_completed",
        "llm_call_started",
        "llm_call_completed",
    ]
    starts = _events_of(agent, "llm_call_started")
    assert starts[0]["message_count"] == 1
    assert starts[1]["message_count"] == expected_second_count
    assert starts[1]["message_count"] > starts[0]["message_count"]


def test_explicit_call_fn_is_used():
    injected_response = _response(finish_reason="injected")

    def call_fn(**kwargs):
        return injected_response

    agent = _StubAgent()
    result = LlmInvoker(agent, [], call_fn=call_fn)()

    assert result is injected_response
    assert _events_of(agent, "llm_call_completed")[0]["finish_reason"] == "injected"


def test_started_payload_tool_count_matches_tool_defs():
    def call_fn(**kwargs):
        return _response()

    tool_defs = [{"name": "a"}, {"name": "b"}, {"name": "c"}]
    agent = _StubAgent()
    LlmInvoker(agent, tool_defs, call_fn=call_fn)()

    assert _events_of(agent, "llm_call_started")[0]["tool_count"] == 3
