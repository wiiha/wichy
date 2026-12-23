"""Code Mode access rules.

Generic execution scope mechanics live in ``wichy.tools.execution``. The
imports below keep the established Code Mode API available to callers.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any

from wichy.tools.execution import ExecutionScope
from wichy.tools.execution import build_scope as _build_scope
from wichy.tools.execution import child_scope as _child_scope
from wichy.tools.execution import _SERVER_EXECUTION
from wichy.tools.execution import current_scope, restore_scope, set_scope
from wichy.tools.execution import scope_context
from wichy.tools.execution import server_execution_active, server_execution_scope

__all__ = [
    "CodeModeAccess",
    "CodeModePolicy",
    "ExecutionScope",
    "_SERVER_EXECUTION",
    "build_scope",
    "capture_policy",
    "child_scope",
    "current_scope",
    "final_tools_scope",
    "get_final_tools",
    "has_usable_codemode",
    "is_direct_exposed",
    "is_script_admitted",
    "provider_present_for",
    "restore_final_tools",
    "scope_context",
    "script_table",
    "server_execution_active",
    "server_execution_scope",
    "set_final_tools",
]


def is_direct_exposed(tool: Any, final_tools: Any) -> bool:
    if not isinstance(final_tools, ExecutionScope):
        final_tools = build_scope(final_tools)
    return bool(final_tools.policy.is_direct_exposed(tool, final_tools))


class CodeModeAccess(Enum):
    """How a tool may be reached from a Code Mode script."""

    NO = "no"
    YES = "yes"
    ONLY = "only"


@dataclass(frozen=True)
class CodeModePolicy:
    provider_present: bool

    @classmethod
    def capture(cls, tools: list[Any]) -> "CodeModePolicy":
        return cls(has_usable_codemode(tools))

    def is_direct_exposed(self, tool: Any, scope: ExecutionScope) -> bool:
        access = getattr(tool, "codemode", CodeModeAccess.NO)
        return access is not CodeModeAccess.ONLY or not self.provider_present


def has_usable_codemode(final_tools: list[Any]) -> bool:
    for tool in final_tools:
        if (
            getattr(tool, "provides_codemode", False)
            and getattr(tool, "is_available", lambda: True)()
        ):
            return True
    return False


def capture_policy(tools: Any) -> CodeModePolicy:
    """Capture the current tool-access policy for an agent's final tool list."""
    return CodeModePolicy.capture(list(tools))


def provider_present_for(final_tools: Any) -> bool:
    if isinstance(final_tools, ExecutionScope):
        policy = final_tools.policy
        return bool(getattr(policy, "provider_present", False))
    return has_usable_codemode(list(final_tools))


def build_scope(
    tools: Any,
    *,
    provider_present: bool | None = None,
    server_execution: bool = False,
    model: str | None = None,
) -> ExecutionScope:
    materialized = tuple(tools)
    policy = CodeModePolicy(
        has_usable_codemode(list(materialized))
        if provider_present is None
        else provider_present
    )
    return _build_scope(
        materialized,
        policy=policy,
        server_execution=server_execution,
        model=model,
    )


def child_scope(
    parent: ExecutionScope | None,
    tools: Any,
    *,
    provider_present: bool | None = None,
    server_execution: bool = False,
    model: str | None = None,
) -> ExecutionScope:
    materialized = tuple(tools)
    policy = CodeModePolicy(
        has_usable_codemode(list(materialized))
        if provider_present is None
        else provider_present
    )
    return _child_scope(
        parent,
        materialized,
        policy=policy,
        server_execution=server_execution,
        model=model,
    )


def get_final_tools() -> list[Any] | None:
    scope = current_scope()
    return None if scope is None else list(scope.tools)


def set_final_tools(tools: Any) -> ExecutionScope | None:
    scope = tools if isinstance(tools, ExecutionScope) else build_scope(tools)
    return set_scope(scope)


restore_final_tools = restore_scope


def final_tools_scope(tools: Any) -> Any:
    scope = tools if isinstance(tools, ExecutionScope) else build_scope(tools)
    return scope_context(scope)


def is_script_admitted(tool: Any, server_execution: bool = False) -> bool:
    """Whether ``tool`` belongs in the Code Mode script table."""
    if getattr(tool, "is_task_agent_tool", False):
        return False
    if getattr(tool, "name", None) == "task":
        return False
    if getattr(tool, "provides_codemode", False):
        return False
    access = getattr(tool, "codemode", CodeModeAccess.NO)
    if access is CodeModeAccess.YES:
        return True
    return access is CodeModeAccess.ONLY and not server_execution


def script_table(final_tools: Any, server_execution: bool = False) -> list[Any]:
    if isinstance(final_tools, ExecutionScope):
        tools = list(final_tools.tools)
        server_execution = server_execution or final_tools.server_execution
    else:
        tools = list(final_tools)
    return [tool for tool in tools if is_script_admitted(tool, server_execution)]
