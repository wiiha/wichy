"""Code Mode child process.

Standalone: launched as ``sys.executable <abs path to this file>``. It must not
import ``wichy`` -- importing the package runs ``wichy/__init__.py``, which pulls
the whole app. Stdlib plus ``quickjs`` only.

Protocol (JSON lines, UTF-8, one object per line, ``type`` discriminates).

child -> parent:
    {"type": "call", "id": str, "name": str, "args": str}   args is a JSON object string
    {"type": "describe", "id": str, "name": str}
    {"type": "search", "id": str, "query": str, "options": str}
    {"type": "text", "value": str}
    {"type": "done", "ok": bool, "value": str?, "error": {"type": str, "message": str}?}

parent -> child:
    {"type": "result", "id": str, "ok": bool, "payload": str?, "error": {...}?}
    {"type": "describe_result", "id": str, "ok": bool, "payload": str?, "error": {...}?}
    {"type": "search_result", "id": str, "ok": bool, "payload": str?, "error": {...}?}

Calls and descriptions share one monotonic ``cN`` id space and one JavaScript
Promise pending map, but they use separate output queues. A call frame consumes
one execution credit until its matching ``result`` settles; a description frame
consumes no credit and its ``describe_result`` settlement never changes credits.
A successful description ``payload`` is JSON metadata text that the child parses
once into a JavaScript object. A successful call ``payload`` is a string.

The bridge is binary and one frame is one JSON object followed by a newline; the
newline counts against the same 10 MiB limit in both directions.
"""

from __future__ import annotations

import json
import re
import sys
import time
from typing import Any, Callable

# Mirrors CODEMODE_MAX_BRIDGE_BYTES in codemode/config.py; the child cannot import wichy.
_MAX_BRIDGE_BYTES = 10 * 1024 * 1024

_IDENT_RE = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*$")

# One private closure owns all pending bookkeeping and the terminal outcome.
# Python only keeps direct quickjs handles to the returned methods. The wrapper
# captures the builtins it needs before the script runs, so replacing
# Object.keys, Object.prototype.toJSON or the host globals cannot affect the
# bridge's own serialization.
_BOOTSTRAP = r"""
globalThis.__CODEMODE_API = (function (maxConcurrentCalls) {
  "use strict";
  const pending = new Map();
  const PromiseCtor = Promise;
  const stringify = JSON.stringify;
  const parse = JSON.parse;
  const mapGet = Map.prototype.get;
  const mapSet = Map.prototype.set;
  const mapDelete = Map.prototype.delete;
  const mapForEach = Map.prototype.forEach;
  const ErrorCtor = Error;
  const TypeErrorCtor = TypeError;
  const StringCtor = String;
  const NumberCtor = Number;
  const numberIsFinite = Number.isFinite;
  const FunctionCtor = Function;
  const ObjectCtor = Object;
  const objectKeys = Object.keys;
  const arrayIsArray = Array.isArray;
  const SetCtor = Set;
  const setAdd = Set.prototype.add;
  const setHas = Set.prototype.has;
  const setDelete = Set.prototype.delete;
  const queuePush = Array.prototype.push;
  const queueShift = Array.prototype.shift;
  const stringReplace = String.prototype.replace;
  const hostText = globalThis.__host_text;
  const reflectApply = Reflect.apply;
  const invoke = (fn, self, ...args) => reflectApply(fn, self, args);
  const arrayMap = Array.prototype.map;
  const arrayJoin = Array.prototype.join;
  const tools = ObjectCtor.freeze(
    ObjectCtor.assign(ObjectCtor.create(null), globalThis.__TOOLS_RAW || {})
  );

  let terminal = null;

  const maxCalls = maxConcurrentCalls > 0 ? maxConcurrentCalls : 4;
  let credits = maxCalls;
  // Calls and descriptions share the pending map and id space but not a
  // queue: a call holds an execution credit until settlement, while a
  // description never consumes a credit.
  const queue = [];
  const describeQueue = [];
  const searchQueue = [];

  const errorName = (e) => {
    try { return (e && e.name) ? StringCtor(e.name) : "Error"; }
    catch (_) { return "Error"; }
  };
  const errorMessage = (e) => {
    try {
      return (e && e.message !== undefined) ? StringCtor(e.message) : StringCtor(e);
    } catch (_) {
      return "Error";
    }
  };
  const finish = (ok, value, hasValue, errType, errMsg) => {
    terminal = {
      ok: !!ok,
      value: typeof value === "string" ? value : "",
      hasValue: !!hasValue,
      error: ok ? null : {
        type: errType === undefined || errType === null ? "Error" : StringCtor(errType),
        message: errMsg === undefined || errMsg === null ? "" : StringCtor(errMsg),
      },
    };
  };

  const sanitize = (s) => invoke(stringReplace,
    s,
    /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/g,
    (m) => "\\u" + m.charCodeAt(0).toString(16)
  );

  // A JSON.stringify that never consults toJSON and never uses Object.keys
  // after the script has had a chance to replace it.
  const safeStringify = (root) => {
    const seen = new SetCtor();
    const walk = (x) => {
      const t = typeof x;
      if (t === "string") return stringify(x);
      if (t === "number") return numberIsFinite(x) ? stringify(x) : "null";
      if (t === "boolean") return x ? "true" : "false";
      if (t === "bigint") {
        throw new TypeErrorCtor("Do not know how to serialize a BigInt");
      }
      if (x === null) return "null";
      if (t === "undefined" || t === "function" || t === "symbol") {
        return undefined;
      }
      if (t === "object") {
        if (invoke(setHas,seen, x)) {
          throw new TypeErrorCtor("Converting circular structure to JSON");
        }
        invoke(setAdd,seen, x);
        let out;
        if (arrayIsArray(x)) {
          let s = "";
          const len = x.length;
          for (let i = 0; i < len; i += 1) {
            const item = walk(x[i]);
            s += (i === 0 ? "" : ",") + (item === undefined ? "null" : item);
          }
          out = "[" + s + "]";
        } else {
          const keys = objectKeys(x);
          let s = "";
          let first = true;
          for (let i = 0; i < keys.length; i += 1) {
            const k = keys[i];
            const item = walk(x[k]);
            if (item === undefined) continue;
            s += (first ? "" : ",") + stringify(k) + ":" + item;
            first = false;
          }
          out = "{" + s + "}";
        }
        invoke(setDelete,seen, x);
        return out;
      }
      return "null";
    };
    return walk(root);
  };

  const enc = (v) => {
    if (typeof v === "string") return sanitize(v);
    if (typeof v === "undefined") return "undefined";
    if (typeof v === "function") return "[function]";
    if (typeof v === "number" && !numberIsFinite(v)) return StringCtor(v);
    if (typeof v === "bigint") return StringCtor(v);
    let s;
    try {
      s = safeStringify(v);
    } catch (e) {
      return "[unserialisable: " + errorMessage(e) + "]";
    }
    return s === undefined ? sanitize(StringCtor(v)) : sanitize(s);
  };

  const text = (v) => hostText(enc(v));
  const console = { log: (...xs) => hostText(invoke(arrayJoin,invoke(arrayMap,xs,enc)," ")) };

  // Remove every controller/host name from the script's global scope. The
  // closure keeps the live references it captured above.
  delete globalThis.__TOOLS_RAW;
  delete globalThis.__host_text;
  for (const k in globalThis) {
    if (k.startsWith("__tool_")) delete globalThis[k];
  }

  return {
    enqueue(id, name, args) {
      const promise = new PromiseCtor((res, rej) => {
        invoke(mapSet,pending, id, {
          res: res, rej: rej, kind: "call", emitted: false,
        });
      });
      invoke(queuePush,queue, { id: id, name: name, args: args });
      return promise;
    },
    enqueueSearch(id, query, options) {
      const promise = new PromiseCtor((res, rej) => {
        invoke(mapSet,pending, id, {
          res: res, rej: rej, kind: "search", emitted: false,
        });
      });
      invoke(queuePush,searchQueue, { id: id, query: query, options: options });
      return promise;
    },
    enqueueDescribe(id, name) {
      const promise = new PromiseCtor((res, rej) => {
        invoke(mapSet,pending, id, {
          res: res, rej: rej, kind: "describe", emitted: false,
        });
      });
      invoke(queuePush,describeQueue, { id: id, name: name });
      return promise;
    },
    takeFrame() {
      while (credits > 0) {
        const item = invoke(queueShift,queue);
        if (item === undefined) return "";
        const entry = invoke(mapGet,pending, item.id);
        if (!entry) continue;
        entry.emitted = true;
        credits -= 1;
        return '{"type":"call","id":' + stringify(item.id) +
          ',"name":' + stringify(item.name) +
          ',"args":' + stringify(item.args) + "}";
      }
      return "";
    },
    takeSearchFrame() {
      while (true) {
        const item = invoke(queueShift,searchQueue);
        if (item === undefined) return "";
        const entry = invoke(mapGet,pending, item.id);
        if (!entry) continue;
        return '{"type":"search","id":' + stringify(item.id) +
          ',"query":' + stringify(item.query) +
          ',"options":' + stringify(item.options) + "}";
      }
    },
    takeDescribeFrame() {
      while (true) {
        const item = invoke(queueShift,describeQueue);
        if (item === undefined) return "";
        const entry = invoke(mapGet,pending, item.id);
        if (!entry) continue;
        return '{"type":"describe","id":' + stringify(item.id) +
          ',"name":' + stringify(item.name) + "}";
      }
    },
    resolve(id, payloadJson) {
      const entry = invoke(mapGet,pending, id);
      if (!entry || entry.kind !== "call") return;
      invoke(mapDelete,pending, id);
      if (entry.emitted) credits += 1;
      entry.res(parse(payloadJson));
    },
    resolveSearch(id, payloadJson) {
      const entry = invoke(mapGet,pending, id);
      if (!entry || entry.kind !== "search") return;
      invoke(mapDelete,pending, id);
      entry.res(parse(payloadJson));
    },
    resolveDescribe(id, payloadJson) {
      const entry = invoke(mapGet,pending, id);
      if (!entry || entry.kind !== "describe") return;
      invoke(mapDelete,pending, id);
      entry.res(parse(payloadJson));
    },
    reject(id, typeJson, messageJson) {
      const entry = invoke(mapGet,pending, id);
      if (!entry) return;
      invoke(mapDelete,pending, id);
      if (entry.kind === "call" && entry.emitted) credits += 1;
      const name = parse(typeJson);
      const message = parse(messageJson);
      const err = name === "TypeError"
        ? new TypeErrorCtor(message)
        : new ErrorCtor(message);
      err.name = name;
      entry.rej(err);
    },
    failed(type, messageJson) {
      const message = parse(messageJson);
      const err = type === "TypeError"
        ? new TypeErrorCtor(message)
        : new ErrorCtor(message);
      err.name = type;
      return PromiseCtor.reject(err);
    },
    pendingIds() {
      let s = "";
      let first = true;
      invoke(mapForEach,pending, (entry, id) => {
        s += (first ? "" : ",") + "[" + stringify(StringCtor(id)) +
          "," + stringify(entry.kind) + "]";
        first = false;
      });
      return "[" + s + "]";
    },
    state() {
      if (!terminal) return '{"done":false}';
      return '{"done":true,"ok":' + (terminal.ok ? "true" : "false") +
        ',"value":' + stringify(terminal.value) +
        ',"has_value":' + (terminal.hasValue ? "true" : "false") +
        ',"error":' + (terminal.error
          ? '{"type":' + stringify(terminal.error.type) +
            ',"message":' + stringify(terminal.error.message) + "}"
          : "null") + "}";
    },
    start(src) {
      let fn;
      try {
        fn = new FunctionCtor(
          "tools",
          "text",
          "console",
          "return (async () => {\"use strict\";\n" + src + "\n})();"
        );
      } catch (e) {
        finish(false, "", false, errorName(e), errorMessage(e));
        return;
      }
      let promise;
      try {
        promise = fn(tools, text, console);
      } catch (e) {
        finish(false, "", false, errorName(e), errorMessage(e));
        return;
      }
      PromiseCtor.resolve(promise).then(
        (v) => {
          const hasValue = v !== undefined && v !== null;
          finish(true, hasValue ? enc(v) : "", hasValue, null, null);
        },
        (e) => finish(false, "", false, errorName(e), errorMessage(e))
      );
    },
  };
})
"""


class _FrameTooLarge(ValueError):
    """A frame did not fit inside the 10 MiB bridge limit."""


class _IncompleteFrame(ValueError):
    """The parent closed the bridge in the middle of a frame."""


class _FrameReader:
    """Read newline-delimited binary frames while never buffering over the limit.

    The newline counts against the limit. A frame of exactly ``limit`` bytes is
    accepted; a frame that needs more is rejected without draining it.
    """

    def __init__(self, stream: Any, limit: int) -> None:
        self._stream = stream
        self._limit = limit
        self._buf = bytearray()

    def read_frame(self) -> bytes | None:
        while True:
            newline = self._buf.find(b"\n")
            if newline >= 0:
                frame_len = newline + 1
                if frame_len > self._limit:
                    raise _FrameTooLarge("bridge frame exceeded size limit")
                frame = bytes(self._buf[:newline])
                del self._buf[:frame_len]
                return frame
            if len(self._buf) >= self._limit:
                # The newline would necessarily make the frame oversized.
                raise _FrameTooLarge("bridge frame exceeded size limit")
            size = self._limit - len(self._buf)
            try:
                chunk = self._stream.read1(size)
            except AttributeError:
                chunk = self._stream.read(size)
            if not chunk:
                if not self._buf:
                    return None
                raise _IncompleteFrame("bridge closed mid-frame")
            self._buf.extend(chunk)


def _json_text(value: Any) -> str:
    """Return ASCII-only JSON text, safe to hand to quickjs as a string."""
    return json.dumps(value, ensure_ascii=True)


def _encode_frame(obj: dict[str, Any]) -> bytes:
    """Serialize one frame once as UTF-8 JSON plus one newline."""
    try:
        text = json.dumps(obj, ensure_ascii=False)
        data = text.encode("utf-8")
    except UnicodeEncodeError:
        text = json.dumps(obj, ensure_ascii=True)
        data = text.encode("utf-8")
    return data + b"\n"


def _write_bytes(data: bytes) -> None:
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()


def _write(obj: dict[str, Any]) -> None:
    """Write one serialized frame, rejecting (not clipping) oversized output."""
    data = _encode_frame(obj)
    if len(data) > _MAX_BRIDGE_BYTES:
        raise _FrameTooLarge("bridge frame exceeded size limit")
    _write_bytes(data)


class _Abort(Exception):
    """Unwind a host callback after a terminal frame has already been written."""


def _emit_error(error_type: str, message: str, *, abort: bool = False) -> None:
    """Write a small terminal error frame without any further host work."""
    message = message.encode("utf-8", "replace").decode("utf-8")
    try:
        _write(
            {
                "type": "done",
                "ok": False,
                "error": {"type": error_type, "message": message},
            }
        )
    except (BrokenPipeError, OSError):
        pass
    if abort:
        raise _Abort()


def _emit_too_large(message: str, *, abort: bool = False) -> None:
    _emit_error("frame_too_large", message, abort=abort)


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


def _emit_stats() -> None:
    """Report the effective RLIMIT_AS so a test can assert the child bound."""
    res = _resource_module()
    limit = res.getrlimit(res.RLIMIT_AS)[0] if res else None
    _write({"type": "stats", "rlimit_as": limit})


_COUNTER = {"n": 0}


def _next_id() -> str:
    _COUNTER["n"] += 1
    return f"c{_COUNTER['n']}"


def _emit_text(value: Any, acc: dict[str, int], max_output: int) -> None:
    """Emit one text frame or abort the run on the output cap/frame limit."""
    try:
        text = "undefined" if value is None else str(value)
    except Exception:
        text = "undefined"
    acc["n"] += len(text)
    if acc["n"] > max_output:
        _emit_error(
            "OutputCap",
            f"output exceeded {max_output} chars",
            abort=True,
        )
    try:
        _write({"type": "text", "value": text})
    except _FrameTooLarge:
        _emit_too_large(
            f"text frame exceeded {_MAX_BRIDGE_BYTES} bytes",
            abort=True,
        )


def _emit_call(api: dict[str, Any], name: Any, args: Any) -> Any:
    """Write one call frame and return the matching pending Promise."""
    call_id = _next_id()
    safe_name = str(name)
    try:
        if hasattr(args, "json"):
            arg_str = args.json()
        elif isinstance(args, dict):
            arg_str = json.dumps(args)
        elif args is None:
            arg_str = "{}"
        else:
            return api["failed"](
                "TypeError",
                _json_text(
                    f"arguments for {safe_name!r} must be an object, "
                    f"got {type(args).__name__}"
                ),
            )
        if not isinstance(arg_str, str):
            return api["failed"](
                "TypeError",
                _json_text(f"arguments for {safe_name!r} are not serialisable"),
            )
        parsed = json.loads(arg_str)
        if not isinstance(parsed, dict):
            return api["failed"](
                "TypeError",
                _json_text(
                    f"arguments for {safe_name!r} must be an object, "
                    f"got {type(parsed).__name__}"
                ),
            )
    except Exception as exc:
        return api["failed"](
            "TypeError",
            _json_text(f"arguments for {safe_name!r} are not serialisable: {exc}"),
        )

    frame = {
        "type": "call",
        "id": call_id,
        "name": safe_name,
        "args": arg_str,
    }
    try:
        data = _encode_frame(frame)
    except (TypeError, ValueError) as exc:
        return api["failed"](
            "TypeError", _json_text(f"arguments for {safe_name!r}: {exc}")
        )
    if len(data) > _MAX_BRIDGE_BYTES:
        _emit_too_large(f"call frame exceeded {_MAX_BRIDGE_BYTES} bytes", abort=True)
        raise AssertionError("unreachable")
    return api["enqueue"](call_id, safe_name, arg_str)


def _emit_describe(api: dict[str, Any], name: Any) -> Any:
    """Write one describe frame and return the matching pending Promise."""
    describe_id = _next_id()
    safe_name = str(name)
    frame = {"type": "describe", "id": describe_id, "name": safe_name}
    try:
        data = _encode_frame(frame)
    except (TypeError, ValueError) as exc:
        return api["failed"](
            "TypeError", _json_text(f"description name for {safe_name!r}: {exc}")
        )
    if len(data) > _MAX_BRIDGE_BYTES:
        _emit_too_large(
            f"describe frame exceeded {_MAX_BRIDGE_BYTES} bytes", abort=True
        )
        raise AssertionError("unreachable")
    return api["enqueueDescribe"](describe_id, safe_name)


def _emit_search(api: dict[str, Any], query: Any, options: Any) -> Any:
    search_id = _next_id()
    if not isinstance(query, str):
        return api["failed"]("TypeError", _json_text("search query must be a string"))
    try:
        if options is None:
            options_text = "null"
        elif hasattr(options, "json"):
            options_text = options.json()
            if not isinstance(options_text, str):
                return api["failed"](
                    "TypeError", _json_text("search options are not serialisable")
                )
        else:
            options_text = json.dumps(options, ensure_ascii=True)
        decoded = json.loads(options_text)
        if decoded is not None and not isinstance(decoded, dict):
            return api["failed"](
                "TypeError", _json_text("search options must be an object or null")
            )
    except Exception as exc:
        return api["failed"](
            "TypeError", _json_text(f"search options are not serialisable: {exc}")
        )
    frame = {"type": "search", "id": search_id, "query": query, "options": options_text}
    try:
        data = _encode_frame(frame)
    except (TypeError, ValueError) as exc:
        return api["failed"]("TypeError", _json_text(f"search query: {exc}"))
    if len(data) > _MAX_BRIDGE_BYTES:
        _emit_too_large(f"search frame exceeded {_MAX_BRIDGE_BYTES} bytes", abort=True)
        raise AssertionError("unreachable")
    return api["enqueueSearch"](search_id, query, options_text)


def _expose_tools(ctx: Any, table_names: list[str], api: dict[str, Any]) -> None:
    ctx.eval("globalThis.__TOOLS_RAW = Object.create(null);")
    for name in table_names:
        if not _IDENT_RE.match(name) or name in (
            "__proto__",
            "constructor",
            "prototype",
        ):
            continue

        def make(tool_name: str = name) -> Callable[..., Any]:
            def caller(*args: Any, **_kwargs: Any) -> Any:
                arg0 = args[0] if args else {}
                return _emit_call(api, tool_name, arg0)

            return caller

        ctx.add_callable(f"__tool_{name}", make())
        ctx.eval(
            f"globalThis.__TOOLS_RAW[{json.dumps(name)}] = "
            f"globalThis.__tool_{name};"
        )

    def generic_call(name: Any, args: Any = None) -> Any:
        return _emit_call(api, name, args)

    def describe(name: Any) -> Any:
        return _emit_describe(api, name)

    def search(query: Any, options: Any = None) -> Any:
        return _emit_search(api, query, options)

    ctx.add_callable("__tool_generic", generic_call)
    ctx.eval('globalThis.__TOOLS_RAW["call"] = globalThis.__tool_generic;')
    # Install the helper in the raw table before it is frozen, so a script
    # cannot replace it and every tool entry stays fixed for the run.
    ctx.add_callable("__tool_describe", describe)
    ctx.eval('globalThis.__TOOLS_RAW["describe"] = globalThis.__tool_describe;')
    ctx.add_callable("__tool_search", search)
    ctx.eval('globalThis.__TOOLS_RAW["search"] = globalThis.__tool_search;')
    ctx.eval("Object.freeze(globalThis.__TOOLS_RAW);")


def _build_api(
    quickjs_mod: Any,
    memory_bytes: int,
    emit_text: Callable[[str], None],
    table_names: list[str],
    max_concurrent_calls: int,
) -> tuple[Any, dict[str, Any]]:
    ctx = quickjs_mod.Context()
    # Do NOT set a time limit: quickjs forbids calling back into Python (the
    # host callables used for every tool call and text) while one is set. The
    # parent's watchdog is the authoritative deadline.
    ctx.set_memory_limit(memory_bytes)
    _emit_stats()
    ctx.add_callable("__host_text", emit_text)

    api: dict[str, Any] = {}
    _expose_tools(ctx, table_names, api)
    ctx.eval(_BOOTSTRAP + f"({int(max_concurrent_calls)});")

    # Keep direct function handles. They stay callable after the global object
    # and every controller handle are deleted below.
    for member in (
        "enqueue",
        "enqueueDescribe",
        "enqueueSearch",
        "takeFrame",
        "takeDescribeFrame",
        "takeSearchFrame",
        "resolve",
        "resolveDescribe",
        "resolveSearch",
        "reject",
        "failed",
        "pendingIds",
        "state",
        "start",
    ):
        api[member] = ctx.eval(f"globalThis.__CODEMODE_API.{member}")
    ctx.eval("delete globalThis.__CODEMODE_API;")
    ctx.eval("delete globalThis.__TOOLS_RAW;")
    ctx.eval("delete globalThis.__host_text;")
    return ctx, api


def _drain(ctx: Any, deadline: float) -> None:
    """Run Promise jobs until none remain, checking the deadline between jobs."""
    while True:
        if time.monotonic() >= deadline:
            # Let the parent watchdog mark the run timed out, then leave. The
            # parent reports the timeout from its own state, not from a frame.
            time.sleep(0.05)
            raise SystemExit(0)
        try:
            has_job = ctx.execute_pending_job()
        except Exception as exc:
            _emit_error(type(exc).__name__, str(exc))
            raise SystemExit(0)
        if not has_job:
            return


def _read_state(api: dict[str, Any]) -> dict[str, Any]:
    try:
        raw = api["state"]()
        state = json.loads(raw) if isinstance(raw, str) else {}
    except Exception:
        return {"done": False}
    return state if isinstance(state, dict) else {"done": False}


def _pending_ids(api: dict[str, Any]) -> dict[str, str]:
    """Return the pending id-to-kind map reported by the child."""
    try:
        raw = api["pendingIds"]()
        pairs = json.loads(raw) if isinstance(raw, str) else []
    except Exception:
        return {}
    if not isinstance(pairs, list):
        return {}
    pending: dict[str, str] = {}
    for pair in pairs:
        if (
            isinstance(pair, (list, tuple))
            and len(pair) == 2
            and isinstance(pair[0], str)
            and isinstance(pair[1], str)
        ):
            pending[pair[0]] = pair[1]
    return pending


def _write_raw_frame(raw: str, label: str) -> None:
    """Write one already-serialized child frame with the shared byte cap."""
    try:
        data = raw.encode("utf-8") + b"\n"
    except UnicodeEncodeError:
        data = raw.encode("utf-8", "replace") + b"\n"
    if len(data) > _MAX_BRIDGE_BYTES:
        _emit_too_large(f"{label} frame exceeded {_MAX_BRIDGE_BYTES} bytes", abort=True)
        raise AssertionError("unreachable")
    try:
        _write_bytes(data)
    except (BrokenPipeError, OSError):
        raise _Abort()


def _emit_ready(api: dict[str, Any]) -> None:
    """Drain the call (credit-bounded) and describe (unbounded) queues.

    Each ``api`` call pops at most one frame, so alternating between the two
    queues keeps both live without either starving the other.
    """
    while True:
        produced = False
        for member, label in (
            ("takeFrame", "call"),
            ("takeDescribeFrame", "describe"),
            ("takeSearchFrame", "search"),
        ):
            try:
                raw = api[member]()
            except Exception as exc:
                _emit_error("bridge_error", str(exc), abort=True)
                raise AssertionError("unreachable")
            if isinstance(raw, str) and raw:
                produced = True
                _write_raw_frame(raw, label)
        if not produced:
            return


_RESULT_KIND = {
    "result": "call",
    "describe_result": "describe",
    "search_result": "search",
}


def _read_matching_result(
    reader: _FrameReader, pending: dict[str, str]
) -> tuple[str, str, bool, str, dict[str, str]]:
    """Read one result for a pending id, discarding unknown/duplicate ids.

    ``pending`` maps each live id to its expected kind. A result frame is
    accepted only when its type matches that kind; a mismatch is terminal.
    Malformed frames and invalid bridge shapes are terminal ``bridge_error``s.
    """
    while True:
        try:
            raw = reader.read_frame()
        except _FrameTooLarge:
            _emit_too_large(
                f"result frame exceeded {_MAX_BRIDGE_BYTES} bytes", abort=True
            )
            raise AssertionError("unreachable")
        except _IncompleteFrame:
            _emit_error("bridge_error", "bridge closed mid-frame", abort=True)
            raise AssertionError("unreachable")
        if raw is None:
            raise SystemExit(0)
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            _emit_error("bridge_error", "result frame is not valid UTF-8", abort=True)
            raise AssertionError("unreachable")
        try:
            frame = json.loads(text)
        except json.JSONDecodeError:
            _emit_error("bridge_error", "malformed result frame", abort=True)
            raise AssertionError("unreachable")
        if not isinstance(frame, dict):
            _emit_error("bridge_error", "non-object result frame", abort=True)
            raise AssertionError("unreachable")
        frame_kind = _RESULT_KIND.get(str(frame.get("type")))
        if frame_kind is None:
            _emit_error(
                "bridge_error",
                "result frame has an invalid or missing result type",
                abort=True,
            )
            raise AssertionError("unreachable")
        call_id = frame.get("id")
        if not isinstance(call_id, str):
            _emit_error("bridge_error", "result frame missing a string id", abort=True)
            raise AssertionError("unreachable")
        if call_id not in pending:
            # Unknown or duplicate id: safely discard it before kind checks.
            continue
        expected_kind = pending[call_id]
        if frame_kind != expected_kind:
            _emit_error(
                "bridge_error",
                f"result kind mismatch for id {call_id}: got {frame_kind}, "
                f"expected {expected_kind}",
                abort=True,
            )
            raise AssertionError("unreachable")
        ok = frame.get("ok")
        if not isinstance(ok, bool):
            _emit_error("bridge_error", "result frame missing a boolean ok", abort=True)
            raise AssertionError("unreachable")
        if ok:
            payload = frame.get("payload", "")
            if not isinstance(payload, str):
                _emit_error(
                    "bridge_error", "result frame has a non-string payload", abort=True
                )
                raise AssertionError("unreachable")
            return call_id, frame_kind, True, payload, {}
        error = frame.get("error") or {}
        if not isinstance(error, dict):
            _emit_error("bridge_error", "result frame has an invalid error", abort=True)
            raise AssertionError("unreachable")
        rendered = {str(k): str(v) for k, v in error.items()}
        return call_id, frame_kind, False, "", rendered


def _emit_done(state: dict[str, Any]) -> None:
    if state.get("ok"):
        try:
            _write(
                {
                    "type": "done",
                    "ok": True,
                    "value": state.get("value", ""),
                    "has_value": bool(state.get("has_value", False)),
                }
            )
        except _FrameTooLarge:
            _emit_too_large(f"done frame exceeded {_MAX_BRIDGE_BYTES} bytes")
        return
    error = state.get("error")
    if not isinstance(error, dict):
        error = {"type": "Error", "message": ""}
    _emit_error(str(error.get("type", "Error")), str(error.get("message", "")))


def _run() -> int:
    reader = _FrameReader(sys.stdin.buffer, _MAX_BRIDGE_BYTES)
    try:
        first = reader.read_frame()
    except (_FrameTooLarge, _IncompleteFrame) as exc:
        _emit_error("bridge_error", str(exc))
        return 0
    if first is None:
        return 2
    try:
        text = first.decode("utf-8")
        cfg = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        _emit_error("bridge_error", f"malformed configuration frame: {exc}")
        return 0
    if not isinstance(cfg, dict):
        _emit_error("bridge_error", "configuration frame is not an object")
        return 0

    table = cfg.get("table", [])
    if not isinstance(table, list) or not all(isinstance(n, str) for n in table):
        _emit_error("bridge_error", "configuration table is not a list of names")
        return 0
    body = cfg.get("code", "")
    if not isinstance(body, str):
        _emit_error("bridge_error", "configuration code is not a string")
        return 0
    try:
        max_output = int(cfg.get("max_output_chars", 200000))
        timeout_seconds = float(cfg.get("timeout_seconds", 30.0))
        # 512 MB fallback mirrors CODEMODE_CHILD_MEMORY_BYTES in
        # codemode/config.py; the child cannot import wichy.
        memory_bytes = int(cfg.get("memory_bytes", 512 * 1024 * 1024))
        max_concurrent_calls = int(cfg.get("max_concurrent_calls", 4))
    except (TypeError, ValueError) as exc:
        _emit_error("bridge_error", f"invalid configuration value: {exc}")
        return 0

    try:
        import quickjs
    except Exception as exc:  # pragma: no cover - packaging failure
        _emit_error("ImportError", str(exc))
        return 0

    _set_memory_limit(memory_bytes)

    acc = {"n": 0}

    def emit_text(value: str) -> None:
        _emit_text(value, acc=acc, max_output=max_output)

    try:
        ctx, api = _build_api(
            quickjs, memory_bytes, emit_text, table, max_concurrent_calls
        )
    except Exception as exc:
        _emit_error("bridge_error", str(exc))
        return 0

    started = time.monotonic()
    deadline = started + max(0.0, timeout_seconds)
    try:
        api["start"](body)
    except _Abort:
        return 0
    except SystemExit:
        raise
    except Exception as exc:
        _emit_error(type(exc).__name__, str(exc))
        return 0

    while True:
        try:
            _drain(ctx, deadline)
        except _Abort:
            return 0
        try:
            _emit_ready(api)
        except _Abort:
            return 0
        state = _read_state(api)
        if state.get("done"):
            _emit_done(state)
            return 0
        pending = _pending_ids(api)
        if not pending:
            _emit_error("Error", "script suspended without a settled result")
            return 0
        try:
            call_id, kind, ok, payload, error = _read_matching_result(reader, pending)
        except _Abort:
            return 0
        try:
            if ok:
                if kind == "describe":
                    api["resolveDescribe"](call_id, payload)
                elif kind == "search":
                    api["resolveSearch"](call_id, payload)
                else:
                    api["resolve"](call_id, _json_text(payload))
            else:
                api["reject"](
                    call_id,
                    _json_text(error.get("type", "Error")),
                    _json_text(error.get("message", "")),
                )
        except _Abort:
            return 0
        except Exception as exc:
            _emit_error("bridge_error", str(exc))
            return 0

    return 0


def _main() -> int:
    try:
        return _run()
    except SystemExit:
        raise
    except _Abort:
        return 0
    except BrokenPipeError:
        return 0
    except Exception as exc:
        try:
            _emit_error("bridge_error", str(exc))
        except Exception:
            pass
        return 0


if __name__ == "__main__":
    sys.exit(_main())
