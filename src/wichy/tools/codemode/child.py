"""Code Mode child process.

Standalone: launched as ``sys.executable <abs path to this file>``. It must not
import ``wichy`` -- importing the package runs ``wichy/__init__.py``, which pulls
the whole app. Stdlib plus ``quickjs`` only.

Protocol (JSON lines, UTF-8, one object per line, ``type`` discriminates).

child -> parent:
    {"type": "call", "id": str, "name": str, "args": str}   args is a JSON object string
    {"type": "text", "value": str}
    {"type": "done", "ok": bool, "value": str?, "error": {"type": str, "message": str}?}

parent -> child:
    {"type": "result", "id": str, "ok": bool, "payload": str?, "error": {...}?}
"""

from __future__ import annotations

import json
import re
import sys
from functools import partial
from typing import Any, Callable

# Mirrors CODEMODE_MAX_BRIDGE_BYTES in codemode/config.py; the child cannot import wichy.
_MAX_BRIDGE_BYTES = 10 * 1024 * 1024

_IDENT_RE = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*$")

_PRELUDE = r"""
globalThis.__pend = {};
function __promise(id) {
    return new Promise((res, rej) => { globalThis.__pend[id] = {res, rej}; });
}
"""

# The body runs from `new Function`, so it cannot see this runner's locals or
# the host callables. The outcome leaves through __host_done, never through a
# global the script can write, so a script cannot forge its own result.
_WRAP_HEAD = r"""
globalThis.__run = function(src) {
  "use strict";
  const ht = globalThis.__host_text;
  const hd = globalThis.__host_done;
  const tools = Object.freeze(
    Object.assign(Object.create(null), globalThis.__TOOLS_RAW || {})
  );
  const san = (s) => s.replace(
    /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/g,
    (m) => "\\u" + m.charCodeAt(0).toString(16)
  );
  const enc = (v) => {
    if (typeof v === "string") return san(v);
    if (typeof v === "undefined") return "undefined";
    if (typeof v === "function") return "[function]";
    if (typeof v === "number" && !Number.isFinite(v)) return String(v);
    if (typeof v === "bigint") return String(v);
    let s;
    try { s = JSON.stringify(v); }
    catch (e) { return "[unserialisable: " + ((e && e.message) || e) + "]"; }
    return s === undefined ? san(String(v)) : san(s);
  };
  const text = (v) => ht(enc(v));
  const console = { log: (...xs) => ht(xs.map(enc).join(" ")) };
  delete globalThis.__TOOLS_RAW;
  delete globalThis.__host_text;
  delete globalThis.__host_done;
  for (const k in globalThis) {
    if (k.startsWith("__tool_")) delete globalThis[k];
  }
  let fn;
  try {
    fn = new Function("tools", "text", "console",
      "return (async () => {\"use strict\";\n" + src + "\n})();");
  } catch (e) {
    hd(false, "", false, (e && e.name) ? String(e.name) : "Error",
       (e && e.message !== undefined) ? String(e.message) : String(e));
    return;
  }
  fn(tools, text, console).then(
    (v) => {
      const hv = (v !== undefined && v !== null);
      hd(true, hv ? enc(v) : "", hv, null, null);
    },
    (e) => hd(false, "", false, (e && e.name) ? String(e.name) : "Error",
               (e && e.message !== undefined) ? String(e.message) : String(e))
  );
};
"""


def _scrub(obj: Any) -> Any:
    if isinstance(obj, str):
        return obj.encode("utf-8", "replace").decode("utf-8")
    if isinstance(obj, dict):
        return {_scrub(k): _scrub(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_scrub(v) for v in obj]
    return obj


def _write(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(_scrub(obj), ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _resource_module() -> Any:
    if not sys.platform.startswith("linux"):
        return None
    try:
        import resource

        return resource
    except Exception:
        return None


def _set_memory_limit(limit: int) -> None:
    """Bound the child address space with RLIMIT_AS after imports (Linux only)."""
    resource = _resource_module()
    if resource is None:
        return
    try:
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    except Exception:
        # A failed limit must not stop the run; the parent deadline still holds.
        pass


_COUNTER = {"n": 0}


def _emit_stats() -> None:
    """Report the effective RLIMIT_AS so a test can assert the child bound."""
    res = _resource_module()
    limit = res.getrlimit(res.RLIMIT_AS)[0] if res else None
    _write({"type": "stats", "rlimit_as": limit})


def _next_id() -> str:
    _COUNTER["n"] += 1
    return f"c{_COUNTER['n']}"


def _clip(value: str) -> str:
    """Keep a single frame under the bridge limit so the parent can read it."""
    raw = value.encode("utf-8", "replace")
    if len(raw) <= _MAX_BRIDGE_BYTES - 4096:
        return value
    kept = raw[: _MAX_BRIDGE_BYTES - 4096].decode("utf-8", "ignore")
    return kept + f"\n[truncated: {len(raw)} bytes]"


def _emit_text(v: Any, acc: dict[str, int], max_output: int) -> None:
    # The JS side encodes, but the bridge can still deliver None for a value
    # that JSON cannot represent. Never raise here: an exception inside a host
    # callable surfaces as an opaque quickjs SystemError and kills the run.
    v = "undefined" if v is None else str(v)
    acc["n"] += len(v)
    if acc["n"] > max_output:
        _write(
            {
                "type": "done",
                "ok": False,
                "error": {
                    "type": "OutputCap",
                    "message": f"output exceeded {max_output} chars",
                },
            }
        )
        raise SystemExit(0)
    _write({"type": "text", "value": _clip(v)})


def _emit_call(ctx: Any, name: Any, args: Any) -> Any:
    call_id = _next_id()
    try:
        if hasattr(args, "json"):
            arg_str = args.json()
        elif isinstance(args, dict):
            arg_str = json.dumps(args)
        elif args is None:
            arg_str = "{}"
        else:
            return _rejected(
                ctx,
                "TypeError",
                f"arguments for {str(name)!r} must be an object, got {type(args).__name__}",
            )
        if not isinstance(arg_str, str):
            return _rejected(
                ctx,
                "TypeError",
                f"arguments for {str(name)!r} are not serialisable",
            )
        parsed = json.loads(arg_str)
        if not isinstance(parsed, dict):
            return _rejected(
                ctx,
                "TypeError",
                f"arguments for {str(name)!r} must be an object, got {type(parsed).__name__}",
            )
    except Exception as e:
        return _rejected(
            ctx,
            "TypeError",
            f"arguments for {str(name)!r} are not serialisable: {e}",
        )
    if len(arg_str.encode("utf-8", "replace")) > _MAX_BRIDGE_BYTES - 4096:
        return _rejected(
            ctx,
            "TypeError",
            f"arguments for {str(name)!r} exceed the {_MAX_BRIDGE_BYTES} byte limit",
        )
    _write(
        {
            "type": "call",
            "id": call_id,
            "name": str(name),
            "args": arg_str,
        }
    )
    return ctx.eval(f"__promise({json.dumps(call_id)})")


def _rejected(ctx: Any, etype: str, message: str) -> Any:
    """Reject the pending promise immediately, without a parent round trip."""
    return ctx.eval(
        f"(() => {{ const e = new TypeError({json.dumps(message)});"
        f" e.name = {json.dumps(etype)}; return Promise.reject(e); }})()"
    )


def _build_context(
    quickjs_mod: Any,
    memory_bytes: int,
    emit_text: Callable[[str], None],
    host_done: Callable[[bool, str, bool, Any, Any], None],
) -> Any:
    ctx = quickjs_mod.Context()
    # Do NOT set a time limit: quickjs forbids calling back into Python (the
    # host callables used for every tool call and text) while one is set. The
    # parent's watchdog is the authoritative deadline; it kills the group.
    ctx.set_memory_limit(memory_bytes)
    _emit_stats()
    ctx.eval(_PRELUDE)
    ctx.eval(_WRAP_HEAD)
    ctx.add_callable("__host_text", emit_text)
    ctx.add_callable("__host_done", host_done)
    return ctx


def _expose_tools(ctx: Any, table_names: list[str]) -> None:
    # Expose one host-callable per identifier-safe table name.
    ctx.eval("globalThis.__TOOLS_RAW = Object.create(null);")
    for name in table_names:
        if not _IDENT_RE.match(name) or name in (
            "__proto__",
            "constructor",
            "prototype",
        ):
            continue

        def make(name: str) -> Callable[..., Any]:
            def caller(*args: Any, **_kwargs: Any) -> Any:
                arg0 = args[0] if args else {}
                return _emit_call(ctx, name, arg0)

            return caller

        ctx.add_callable(f"__tool_{name}", make(name))
        ctx.eval(
            f"globalThis.__TOOLS_RAW[{json.dumps(name)}] = globalThis.__tool_{name};"
        )

    def generic_call(name: Any, args: Any = None) -> Any:
        return _emit_call(ctx, name, args)

    ctx.add_callable("__tool_generic", generic_call)
    ctx.eval('globalThis.__TOOLS_RAW["call"] = globalThis.__tool_generic;')
    ctx.eval("Object.freeze(globalThis.__TOOLS_RAW);")


class _Outcome:
    """The script's result, filled by __host_done from inside the run."""

    def __init__(self) -> None:
        self.done = False
        self.ok = False
        self.value = ""
        self.has_value = False
        self.err_type: Any = None
        self.err_msg: Any = None

    def record(
        self, ok: Any, value: Any, has_value: Any, err_type: Any, err_msg: Any
    ) -> None:
        self.done = True
        self.ok = bool(ok)
        self.value = value if isinstance(value, str) else ""
        self.has_value = bool(has_value)
        self.err_type = err_type
        self.err_msg = err_msg


def _main() -> int:
    first = sys.stdin.readline()
    if not first:
        return 2
    try:
        cfg = json.loads(first)
        table_names = list(cfg.get("table", []))
        body = str(cfg.get("code", ""))
        max_output = int(cfg.get("max_output_chars", 200000))
        # 512 MB fallback mirrors CODEMODE_CHILD_MEMORY_BYTES in codemode/config.py;
        # the child cannot import wichy.
        memory_bytes = int(cfg.get("memory_bytes", 512 * 1024 * 1024))
    except Exception as exc:
        _write(
            {
                "type": "done",
                "ok": False,
                "error": {"type": "BadConfig", "message": str(exc)},
            }
        )
        return 0

    try:
        import quickjs
    except Exception as exc:  # pragma: no cover - packaging failure
        _write(
            {
                "type": "done",
                "ok": False,
                "error": {"type": "ImportError", "message": str(exc)},
            }
        )
        return 0

    _set_memory_limit(memory_bytes)

    acc = {"n": 0}
    emit_text = partial(_emit_text, acc=acc, max_output=max_output)
    outcome = _Outcome()

    ctx = _build_context(quickjs, memory_bytes, emit_text, outcome.record)
    _expose_tools(ctx, table_names)

    try:
        ctx.eval(f"globalThis.__run({json.dumps(body)});")
    except Exception as exc:
        _write(
            {
                "type": "done",
                "ok": False,
                "error": {"type": type(exc).__name__, "message": str(exc)},
            }
        )
        return 0

    while True:
        _settle(ctx)
        if outcome.done:
            break
        pending = _pending_ids(ctx)
        if not pending:
            _write(
                {
                    "type": "done",
                    "ok": False,
                    "error": {
                        "type": "Error",
                        "message": "script suspended without a settled result",
                    },
                }
            )
            return 0
        _answer_one(ctx, pending[0])

    if outcome.ok:
        _write(
            {
                "type": "done",
                "ok": True,
                "value": _clip(outcome.value),
                "has_value": outcome.has_value,
            }
        )
    else:
        _write(
            {
                "type": "done",
                "ok": False,
                "error": {
                    "type": str(outcome.err_type or "Error"),
                    "message": _clip(str(outcome.err_msg or "")),
                },
            }
        )
    return 0


def _pending_ids(ctx: Any) -> list[str]:
    try:
        ids: list[str] = json.loads(ctx.eval("JSON.stringify(Object.keys(__pend))"))
        return ids
    except Exception:
        return []


def _settle(ctx: Any) -> None:
    n = 0
    while ctx.execute_pending_job():
        n += 1
        if n > 100000:
            break


def _answer_one(ctx: Any, call_id: str) -> None:
    """Block for one parent frame and resolve its promise."""
    line = sys.stdin.readline(_MAX_BRIDGE_BYTES + 1)
    if (
        line
        and len(line.encode("utf-8", "replace")) > _MAX_BRIDGE_BYTES
        and not line.endswith("\n")
    ):
        _write(
            {
                "type": "done",
                "ok": False,
                "error": {
                    "type": "Bridge",
                    "message": "result message exceeded size limit",
                },
            }
        )
        # Drain the rest of this oversized line so the parent's write can
        # complete and it reads our done frame instead of a broken pipe.
        while not line.endswith("\n"):
            line = sys.stdin.readline(65536)
            if not line:
                break
        raise SystemExit(0)
    if not line:
        raise SystemExit(0)
    frame = json.loads(line)
    if frame.get("type") != "result" or frame.get("id") != call_id:
        # Out-of-order or stray frame: resolve what it names, drop the rest.
        call_id = frame.get("id", call_id)
    key = json.dumps(call_id)
    if frame.get("ok"):
        payload = json.dumps(frame.get("payload", ""))
        ctx.eval(
            f"if (__pend[{key}]) {{ __pend[{key}].res({payload}); "
            f"delete __pend[{key}]; }}"
        )
    else:
        err = frame.get("error") or {}
        etype = json.dumps(str(err.get("type", "Error")))
        msg = json.dumps(str(err.get("message", "")))
        ctx.eval(
            f"if (__pend[{key}]) {{ const e = new Error({msg}); "
            f"e.name = {etype}; __pend[{key}].rej(e); delete __pend[{key}]; }}"
        )
    _settle(ctx)


if __name__ == "__main__":
    sys.exit(_main())
