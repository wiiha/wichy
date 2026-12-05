from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable, Dict, Optional, Sequence

from wichy.helpers.console import console
from wichy.llm_backend import LLMBackendMultimodalNotSupported

if TYPE_CHECKING:
    from wichy.agent.core import AgentCore
    from wichy.llm_backend import LLMResponse


class LlmInvoker:
    def __init__(
        self,
        agent: AgentCore,
        tool_defs: Sequence[Dict[str, Any]],
        *,
        call_fn: Optional[Callable[..., LLMResponse]] = None,
    ) -> None:
        self._agent = agent
        self._tool_defs = tool_defs
        self._call_fn = call_fn

    def __call__(self) -> LLMResponse:
        # Resolve lazily so patches on wichy.root_agent.root_agent.call apply.
        from wichy.root_agent import root_agent as root_agent_mod

        agent = self._agent
        tool_defs = self._tool_defs
        call_fn = self._call_fn or root_agent_mod.call
        message_count = len(agent.context.context)
        agent._emit_event(
            "llm_call_started",
            {
                "model_str": agent.model_str,
                "message_count": message_count,
                "tool_count": len(tool_defs),
            },
        )
        try:
            response = call_fn(
                context=agent.context(tick=True),
                tool_defs=tool_defs,
                model_str=agent.model_str,
            )
        except LLMBackendMultimodalNotSupported as e:
            console.log(f"[yellow]Multimodal not supported: {e.message}[/yellow]")
            console.log("[yellow]Attempting to fix context...[/yellow]")
            if agent._fix_multimodal_context():
                console.log("[yellow]Fixed context, retrying...[/yellow]")
                # Bare retry: failure propagates without an llm_call_failed event.
                response = call_fn(
                    context=agent.context(tick=True),
                    tool_defs=tool_defs,
                    model_str=agent.model_str,
                )
            else:
                raise
        except Exception as e:
            agent._emit_llm_call_failed(e, len(agent.context.context), len(tool_defs))
            raise
        agent._update_token_counts(response.usage)
        agent._emit_event(
            "llm_call_completed",
            {
                "model_str": agent.model_str,
                "finish_reason": response.message.finish_reason,
                "has_tool_calls": bool(getattr(response.message, "tool_calls", None)),
                "has_reasoning": bool(getattr(response.message, "reasoning", None)),
                "usage": response.usage,
            },
        )
        return response
