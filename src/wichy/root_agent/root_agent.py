import threading
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from rich.markdown import Markdown

from wichy.agent.core import AgentCore
from wichy.console import user_console
from wichy.constants import ROLE_ASSISTANT, ROLE_USER
from wichy.context.handler import ContextHandler, new_context
from wichy.event_log import log_event
from wichy.event_log.schema import preview_content
from wichy.helpers.console import console
from wichy.helpers.string import strip_thinking_content
from wichy.hooks.context_access import set_active_context as hooks_set_active_context
from wichy.hooks.executor import HookExecutor
from wichy.hooks.types import HookType
from wichy.llm_backend import (
    Message,
    call,
    called_tool,
)
from wichy.root_agent.compaction import (
    COMPACTION_SUMMARY_MARKER,
    copy_entry,
    select_keep_tail_tail,
)
from wichy.root_agent.llm_invoker import LlmInvoker
from wichy.tools import get_tool_definitions
from wichy.tools.base import BaseTool

_DEFAULT_WATCH_INTERVAL = 2.0
_COMPACTION_WARNING_MESSAGE = (
    "The context is approaching its limit and compaction will occur "
    "after this turn. Wrap up your current work and do not start new "
    "long-running activities."
)

POST_COMPACTION_NUDGE_DEFAULT = (
    "A compaction just occurred. Perform post-compaction session startup: "
    "verify your working state and continue the task. Report back what "
    "you did, unless it is clear from the context what you are expected "
    "to do next -- in that case proceed directly with that work."
)


def _text_len(content: Any) -> int:
    if content is None:
        return 0
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        return sum(
            _text_len(p.get("text") if isinstance(p, dict) else p) for p in content
        )
    return len(str(content))


class ContextResetStrategies(str, Enum):
    NUKE = "nuke"
    SUMMARY = "summary"


@dataclass
class _TurnStopState:
    requested: threading.Event = field(default_factory=threading.Event)
    stopped: bool = False


class RootAgent(AgentCore):
    @property
    def provider_present(self) -> bool:
        return self._tool_policy.provider_present

    def _execution_scope(self, tools: List[BaseTool]) -> Any:
        from wichy.tools.execution import (
            child_scope,
            current_scope,
            require_same_tools,
        )

        scope = child_scope(
            current_scope(),
            tools,
            policy=self._tool_policy,
            model=self.model_str,
        )
        return require_same_tools(scope, self.tools)

    def __init__(
        self,
        model_str: str,
        tools: List[BaseTool],
        name: str = "NOT SET",
        display_name: Optional[str] = None,
        context=None,
        skills=None,
        agent_has_first_initiative: bool = True,
        auto_compact_threshold: Optional[int] = None,
        compaction_strategy: str = "summary_only",
        compaction_keep_tail_items: int = 10,
        post_compaction_message: str = POST_COMPACTION_NUDGE_DEFAULT,
        post_compaction_auto_process: bool = False,
        print_info_lines: bool = True,
        llm_invoker_factory: Optional[
            Callable[["AgentCore", Sequence[Dict[str, Any]]], "LlmInvoker"]
        ] = None,
    ):
        super().__init__()
        self._llm_invoker_factory = llm_invoker_factory
        self._turn_stop_lock = threading.Lock()
        self._turn_stop_current: Optional[_TurnStopState] = None
        self._turn_stop_completed: Optional[_TurnStopState] = None
        if context is not None:
            self.context = context
        else:
            self.context = new_context()
        self._compacted_this_turn: bool = False
        self._pending_compaction: bool = False
        self._nudge_due: bool = False
        self._nudge_depth: int = 0
        self._reply_index: int = -1
        self._reply_context: Optional[ContextHandler] = None
        self._name = name
        self._display_name = display_name
        self._model_str = model_str
        self.tools = tools
        from wichy.tools.codemode.access import capture_policy

        self._tool_policy = capture_policy(tools)
        self.skills = skills or {}
        console.log(
            {"model_str": self.model_str, "tools": ", ".join([t.name for t in tools])}
        )
        tool_str = ""
        for t in tools:
            tool_str += t.name + ", "
        tool_str = tool_str.removesuffix(", ")

        # Build info string
        info_lines = [
            f"### Root Agent Info\n - **template name:** {self._name}\n- **model string:** {self.model_str}\n- **tools:**\n{tool_str}"
        ]

        if self._display_name:
            info_lines.append(f"- **display name:** {self._display_name}")

        # Inactive skills are unreachable for the agent, so listing them here
        # would advertise capabilities it cannot use.
        active_skill_names = sorted(
            name for name, skill in self.skills.items() if not skill.inactive
        )
        if active_skill_names:
            info_lines.append(f"- **skills:** {', '.join(active_skill_names)}")

        self.context.add_log(
            {"source": "root_agent", "data": {"info_lines": info_lines}}
        )
        if print_info_lines:
            user_console.print(Markdown("\n".join(info_lines)))

        # Start file watching for live sync with web editor
        self.context.start_watching(interval=_DEFAULT_WATCH_INTERVAL)

        self.agent_has_first_initiative = agent_has_first_initiative
        self.auto_compact_threshold = auto_compact_threshold
        self.compaction_strategy: str = compaction_strategy
        self.compaction_keep_tail_items: int = compaction_keep_tail_items
        self._post_compaction_message: str = post_compaction_message
        self._post_compaction_auto_process: bool = post_compaction_auto_process
        self.last_completion_tokens = 0
        self.last_total_tokens = 0

    # -------------------------------------------------------------------------
    # AgentCore abstract property implementation
    # -------------------------------------------------------------------------

    @property
    def name(self) -> str:
        """Return the agent name."""
        return self._name

    @property
    def display_name(self) -> str:
        """Return the display name for terminal output. Falls back to 'Assistant'."""
        return self._display_name or "Assistant"

    @property
    def model_str(self) -> str:
        """Return the current model string."""
        return self._model_str

    @model_str.setter
    def model_str(self, value: str) -> None:
        """Set a new model string for subsequent LLM calls."""
        self._model_str = value

    def _emit_event(self, event_type: str, payload: dict) -> None:
        """Emit an event to the root session event log if a context exists."""
        try:
            session_id = self.context.session_id
        except Exception:
            return
        try:
            log_event(event_type, payload, session_id=session_id)
        except Exception as e:
            console.log(f"[yellow]Event emission failed: {e}[/yellow]")

    # -------------------------------------------------------------------------
    # AgentCore logging overrides - use RootAgent's console
    # -------------------------------------------------------------------------

    def _log(self, message: str) -> None:
        """Log a debug message using RootAgent's console."""
        console.log(message)

    def _log_dict(self, data: Dict) -> None:
        """Log a dictionary using RootAgent's console."""
        console.log(data)

    # -------------------------------------------------------------------------
    # Tool execution - delegates to base class
    # -------------------------------------------------------------------------

    def tool_call(
        self, tools: List[BaseTool], item: called_tool
    ) -> Tuple[Dict, Optional[List[Dict[str, Any]]]]:
        """
        Execute a tool call and return the result message along with any multimodal content.

        Returns:
            Tuple of (tool_result_message, multimodal_content_parts or None)
        """
        # RootAgent injects model_str into tool args
        return self._tool_call(tools, item, inject_model_str=True)

    # -------------------------------------------------------------------------
    # Tool handling - delegates to base class with thinking content display
    # -------------------------------------------------------------------------

    def handle_tools(self, tools: List[BaseTool], response: Message) -> bool:
        """Handle tool calls from LLM response, displaying thinking content to user."""

        def display_thinking_content(resp: Message) -> None:
            """Hook to display thinking content before processing tool calls."""
            content = resp.content
            if isinstance(content, str) and strip_thinking_content(content) != "":
                result = (
                    f"\n---\n\n### {self.display_name}\n"
                    + strip_thinking_content(content)
                    + "\n\n---"
                )
                markdown = Markdown(result)
                user_console.print(markdown)

        modified, _ = self._handle_tools_base(
            tools,
            response,
            inject_model_str=True,
            pre_append_hook=display_thinking_content,
        )
        return modified

    # -------------------------------------------------------------------------
    # RootAgent-specific methods
    # -------------------------------------------------------------------------

    def check_token_threshold(self) -> bool:
        """
        Check if current token count exceeds auto_compact_threshold.

        Returns:
            True if threshold is exceeded, False otherwise
        """
        return bool(
            self.auto_compact_threshold
            and self.current_prompt_tokens >= self.auto_compact_threshold
        )

    def _auto_compact_context(
        self, in_flight_reply: Optional[Dict[str, Any]] = None
    ) -> None:
        """
        Auto-compact context when token threshold is exceeded.
        """
        console.log("[yellow]Auto-compacting...[/yellow]")
        user_console.print(
            "[dim][bold]→[/bold] Root Agent: [yellow]Auto-compacting...[/yellow][/dim]"
        )
        self.current_prompt_tokens = 0

        msg = (
            "This is an auto compaction mid session. The summary you generate should contain:\n"
            "- The over all goal of the current session.\n"
            "- Gotchas and other key things from the current session.\n"
            "- Any tool results that are of particular importance.\n"
            "- What the current task is and what is the next step in order to reach task completion."
        )

        self.compact_context(
            guideline_from_user_on_what_to_keep=msg,
            is_auto_compact=True,
            in_flight_reply=in_flight_reply,
        )

    def request_stop(self) -> None:
        with self._turn_stop_lock:
            state = self._turn_stop_current
            if state is not None:
                state.requested.set()

    def _active_hook_request_stop(self) -> Optional[Callable[[], None]]:
        with self._turn_stop_lock:
            state = self._turn_stop_current
            if state is None or self._nudge_depth != 0:
                return None

        def request() -> None:
            with self._turn_stop_lock:
                if self._turn_stop_current is state and self._nudge_depth == 0:
                    state.requested.set()

        return request

    def _last_turn_was_stopped(self) -> bool:
        with self._turn_stop_lock:
            state = self._turn_stop_completed
            return state is not None and state.stopped

    def _observe_stop(self, turn_state: _TurnStopState, nudge_turn: bool) -> bool:
        if nudge_turn:
            return False
        first = False
        with self._turn_stop_lock:
            if not turn_state.requested.is_set() and not turn_state.stopped:
                return False
            if not turn_state.stopped:
                turn_state.stopped = True
                first = True
        if first:
            try:
                user_console.print(
                    "[dim][bold]→[/bold] Root Agent: [yellow]Stopped.[/yellow][/dim]"
                )
            except Exception:
                pass
            try:
                self._emit_event("turn_stopped", {"stopped": True})
            except Exception:
                pass
        return True

    def process(self, line: str) -> str | List[Dict[str, Any]] | None:
        # Generic turn framing: notify observers that a turn is starting, and
        # guarantee an end notification whatever the outcome. The finally is
        # the point -- an error path must still close the turn, or anything
        # watching turn state stays stuck "in flight" forever.
        # Exposed to external callers for the turn's duration, e.g. the "line"
        # field of the ON_TURN_ERROR hook payload.
        turn_state = _TurnStopState()
        with self._turn_stop_lock:
            self._turn_stop_completed = None
            self._turn_stop_current = turn_state
        self._current_user_line = line
        try:
            with self.turn_scope():
                return self._process_turn(line, turn_state)
        finally:
            with self._turn_stop_lock:
                if self._turn_stop_current is turn_state:
                    self._turn_stop_current = None
                    self._turn_stop_completed = turn_state
            self._current_user_line = None

    def _process_turn(
        self, line: str, turn_state: Optional[_TurnStopState] = None
    ) -> str | List[Dict[str, Any]] | None:
        if turn_state is None:
            turn_state = _TurnStopState()
        self._compacted_this_turn = False
        self._pending_compaction = False
        self._nudge_due = False
        try:
            return self._process_turn_inner(line, turn_state)
        finally:
            self._compacted_this_turn = False
            self._pending_compaction = False
            self._nudge_due = False
            self._nudge_depth = 0

    def _run_nudge_turn(
        self, nudge_text: str, turn_state: Optional[_TurnStopState] = None
    ) -> None:
        if turn_state is None:
            turn_state = _TurnStopState()
        saved_line = self._current_user_line
        saved_flags = (
            self._compacted_this_turn,
            self._pending_compaction,
            self._nudge_due,
        )
        saved_reply_index = self._reply_index
        saved_reply_context = self._reply_context
        self._nudge_depth = 1
        try:
            self._current_user_line = nudge_text
            self._compacted_this_turn = False
            self._pending_compaction = False
            self._nudge_due = False
            with self.turn_scope():
                self._process_turn_inner(nudge_text, turn_state, nudge_turn=True)
        except Exception as e:
            console.log(f"[yellow]Post-compaction nudge turn failed: {e}[/yellow]")
        finally:
            self._nudge_depth = 0
            self._current_user_line = saved_line
            (
                self._compacted_this_turn,
                self._pending_compaction,
                self._nudge_due,
            ) = saved_flags
            self._reply_index = saved_reply_index
            self._reply_context = saved_reply_context

    def _process_turn_inner(
        self,
        line: str,
        turn_state: Optional[_TurnStopState] = None,
        *,
        nudge_turn: bool = False,
    ) -> str | List[Dict[str, Any]] | None:
        if turn_state is None:
            turn_state = _TurnStopState()
        HookExecutor.run_context_hooks(
            HookType.PRE_USER_MESSAGE,
            agent=self,
            context_handler=self.context,
            message=line,
        )
        self._emit_event(
            "user_message_received",
            {
                "content_preview": preview_content(line),
                "source": "post_compaction_nudge" if nudge_turn else "repl",
            },
        )
        if not nudge_turn:
            self.context.append({"role": ROLE_USER, "content": line})
        tool_defs = get_tool_definitions(self.tools, self._execution_scope(self.tools))
        invoker = (self._llm_invoker_factory or LlmInvoker)(self, tool_defs)

        response = invoker()
        # Log token usage after first LLM call
        if response.usage:
            self.context.add_log(
                {
                    "type": "token_usage",
                    "prompt_tokens": response.usage.get("prompt_tokens", 0),
                    "completion_tokens": response.usage.get("completion_tokens", 0),
                    "total_tokens": response.usage.get("total_tokens", 0),
                    "current_prompt_tokens": self.current_prompt_tokens,
                }
            )
        if not self._compacted_this_turn and self.check_token_threshold():
            if response.message.finish_reason == "tool_calls":
                self._pending_compaction = True
            else:
                self._auto_compact_context()
                self._compacted_this_turn = True
                self._nudge_due = True

        initial_deferral = self._pending_compaction
        first_batch = True
        current = response
        while True:
            if (
                not nudge_turn
                and current.message.finish_reason == "tool_calls"
                and self._observe_stop(turn_state, nudge_turn)
            ):
                return None
            if current.message.finish_reason != "tool_calls":
                break
            self.handle_tools(self.tools, current.message)
            if first_batch and initial_deferral:
                self.context.append(
                    {"role": ROLE_USER, "content": _COMPACTION_WARNING_MESSAGE}
                )
                user_console.print(
                    "[dim][bold]→[/bold] Root Agent: "
                    "[yellow]Auto-compaction deferred until end of turn...[/yellow][/dim]"
                )
            first_batch = False
            if self._observe_stop(turn_state, nudge_turn):
                return None
            current = invoker()
        response = current

        # Log token usage before final assistant response
        if response.usage:
            self.context.add_log(
                {
                    "type": "token_usage",
                    "prompt_tokens": response.usage.get("prompt_tokens", 0),
                    "completion_tokens": response.usage.get("completion_tokens", 0),
                    "total_tokens": response.usage.get("total_tokens", 0),
                    "current_prompt_tokens": self.current_prompt_tokens,
                }
            )

        entry = {"role": ROLE_ASSISTANT, "content": response.message.content}
        if response.message.reasoning:
            entry["reasoning"] = response.message.reasoning
        self.context.append(entry)
        self._reply_index = len(self.context.context) - 1
        self._reply_context = self.context
        # The index is recorded rather than re-scanning for the last
        # assistant entry because a nudge turn (auto-process mode) appends
        # its own assistant reply after this one; a scan would rewrite the
        # nudge turn's reply instead of the user-facing answer. If this
        # mechanism is revisited, keep that ordering in mind.
        # Final token update after processing complete
        self._update_token_counts(response.usage)
        if not self._compacted_this_turn and (
            self._pending_compaction or self.check_token_threshold()
        ):
            self._pending_compaction = False
            try:
                self._auto_compact_context(in_flight_reply=entry)
            except Exception:
                console.log("[yellow]Compaction failed; will retry next turn.[/yellow]")
            else:
                self._compacted_this_turn = True
                self._nudge_due = True
                re_entry = {
                    "role": ROLE_ASSISTANT,
                    "content": response.message.content,
                }
                if response.message.reasoning:
                    re_entry["reasoning"] = response.message.reasoning
                self.context.append(re_entry)
                self._reply_index = len(self.context.context) - 1
                self._reply_context = self.context

        if self._nudge_due:
            self._nudge_due = False
            if self._post_compaction_message:
                self.context.append(
                    {"role": ROLE_USER, "content": self._post_compaction_message}
                )
                if self._post_compaction_auto_process and self._nudge_depth == 0:
                    self._run_nudge_turn(self._post_compaction_message, turn_state)

        self._emit_event(
            "root_agent_response_ready",
            {
                "content_preview": preview_content(response.message.content),
                "has_reasoning": bool(getattr(response.message, "reasoning", None)),
                "usage": response.usage,
            },
        )

        hook_result = HookExecutor.run_context_hooks(
            HookType.PRE_RESPONSE_TO_USER,
            agent=self,
            context_handler=self.context,
            response_content=response.message.content,
            response_reasoning=response.message.reasoning,
            usage=response.usage,
        )

        final_content: str | List[Dict[str, Any]] | None = response.message.content
        if hook_result.modified_output is not None:
            final_content = str(hook_result.modified_output)
            reasoning_kw = {}
            if response.message.reasoning:
                reasoning_kw["reasoning"] = response.message.reasoning
            try:
                if self._reply_context is not self.context:
                    console.log(
                        "[yellow]reply entry superseded by a later compaction; hook rewrite skipped[/yellow]"
                    )
                elif (
                    self._reply_context is None
                    or self._reply_index < 0
                    or self.context.context[self._reply_index].get("role")
                    != ROLE_ASSISTANT
                ):
                    console.log(
                        "[yellow]Warning: PRE_RESPONSE_TO_USER found no assistant entry to update[/yellow]"
                    )
                else:
                    self.context.update_message(
                        self._reply_index,
                        {
                            "role": ROLE_ASSISTANT,
                            "content": final_content,
                            **reasoning_kw,
                        },
                    )
            except Exception as e:
                console.log(
                    f"[yellow]Warning: PRE_RESPONSE_TO_USER update_message failed: {e}[/yellow]"
                )

        return final_content

    def steer(self, role: str = ROLE_USER, content: str = "") -> None:
        """
        Inject a mid-flight message into the agent's context.

        The message is appended via :meth:`ContextHandler.steer` so it is
        thread-safe and persisted. It will be visible to the LLM on the
        *next* call boundary (after the current LLM call or tool batch
        finishes).

        Args:
            role (str): Message role. Defaults to ``"user"``.
            content (str): Message content.
        """
        self._emit_event(
            "steer_injected",
            {"role": role, "content_preview": preview_content(content)},
        )
        self.context.steer(role=role, content=content)

    def drop_last_context_entry(self):
        if len(self.context) < 2:
            # only system msg left, cant drop that
            return

        self.context.drop()
        self._emit_event(
            "context_dropped",
            {"dropped_count": 1, "context_file": str(self.context.path)},
        )

    def _notify_context_editor(self, old_context: Any) -> None:
        """Stop watching old context and notify the web editor of the change."""
        try:
            old_context.stop_watching()
        except Exception:
            pass
        try:
            from wichy.tools.context_editor import api as context_editor_api

            context_editor_api.set_active_context(self.context)
            hooks_set_active_context(self.context)
        except Exception:
            pass

    def reset_context(self, strategy: ContextResetStrategies) -> None:
        if not self.context.context:
            return
        if strategy == ContextResetStrategies.SUMMARY:
            return self.compact_context()

        # Fire CONTEXT_RESET_PRE hook before nuking the context
        HookExecutor.run_context_hooks(
            HookType.CONTEXT_RESET_PRE,
            context_handler=self.context,
            agent=self,
            reset_strategy=strategy.value,
        )

        # nuke, default case
        first_prompt = copy_entry(self.context.context[0])
        old_context = self.context
        ctx = new_context(session_id=self.context.session_id, resumed_after="reset")
        ctx.append(first_prompt)
        self.context = ctx
        # The token counter belonged to the discarded context; reset it so
        # /status never reports counts for a context that no longer exists.
        self.current_prompt_tokens = 0
        # Start watching new context
        self.context.start_watching(interval=_DEFAULT_WATCH_INTERVAL)
        self._notify_context_editor(old_context)
        self._emit_event(
            "context_reset",
            {
                "strategy": strategy.value,
                "previous_context_file": str(old_context.path),
                "context_file": str(self.context.path),
            },
        )

        # Fire CONTEXT_RESET_POST hook after new context is created
        HookExecutor.run_context_hooks(
            HookType.CONTEXT_RESET_POST,
            context_handler=self.context,
            agent=self,
            reset_strategy=strategy.value,
        )

    def compact_context(
        self,
        guideline_from_user_on_what_to_keep: Optional[str] = None,
        is_auto_compact: bool = False,
        in_flight_reply: Optional[Dict[str, Any]] = None,
    ) -> None:
        self._compacted_this_turn = False
        self._pending_compaction = False
        self._nudge_due = False
        old_context = self.context
        raw = old_context.context
        if not raw:
            return
        first_prompt = copy_entry(raw[0])

        # Fire CONTEXT_COMPACT_PRE hook before LLM summarization
        HookExecutor.run_context_hooks(
            HookType.CONTEXT_COMPACT_PRE,
            context_handler=self.context,
            agent=self,
            is_auto_compact=is_auto_compact,
        )

        guideline_for_compacting = "Please summarize our conversation. Keep it structured. Include any external sources mentioned."
        if guideline_from_user_on_what_to_keep:
            guideline_for_compacting += (
                " Further guidelines to follow when summarizing:\n"
                + guideline_from_user_on_what_to_keep
            )
        # Keep the original system prompt from the first context entry
        ctx = new_context()
        ctx.start_watching()
        ctx.append(first_prompt)
        # add in messages from old context
        for i in raw[1:]:
            ctx.append(i)

        # Add a summary message to the context
        ctx.add(
            role="user",
            content=guideline_for_compacting,
        )

        try:
            response = call(context=ctx(), model_str=self.model_str)
        finally:
            try:
                ctx.stop_watching()
            except Exception:
                pass
            try:
                ctx.delete()
            except Exception:
                pass

        summary_msg = response.message.content

        if not is_auto_compact:
            # Manual compacts always show the user the summary so they can
            # verify compaction ran; storage decoration differs by strategy.
            user_console.print(
                Markdown(
                    "\n\n---\n\n### Summary of context\n\n" + response.message.content
                )
            )
            if self.compaction_strategy == "summary_only":
                summary_msg = (
                    "\n\n---\n\n### Summary of context\n\n" + response.message.content
                )

        # Create new context with original system prompt and summary
        n_ctx = new_context(session_id=self.context.session_id, resumed_after="compact")
        n_ctx.append(first_prompt)
        tail: List[Dict[str, Any]] = []
        if self.compaction_strategy == "keep_tail":
            tail = select_keep_tail_tail(
                raw, self.compaction_keep_tail_items, in_flight_reply
            )
            for e in tail:
                n_ctx.append(e)
        summary_entry: Dict[str, Any] = {
            "role": ROLE_USER,
            "content": summary_msg,
            COMPACTION_SUMMARY_MARKER: True,
        }
        n_ctx.append(summary_entry)
        self.context = n_ctx
        # The old counter referred to the discarded context. The summary
        # itself was just measured: its completion_tokens approximate the
        # new context's prompt size (system prompt + summary, excluding the
        # re-appended reply). Seed with that; exact count arrives with the
        # next real request.
        try:
            completion = (response.usage or {}).get("completion_tokens", 0) or 0
            if self.compaction_strategy == "keep_tail":
                tail_len = sum(_text_len(e.get("content")) for e in tail)
                seed = (
                    completion
                    + (_text_len(first_prompt.get("content")) + tail_len) // 4
                )
            else:
                seed = completion
            self.current_prompt_tokens = seed if isinstance(seed, int) else 0
        except Exception as e:
            console.log(f"[yellow]Compaction post-step failed: {e}[/yellow]")
        try:
            self.context.start_watching(interval=_DEFAULT_WATCH_INTERVAL)
        except Exception as e:
            console.log(f"[yellow]Compaction post-step failed: {e}[/yellow]")
        self._notify_context_editor(old_context)
        self._emit_event(
            "context_compacted",
            {
                "is_auto_compact": is_auto_compact,
                "previous_context_file": str(old_context.path),
                "context_file": str(self.context.path),
                "summary_preview": preview_content(summary_msg),
                "strategy": self.compaction_strategy,
                "kept_count": len(tail),
            },
        )

        # Fire CONTEXT_COMPACT_POST hook after context is replaced with summary
        try:
            HookExecutor.run_context_hooks(
                HookType.CONTEXT_COMPACT_POST,
                context_handler=self.context,
                agent=self,
                summary=summary_msg,
                is_auto_compact=is_auto_compact,
                extra_event_data={"strategy": self.compaction_strategy},
            )
        except Exception as e:
            console.log(f"[yellow]Compaction post-step failed: {e}[/yellow]")
        return
