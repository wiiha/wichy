# Support MCP tools in task agents

## Summary

Allow Wichy task-agent definitions to use tools discovered from configured MCP servers. The immediate use case is a read-only `render-ops` task agent that can inspect Render services, deployments, logs, and metrics through Render's remote MCP server.

Currently, MCP tools are available only to the root agent. A task-agent definition containing `tools: render_*` cannot resolve those tools and silently receives none apart from a warning.

This request is about making the existing MCP tool proxies available to task agents, not adding a second MCP configuration mechanism.

## Environment where the limitation was verified

- Installed Wichy version: `0.5.0`
- Installed package: `/opt/wichy/lib/python3.12/site-packages/wichy`
- MCP configuration: `.wichy/mcp_servers.json`
- MCP server name: `render`
- Transport: HTTP / Streamable HTTP
- Render tools appear to the root agent as `render_*` and work correctly.
- The Render API key is read-only and is supplied through `RENDER_API_KEY`; it must never be embedded in configuration or logs.

## Current behavior

### MCP tools are attached only to the root agent

In `wichy/__main__.py` (approximately lines 285–321 in installed 0.5.0):

1. MCP tools are discovered at startup.
2. The resulting `MCPToolProxy` instances are appended to the root agent's tool list.
3. They are not added to Wichy's global tool-class registry.

There is no dynamic discovery/reload after startup.

### Task agents use a different tool pool

In `wichy/tools/task_tool.py` (approximately lines 187–196):

```python
tools = [t for t in get_all_tools() if t is not TaskAgentTool]
```

That registry contains tool **classes**, not the already-discovered MCP proxy instances.

In `wichy/tools/task/base.py` (approximately lines 146 and 170–198):

- `all_tools_not_instantiated` is treated as a collection of classes.
- Every entry is instantiated using `t()`.
- Definition-level `tools` and `not_tools` patterns are applied to the resulting instances.

An `MCPToolProxy` cannot participate in this path because:

- It deliberately has no class-level `name`, so `ToolMeta` does not register it (`wichy/mcp_host/tool_proxy.py`, approximately lines 28–37).
- Its constructor requires `(server_name, client, tool_definition)` and cannot be called with no arguments.
- Its runtime tool name is assigned to the instance as `render_<tool>`.

Consequently, this definition does not work:

```yaml
tools: render_*
```

The definition loader accepts it, but no registry tool matches. `task/base.py` logs that the named tool does not exist.

## Proposed implementation

### 1. Let task agents accept prebuilt tool instances

Extend the task-agent tool pool so it accepts either native tool classes or already-instantiated tools.

Conceptually, in `wichy/tools/task/base.py`:

```python
for tool in all_tools_not_instantiated:
    tools.append(tool() if isinstance(tool, type) else tool)
```

Also update the parameter's type annotation and rename it if worthwhile, for example to `available_tools`. Avoid a broad refactor; the key requirement is that existing native-tool behavior remains unchanged.

### 2. Include discovered MCP proxies in the task-agent candidate pool

In `wichy/tools/task_tool.py`, augment the native registry classes with MCP tool instances before constructing the task agent.

Preferred options, in order:

1. **Reuse the proxies discovered during startup.** Store the discovered tool instances on `MCPManager` and expose them through a read-only method. This avoids duplicate discovery and makes startup and task-agent behavior consistent.
2. If retaining the current discovery lifecycle is simpler, call `discover_all_tools` again using the manager's existing clients. Tool metadata is cached per client, but this creates additional proxy objects and should be tested.

The first option is cleaner. It also gives one authoritative set of MCP proxies for root and task agents.

The candidate pool should continue to exclude `TaskAgentTool`, preventing recursive delegation. Preserve existing collision behavior: native tool names take precedence over MCP names.

Respect `--no-mcp`: when MCP discovery is disabled, the task pool must behave exactly as before.

### 3. Use existing definition filtering

Once MCP instances are in the candidate pool, the existing `tools`/`not_tools` glob filtering in `TaskAgent` should select them by their instance names. No new frontmatter field is required.

Example:

```markdown
---
name: render-ops
description: Inspect Render services, deployments, logs, and metrics
tools: render_get_*,render_list_*,render_query_render_postgres
---

You are a read-only Render operations specialist.

Use the supplied workspace and resource IDs to inspect the requested resources.
Do not reveal secrets or environment-variable values. Return evidence, current
status, errors, and relevant dashboard URLs. You have no mutation tools.
```

This definition belongs in `.wichy/sub_agents/render-ops.md` after the implementation supports it. Agent definitions are loaded at process startup, so adding one requires a restart in the installed version.

## Security model

Tool filtering is a convenience and defense-in-depth measure, not the primary security boundary.

- Keep provider credentials least-privileged. The current Render API key is read-only.
- Explicitly deny MCP mutation tools in specialized definitions where practical.
- Do not pass `render_create_*`, `render_update_*`, `render_trigger_deploy`, `render_approve_blueprint`, cancellation, or run tools to an inspection agent.
- Do not print credentials or secret environment-variable values in agent output.
- Reusing an MCP connection does not create a new authorization boundary: task agents operate with the same provider permissions as the root process.

Consider documenting that root-agent MCP access and task-agent MCP access share the configured server credentials.

## Compatibility requirements

- Existing task-agent definitions must behave identically when no MCP servers are configured.
- Existing native tool-class registration and instantiation must remain unchanged.
- `tools` and `not_tools` must continue to work for native tools and also work for MCP instance names.
- Unknown tool patterns should retain the current warning behavior.
- `--no-mcp` must leave all task agents without MCP tools.
- Root-agent MCP behavior and startup ordering must remain intact.
- No actual provider credentials should be required in unit tests.

## Suggested tests

### Unit tests

1. **Prebuilt instance accepted**
   - Supply a fake `BaseTool` instance alongside a native tool class.
   - Verify the task agent receives both and definition filters can select the instance by name.

2. **MCP tools selected by definition**
   - Use fake discovered proxies named `render_get_service`, `render_list_services`, and `render_create_web_service`.
   - A definition with `tools: render_get_*,render_list_*` receives only the two inspection tools.

3. **Exclusion filtering**
   - Given `render_*` and `not_tools: render_create_*,render_update_*`, verify no mutation tools remain.

4. **No regression without MCP**
   - With no MCP proxies, verify the existing registry-based tool pool and warning behavior are unchanged.

5. **`--no-mcp`**
   - Verify MCP proxies are not added to the task pool when MCP is disabled.

6. **Name collisions**
   - Verify a native tool with the same resolved name retains precedence and no duplicate tool is registered.

7. **Definition reload expectations**
   - If definition loading remains import/startup-time only, verify and document the required restart rather than introducing unrelated reload behavior.

### Integration test with a fake MCP server

Use a local fake HTTP MCP server exposing one read tool and one write tool. Start Wichy with test configuration, create a task-agent definition allowing only the read tool, and verify:

- The root agent can discover the tools.
- The specialized task agent can call the read tool successfully.
- The write tool is absent.
- Tool arguments and results retain their schemas/content through `MCPToolProxy`.

Do not use the real Render account in automated tests.

## Concurrency risk to verify

The installed implementation keeps MCP clients on a process-wide manager and uses an async bridge. Reusing one `fastmcp.Client` across the root agent and concurrent task agents may not be concurrency-safe.

Before enabling parallel MCP-using task agents, either:

- Verify and test concurrent calls through the shared client/bridge, or
- Serialize calls per MCP client, or
- Establish a separate client per task agent if that is the supported lifecycle.

This is the main implementation risk; the filtering change itself is small.

## Definition of done

- A `.wichy/sub_agents/render-ops.md` definition can select `render_get_*` and `render_list_*` and successfully use them.
- Mutation tools are absent from that agent.
- Native task agents behave unchanged with and without MCP configuration.
- Tests cover instance acceptance, filtering, disabled MCP, collisions, and at least one fake-server integration path.
- Concurrent behavior is explicitly tested, serialized, or documented as unsupported.
- Documentation explains that MCP tools are shared dynamically, while agent definitions constrain which tools each agent receives.

## Non-goals

- Do not create a second MCP configuration format for task agents.
- Do not embed credentials in agent-definition files.
- Do not patch files in `/opt/wichy` as the long-term solution; implement this in the Wichy source repository.
- Do not add a Render-specific code path. The mechanism should work for any configured MCP server.
- Do not build automatic deployment/mutation agents as part of this change.
