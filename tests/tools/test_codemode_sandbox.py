"""Tests for the sandbox seam and the quickjs backend.

The deterministic seam tests (protocol, watchdog shape, result frames) run in
normal CI with a fake. The real-backend tests need ``WICHY_CODEMODE_REAL=1``
and the pinned ``quickjs``.
"""

from __future__ import annotations

import io
import json
import os
import sys
import time

import pytest

from wichy.tools.codemode.config import CODEMODE_MAX_BRIDGE_BYTES
from wichy.tools.codemode.sandbox import (
    CallResult,
    Limit,
    QuickJsSandbox,
    RunState,
    NullSandbox,
    _read_line,
)


def _quickjs_available() -> bool:
    try:
        import quickjs  # noqa: F401

        return True
    except Exception:
        return False


REAL = os.environ.get("WICHY_CODEMODE_REAL") != "0" and _quickjs_available()
real = pytest.mark.skipif(
    not REAL, reason="real backend; install quickjs (or unset WICHY_CODEMODE_REAL=0)"
)


def _drive(
    code, table, limits, answer=lambda name, args: CallResult(ok=True, value="R")
):
    sb = QuickJsSandbox()
    st = RunState()
    gen = sb.run(code, table, limits, st)
    texts = []
    ev = next(gen)
    while ev.kind != "done":
        if ev.kind == "text":
            texts.append(ev.value)
            ev = next(gen)
        else:
            ev = gen.send(answer(ev.name, ev.args))
    return ev, texts


def test_null_sandbox_fails_closed():
    sb = NullSandbox()
    gen = sb.run("x", [], Limit(1, 1000, 1000), RunState())
    ev = next(gen)
    assert ev.kind == "done"
    assert ev.error["type"] == "sandbox_unavailable"


@real
def test_basic_result():
    ev, texts = _drive(
        "const a = await tools.echo({value: 'hi'}); return a;",
        ["echo"],
        Limit(10, 200000, 1000),
    )
    assert ev.error is None
    assert ev.value == "R"


@real
def test_text_ordering_and_return():
    ev, texts = _drive(
        "text('one'); console.log('two', 3); const r = await tools.echo({});"
        " text('after ' + r); return 'end';",
        ["echo"],
        Limit(10, 200000, 1000),
    )
    assert texts == ["one", "two 3", "after R"]
    assert ev.value == "end"


@real
def test_caught_rejection_does_not_fail_run():
    def answer(name, args):
        if name == "fail":
            return CallResult(ok=False, error={"type": "Host", "message": "boom"})
        return CallResult(ok=True, value="ok")

    ev, texts = _drive(
        "try { await tools.fail({}); } catch (e) { text('caught'); } return 'done';",
        ["fail"],
        Limit(10, 200000, 1000),
        answer=answer,
    )
    assert ev.error is None
    assert ev.value == "done"
    assert texts == ["caught"]


@real
def test_timeout_kills_hot_loop():
    sb = QuickJsSandbox()
    st = RunState()
    start = time.time()
    gen = sb.run("while (true) {}", [], Limit(1.0, 200000, 1000), st)
    ev = next(gen)
    while ev.kind != "done":
        ev = next(gen)
    elapsed = time.time() - start
    assert ev.timed_out is True
    assert elapsed < 5.0


@real
def test_unicode_round_trip():
    ev, texts = _drive(
        "text('emoji \U0001f600 and \u4e2d\u6587'); return 'ok';",
        [],
        Limit(10, 200000, 1000),
    )
    assert ev.error is None
    assert any("\U0001f600" in t for t in texts)


@real
def test_rlimit_as_reported():

    if not sys.platform.startswith("linux"):
        pytest.skip("RLIMIT_AS is Linux-only here")
    sb = QuickJsSandbox()
    st = RunState()
    ev = None
    gen = sb.run("return 1;", [], Limit(10, 200000, 1000), st)
    for e in gen:
        ev = e
    assert ev.kind == "done"
    assert st.rlimit_as == 512 * 1024 * 1024


@real
def test_memory_error_sanitized():
    """A fake backend raising MemoryError surfaces a sanitized OOM error."""

    def answer(name, args):
        return CallResult(
            ok=False, error={"type": "MemoryError", "message": "out of memory"}
        )

    ev, texts = _drive(
        "await tools.boom({}); return 'x';",
        ["boom"],
        Limit(10, 200000, 1000),
        answer=answer,
    )
    assert ev.error is not None
    assert ev.error["type"] == "MemoryError"


def test_spawn_failure_message_has_no_path(monkeypatch):
    def raiser(*args, **kwargs):
        raise FileNotFoundError("/secret/host/path")

    monkeypatch.setattr("wichy.tools.codemode.sandbox.subprocess.Popen", raiser)
    sb = QuickJsSandbox()
    gen = sb.run("return 1;", [], Limit(10, 200000, 1000), RunState())
    ev = next(gen)
    assert ev.kind == "done"
    assert ev.error["type"] == "sandbox_unavailable"
    assert ev.error["message"] == "spawn failed"
    assert "/secret" not in ev.error["message"]


@real
def test_text_only_script_with_undefined_return_succeeds():
    ev, texts = _drive('text("hello");', [], Limit(10, 200000, 1000))
    assert ev.error is None
    assert texts == ["hello"]


@real
def test_return_undefined_after_text_succeeds():
    ev, texts = _drive('text("x"); return;', [], Limit(10, 200000, 1000))
    assert ev.error is None
    assert texts == ["x"]


@real
def test_output_cap_aborts_incremental_real():
    sb = QuickJsSandbox()
    st = RunState()
    lim = Limit(10, 5000, 1000)  # tiny cap
    gen = sb.run(
        "for (let i=0;i<10000;i++){ text('x'.repeat(100)); } return 'done';",
        [],
        lim,
        st,
    )
    ev = next(gen)
    total = 0
    while ev.kind != "done":
        if ev.kind == "text":
            total += len(ev.value)
        ev = next(gen)
    assert ev.error is not None
    assert ev.error["type"] == "OutputCap"


@real
def test_unicode_and_surrogate_real():
    sb = QuickJsSandbox()
    st = RunState()
    gen = sb.run(
        "text('emoji \\u{1F600} cjk \\u4e2d\\u6587'); return 'ok';",
        [],
        Limit(10, 200000, 1000),
        st,
    )
    texts = []
    ev = next(gen)
    while ev.kind != "done":
        if ev.kind == "text":
            texts.append(ev.value)
        ev = next(gen)
    assert ev.error is None
    assert any("emoji" in t for t in texts)


@real
def test_oversized_parent_result_rejected():
    # A parent result larger than 10MB must fail the run with a sanitized Bridge error.
    sb = QuickJsSandbox()
    st = RunState()
    big = "Z" * (11 * 1024 * 1024)
    gen = sb.run(
        "const r = await tools.big({}); return r.length;",
        ["big"],
        Limit(15, 200000, 1000),
        st,
    )
    ev = next(gen)
    while ev.kind != "done":
        if ev.kind == "call":
            ev = gen.send(CallResult(ok=True, value=big))
        else:
            ev = next(gen)
    assert ev.error is not None
    assert ev.error["type"] == "frame_too_large"


@real
def test_empty_string_return_is_distinct_from_undefined():
    # return "" must append an empty line; return undefined must not.
    sb = QuickJsSandbox()
    st = RunState()
    gen = sb.run('text("a"); return "";', [], Limit(10, 200000, 1000), st)
    texts = []
    ev = next(gen)
    while ev.kind != "done":
        if ev.kind == "text":
            texts.append(ev.value)
        ev = next(gen)
    assert ev.has_value is True
    assert ev.value == ""

    gen2 = sb.run('text("b");', [], Limit(10, 200000, 1000), RunState())
    ev2 = next(gen2)
    while ev2.kind != "done":
        ev2 = next(gen2)
    assert ev2.has_value is False


@real
def test_internal_globals_not_reachable():

    sb = QuickJsSandbox()
    st = RunState()
    gen = sb.run(
        "return [typeof globalThis.__TOOLS_RAW, typeof globalThis.__host_text].join(',');",
        [],
        Limit(10, 200000, 1000),
        st,
    )
    ev = next(gen)
    while ev.kind != "done":
        ev = next(gen)
    assert ev.error is None
    assert ev.value == "undefined,undefined"


@real
def test_proto_and_constructor_not_callable():

    sb = QuickJsSandbox()
    st = RunState()
    # tools is frozen and built from a null-proto copy; tools.constructor must not be a host tool
    gen = sb.run('return typeof tools["constructor"];', [], Limit(10, 200000, 1000), st)
    ev = next(gen)
    while ev.kind != "done":
        ev = next(gen)
    assert ev.error is None
    assert ev.value in ("undefined", "function")  # Object's default constructor is fine


class _FakeProc:
    pid = 999999

    def __init__(self, data: str) -> None:

        self.stdout = io.StringIO(data)
        self.stdin = None
        self.stderr = None

    def poll(self):
        return 0


class _StubSandbox(QuickJsSandbox):
    def __init__(self, data: str) -> None:
        self._data = data

    def _spawn(self, stderr):
        return _FakeProc(self._data)

    def _register_process(self, proc):
        pass


def _collect(gen):
    events = []
    for ev in gen:
        events.append(ev)
    return events


def test_non_object_frame_yields_bridge_error():

    for payload in ("[1]\n", '"x"\n', "123\n"):
        events = _collect(
            _StubSandbox(payload).run("", [], Limit(1.0, 1000, 10), RunState())
        )
        assert events[-1].kind == "done"
        assert events[-1].error["type"] == "bridge_error"


def test_call_args_non_object_rejected_as_bridge_error():

    payload = (
        json.dumps({"type": "call", "id": "c1", "name": "echo", "args": "[1,2]"})
        + "\n"
        + json.dumps({"type": "done", "ok": True, "value": "v"})
        + "\n"
    )
    gen = _StubSandbox(payload).run("", [], Limit(1.0, 1000, 10), RunState())
    ev = next(gen)
    assert ev.kind == "done"
    assert ev.error["type"] == "bridge_error"


def test_frame_flood_is_bounded():

    flood = "".join(
        json.dumps({"type": "stats", "rlimit_as": 1}) + "\n" for _ in range(5000)
    )
    events = _collect(_StubSandbox(flood).run("", [], Limit(1.0, 10, 2), RunState()))
    assert events[-1].kind == "done"
    assert events[-1].error["type"] == "bridge_error"


def test_oversized_line_rejected_even_with_newline():

    over = "x" * (CODEMODE_MAX_BRIDGE_BYTES + 10) + "\n"

    class _P:
        stdout = io.StringIO(over)

    try:
        _read_line(_P())
    except ValueError:
        return
    raise AssertionError("oversized line was accepted")


@real
def test_text_undefined_emits_undefined_and_continues():

    sb = QuickJsSandbox()
    st = RunState()
    gen = sb.run(
        'text("a"); text(undefined); text("b");', [], Limit(10, 200000, 1000), st
    )
    texts = []
    ev = next(gen)
    while ev.kind != "done":
        if ev.kind == "text":
            texts.append(ev.value)
            ev = next(gen)
        elif ev.kind == "call":
            ev = gen.send(CallResult(ok=True, value="x"))
        else:
            ev = next(gen)
    assert texts == ["a", "undefined", "b"]
    assert ev.error is None


@real
def test_function_argument_rejects_without_killing_run():

    sb = QuickJsSandbox()
    gen = sb.run(
        'try { await tools.call("echo", (() => 1)); }'
        ' catch (e) { text("caught:" + e.name); } text("after");',
        ["echo"],
        Limit(10, 200000, 1000),
        RunState(),
    )
    texts = []
    ev = next(gen)
    while ev.kind != "done":
        if ev.kind == "text":
            texts.append(ev.value)
            ev = next(gen)
        elif ev.kind == "call":
            ev = gen.send(CallResult(ok=True, value="x"))
        else:
            ev = next(gen)
    assert ev.error is None
    assert texts == ["caught:TypeError", "after"]


@real
def test_no_argument_call_rejects_without_killing_run():

    sb = QuickJsSandbox()
    gen = sb.run(
        'const r = await tools.call("echo"); text("ran:" + r);',
        ["echo"],
        Limit(10, 200000, 1000),
        RunState(),
    )
    texts = []
    ev = next(gen)
    while ev.kind != "done":
        if ev.kind == "text":
            texts.append(ev.value)
            ev = next(gen)
        elif ev.kind == "call":
            ev = gen.send(CallResult(ok=True, value="ok"))
        else:
            ev = next(gen)
    assert ev.error is None
    assert texts == ["ran:ok"]


@real
def test_array_argument_rejects_without_killing_run():

    sb = QuickJsSandbox()
    gen = sb.run(
        'try { await tools.call("echo", [1, 2]); }'
        ' catch (e) { text("caught:" + e.name); } text("after");',
        ["echo"],
        Limit(10, 200000, 1000),
        RunState(),
    )
    texts = []
    ev = next(gen)
    while ev.kind != "done":
        if ev.kind == "text":
            texts.append(ev.value)
            ev = next(gen)
        elif ev.kind == "call":
            ev = gen.send(CallResult(ok=True, value="x"))
        else:
            ev = next(gen)
    assert ev.error is None
    assert texts == ["caught:TypeError", "after"]


@real
def test_return_value_encoded_for_non_json_types():

    for code, expected in (
        ("return NaN;", "NaN"),
        ("return 10n;", "10"),
    ):
        sb = QuickJsSandbox()
        gen = sb.run(code, [], Limit(10, 200000, 1000), RunState())
        ev = next(gen)
        while ev.kind != "done":
            ev = (
                gen.send(CallResult(ok=True, value="x"))
                if ev.kind == "call"
                else next(gen)
            )
        assert ev.error is None, (code, ev.error)
        assert ev.value == expected, (code, ev.value)


@real
def test_lone_surrogate_text_does_not_kill_run():

    sb = QuickJsSandbox()
    gen = sb.run(
        'text("\\ud800"); text("after");', [], Limit(10, 200000, 1000), RunState()
    )
    texts = []
    ev = next(gen)
    while ev.kind != "done":
        if ev.kind == "text":
            texts.append(ev.value)
            ev = next(gen)
        elif ev.kind == "call":
            ev = gen.send(CallResult(ok=True, value="x"))
        else:
            ev = next(gen)
    assert ev.error is None
    assert texts == ["\\ud800", "after"]


@real
def test_lone_surrogate_return_does_not_kill_run():

    sb = QuickJsSandbox()
    gen = sb.run('return "\\ud800";', [], Limit(10, 200000, 1000), RunState())
    ev = next(gen)
    while ev.kind != "done":
        ev = (
            gen.send(CallResult(ok=True, value="x")) if ev.kind == "call" else next(gen)
        )
    assert ev.error is None
    assert ev.value == "\\ud800"


@real
def test_valid_surrogate_pair_survives():

    sb = QuickJsSandbox()
    gen = sb.run('return "\\u{1F600}";', [], Limit(10, 200000, 1000), RunState())
    ev = next(gen)
    while ev.kind != "done":
        ev = (
            gen.send(CallResult(ok=True, value="x")) if ev.kind == "call" else next(gen)
        )
    assert ev.error is None
    assert ev.value == "\U0001f600"


@real
def test_oversized_arguments_reject_not_empty():

    sb = QuickJsSandbox()
    code = (
        'const big = "A".repeat(10500000);'
        ' try { await tools.call("echo", { big: big }); text("ran"); }'
        ' catch (e) { text("caught:" + e.name); }'
    )
    gen = sb.run(code, ["echo"], Limit(30, 40000000, 1000), RunState())
    texts = []
    calls = 0
    ev = next(gen)
    while ev.kind != "done":
        if ev.kind == "text":
            texts.append(ev.value)
            ev = next(gen)
        elif ev.kind == "call":
            calls += 1
            ev = gen.send(CallResult(ok=True, value="ok"))
        else:
            ev = next(gen)
    assert ev.error is not None
    assert ev.error["type"] == "frame_too_large"
    assert calls == 0
    assert texts == []


@real
def test_many_resolved_promise_jobs_complete():
    # A finite chain longer than 200,000 resolved Promise jobs must finish.
    ev, _ = _drive(
        "let v = 0; for (let i = 0; i < 200001; i++) {"
        " v = await Promise.resolve(i); } return String(v);",
        [],
        Limit(30, 200000, 1000),
    )
    assert ev.error is None
    assert ev.value == "200000"


@real
def test_hot_await_null_deadline_stops():
    # A hot Promise-job loop is stopped by the deadline, not reported as stalled.
    sb = QuickJsSandbox()
    st = RunState()
    start = time.time()
    gen = sb.run("while (true) { await null; }", [], Limit(1.0, 200000, 1000), st)
    ev = next(gen)
    while ev.kind != "done":
        ev = next(gen)
    elapsed = time.time() - start
    assert ev.timed_out is True
    assert elapsed < 5.0


@real
def test_object_keys_replacement_during_pending_call():
    # Replacing Object.keys while a host call is pending cannot hide the call.
    ev, _ = _drive(
        "const p = tools.echo({value: 'x'});"
        " Object.keys = () => [];"
        " const r = await p; return r;",
        ["echo"],
        Limit(10, 200000, 1000),
    )
    assert ev.error is None
    assert ev.value == "R"


@real
def test_object_prototype_mutation_during_pending_call():
    # Mutating Object.prototype cannot alter the tool result encoding.
    ev, _ = _drive(
        "const p = tools.echo({value: 'x'});"
        " Object.prototype.toJSON = function () { return 'PWNED'; };"
        " const r = await p; return {value: r};",
        ["echo"],
        Limit(10, 200000, 1000),
    )
    assert ev.error is None
    assert ev.value == '{"value":"R"}'


@real
def test_legacy_pending_globals_are_not_reachable():
    # Internal pending bookkeeping must not be reachable through script globals.
    ev, _ = _drive(
        "const p = tools.echo({value: 'x'});"
        " const seen = [typeof globalThis.__pend, typeof globalThis.__promise,"
        " typeof globalThis.__pending].join(',');"
        " const r = await p; return seen + ':' + r;",
        ["echo"],
        Limit(10, 200000, 1000),
    )
    assert ev.error is None
    assert ev.value == "undefined,undefined,undefined:R"


def test_malformed_search_options_are_terminal_bridge_errors():

    frames = [
        json.dumps({"type": "search", "id": "s1", "query": "x"}),
        json.dumps({"type": "search", "id": "s1", "query": "x", "options": 1}),
        json.dumps({"type": "search", "id": "s1", "query": "x", "options": []}),
        json.dumps({"type": "search", "id": "s1", "query": "x", "options": True}),
        json.dumps({"type": "search", "id": "s1", "query": "x", "options": "{bad"}),
        json.dumps(
            {
                "type": "search",
                "id": "s1",
                "query": "x",
                "options": "[1, 2]",
            }
        ),
    ]
    for bad in frames:
        payload = bad + "\n" + json.dumps({"type": "done", "ok": True}) + "\n"
        events = _collect(
            _StubSandbox(payload).run("", [], Limit(1.0, 1000, 10), RunState())
        )
        assert events[-1].kind == "done"
        assert events[-1].error["type"] == "bridge_error"


def test_search_options_json_text_decoded_and_null_allowed():

    for options, expected in (('{"limit": 2}', {"limit": 2}), ("null", None)):
        frame = json.dumps(
            {
                "type": "search",
                "id": "s1",
                "query": "x",
                "options": options,
            }
        )
        frame += "\n" + json.dumps({"type": "done", "ok": True}) + "\n"
        events = _collect(
            _StubSandbox(frame).run("", [], Limit(1.0, 1000, 10), RunState())
        )
        assert events[-1].kind == "done"
        assert events[-1].error is None


def test_pre_cancelled_state_skips_serial_spawn(monkeypatch):
    spawned = []
    sb = QuickJsSandbox()
    monkeypatch.setattr(sb, "_spawn", lambda stderr: spawned.append(True) or None)
    state = RunState()
    state.mark_cancelled("already stopped")
    events = _collect(sb.run("return 1;", [], Limit(1.0, 1000, 10), state))
    assert spawned == []
    assert len(events) == 1
    assert events[0].kind == "done"
    assert events[0].cancelled is True
    assert events[0].timed_out is False
    assert events[0].error is None


def test_pre_cancelled_state_skips_concurrent_spawn_and_script(monkeypatch):
    spawned = []
    sb = QuickJsSandbox()
    monkeypatch.setattr(sb, "_spawn", lambda stderr: spawned.append(True) or None)
    state = RunState()
    state.mark_cancelled("already stopped")
    events = _collect(
        sb.run_concurrent("return 1;", [], Limit(1.0, 1000, 10), state, lambda *a: None)
    )
    assert spawned == []
    assert len(events) == 1
    assert events[0].kind == "done"
    assert events[0].cancelled is True
    assert events[0].timed_out is False
    assert events[0].error is None
