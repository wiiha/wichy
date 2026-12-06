from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable
    from typing import Any

    from wichy.tools.base import BaseTool


def get_tool_definitions(tools: Iterable[BaseTool]) -> list[dict[str, Any]]:
    """Convert tools to function definitions, dropping script-only tools."""
    return [
        tool.to_function_definition() for tool in tools if tool.is_visible_to_model()
    ]
