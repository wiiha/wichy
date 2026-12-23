"""Tests for hook context access helpers."""

import json

import pytest

from wichy.context.handler import ContextHandler, context_from_file
from wichy.hooks import context_access
from wichy.hooks.context_access import context_log, set_active_context


@pytest.fixture
def active_context(tmp_path, monkeypatch):
    """Provide a persisted ContextHandler and restore the previous active context."""
    monkeypatch.setattr("wichy.context.handler.settings.contexts_dir", tmp_path)
    previous = context_access.get_active_context()
    ctx = ContextHandler()
    set_active_context(ctx)
    try:
        yield ctx
    finally:
        set_active_context(previous)  # type: ignore[arg-type]


def test_context_log_persists_without_model_message(active_context, tmp_path):
    ctx = active_context
    ctx.add("user", "hello")

    assert context_log("slash_command_received", {"line": "/help"}) is True

    assert len(ctx) == 1
    assert ctx() == [{"role": "user", "content": "hello"}]
    log = next(
        entry for entry in ctx.logs if entry.get("event") == "slash_command_received"
    )
    assert log["type"] == "log"
    assert log["event"] == "slash_command_received"
    assert log["line"] == "/help"
    assert "timestamp" in log

    entries = [
        json.loads(line)
        for path in tmp_path.glob("*.json")
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    persisted = next(entry for entry in entries if entry.get("type") == "log")
    assert persisted["event"] == "slash_command_received"
    assert persisted["line"] == "/help"
    assert "timestamp" in persisted


def test_context_log_survives_reload(active_context, tmp_path):
    ctx = active_context
    ctx.add("user", "hello")
    assert (
        context_log("slash_command_result", {"command": "/help", "result": "ok"})
        is True
    )

    files = list(tmp_path.glob("*.json"))
    assert len(files) == 1
    reloaded = context_from_file(files[0])

    log = next(
        entry for entry in reloaded.logs if entry.get("event") == "slash_command_result"
    )
    assert log["command"] == "/help"
    assert log["result"] == "ok"
    assert log["type"] == "log"
    assert "timestamp" in log


def test_context_log_without_data_logs_only_event_and_standard_fields(active_context):
    ctx = active_context
    ctx.add("user", "hello")

    assert context_log("heartbeat") is True

    log = ctx.logs[-1]
    assert log["event"] == "heartbeat"
    assert set(log) == {"event", "type", "timestamp", "_tick"}
    assert log["type"] == "log"


def test_context_log_without_active_context_warns_and_returns_false(monkeypatch):
    calls = []
    monkeypatch.setattr(
        context_access.user_console, "print", lambda *args, **kwargs: calls.append(args)
    )
    previous = context_access.get_active_context()
    set_active_context(None)  # type: ignore[arg-type]
    try:
        assert context_log("event", {"key": "value"}) is False
    finally:
        set_active_context(previous)  # type: ignore[arg-type]

    warnings = [
        call for call in calls if any("context_log" in str(arg) for arg in call)
    ]
    assert len(warnings) == 1
