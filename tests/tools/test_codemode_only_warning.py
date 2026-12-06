"""Tests for the startup warning about unreachable codemode=ONLY tools."""

from __future__ import annotations


def _only_tool():
    from wichy.tools.base import BaseTool, ParametersModel
    from wichy.tools.codemode.access import CodeModeAccess

    class P(ParametersModel):
        pass

    class OnlyT(BaseTool):
        name = "secret_only"
        description = "d"
        parameters_model = P
        codemode = CodeModeAccess.ONLY

        def execute(self, *a, **k):
            return "x"

    return OnlyT()


def _no_tool():
    from wichy.tools.base import BaseTool, ParametersModel
    from wichy.tools.codemode.access import CodeModeAccess

    class P(ParametersModel):
        pass

    class NoT(BaseTool):
        name = "plain_tool"
        description = "d"
        parameters_model = P
        codemode = CodeModeAccess.NO

        def execute(self, *a, **k):
            return "x"

    return NoT()


class FakeConsole:
    def __init__(self):
        self.lines = []

    def print(self, *a, **k):
        self.lines.append(" ".join(str(x) for x in a))


def _patch(monkeypatch, enabled):
    from wichy.tools.codemode.config import CodemodeConfig

    monkeypatch.setattr(
        "wichy.tools.codemode.tool.load_codemode_config",
        lambda: CodemodeConfig(enabled, 120.0, 200000),
    )
    captured = FakeConsole()
    monkeypatch.setattr("wichy.console.user_console", captured)
    return captured


def test_warns_when_only_and_disabled(monkeypatch):
    captured = _patch(monkeypatch, False)
    from wichy.tools.codemode.tool import warn_unreachable_only_tools

    warn_unreachable_only_tools([_only_tool()])
    assert any(
        "codemode is disabled" in line and "secret_only" in line
        for line in captured.lines
    )


def test_no_warning_when_enabled(monkeypatch):
    captured = _patch(monkeypatch, True)
    from wichy.tools.codemode.tool import warn_unreachable_only_tools

    warn_unreachable_only_tools([_only_tool()])
    assert captured.lines == []


def test_no_warning_when_no_only(monkeypatch):
    captured = _patch(monkeypatch, False)
    from wichy.tools.codemode.tool import warn_unreachable_only_tools

    warn_unreachable_only_tools([_no_tool()])
    assert captured.lines == []
