from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional

from pydantic import Field

from wichy.config import settings
from wichy.console import user_console
from wichy.constants import HIDE_FROM_LLM_PREFIX
from wichy.event_log import log_event
from wichy.event_log.paths import agent_events_path
from wichy.event_log.schema import preview_content
from wichy.helpers.string import strip_thinking_content
from wichy.hooks.context_access import get_active_context
from wichy.tools.base import BaseTool, ParametersModel
from wichy.tools.errors import format_error
from wichy.tools.kill_registry import current_record
from wichy.tools.registry import get_all_tools
from wichy.tool_manager import _matches_tool_patterns
from wichy.tools.task import (
    TASK_AGENT_DEFS,
    TaskAgent,
    TaskAgentDefinitionBase,
    generate_list_from_task_agent_defs,
)


def _read_agent_max_turns_setting(
    settings_obj: Any = None,
) -> Optional[int]:
    """Read ``agent.max_turns`` from YAML settings if present.

    If the value is set but not a positive integer, a warning is printed and
    ``None`` is returned so the task agent falls back to its default behavior.
    """
    if settings_obj is None:
        settings_obj = settings

    try:
        namespace = settings_obj.get_namespace("agent")
    except AttributeError:
        return None

    if "max_turns" not in namespace:
        return None

    value = namespace.max_turns
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        user_console.print(
            f"[yellow]Warning: found settings.agent.max_turns but got {value!r} "
            f"({type(value).__name__}), expected a positive integer. Ignoring it.[/yellow]"
        )
        return None
    return value


class TaskAgentParameters(ParametersModel):
    description: str = Field(
        ...,
        description="A short (3-5 word) description of the task",
    )
    prompt: str = Field(
        ...,
        description="The task for the agent to perform",
    )
    subagent_type: str = Field(
        ...,
        description="The type of specialized agent to use for this task",
    )
    max_turns: Optional[int] = Field(
        None,
        description="Maximum number of agentic turns (one LLM API round-trip per turn; the final turn is tool-free; with max_turns=1 a tool-requesting reply still gets one tool-free wrap-up call).",
        gt=0,
        le=9007199254740991,
    )
    model_str: Optional[str] = Field(
        None,
        description=HIDE_FROM_LLM_PREFIX
        + " What model to use. Should be a reference to a valid backend and model.",
    )

    def info(self) -> str:

        info_parts = []

        info_parts.append(f'type="{self.subagent_type}"')
        info_parts.append(f'description="{self.description}"')

        if self.model_str:
            info_parts.append(f'model="{self.model_str}"')

        return " ".join(info_parts)


class TaskAgentTool(BaseTool):
    name = "task"
    description = "The Task tool launches specialized agents that autonomously handle complex, multi-step tasks like bash operations, codebase exploration, implementation planning, and general-purpose research. Each agent type has specific capabilities and tools available to it."
    parameters_model = TaskAgentParameters
    # Kill machinery: this tool's call record gets the longer backstop
    # grace period, and kills of this call cascade into the spawned
    # task agent (request_stop + kill of its in-flight calls).
    is_task_agent_tool = True
    description_long = (
        """
Launch a new agent to handle complex, multi-step tasks autonomously.

The Task tool launches specialized agents that autonomously handle complex tasks. Each agent type has specific capabilities and tools available to it.

Available agent types and the tools they have access to:
"""
        + generate_list_from_task_agent_defs(TASK_AGENT_DEFS)
        + """
When using the Task tool, you must specify a subagent_type parameter to select which agent type to use.

When NOT to use the Task tool:

- If you want to read a specific file path, use the read_file or glob tool instead of the Task tool, to find the match more quickly
- If you are searching for a specific class definition like "class Foo", use the glob tool instead of the Task tool, to find the match more quickly
- If you are searching for code within a specific file or set of 2-3 files, use the read_file tool instead of the task tool, to find the match more quickly
- Other tasks that are not related to the agent descriptions above

Usage notes:

- Always include a short description (3-5 words) summarizing what the agent will do
- Launch multiple agents concurrently whenever possible, to maximize performance; that is, use multiple Task tool calls in a single message.
- When the agent is done, it will return a single message back to you. The result returned by the agent is not visible to the user. To show the user the result, you should send a text message back to the user with a concise summary of the result.
- Each agent invocation starts fresh and you should provide a detailed task description with all necessary context.
- Provide clear, detailed prompts so the agent can work autonomously and return exactly the information you need.
- The agent's outputs should generally be trusted
- Clearly tell the agent whether you expect it to write code or just to do research (search, file reads, web fetches, etc.), since it is not aware of the user's intent
- If the user specifies that they want you to run agents "in parallel", you MUST send a single message with multiple Task tool use content blocks. For example, if you need to launch both a build-validator agent and a test-runner agent in parallel, send a single message with both tool calls.

Example usage:

<example_agent_descriptions>
"test-runner": use this agent after you are done writing code to run tests
"greeting-responder": use this agent when to respond to user greetings with a friendly joke
</example_agent_descriptions>

<example>
user: "Please write a function that checks if a number is prime"
assistant: Sure let me write a function that checks if a number is prime
assistant: First let me use the Write tool to write a function that checks if a number is prime
assistant: I'm going to use the Write tool to write the following code:
<code>
function isPrime(n) {
  if (n <= 1) return false
  for (let i = 2; i * i <= n; i++) {
    if (n % i === 0) return false
  }
  return true
}
</code>
<commentary>
Since a significant piece of code was written, the task was completed, now use the test-runner agent to run the tests
</commentary>
assistant: Now let me use the test-runner agent to run the tests
assistant: Uses the Task tool to launch the test-runner agent
</example>

<example>
user: "Hello"
<commentary>
Since the user is greeting, use the greeting-responder agent to respond with a friendly joke
</commentary>
assistant: "I'm going to use the Task tool to launch the greeting-responder agent"
</example>
"""
    )

    def execute(self, *args: Any, **kwargs: Any) -> str:
        """run task agent"""
        prompt: str = kwargs["prompt"]
        subagent_type: str = kwargs["subagent_type"]
        max_turns: Optional[int] = kwargs.get("max_turns")
        if max_turns is None:
            max_turns = _read_agent_max_turns_setting()
        model_str: str = kwargs["model_str"]
        all_task_agent_defs: Dict[str, TaskAgentDefinitionBase] = {}
        # "alias" each def by generating the lower case version
        for x in TASK_AGENT_DEFS.values():
            all_task_agent_defs[x.name] = x
            all_task_agent_defs[x.name.lower()] = x

        agent_def = all_task_agent_defs.get(subagent_type, None)
        if not agent_def:
            return format_error(f"task has no subagent_type named {subagent_type}")

        # Get all tools from registry, excluding TaskAgentTool (infinite
        # recursion) and CodeModeTool (task agents never get codemode).
        from wichy.tools.codemode.tool import CodeModeTool

        native_tools = [
            t
            for t in get_all_tools()
            if t is not TaskAgentTool and t is not CodeModeTool
        ]
        tools: list[type[BaseTool] | BaseTool | Callable[[], BaseTool]] = list(
            native_tools
        )

        try:
            from wichy.mcp_host import get_mcp_manager

            proxies = get_mcp_manager().discovered_tools()
            patterns = list(agent_def.tools or []) + list(agent_def.not_tools or [])
            if any(_matches_tool_patterns(p.name, patterns) for p in proxies):
                native_names = {t.name.lower() for t in native_tools}
                seen_proxy_names: set[str] = set()
                for proxy in proxies:
                    key = proxy.name.lower()
                    if key in native_names or key in seen_proxy_names:
                        continue
                    seen_proxy_names.add(key)
                    tools.append(proxy)
        except Exception:
            pass  # a task call must never fail because of MCP

        sa = TaskAgent(
            agent_definition=agent_def,
            prompt=prompt,
            model=model_str,
            all_tools_not_instantiated=tools,
            max_turns=max_turns,
        )

        # Kill-cascade wiring: pre-register the agent so a kill landing during
        # construction still finds it, then attach it to this call's record so
        # killing the `task` call cascades into it.
        record = current_record()
        agent_id = sa.pre_register()
        if record is not None:
            record.attach_task_agent(agent_id)

        root_context = get_active_context()
        session_id = root_context.session_id if root_context is not None else None
        if session_id:
            log_event(
                "task_agent_started",
                {
                    "agent_id": sa.context.custom_suffix,
                    "agent_name": subagent_type,
                    "description": preview_content(kwargs.get("description", "")),
                    "task_context_file": str(sa.context.path),
                    "task_events_file": str(
                        agent_events_path(session_id, sa.context.custom_suffix)
                    ),
                },
                session_id=session_id,
            )
        if root_context is not None:
            root_context.add_log(
                {
                    "event": "task_agent_started",
                    "root_context_file": str(root_context.path),
                    "task_context_file": str(sa.context.path),
                    "task_agent_type": subagent_type,
                    "description": kwargs.get("description", ""),
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
            )

        result: str = sa.run()
        old_result = result
        result = strip_thinking_content(result)
        if result.strip() == "":
            # handles the case of an agent only returning thinking content
            result = old_result
        return result
