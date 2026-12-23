"""Code Mode provider policy for task-agent tool lists."""

from __future__ import annotations

from typing import TYPE_CHECKING, Callable, Iterable

if TYPE_CHECKING:
    from wichy.tools.task.base import TaskAgentDefinitionBase

from wichy.console import user_console
from wichy.tools.base import BaseTool


def remove_codemode_providers(tools: Iterable[BaseTool]) -> list[BaseTool]:
    return [
        tool for tool in tools if getattr(tool, "provides_codemode", False) is not True
    ]


def add_opted_in_codemode(
    tools: Iterable[BaseTool],
    definition: TaskAgentDefinitionBase,
    matches: Callable[[str, Iterable[str]], bool],
) -> list[BaseTool]:
    result = list(tools)
    if not getattr(definition, "enable_codemode", False):
        return result

    from wichy.tools.codemode.config import load as load_codemode_config
    from wichy.tools.codemode.tool import CodeModeTool

    not_tools = getattr(definition, "not_tools", None)
    if not_tools and matches("codemode", not_tools):
        user_console.print(
            f"[yellow]Warning: task agent definition {definition.name} "
            "enables Code Mode but not_tools excludes codemode; no Code Mode "
            "provider was added.[/yellow]"
        )
    elif not load_codemode_config().enabled:
        user_console.print(
            f"[yellow]Warning: task agent definition {definition.name} "
            "enables Code Mode but global codemode.enabled is false; no Code "
            "Mode provider was added.[/yellow]"
        )
    else:
        result.append(CodeModeTool())
    return result


def is_codemode_name(name: str) -> bool:
    return name.strip().lower() == "codemode"
