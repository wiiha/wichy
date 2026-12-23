"""Pure, dependency-free helpers for Code Mode tool metadata.

This module builds JSON-safe description payloads from supplied script
entries. It only uses the standard library and never executes a tool or
performs MCP I/O. ``filter_schema`` is re-exported for compatibility.
"""

from __future__ import annotations

from typing import Any

from wichy.tools.schema import filter_schema

__all__ = ["build_description", "filter_schema"]


def build_description(entry: Any) -> dict[str, Any]:
    """Build a JSON-safe description payload from a script entry.

    ``entry`` is a ``script_entries()`` entry exposing ``script_name`` and a
    ``tool``. The tool must provide ``name``, ``description``,
    ``description_long``, ``metadata_parameters_schema()``, and
    ``metadata_input_schema()``. No tool is executed and no MCP request is
    made.
    """
    tool = entry.tool
    description = tool.description_long or tool.description or ""

    payload: dict[str, Any] = {
        "name": entry.script_name,
        "original_name": tool.name,
        "description": description.strip(),
        "parameters": tool.metadata_parameters_schema(),
    }

    input_schema = tool.metadata_input_schema()
    if input_schema is not None:
        payload["input_schema"] = input_schema

    return payload
