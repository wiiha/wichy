"""The ``codemode`` tool: run one JavaScript script against the agent's tools.

The script is the body of an async function. Inside it, ``tools.<name>(args)``
and ``tools.call(name, args)`` return Promises that resolve to the called
tool's string result. ``text(...)`` and ``console.log(...)`` append output.
"""

from __future__ import annotations

import json
import re
import threading
from contextlib import nullcontext
from enum import Enum
from typing import Any, Generator, Iterable, NamedTuple, Optional

from pydantic import Field

from wichy.tools.base import BaseTool, ParametersModel
from wichy.tools.codemode.access import CodeModeAccess
from wichy.tools.codemode.config import CODEMODE_MAX_TOOL_CALLS, clamp_timeout
from wichy.tools.codemode.config import load as load_codemode_config
from wichy.tools.codemode.discovery import (
    build_script_catalog,
    compose_description,
    original_name_routes,
    search_catalog,
)
from wichy.tools.codemode.metadata import build_description
from wichy.tools.codemode.sandbox import (
    CallResult,
    CallSummary,
    Event,
    Limit,
    QuickJsSandbox,
    RunState,
    Sandbox,
)
from wichy.tools.execution import (
    ExecutionScope,
    current_scope,
    scope_context,
    server_execution_active,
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


class _ScriptEntry(NamedTuple):
    script_name: str
    tool: Any


def script_entries(tools: Iterable[Any]) -> list["_ScriptEntry"]:
    """Delegate to the canonical discovery catalog for script names."""
    return [
        _ScriptEntry(entry.alias, entry.tool)
        for entry in build_script_catalog(list(tools))
    ]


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


def _unavailable() -> str:
    return "[error: CodeModeUnavailable: Code Mode is unavailable.]"


RESERVED_SCRIPT_ARGUMENTS = frozenset(
    {
        "model_str",
        "_model_str",
        "_verification_granted",
        "_agent_id",
        "_tool_call_id",
        "_registry_record",
        "_hook_request_stop",
        "_can_query_results",
    }
)


def _reserved_argument_error(args: Any) -> Optional[str]:
    if not isinstance(args, dict):
        return None
    for key in args:
        if key in RESERVED_SCRIPT_ARGUMENTS:
            return str(key)
    return None


def build_run_outcome(
    state: RunState,
    event: Optional[Event],
    counts: dict[str, Any],
    buffer: list[str],
    timeout: float,
) -> RunOutcome:
    """Build one immutable run outcome for a single execute() call."""
    if counts.get("cap"):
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
        if error_type in ("bridge_error", "Bridge") or "bridge" in error_type.lower():
            status = RunStatus.BRIDGE_ERROR
        error = event.error
        truncated = status in (RunStatus.OUTPUT_CAP, RunStatus.FRAME_TOO_LARGE)
    else:
        status = RunStatus.OK
        error = None
        truncated = False
    final_value = (
        event.value
        if event is not None and event.has_value and status is RunStatus.OK
        else None
    )
    return RunOutcome(
        status.value,
        list(buffer),
        final_value,
        error,
        truncated,
        state.call_summaries(),
    )


def _missing_scope() -> str:
    return "[error: MissingScope: missing final-tool scope]"


def _search_options(raw: Any) -> Any:
    """Decode the child's JSON text options into a plain object or None."""
    if raw is None:
        return None
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError("search options must be valid JSON") from exc
    return raw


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
        self._sandbox: Optional[Sandbox] = sandbox

    def to_scoped_function_definition(self, scope: Any) -> dict[str, Any]:
        """Compose the Code Mode description for the effective scope."""
        composed = compose_description(self, scope.tools, scope)
        return self.to_function_definition(composed.description)

    def _get_sandbox(self) -> Optional[Sandbox]:
        if self._sandbox is None:
            try:
                self._sandbox = QuickJsSandbox()
            except Exception:
                self._sandbox = None
        return self._sandbox

    def execute(self, *args: Any, **kwargs: Any) -> str:
        from wichy.tools import kill_registry

        try:
            cfg = load_codemode_config()
        except Exception:
            return _unavailable()
        code: str = kwargs["code"]
        timeout = clamp_timeout(kwargs.get("timeout"), cfg.timeout_seconds)
        limits = Limit(
            timeout_s=timeout,
            max_output_chars=cfg.max_output_chars,
            max_tool_calls=CODEMODE_MAX_TOOL_CALLS,
            max_concurrent_calls=cfg.max_concurrent_calls,
        )

        if not cfg.enabled:
            return _unavailable()
        scope = self._scope()
        if scope is None:
            return _missing_scope()
        outer_record = kill_registry.current_record()
        # Nested ownership comes only from the enclosing kill record. The
        # ambient task-agent stack is not authoritative (especially on fresh
        # workers); a legitimate direct root execute owns calls as "root".
        agent_id = outer_record.agent_id if outer_record is not None else "root"
        sandbox = self._get_sandbox()
        if sandbox is None:
            return _unavailable()
        preflight = getattr(sandbox, "preflight", None)
        if callable(preflight) and preflight() is not None:
            return _unavailable()
        catalog = build_script_catalog(scope.tools, scope.server_execution)
        entries = [_ScriptEntry(e.alias, e.tool) for e in catalog]
        names = [e.alias for e in catalog]
        by_name: dict[str, BaseTool] = {}
        for e in entries:
            by_name[e.script_name] = e.tool
        for name, entry in original_name_routes(catalog).items():
            by_name.setdefault(name, entry.tool)

        state = RunState()
        counts = {"admitted": 0, "cap": False}
        buffer: list[str] = []

        def on_outer_cancel(reason: Optional[str]) -> None:
            # Nonblocking: cancels the run and hands nested kills to a daemon.
            state.request_cancel(reason)

        def on_call(event: Event, callback: Any) -> None:
            if state.is_cancelled():
                return
            reserved = _reserved_argument_error(event.args)
            if reserved is not None:
                callback(
                    _call_result(
                        ok=False,
                        error={
                            "type": "InvalidArguments",
                            "message": f"reserved argument {reserved!r} is not allowed",
                        },
                        status=CallStatus.TOOL_ERROR,
                    )
                )
                return
            counts["admitted"] += 1
            if counts["admitted"] > limits.max_tool_calls:
                counts["cap"] = True
                state.request_cancel(None)
                return
            state.admit_call(event.call_id, event.call_id, event.name)
            target = by_name.get(event.name)
            if target is None:
                # Unknown/no-access names resolve without a kill record.
                self._start_worker(
                    event,
                    callback,
                    by_name,
                    state,
                    agent_id,
                    scope.model,
                    sandbox,
                    record=None,
                    scope=scope,
                )
                return
            record = self._register_nested_call(target, event, agent_id, state)
            if record is None:
                result = _call_result(
                    ok=False,
                    error={"type": "Cancelled", "message": "cancelled"},
                    status=CallStatus.CANCELLED,
                )
                result.call_id = event.call_id
                state.resolve_call(
                    event.call_id,
                    result.status or CallStatus.OK.value,
                    result.error,
                )
                callback(result)
                return
            self._start_worker(
                event,
                callback,
                by_name,
                state,
                agent_id,
                scope.model,
                sandbox,
                record,
                scope,
            )

        def on_describe(event: Event) -> CallResult:
            return self._describe(event.name, entries)

        def on_search(event: Event) -> CallResult:
            try:
                result = search_catalog(
                    catalog, event.name, _search_options(event.options)
                )
            except Exception as exc:
                return CallResult(
                    ok=False,
                    error={"type": "SearchError", "message": _safe_msg(exc)},
                    result_kind="search",
                )
            return CallResult(
                ok=True,
                value=json.dumps(result, ensure_ascii=True),
                result_kind="search",
            )

        if outer_record is not None:
            kill_registry.attach_outer_cancel(outer_record, on_outer_cancel)
        gen: Optional[Generator[Event, Any, None]] = None
        try:
            gen = sandbox.run_concurrent(
                code, names, limits, state, on_call, on_describe, on_search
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
        outcome = build_run_outcome(state, event, counts, buffer, timeout)
        state.set_terminal(outcome.status, outcome.error, outcome.truncated)
        final_status = state.terminal_status() or outcome.status
        state.finalize_calls(
            CallStatus.TIMED_OUT.value
            if final_status == RunStatus.TIMEOUT.value
            else CallStatus.CANCELLED.value
        )
        if not counts["cap"] and event is not None:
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
                elif event.error.get("type") in (
                    "sandbox_unavailable",
                    "ImportError",
                ):
                    buffer.append(_unavailable())
                else:
                    buffer.append(_sanitize_error(event.error))
            elif event.has_value:
                buffer.append(event.value)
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

    def _register_nested_call(
        self,
        target: BaseTool,
        event: Event,
        agent_id: str,
        state: RunState,
    ) -> Any:
        """Register the nested call on the coordinator before its worker starts."""
        from wichy.tools import kill_registry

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
            return None
        return record

    def _discard_pending_record(self, record: Any) -> None:
        """Retire and finalize a pre-registered record that never ran."""
        from wichy.tools import kill_registry

        if record is None:
            return
        try:
            kill_registry.finish_call(record.tool_call_id, expected_record=record)
        except BaseException:
            pass

    def _start_worker(
        self,
        event: Event,
        callback: Any,
        by_name: dict[str, BaseTool],
        state: RunState,
        agent_id: str,
        model: Optional[str],
        sandbox: Sandbox,
        record: Any = None,
        scope: Any = None,
    ) -> None:
        """Start one independent daemon worker; publish its completion callback."""

        def work() -> None:
            try:
                if state.is_cancelled():
                    if record is not None:
                        state.retire_active(record)
                        self._discard_pending_record(record)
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
                    result = self._dispatch(
                        by_name,
                        event,
                        agent_id,
                        state,
                        model,
                        sandbox,
                        record,
                        scope,
                    )
            except Exception as exc:
                if record is not None:
                    state.retire_active(record)
                    self._discard_pending_record(record)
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

    def _scope(self) -> Any:
        scope = current_scope()
        if scope is None:
            return None
        if server_execution_active() and not scope.server_execution:
            scope = ExecutionScope(
                tools=scope.tools,
                policy=scope.policy,
                server_execution=True,
                model=scope.model,
            )
        return scope

    def _script_table(self) -> list[BaseTool]:
        scope = self._scope()
        if scope is None:
            raise LookupError("missing final-tool scope")
        catalog = build_script_catalog(scope.tools, scope.server_execution)
        return [entry.tool for entry in catalog]

    def _describe(self, name: str, entries: list[_ScriptEntry]) -> CallResult:
        """Resolve metadata for one script alias or original name.

        Runs on the coordinator thread. It never executes the tool, invokes a
        hook, or touches call admission, credits, or summaries. Lookup follows
        the same ordered table and first-entry collision rule as dispatch:
        every unique script alias, then the first entry owning an original
        name. Unknown / unselected / no-access names fail identically.
        """
        target = None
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
        model: Optional[str] = None,
        sandbox: Optional[Sandbox] = None,
        record: Any = None,
        scope: Any = None,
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

        if record is None:
            # Standalone/direct caller: register here. The coordinator path
            # always pre-registers on its thread and passes the record in.
            record = self._register_nested_call(target, event, agent_id, state)
            if record is None:
                return _call_result(
                    ok=False,
                    error={"type": "Cancelled", "message": "cancelled"},
                    status=CallStatus.CANCELLED,
                )
        # The record was registered before this worker started, so a kill can
        # arrive at any point in the call's life. It is tracked by identity in
        # the run state for timeout/cancel targeting.
        call_id = record.tool_call_id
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
                extra: dict[str, Any] = {
                    "_registry_record": record,
                    "_agent_id": agent_id,
                    "_can_query_results": False,
                }
                if model is not None:
                    extra["_model_str"] = model
                scope_ctx = scope_context(scope) if scope is not None else nullcontext()
                with scope_ctx:
                    value = target.validate_and_execute(**event.args, **extra)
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
