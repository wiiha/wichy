"""The ``codemode`` tool: run one JavaScript script against the agent's tools.

The script is the body of an async function. Inside it, ``tools.<name>(args)``
and ``tools.call(name, args)`` return Promises that resolve to the called
tool's string result. ``text(...)`` and ``console.log(...)`` append output.
"""

from __future__ import annotations

import json
import re
import threading
from enum import Enum
from typing import Any, Generator, Iterable, NamedTuple, Optional

from pydantic import Field

from wichy.tools.base import BaseTool, ParametersModel
from wichy.tools.codemode.access import CodeModeAccess
from wichy.tools.codemode.config import CODEMODE_MAX_TOOL_CALLS, clamp_timeout
from wichy.tools.codemode.config import load as load_codemode_config
from wichy.tools.codemode.sandbox import (
    CallResult,
    CallSummary,
    Event,
    Limit,
    QuickJsSandbox,
    RunState,
    Sandbox,
)


class RunStatus(str, Enum):
    OK = "ok"
    SCRIPT_ERROR = "script_error"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    OUTPUT_CAP = "output_cap"
    CALL_CAP = "call_cap"
    FRAME_TOO_LARGE = "frame_too_large"
    BRIDGE_ERROR = "bridge_error"
    CHILD_CRASH = "child_crash"
    SANDBOX_UNAVAILABLE = "sandbox_unavailable"


class CallStatus(str, Enum):
    """Internal classification of a nested call's transport outcome."""

    OK = "ok"
    TOOL_ERROR = "tool_error"
    UNKNOWN_TOOL = "unknown_tool"
    HOST_FAULT = "host_fault"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"


def _call_result(
    ok: bool,
    value: str = "",
    error: Optional[dict[str, str]] = None,
    status: CallStatus = CallStatus.OK,
) -> CallResult:
    """Build a CallResult carrying an optional internal status classification."""
    return CallResult(ok=ok, value=value, error=error, status=status.value)


class RunOutcome(NamedTuple):
    status: str
    output: list[str]
    final_value: Optional[str]
    error: Optional[dict[str, str]]
    truncated: bool
    calls: list[CallSummary]


class CodeModeParameters(ParametersModel):
    code: str = Field(..., description="JavaScript body of an async function")
    timeout: Optional[float] = Field(
        None, description="Optional deadline in seconds; clamped to [1, 600]"
    )

    def info(self) -> str:
        return f"({len(self.code)} chars of script)"


_PATH_RE = re.compile(r"(/[\w.\-]+){2,}")

# Names a script already binds. A tool with one of these names cannot be
# exposed as the same dotted identifier.
_IDENT_RE = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*$")
_SCRIPT_RESERVED = frozenset(
    {
        "call",
        "describe",
        "text",
        "console",
        "tools",
        "constructor",
        "__proto__",
        "prototype",
    }
)


class _ScriptEntry(NamedTuple):
    script_name: str
    tool: Any


def _scrub_ident(name: str) -> str:
    """Turn any tool name into a JavaScript identifier."""
    base = re.sub(r"[^A-Za-z0-9_$]", "_", name) or "tool"
    if not _IDENT_RE.match(base):
        base = "_" + base
    return base


def script_entries(tools: Iterable[Any]) -> list["_ScriptEntry"]:
    """Map tools to the names a script uses, keeping every tool reachable.

    An identifier-safe name that no script global uses keeps its name. Every
    other name gets a deterministic alias. Nothing is dropped, so
    ``Object.keys(tools)`` lists exactly the tools a script can call.
    When two tools share a real name, only the first keeps that name as a
    ``tools.call`` route; the other is reachable by its alias.
    """
    tools = list(tools)
    taken: set[str] = set(_SCRIPT_RESERVED)
    claimed: dict[int, str] = {}
    # Phase 1: identifier-safe, non-reserved real names claim themselves once.
    for idx, t in enumerate(tools):
        if _IDENT_RE.match(t.name) and t.name not in taken:
            taken.add(t.name)
            claimed[idx] = t.name
    # Phase 2: every other tool gets a deterministic, collision-free alias.
    entries: list[_ScriptEntry] = []
    for idx, t in enumerate(tools):
        if idx in claimed:
            entries.append(_ScriptEntry(claimed[idx], t))
            continue
        base = _scrub_ident(t.name)
        name, i = base, 2
        while name in taken:
            name = f"{base}_{i}"
            i += 1
        taken.add(name)
        entries.append(_ScriptEntry(name, t))
    return entries


def _scrub_path(text: str) -> str:
    return _PATH_RE.sub("<path>", text)[:200]


def _sanitize_error(err: Optional[dict[str, Any]]) -> str:
    if not isinstance(err, dict):
        return "[error: Error: unknown]"
    etype = str(err.get("type", "Error"))
    emsg = _scrub_path(str(err.get("message", "")))
    return f"[error: {etype}: {emsg}]"


def _safe_msg(exc: BaseException) -> str:
    """A short message with no absolute paths, for script-facing errors."""
    return _scrub_path(str(exc))


def _truncated(reason: str) -> str:
    return f"[truncated: {reason}]"


def _limit_marker(kind: str, value: str) -> str:
    return _truncated(f"{kind} {value}")


class CodeModeTool(BaseTool):
    name = "codemode"
    description = (
        "Run one JavaScript async function that can call this agent's tools. "
        "Use tools.<alias>(args) or tools.call(name, args); tools.describe(name) "
        "returns tool metadata without executing it. text() and console.log() "
        "collect output. Tip: text(Object.keys(tools)) lists the callable tools."
    )
    description_long = (
        "Execute a single JavaScript script in an isolated subprocess and return "
        "its output. The script is the body of an async function, so top-level "
        "await works.\n\n"
        "Some tools are available only inside Code Mode; inspect the script "
        "surface when a task may benefit from an external capability, and "
        "prefer a suitable tool over a manual workaround.\n\n"
        "Discovery:\n"
        "- List callable names with `text(Object.keys(tools))` or "
        "`return Object.keys(tools)`. A bare `Object.keys(tools)` expression "
        "prints nothing.\n"
        "- `Object.keys(tools)` includes the helper keys `call` and `describe`; "
        "helpers are not tool names. Every other key is a callable script alias "
        "and a valid JavaScript identifier.\n"
        "- When a tool's purpose or arguments are unclear, describe it: "
        "`const meta = await tools.describe('alias'); "
        "text(JSON.stringify(meta));`. A describe result is a JavaScript object, "
        "not a string. Describing reads metadata; it does not execute the tool.\n"
        "- Describe only the tools a task needs. Describing every tool before "
        "every task is not required.\n\n"
        "Calling:\n"
        "- Call tools with `await tools.<alias>({...})` or "
        "`await tools.call('name', {...})`. Each nested call resolves to that "
        "tool's string result. A real tool whose original name is `call`, "
        "`describe`, or `text` still routes through `tools.call` and "
        "`tools.describe` under its original name, and is also reachable by its "
        "generated alias. When duplicate original names exist, the first table "
        "entry owns that original-name route.\n"
        "- An unknown alias is not a function; `tools.call` rejects. A name "
        "missing from the keys is not script-callable. Do not guess names.\n"
        "- `tools` is frozen: entries cannot be added or overridden.\n\n"
        "Metadata fields returned by `tools.describe`:\n"
        "- `name`: the unique callable script alias (a valid JavaScript "
        "identifier).\n"
        "- `original_name`: the canonical tool name, including any MCP server "
        "prefix.\n"
        "- `description`: the effective description.\n"
        "- `parameters`: schema for the arguments the current callable contract "
        "accepts.\n"
        "- `input_schema`: optional original MCP input schema, when available.\n\n"
        "Output and safety:\n"
        "- Use `text(value)` or `console.log(...)` to append output; the awaited "
        "return value is appended last.\n"
        "- There is no require, filesystem, network, process, or timers; only "
        "`tools`, `text`, and `console.log` exist.\n"
        "- A nested tool error resolves as its own string result; an unknown tool "
        "rejects the Promise. Concurrent calls run within the configured limit."
    )
    parameters_model = CodeModeParameters
    enable_result_offload = True
    codemode = CodeModeAccess.NO
    provides_codemode = True
    is_task_agent_tool = False

    @classmethod
    def is_available(cls) -> bool:
        return load_codemode_config().enabled

    def __init__(self, sandbox: Optional[Sandbox] = None) -> None:
        self._sandbox: Sandbox = sandbox or QuickJsSandbox()
        self.last_run_outcome = RunOutcome(
            RunStatus.OK.value, [], None, None, False, []
        )

    def execute(self, *args: Any, **kwargs: Any) -> str:
        # Capture the agent id now: it is popped before execute() and absent
        # from kwargs by the time we are here.
        from wichy.tools.kill_registry import current_agent_id

        agent_id = current_agent_id() or "root"
        cfg = load_codemode_config()
        code: str = kwargs["code"]
        timeout = clamp_timeout(kwargs.get("timeout"), cfg.timeout_seconds)
        limits = Limit(
            timeout_s=timeout,
            max_output_chars=cfg.max_output_chars,
            max_tool_calls=CODEMODE_MAX_TOOL_CALLS,
            max_concurrent_calls=cfg.max_concurrent_calls,
        )

        entries = script_entries(self._script_table())
        names = [e.script_name for e in entries]
        # Script names are always unique. A real name is also registered as a
        # second route, but only the first tool claiming a real name wins, so a
        # duplicate real name never silently overwrites a script route.
        by_name: dict[str, BaseTool] = {}
        for e in entries:
            by_name[e.script_name] = e.tool
        real_names = {e.tool.name for e in entries}
        for e in entries:
            if e.tool.name not in real_names or e.script_name == e.tool.name:
                continue
            by_name.setdefault(e.tool.name, e.tool)

        state = RunState()
        counts = {"admitted": 0, "cap": False}
        buffer: list[str] = []
        from wichy.tools import kill_registry

        outer_record = kill_registry.current_record()

        def on_outer_cancel(reason: Optional[str]) -> None:
            # Nonblocking: cancels the run and hands nested kills to a daemon.
            state.request_cancel(reason)

        def on_call(event: Event, callback: Any) -> None:
            if state.is_cancelled():
                return
            counts["admitted"] += 1
            if counts["admitted"] > limits.max_tool_calls:
                counts["cap"] = True
                state.request_cancel(None)
                return
            state.admit_call(event.call_id, event.call_id, event.name)
            self._start_worker(event, callback, by_name, state, agent_id)

        def on_describe(event: Event) -> CallResult:
            return self._describe(event.name, entries)

        if outer_record is not None:
            kill_registry.attach_outer_cancel(outer_record, on_outer_cancel)
        gen: Optional[Generator[Event, Any, None]] = None
        try:
            gen = self._sandbox.run_concurrent(
                code, names, limits, state, on_call, on_describe
            )
            event = self._drive_concurrent(gen, limits, counts, buffer)
        except Exception as exc:
            event = Event(
                kind="done",
                error={"type": "bridge_error", "message": _safe_msg(exc)},
            )
        finally:
            if gen is not None:
                try:
                    gen.close()
                except Exception:
                    pass
            state.request_active_kills(state.cancel_reason())
            if outer_record is not None:
                kill_registry.detach_outer_cancel(outer_record, on_outer_cancel)
        if counts["cap"]:
            status = RunStatus.CALL_CAP
            error = {"type": "CallCap", "message": "tool call limit exceeded"}
            truncated = True
        elif event is not None and event.timed_out:
            status = RunStatus.TIMEOUT
            error = {"type": "Timeout", "message": "codemode timeout"}
            truncated = True
        elif event is not None and event.cancelled:
            status = RunStatus.CANCELLED
            error = {
                "type": "Cancelled",
                "message": state.cancel_reason() or "user stopped",
            }
            truncated = False
        elif event is not None and event.error is not None:
            error_type = event.error.get("type", "Error")
            status = {
                "OutputCap": RunStatus.OUTPUT_CAP,
                "frame_too_large": RunStatus.FRAME_TOO_LARGE,
                "ChildCrash": RunStatus.CHILD_CRASH,
                "sandbox_unavailable": RunStatus.SANDBOX_UNAVAILABLE,
                "ImportError": RunStatus.SANDBOX_UNAVAILABLE,
            }.get(error_type, RunStatus.SCRIPT_ERROR)
            if (
                error_type in ("bridge_error", "Bridge")
                or "bridge" in error_type.lower()
            ):
                status = RunStatus.BRIDGE_ERROR
            error = event.error
            truncated = status in (RunStatus.OUTPUT_CAP, RunStatus.FRAME_TOO_LARGE)
        else:
            status = RunStatus.OK
            error = None
            truncated = False
        state.set_terminal(status.value, error, truncated)
        final_status = state.terminal_status() or status.value
        state.finalize_calls(
            CallStatus.TIMED_OUT.value
            if final_status == RunStatus.TIMEOUT.value
            else CallStatus.CANCELLED.value
        )
        if counts["cap"]:
            pass
        elif event is not None:
            if event.timed_out:
                buffer.append(_limit_marker("timeout after", f"{timeout:g}s"))
            elif event.cancelled:
                reason = state.cancel_reason() or "user stopped"
                buffer.append(f"[error: cancelled: {reason}]")
            elif event.error is not None:
                if event.error.get("type") == "OutputCap":
                    buffer.append(
                        _limit_marker(
                            "output exceeded", f"{limits.max_output_chars} chars"
                        )
                    )
                else:
                    buffer.append(_sanitize_error(event.error))
            elif event.has_value:
                buffer.append(event.value)
        final_value = (
            event.value
            if event is not None and event.has_value and status is RunStatus.OK
            else None
        )
        self.last_run_outcome = RunOutcome(
            final_status,
            list(buffer),
            final_value,
            state.terminal_error(),
            state.terminal_truncated(),
            state.call_summaries(),
        )
        return "\n".join(buffer)

    def _drive_concurrent(
        self,
        gen: Generator[Event, Any, None],
        limits: Limit,
        counts: dict[str, Any],
        buffer: list[str],
    ) -> Optional[Event]:
        """Consume coordinator events; workers publish results independently."""
        try:
            event = next(gen)
            while event.kind != "done":
                if event.kind == "text":
                    buffer.append(event.value)
                event = next(gen)
            if counts["cap"]:
                buffer.append(
                    _truncated(f"exceeded {limits.max_tool_calls} tool calls")
                )
                return None
            return event
        except StopIteration:
            return Event(kind="done", error={"type": "Bridge", "message": "closed"})

    def _start_worker(
        self,
        event: Event,
        callback: Any,
        by_name: dict[str, BaseTool],
        state: RunState,
        agent_id: str,
    ) -> None:
        """Start one independent daemon worker; publish its completion callback."""

        def work() -> None:
            try:
                if state.is_cancelled():
                    result = _call_result(
                        ok=False,
                        error={
                            "type": "Timeout" if state.is_timed_out() else "Cancelled",
                            "message": state.cancel_reason() or "cancelled",
                        },
                        status=(
                            CallStatus.TIMED_OUT
                            if state.is_timed_out()
                            else CallStatus.CANCELLED
                        ),
                    )
                else:
                    result = self._dispatch(by_name, event, agent_id, state)
            except Exception as exc:
                result = _call_result(
                    ok=False,
                    error={"type": type(exc).__name__, "message": _safe_msg(exc)},
                    status=CallStatus.HOST_FAULT,
                )
            result.call_id = event.call_id
            state.resolve_call(
                event.call_id,
                result.status or CallStatus.OK.value,
                result.error,
            )
            callback(result)

        threading.Thread(target=work, daemon=True).start()

    def _offload_input_args(self, final_args: dict[str, Any]) -> dict[str, Any]:
        redacted = dict(final_args)
        code = redacted.get("code")
        if isinstance(code, str):
            redacted["code"] = f"<{len(code)} chars of script>"
        return redacted

    # -- internals ---------------------------------------------------------

    def _script_table(self) -> list[BaseTool]:
        # ONLY is a model-facing control, not an API control: with no recorded
        # list (e.g. a direct server execute) the table is empty and never falls
        # back to the registry. During server execution only YES is reachable,
        # so an ONLY tool can never be nested through the API.
        from wichy.tools.codemode.access import (
            get_final_tools,
            script_table,
            server_execution_active,
        )

        return [
            t
            for t in script_table(get_final_tools() or [], server_execution_active())
            if t is not self
        ]

    def _describe(self, name: str, entries: list[_ScriptEntry]) -> CallResult:
        """Resolve metadata for one script alias or original name.

        Runs on the coordinator thread. It never executes the tool, invokes a
        hook, or touches call admission, credits, or summaries. Lookup follows
        the same ordered table and first-entry collision rule as dispatch:
        every unique script alias, then the first entry owning an original
        name. Unknown / unselected / no-access names fail identically.
        """
        from wichy.tools.codemode.metadata import build_description

        target: Optional[_ScriptEntry] = None
        for entry in entries:
            if entry.script_name == name:
                target = entry
                break
        if target is None:
            for entry in entries:
                if entry.tool.name == name:
                    target = entry
                    break
        if target is None:
            return CallResult(
                ok=False,
                error={
                    "type": "UnknownTool",
                    "message": f"no tool named {name!r}",
                },
                result_kind="describe",
            )
        try:
            payload = build_description(target)
            value = json.dumps(payload, ensure_ascii=True)
        except Exception as exc:
            return CallResult(
                ok=False,
                error={"type": "MetadataError", "message": _safe_msg(exc)},
                result_kind="describe",
            )
        return CallResult(ok=True, value=value, result_kind="describe")

    def _dispatch(
        self,
        by_name: dict[str, BaseTool],
        event: Event,
        agent_id: str,
        state: RunState,
    ) -> CallResult:
        from wichy.tools import kill_registry

        target = by_name.get(event.name)
        if target is None:
            return _call_result(
                ok=False,
                error={
                    "type": "UnknownTool",
                    "message": f"no tool named {event.name!r}",
                },
                status=CallStatus.UNKNOWN_TOOL,
            )

        # A globally unique id is registered before the daemon worker starts,
        # so a kill can arrive at any point in the call's life. The record is
        # tracked by identity in the run state for timeout/cancel targeting.
        call_id = kill_registry.generate_tool_call_id()
        record = kill_registry.register_pending(
            call_id,
            target.name,
            dict(event.args),
            agent_id=agent_id,
        )
        if not state.add_active(record):
            kill_registry.request_kill(call_id, state.cancel_reason() or "cancelled")
            kill_registry.finish_call(call_id, expected_record=record)
            return _call_result(
                ok=False,
                error={"type": "Cancelled", "message": "cancelled"},
                status=CallStatus.CANCELLED,
            )
        attached = False
        try:
            attached = kill_registry.attach_thread(record, threading.current_thread())
            if not attached:
                reason = kill_registry.killed_reason(call_id) or "cancelled"
                return _call_result(
                    ok=False,
                    error={"type": "Cancelled", "message": reason},
                    status=CallStatus.CANCELLED,
                )
            try:
                value = target.validate_and_execute(
                    **event.args,
                    _registry_record=record,
                    _agent_id=agent_id,
                    _can_query_results=False,
                )
            except Exception as exc:  # host fault: reject the Promise
                return _call_result(
                    ok=False,
                    error={"type": type(exc).__name__, "message": _safe_msg(exc)},
                    status=CallStatus.HOST_FAULT,
                )

            # Classify the kill state after return. Cancelled/timed-out calls
            # are never reported as ok.
            if state.is_timed_out():
                return _call_result(
                    ok=False,
                    error={"type": "Timeout", "message": "codemode timeout"},
                    status=CallStatus.TIMED_OUT,
                )
            if kill_registry.record_is_killed(record):
                reason = kill_registry.killed_reason(call_id) or "cancelled"
                return _call_result(
                    ok=False,
                    error={"type": "Cancelled", "message": reason},
                    status=CallStatus.CANCELLED,
                )

            if value is None:
                value = ""
            elif not isinstance(value, str):
                value = json.dumps(value, ensure_ascii=True)
            status = (
                CallStatus.TOOL_ERROR if value.startswith("[error") else CallStatus.OK
            )
            return _call_result(ok=True, value=value, status=status)
        finally:
            state.retire_active(record)
            if not attached:
                kill_registry.finish_call(call_id, expected_record=record)
