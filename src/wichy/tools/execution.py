"""Generic tool execution scopes and direct-call resolution."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Generator, NamedTuple, Optional, Protocol


class ExecutionPolicy(Protocol):
    """Minimal policy contract for direct tool exposure."""

    def is_direct_exposed(self, tool: Any, scope: ExecutionScope) -> bool: ...


@dataclass(frozen=True)
class AllowAllPolicy:
    """Generic default policy that exposes every tool directly."""

    def is_direct_exposed(self, tool: Any, scope: ExecutionScope) -> bool:
        return True


@dataclass(frozen=True)
class ExecutionScope:
    """Immutable execution state shared by agents and nested tool calls."""

    tools: tuple[Any, ...]
    policy: Optional[ExecutionPolicy] = None
    server_execution: bool = False
    model: Optional[str] = None


_SCOPE: ContextVar[Optional[ExecutionScope]] = ContextVar(
    "tool_execution_scope", default=None
)
_SERVER_EXECUTION: ContextVar[bool] = ContextVar("tool_server_execution", default=False)


def build_scope(
    tools: Any,
    *,
    policy: Optional[ExecutionPolicy] = None,
    server_execution: bool = False,
    model: Optional[str] = None,
) -> ExecutionScope:
    materialized = tuple(tools)
    if policy is None:
        policy = AllowAllPolicy()
    return ExecutionScope(
        tools=materialized,
        policy=policy,
        server_execution=server_execution,
        model=model,
    )


def require_same_tools(scope: ExecutionScope, tools: Any) -> ExecutionScope:
    """Return ``scope`` if ``tools`` matches its tool identities and order.

    Identity and order are compared; tool equality is not consulted. A
    mismatch raises ``ValueError`` so a captured policy is never silently
    applied to a different tool list.
    """
    materialized = tuple(tools)
    if len(scope.tools) != len(materialized) or any(
        left is not right for left, right in zip(scope.tools, materialized)
    ):
        raise ValueError(
            "execution scope tools must match the final tool list by identity "
            "and order"
        )
    return scope


def child_scope(
    parent: Optional[ExecutionScope],
    tools: Any,
    *,
    policy: Optional[ExecutionPolicy] = None,
    server_execution: bool = False,
    model: Optional[str] = None,
) -> ExecutionScope:
    materialized = tuple(tools)
    if policy is None:
        policy = AllowAllPolicy()
    if model is None and parent is not None:
        model = parent.model
    return ExecutionScope(
        tools=materialized,
        policy=policy,
        server_execution=bool(parent and parent.server_execution) or server_execution,
        model=model,
    )


def current_scope() -> Optional[ExecutionScope]:
    return _SCOPE.get()


def enter_scope(scope: ExecutionScope) -> Any:
    return _SCOPE.set(scope)


def exit_scope(token: Any) -> None:
    _SCOPE.reset(token)


def set_scope(scope: Optional[ExecutionScope]) -> Optional[ExecutionScope]:
    previous = _SCOPE.get()
    _SCOPE.set(scope)
    return previous


def restore_scope(previous: Optional[ExecutionScope]) -> None:
    _SCOPE.set(previous)


@contextmanager
def scope_context(scope: ExecutionScope) -> Generator[None, None, None]:
    token = _SCOPE.set(scope)
    try:
        yield
    finally:
        _SCOPE.reset(token)


def server_execution_active() -> bool:
    if _SERVER_EXECUTION.get():
        return True
    scope = _SCOPE.get()
    return bool(scope and scope.server_execution)


@contextmanager
def server_execution_scope() -> Generator[None, None, None]:
    server_token = _SERVER_EXECUTION.set(True)
    previous = _SCOPE.get()
    scope_token = None
    if previous is not None and not previous.server_execution:
        scope_token = _SCOPE.set(
            ExecutionScope(
                tools=previous.tools,
                policy=previous.policy,
                server_execution=True,
                model=previous.model,
            )
        )
    try:
        yield
    finally:
        if scope_token is not None:
            _SCOPE.reset(scope_token)
        _SERVER_EXECUTION.reset(server_token)


def is_direct_exposed(tool: Any, scope: ExecutionScope) -> bool:
    policy = scope.policy
    if policy is None:
        return True
    return bool(policy.is_direct_exposed(tool, scope))


def direct_tools(scope: ExecutionScope) -> list[Any]:
    return [tool for tool in scope.tools if is_direct_exposed(tool, scope)]


class DirectToolResolution(NamedTuple):
    target: Optional[Any]
    ambiguous: list[Any]


def resolve_direct_tool(
    tools: Any, name: str, scope: ExecutionScope
) -> DirectToolResolution:
    target = None
    case_matches = []
    for tool in tools:
        if name == tool.name:
            target = tool
            break
        if tool.name.lower() == name.lower():
            case_matches.append(tool)
    if target is not None and not is_direct_exposed(target, scope):
        target = None
    case_matches = [tool for tool in case_matches if is_direct_exposed(tool, scope)]
    if target is None and len(case_matches) == 1:
        target = case_matches[0]
    ambiguous = case_matches if target is None and len(case_matches) > 1 else []
    return DirectToolResolution(target, ambiguous)
