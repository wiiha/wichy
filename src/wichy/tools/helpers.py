from __future__ import annotations

from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from collections.abc import Iterable
    from typing import Any

    from wichy.tools.base import BaseTool
    from wichy.tools.execution import ExecutionScope

from wichy.tools.execution import (
    build_scope,
    is_direct_exposed,
    require_same_tools,
)


def get_tool_definitions(
    tools: Iterable[BaseTool],
    scope: Optional[ExecutionScope] = None,
) -> list[dict[str, Any]]:
    """Compose tool definitions for the model from the final tool list.

    The supplied iterable is the authoritative final list; a single-use
    iterable is materialized once. Without an explicit scope, the neutral
    generic allow-all scope is built once from the final list. An explicit
    scope must contain exactly the same tool objects in the same order; a
    mismatch raises ``ValueError`` instead of being silently rebuilt. Each
    exposed tool receives the effective scope through its generic
    scoped-definition hook. Direct definition order is unchanged.
    """
    final_tools = list(tools)
    if scope is None:
        effective = build_scope(final_tools)
    else:
        effective = require_same_tools(scope, final_tools)
    definitions: list[dict[str, Any]] = []
    for tool in final_tools:
        if not is_direct_exposed(tool, effective):
            continue
        definitions.append(tool.to_scoped_function_definition(effective))
    return definitions
