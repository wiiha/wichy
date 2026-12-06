"""Leaf definitions for Code Mode access control and the per-call tool table.

Stdlib only. This module must stay import-cheap: it is imported by
``tools/base.py``, ``tools/helpers.py`` and ``agent/core.py``, so it must not
pull in the sandbox, the tool, or anything that imports wichy.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from enum import Enum
from typing import TYPE_CHECKING, Generator, Optional

if TYPE_CHECKING:
    from wichy.tools.base import BaseTool


class CodeModeAccess(Enum):
    """How a tool may be reached from a Code Mode script.

    ``NO``   -- declared to the model and directly callable, but not from a script.
    ``YES``  -- declared, directly callable, and callable from a script.
    ``ONLY`` -- callable only from a script; hidden from the model-facing list.
    """

    NO = "no"
    YES = "yes"
    ONLY = "only"


class _TableState(threading.local):
    def __init__(self) -> None:
        self.tools: Optional[list["BaseTool"]] = None


_STATE = _TableState()


def set_final_tools(tools: list["BaseTool"]) -> Optional[list["BaseTool"]]:
    """Record the invoking agent's final tool list for this thread.

    Returns the previous value so the caller can restore it in ``finally``.
    """
    previous = _STATE.tools
    _STATE.tools = list(tools)
    return previous


def restore_final_tools(previous: Optional[list["BaseTool"]]) -> None:
    """Restore a value returned by :func:`set_final_tools`."""
    _STATE.tools = previous


def get_final_tools() -> Optional[list["BaseTool"]]:
    """Return this thread's final tool list, or ``None`` when unset."""
    return _STATE.tools


@contextmanager
def final_tools_scope(tools: list["BaseTool"]) -> Generator[None, None, None]:
    """Record the tool list for this thread for the duration of the block."""
    previous = set_final_tools(tools)
    try:
        yield
    finally:
        restore_final_tools(previous)
