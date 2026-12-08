"""Leaf definitions for Code Mode access control and the per-call tool table.

Stdlib only. This module must stay import-cheap: it is imported by
``tools/base.py``, ``tools/helpers.py`` and ``agent/core.py``, so it must not
pull in the sandbox, the tool, or anything that imports wichy.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from enum import Enum
from typing import TYPE_CHECKING, Generator, Optional

if TYPE_CHECKING:
    from wichy.tools.base import BaseTool


class CodeModeAccess(Enum):
    """How a tool may be reached from a Code Mode script.

    ``NO``   -- declared to the model and directly callable, but not from a script.
    ``YES``  -- declared, directly callable, and callable from a script.
    ``ONLY`` -- callable only from a script; hidden from the model-facing list.
                When the final tool list has no usable Code Mode provider, it
                falls back to being directly callable.
    """

    NO = "no"
    YES = "yes"
    ONLY = "only"


# Context variables, not thread locals: the values follow an async context as
# well as a thread, and a fresh thread or task starts from the defaults.
_FINAL_TOOLS: ContextVar[Optional[list["BaseTool"]]] = ContextVar(
    "codemode_final_tools", default=None
)
_SERVER_EXECUTION: ContextVar[bool] = ContextVar(
    "codemode_server_execution", default=False
)


def set_final_tools(tools: list["BaseTool"]) -> Optional[list["BaseTool"]]:
    """Record the invoking agent's final tool list for this context.

    Returns the previous value so the caller can restore it in ``finally``.
    """
    previous = _FINAL_TOOLS.get()
    _FINAL_TOOLS.set(list(tools))
    return previous


def restore_final_tools(previous: Optional[list["BaseTool"]]) -> None:
    """Restore a value returned by :func:`set_final_tools`."""
    _FINAL_TOOLS.set(previous)


def get_final_tools() -> Optional[list["BaseTool"]]:
    """Return this context's final tool list, or ``None`` when unset."""
    return _FINAL_TOOLS.get()


@contextmanager
def final_tools_scope(tools: list["BaseTool"]) -> Generator[None, None, None]:
    """Record the tool list for this context for the duration of the block."""
    previous = set_final_tools(tools)
    try:
        yield
    finally:
        restore_final_tools(previous)


def server_execution_active() -> bool:
    """Whether the current context is running a server-invoked tool call."""
    return _SERVER_EXECUTION.get()


@contextmanager
def server_execution_scope() -> Generator[None, None, None]:
    """Mark the block as server execution for the current context.

    Inside this scope a Code Mode script table contains only ``YES`` tools:
    ``ONLY`` is a model-facing control and is never reachable through the API.
    """
    token = _SERVER_EXECUTION.set(True)
    try:
        yield
    finally:
        _SERVER_EXECUTION.reset(token)


def has_usable_codemode(final_tools: list[BaseTool]) -> bool:
    """Whether the final tool list contains a usable Code Mode provider.

    True iff some tool both provides Code Mode and reports itself available.
    """
    return any(tool.provides_codemode and tool.is_available() for tool in final_tools)


def is_direct_exposed(tool: BaseTool, final_tools: list[BaseTool]) -> bool:
    """Whether ``tool`` may be declared to the model and called directly.

    ``NO`` and ``YES`` tools are always exposed. An ``ONLY`` tool is exposed
    only when the final tool list has no usable Code Mode provider, so that an
    agent without Code Mode receives a direct fallback instead of a hidden tool.
    """
    if tool.codemode is not CodeModeAccess.ONLY:
        return True
    return not has_usable_codemode(final_tools)


def script_table(final_tools: list[BaseTool], server_execution: bool) -> list[BaseTool]:
    """Return the tools reachable from a Code Mode script.

    ``YES`` tools are always included. ``ONLY`` tools are included only when
    this is not a server execution, since ``ONLY`` is a model-facing control and
    is never reachable through the API. ``NO`` tools are never included.
    """
    return [
        tool
        for tool in final_tools
        if tool.codemode is CodeModeAccess.YES
        or (tool.codemode is CodeModeAccess.ONLY and not server_execution)
    ]
