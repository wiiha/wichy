"""Pure, dependency-free helpers for Code Mode tool metadata.

This module builds JSON-safe description payloads from supplied script
entries and filters hidden parameters out of JSON Schema documents. It only
uses the standard library and never executes a tool or performs MCP I/O.
"""

from __future__ import annotations

import copy
from typing import Any

from wichy.constants import HIDE_FROM_LLM_PREFIX


def _is_hidden(schema: Any) -> bool:
    """Whether a property schema is marked hidden from the LLM."""
    return (
        isinstance(schema, dict)
        and isinstance(schema.get("description"), str)
        and schema["description"].startswith(HIDE_FROM_LLM_PREFIX)
    )


def _filter_node(node: Any) -> None:
    """Recursively drop hidden properties from a schema-like node in place."""
    if isinstance(node, dict):
        properties = node.get("properties")
        if isinstance(properties, dict):
            hidden = [
                name
                for name, sub_schema in properties.items()
                if _is_hidden(sub_schema)
            ]
            for name in hidden:
                del properties[name]

            required = node.get("required")
            if hidden and isinstance(required, list):
                hidden_names = set(hidden)
                node["required"] = [
                    name for name in required if name not in hidden_names
                ]

        for value in node.values():
            _filter_node(value)
    elif isinstance(node, list):
        for item in node:
            _filter_node(item)


def filter_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Return a filtered deep copy of ``schema``.

    Every schema object is traversed through mappings and lists, including
    ``$defs``, ``anyOf``, and ``oneOf``. A property whose schema description
    starts with ``HIDE_FROM_LLM_PREFIX`` is removed from its owning
    ``properties`` mapping and its name is removed from that same object's
    ``required`` list. All other keywords are preserved, ``anyOf``/``oneOf``
    are never flattened, and the input is not mutated.
    """
    result = copy.deepcopy(schema)
    _filter_node(result)
    return result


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
