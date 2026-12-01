"""Notes-owned execution context for agent tool calls.

Hidden execution kwargs carry the *actual* conversation ``ContextHandler`` and
the agent id from ``AgentCore._tool_call`` into a notes-owned ``ContextVar``.
They are consumed by ``BaseTool._validate_and_execute_impl`` before kill
registration, hooks, or schema validation, and reset in its ``finally``; they
never appear in previews, kill records, public params, or hook payloads.

The context type is ``Any`` here on purpose: importing ``ContextHandler``
would create a cycle and imply the feature depends on the concrete class.
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Any, Dict, Optional

from wichy.tools.base import BaseTool

#: Hidden kwarg names. Underscore-prefixed like the kill-registry kwargs.
HIDDEN_CONTEXT_KWARG = "_execution_context"
HIDDEN_AGENT_ID_KWARG = "_execution_agent_id"

#: Every hidden kwarg this feature owns; BaseTool's hook pops all of them.
HIDDEN_EXECUTION_KWARGS = (HIDDEN_CONTEXT_KWARG, HIDDEN_AGENT_ID_KWARG)


@dataclass(frozen=True)
class ExecutionContext:
    """The actual conversation context and agent identity for one call."""

    context: Any
    agent_id: str


#: Per-call, per-thread/task context. None outside a tool execution.
_execution_context: ContextVar[Optional[ExecutionContext]] = ContextVar(
    "wichy_notes_execution_context", default=None
)


def execution_kwargs(context: Any, agent_id: str) -> Dict[str, Any]:
    """Return the hidden kwargs that carry execution state to a tool call.

    Args:
        context: The agent's actual conversation context object.
        agent_id: The agent's root/task identity.

    Returns:
        Mapping of hidden kwarg names to their values. No session id copy is
        made: consumers get the actual context object.
    """
    return {HIDDEN_CONTEXT_KWARG: context, HIDDEN_AGENT_ID_KWARG: agent_id}


def get_execution_context() -> Optional[ExecutionContext]:
    """Return the current tool call's execution context, if any."""
    return _execution_context.get()


def execution_hook(kwargs: Dict[str, Any]) -> Optional[Any]:
    """Consume hidden execution kwargs and establish the ContextVar.

    Registered as a generic BaseTool execution hook. Missing hidden kwargs
    (e.g. a direct ``validate_and_execute`` call) are a clean no-op.

    Args:
        kwargs: Mutable call kwargs; hidden keys are popped in place.

    Returns:
        A zero-argument reset adapter, or None when nothing was set.
    """
    if HIDDEN_CONTEXT_KWARG not in kwargs and HIDDEN_AGENT_ID_KWARG not in kwargs:
        return None
    context = kwargs.pop(HIDDEN_CONTEXT_KWARG, None)
    agent_id = kwargs.pop(HIDDEN_AGENT_ID_KWARG, None)
    token: Token[Optional[ExecutionContext]] = _execution_context.set(
        ExecutionContext(context=context, agent_id=str(agent_id or "root"))
    )

    def reset() -> None:
        _execution_context.reset(token)

    return reset


_registered = False


def register() -> None:
    """Register this feature's generic provider and hook with BaseTool.

    Idempotent: repeated imports or explicit calls register once.
    """
    global _registered
    if _registered:
        return
    BaseTool.register_execution_kwargs_provider(execution_kwargs)
    BaseTool.register_execution_hook(execution_hook)
    _registered = True


def unregister() -> None:
    """Remove this feature's provider/hook. Used for test isolation."""
    global _registered
    BaseTool.unregister_execution_kwargs_provider(execution_kwargs)
    BaseTool.unregister_execution_hook(execution_hook)
    _registered = False


register()
