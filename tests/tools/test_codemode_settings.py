"""Increment 1a wiring: disabled path, config resolver, task exclusion."""

from __future__ import annotations

import os


from wichy.config._yaml_settings import SettingsNamespace
from wichy.tools.codemode.config import (
    CODEMODE_MAX_TOOL_CALLS,
    CodemodeConfig,
    load,
)
from wichy.tools.codemode.access import CodeModeAccess


class _FakeSettings:
    def __init__(self, data):
        self._ns = SettingsNamespace(data)

    def get_namespace(self, name):
        if name != "codemode":
            raise AttributeError(name)
        return self._ns


def test_default_settings_disabled():
    s = load(_FakeSettings({}))
    assert s.enabled is False
    assert s.timeout_seconds == 120.0
    assert s.max_output_chars == 200000
    assert CODEMODE_MAX_TOOL_CALLS == 1000


def test_settings_bool_coercion():
    fake = _FakeSettings(
        {"enabled": "false", "timeout_seconds": "30", "max_output_chars": "10"}
    )
    s = load(fake)
    assert s.enabled is False
    assert s.timeout_seconds == 30.0
    assert s.max_output_chars == 10


def test_timeout_seconds_clamped():
    fake = _FakeSettings({"timeout_seconds": "5000"})
    assert load(fake).timeout_seconds == 600.0


def test_timeout_seconds_non_finite_uses_default():
    fake = _FakeSettings({"timeout_seconds": "inf"})
    assert load(fake).timeout_seconds == 120.0


def test_tool_manager_skips_codemode_when_disabled(monkeypatch):
    from wichy.tool_manager import ToolManager

    monkeypatch.setattr(
        "wichy.tools.codemode.tool.load_codemode_config",
        lambda: CodemodeConfig(False, 120.0, 200000),
    )
    tools = ToolManager().instantiate_all()
    names = [t.name for t in tools]
    assert "codemode" not in names


def test_tool_manager_includes_codemode_when_enabled(monkeypatch):
    from wichy.tool_manager import ToolManager

    monkeypatch.setattr(
        "wichy.tools.codemode.tool.load_codemode_config",
        lambda: CodemodeConfig(True, 120.0, 200000),
    )
    tools = ToolManager().instantiate_all()
    names = [t.name for t in tools]
    assert "codemode" in names


def test_codemode_default_is_no():
    from wichy.tools.codemode.tool import CodeModeTool

    assert CodeModeTool.codemode is CodeModeAccess.NO


def test_no_wichy_import_in_child():
    """The child module must not import wichy (checked by subprocess)."""
    import subprocess
    import sys

    code = (
        "import runpy, sys; sys.argv=['x']; "
        "runpy.run_path('src/wichy/tools/codemode/child.py', run_name='not_main'); "
        "print('wichy' in sys.modules)"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, cwd=os.getcwd()
    )
    assert out.stdout.strip() == "False", out.stderr


def test_clamp_timeout_bounds():
    from wichy.tools.codemode.config import clamp_timeout

    assert clamp_timeout(5000, 120.0) == 600.0
    assert clamp_timeout(0.1, 120.0) == 1.0
    assert clamp_timeout("inf", 120.0) == 120.0
    assert clamp_timeout(None, 30.0) == 30.0


def test_concurrency_setting_defaults_and_clamps():
    assert load(_FakeSettings({})).max_concurrent_calls == 4
    for value in (None, "invalid", float("inf"), float("nan")):
        assert (
            load(_FakeSettings({"max_concurrent_calls": value})).max_concurrent_calls
            == 4
        )
    assert load(_FakeSettings({"max_concurrent_calls": 0})).max_concurrent_calls == 1
    assert load(_FakeSettings({"max_concurrent_calls": 17})).max_concurrent_calls == 16


def test_codemode_config_preserves_three_positional_arguments():
    config = CodemodeConfig(True, 30.0, 1000)
    assert config.max_concurrent_calls == 4
