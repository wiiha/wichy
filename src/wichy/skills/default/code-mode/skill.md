---
name: code-mode
description: >
  Stop before a second tool call in a row -- run one codemode script that
  chains the calls instead. Reach for it when you would loop the same tool
  over many files, searches, or queries, or when you want to filter and
  combine their results in code before answering. One script replaces the
  whole batch.
metadata:
  tags: [codemode, javascript, tools, batching, workflow, automation]
---

# Code Mode

Code Mode runs one JavaScript script inside an isolated subprocess. The
script can call this agent's own tools and return their combined result.
Use it to replace many single tool calls with one.

## What It Is

`codemode` takes a `code` string. The string is the body of an async
function, so top-level `await` works. Inside the script:

- `tools.<name>(args)` -- call a tool whose name is a valid JS identifier.
- `tools.call("name", args)` -- call any tool by name, including hyphenated names.
- `tools.describe("name")` -- read a tool's metadata without executing it.
- `tools.search("query", options)` -- search the authorized tool catalog. Options may contain only `limit`, from 1 to 20. An empty query pages through the catalog. Search results contain no schemas.
- `text(value)` / `console.log(...)` -- append output. The awaited return
  value is appended last.

Each tool call resolves to that tool's string result. Each description
resolves to an **object**, not a string.

## Two Kinds Of Callable

Do not confuse these. Both are callable inside a script, but they are
discovered differently:

| Kind | Names | How to list them |
|---|---|---|
| **Tools** | whatever opted into Code Mode, plus the `call`, `describe`, and `search` helpers | `Object.keys(tools)` |
| **Harness functions** | `text`, `console.log` | always present; `typeof text === "function"` |

`text` and `console.log` are **not** entries in `tools`. They are function
arguments the harness passes to your script, so `Object.keys(tools)` will
never show them. Treat them as always available.

`call`, `describe`, and `search` **are** keys of `tools`, but they are helper keys, not
tool names. Do not list them as tools. A real tool independently named `call`,
`describe`, `search`, or `text` still has its own alias and remains reachable by its
original name. Verify the harness if unsure:

```javascript
text("text=" + (typeof text) + " console.log=" + (typeof console.log));
```

There is no `done` function. A script ends by returning a value, by falling
off the end after `text(...)` calls, or by throwing. The awaited return value
is appended to the output last.

## When To Use It

Use Code Mode when the work is a loop or a fan-out:

- Read or grep many files, then filter in code.
- Run many DuckDB queries and combine the rows.
- Run several searches or fetches, then pick the best result.
- Inspect data, then branch on it without a second round-trip.

Do not use it for a single tool call. A direct call is simpler and clearer.

## First Step: Discover The Tools

Only tools that opted into Code Mode appear in the table. Do not guess names.

```javascript
text(JSON.stringify(Object.keys(tools)));
```

`call`, `describe`, and `search` are always present as helpers. If they are the only
keys, no tool opted in -- use a direct tool call instead. Filter the helpers
out before deciding the table is empty:

```javascript
const available = Object.keys(tools).filter((n) => !["call", "describe", "search"].includes(n));
text(JSON.stringify(available));
```

When the full catalog exceeds the static index budget, the provider description
omits static entries. Use `tools.search` to discover names and `tools.describe`
to inspect schemas. `Object.keys(tools)` remains authoritative for the current
script surface.

### Searching The Catalog

`tools.search` queries the authorized catalog. The query is at most 200 UTF-8
bytes after normalization. `options` may contain only `limit`, an integer from
1 to 20 with a default of 10. An empty query returns entries in catalog order.

The result has `query`, `total_matches`, `returned`, and `tools` fields. Each
`tools` entry has `alias`, `original_name`, `access`, and `description`. Results
contain no schemas; call `tools.describe` for those.

## Inspecting Tool Metadata

When a task may benefit from an external capability, inspect the callable
names first. When a tool's purpose or arguments are unclear, describe the
relevant tool before writing the rest of the script. Discovery should be
task-relevant; describing every tool before every task is not required. A
suitable tool is preferable to an unnecessary manual workaround.

```javascript
const d = await tools.describe("read_file");
text(JSON.stringify(d));
```

`tools.describe` reads metadata and does not execute the tool. It accepts a
script alias or an original name and resolves to an object with:

| Field | Meaning |
|---|---|
| `name` | The callable script alias. |
| `original_name` | The canonical tool name. |
| `description` | The effective description. |
| `parameters` | The argument schema for the callable tool. |
| `input_schema` | Optional original MCP schema, when available. |

Searches and descriptions are not executed tools: they use no call budget and appear in no
call summary. An unknown or unselected name rejects with `UnknownTool` and the
same `no tool named '<name>'` shape as `tools.call`; there is no available-tool
list.

## Examples

Read several files and return only the ones that mention a term:

`glob` returns a human-readable listing, not bare paths. Line 1 is a
header; every later line is `<n>. <path> (modified: <mtime>)`. Strip both
decorations before you use the path:

```javascript
const paths = (await tools.glob({ pattern: "src/**/*.py", limit: 20 }))
  .split("\n")
  .filter((l) => /^\d+\.\s/.test(l))
  .map((l) => l.replace(/^\d+\.\s+/, "").replace(/\s+\(modified: [\d.]+\)$/, ""));
const hits = [];
for (const p of paths) {
  const body = await tools.read_file({ path: p, limit: 200 });
  if (body.includes("TODO")) hits.push(p);
}
text(hits.join("\n") || "no matches");
```

`read_file` returns `cat -n` text, so every line has a line number and two
spaces before the content. `includes()` and `match()` work; absolute character
offsets do not.

Fan out DuckDB queries and combine results:

```javascript
const tables = await tools.duckdb_schema({});
const rows = [];
for (const q of ["SELECT 1 AS n", "SELECT 2 AS n"]) {
  rows.push(await tools.duckdb_query({ query: q }));
}
text(JSON.stringify({ tables, rows }));
```

## Rules And Limits

- **Access tiers.** `NO` tools allow no script calls. `YES` tools allow direct
  and script calls. `ONLY` tools are available only from scripts run by the
  agent model, not from direct LLM calls or API-invoked Code Mode. Without a
  usable Code Mode provider, `ONLY` tools remain directly callable.
  Server-invoked Code Mode exposes `YES` tools only. Code Mode providers and
  task-agent tools are excluded from nested script calls. Scripts cannot
  recursively spawn task or Code Mode work. Do not rely on a fixed list of
  tools -- it changes between builds and settings.
  Check what is available at runtime. The keys of `tools` are the callable
  *tool* names (it does not include `text` or `console.log`, which are always
  present):

  ```javascript
  const available = Object.keys(tools).filter((n) => !["call", "describe", "search"].includes(n));
  text(JSON.stringify(available));
  ```

  If `available` is empty, no other tool is script-callable in this context.
  A hidden `ONLY` tool requires an agent-model script with a usable provider;
  API-invoked Code Mode cannot call it. A tool whose name is not a JavaScript
  identifier (for example
  `my-server_read-file`) appears under an alias with non-identifier
  characters replaced by `_` (`my_server_read_file`). Its original name still
  works through `tools.call`.
- **No host access.** There is no `require`, filesystem, network, process,
  or timer API. The only globals are `tools`, `text`, and `console`.
  `tools` is frozen -- you cannot add or override entries.
- **Calls run on a worker thread.** Tools that assume the main thread may
  not work.
- **No result offload inside a script.** A nested tool result arrives whole,
  so pass `limit` or `offset` to `read_file` and use `limit` on `glob` to keep
  memory small. `text()` output is bounded by the runtime guard
  (`max_output_chars`, default 200000); the final result is not truncated by
  the tool -- a large result is offloaded like any other tool result.
- **Budget.** Up to 1000 tool calls. `timeout` is clamped to 1..600 s
  (default 120). Keep a loop bounded; a long loop can hit the deadline.
- **Errors.** `tools.call` on an unknown name rejects the Promise.
  `tools.<missing>` is not a function (a `TypeError`). A failing nested
  tool returns its own error string.

## Parallelism, Ordering, And Cancellation

- **Bounded parallelism.** `Promise.all` runs at most `max_concurrent_calls`
  nested calls at once. The default is 4. The value is clamped to 1..16. Set
  it to 1 to run nested calls one at a time.
- **Ordered values, interleaved side effects.** `Promise.all` returns results
  in input order. The calls themselves run concurrently, so their side effects
  (file writes, network requests, database changes) may interleave in any
  order. Do not assume one call finishes before the next one starts.
- **Unawaited calls are cancelled at script completion.** A call started
  without `await` and still pending when the script ends is cancelled when the
  script completes, and its result is discarded. Always await the calls you
  need.
- **Cancellation has a native-blocking limit.** Cancellation and timeout stop
  the script and pending nested calls at the coordination layer. A nested tool
  blocked inside a native call (for example a blocking read or a long
  subprocess wait) may finish that work before it observes the cancellation.
  Treat cancellation as best effort for such calls.

## Enabling It

Code Mode is off by default. Enable it in project or user settings:

```yaml
# .wichy/settings.yaml (project) or ~/.wichy/settings.yaml (user)
codemode:
  enabled: true
  # timeout_seconds: 120      # optional, clamped to 1..600
  # max_output_chars: 200000  # optional
  # max_concurrent_calls: 4   # optional, clamped to 1..16
```

The constructed tool list and description are snapshots. Disabling Code Mode later prevents execution without changing those descriptions. Restart the agent to add the provider after enabling the setting.

Task agents do not use Code Mode by default. A task definition must set
`enable_codemode: true`, and the global setting must also be enabled. Adding
`codemode` to the task's `tools` allowlist does not opt it in. A `not_tools`
exclusion for `codemode` wins. Wichy warns and adds no provider when an opted-in
task has Code Mode disabled globally or excluded by `not_tools`.
