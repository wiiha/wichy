"""Tests for the agent's block tools.

The tools are the agent's only way into a document. WRITES act on the pinned
scratchpad alone -- no write tool takes a slug, so a write cannot reach a note
the user has not opened. READS may name a note: each read tool takes an
optional slug, omitted for the pinned scratchpad. That, and the two normal
refusals (nothing pinned, and a markdown-format scratchpad), are what most of
this file defends.

Grouped by what each group defends:

- the refusal states, which are normal and must be identical across all tools
- read_blocks: rendering, filtering, and the argument combinations it rejects
- the four mutating tools: what each returns, and that it writes what it says
- validation: invalid data is refused with a message naming the schema
- output format: the rendering rules from the appendix
- the registry: the writes are pinned-only, the reads take an optional slug,
  and `list_notes` lists every note
"""

from __future__ import annotations

import json

import pytest

from wichy.config import settings
from wichy.tools.notes import agent_tools as agent_tools_module
from wichy.tools.notes import set_scratchpad_state
from wichy.tools.notes.agent_tools import (
    NO_SCRATCHPAD,
    AnswerQuestionTool,
    DeleteBlockTool,
    InsertBlockTool,
    MoveBlockTool,
    ReadBlocksTool,
    ReadRevisionsTool,
    WriteBlockTool,
    ChangeBlockTypeTool,
    render_data,
)
from wichy.tools.notes.agent_tools import FindBlockIdsTool, GetBlockTool, ListNotesTool
from wichy.tools.notes.blocks import (
    MARKDOWN_WRITE_REFUSED,
    create_document,
    document_path,
    load_document,
    locked_document,
    replace_block,
    revisions_path,
    save_document,
)
from wichy.tools.notes.proposals import (
    load_proposals,
    proposal_state_path,
    proposals_path,
)
from wichy.tools.notes.models import Proposal
from wichy.tools.notes.proposals import (
    MAX_TERMINAL_OUTCOMES,
    create_or_supersede,
    record_accepted_outcome,
)
from wichy.tools.notes.state import reset_state
from wichy.tools.read_note import ReadNoteTool

BLOCK_TOOLS = [
    ReadBlocksTool,
    WriteBlockTool,
    ChangeBlockTypeTool,
    InsertBlockTool,
    DeleteBlockTool,
    MoveBlockTool,
    AnswerQuestionTool,
    ReadRevisionsTool,
    GetBlockTool,
    FindBlockIdsTool,
    ReadNoteTool,
]


@pytest.fixture
def notes_dir(tmp_path, monkeypatch):
    """Point the notes directory at a temporary path and reset shared state."""
    target = tmp_path / "notes"
    monkeypatch.setattr(settings, "notes_dir_name", str(target))
    target.mkdir(parents=True, exist_ok=True)
    reset_state()
    yield target
    reset_state()


@pytest.fixture
def scratchpad(notes_dir):
    """A pinned note in DIRECT mode, so a tool call writes immediately."""
    document = create_document(
        "Scratch",
        [
            {"type": "header", "data": {"text": "Title", "level": 2}},
            {"type": "paragraph", "data": {"text": "some text"}},
            {"type": "todo", "data": {"text": "a task"}},
        ],
    )
    document.meta.proposals_enabled = False
    save_document(document)
    set_scratchpad_state(document.meta.slug)
    return document.meta.slug, [b.id for b in document.blocks]


def run(tool_class, **kwargs):
    """Execute a tool and return its string result."""
    return tool_class().execute(**kwargs)


# ---------------------------------------------------------------------------
# The refusal states
# ---------------------------------------------------------------------------


class TestNoScratchpadPinned:
    """Nothing pinned is the ordinary startup state, not an error."""

    @pytest.mark.parametrize("tool", BLOCK_TOOLS)
    def test_every_tool_refuses_identically(self, notes_dir, tool):
        assert run(tool) == NO_SCRATCHPAD

    def test_read_note_refuses_the_same_way(self, notes_dir):
        assert run(ReadNoteTool) == NO_SCRATCHPAD

    def test_a_read_tool_writes_nothing(self, notes_dir):
        before = sorted(p.name for p in notes_dir.iterdir())
        run(ReadBlocksTool)
        assert sorted(p.name for p in notes_dir.iterdir()) == before

    def test_a_write_tool_writes_nothing(self, notes_dir):
        before = sorted(p.name for p in notes_dir.iterdir())
        run(InsertBlockTool, block_type="todo", new_content="x")
        assert sorted(p.name for p in notes_dir.iterdir()) == before

    def test_the_message_says_what_to_do(self, notes_dir):
        """An error that does not say how to fix it leaves the agent stuck."""
        assert "Pin one" in NO_SCRATCHPAD

    def test_a_pin_to_a_missing_document_is_reported_not_crashed(self, notes_dir):
        set_scratchpad_state("ghost-doc")
        result = run(ReadBlocksTool)
        assert "ghost-doc" in result
        assert "no longer exists" in result

    def test_an_invalid_pin_name_is_reported(self, notes_dir):
        from wichy.tools.notes import set_scratchpad_state as set_state

        set_state("bad.slug")
        result = run(ReadBlocksTool)
        assert "not a valid note name" in result
        # And it does not pretend the scratchpad is empty.
        assert result != NO_SCRATCHPAD


class TestReadsMayNameANote:
    """A read may name a note; the pin gates writes, not sight.

    The notification channel names notes the agent has never had pinned, so a
    read that could only reach the pin would leave those notifications
    unactionable. Every read tool therefore takes an optional slug, which wins
    over the pin.
    """

    def test_a_read_names_another_note(self, scratchpad, notes_dir):
        other = create_document(
            "Other", [{"type": "paragraph", "data": {"text": "other content"}}]
        )
        result = run(ReadBlocksTool, slug=other.meta.slug)
        assert "other content" in result
        # The pinned document was not read, even though it is pinned.
        assert "some text" not in result

    def test_a_read_by_slug_works_when_nothing_is_pinned(self, notes_dir):
        solo = create_document(
            "Solo", [{"type": "paragraph", "data": {"text": "solo content"}}]
        )
        result = run(ReadNoteTool, slug=solo.meta.slug)
        assert "solo content" in result

    def test_no_pin_and_no_slug_still_returns_the_refusal(self, notes_dir):
        assert run(ReadBlocksTool) == NO_SCRATCHPAD

    def test_an_invalid_slug_is_refused_not_crashed(self, notes_dir):
        result = run(ReadBlocksTool, slug="bad slug")
        assert "not a valid note name" in result
        assert "list_notes" in result

    def test_a_missing_note_is_reported(self, notes_dir):
        result = run(GetBlockTool, block_id="blk-1", slug="ghost")
        assert "no longer exists" in result
        assert "ghost" in result

    def test_a_slug_beats_the_pin(self, scratchpad, notes_dir):
        other = create_document(
            "Other", [{"type": "paragraph", "data": {"text": "other content"}}]
        )
        result = run(ReadNoteTool, slug=other.meta.slug)
        assert "other content" in result
        # The header names the OTHER note's title, so the pinned one was not read.
        assert "Note: Scratch" not in result

    def test_all_five_read_tools_accept_the_slug(self, scratchpad, notes_dir):
        """Every read tool follows the slug, and none falls back to the pin."""
        other = create_document(
            "Other", [{"type": "paragraph", "data": {"text": "other content"}}]
        )
        slug = other.meta.slug
        results = {
            "read_blocks": run(ReadBlocksTool, slug=slug),
            "get_block": run(GetBlockTool, block_id=other.blocks[0].id, slug=slug),
            "find_block_id_for_string": run(
                FindBlockIdsTool, search_str="other", slug=slug
            ),
            "read_revisions": run(ReadRevisionsTool, slug=slug),
            "read_note": run(ReadNoteTool, slug=slug),
        }
        # The OTHER note's header names it in every rendering. This is a
        # positive signal from the document itself, not a substring of the
        # failure message: a tool that fell back to the pinned document used
        # to satisfy the needle-quoting "No block contains 'other'" sentence
        # here, because the searched string and the slug are the same word.
        other_header = "[Note: Other"
        for name, result in results.items():
            if name == "read_revisions":
                # A revision read names the slug, not the title:
                # "[Document: other | ...]".
                assert f"[Document: {slug}" in result, name
            else:
                assert other_header in result, name
            # And never the pinned document's content.
            assert "some text" not in result, name
        # The search tool additionally found the OTHER note's block, which is
        # the strongest proof it searched there rather than the pin.
        assert "other content" in results["find_block_id_for_string"]

    def test_writes_still_refuse_when_unpinned(self, notes_dir):
        """The slug is a READ affordance; a write gains no bypass from it."""
        create_document(
            "Solo", [{"type": "paragraph", "data": {"text": "solo content"}}]
        )
        assert run(WriteBlockTool, block_id="blk-x", new_content="y") == NO_SCRATCHPAD
        assert (
            run(InsertBlockTool, block_type="paragraph", new_content="z")
            == NO_SCRATCHPAD
        )
        assert run(MoveBlockTool, block_id="a") == NO_SCRATCHPAD

    def test_list_notes_lists_every_note(self, scratchpad, notes_dir):
        scratch_slug, _ = scratchpad
        beta = create_document("Beta", [{"type": "paragraph", "data": {"text": "b"}}])
        gamma = create_document("Gamma", [{"type": "paragraph", "data": {"text": "g"}}])
        result = run(ListNotesTool)
        assert "[Notes]" in result
        # Sorted by slug, so the row order follows the sorted slugs.
        slugs = sorted([scratch_slug, beta.meta.slug, gamma.meta.slug])
        positions = []
        for slug in slugs:
            assert slug in result
            positions.append(result.index(slug))
        assert positions == sorted(positions)
        # The pinned note's title is shown too.
        assert "Scratch" in result

    def test_list_notes_survives_an_unreadable_file(self, notes_dir):
        good = create_document(
            "Good", [{"type": "paragraph", "data": {"text": "good content"}}]
        )
        (notes_dir / "bad.json").write_bytes(b"\xff\xfe\x00\x01")
        result = run(ListNotesTool)
        # The good note survives; the bad file costs one row, not the listing.
        assert good.meta.slug in result
        # And the unreadable file is skipped, not listed as a broken row.
        assert "bad" not in result

    def test_list_notes_when_there_are_none(self, notes_dir):
        assert run(ListNotesTool) == "There are no notes yet."


class TestMarkdownScratchpad:
    """A markdown-format scratchpad has no block write path."""

    @pytest.fixture
    def markdown_pinned(self, notes_dir):
        (notes_dir / "legacy.md").write_text(
            "---\ntitle: Legacy\n---\n# H\n\nbody\n", encoding="utf-8"
        )
        set_scratchpad_state("legacy")
        return "legacy"

    @pytest.mark.parametrize(
        "tool,kwargs",
        [
            (
                WriteBlockTool,
                {"block_id": "blk-x", "new_content": "x"},
            ),
            (InsertBlockTool, {"block_type": "paragraph", "new_content": "x"}),
            (DeleteBlockTool, {"block_id": "blk-x"}),
            (MoveBlockTool, {"block_id": "blk-x"}),
            (AnswerQuestionTool, {"block_id": "blk-x"}),
        ],
    )
    def test_every_write_tool_returns_the_conversion_message(
        self, markdown_pinned, tool, kwargs
    ):
        """A write against a legacy .md would give one slug two documents."""
        assert run(tool, **kwargs) == MARKDOWN_WRITE_REFUSED

    def test_read_blocks_yields_the_content(self, markdown_pinned):
        """A note the agent cannot EDIT is still one it should be able to READ.

        ``read_note`` shows the same note's content, so the two read tools
        must agree about whether the note exists.
        """
        result = run(ReadBlocksTool)
        assert result != MARKDOWN_WRITE_REFUSED
        assert "# H" in result
        assert "body" in result

    def test_read_revisions_reports_that_there_are_none(self, markdown_pinned):
        """A legacy note keeps no revision log, which is the honest answer."""
        result = run(ReadRevisionsTool)
        assert result != MARKDOWN_WRITE_REFUSED
        assert "No revisions recorded" in result

    def test_the_message_matches_the_one_the_api_uses(self, markdown_pinned):
        """One explanation, not two: the user sees whichever surface they used."""
        assert run(DeleteBlockTool, block_id="x") == MARKDOWN_WRITE_REFUSED

    def test_a_write_tool_makes_no_json(self, notes_dir, markdown_pinned):
        run(InsertBlockTool, block_type="paragraph", new_content="x")
        assert not (notes_dir / "legacy.json").exists()

    def test_read_note_explains_rather_than_reporting_empty(self, markdown_pinned):
        result = run(ReadNoteTool)
        assert "markdown" in result.lower()
        # It still shows the content, so the agent is not left blind.
        assert "# H" in result


# ---------------------------------------------------------------------------
# read_blocks
# ---------------------------------------------------------------------------


class TestReadBlocks:
    def test_reads_all_blocks_with_metadata(self, scratchpad):
        slug, ids = scratchpad
        result = run(ReadBlocksTool)
        assert "[Note: Scratch | version 1 | 3 blocks | proposals: off]" in result
        for block_id in ids:
            assert block_id in result

    def test_renders_each_block_type(self, scratchpad):
        result = run(ReadBlocksTool)
        assert "## Title" in result
        assert "some text" in result
        assert "[TODO unchecked] a task" in result

    def test_filter_by_type(self, scratchpad):
        slug, ids = scratchpad
        result = run(ReadBlocksTool, filter_type="todo")
        assert ids[2] in result
        assert ids[1] not in result

    def test_filter_by_type_still_reports_the_document_total(self, scratchpad):
        """So a filtered read is distinguishable from a small document."""
        result = run(ReadBlocksTool, filter_type="todo")
        assert "3 blocks" in result

    def test_read_one_block_by_id(self, scratchpad):
        slug, ids = scratchpad
        result = run(ReadBlocksTool, block_id=ids[1])
        assert "some text" in result
        assert "## Title" not in result

    def test_unknown_block_id(self, scratchpad):
        assert "No block" in run(ReadBlocksTool, block_id="blk-nope")

    def test_index_range_is_inclusive_at_both_ends(self, scratchpad):
        """Both bounds name blocks to INCLUDE, as the schema documents.

        A caller reading a block by index and then editing it should not have to
        remember which end is exclusive.
        """
        slug, ids = scratchpad
        result = run(ReadBlocksTool, start_index=0, end_index=1)
        assert "## Title" in result
        assert "some text" in result
        assert "a task" not in result

    def test_end_only_includes_that_index(self, scratchpad):
        result = run(ReadBlocksTool, end_index=1)
        assert "## Title" in result
        assert "some text" in result
        assert "a task" not in result

    def test_a_single_index_selects_one_block(self, scratchpad):
        result = run(ReadBlocksTool, start_index=1, end_index=1)
        assert "some text" in result
        assert "## Title" not in result

    def test_start_only(self, scratchpad):
        result = run(ReadBlocksTool, start_index=2)
        assert "a task" in result
        assert "## Title" not in result

    def test_no_match_is_reported_clearly(self, scratchpad):
        result = run(ReadBlocksTool, filter_type="decision")
        assert "No blocks matched" in result

    def test_block_id_with_a_filter_is_rejected(self, scratchpad):
        result = run(ReadBlocksTool, block_id="blk-1", filter_type="todo")
        assert "cannot be combined" in result

    def test_block_id_with_a_range_is_rejected(self, scratchpad):
        result = run(ReadBlocksTool, block_id="blk-1", start_index=0)
        assert "cannot be combined" in result

    def test_an_unknown_filter_type_lists_the_valid_ones(self, scratchpad):
        result = run(ReadBlocksTool, filter_type="wat")
        assert "paragraph" in result
        assert "todo" in result

    @pytest.mark.parametrize("bad", ["-1", 1.5, "abc"])
    def test_a_non_integer_index_is_rejected(self, scratchpad, bad):
        result = run(ReadBlocksTool, start_index=bad)
        assert "must be an integer" in result or "must not be negative" in result

    def test_a_negative_index_is_rejected(self, scratchpad):
        assert "must not be negative" in run(ReadBlocksTool, start_index=-1)

    def test_a_reversed_range_is_rejected(self, scratchpad):
        assert "end must not precede start" in run(
            ReadBlocksTool, start_index=2, end_index=1
        )

    def test_metadata_can_be_omitted(self, scratchpad):
        slug, ids = scratchpad
        result = run(ReadBlocksTool, include_metadata=False)
        assert "[header]" not in result
        assert "author=" not in result
        # The content is still there.
        assert "## Title" in result

    def test_metadata_is_on_by_default(self, scratchpad):
        assert "author=" in run(ReadBlocksTool)


# ---------------------------------------------------------------------------
# Mutating tools
# ---------------------------------------------------------------------------


class TestWriteBlock:
    def test_replaces_and_reports_the_id_and_type(self, scratchpad):
        slug, ids = scratchpad
        result = run(WriteBlockTool, block_id=ids[1], new_content="rewritten")
        assert ids[1] in result
        assert "paragraph" in result
        assert load_document(slug).get_block(ids[1]).data["text"] == "rewritten"

    def test_the_block_keeps_its_id(self, scratchpad):
        slug, ids = scratchpad
        run(WriteBlockTool, block_id=ids[1], new_content="x")
        assert load_document(slug).get_block(ids[1]) is not None

    def test_the_block_keeps_its_type(self, scratchpad):
        """That is the difference from change_block_type: content, not shape."""
        slug, ids = scratchpad
        run(WriteBlockTool, block_id=ids[0], new_content="new heading")
        assert load_document(slug).get_block(ids[0]).type == "header"

    def test_the_content_is_plain_text_not_json(self, scratchpad):
        """A caller writing JSON by habit must not get JSON stored as the text."""
        slug, ids = scratchpad
        run(WriteBlockTool, block_id=ids[1], new_content='{"text": "nope"}')
        assert load_document(slug).get_block(ids[1]).data["text"] == '{"text": "nope"}'

    def test_a_header_keeps_its_level_from_a_markdown_marker(self, scratchpad):
        slug, ids = scratchpad
        run(WriteBlockTool, block_id=ids[0], new_content="### Deep")
        block = load_document(slug).get_block(ids[0])
        assert block.data["text"] == "Deep"
        assert block.data["level"] == 3

    def test_a_list_block_gets_one_item_per_line(self, scratchpad):
        slug, ids = scratchpad
        run(WriteBlockTool, block_id=ids[2], new_content="a\nb\nc")
        block = load_document(slug).get_block(ids[2])
        assert block.type == "todo"
        # A todo holds one text, so the lines are joined rather than lost.
        assert "a" in block.data["text"]

    def test_the_version_advances(self, scratchpad):
        slug, ids = scratchpad
        run(WriteBlockTool, block_id=ids[0], new_content="T")
        assert load_document(slug).meta.version == 2

    def test_the_agent_is_recorded_as_the_author(self, scratchpad):
        slug, ids = scratchpad
        run(WriteBlockTool, block_id=ids[1], new_content="x")
        block = load_document(slug).get_block(ids[1])
        assert "agent" in block.meta.touched_by

    def test_unknown_block_is_reported(self, scratchpad):
        assert "No block" in run(WriteBlockTool, block_id="blk-nope", new_content="x")

    def test_an_empty_block_id_is_rejected(self, scratchpad):
        assert "required" in run(WriteBlockTool, block_id="", new_content="x")

    def test_empty_content_is_refused_with_a_pointer_to_delete(self, scratchpad):
        """Writing nothing is almost certainly a caller meaning to remove it."""
        result = run(WriteBlockTool, block_id="blk-x", new_content="")
        assert "delete_block" in result

    def test_writing_the_same_content_changes_nothing(self, scratchpad):
        slug, ids = scratchpad
        before = load_document(slug)
        run(WriteBlockTool, block_id=ids[1], new_content="some text")
        after = load_document(slug)
        assert after.meta.version == before.meta.version


class TestChangeBlockType:
    def test_changes_the_type_and_keeps_the_id(self, scratchpad):
        slug, ids = scratchpad
        result = run(ChangeBlockTypeTool, block_id=ids[1], new_type="todo")
        assert ids[1] in result
        assert load_document(slug).get_block(ids[1]).type == "todo"

    def test_a_paragraph_becoming_a_list_becomes_a_one_item_list(self, scratchpad):
        slug, ids = scratchpad
        run(ChangeBlockTypeTool, block_id=ids[1], new_type="list")
        block = load_document(slug).get_block(ids[1])
        assert block.data["items"] == ["some text"]

    def test_a_paragraph_becoming_a_checklist_becomes_one_item(self, scratchpad):
        slug, ids = scratchpad
        run(ChangeBlockTypeTool, block_id=ids[1], new_type="checklist")
        block = load_document(slug).get_block(ids[1])
        assert block.data["items"] == [{"text": "some text", "checked": False}]

    def test_a_header_becoming_a_paragraph_loses_its_marker(self, scratchpad):
        """The content carries over as TEXT, not as its markdown rendering."""
        slug, ids = scratchpad
        run(ChangeBlockTypeTool, block_id=ids[0], new_type="paragraph")
        assert load_document(slug).get_block(ids[0]).data["text"] == "Title"

    def test_a_delimiter_conversion_carries_no_content(self, scratchpad):
        slug, ids = scratchpad
        run(ChangeBlockTypeTool, block_id=ids[1], new_type="delimiter")
        assert load_document(slug).get_block(ids[1]).data == {}

    def test_the_type_is_unchanged_for_an_unknown_block(self, scratchpad):
        assert "No block" in run(
            ChangeBlockTypeTool, block_id="blk-nope", new_type="todo"
        )

    def test_an_unknown_new_type_lists_the_valid_ones(self, scratchpad):
        result = run(ChangeBlockTypeTool, block_id="blk-x", new_type="wat")
        assert "paragraph" in result

    def test_converting_to_the_same_type_changes_nothing(self, scratchpad):
        slug, ids = scratchpad
        before = load_document(slug)
        result = run(ChangeBlockTypeTool, block_id=ids[1], new_type="paragraph")
        assert "already" in result
        assert load_document(slug).meta.version == before.meta.version


class TestInsertBlock:
    def test_appends_at_the_end_by_default(self, scratchpad):
        slug, ids = scratchpad
        result = run(InsertBlockTool, block_type="todo", new_content="new task")
        assert "at the end" in result
        blocks = load_document(slug).blocks
        assert len(blocks) == 4
        assert blocks[-1].data["text"] == "new task"

    def test_the_result_names_the_new_block(self, scratchpad):
        slug, ids = scratchpad
        result = run(InsertBlockTool, block_type="todo", new_content="new task")
        new_id = load_document(slug).blocks[-1].id
        assert new_id in result

    def test_inserts_after_an_anchor(self, scratchpad):
        slug, ids = scratchpad
        run(
            InsertBlockTool,
            block_type="paragraph",
            new_content="middle",
            after_block_id=ids[0],
        )
        blocks = load_document(slug).blocks
        assert [b.type for b in blocks] == ["header", "paragraph", "paragraph", "todo"]

    def test_a_new_id_is_generated(self, scratchpad):
        slug, ids = scratchpad
        run(InsertBlockTool, block_type="todo", new_content="n")
        new_id = load_document(slug).blocks[-1].id
        assert new_id not in ids

    def test_the_version_advances_once(self, scratchpad):
        slug, ids = scratchpad
        run(InsertBlockTool, block_type="todo", new_content="n")
        assert load_document(slug).meta.version == 2

    def test_a_missing_anchor_is_reported(self, scratchpad):
        result = run(
            InsertBlockTool,
            block_type="todo",
            new_content="n",
            after_block_id="blk-nope",
        )
        assert "no such block" in result

    def test_an_unknown_type_lists_the_valid_ones(self, scratchpad):
        result = run(InsertBlockTool, block_type="wat", new_content="x")
        assert "paragraph" in result

    def test_a_missing_type_is_rejected(self, scratchpad):
        assert "required" in run(InsertBlockTool, block_type="", new_content="x")

    def test_missing_content_is_rejected(self, scratchpad):
        assert "required" in run(InsertBlockTool, block_type="paragraph")

    def test_every_block_type_can_be_inserted_from_plain_text(self, scratchpad):
        """The point of plain-text content: no type needs a JSON object."""
        slug, ids = scratchpad
        samples = {
            "paragraph": "p",
            "header": "## h",
            "list": "- a\n- b",
            "code": "```py\nx = 1\n```",
            "quote": "q | cite",
            "checklist": "- [x] c",
            "delimiter": "",
            "question": "q",
            "decision": "d",
            "todo": "t",
        }
        for block_type, text in samples.items():
            result = run(InsertBlockTool, block_type=block_type, new_content=text)
            assert "Inserted block" in result, f"{block_type}: {result}"

    def test_the_plain_text_is_interpreted_per_type(self, scratchpad):
        slug, ids = scratchpad
        run(
            InsertBlockTool,
            block_type="checklist",
            new_content="- [x] done\n- [ ] todo",
        )
        block = load_document(slug).blocks[-1]
        assert block.data["items"] == [
            {"text": "done", "checked": True},
            {"text": "todo", "checked": False},
        ]


class TestDeleteBlock:
    def test_deletes_and_reports(self, scratchpad):
        slug, ids = scratchpad
        result = run(DeleteBlockTool, block_id=ids[1])
        assert ids[1] in result
        assert len(load_document(slug).blocks) == 2

    def test_the_deleted_block_is_gone(self, scratchpad):
        slug, ids = scratchpad
        run(DeleteBlockTool, block_id=ids[1])
        assert load_document(slug).get_block(ids[1]) is None

    def test_an_unknown_block_is_reported(self, scratchpad):
        assert "No block" in run(DeleteBlockTool, block_id="blk-nope")

    def test_a_missing_id_is_rejected(self, scratchpad):
        assert "required" in run(DeleteBlockTool, block_id="")

    def test_the_version_advances_once(self, scratchpad):
        slug, ids = scratchpad
        run(DeleteBlockTool, block_id=ids[0])
        assert load_document(slug).meta.version == 2


class TestMoveBlock:
    def test_moves_to_the_end(self, scratchpad):
        slug, ids = scratchpad
        run(MoveBlockTool, block_id=ids[0])
        assert [b.id for b in load_document(slug).blocks] == [ids[1], ids[2], ids[0]]

    def test_moves_after_an_anchor(self, scratchpad):
        slug, ids = scratchpad
        run(MoveBlockTool, block_id=ids[0], after_block_id=ids[2])
        assert [b.id for b in load_document(slug).blocks] == [ids[1], ids[2], ids[0]]

    def test_reports_where_it_went(self, scratchpad):
        slug, ids = scratchpad
        assert "to the end" in run(MoveBlockTool, block_id=ids[0])
        assert f"after {ids[2]}" in run(
            MoveBlockTool, block_id=ids[0], after_block_id=ids[2]
        )

    def test_an_unknown_block_is_reported(self, scratchpad):
        assert "No block" in run(MoveBlockTool, block_id="blk-nope")

    def test_a_missing_anchor_is_reported(self, scratchpad):
        result = run(
            MoveBlockTool, block_id=scratchpad[1][0], after_block_id="blk-nope"
        )
        assert "no such block" in result

    def test_moving_after_itself_is_rejected(self, scratchpad):
        slug, ids = scratchpad
        result = run(MoveBlockTool, block_id=ids[0], after_block_id=ids[0])
        assert "cannot be moved after itself" in result


class TestReadRevisions:
    def test_reports_the_creation_baseline(self, scratchpad):
        result = run(ReadRevisionsTool)
        assert "[rev 1]" in result
        assert "Created document" in result

    def test_shows_an_agents_edit(self, scratchpad):
        slug, ids = scratchpad
        run(
            WriteBlockTool,
            block_id=ids[1],
            new_content="x",
        )
        result = run(ReadRevisionsTool)
        assert "agent" in result
        assert ids[1] in result

    def test_newest_first(self, scratchpad):
        slug, ids = scratchpad
        run(
            WriteBlockTool,
            block_id=ids[1],
            new_content="a",
        )
        run(
            WriteBlockTool,
            block_id=ids[1],
            new_content="b",
        )
        result = run(ReadRevisionsTool)
        assert result.index("[rev 3]") < result.index("[rev 1]")

    def test_limit_caps_the_output(self, scratchpad):
        slug, ids = scratchpad
        for index in range(3):
            run(
                WriteBlockTool,
                block_id=ids[1],
                new_content=str(index),
            )
        result = run(ReadRevisionsTool, limit=2)
        assert result.count("[rev ") == 2

    def test_a_limit_above_the_maximum_is_capped_not_refused(self, scratchpad):
        """Asking for too much history is not a mistake worth failing."""
        result = run(ReadRevisionsTool, limit=1000)
        assert "revision(s)" in result

    def test_a_zero_limit_is_rejected(self, scratchpad):
        assert "at least 1" in run(ReadRevisionsTool, limit=0)

    def test_a_non_integer_limit_is_rejected(self, scratchpad):
        assert "must be an integer" in run(ReadRevisionsTool, limit="ten")

    def test_filter_by_author(self, scratchpad):
        slug, ids = scratchpad
        run(
            WriteBlockTool,
            block_id=ids[1],
            new_content="x",
        )
        result = run(ReadRevisionsTool, author="agent")
        assert "agent" in result
        assert "Created document" not in result

    def test_an_unknown_author_is_rejected(self, scratchpad):
        assert "author must be" in run(ReadRevisionsTool, author="nobody")

    def test_since_id_is_exclusive(self, scratchpad):
        """Only entries with an id strictly greater are returned."""
        slug, ids = scratchpad
        run(
            WriteBlockTool,
            block_id=ids[1],
            new_content="x",
        )

        result = run(ReadRevisionsTool, since_id=1)
        assert "[rev 2]" in result
        assert "[rev 1]" not in result

        # Nothing is newer than the newest, so this is empty rather than stale.
        assert "No revisions recorded" in run(ReadRevisionsTool, since_id=2)

    def test_no_history_is_reported(self, notes_dir):
        document = create_document(
            "Empty Log", [{"type": "paragraph", "data": {"text": "x"}}]
        )
        revisions_path(document.meta.slug).unlink(missing_ok=True)
        set_scratchpad_state(document.meta.slug)
        assert "No revisions recorded" in run(ReadRevisionsTool)


# ---------------------------------------------------------------------------
# The tools and the HTTP API agree
# ---------------------------------------------------------------------------


class TestToolsAndApiAgree:
    def test_a_tool_edit_is_visible_through_the_loaded_document(self, scratchpad):
        """The tools write the same format the API serves."""
        slug, ids = scratchpad
        run(InsertBlockTool, block_type="quote", new_content="q | c")
        block = load_document(slug).blocks[-1]
        assert block.type == "quote"
        assert block.data == {"text": "q", "caption": "c"}

    def test_each_mutating_tool_appends_exactly_one_revision(self, scratchpad):
        slug, ids = scratchpad

        def revision_count():
            return len(
                [
                    line
                    for line in revisions_path(slug).read_text().splitlines()
                    if line.strip()
                ]
            )

        before = revision_count()
        run(
            WriteBlockTool,
            block_id=ids[1],
            new_content="a",
        )
        assert revision_count() == before + 1

        run(InsertBlockTool, block_type="todo", new_content="b")
        assert revision_count() == before + 2

        run(MoveBlockTool, block_id=ids[2])
        assert revision_count() == before + 3

        run(DeleteBlockTool, block_id=ids[0])
        assert revision_count() == before + 4

    def test_the_version_advances_once_per_tool_call(self, scratchpad):
        slug, ids = scratchpad
        run(InsertBlockTool, block_type="todo", new_content="a")
        run(InsertBlockTool, block_type="todo", new_content="b")
        run(InsertBlockTool, block_type="todo", new_content="c")
        assert load_document(slug).meta.version == 4


# ---------------------------------------------------------------------------
# Output rendering
# ---------------------------------------------------------------------------


class TestRendering:
    @pytest.mark.parametrize(
        "block_type,data,expected",
        [
            ("header", {"text": "T", "level": 3}, "### T"),
            ("paragraph", {"text": "body"}, "body"),
            ("list", {"items": ["a", "b"], "style": "unordered"}, "- a\n- b"),
            ("list", {"items": ["a", "b"], "style": "ordered"}, "1. a\n2. b"),
            ("code", {"code": "x", "language": "python"}, "```python\nx\n```"),
            ("code", {"code": "x", "language": ""}, "```\nx\n```"),
            ("quote", {"text": "q", "caption": ""}, "> q"),
            ("quote", {"text": "q", "caption": "me"}, "> q\n> -- me"),
            ("delimiter", {}, "---"),
            ("question", {"text": "why", "answered": False}, "[QUESTION] why"),
            ("question", {"text": "why", "answered": True}, "[QUESTION answered] why"),
            ("decision", {"text": "we chose"}, "[DECISION] we chose"),
            ("todo", {"text": "do", "checked": False}, "[TODO unchecked] do"),
            ("todo", {"text": "done", "checked": True}, "[TODO checked] done"),
            (
                "checklist",
                {
                    "items": [
                        {"text": "a", "checked": True},
                        {"text": "b", "checked": False},
                    ]
                },
                "- [x] a\n- [ ] b",
            ),
        ],
    )
    def test_render_forms(self, block_type, data, expected):
        assert render_data(block_type, data) == expected

    def test_a_multiline_quote_is_prefixed_per_line(self):
        assert (
            render_data("quote", {"text": "one\ntwo", "caption": ""}) == "> one\n> two"
        )

    def test_the_header_line_names_id_type_and_both_authorship_fields(self, scratchpad):
        """The header names the last writer alongside the creator, under the same label read_note uses."""
        slug, ids = scratchpad
        result = run(ReadBlocksTool, block_id=ids[0])
        assert f"[header] id: {ids[0]} author=user last-touched-by=user" in result


# ---------------------------------------------------------------------------
# The registry
# ---------------------------------------------------------------------------


class TestRegistry:
    def test_the_block_tools_are_registered(self):
        from wichy.tools.registry import get_all_tools

        names = {tool.name for tool in get_all_tools()}
        assert {
            "read_blocks",
            "write_block",
            "change_block_type",
            "insert_block",
            "delete_block",
            "move_block",
            "notes_answer_question",
            "read_revisions",
            "list_notes",
        } <= names

    def test_read_note_is_retained(self):
        from wichy.tools.registry import get_all_tools

        assert "read_note" in {tool.name for tool in get_all_tools()}

    def test_no_tool_takes_a_slug(self):
        """The pin gates writes; reads may name a note explicitly.

        A write must never reach past the pin, so the write tools take no
        ``slug``. Reads DO take one: the notification channel names notes the
        agent has never had pinned. ``list_notes`` takes none either -- it lists
        everything.
        """
        write_tools = [
            WriteBlockTool,
            ChangeBlockTypeTool,
            InsertBlockTool,
            DeleteBlockTool,
            MoveBlockTool,
            AnswerQuestionTool,
        ]
        read_tools = [
            ReadBlocksTool,
            GetBlockTool,
            FindBlockIdsTool,
            ReadRevisionsTool,
            ReadNoteTool,
        ]
        for tool_class in write_tools:
            fields = set(tool_class.parameters_model.model_fields)
            assert "slug" not in fields, tool_class.__name__
        for tool_class in read_tools:
            fields = set(tool_class.parameters_model.model_fields)
            assert "slug" in fields, tool_class.__name__
        assert "slug" not in set(ListNotesTool.parameters_model.model_fields)

    def test_every_tool_has_a_description(self):
        for tool_class in [*BLOCK_TOOLS, ReadNoteTool]:
            instance = tool_class()
            assert instance.description
            assert instance.needs_verification_in_api is False

    def test_every_tool_produces_a_usable_function_schema(self):
        """The schema is what the model sees; an unusable one makes the tool invisible."""
        for tool_class in [*BLOCK_TOOLS, ReadNoteTool]:
            schema = tool_class().to_function_definition()
            assert schema["type"] == "function"
            props = schema["function"]["parameters"]["properties"]
            # Every property needs a concrete type: a `$ref` or an `anyOf`
            # member without one would break the caller.
            for name, prop in props.items():
                assert "type" in prop, f"{tool_class.__name__}.{name} has no type"


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


class TestSuccessMessagesReportThePersistedVersion:
    """The version a tool reports must be the one it produced.

    The bump happens as ``locked_document`` exits, so a tool that reads the
    version inside the block reports the version it replaced.
    """

    @pytest.mark.parametrize(
        "tool,make_kwargs",
        [
            (
                WriteBlockTool,
                lambda ids: {"block_id": ids[1], "new_content": "x"},
            ),
            (
                InsertBlockTool,
                lambda ids: {"block_type": "todo", "new_content": "x"},
            ),
            (DeleteBlockTool, lambda ids: {"block_id": ids[0]}),
            (MoveBlockTool, lambda ids: {"block_id": ids[0]}),
        ],
    )
    def test_the_reported_version_is_the_persisted_one(
        self, scratchpad, tool, make_kwargs
    ):
        slug, ids = scratchpad
        assert load_document(slug).meta.version == 1

        result = run(tool, **make_kwargs(ids))

        persisted = load_document(slug).meta.version
        assert persisted == 2
        assert f"(version {persisted})" in result
        # And it is not quietly reporting the version the call replaced.
        assert f"(version {persisted - 1})" not in result

    def test_the_reported_version_matches_after_several_calls(self, scratchpad):
        slug, ids = scratchpad
        for expected in (2, 3, 4):
            result = run(InsertBlockTool, block_type="todo", new_content="x")
            assert f"(version {expected})" in result
            assert load_document(slug).meta.version == expected


class TestRefusalsChangeNothing:
    """A tool that refuses must leave the document and its log untouched."""

    def _state(self, slug):
        document = load_document(slug)
        return (
            document.meta.version,
            [b.id for b in document.blocks],
            revisions_path(slug).read_text(encoding="utf-8"),
        )

    def test_a_rejected_insert_persists_nothing(self, scratchpad):
        slug, ids = scratchpad
        before = self._state(slug)

        result = run(
            InsertBlockTool,
            block_type="list",
            new_content="a",
            after_block_id="blk-nope",
        )

        assert "no such block" in result
        assert self._state(slug) == before

    def test_a_rejected_write_persists_nothing(self, scratchpad):
        slug, ids = scratchpad
        before = self._state(slug)

        result = run(WriteBlockTool, block_id="blk-nope", new_content="x")

        assert "No block" in result
        assert self._state(slug) == before

    def test_an_unknown_block_does_not_advance_the_version(self, scratchpad):
        slug, ids = scratchpad
        before = self._state(slug)

        assert "No block" in run(DeleteBlockTool, block_id="blk-nope")
        assert "No block" in run(
            WriteBlockTool,
            block_id="blk-nope",
            new_content="x",
        )
        assert "No block" in run(MoveBlockTool, block_id="blk-nope")

        assert self._state(slug) == before

    def test_a_missing_anchor_does_not_advance_the_version(self, scratchpad):
        slug, ids = scratchpad
        before = self._state(slug)

        assert "no such block" in run(
            InsertBlockTool,
            block_type="todo",
            new_content="x",
            after_block_id="blk-nope",
        )

        assert self._state(slug) == before

    def test_the_error_names_the_id_that_was_wrong(self, scratchpad):
        """The agent needs to know which id it got wrong to retry usefully."""
        result = run(DeleteBlockTool, block_id="blk-wrong1")
        assert "blk-wrong1" in result


class TestInsertPersistsEveryType:
    @pytest.mark.parametrize(
        "block_type,text",
        [
            ("paragraph", "p"),
            ("header", "## h"),
            ("list", "- a\n- b"),
            ("code", "```py\nx = 1\n```"),
            ("quote", "q | cite"),
            ("checklist", "- [x] c"),
            ("delimiter", ""),
            ("question", "q"),
            ("decision", "d"),
            ("todo", "t"),
        ],
    )
    def test_the_block_is_really_stored_with_its_own_type_and_data(
        self, scratchpad, block_type, text
    ):
        """The stored block carries its own type and data; the tool's echo proves nothing on its own."""
        slug, ids = scratchpad

        result = run(InsertBlockTool, block_type=block_type, new_content=text)

        blocks = load_document(slug).blocks
        stored = blocks[-1]
        assert stored.id in result
        assert stored.type == block_type
        from wichy.tools.notes.agent_tools import text_to_data
        from wichy.tools.notes.models import validate_block_data

        expected = validate_block_data(block_type, text_to_data(block_type, text))
        assert stored.data == expected.model_dump(mode="json")


class TestReplaceKeepsExactlyTheSameBlocks:
    def test_replace_does_not_add_or_remove_a_block(self, scratchpad):
        """`is not None` would miss an implementation that duplicates the block."""
        slug, ids = scratchpad
        run(
            WriteBlockTool,
            block_id=ids[1],
            new_content="x",
        )
        assert [b.id for b in load_document(slug).blocks] == ids

    def test_insert_adds_exactly_one(self, scratchpad):
        slug, ids = scratchpad
        run(InsertBlockTool, block_type="todo", new_content="x")
        assert len(load_document(slug).blocks) == len(ids) + 1


class TestLimitCap:
    def test_the_cap_actually_bites(self, scratchpad, monkeypatch):
        """With a cap above the entry count the cap is unobservable."""
        slug, ids = scratchpad
        for index in range(4):
            run(
                WriteBlockTool,
                block_id=ids[1],
                new_content=str(index),
            )
        # Five entries exist; a cap of 2 must return two of them.
        monkeypatch.setattr(ReadRevisionsTool, "MAX_LIMIT", 2)
        result = run(ReadRevisionsTool, limit=1000)
        assert result.count("[rev ") == 2

    def test_the_cap_is_not_applied_below_the_maximum(self, scratchpad, monkeypatch):
        slug, ids = scratchpad
        for index in range(3):
            run(
                WriteBlockTool,
                block_id=ids[1],
                new_content=str(index),
            )
        monkeypatch.setattr(ReadRevisionsTool, "MAX_LIMIT", 100)
        assert run(ReadRevisionsTool, limit=2).count("[rev ") == 2


class TestNoMatchMessageIsSpecific:
    def test_it_names_the_slug_and_the_total(self, scratchpad):
        """The total is what distinguishes 'filter matched nothing' from 'empty'."""
        slug, ids = scratchpad
        result = run(ReadBlocksTool, filter_type="decision")
        assert f"'{slug}'" in result
        assert "3 total" in result


class TestRenderSurvivesHandEditedData:
    """Stored data is not re-validated on read, so it can violate its type."""

    @pytest.mark.parametrize(
        "block_type,data",
        [
            ("header", {"text": "T", "level": "two"}),
            ("header", {}),
            ("list", {"items": 5, "style": "unordered"}),
            ("list", {}),
            ("checklist", {"items": ["not a dict"]}),
            ("checklist", {"items": None}),
            ("quote", {"text": None}),
            ("code", {}),
            ("paragraph", {}),
            ("mystery", {"anything": 1}),
        ],
    )
    def test_render_never_raises(self, block_type, data):
        assert isinstance(render_data(block_type, data), str)

    def test_non_dict_data_renders(self):
        assert isinstance(render_data("paragraph", None), str)
        assert isinstance(render_data("paragraph", "raw text"), str)

    def test_a_malformed_block_does_not_make_the_document_unreadable(
        self, scratchpad, notes_dir
    ):
        """One bad block must not take out the agent's primary read tool."""
        slug, ids = scratchpad
        path = notes_dir / f"{slug}.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["blocks"][0]["data"] = {"text": "T", "level": "two"}
        path.write_text(json.dumps(payload), encoding="utf-8")

        result = run(ReadBlocksTool)

        # The document is still readable, and the odd block shows its content.
        assert "some text" in result
        assert "two" in result


class TestUnreadableScratchpad:
    def test_a_non_utf8_document_is_reported_not_crashed(self, notes_dir):
        (notes_dir / "binary.json").write_bytes(b"\xff\xfe\x00\x01")
        set_scratchpad_state("binary")
        result = run(ReadBlocksTool)
        assert "could not be read" in result.lower()

    def test_a_non_utf8_document_is_reported_by_write_tools_too(self, notes_dir):
        (notes_dir / "binary.json").write_bytes(b"\xff\xfe\x00\x01")
        set_scratchpad_state("binary")
        for tool, kwargs in [
            (
                WriteBlockTool,
                {"block_id": "b", "new_content": "x"},
            ),
            (InsertBlockTool, {"block_type": "paragraph", "new_content": "x"}),
            (DeleteBlockTool, {"block_id": "b"}),
            (MoveBlockTool, {"block_id": "b"}),
        ]:
            result = run(tool, **kwargs)
            # The read path says "could not be read"; the write path says
            # "Could not read the scratchpad". Either way the failure is
            # reported rather than raised.
            assert "could not read" in result.lower(), f"{tool.__name__}: {result}"


class TestChangeBlockTypeRequiresAValidType:
    def test_an_empty_new_type_is_rejected(self, scratchpad):
        """Claiming to convert to a type it did not use would mislead the agent."""
        slug, ids = scratchpad
        before = load_document(slug).meta.version
        result = run(ChangeBlockTypeTool, block_id=ids[0], new_type="")
        assert "new_type is required" in result
        assert load_document(slug).meta.version == before

    def test_the_reported_type_matches_the_stored_type_on_a_change(self, scratchpad):
        slug, ids = scratchpad
        result = run(ChangeBlockTypeTool, block_id=ids[1], new_type="todo")
        assert "todo" in result
        assert load_document(slug).get_block(ids[1]).type == "todo"


class TestToolOutputMatchesTheApi:
    def test_a_tool_edit_is_readable_through_the_http_api(self, scratchpad):
        """The tools and the API write one on-disk format."""
        from flask import Blueprint, Flask

        from wichy.tools.notes import api

        slug, ids = scratchpad
        run(InsertBlockTool, block_type="decision", new_content="we chose this")

        app = Flask(__name__)
        app.config["TESTING"] = True
        bp = Blueprint("notes", __name__, url_prefix="/tools/notes")
        api.register_routes(bp)
        app.register_blueprint(bp)

        with app.test_client() as client:
            body = client.get(f"/tools/notes/api/notes/{slug}").get_json()

        assert body["format"] == "editorjs"
        assert body["blocks"][-1]["type"] == "decision"
        assert body["blocks"][-1]["data"]["text"] == "we chose this"
        assert body["meta"]["version"] == load_document(slug).meta.version


class TestAnswerQuestion:
    """Marking a question answered flips the flag without touching the question's text."""

    @pytest.fixture
    def with_question(self, notes_dir):
        document = create_document(
            "With a question",
            [
                {"type": "paragraph", "data": {"text": "context"}},
                {"type": "question", "data": {"text": "Which one?", "answered": False}},
                {"type": "todo", "data": {"text": "a task"}},
            ],
        )
        document.meta.proposals_enabled = False
        save_document(document)
        set_scratchpad_state(document.meta.slug)
        return document.meta.slug, [b.id for b in document.blocks]

    def test_it_flips_the_flag(self, with_question):
        slug, ids = with_question
        result = run(AnswerQuestionTool, block_id=ids[1])
        assert "answered" in result
        stored = load_document(slug)
        assert stored.get_block(ids[1]).data["answered"] is True

    def test_the_question_text_is_untouched(self, with_question):
        """The whole point of a narrow tool: the user's words survive."""
        slug, ids = with_question
        run(AnswerQuestionTool, block_id=ids[1])
        assert load_document(slug).get_block(ids[1]).data["text"] == "Which one?"

    def test_it_records_the_agent_as_the_last_writer(self, with_question):
        slug, ids = with_question
        run(AnswerQuestionTool, block_id=ids[1])
        meta = load_document(slug).get_block(ids[1]).meta
        assert meta.touched_by[-1] == "agent"
        # The creator is still the user; only the last writer moved.
        assert meta.author == "user"

    def test_it_advances_the_version_once(self, with_question):
        slug, ids = with_question
        before = load_document(slug).meta.version
        run(AnswerQuestionTool, block_id=ids[1])
        assert load_document(slug).meta.version == before + 1

    def test_the_reported_version_is_the_persisted_one(self, with_question):
        """Reading it inside the block reports the version it replaced."""
        slug, ids = with_question
        result = run(AnswerQuestionTool, block_id=ids[1])
        assert f"version {load_document(slug).meta.version}" in result

    def test_it_is_idempotent_and_does_not_bump_again(self, with_question):
        slug, ids = with_question
        run(AnswerQuestionTool, block_id=ids[1])
        after_first = load_document(slug).meta.version
        result = run(AnswerQuestionTool, block_id=ids[1])
        assert "already" in result
        assert load_document(slug).meta.version == after_first

    def test_a_non_question_block_is_refused_by_type(self, with_question):
        slug, ids = with_question
        result = run(AnswerQuestionTool, block_id=ids[2])
        assert "todo" in result
        assert "not a question" in result

    def test_a_refused_type_change_writes_nothing(self, with_question):
        slug, ids = with_question
        before = load_document(slug).meta.version
        run(AnswerQuestionTool, block_id=ids[2])
        assert load_document(slug).meta.version == before

    def test_an_unknown_block_is_reported(self, with_question):
        assert "No block" in run(AnswerQuestionTool, block_id="blk-nope")

    def test_an_empty_block_id_is_rejected(self, with_question):
        assert "block_id is required" in run(AnswerQuestionTool, block_id="")

    def test_the_change_is_queued_for_the_browser(self, with_question):
        """The browser learns about it through the ordinary write path."""
        from wichy.tools.notes.state import describe_pending

        slug, ids = with_question
        run(AnswerQuestionTool, block_id=ids[1])
        pending = describe_pending(slug)
        assert len(pending["changes"]) == 1
        assert pending["changes"][0]["block_id"] == ids[1]
        assert pending["changes"][0]["author"] == "agent"

    def test_the_revision_records_the_flip(self, with_question):
        slug, ids = with_question
        run(AnswerQuestionTool, block_id=ids[1])
        result = run(ReadRevisionsTool)
        assert f"blocks: {ids[1]}" in result


# ---------------------------------------------------------------------------
# Stage 6: the tool layer
# ---------------------------------------------------------------------------


class TestExpectedVersion:
    """A tool write can quote the version it read against.

    A stale quote is refused.
    """

    def test_quoting_the_current_version_is_accepted(self, scratchpad):
        slug, ids = scratchpad
        current = load_document(slug).meta.version
        result = run(
            WriteBlockTool,
            block_id=ids[1],
            new_content="quoted",
            expected_version=current,
        )
        assert "Updated" in result
        assert load_document(slug).get_block(ids[1]).data["text"] == "quoted"

    def test_quoting_a_stale_version_refuses_and_names_both(self, scratchpad):
        slug, ids = scratchpad
        stale = load_document(slug).meta.version
        # Someone else writes first: this is the user's edit the tool must not
        # silently discard. ids[1] and ids[2] are the paragraph and the todo.
        with locked_document(slug, None, author="user") as document:
            replace_block(document, ids[1], data={"text": "user edit"}, author="user")

        result = run(
            WriteBlockTool,
            block_id=ids[2],
            new_content="agent edit",
            expected_version=stale,
        )
        assert "changed since you read it" in result
        assert f"v{stale}" in result
        assert f"v{stale + 1}" in result
        assert "re-read" in result.lower()

    def test_a_refused_stale_write_changes_nothing(self, scratchpad):
        slug, ids = scratchpad
        stale = load_document(slug).meta.version
        with locked_document(slug, None, author="user") as document:
            replace_block(document, ids[1], data={"text": "user edit"}, author="user")
        before = load_document(slug).meta.version

        run(
            WriteBlockTool,
            block_id=ids[2],
            new_content="agent edit",
            expected_version=stale,
        )
        assert load_document(slug).meta.version == before
        assert load_document(slug).get_block(ids[2]).data["text"] == "a task"

    def test_omitting_the_version_still_writes_over_the_current_state(self, scratchpad):
        """The documented last-writer-wins mode must keep working."""
        slug, ids = scratchpad
        with locked_document(slug, None, author="user") as document:
            replace_block(document, ids[1], data={"text": "user edit"}, author="user")
        result = run(
            WriteBlockTool,
            block_id=ids[2],
            new_content="agent edit",
        )
        assert "Updated" in result
        assert load_document(slug).get_block(ids[2]).data["text"] == "agent edit"

    @pytest.mark.parametrize(
        "tool,kwargs",
        [
            (
                WriteBlockTool,
                {"block_id": "blk-a", "new_content": "x"},
            ),
            (InsertBlockTool, {"block_type": "paragraph", "new_content": "x"}),
            (DeleteBlockTool, {"block_id": "blk-a"}),
            (MoveBlockTool, {"block_id": "blk-a"}),
            (AnswerQuestionTool, {"block_id": "blk-a"}),
        ],
    )
    def test_every_write_tool_accepts_the_parameter(self, scratchpad, tool, kwargs):
        assert "expected_version" in tool.parameters_model.model_fields

    def test_a_bool_expected_version_is_refused(self, scratchpad):
        slug, ids = scratchpad
        assert "must be an integer" in run(
            DeleteBlockTool, block_id=ids[0], expected_version=True
        )

    def test_a_string_expected_version_is_refused(self, scratchpad):
        slug, ids = scratchpad
        assert "must be an integer" in run(
            DeleteBlockTool, block_id=ids[0], expected_version="1"
        )

    def test_a_refused_type_check_writes_nothing(self, scratchpad):
        slug, ids = scratchpad
        before = load_document(slug).meta.version
        run(DeleteBlockTool, block_id=ids[0], expected_version=True)
        assert load_document(slug).meta.version == before


class TestWriteErrorsAreNotReadErrors:
    """A failed save reports a WRITE failure, not a read failure."""

    @pytest.mark.parametrize(
        "tool,kwargs_for",
        [
            (
                WriteBlockTool,
                lambda ids: {"block_id": ids[1], "new_content": "x"},
            ),
            (
                InsertBlockTool,
                lambda ids: {"block_type": "paragraph", "new_content": "x"},
            ),
            (DeleteBlockTool, lambda ids: {"block_id": ids[1]}),
            (MoveBlockTool, lambda ids: {"block_id": ids[1]}),
        ],
    )
    def test_a_save_failure_mentions_the_write_and_re_reading(
        self, scratchpad, monkeypatch, tool, kwargs_for
    ):
        from wichy.tools.notes import blocks as blocks_mod

        slug, ids = scratchpad
        # An empty id names no block, and the refusal would arrive before the
        # write this test is about.
        kwargs = kwargs_for(ids)

        def exploding_save(document):
            raise OSError("disk on fire")

        monkeypatch.setattr(blocks_mod, "save_document", exploding_save)
        result = run(tool, **kwargs)
        assert "write" in result.lower()
        assert "uncertain" in result.lower()
        assert "read the note" in result.lower()
        # A write failure must not be reported as a read failure.
        assert "Could not read the note" not in result

    def test_the_document_is_unchanged_after_a_refused_write(self, scratchpad):
        slug, ids = scratchpad
        before = load_document(slug).meta.version
        run(
            WriteBlockTool,
            block_id="blk-nope",
            new_content="x",
        )
        assert load_document(slug).meta.version == before


class TestBothAuthorshipFieldsAreReported:
    """The two read tools must agree about who wrote a block."""

    def test_read_blocks_reports_author_and_last_writer(self, scratchpad):
        slug, ids = scratchpad
        run(
            WriteBlockTool,
            block_id=ids[1],
            new_content="agent wrote this",
        )
        result = run(ReadBlocksTool, block_id=ids[1])
        assert "author=user" in result
        assert "last-touched-by=agent" in result

    def test_read_note_reports_the_same_two_fields(self, scratchpad):
        """In block style, which is where metadata lives."""
        slug, ids = scratchpad
        run(
            WriteBlockTool,
            block_id=ids[1],
            new_content="agent wrote this",
        )
        result = run(ReadNoteTool, style="block")
        assert "author=user" in result
        assert "last-touched-by=agent" in result

    def test_the_labels_are_the_same_in_both_tools(self, scratchpad):
        """Two vocabularies for one fact make the agent guess."""
        slug, ids = scratchpad
        from_block_tool = run(ReadBlocksTool, block_id=ids[1])
        from_scratchpad = run(ReadNoteTool, style="block")
        for label in ("author=", "last-touched-by="):
            assert label in from_block_tool
            assert label in from_scratchpad


class TestNoOpWritesDoNotBump:
    """A write that changes nothing must not move the version.

    The browser never learns about a version it did not cause: the next save
    sends the version it loaded, and the bump makes it stale. An empty-op
    revision is also a lie in the history.
    """

    def test_a_repeated_write_reports_nothing_changed(self, scratchpad):
        slug, ids = scratchpad
        first = run(
            WriteBlockTool,
            block_id=ids[1],
            new_content="same",
        )
        assert "Updated" in first
        after_first = load_document(slug).meta.version

        second = run(
            WriteBlockTool,
            block_id=ids[1],
            new_content="same",
        )
        assert "nothing changed" in second
        assert load_document(slug).meta.version == after_first

    def test_a_noop_revision_is_not_recorded(self, scratchpad):
        slug, ids = scratchpad
        run(
            WriteBlockTool,
            block_id=ids[1],
            new_content="same",
        )
        before = run(ReadRevisionsTool)
        count_before = before.count("[rev ")

        run(
            WriteBlockTool,
            block_id=ids[1],
            new_content="same",
        )
        assert run(ReadRevisionsTool).count("[rev ") == count_before

    def test_the_browser_is_not_told_about_a_noop(self, scratchpad):
        """The queued-op side of the same rule."""
        from wichy.tools.notes.state import describe_pending

        slug, ids = scratchpad
        run(
            WriteBlockTool,
            block_id=ids[1],
            new_content="same",
        )
        describe_pending(slug)  # drain the first write's op by reading it

        run(
            WriteBlockTool,
            block_id=ids[1],
            new_content="same",
        )
        # Nothing NEW was queued by the second call: the first op is still the
        # only one, and it describes the first (real) change.
        from wichy.tools.notes.state import clear_agent_changes, peek_agent_changes

        clear_agent_changes(slug)
        run(
            WriteBlockTool,
            block_id=ids[1],
            new_content="same",
        )
        assert peek_agent_changes(slug) == []


class TestSinceIdIsTyped:
    """`since_id` accepted `true` while `limit` refused it, and read it as id 1."""

    def test_a_bool_since_id_is_refused(self, scratchpad):
        assert "must be an integer" in run(ReadRevisionsTool, since_id=True)

    def test_a_string_since_id_is_refused(self, scratchpad):
        assert "must be an integer" in run(ReadRevisionsTool, since_id="3")

    def test_an_integer_since_id_is_accepted(self, scratchpad):
        assert "revision(s)" in run(ReadRevisionsTool, since_id=0)


class TestIndexRangeDescriptions:
    def test_the_range_bounds_are_described_as_inclusive(self):
        """The agent sees only the schema, so the docstring is not enough."""
        schema = ReadBlocksTool().to_function_definition()
        props = schema["function"]["parameters"]["properties"]
        assert "inclusive" in props["start_index"]["description"]
        assert "inclusive" in props["end_index"]["description"]


# ---------------------------------------------------------------------------
# Read styles
# ---------------------------------------------------------------------------


class TestReadScratchpadStyles:
    """The default read is content, not metadata.

    Every block's author and raw JSON around its text is a lot of noise for a read
    whose purpose is usually "what does the scratchpad say". The ids still have to
    be there, because they are what a write targets.
    """

    def test_markdown_is_the_default(self, scratchpad):
        result = run(ReadNoteTool)
        assert "md" not in result.split("\n")[0]
        # Content, rendered as markdown.
        assert "## Title" in result
        assert "some text" in result

    def test_each_block_is_wrapped_in_a_tag_naming_its_id(self, scratchpad):
        slug, ids = scratchpad
        result = run(ReadNoteTool)
        for block_id in ids:
            assert f"<{block_id}>" in result
            assert f"</{block_id}>" in result

    def test_the_default_omits_the_raw_data_object(self, scratchpad):
        result = run(ReadNoteTool)
        assert '"text"' not in result
        assert "author=" not in result

    def test_block_style_shows_the_metadata_and_raw_data(self, scratchpad):
        slug, ids = scratchpad
        result = run(ReadNoteTool, style="block")
        assert "author=" in result
        assert "last-touched-by=" in result
        assert '"text": "some text"' in result

    def test_md_is_an_alias_for_markdown(self, scratchpad):
        assert run(ReadNoteTool, style="md") == run(ReadNoteTool)

    def test_the_style_is_case_insensitive(self, scratchpad):
        assert run(ReadNoteTool, style="BLOCK") == run(ReadNoteTool, style="block")

    def test_an_unknown_style_names_the_valid_ones(self, scratchpad):
        result = run(ReadNoteTool, style="fancy")
        assert "markdown" in result
        assert "block" in result

    def test_an_empty_style_is_the_default(self, scratchpad):
        assert run(ReadNoteTool, style="") == run(ReadNoteTool)

    def test_a_delimiter_block_still_has_an_addressable_id(self, notes_dir):
        """A block with no text of its own must not lose its id to an empty body."""
        document = create_document(
            "Delims",
            [
                {"type": "paragraph", "data": {"text": "above"}},
                {"type": "delimiter", "data": {}},
            ],
        )
        set_scratchpad_state(document.meta.slug)
        delimiter_id = document.blocks[1].id
        result = run(ReadNoteTool)
        assert f"<{delimiter_id}>" in result

    def test_the_header_reports_the_version(self, scratchpad):
        assert "version 1" in run(ReadNoteTool)

    def test_the_header_names_the_title(self, scratchpad):
        result = run(ReadNoteTool)
        assert "[Note: Scratch | version 1 | 3 blocks | proposals: off]" in result

    def test_an_untitled_note_degrades_to_the_unnamed_header(self, notes_dir):
        # ``create_document`` refuses an empty title (the sidebar must be able
        # to label a note), so an untitled document is one whose title was
        # blanked after creation. Loading it back gives meta.title == "".
        untitled = create_document(
            "Provisional", [{"type": "paragraph", "data": {"text": "x"}}]
        )
        untitled.meta.title = ""
        save_document(untitled)
        set_scratchpad_state(untitled.meta.slug)
        result = run(ReadNoteTool)
        assert "[Note | version 1 | 1 blocks | proposals: on]" in result
        assert "Note: " not in result


class TestGetBlock:
    def test_returns_one_block_in_full_detail(self, scratchpad):
        slug, ids = scratchpad
        result = run(GetBlockTool, block_id=ids[1])
        assert "some text" in result
        assert "author=" in result
        assert "## Title" not in result

    def test_an_unknown_id_is_reported(self, scratchpad):
        assert "No block" in run(GetBlockTool, block_id="blk-nope")

    def test_a_missing_id_is_reported(self, scratchpad):
        assert "required" in run(GetBlockTool)

    def test_it_matches_read_note_block_style_for_the_same_block(self, scratchpad):
        """The agent should not have to learn two formats for one block."""
        slug, ids = scratchpad
        from_all = run(ReadNoteTool, style="block")
        one = run(GetBlockTool, block_id=ids[1])
        # The header differs (document header vs one block), the block does not.
        # Both now append the proposal-mode/outcome section, so compare the block
        # body only.
        one_body = one.split("\n", 2)[2].split("\n\nProposal mode:")[0]
        assert one_body in from_all


class TestFindBlockIds:
    def test_finds_a_block_by_its_text(self, scratchpad):
        slug, ids = scratchpad
        result = run(FindBlockIdsTool, search_str="some text")
        assert ids[1] in result

    def test_matches_case_insensitively(self, scratchpad):
        slug, ids = scratchpad
        result = run(FindBlockIdsTool, search_str="SOME TEXT")
        assert ids[1] in result

    def test_matches_a_substring(self, scratchpad):
        slug, ids = scratchpad
        assert ids[1] in run(FindBlockIdsTool, search_str="ome tex")

    def test_it_returns_the_full_blocks_not_just_ids(self, scratchpad):
        """Otherwise the agent issues one get_block per hit to learn anything.

        The body is the stored data object, as in get_block and the block style of
        read_note, so a hit carries everything a follow-up write needs.
        """
        result = run(FindBlockIdsTool, search_str="a task")
        assert "author=" in result
        assert '"text": "a task"' in result

    def test_it_can_match_several_blocks_at_once(self, notes_dir):
        document = create_document(
            "Multi",
            [
                {"type": "paragraph", "data": {"text": "alpha one"}},
                {"type": "paragraph", "data": {"text": "alpha two"}},
                {"type": "paragraph", "data": {"text": "beta"}},
            ],
        )
        set_scratchpad_state(document.meta.slug)
        result = run(FindBlockIdsTool, search_str="alpha")
        assert document.blocks[0].id in result
        assert document.blocks[1].id in result
        assert document.blocks[2].id not in result

    def test_no_match_is_reported_with_the_search_and_the_total(self, scratchpad):
        result = run(FindBlockIdsTool, search_str="zzzz")
        assert "zzzz" in result
        assert "3" in result

    def test_a_missing_search_string_is_reported(self, scratchpad):
        assert "required" in run(FindBlockIdsTool)

    def test_it_searches_the_rendered_text_not_the_raw_data(self, notes_dir):
        """A field NAME is not content.

        Searching the raw JSON would report every checklist block for "checked",
        which is a schema key the agent never saw as text.
        """
        document = create_document(
            "Checklists",
            [
                {
                    "type": "checklist",
                    "data": {"items": [{"text": "milk", "checked": False}]},
                },
            ],
        )
        set_scratchpad_state(document.meta.slug)
        assert "No block" in run(FindBlockIdsTool, search_str="checked")
        # And the visible text does match.
        assert document.blocks[0].id in run(FindBlockIdsTool, search_str="milk")


class TestReadRevisionsMarksAnchors:
    """An anchor row is marked distinctly; ordinary rows keep their exact shape.

    It marks a state the agent can neither browse nor revert to, so it must not
    read as an ordinary revision.
    """

    def _write_log_with_anchor(self, slug):
        anchor = {
            "id": 1,
            "timestamp": "2026-01-01T00:00:00Z",
            "author": "system",
            "baseline": True,
            "version_from": 0,
            "version_to": 0,
            "ops": [],
            "summary": "History starts here.",
        }
        normal = {
            "id": 2,
            "timestamp": "2026-01-02T00:00:00Z",
            "author": "agent",
            "version_from": 1,
            "version_to": 2,
            "ops": [],
            "summary": "An edit",
        }
        revisions_path(slug).write_text(
            "".join(json.dumps(e) + "\n" for e in [anchor, normal]),
            encoding="utf-8",
        )

    def test_read_revisions_marks_anchors(self, scratchpad):
        slug, _ = scratchpad
        self._write_log_with_anchor(slug)

        result = run(ReadRevisionsTool)
        lines = result.splitlines()

        # Newest first: the ordinary row is byte-identical to today's shape.
        assert "[rev 2] 2026-01-02T00:00:00Z agent v1->v2 -- An edit" in lines
        # The anchor row carries the distinct marker as a suffix.
        assert (
            "[rev 1] 2026-01-01T00:00:00Z system v0->v0 -- History starts here."
            " [history anchor -- the start of recorded history; not a browsable"
            " state]" in lines
        )


# ---------------------------------------------------------------------------
# Proposal mode: an agent write becomes a pending proposal, not a write
# ---------------------------------------------------------------------------


class TestProposalMode:
    """With proposals on, a write tool records a proposal and changes nothing."""

    @pytest.fixture
    def proposed(self, notes_dir):
        document = create_document(
            "Shared",
            [
                {"type": "paragraph", "data": {"text": "one"}},
                {"type": "paragraph", "data": {"text": "two"}},
                {"type": "paragraph", "data": {"text": "three"}},
                {"type": "paragraph", "data": {"text": "four"}},
            ],
        )
        set_scratchpad_state(document.meta.slug)
        return document.meta.slug, [b.id for b in document.blocks]

    def test_a_write_proposes_instead_of_writing(self, proposed):
        slug, ids = proposed
        before = load_document(slug)
        result = run(WriteBlockTool, block_id=ids[0], new_content="changed")
        assert "review" in result.lower()
        after = load_document(slug)
        assert after.meta.version == before.meta.version
        assert [b.data for b in after.blocks] == [b.data for b in before.blocks]
        assert proposals_path(slug).exists()

    def test_the_read_header_reports_the_mode(self, proposed):
        assert "proposals: on" in run(ReadNoteTool)

    def test_mode_off_writes_directly(self, proposed):
        slug, ids = proposed
        document = load_document(slug)
        document.meta.proposals_enabled = False
        save_document(document)
        result = run(WriteBlockTool, block_id=ids[0], new_content="changed")
        assert "Updated block" in result
        assert not proposals_path(slug).exists()

    def test_each_write_tool_proposes(self, proposed):
        slug, ids = proposed
        run(WriteBlockTool, block_id=ids[0], new_content="x")
        run(ChangeBlockTypeTool, block_id=ids[1], new_type="todo")
        run(DeleteBlockTool, block_id=ids[2])
        run(InsertBlockTool, block_type="paragraph", new_content="five")
        run(MoveBlockTool, block_id=ids[3])
        stored = load_proposals(slug)
        assert {p.kind for p in stored.values()} == {
            "write",
            "change_type",
            "delete",
            "insert",
            "move",
        }

    def test_a_proposal_records_the_base_version_and_fingerprint(self, proposed):
        slug, ids = proposed
        run(WriteBlockTool, block_id=ids[0], new_content="x")
        (proposal,) = load_proposals(slug).values()
        assert proposal.base_version == 1
        assert proposal.fingerprint is not None

    def test_a_stored_proposal_has_sequence_state_and_scope(self, proposed):
        slug, ids = proposed
        run(WriteBlockTool, block_id=ids[0], new_content="x")
        (proposal,) = load_proposals(slug).values()
        assert proposal.sequence == 1
        assert proposal.state == "pending"
        assert proposal.scope == "write"
        assert proposal.resolved is False

    def test_a_write_to_a_vanished_block_is_refused_not_proposed(self, proposed):
        slug, _ = proposed
        result = run(WriteBlockTool, block_id="blk-nope", new_content="x")
        assert "No block" in result
        assert not proposals_path(slug).exists()

    def test_markdown_refuses_a_proposal_too(self, notes_dir):
        (notes_dir / "legacy.md").write_text("# H\n", encoding="utf-8")
        set_scratchpad_state("legacy")
        result = run(InsertBlockTool, block_type="paragraph", new_content="x")
        assert result == MARKDOWN_WRITE_REFUSED
        assert not proposals_path("legacy").exists()

    @pytest.mark.parametrize(
        ("tool", "kwargs_for"),
        [
            (WriteBlockTool, lambda ids: {"block_id": ids[0], "new_content": "x"}),
            (
                InsertBlockTool,
                lambda ids: {"block_type": "paragraph", "new_content": "x"},
            ),
            (ChangeBlockTypeTool, lambda ids: {"block_id": ids[1], "new_type": "todo"}),
            (DeleteBlockTool, lambda ids: {"block_id": ids[2]}),
            (MoveBlockTool, lambda ids: {"block_id": ids[3]}),
        ],
        ids=["write", "insert", "change_type", "delete", "move"],
    )
    def test_a_corrupt_proposal_store_errors_without_writing(
        self, proposed, tool, kwargs_for
    ):
        slug, ids = proposed
        seeded = run(WriteBlockTool, block_id=ids[0], new_content="seed")
        assert "review" in seeded.lower()

        corrupt = b'{"not": "a proposal", "bytes": \xff\xfe}'
        proposals_path(slug).write_bytes(corrupt)
        document_before = document_path(slug).read_bytes()
        revisions_before = revisions_path(slug).read_bytes()

        result = run(tool, **kwargs_for(ids))

        assert "proposal store could not be read or written" in result
        assert "Could not read proposal file" in result
        assert proposals_path(slug).read_bytes() == corrupt
        assert document_path(slug).read_bytes() == document_before
        assert revisions_path(slug).read_bytes() == revisions_before


class TestProposalNoOpsAndRefusals:
    """Refused and no-op proposal requests leave no proposal or document trace."""

    @pytest.fixture
    def proposed(self, notes_dir):
        document = create_document(
            "Shared",
            [
                {"type": "paragraph", "data": {"text": "one"}},
                {"type": "paragraph", "data": {"text": "two"}},
                {"type": "question", "data": {"text": "which?", "answered": False}},
                {"type": "todo", "data": {"text": "a task"}},
            ],
        )
        set_scratchpad_state(document.meta.slug)
        return document.meta.slug, [b.id for b in document.blocks]

    @pytest.fixture
    def untouched(self, proposed):
        slug, ids = proposed
        document_path_before = document_path(slug).read_bytes()
        revisions_before = revisions_path(slug).read_bytes()
        version_before = load_document(slug).meta.version
        return slug, ids, document_path_before, revisions_before, version_before

    def assert_untouched(self, slug, doc_before, rev_before, version_before):
        assert not proposals_path(slug).exists()
        assert not proposal_state_path(slug).exists()
        assert document_path(slug).read_bytes() == doc_before
        assert revisions_path(slug).read_bytes() == rev_before
        assert load_document(slug).meta.version == version_before
        assert load_proposals(slug) == {}

    def test_noop_write_is_refused_and_writes_nothing(self, proposed, untouched):
        slug, ids, doc_before, rev_before, version_before = untouched
        result = run(WriteBlockTool, block_id=ids[0], new_content="one")
        assert result == f"Block {ids[0]} already has that content (nothing changed)."
        self.assert_untouched(slug, doc_before, rev_before, version_before)

    @pytest.mark.parametrize(
        ("tool", "kwargs_for", "expected"),
        [
            (
                ChangeBlockTypeTool,
                lambda ids: {"block_id": ids[0], "new_type": "paragraph"},
                lambda ids: f"Block {ids[0]} is already a paragraph (nothing changed).",
            ),
            (
                AnswerQuestionTool,
                lambda ids: {"block_id": ids[2]},
                lambda ids: f"Block {ids[2]} is already marked answered.",
            ),
        ],
        ids=["change_type", "answer"],
    )
    def test_other_noop_requests_are_refused(
        self, proposed, untouched, tool, kwargs_for, expected
    ):
        slug, ids, doc_before, rev_before, version_before = untouched
        if tool is AnswerQuestionTool:
            answered = load_document(slug)
            answered.get_block(ids[2]).data["answered"] = True
            save_document(answered)
            doc_before = document_path(slug).read_bytes()
            rev_before = revisions_path(slug).read_bytes()
            version_before = load_document(slug).meta.version
        result = run(tool, **kwargs_for(ids))
        assert result == expected(ids)
        self.assert_untouched(slug, doc_before, rev_before, version_before)

    @pytest.mark.parametrize("expected", [0, 999])
    def test_a_mismatched_expected_version_is_stale(
        self, proposed, untouched, expected
    ):
        slug, ids, doc_before, rev_before, version_before = untouched
        actual = load_document(slug).meta.version
        result = run(
            WriteBlockTool,
            block_id=ids[0],
            new_content="changed",
            expected_version=expected,
        )
        assert (
            f"The note changed since you read it (you expected v{expected}, "
            f"it is now v{actual})." in result
        )
        self.assert_untouched(slug, doc_before, rev_before, version_before)

    def test_a_mismatched_expected_version_does_not_supersede(self, proposed):
        slug, ids = proposed
        run(WriteBlockTool, block_id=ids[0], new_content="first")
        stored = load_proposals(slug)
        (first,) = stored
        actual = load_document(slug).meta.version
        result = run(
            WriteBlockTool,
            block_id=ids[0],
            new_content="second",
            expected_version=actual + 1,
        )
        assert "changed since you read it" in result
        after = load_proposals(slug)
        assert list(after) == [first]
        assert after[first].state == "pending"
        assert after[first].outcome is None

    def test_a_matching_expected_version_creates_a_proposal(self, proposed):
        slug, ids = proposed
        actual = load_document(slug).meta.version
        result = run(
            WriteBlockTool,
            block_id=ids[0],
            new_content="changed",
            expected_version=actual,
        )
        assert "pending review" in result
        (proposal,) = load_proposals(slug).values()
        assert proposal.base_version == actual
        assert load_document(slug).get_block(ids[0]).data["text"] == "one"
        assert load_document(slug).meta.version == actual

    @pytest.mark.parametrize(
        ("tool", "kwargs"),
        [
            (InsertBlockTool, {"block_type": "paragraph", "new_content": "x"}),
            (MoveBlockTool, {}),
        ],
        ids=["insert_missing_anchor", "move_missing_anchor"],
    )
    def test_a_missing_anchor_is_refused(self, proposed, untouched, tool, kwargs):
        slug, ids, doc_before, rev_before, version_before = untouched
        if tool is InsertBlockTool:
            result = run(tool, after_block_id="blk-nope", **kwargs)
            assert result == (
                "Cannot insert after 'blk-nope': no such block. "
                "Read the document to see the current block ids."
            )
        else:
            result = run(tool, block_id=ids[0], after_block_id="blk-nope", **kwargs)
            assert result == "Cannot move after 'blk-nope': no such block."
        self.assert_untouched(slug, doc_before, rev_before, version_before)

    def test_a_self_move_is_refused(self, proposed, untouched):
        slug, ids, doc_before, rev_before, version_before = untouched
        result = run(MoveBlockTool, block_id=ids[0], after_block_id=ids[0])
        assert result == "A block cannot be moved after itself."
        self.assert_untouched(slug, doc_before, rev_before, version_before)

    def test_a_colliding_hint_is_regenerated_until_free(self, proposed, monkeypatch):
        slug, ids = proposed
        taken, free = ids[0], "blk-free"
        sequence = iter([taken, taken, free, "blk-later"])
        monkeypatch.setattr(agent_tools_module, "_new_block_id", lambda: next(sequence))
        result = run(InsertBlockTool, block_type="paragraph", new_content="new")
        assert "pending review" in result
        (proposal,) = load_proposals(slug).values()
        assert proposal.block_id_hint == free
        assert not load_document(slug).has_block(free)

    def test_answer_uses_the_answer_scope_and_reports_the_stored_id(self, proposed):
        slug, ids = proposed
        result = run(AnswerQuestionTool, block_id=ids[2])
        (proposal,) = load_proposals(slug).values()
        assert result == (
            f"I proposed an edit to the pinned note (rewriting a block). "
            f"Proposal {proposal.id} is pending review; nothing has changed yet. "
            "The user decides whether to accept it."
        )
        assert proposal.scope == "answer"
        assert proposal.payload == {"answer": True}
        assert proposal.state == "pending"
        assert proposal.resolved is False
        assert load_document(slug).get_block(ids[2]).data["answered"] is False


class TestDirectModeNoOpAndRefusals:
    """The same refused requests keep their direct-mode behavior."""

    @pytest.fixture
    def direct(self, notes_dir):
        document = create_document(
            "Direct",
            [
                {"type": "paragraph", "data": {"text": "one"}},
                {"type": "paragraph", "data": {"text": "two"}},
            ],
        )
        document.meta.proposals_enabled = False
        save_document(document)
        set_scratchpad_state(document.meta.slug)
        return document.meta.slug, [b.id for b in document.blocks]

    def test_a_noop_write_still_reports_nothing_changed(self, direct):
        slug, ids = direct
        before = load_document(slug).meta.version
        result = run(WriteBlockTool, block_id=ids[0], new_content="one")
        assert result == f"Block {ids[0]} already has that content (nothing changed)."
        assert load_document(slug).meta.version == before

    def test_a_stale_write_still_reports_stale(self, direct):
        slug, ids = direct
        actual = load_document(slug).meta.version
        result = run(
            WriteBlockTool,
            block_id=ids[0],
            new_content="changed",
            expected_version=actual + 1,
        )
        assert "changed since you read it" in result
        assert load_document(slug).get_block(ids[0]).data["text"] == "one"
        assert load_document(slug).meta.version == actual

    def test_a_missing_anchor_still_reports_the_same_message(self, direct):
        slug, ids = direct
        before = load_document(slug)
        result = run(
            InsertBlockTool,
            block_type="paragraph",
            new_content="x",
            after_block_id="blk-nope",
        )
        assert "Cannot insert after 'blk-nope': no such block." in result
        after = load_document(slug)
        assert after.meta.version == before.meta.version
        assert [b.data for b in after.blocks] == [b.data for b in before.blocks]


# ---------------------------------------------------------------------------
# Stage 6: proposal outcome continuity on successful reads
# ---------------------------------------------------------------------------


from contextlib import contextmanager  # noqa: E402


@contextmanager
def _actual_context(context):
    """Establish a real execution context for one tool call."""
    from wichy.tools.notes import execution

    reset = execution.execution_hook(execution.execution_kwargs(context, "root"))
    try:
        yield context
    finally:
        reset()


class _RealContext:
    """Minimal stands-in only where a ContextHandler is unavailable; real tests
    below use ``ContextHandler`` itself."""


def _add_terminal(slug, proposal_id, kind="delete", **kwargs):
    proposal = Proposal(
        id=proposal_id,
        kind=kind,
        block_id=kwargs.pop("block_id", f"blk-{proposal_id}"),
        resolved=True,
        **kwargs,
    )
    return create_or_supersede(slug, proposal)


@pytest.fixture
def outcome_note(notes_dir):
    document = create_document(
        "Outcomes",
        [
            {"type": "paragraph", "data": {"text": "one"}},
            {"type": "paragraph", "data": {"text": "two"}},
        ],
    )
    set_scratchpad_state(document.meta.slug)
    return document.meta.slug, [b.id for b in document.blocks]


@pytest.fixture
def real_context(tmp_path, monkeypatch):
    """A real ContextHandler persisted under a temporary contexts directory."""
    from wichy.context.handler import ContextHandler

    monkeypatch.setattr(
        "wichy.context.handler.settings.contexts_dir", tmp_path / "contexts"
    )
    ctx = ContextHandler()
    ctx.append({"role": "user", "content": "hi"})
    return ctx


def _outcome_lines(result):
    return [line for line in result.splitlines() if line.startswith("- ")]


class TestOutcomeContinuity:
    def test_all_four_read_tools_expose_mode_and_outcome(
        self, outcome_note, real_context
    ):
        slug, ids = outcome_note
        _add_terminal(slug, "p-rejected")
        calls = {
            "read_note": lambda: run(ReadNoteTool, style="block"),
            "read_blocks": lambda: run(ReadBlocksTool),
            "get_block": lambda: run(GetBlockTool, block_id=ids[0]),
            "find_block_id_for_string": lambda: run(FindBlockIdsTool, search_str="one"),
        }
        for index, (name, call) in enumerate(calls.items()):
            with _actual_context(real_context):
                result = call()
            assert "Proposal mode: enabled" in result, name
            if index == 0:
                assert "p-rejected: rejected (sequence 1)" in result, name
            else:
                assert "p-rejected" not in result, name
            assert "replacement=" not in result and "applied=" not in result

    def test_read_note_markdown_style_is_unchanged(self, outcome_note, real_context):
        slug, _ = outcome_note
        _add_terminal(slug, "p-rejected")
        with _actual_context(real_context):
            result = run(ReadNoteTool)
        assert "Proposal mode:" not in result
        assert "p-rejected" not in result
        assert not [e for e in real_context.logs if e.get("kind")]

    def test_each_outcome_returned_exactly_once_per_context(
        self, outcome_note, real_context
    ):
        slug, _ = outcome_note
        _add_terminal(slug, "p-once")
        with _actual_context(real_context):
            first = run(ReadNoteTool, style="block")
            second = run(ReadNoteTool, style="block")
        assert "p-once: rejected (sequence 1)" in first
        assert "p-once" not in second
        assert "Proposal mode: enabled" in second
        cursor_logs = [e for e in real_context.logs if e.get("kind")]
        assert len(cursor_logs) == 1
        assert cursor_logs[0]["slug"] == slug
        assert cursor_logs[0]["last_sequence"] == 1

    def test_a_second_new_outcome_later_is_returned_alone(
        self, outcome_note, real_context
    ):
        slug, _ = outcome_note
        _add_terminal(slug, "p-first")
        with _actual_context(real_context):
            run(ReadNoteTool, style="block")
            _add_terminal(slug, "p-second")
            later = run(ReadNoteTool, style="block")
        assert "p-first" not in later
        assert "p-second: rejected (sequence 2)" in later

    def test_two_contexts_are_independent(self, outcome_note, tmp_path, monkeypatch):
        from wichy.context.handler import ContextHandler

        monkeypatch.setattr(
            "wichy.context.handler.settings.contexts_dir", tmp_path / "contexts"
        )
        slug, _ = outcome_note
        _add_terminal(slug, "p-shared")
        first = ContextHandler()
        first.append({"role": "user", "content": "a"})
        second = ContextHandler(custom_suffix="other")
        second.append({"role": "user", "content": "b"})
        with _actual_context(first):
            one = run(ReadNoteTool, style="block")
        with _actual_context(second):
            two = run(ReadNoteTool, style="block")
        with _actual_context(first):
            again = run(ReadNoteTool, style="block")
        assert "p-shared" in one and "p-shared" in two
        assert "p-shared" not in again

    def test_missing_context_repeats_without_writing_any_log(
        self, outcome_note, real_context
    ):
        slug, _ = outcome_note
        _add_terminal(slug, "p-nocontext")
        # No execution context established at all.
        first = run(ReadNoteTool, style="block")
        second = run(ReadNoteTool, style="block")
        assert "p-nocontext" in first and "p-nocontext" in second
        assert not [e for e in real_context.logs if e.get("kind")]

    def test_cursor_survives_save_reload_and_compaction(
        self, outcome_note, real_context
    ):
        from wichy.context.handler import context_from_file

        slug, _ = outcome_note
        _add_terminal(slug, "p-persist")
        with _actual_context(real_context):
            assert "p-persist" in run(ReadNoteTool, style="block")

        # Compaction re-persists every line, rebuilding logs from disk.
        real_context.tick()
        reloaded = context_from_file(real_context.path)
        with _actual_context(reloaded):
            result = run(ReadNoteTool, style="block")
        assert "p-persist" not in result
        assert "Proposal mode: enabled" in result
        assert len([e for e in reloaded.logs if e.get("kind")]) == 1

    def test_mode_off_and_no_outcomes_shows_mode_only(self, outcome_note, real_context):
        slug, _ = outcome_note
        document = load_document(slug)
        document.meta.proposals_enabled = False
        save_document(document)
        with _actual_context(real_context):
            result = run(ReadNoteTool, style="block")
        assert "Proposal mode: disabled" in result
        assert _outcome_lines(result) == []

    def test_missing_proposal_file_is_normal_empty(self, outcome_note, real_context):
        slug, _ = outcome_note
        assert not proposals_path(slug).exists()
        with _actual_context(real_context):
            result = run(ReadNoteTool, style="block")
        assert "Proposal mode: enabled" in result
        assert _outcome_lines(result) == []
        assert not [e for e in real_context.logs if e.get("kind")]

    def test_superseded_and_accepted_ids_are_reported(self, outcome_note, real_context):
        slug, _ = outcome_note
        create_or_supersede(slug, Proposal(id="p-old", kind="delete", block_id="blk-x"))
        create_or_supersede(slug, Proposal(id="p-new", kind="delete", block_id="blk-x"))
        create_or_supersede(
            slug, Proposal(id="p-accepted", kind="delete", block_id="blk-y")
        )
        record_accepted_outcome(
            slug,
            "p-accepted",
            applied_version=4,
            applied_block_id="blk-y",
        )
        with _actual_context(real_context):
            result = run(ReadNoteTool, style="block")
        assert "p-old: superseded" in result
        assert "replacement=p-new" in result
        assert "p-accepted: accepted" in result
        assert "applied=blk-y" in result
        # The still-pending replacement is not an outcome.
        assert "p-new:" not in result

    def test_fifty_outcome_bound(self, outcome_note, real_context):
        slug, _ = outcome_note
        for index in range(MAX_TERMINAL_OUTCOMES + 5):
            _add_terminal(slug, f"p-{index:03d}")
        with _actual_context(real_context):
            result = run(ReadNoteTool, style="block")
        lines = _outcome_lines(result)
        assert len(lines) == MAX_TERMINAL_OUTCOMES
        # Oldest pruned: the retained set starts after the first five.
        assert "p-000" not in result
        assert "p-054" in result

    def test_corrupt_store_errors_without_advancing(self, outcome_note, real_context):
        slug, _ = outcome_note
        _add_terminal(slug, "p-safe")
        good = proposals_path(slug).read_text(encoding="utf-8")
        proposals_path(slug).write_bytes(b'{"bad": "bytes", "x": \xff\xfe}')
        with _actual_context(real_context):
            failed = run(ReadNoteTool, style="block")
        assert "Proposal outcomes could not be read" in failed
        assert "p-safe" not in failed
        assert not [e for e in real_context.logs if e.get("kind")]

        proposals_path(slug).write_text(good, encoding="utf-8")
        with _actual_context(real_context):
            recovered = run(ReadNoteTool, style="block")
        assert "p-safe: rejected" in recovered

    def test_no_match_reads_do_not_advance(self, outcome_note, real_context):
        slug, _ = outcome_note
        _add_terminal(slug, "p-await")
        with _actual_context(real_context):
            missing = run(FindBlockIdsTool, search_str="not-there")
            unknown = run(GetBlockTool, block_id="blk-missing")
            empty = run(ReadBlocksTool, filter_type="delimiter")
        for result in (missing, unknown, empty):
            assert "p-await" not in result
        assert not [e for e in real_context.logs if e.get("kind")]
        with _actual_context(real_context):
            assert "p-await" in run(ReadNoteTool, style="block")
