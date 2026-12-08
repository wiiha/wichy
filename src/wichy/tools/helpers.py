from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable
    from typing import Any

    from wichy.tools.base import BaseTool


def get_tool_definitions(tools: Iterable[BaseTool]) -> list[dict[str, Any]]:
    """Compose tool definitions for the model from the final tool list.

    The supplied iterable is the authoritative final list; a single-use
    iterable is materialized once. ``ONLY`` tools are dropped unless no usable
    Code Mode provider exists, in which case they fall back to being exposed.
    """
    from wichy.tools.codemode.access import is_direct_exposed

    final_tools = list(tools)
    return [
        tool.to_function_definition()
        for tool in final_tools
        if is_direct_exposed(tool, final_tools)
    ]
