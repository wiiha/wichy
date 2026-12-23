from datetime import date, datetime, timezone
from pathlib import Path
import sys
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Union, cast
import fnmatch
import threading

from pydantic import BaseModel
from rich.console import Console
from rich.markdown import Markdown

from wichy.agent.core import AgentCore
from wichy.config import settings
from wichy.constants import ROLE_ASSISTANT, ROLE_SYSTEM, ROLE_USER
from wichy.context.handler import ContextHandler
from wichy.event_log import get_agent_event_store
from wichy.event_log.schema import preview_content
from wichy.helpers.environment_info import environment_information
from wichy.helpers.gen_id import gen_id
from wichy.helpers.prompt import preprocess_prompt
from wichy.llm_backend import (
    LLMBackendContextLimitReached,
    LLMBackendMultimodalNotSupported,
    LLMResponse,
    Message,
    call,
)
from wichy.tools import get_tool_definitions
from wichy.tools import kill_registry
from wichy.tools.base import BaseTool
from wichy.tools.codemode.access import capture_policy
from wichy.tools.execution import (
    child_scope,
    current_scope,
    enter_scope,
    exit_scope,
    require_same_tools,
)
from wichy.tools.task.codemode import (
    add_opted_in_codemode,
    is_codemode_name,
    remove_codemode_providers,
)
from wichy.tool_manager import _matches_tool_patterns

console_task_agents = Console(quiet=True)

# ---------------------------------------------------------------------------
# Turn-count warning threshold
# ---------------------------------------------------------------------------
_TURNS_WARNING_THRESHOLD = 5

_RECOVERY_WARNING = "This answer will be your last. Provide your final answer now."
_RECOVERY_SUMMARY_PROMPT = (
    "Your task is ending. Summarize your task result now, focusing on the most "
    "recent information in this conversation. No tools are available. This "
    "answer will be your last."
)


class _AttemptResult(NamedTuple):
    terminal: bool
    value: str


def _is_empty_final_content(content: Optional[Union[str, List[Dict]]]) -> bool:
    """None or whitespace-only str is empty; non-str content is non-empty."""
    return content is None or (isinstance(content, str) and content.strip() == "")


def _coerce_final_content(content: Optional[Union[str, List[Dict]]]) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    return str(content)


def _is_path_b_empty(agent: "TaskAgent") -> bool:
    return agent._max_turns is not None and agent._turns_used >= agent._max_turns


# ---------------------------------------------------------------------------
# Global in-memory registries of running and historical task agents
# ---------------------------------------------------------------------------
_TASK_AGENT_REGISTRY: dict[str, "TaskAgent"] = {}
_TASK_AGENT_HISTORY: dict[str, "TaskAgentHistoryEntry"] = {}
_TASK_AGENT_REGISTRY_LOCK = threading.Lock()

# Canned result for a task agent whose enclosing `task` tool call was
# force-killed by the user. Never sent to the LLM as-is: the outer
# validate_and_execute swaps it for the [TOOL_KILLED] notice.
_TASK_KILLED_RESULT = "Task agent stopped by user."


class TaskAgentHistoryEntry(BaseModel):
    """Lightweight metadata for a stopped task agent.

    Does not hold the full ``TaskAgent`` instance or in-memory context entries.
    Context data is read lazily from ``context_file`` on disk when requested.
    """

    id: str
    name: str
    description: str
    model: str
    status: str
    started_at: str
    stopped_at: str
    context_file: Path
    turns_used: Optional[int]
    turns_limit: Optional[int]
    final_result: Optional[str]

    def status_dict(self) -> dict:
        """Return a JSON-serializable status snapshot matching running agents."""
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "model": self.model,
            "turns_used": self.turns_used,
            "turns_limit": self.turns_limit,
            "status": self.status,
        }


def get_task_agent(agent_id: str) -> Optional["TaskAgent"]:
    """Return a running task agent by id, or None if not found."""
    with _TASK_AGENT_REGISTRY_LOCK:
        return _TASK_AGENT_REGISTRY.get(agent_id)


def get_task_agent_history_entry(agent_id: str) -> Optional["TaskAgentHistoryEntry"]:
    """Return a historical task agent metadata entry by id, or None."""
    with _TASK_AGENT_REGISTRY_LOCK:
        return _TASK_AGENT_HISTORY.get(agent_id)


def list_task_agents() -> list["TaskAgent"]:
    """Return a snapshot of currently running task agents."""
    with _TASK_AGENT_REGISTRY_LOCK:
        return list(_TASK_AGENT_REGISTRY.values())


def list_task_agent_history_entries() -> list["TaskAgentHistoryEntry"]:
    """Return a snapshot of stopped task agent metadata entries."""
    with _TASK_AGENT_REGISTRY_LOCK:
        return list(_TASK_AGENT_HISTORY.values())


def _cascade_stop_task_agent(agent_id: str, reason: Optional[str]) -> None:
    """Cascade-stop a task agent whose enclosing `task` call was killed.

    Installed into the kill registry as the task-agent stopper: sets the
    agent's killed flag (fast-exit, no summary LLM call) and requests a
    normal stop so the loop exits at its next check. Unknown agents are
    a no-op (the agent may have already finished -- a kill arriving late
    is a race-tolerant no-op, same as any other kill).
    """
    agent = get_task_agent(agent_id)
    if agent is None:
        return
    agent._killed.set()
    agent.request_stop()


# The kill registry is stdlib-only and must never import this module
# (cycle: tools package init -> task_tool -> task.base -> agent.core),
# so it calls back through this registered hook instead.
kill_registry.set_task_agent_stopper(_cascade_stop_task_agent)


class TaskAgentDefinitionBase(BaseModel):
    name: str
    description: str
    tools: list[str] | None = None
    not_tools: list[str] | None = None
    system_prompt: str
    include_env_info: bool = False
    enable_codemode: bool = False
    model: Optional[str] = None


class TaskAgent(AgentCore):
    @property
    def provider_present(self) -> bool:
        return self._tool_policy.provider_present

    def _execution_scope(self, tools: List[BaseTool]) -> Any:
        scope = child_scope(
            current_scope(),
            tools,
            policy=self._tool_policy,
            model=self.model_str,
        )
        return require_same_tools(scope, self.tools)

    def __init__(
        self,
        agent_definition: TaskAgentDefinitionBase,
        prompt: str,
        model: str,
        all_tools_not_instantiated: list[
            type[BaseTool] | BaseTool | Callable[[], BaseTool]
        ],
        max_turns: Optional[int] = None,
    ):
        super().__init__()
        self._name = agent_definition.name
        self._max_turns = max_turns
        self._turns_remaining = None
        # Stop / steer machinery
        self._stop_event = threading.Event()
        self._steer_queue: list[tuple[str, str]] = []
        self._steer_queue_lock = threading.Lock()
        # Kill-cascade machinery: set when the enclosing `task` tool
        # call is force-killed. The loop then fast-exits with a canned
        # string WITHOUT the _gen_summary() LLM call.
        self._killed = threading.Event()
        self._turns_used = 0
        self.description = agent_definition.description
        self.model_str = (
            settings.task_tool_model_str
            or getattr(agent_definition, "model", None)
            or getattr(agent_definition, "model_str", None)
            or model
        )

        tools: list[BaseTool] = []
        for t in all_tools_not_instantiated:
            tools.append(t if isinstance(t, BaseTool) else t())

        tools = remove_codemode_providers(tools)

        allowed_tools = agent_definition.tools
        if allowed_tools is not None and len(allowed_tools) > 0:
            new_tools = []
            for tool in tools:
                if _matches_tool_patterns(tool.name, allowed_tools):
                    new_tools.append(tool)

            for tool_name in allowed_tools:
                if is_codemode_name(tool_name):
                    continue
                if not any(
                    fnmatch.fnmatch(t.name.lower(), tool_name.strip().lower())
                    for t in tools
                ):
                    console_task_agents.log(
                        f"[yellow]warning[/yellow] task agent definition {agent_definition.name} mentions tool {tool_name} which does not exist."
                    )
            tools = new_tools

        not_tools = agent_definition.not_tools
        if not_tools is not None and len(not_tools) > 0:
            tools = [
                tool
                for tool in tools
                if not _matches_tool_patterns(tool.name, not_tools)
            ]

        tools = add_opted_in_codemode(tools, agent_definition, _matches_tool_patterns)

        self.tools = tools

        self._tool_policy = capture_policy(tools)

        system_prompt = preprocess_prompt(
            prompt=agent_definition.system_prompt,
            verify_against={"tools": [x.name for x in self.tools]},
        )

        if agent_definition.include_env_info:
            system_prompt += (
                "\n\nHere is useful information about the environment you are running in:\n"
                + environment_information()
                + "\n\n"
            )
        else:
            today = date.today().isoformat()
            system_prompt += f"\n\nToday's date: {today}"

        context = ContextHandler(
            custom_suffix=f"{self._name}-{gen_id()}", sub_dir="task_agents"
        )
        if self._max_turns is not None:
            system_prompt += (
                f"\n\nYou have {self._max_turns} turns available for this task."
            )
            self._turns_remaining = self._max_turns
        else:
            self._turns_remaining = None
        context.add(role=ROLE_SYSTEM, content=system_prompt)
        context.add(role=ROLE_USER, content=prompt)
        self.context = context

    # -------------------------------------------------------------------------
    # AgentCore abstract property implementation
    # -------------------------------------------------------------------------

    @property
    def name(self) -> str:
        """Return the agent name."""
        return self._name

    # -------------------------------------------------------------------------
    # AgentCore logging overrides - use TaskAgent's console
    # -------------------------------------------------------------------------

    def _log(self, message: str) -> None:
        """Log a debug message using TaskAgent's console."""
        console_task_agents.log(message)

    def _log_dict(self, data: Dict) -> None:
        """Log a dictionary using TaskAgent's console."""
        console_task_agents.log(data)

    def _emit_event(self, event_type: str, payload: Dict) -> None:
        """Emit an event to this task agent's own event log."""
        try:
            session_id = self.context.session_id
        except (AttributeError, RuntimeError) as e:
            # Event persistence is best-effort; a missing session context
            # should not fail the agent run, but should not be invisible.
            self._log_dict(
                {"event": "emit_event_skipped", "reason": f"no session_id: {e}"}
            )
            return
        try:
            store = get_agent_event_store(session_id, self.context.custom_suffix)
            store.emit(
                event_type,
                {
                    "agent_id": self.context.custom_suffix,
                    "agent_name": self._name,
                    **payload,
                },
            )
        except Exception as e:
            console_task_agents.log(
                f"[yellow]Task agent event emission failed: {e}[/yellow]"
            )

    # -------------------------------------------------------------------------
    # Tool handling - uses base class method
    # -------------------------------------------------------------------------

    def _handle_tools(self, tools: List[BaseTool], response: Message) -> bool:
        """Handle tool calls from LLM response."""
        modified, _ = self._handle_tools_base(
            tools, response, inject_model_str=True, pre_append_hook=None
        )
        return modified

    # -------------------------------------------------------------------------
    # TaskAgent-specific methods
    # -------------------------------------------------------------------------

    def pre_register(self) -> str:
        """Insert this agent into the running registry BEFORE run().

        The kill cascade locates a task agent by registry id, so a kill of
        the enclosing `task` call during construction would otherwise be a
        silent no-op. run() re-inserts the same id and removes it in its
        finally. Returns the agent_id; only the spawning thread may call it.
        """
        agent_id = str(self.context.custom_suffix)
        with _TASK_AGENT_REGISTRY_LOCK:
            _TASK_AGENT_REGISTRY[agent_id] = self
        return agent_id

    def run(self):
        # Register in global registry
        agent_id = self.context.custom_suffix  # format: <name>-<12-char-hex>
        started_at = datetime.now().isoformat()
        with _TASK_AGENT_REGISTRY_LOCK:
            _TASK_AGENT_REGISTRY[agent_id] = self

        # Ambient agent-id stack: inner calls on this thread inherit this
        # agent_id, so a cascade kill finds them (pop must pair in finally).
        kill_registry.push_agent_id(agent_id)

        try:
            self._emit_event(
                "task_agent_registered",
                {
                    "model": self.model_str,
                    "parent_session_id": self.context.session_id,
                    "turns_limit": self._max_turns,
                },
            )
            console_task_agents.log(
                Markdown(
                    "\n\n---\n\n ### Task Agent "
                    + self._name
                    + " called\n\n- llm model: "
                    + self.model_str
                    + "\n\n- available tools: "
                    + ",".join([t.name for t in self.tools])
                    + "\n\n- given task:\n\n"
                    + (
                        self.context()[1]["content"]
                        if len(self.context) >= 2
                        else self.context()[0]["content"]
                    )
                )
            )
            # A sub-agent turn is an agent turn: without a turn_scope here, every
            # observer that means "any turn" is wrong for exactly the turns that
            # run while the user is waiting on a delegated task.
            with self.turn_scope():
                res = self._process()
            console_task_agents.log(
                Markdown(
                    "\n\n---\n\n ### Task Agent "
                    + self._name
                    + " - final message\n\n"
                    + res
                )
            )
            self._emit_event(
                "task_agent_completed",
                {
                    "status": "completed",
                    "turns_used": self._turns_used,
                    "result_preview": preview_content(res),
                },
            )
            return res
        except Exception as e:
            self._emit_event(
                "task_agent_error",
                {"error_type": type(e).__name__, "error_message": str(e)[:500]},
            )
            raise
        finally:
            kill_registry.pop_agent_id()
            try:
                self._record_history_entry(agent_id, started_at)
            except Exception as e:
                # History capture is best-effort: failing it must never
                # skip the registry removal below (the agent would show
                # as running forever) nor mask the original exception.
                console_task_agents.log(
                    f"[yellow]Task agent history capture failed: {e}[/yellow]"
                )
            with _TASK_AGENT_REGISTRY_LOCK:
                _TASK_AGENT_REGISTRY.pop(agent_id, None)

    def _record_history_entry(self, agent_id: str, started_at: str) -> None:
        """Capture lightweight metadata into the history registry on stop.

        This runs before the agent is removed from the running registry so that
        callers can still retrieve a stopped agent's context via the server API.
        """
        stopped_at = datetime.now(timezone.utc).isoformat()
        status = "completed"
        if self._killed.is_set():
            status = "killed"
        elif self._stop_event.is_set():
            status = "stopped"

        # Determine final status from exception context if the run ended with an error.
        exc_type, _exc_value, _ = sys.exc_info()
        if exc_type is not None:
            status = "error"

        # Build metadata snapshot while the agent object is still alive.
        snapshot = self.status()
        final_result = snapshot.get("final_result")

        entry = TaskAgentHistoryEntry(
            id=agent_id,
            name=self._name,
            description=self.description,
            model=self.model_str,
            status=status,
            started_at=started_at,
            stopped_at=stopped_at,
            context_file=self.context.path,
            turns_used=self._turns_used,
            turns_limit=self._max_turns,
            final_result=final_result,
        )

        with _TASK_AGENT_REGISTRY_LOCK:
            _TASK_AGENT_HISTORY[agent_id] = entry

    def _process(self, line=""):
        scope = self._execution_scope(self.tools)
        token = enter_scope(scope)
        try:
            return self._process_inner(line)
        finally:
            exit_scope(token)

    def _process_inner(self, line=""):

        try:
            tools = self.tools
            if line != "":
                self.context.add(role=ROLE_USER, content=line)
            tool_defs = get_tool_definitions(tools, self._execution_scope(tools))

            # --- stop / steer hook before initial call ---
            if self._stop_event.is_set():
                self._drain_steer_queue()
                if self._killed.is_set():
                    return _TASK_KILLED_RESULT
                return self._gen_summary()
            self._drain_steer_queue()
            # --- end ---

            self._emit_event(
                "task_agent_llm_call_started",
                {"turn": self._turns_used + 1, "model_str": self.model_str},
            )
            try:
                response = call(
                    context=self.context(tick=True),
                    tool_defs=tool_defs,
                    model_str=self.model_str,
                )
            except LLMBackendMultimodalNotSupported as e:
                # Try to fix the context by replacing multimodal content with text
                console_task_agents.log(
                    f"[yellow]Multimodal not supported: {e.message}[/yellow]"
                )
                console_task_agents.log("[yellow]Attempting to fix context...[/yellow]")

                if self._fix_multimodal_context():
                    console_task_agents.log(
                        "[yellow]Fixed context, retrying...[/yellow]"
                    )
                    response = call(
                        context=self.context(),
                        tool_defs=tool_defs,
                        model_str=self.model_str,
                    )
                else:
                    raise
            except Exception as e:
                self._emit_llm_call_failed(e, len(self.context.context), len(tool_defs))
                raise

            self._turns_used = 1  # Initial call counts as turn 1
            self._emit_event(
                "task_agent_llm_call_completed",
                {
                    "turn": self._turns_used,
                    "finish_reason": response.message.finish_reason,
                    "has_tool_calls": bool(
                        getattr(response.message, "tool_calls", None)
                    ),
                },
            )

            while True:
                # Kill / stop arriving during the previous LLM round:
                # the bottom-of-loop check only runs after tool
                # handling, so a kill mid-LLM-call would otherwise let
                # the agent run another full tools round.
                if self._stop_event.is_set():
                    if self._killed.is_set():
                        return _TASK_KILLED_RESULT
                    return self._gen_summary()

                # Guard: if max turns reached and assistant emitted tools, do not execute them
                if (
                    self._max_turns is not None
                    and self._turns_used >= self._max_turns
                    and response.message.tool_calls
                ):
                    self.context.add(
                        role=ROLE_USER,
                        content="No more tool calls are allowed. Provide your final answer.",
                    )
                    if self._turns_used == 1:
                        if self._killed.is_set():
                            return _TASK_KILLED_RESULT
                        return self._gen_summary()
                    break
                elif not self._handle_tools(tools, response.message):
                    break

                self._turns_used += 1

                # Max turns enforcement — exceeded limit, force summary
                if self._max_turns is not None and self._turns_used > self._max_turns:
                    return self._gen_summary()

                # Penultimate round warning
                if (
                    self._max_turns is not None
                    and self._turns_used == self._max_turns - 1
                ):
                    warning = (
                        "This is your last turn with tools available. "
                        "The next turn will be tool-free and you must provide a final answer. "
                        "Use your remaining tools wisely."
                    )
                    self.context.add(role=ROLE_USER, content=warning)

                # Accumulating late reminders (cache-friendly)
                if self._max_turns is not None:
                    remaining = self._max_turns - self._turns_used + 1
                    effective_threshold = min(
                        _TURNS_WARNING_THRESHOLD, max(2, self._max_turns - 1)
                    )
                    if remaining <= effective_threshold:
                        self.context.add(
                            role=ROLE_USER,
                            content=f"You have {remaining} turns remaining for this task.",
                        )

                # --- stop / steer hook at bottom of loop ---
                if self._stop_event.is_set():
                    self._drain_steer_queue()
                    if self._killed.is_set():
                        # Cascade kill: skip the summary LLM call. Inner calls
                        # are already killed, so their kill strings are in
                        # context; the outer result is swapped by the caller.
                        return _TASK_KILLED_RESULT
                    return self._gen_summary()
                self._drain_steer_queue()
                # --- end ---

                tool_defs_for_call = (
                    None
                    if self._max_turns is not None
                    and self._turns_used == self._max_turns
                    else tool_defs
                )

                self._emit_event(
                    "task_agent_llm_call_started",
                    {"turn": self._turns_used, "model_str": self.model_str},
                )
                try:
                    response = call(
                        self.context(tick=True),
                        tool_defs_for_call,
                        model_str=self.model_str,
                    )
                except LLMBackendMultimodalNotSupported as e:
                    console_task_agents.log(
                        f"[yellow]Multimodal not supported: {e.message}[/yellow]"
                    )
                    console_task_agents.log(
                        "[yellow]Attempting to fix context...[/yellow]"
                    )

                    if self._fix_multimodal_context():
                        console_task_agents.log(
                            "[yellow]Fixed context, retrying...[/yellow]"
                        )
                        response = call(
                            context=self.context(),
                            tool_defs=tool_defs_for_call,
                            model_str=self.model_str,
                        )
                    else:
                        raise
                except Exception as e:
                    self._emit_llm_call_failed(
                        e, len(self.context.context), len(tool_defs_for_call or [])
                    )
                    raise

                self._emit_event(
                    "task_agent_llm_call_completed",
                    {
                        "turn": self._turns_used,
                        "finish_reason": response.message.finish_reason,
                        "has_tool_calls": bool(
                            getattr(response.message, "tool_calls", None)
                        ),
                    },
                )

            # Kill / stop arriving during the FINAL LLM round: fast-exit
            # instead of returning a response the user already stopped.
            if self._stop_event.is_set():
                if self._killed.is_set():
                    return _TASK_KILLED_RESULT
                return _coerce_final_content(self._gen_summary())

            if _is_empty_final_content(response.message.content):
                trigger = "path_b" if _is_path_b_empty(self) else "path_a"
                if response.message.finish_reason == "tool_calls" and not getattr(
                    response.message, "tool_calls", None
                ):
                    # core appends the empty assistant entry before this
                    # hook; drop it so no empty entry precedes recovery.
                    self.context.drop(1)
                return self._recover_empty_final_response(trigger)

            # Append assistant message with reasoning if present
            entry = {"role": ROLE_ASSISTANT, "content": response.message.content}
            if response.message.reasoning:
                entry["reasoning"] = response.message.reasoning
            self.context.append(entry)
            return _coerce_final_content(response.message.content)
        except KeyboardInterrupt:
            return self._handle_interrupt(
                fallback_exception=Exception("user aborted execution of " + self._name)
            )
        except LLMBackendContextLimitReached as e:
            # okay, context exploded while working
            # let us stop agent execution and return
            # summary. Let us assume that it was the
            # last context entry that made it go BOOM.
            self.context.drop()
            return self._handle_interrupt(fallback_exception=e)

    def _append_recovered_entry(self, message: Message) -> None:
        content = _coerce_final_content(message.content)
        if not content.strip():
            return
        entry: Dict = {"role": ROLE_ASSISTANT, "content": message.content}
        if message.reasoning:
            entry["reasoning"] = message.reasoning
        self.context.append(entry)

    def _recovery_call(self) -> LLMResponse:
        try:
            return cast(
                LLMResponse,
                call(self.context(tick=True), None, model_str=self.model_str),
            )
        except LLMBackendMultimodalNotSupported as e:
            console_task_agents.log(
                f"[yellow]Multimodal not supported: {e.message}[/yellow]"
            )
            console_task_agents.log("[yellow]Attempting to fix context...[/yellow]")
            if not self._fix_multimodal_context():
                raise
            console_task_agents.log("[yellow]Fixed context, retrying...[/yellow]")
            return cast(
                LLMResponse, call(self.context(), None, model_str=self.model_str)
            )

    def _killed_or_stopped_result(self) -> Optional[_AttemptResult]:
        if self._killed.is_set():
            return _AttemptResult(True, _TASK_KILLED_RESULT)
        if self._stop_event.is_set():
            return _AttemptResult(True, _coerce_final_content(self._gen_summary()))
        return None

    def _recovery_attempt(self, attempt: str, trigger: str) -> _AttemptResult:
        early = self._killed_or_stopped_result()
        if early is not None:
            return early
        prompt = _RECOVERY_WARNING if attempt == "forced" else _RECOVERY_SUMMARY_PROMPT
        self._emit_event(
            "task_agent_final_response_recovery",
            {"attempt": attempt, "trigger": trigger, "model_str": self.model_str},
        )
        self.context.add(role=ROLE_USER, content=prompt)
        try:
            response: LLMResponse = self._recovery_call()
        except LLMBackendContextLimitReached as e:
            self._emit_llm_call_failed(e, len(self.context.context), 0)
            self.context.drop()
            return self._killed_or_stopped_result() or _AttemptResult(True, "")
        except Exception as e:
            self._emit_llm_call_failed(e, len(self.context.context), 0)
            after = self._killed_or_stopped_result()
            if after is not None:
                return after
            return _AttemptResult(attempt == "summary", "")
        if self._killed.is_set():
            return _AttemptResult(True, _TASK_KILLED_RESULT)
        message = response.message
        content = _coerce_final_content(message.content)
        if content.strip():
            self._append_recovered_entry(message)
            return _AttemptResult(True, content)
        if self._stop_event.is_set():
            return _AttemptResult(True, _coerce_final_content(self._gen_summary()))
        return _AttemptResult(attempt == "summary", "")

    def _recover_empty_final_response(self, trigger: str) -> str:
        forced = self._recovery_attempt("forced", trigger)
        if forced.terminal:
            return forced.value
        return self._recovery_attempt("summary", trigger).value

    def _gen_summary(self):
        c = (
            "Your next answer will be your last message. "
            + "Consider your initial task and try answering "
            + "it to the best of you ability given the information at hand. "
            + "However, do not lie, if the the available information isn't enough then just say that."
        )
        self.context.add(
            role="user",
            content=c,
        )
        # There is a very sad case in which we reach this part of the code
        # and the context will still explode. For now I think we will just
        # let the task agent die on us.
        response = call(
            self.context(tick=True), tool_defs=None, model_str=self.model_str
        )
        entry = {"role": ROLE_ASSISTANT, "content": response.message.content}
        if response.message.reasoning:
            entry["reasoning"] = response.message.reasoning
        self.context.append(entry)
        return response.message.content

    def _handle_interrupt(self, fallback_exception: Exception):
        # the goal here is to force an exit and summarize
        # what the agent managed so far.

        # context could be in a broken state at this point,
        # meaning there might be tool calls that didn't get answered.

        last_entry = self.context()[-1]

        if last_entry["role"] == "assistant":
            # if tool calls, drop entry
            if last_entry.get("tool_calls"):
                self.context.drop()
            return self._gen_summary()

        if last_entry["role"] == "user":
            # this should not really happen for an agent,
            # but let us have it as a case.
            return self._gen_summary()

        if last_entry["role"] == "tool":
            # okay, so we aborted somewhere in a
            # or after a tool exec. We now dont
            # know if there is additional tool
            # calls that were never answered.
            # Let us find the last assistant msg
            # and see how many tool calls there were
            observed_tool_answer_ids = []
            i = len(self.context) - 1

            while i > 1:
                e = self.context()[i]
                if e["role"] == "tool":
                    observed_tool_answer_ids.append(e["tool_call_id"])
                if e["role"] == "assistant":
                    # okay, so we are back at the assistant, let us explore the tool calls
                    tcs = list(e["tool_calls"])
                    missing_call = False
                    for tc in tcs:
                        id = str(tc["id"])
                        if id not in observed_tool_answer_ids:
                            missing_call = True
                            # only one missing is enough
                            break
                    if missing_call:
                        self.context.drop(n=i)
                    return self._gen_summary()

                i = i - 1

        # we should never end up here
        # if we do, use fallback error
        raise fallback_exception

    # ---------------------------------------------------------------------------
    # Stop / steer / status API
    # ---------------------------------------------------------------------------

    def request_stop(self) -> None:
        """Signal the agent to stop after its current tool/LLM round."""
        self._stop_event.set()

    def steer(self, role: str, content: str) -> None:
        """Queue a steer message to be injected before the next LLM call."""
        with self._steer_queue_lock:
            self._steer_queue.append((role, content))

    def _drain_steer_queue(self) -> None:
        """Flush all queued steer messages into the context.

        Uses self.context.steer() to preserve the existing console log
        (ContextHandler.steer() prints [italic]steer injected...[/italic]).
        """
        with self._steer_queue_lock:
            queue = self._steer_queue[:]
            self._steer_queue.clear()
        for role, content in queue:
            self.context.steer(role=role, content=content)

    def status(self) -> dict:
        """Return a JSON-serializable status snapshot."""
        if self._killed.is_set():
            status = "killed"
        elif self._stop_event.is_set():
            status = "stopping"
        else:
            status = "running"
        return {
            "id": self.context.custom_suffix,
            "name": self._name,
            "description": self.description,
            "model": self.model_str,
            "turns_used": self._turns_used,
            "turns_limit": self._max_turns,
            "status": status,
        }
