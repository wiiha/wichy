"""The ``codemode`` tool: run one JavaScript script against the agent's tools.

The script is the body of an async function. Inside it, ``tools.<name>(args)``
and ``tools.call(name, args)`` return Promises that resolve to the called
tool's string result. ``text(...)`` and ``console.log(...)`` append output.
"""

from __future__ import annotations

import json
import re
import threading
import time
from typing import Any, Generator, Iterable, Optional

from pydantic import Field

from wichy.tools.base import BaseTool, ParametersModel
from wichy.tools.codemode.access import CodeModeAccess
from wichy.tools.codemode.config import CODEMODE_MAX_TOOL_CALLS, clamp_timeout
from wichy.tools.codemode.config import load as load_codemode_config
from wichy.tools.codemode.sandbox import (
    CallResult,
    Event,
    Limit,
    QuickJsSandbox,
    RunState,
    Sandbox,
)


class CodeModeParameters(ParametersModel):
    code: str = Field(..., description="JavaScript body of an async function")
    timeout: Optional[float] = Field(
        None, description="Optional deadline in seconds; clamped to [1, 600]"
    )

    def info(self) -> str:
        return f"({len(self.code)} chars of script)"


_PATH_RE = re.compile(r"(/[\w.\-]+){2,}")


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


class CodeModeTool(BaseTool):
    name = "codemode"
    description = (
        "Run one JavaScript async function that can call this agent's tools. "
        "Use tools.<name>(args) or tools.call(name, args); text() and "
        "console.log() collect output. Tip: Object.keys(tools) lists the "
        "callable tools."
    )
    description_long = (
        "Execute a single JavaScript script in an isolated subprocess and return "
        "its output. The script is the body of an async function, so top-level "
        "await works.\n\n"
        "Call tools with `await tools.<name>({...})` (identifier names only) or "
        '`await tools.call("name", {...})` (any name, including hyphens). Each '
        "resolves to that tool's string result. Use `text(value)` or "
        "`console.log(...)` to append output; the awaited return value is "
        "appended last.\n\n"
        "Only tools that allow script access appear in the table. There is no "
        "require, filesystem, network, process, or timers; only `tools`, `text`, "
        "and `console.log` exist. A nested tool error resolves as its own string; "
        "an unknown tool rejects the Promise.\n\n"
        "Tips:\n"
        "- Not sure which tools exist? Call `Object.keys(tools)` first to list "
        "the callable names before writing the rest of the script.\n"
        "- `call` is always present as a generic dispatcher. Use "
        '`await tools.call("name", {...})` for any tool, including names with '
        "hyphens that cannot be a `tools.<name>` identifier.\n"
        "- A name missing from `Object.keys(tools)` is not script-callable: "
        "`tools.call` rejects and `tools.<name>` is not a function. Do not guess "
        "names -- inspect the keys first.\n"
        "- `tools` is frozen: you cannot add or override entries."
    )
    parameters_model = CodeModeParameters
    enable_result_offload = True
    codemode = CodeModeAccess.NO
    is_task_agent_tool = False

    @classmethod
    def is_available(cls) -> bool:
        return load_codemode_config().enabled

    def __init__(self, sandbox: Optional[Sandbox] = None) -> None:
        self._sandbox: Sandbox = sandbox or QuickJsSandbox()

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
        )
        deadline = time.monotonic() + timeout

        table_tools = self._script_table()
        names = [t.name for t in table_tools]
        by_name = {t.name: t for t in table_tools}

        state = RunState()
        buffer: list[str] = []
        gen = self._sandbox.run(code, names, limits, state)
        event = self._drive(
            gen, by_name, limits, state, agent_id, deadline, timeout, buffer
        )
        if event is not None:
            if event.timed_out:
                buffer.append(_truncated(f"timeout after {timeout:g}s"))
            elif event.error is not None:
                if event.error.get("type") == "OutputCap":
                    buffer.append(_truncated(event.error.get("message", "")))
                else:
                    buffer.append(_sanitize_error(event.error))
            elif event.has_value:
                buffer.append(event.value)

        final_text = "\n".join(buffer)
        return self._cap(final_text, limits.max_output_chars)

    def _drive(
        self,
        gen: Generator[Event, Any, None],
        by_name: dict[str, BaseTool],
        limits: Limit,
        state: RunState,
        agent_id: str,
        deadline: float,
        timeout: float,
        buffer: list[str],
    ) -> Optional[Event]:
        """Pump sandbox events into ``buffer``.

        Returns the terminal event, or ``None`` when a stopped run already
        appended its own truncation marker.
        """
        try:
            event = next(gen)
            n_calls = 0
            while event.kind != "done":
                if event.kind == "text":
                    buffer.append(event.value)
                    event = next(gen)
                elif event.kind == "call":
                    n_calls += 1
                    if n_calls > limits.max_tool_calls:
                        gen.close()
                        buffer.append(
                            _truncated(f"exceeded {limits.max_tool_calls} tool calls")
                        )
                        return None
                    result = self._dispatch_bounded(
                        by_name, event, agent_id, state, deadline
                    )
                    if result is None:
                        gen.close()
                        buffer.append(_truncated(f"timeout after {timeout:g}s"))
                        return None
                    event = gen.send(result)
                else:
                    event = next(gen)
            return event
        except StopIteration:
            return Event(kind="done", error={"type": "Bridge", "message": "closed"})

    def _offload_input_args(self, final_args: dict[str, Any]) -> dict[str, Any]:
        redacted = dict(final_args)
        code = redacted.get("code")
        if isinstance(code, str):
            redacted["code"] = f"<{len(code)} chars of script>"
        return redacted

    # -- internals ---------------------------------------------------------

    def _script_table(self) -> list[BaseTool]:
        # ONLY is a model-facing control, not an API control: with no thread-local
        # list (e.g. a direct server execute) the table is empty and never falls
        # back to the registry.
        from wichy.tools.codemode.access import get_final_tools

        tools = get_final_tools() or []
        return [
            t
            for t in tools
            if t is not self and t.codemode in (CodeModeAccess.YES, CodeModeAccess.ONLY)
        ]

    def _dispatch_bounded(
        self,
        by_name: dict[str, BaseTool],
        event: Event,
        agent_id: str,
        state: RunState,
        deadline: float,
    ) -> "CallResult | None":
        """Dispatch on a daemon worker and wait only until the deadline.

        A nested call that blocks in C (time.sleep, blocking IO) cannot be
        interrupted in-process. Waiting on a daemon thread lets the run return
        at the deadline regardless. On deadline the tool requests the kill
        itself (kills any subprocess group; async-raise for pure-Python),
        because ``gen.close()`` would otherwise stop the watchdog before it
        fires and a timed-out nested call would never be interrupted.
        """
        result_box: dict[str, CallResult] = {}

        def work() -> None:
            result_box["r"] = self._dispatch(by_name, event, agent_id, state)

        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        worker.join(max(0.0, deadline - time.monotonic()))
        if worker.is_alive():
            state.mark_timed_out()
            in_flight = state.get_in_flight()
            if in_flight:
                try:
                    from wichy.tools.kill_registry import request_kill

                    request_kill(in_flight, "codemode timeout")
                except Exception:
                    pass
            return None
        return result_box.get("r")

    def _dispatch(
        self,
        by_name: dict[str, BaseTool],
        event: Event,
        agent_id: str,
        state: RunState,
    ) -> CallResult:
        from wichy.tools.kill_registry import generate_tool_call_id

        target = by_name.get(event.name)
        if target is None:
            return CallResult(
                ok=False,
                error={
                    "type": "UnknownTool",
                    "message": f"no tool named {event.name!r}",
                },
            )
        call_id = generate_tool_call_id()
        state.set_in_flight(call_id)
        try:
            value = target.validate_and_execute(
                **event.args,
                _tool_call_id=call_id,
                _agent_id=agent_id,
                _can_query_results=False,
            )
        except Exception as exc:  # host fault: reject the Promise
            return CallResult(
                ok=False, error={"type": type(exc).__name__, "message": _safe_msg(exc)}
            )
        finally:
            state.set_in_flight(None)
        if value is None:
            value = ""
        elif not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=True)
        return CallResult(ok=True, value=value)

    def _cap(self, text: str, max_chars: int) -> str:
        if len(text) <= max_chars:
            return text
        return (
            text[:max_chars] + "\n" + _truncated(f"output exceeded {max_chars} chars")
        )


def warn_unreachable_only_tools(tools: Iterable[BaseTool]) -> None:
    if load_codemode_config().enabled:
        return
    orphans = sorted({t.name for t in tools if t.codemode is CodeModeAccess.ONLY})
    if not orphans:
        return
    from wichy.console import user_console

    user_console.print(
        f"[yellow]warning:[/yellow] codemode is disabled, but these tools "
        f"are marked codemode-only and cannot be called: {', '.join(orphans)}"
    )
