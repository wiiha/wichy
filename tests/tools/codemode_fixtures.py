"""Shared fixtures for Code Mode tests.

A ``FakeSandbox`` drives the same event protocol as ``QuickJsSandbox`` without
spawning quickjs, so dispatch, the call counter, ``None`` coercion, and offload
can be tested in normal CI.
"""

from __future__ import annotations

from typing import Any, Iterator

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


class FakeSandbox(Sandbox):
    """Yield scripted events and consume ``send`` values.

    ``script`` is a list of events the "script" would produce: text events and
    call events. The final done event is built from what the host sent back.
    """

    def __init__(
        self, events: list[Event], final_value: str = "", has_value: bool | None = None
    ) -> None:
        self._events = events
        self._final_value = final_value
        self._has_value = has_value
        self.received: list[CallResult] = []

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
            if self._has_value is None:
                has_value = bool(self._final_value)
            else:
                has_value = self._has_value
            yield Event(kind="done", value=self._final_value, has_value=has_value)


def tool_set(*tools: BaseTool) -> list[BaseTool]:
    return list(tools)
