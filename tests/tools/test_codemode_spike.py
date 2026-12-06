"""Step-zero spike: prove the quickjs binding supports the Code Mode loop.

This test is skip-by-default. It runs only when ``WICHY_CODEMODE_REAL=1`` is set
and the ``quickjs`` binding is installed (``make test-codemode-real``). It exists
to gate the design: if the binding cannot suspend across several host-resolved
awaits, catch a rejection, and resume on a microtask pump, the whole subprocess
backend is wrong and work stops.

It asserts the exact mechanism the production sandbox will use: the host stores
one resolver per pending call, resolves them in whatever order the script
requests, and drains ``execute_pending_job()`` until it returns False. A
microtask scheduled by a resolved Promise fires inside that drain, which is how
the next ``await`` gets a chance to start.
"""

import os

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("WICHY_CODEMODE_REAL") != "1",
    reason="spike is skip-by-default; set WICHY_CODEMODE_REAL=1 and install quickjs",
)


def _build_context():
    import quickjs

    ctx = quickjs.Context()
    ctx.eval("""
        globalThis.__pend = {};
        globalThis.__done = undefined;
        globalThis.__error = undefined;
        function __promise(id) {
            return new Promise((res, rej) => { globalThis.__pend[id] = {res, rej}; });
        }
        """)
    return ctx


def _drain(ctx):
    jobs = 0
    while ctx.execute_pending_job():
        jobs += 1
        if jobs > 10000:
            raise AssertionError("microtask pump did not settle")
    return jobs


def test_multi_suspension_caught_rejection_and_final_value():
    ctx = _build_context()
    calls = []

    def host_call(name):
        idx = len(calls)
        calls.append(name)
        return ctx.eval(f"__promise({idx})")

    ctx.add_callable("__host_call", host_call)

    ctx.eval("""
        (async () => {
            const a = await __host_call("x");
            const b = await __host_call("y");
            try {
                await __host_call("fail");
            } catch (e) {
                globalThis.__caught = String(e);
            }
            return a + b;
        })().then(
            (v) => { globalThis.__done = v; },
            (e) => { globalThis.__error = String(e); },
        );
        """)

    # Only the first call has started before any host work.
    assert calls == ["x"]

    ctx.eval("globalThis.__pend[0].res(10)")
    _drain(ctx)
    # Resolving x let the script proceed to y.
    assert calls == ["x", "y"]

    ctx.eval("globalThis.__pend[1].res(11)")
    _drain(ctx)
    # Resolving y let the script proceed to the failing call.
    assert calls == ["x", "y", "fail"]

    ctx.eval("globalThis.__pend[2].rej(new Error('boom'))")
    _drain(ctx)

    # The rejection was caught inside the script, not by the outer promise.
    assert ctx.eval("globalThis.__caught") == "Error: boom"
    assert ctx.eval("globalThis.__error") is None
    # a + b survived both suspensions.
    assert ctx.eval("globalThis.__done") == 21


def test_time_limit_interrupts_a_hot_loop():
    """The child must be able to stop a runaway script, not only SIGKILL it."""
    import quickjs

    ctx = quickjs.Context()
    ctx.set_time_limit(0.5)
    with pytest.raises(quickjs.JSException):
        ctx.eval("while (true) {}")
