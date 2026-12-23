"""Pure unit contracts for canonical Code Mode discovery."""

from __future__ import annotations

import json
from typing import Any, Optional

from wichy.tools.codemode.access import CodeModeAccess, build_scope
from wichy.tools.codemode.discovery import (
    INDEX_BUDGET_BYTES,
    CatalogEntry,
    bound_purpose,
    build_script_catalog,
    compose_description,
    normalize_text,
    original_name_routes,
)


class _Tool:
    codemode = CodeModeAccess.YES
    description = "short description"
    description_long: Optional[str] = None
    is_task_agent_tool = False
    provides_codemode = False

    def __init__(
        self,
        name: str,
        description: Optional[str] = None,
        *,
        access: CodeModeAccess = CodeModeAccess.YES,
        parameters: Optional[dict[str, Any]] = None,
        input_schema: Optional[dict[str, Any]] = None,
        description_long: Optional[str] = None,
    ) -> None:
        self.name = name
        self.codemode = access
        if description is not None:
            self.description = description
        if description_long is not None:
            self.description_long = description_long
        self._parameters = parameters
        self._input_schema = input_schema

    def metadata_parameters_schema(self) -> dict[str, Any]:
        return {} if self._parameters is None else self._parameters

    def metadata_input_schema(self) -> Optional[dict[str, Any]]:
        return self._input_schema


class _OtherTool(_Tool):
    pass


class _TaskLike(_Tool):
    is_task_agent_tool = True


class _ProviderLike(_Tool):
    provides_codemode = True


class _Provider:
    description = "provider static"
    description_long = "provider static long"

    def __init__(self, long: Optional[str] = None) -> None:
        if long is not None:
            self.description_long = long


def _names(entries: list[CatalogEntry]) -> list[str]:
    return [entry.alias for entry in entries]


def _by_alias(entries: list[CatalogEntry]) -> dict[str, CatalogEntry]:
    return {entry.alias: entry for entry in entries}


def test_canonical_admission_yes_only_and_server_exclusion():
    yes = _Tool("yes")
    only = _Tool("only", access=CodeModeAccess.ONLY)
    no = _Tool("no", access=CodeModeAccess.NO)
    task = _Tool("task")
    task_like = _TaskLike("task_like")
    provider = _ProviderLike("codemode")

    model = build_script_catalog([no, provider, only, task, yes, task_like])
    server = build_script_catalog([no, provider, only, task, yes, task_like], True)

    assert _names(model) == ["only", "yes"]
    assert _names(server) == ["yes"]
    assert {e.access for e in model} == {CodeModeAccess.ONLY, CodeModeAccess.YES}
    assert all(e.access is CodeModeAccess.YES for e in server)


def test_canonical_ordering_and_identical_duplicate_collapse():
    tools = [
        _Tool("Beta", "b"),
        _Tool("alpha", "a"),
        _Tool("beta", "b2"),
        _Tool("alpha", "a"),
    ]
    entries = build_script_catalog(tools)
    assert _names(entries) == ["alpha", "Beta", "beta"]
    assert len(entries) == 3


def test_distinguishable_same_name_entries_keep_separate_aliases_and_first_route():
    first = _Tool("same", "first", parameters={"a": 1})
    second = _OtherTool("same", "second", parameters={"a": 2})
    third = _OtherTool("same", "first", parameters={"a": 1})

    entries = build_script_catalog([first, second, third])
    aliases = _names(entries)
    assert len(aliases) == len(set(aliases)) == 3
    # Canonical order controls which entry owns the unsuffixed base alias and
    # the original-name route; no particular input object is privileged.
    routes = original_name_routes(entries)
    assert routes["same"] is entries[0]
    assert entries[0].alias == "same"
    assert all(alias != "same" for alias in aliases[1:])


def test_schema_key_controls_canonical_order_and_is_registry_independent():
    one = _Tool("same", "d", parameters={"z": 1, "a": 2})
    two = _OtherTool("same", "d", parameters={"a": 2, "z": 1})
    three = _OtherTool("same", "d", parameters={"a": 3})
    forward = build_script_catalog([one, two, three])
    reverse = build_script_catalog([three, two, one])
    assert [(e.alias, e.original_name, e.schema_key) for e in forward] == [
        (e.alias, e.original_name, e.schema_key) for e in reverse
    ]
    assert forward[0].schema_key == json.dumps(
        {"parameters": {"a": 2, "z": 1}, "input_schema": None},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def test_reserved_javascript_and_helper_names_receive_aliases():
    reserved = ["call", "describe", "search", "text", "console", "tools"]
    globals_ = ["Object", "Promise", "globalThis", "constructor", "__proto__"]
    bad = ["dash-name", "1digit", ""]
    tools = [_Tool(name) for name in reserved + globals_ + bad]
    entries = build_script_catalog(tools)
    aliases = _names(entries)
    assert len(aliases) == len(tools)
    assert len(aliases) == len(set(aliases))
    for forbidden in reserved + globals_:
        assert forbidden not in aliases
    for entry in entries:
        assert entry.alias.isidentifier()


def test_duplicate_invalid_names_get_distinct_aliases():
    entries = build_script_catalog(
        [_Tool("a-b", "one"), _Tool("a-b", "two"), _Tool("a_b", "direct")]
    )
    aliases = _names(entries)
    assert len(aliases) == len(set(aliases)) == 3
    assert "a_b" in aliases

    identical = build_script_catalog([_Tool("a-b", "same"), _Tool("a-b", "same")])
    assert len(identical) == 1


def test_purpose_normalization_clipping_and_empty_fallback():
    assert normalize_text("  a\u2003b\tc\n\u00a0d  ") == "a b c d"
    assert bound_purpose("  ") == "No short description provided."
    assert bound_purpose(None) == "No short description provided."
    exact = "é" * 160
    assert bound_purpose(exact) == exact
    longer = "é" * 161
    clipped = bound_purpose(longer)
    assert len(clipped) == 162
    assert clipped == "é" * 159 + "..."
    # Clipping happens in code points, not UTF-8 bytes.
    assert len(clipped.encode("utf-8")) > 160


def _index_block(provider: _Provider, composition: Any) -> str:
    static = str(provider.description_long or provider.description).strip()
    prefix = f"{static}\n\n"
    assert composition.description.startswith(prefix)
    return composition.description[len(prefix) :]


def test_utf8_budget_exactly_8192_full_and_8193_search_only_atomic():
    provider = _Provider()
    static = str(provider.description_long)
    base = compose_description(provider, [], None)
    assert base.mode == "full"
    assert base.count == 0
    assert "Script tool catalog (0 tools):" in base.description

    # A 160-code-point multibyte purpose is 320 UTF-8 bytes and is not clipped.
    purpose = "é" * 160
    seed = compose_description(provider, [_Tool("a", purpose)], None)
    assert seed.mode == "full"
    seed_block = _index_block(provider, seed)
    assert "Script tool catalog (1 tool):" in seed_block
    assert "Access legend:" in seed_block
    assert "Discovery: tools.search" in seed_block
    assert static not in seed_block

    # Grow only the ASCII alias so the composed block is exactly 8192 bytes.
    name_len = 1 + INDEX_BUDGET_BYTES - len(seed_block.encode("utf-8"))
    name = "a" * name_len
    full = compose_description(provider, [_Tool(name, purpose)], None)
    full_block = _index_block(provider, full)
    assert full.mode == "full"
    assert full.count == 1
    assert len(full_block.encode("utf-8")) == INDEX_BUDGET_BYTES
    assert "Script tool catalog (1 tool):" in full_block
    assert "Access legend:" in full_block
    assert "Discovery: tools.search" in full_block
    assert f"- {name} [YES] {purpose}" in full_block
    assert full.description == f"{static}\n\n{full_block}"

    # One additional ASCII byte must switch atomically to search-only mode.
    over_name = name + "a"
    over = compose_description(provider, [_Tool(over_name, purpose)], None)
    over_block = _index_block(provider, over)
    assert len(full_block.encode("utf-8")) + 1 == INDEX_BUDGET_BYTES + 1
    assert over.mode == "search"
    assert over.count == 1
    assert over_name not in over.description
    assert "Script tool catalog (1 tools): index omitted." in over_block
    assert "Access legend:" in over_block
    assert "Discovery: tools.search" in over_block
    assert "8192-byte budget" in over_block


def test_multibyte_boundary_uses_utf8_bytes_and_empty_is_full():
    provider = _Provider()
    # A multibyte name contributes more bytes than code points.
    tools = [_Tool("é" * 120, "p" * 10)]
    desc = compose_description(provider, tools, None)
    assert desc.mode in {"full", "search"}
    if desc.mode == "search":
        assert ("é" * 120) not in desc.description
        assert "index omitted" in desc.description
    empty = compose_description(provider, [], None)
    assert empty.mode == "full"
    assert empty.count == 0


def test_composition_is_fresh_and_does_not_mutate_provider_or_tools():
    provider = _Provider("static long")
    tool = _Tool("one", "purpose", description_long="keep")
    before_provider = (provider.description, provider.description_long)
    before_tool = (tool.description, tool.description_long)
    first = compose_description(provider, [tool], None)
    second = compose_description(provider, [tool], None)
    assert first.description == second.description
    assert first is not second
    assert (provider.description, provider.description_long) == before_provider
    assert (tool.description, tool.description_long) == before_tool


def test_server_composition_yes_only_count_and_exact_non_disclosure_note():
    yes = _Tool("yes", "ok")
    only = _Tool("only", "hidden", access=CodeModeAccess.ONLY)
    scope = build_scope(tools=(yes, only), provider_present=True, server_execution=True)
    server = compose_description(_Provider(), [yes, only], scope)
    model = compose_description(_Provider(), [yes, only], None)

    note = (
        "This server surface exposes YES tools only. Tools available only to "
        "scripts run by an agent model are not callable here."
    )
    assert note in server.description
    assert "Script tool catalog (1 tool):" in server.description
    assert server.count == 1
    assert "- yes [YES] ok" in server.description
    # No tool entry for the ONLY tool is disclosed by name or access label.
    assert "- only" not in server.description
    assert "[ONLY]" not in server.description
    assert "hidden" not in server.description
    assert note not in model.description
    assert model.count == 2
    assert "Script tool catalog (2 tools):" in model.description
    assert "[ONLY]" in model.description
    assert "- only [ONLY] hidden" in model.description


def test_search_only_server_block_retains_server_note_and_yes_count():
    yes = [_Tool(f"yes_{i:03d}", "p" * 160) for i in range(80)]
    only = _Tool("only_tool", "hidden", access=CodeModeAccess.ONLY)
    tools = [*yes, only]
    scope = build_scope(
        tools=tuple(tools), provider_present=True, server_execution=True
    )
    desc = compose_description(_Provider(), tools, scope)
    assert desc.mode == "search"
    assert f"Script tool catalog ({len(yes)} tools): index omitted." in desc.description
    assert "This server surface exposes YES tools only." in desc.description
    assert "only_tool" not in desc.description
    assert "Access legend:" in desc.description
    assert "tools.search" in desc.description
    assert len(desc.description.encode("utf-8")) < INDEX_BUDGET_BYTES + 1000


def test_access_only_duplicate_prefers_yes_and_is_order_independent():
    class _A(_Tool):
        pass

    only = _A("same", "same description", access=CodeModeAccess.ONLY)
    yes = _A("same", "same description", access=CodeModeAccess.YES)
    forward = build_script_catalog([only, yes])
    reverse = build_script_catalog([yes, only])

    for entries in (forward, reverse):
        assert len(entries) == 1
        assert entries[0].access is CodeModeAccess.YES
        assert entries[0].tool is yes
        assert entries[0].alias == "same"
        assert entries[0].original_name == "same"
        routes = original_name_routes(entries)
        assert routes == {"same": entries[0]}

    provider = _Provider()
    forward_composition = compose_description(provider, [only, yes], None)
    reverse_composition = compose_description(provider, [yes, only], None)
    assert forward_composition.count == reverse_composition.count == 1
    assert forward_composition.description.encode(
        "utf-8"
    ) == reverse_composition.description.encode("utf-8")


def test_reversed_registry_mcp_discovery_is_byte_identical_full_index():
    registry = [
        _Tool("shared", "registry shared", access=CodeModeAccess.YES),
        _Tool("access_split", "same description", access=CodeModeAccess.YES),
        _Tool("alpha", "registry alpha", access=CodeModeAccess.ONLY),
    ]
    mcp = [
        _OtherTool("shared", "mcp shared", access=CodeModeAccess.ONLY),
        _Tool("access_split", "same description", access=CodeModeAccess.ONLY),
        _OtherTool("zeta-tool", "mcp zeta", access=CodeModeAccess.YES),
    ]
    forward = [*registry, *mcp]
    reverse = [*reversed(mcp), *reversed(registry)]

    provider = _Provider()
    forward_composition = compose_description(provider, forward, None)
    reverse_composition = compose_description(provider, reverse, None)

    assert forward_composition.mode == reverse_composition.mode == "full"
    # access_split differs only by access, so it collapses to one YES entry.
    assert forward_composition.count == reverse_composition.count == 5
    assert forward_composition.description == reverse_composition.description
    assert forward_composition.description.encode(
        "utf-8"
    ) == reverse_composition.description.encode("utf-8")

    forward_entries = build_script_catalog(forward)
    reverse_entries = build_script_catalog(reverse)

    def ordering(entries: list[CatalogEntry]) -> list[tuple[str, str, str]]:
        return [
            (entry.alias, entry.original_name, entry.access.value) for entry in entries
        ]

    assert ordering(forward_entries) == ordering(reverse_entries)

    forward_routes = original_name_routes(forward_entries)
    reverse_routes = original_name_routes(reverse_entries)
    assert list(forward_routes) == list(reverse_routes)
    assert [
        (name, entry.alias, entry.access.value)
        for name, entry in forward_routes.items()
    ] == [
        (name, entry.alias, entry.access.value)
        for name, entry in reverse_routes.items()
    ]

    # Distinct type/description identities remain separate entries.
    shared = [e for e in forward_entries if e.original_name == "shared"]
    assert len(shared) == 2
    assert {entry.access for entry in shared} == {
        CodeModeAccess.YES,
        CodeModeAccess.ONLY,
    }
    assert len({entry.alias for entry in shared}) == 2

    access_split = [e for e in forward_entries if e.original_name == "access_split"]
    assert len(access_split) == 1
    assert access_split[0].access is CodeModeAccess.YES
    assert access_split[0].alias == "access_split"
    assert forward_routes["access_split"] is access_split[0]
    assert reverse_routes["access_split"].alias == "access_split"

    for composition in (forward_composition, reverse_composition):
        assert "[YES]" in composition.description
        assert "[ONLY]" in composition.description
        assert "alpha" in composition.description
        assert "zeta_tool" in composition.description
