"""Shared test fakes for root-agent invoker factories."""

from typing import Iterator

from wichy.constants import ROLE_ASSISTANT
from wichy.llm_backend import Message
from wichy.root_agent.llm_invoker import LlmInvoker


class _FakeInvoker:
    def __init__(self, behavior, calls, agent):
        self._behavior = behavior
        self.calls = calls
        self._agent = agent

    def __call__(self):
        self.calls.append({})
        nxt = self._behavior(self._agent)
        if isinstance(nxt, Exception):
            raise nxt
        if self._agent is not None and getattr(nxt, "usage", None):
            self._agent._update_token_counts(nxt.usage)
        return nxt


def fake_invoker_factory(responses, calls=None):
    """Build a turn-driving fake invoker factory.

    ``responses`` may be a callable(agent) -> response/Exception, an Exception,
    a single response, or a list/tuple/iterator of responses.
    """
    recorded = [] if calls is None else calls

    if callable(responses):

        def behavior(agent):
            return responses(agent)

    elif isinstance(responses, BaseException):

        def behavior(agent):
            return responses

    elif isinstance(responses, (list, tuple, Iterator)):
        shared = responses if isinstance(responses, Iterator) else iter(list(responses))

        def behavior(agent):
            return next(shared)

    else:

        def behavior(agent):
            return responses

    def factory(agent, _tool_defs=None):
        return _FakeInvoker(behavior, recorded, agent)

    return factory


def call_fn_factory(behavior):
    """Build a factory around the REAL LlmInvoker with a fake call_fn.

    The real invoker's error/event ritual must run -- a fully-faked invoker
    would skip llm_call_failed emission, which ritual tests exist to assert.
    """
    if isinstance(behavior, BaseException):
        seq = iter([behavior])
    elif isinstance(behavior, (list, tuple)):
        seq = iter(list(behavior))
    else:
        seq = iter([behavior])

    def call_fn(*args, **kwargs):
        nxt = next(seq)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    def factory(agent, tool_defs):
        return LlmInvoker(agent, tool_defs, call_fn=call_fn)

    return factory


def make_response(content="assistant reply", reasoning=None, usage=None):
    """Build a fake LLM response."""
    return type(
        "LLMResponse",
        (object,),
        {
            "message": Message(
                role=ROLE_ASSISTANT,
                content=content,
                reasoning=reasoning,
                finish_reason="stop",
            ),
            "usage": usage,
        },
    )()
