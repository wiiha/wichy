"""Canonical Code Mode script catalog, descriptions, and local search.

Standard-library only. This module owns the canonical ordering, alias
assignment, bounded descriptions, description composition, and search
ranking shared by descriptions, script execution, and the server API.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Iterable, Optional

from wichy.tools.codemode.access import CodeModeAccess, is_script_admitted
from wichy.tools.execution import ExecutionScope

INDEX_BUDGET_BYTES = 8192
SEARCH_QUERY_MAX_BYTES = 200
SEARCH_DEFAULT_LIMIT = 10
SEARCH_MAX_LIMIT = 20
PURPOSE_MAX_CODE_POINTS = 160

_RESERVED_SCRIPT_NAMES = frozenset(
    {
        "call",
        "describe",
        "search",
        "text",
        "console",
        "tools",
        "constructor",
        "__proto__",
        "prototype",
        "globalThis",
        "Object",
        "Function",
        "Array",
        "String",
        "Number",
        "Boolean",
        "Symbol",
        "BigInt",
        "Math",
        "JSON",
        "Date",
        "RegExp",
        "Error",
        "TypeError",
        "RangeError",
        "SyntaxError",
        "ReferenceError",
        "EvalError",
        "URIError",
        "AggregateError",
        "Promise",
        "Map",
        "Set",
        "WeakMap",
        "WeakSet",
        "Proxy",
        "Reflect",
        "ArrayBuffer",
        "SharedArrayBuffer",
        "DataView",
        "Atomics",
        "Int8Array",
        "Uint8Array",
        "Uint8ClampedArray",
        "Int16Array",
        "Uint16Array",
        "Int32Array",
        "Uint32Array",
        "Float32Array",
        "Float64Array",
        "Float16Array",
        "BigInt64Array",
        "BigUint64Array",
        "parseInt",
        "parseFloat",
        "isNaN",
        "isFinite",
        "encodeURI",
        "encodeURIComponent",
        "decodeURI",
        "decodeURIComponent",
        "escape",
        "unescape",
        "eval",
        "undefined",
        "NaN",
        "Infinity",
        "await",
        "break",
        "case",
        "catch",
        "class",
        "const",
        "continue",
        "debugger",
        "default",
        "delete",
        "do",
        "else",
        "enum",
        "export",
        "extends",
        "false",
        "finally",
        "for",
        "function",
        "if",
        "implements",
        "import",
        "in",
        "instanceof",
        "interface",
        "let",
        "new",
        "null",
        "package",
        "private",
        "protected",
        "public",
        "return",
        "static",
        "super",
        "switch",
        "this",
        "throw",
        "true",
        "try",
        "typeof",
        "var",
        "void",
        "while",
        "with",
        "yield",
    }
)
_IDENT_RE = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*$")
_WS_RE = re.compile(r"\s+")

_NO_PURPOSE = "No short description provided."
_ACCESS_LEGEND = (
    "Access legend: YES = directly callable by the LLM and callable from "
    "scripts. ONLY = callable only from scripts run by the agent model, not "
    "through direct LLM calls or API-invoked Code Mode."
)
_DISCOVERY = (
    "Discovery: tools.search(query, options) discovers tools and "
    "tools.describe(name) provides full arguments and schemas. The script "
    "catalog excludes the call, describe, and search helper keys."
)
_SERVER_NOTE = (
    "This server surface exposes YES tools only. Tools available only to "
    "scripts run by an agent model are not callable here."
)
_ONLY_SUFFIX = (
    "available only from scripts run by the agent model, not through direct "
    "LLM tool calls or API-invoked Code Mode."
)


@dataclass(frozen=True)
class CatalogEntry:
    """One immutable entry in the canonical script catalog."""

    tool: Any
    alias: str
    original_name: str
    access: CodeModeAccess
    purpose: str
    schema_key: str


@dataclass(frozen=True)
class DescriptionComposition:
    """Fresh composed Code Mode description and the selected index mode."""

    description: str
    mode: str
    count: int


def normalize_text(value: str) -> str:
    """Collapse each Unicode whitespace run to one stripped ASCII space."""
    return _WS_RE.sub(" ", value).strip()


def bound_purpose(description: Optional[str]) -> str:
    """Return the bounded one-line purpose for a short description."""
    normalized = normalize_text(description or "")
    if not normalized:
        return _NO_PURPOSE
    if len(normalized) > PURPOSE_MAX_CODE_POINTS:
        return normalized[: PURPOSE_MAX_CODE_POINTS - 1] + "..."
    return normalized


def _access_of(tool: Any) -> CodeModeAccess:
    access = getattr(tool, "codemode", CodeModeAccess.NO)
    return access if isinstance(access, CodeModeAccess) else CodeModeAccess.NO


def _schema_key(tool: Any) -> str:
    parameters: Any = None
    input_schema: Any = None
    parameters_fn = getattr(tool, "metadata_parameters_schema", None)
    if callable(parameters_fn):
        try:
            parameters = parameters_fn()
        except Exception:
            parameters = None
    input_fn = getattr(tool, "metadata_input_schema", None)
    if callable(input_fn):
        try:
            input_schema = input_fn()
        except Exception:
            input_schema = None
    return json.dumps(
        {"parameters": parameters, "input_schema": input_schema},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )


def _qualified_type(tool: Any) -> str:
    cls = type(tool)
    return f"{cls.__module__}.{cls.__qualname__}"


def _sort_key(tool: Any, schema_key: str) -> tuple[str, ...]:
    name = str(getattr(tool, "name", ""))
    return (
        name.casefold(),
        name,
        _qualified_type(tool),
        str(getattr(tool, "description", "") or ""),
        str(getattr(tool, "description_long", "") or ""),
        schema_key,
    )


def _access_rank(access: CodeModeAccess) -> int:
    """Canonical duplicate preference: YES before ONLY."""
    return 0 if access is CodeModeAccess.YES else 1


def _admitted(tool: Any, server_execution: bool) -> bool:
    return is_script_admitted(tool, server_execution)


def _scrub_ident(name: str) -> str:
    base = re.sub(r"[^A-Za-z0-9_$]", "_", name) or "tool"
    if not _IDENT_RE.match(base):
        base = "_" + base
    return base


def _assign_aliases(tools: list[Any]) -> list[str]:
    used = set(_RESERVED_SCRIPT_NAMES)
    aliases: dict[int, str] = {}
    for index, tool in enumerate(tools):
        name = str(getattr(tool, "name", ""))
        if _IDENT_RE.match(name) and name not in used:
            used.add(name)
            aliases[index] = name
    result: list[str] = []
    for index, tool in enumerate(tools):
        if index in aliases:
            result.append(aliases[index])
            continue
        base = _scrub_ident(str(getattr(tool, "name", "")))
        alias, suffix = base, 2
        while alias in used:
            alias = f"{base}_{suffix}"
            suffix += 1
        used.add(alias)
        result.append(alias)
    return result


def build_script_catalog(
    final_tools: Iterable[Any], server_execution: bool = False
) -> list[CatalogEntry]:
    """Build the canonical, deduplicated script catalog for a final tool list."""
    groups: dict[tuple[str, ...], tuple[Any, str, str]] = {}
    for tool in list(final_tools):
        if not _admitted(tool, server_execution):
            continue
        purpose = bound_purpose(getattr(tool, "description", "") or "")
        schema_key = _schema_key(tool)
        key = _sort_key(tool, schema_key)
        existing = groups.get(key)
        if existing is None or _access_rank(_access_of(tool)) < _access_rank(
            _access_of(existing[0])
        ):
            groups[key] = (tool, purpose, schema_key)
    unique: list[tuple[Any, str, str, str]] = []
    for key in sorted(groups):
        tool, purpose, schema_key = groups[key]
        unique.append((tool, purpose, schema_key, key[1]))
    aliases = _assign_aliases([tool for tool, _p, _s, _n in unique])
    return [
        CatalogEntry(
            tool=tool,
            alias=aliases[index],
            original_name=name,
            access=_access_of(tool),
            purpose=purpose,
            schema_key=schema_key,
        )
        for index, (tool, purpose, schema_key, name) in enumerate(unique)
    ]


def original_name_routes(entries: list[CatalogEntry]) -> dict[str, CatalogEntry]:
    """Route each original name to the first canonical entry."""
    routes: dict[str, CatalogEntry] = {}
    for entry in entries:
        routes.setdefault(entry.original_name, entry)
    return routes


def _entry_line(entry: CatalogEntry) -> str:
    label = entry.access.value.upper()
    name = entry.alias
    if entry.original_name != entry.alias:
        name += f" (original: {entry.original_name})"
    line = f"- {name} [{label}] {entry.purpose}"
    if entry.access is CodeModeAccess.ONLY:
        line += f" ({_ONLY_SUFFIX})"
    return line


def _full_block(entries: list[CatalogEntry], server_execution: bool) -> str:
    count = len(entries)
    noun = "tool" if count == 1 else "tools"
    lines = [f"Script tool catalog ({count} {noun}):", _ACCESS_LEGEND]
    if server_execution:
        lines.append(_SERVER_NOTE)
    lines.append(_DISCOVERY)
    lines.extend(_entry_line(entry) for entry in entries)
    return "\n".join(lines)


def _search_only_block(count: int, server_execution: bool) -> str:
    lines = [
        f"Script tool catalog ({count} tools): index omitted.",
        _ACCESS_LEGEND,
    ]
    if server_execution:
        lines.append(_SERVER_NOTE)
    lines.append(_DISCOVERY)
    lines.append(
        "The complete index exceeded the 8192-byte budget; no static tool "
        "entries are included. Use tools.search(query, options) for discovery "
        "and tools.describe(name) for arguments and schemas. Absence from "
        "search results does not remove an authorized tool from the runtime "
        "table."
    )
    return "\n".join(lines)


def compose_description(
    provider: Any,
    final_tools: Iterable[Any],
    execution_scope: Optional[ExecutionScope],
) -> DescriptionComposition:
    """Compose a fresh description and index mode from a canonical catalog."""
    server = bool(execution_scope and execution_scope.server_execution)
    entries = build_script_catalog(final_tools, server)
    block = _full_block(entries, server)
    if len(block.encode("utf-8")) <= INDEX_BUDGET_BYTES:
        mode, chosen = "full", block
    else:
        mode = "search"
        chosen = _search_only_block(len(entries), server)
    static = getattr(provider, "description_long", None) or getattr(
        provider, "description", ""
    )
    description = f"{str(static).strip()}\n\n{chosen}" if static else chosen
    return DescriptionComposition(
        description=description, mode=mode, count=len(entries)
    )


def _parse_options(options: Any) -> int:
    if options is None:
        return SEARCH_DEFAULT_LIMIT
    if type(options) is not dict:
        raise ValueError("options must be a plain object")
    if any(key != "limit" for key in options):
        raise ValueError("options supports only 'limit'")
    limit = options.get("limit", SEARCH_DEFAULT_LIMIT)
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ValueError("limit must be an integer")
    if limit < 1 or limit > SEARCH_MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {SEARCH_MAX_LIMIT}")
    return limit


def _rank(entry: CatalogEntry, query: str, query_cf: str) -> Optional[int]:
    alias_cf = entry.alias.casefold()
    original_cf = entry.original_name.casefold()
    if entry.alias == query:
        return 0
    if alias_cf == query_cf:
        return 1
    if alias_cf.startswith(query_cf):
        return 2
    if query_cf in alias_cf:
        return 3
    if original_cf == query_cf:
        return 4
    if original_cf.startswith(query_cf):
        return 5
    if query_cf in original_cf:
        return 6
    if query_cf in entry.purpose.casefold():
        return 7
    return None


def search_catalog(
    entries: list[CatalogEntry], query: Any, options: Any = None
) -> dict[str, Any]:
    """Search the canonical catalog without executing any tool."""
    if not isinstance(query, str):
        raise ValueError("query must be a string")
    normalized = normalize_text(query)
    limit = _parse_options(options)
    exact_aliases = {entry.alias for entry in entries}
    if (
        len(normalized.encode("utf-8")) > SEARCH_QUERY_MAX_BYTES
        and normalized not in exact_aliases
    ):
        raise ValueError(
            f"query exceeds {SEARCH_QUERY_MAX_BYTES} bytes after normalization"
        )
    if not normalized:
        matches = list(entries)
    else:
        query_cf = normalized.casefold()
        ranked: list[tuple[int, int, CatalogEntry]] = []
        for index, entry in enumerate(entries):
            rank = _rank(entry, normalized, query_cf)
            if rank is not None:
                ranked.append((rank, index, entry))
        ranked.sort(key=lambda item: (item[0], item[1]))
        matches = [entry for _rank_value, _index, entry in ranked]
    page = matches[:limit]
    return {
        "query": normalized,
        "total_matches": len(matches),
        "returned": len(page),
        "tools": [
            {
                "alias": entry.alias,
                "original_name": entry.original_name,
                "access": entry.access.value,
                "description": entry.purpose,
            }
            for entry in page
        ],
    }
