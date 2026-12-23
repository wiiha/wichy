"""Shared fixtures for Code Mode tests.

A ``FakeSandbox`` drives the same event protocol as ``QuickJsSandbox`` without
spawning quickjs, so dispatch, the call counter, ``None`` coercion, describe
metadata replies, and offload can be tested in normal CI.
"""

from __future__ import annotations

import threading
from typing import Any, Iterator, Optional

from wichy.tools.base import BaseTool, ParametersModel
from wichy.tools.codemode.access import CodeModeAccess
from wichy.tools.codemode.sandbox import (
    CallResult,
    Event,
    Limit,
    RunState,
    Sandbox,
)


class EchoParams(ParametersModel):
    value: str = ""


class SimpleEchoTool(BaseTool):
    name = "echo"
    description = "Echo a value back"
    parameters_model = EchoParams
    codemode = CodeModeAccess.YES

    def execute(self, *args: Any, **kwargs: Any) -> str:
        return str(kwargs.get("value", ""))


class ErrorTool(BaseTool):
    name = "errors"
    description = "Returns a tool error string"
    parameters_model = EchoParams
    codemode = CodeModeAccess.YES

    def execute(self, *args: Any, **kwargs: Any) -> str:
        return "error: it failed"


class NoAccessTool(BaseTool):
    name = "secret"
    description = "Not script-callable"
    parameters_model = EchoParams
    codemode = CodeModeAccess.NO

    def execute(self, *args: Any, **kwargs: Any) -> str:
        return "secret"


class CountingDescribeTool(BaseTool):
    """A YES tool that records any execution so describe can prove it never runs."""

    name = "counted"
    description = "Counts execution"
    description_long = "Long counted description"
    parameters_model = EchoParams
    codemode = CodeModeAccess.YES

    def __init__(self) -> None:
        self.executions = 0
        self.hook_calls = 0

    def execute(self, *args: Any, **kwargs: Any) -> str:
        self.executions += 1
        return "ran"

    def validate_and_execute(self, **kwargs: Any) -> Any:  # type: ignore[override]
        self.executions += 1
        return "ran"


def _await_describe(on_describe: Any, event: Event) -> CallResult:
    """Call ``on_describe(event)`` synchronously; it returns a ``CallResult``."""

    result = on_describe(event)
    if not isinstance(result, CallResult):
        return CallResult(
            ok=False,
            error={"type": "Bridge", "message": "no describe result"},
            result_kind="describe",
        )
    if result.result_kind != "describe":
        result.result_kind = "describe"
    return result


class FakeSandbox(Sandbox):
    """Yield scripted events and consume ``send``/callback values.

    ``script`` is a list of events the "script" would produce: text events,
    call events and describe events. The final done event is built from what the
    host sent back. Describe events are routed through ``on_describe``; they are
    never treated as text or terminal events.
    """

    def __init__(
        self, events: list[Event], final_value: str = "", has_value: bool = True
    ) -> None:
        self._events = events
        self._final_value = final_value
        self._has_value = has_value
        self.received: list[CallResult] = []
        self.describe_received: list[CallResult] = []
        self.search_received: list[CallResult] = []

    def run(
        self, code: str, table: list[str], limits: Limit, state: RunState
    ) -> Iterator[Event]:
        for ev in self._events:
            if ev.kind == "call":
                sent = yield ev
                if sent is None:
                    sent = CallResult(
                        ok=False, error={"type": "Bridge", "message": "none"}
                    )
                self.received.append(sent)
            else:
                yield ev
        last = self.received[-1] if self.received else None
        if last is not None and not last.ok:
            yield Event(kind="done", error=last.error)
        else:
            has_value = True if self._has_value is None else self._has_value
            yield Event(kind="done", value=self._final_value, has_value=has_value)

    def run_concurrent(
        self,
        code: str,
        table: list[str],
        limits: Limit,
        state: RunState,
        on_call: Any,
        on_describe: Optional[Any] = None,
        on_search: Optional[Any] = None,
    ) -> Iterator[Event]:
        for ev in self._events:
            if ev.kind == "call":
                done = threading.Event()
                box: dict[str, CallResult] = {}

                def callback(result: CallResult) -> None:
                    box["r"] = result
                    done.set()

                on_call(ev, callback)
                while not done.wait(0.05):
                    if state.is_cancelled():
                        yield Event(
                            kind="done",
                            timed_out=state.is_timed_out(),
                            cancelled=True,
                        )
                        return
                sent = box.get(
                    "r",
                    CallResult(ok=False, error={"type": "Bridge", "message": "none"}),
                )
                self.received.append(sent)
            elif ev.kind == "describe":
                if on_describe is None:
                    raise AssertionError("describe event but no on_describe handler")
                sent = _await_describe(on_describe, ev)
                self.describe_received.append(sent)
            elif ev.kind == "search":
                if on_search is None:
                    raise AssertionError("search event but no on_search handler")
                sent = on_search(ev)
                if not isinstance(sent, CallResult):
                    sent = CallResult(
                        ok=False,
                        error={"type": "Bridge", "message": "no search result"},
                        result_kind="search",
                    )
                sent.result_kind = "search"
                self.search_received.append(sent)
            else:
                yield ev
        last = self.received[-1] if self.received else None
        if last is not None and not last.ok:
            yield Event(kind="done", error=last.error)
        else:
            has_value = True if self._has_value is None else self._has_value
            yield Event(kind="done", value=self._final_value, has_value=has_value)


def tool_set(*tools: BaseTool) -> list[BaseTool]:
    return list(tools)
