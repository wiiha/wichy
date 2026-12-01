"""Tests for the proposal store and its HTTP routes.

Grouped by what each group defends: the per-note mode flag, the file lifecycle,
supersede-per-target, and the accept/reject transitions against the document.
"""

from __future__ import annotations

import json

import pytest
from flask import Blueprint, Flask

from wichy.config import settings
from wichy.tools.notes import api
from wichy.tools.notes import proposals as proposals_module
from wichy.tools.notes.agent_tools import _propose_or_none
from wichy.tools.notes.blocks import (
    load_document,
    revisions_path,
    save_document,
)
from wichy.tools.notes.models import Proposal, ProposalOutcome
from wichy.tools.notes.proposals import (
    MAX_TERMINAL_OUTCOMES,
    ProposalStoreError,
    clear_recovery,
    create_or_supersede,
    fingerprint_block,
    forget_proposals,
    load_proposal_state,
    load_proposals,
    proposal_state_path,
    proposals_path,
    record_accepted_insert,
    read_outcomes,
    record_recovery,
    resolve_proposal,
    save_proposal_state,
    save_proposals,
)
from wichy.tools.notes.state import reset_state

PREFIX = "/tools/notes"


@pytest.fixture
def notes_dir(tmp_path, monkeypatch):
    target = tmp_path / "notes"
    monkeypatch.setattr(settings, "notes_dir_name", str(target))
    target.mkdir(parents=True, exist_ok=True)
    reset_state()
    yield target
    reset_state()


@pytest.fixture
def client(notes_dir):
    app = Flask(__name__)
    app.config["TESTING"] = True
    bp = Blueprint("notes", __name__, url_prefix=PREFIX)
    api.register_routes(bp)
    app.register_blueprint(bp)
    with app.test_client() as client:
        yield client


def create(client, title="My Note", content=""):
    payload = {"title": title, "content": content}
    response = client.post(f"{PREFIX}/api/notes", json=payload)
    assert response.status_code == 201, response.get_data(as_text=True)
    return response.get_json()


def make_legacy(notes_dir, slug="legacy"):
    (notes_dir / f"{slug}.md").write_text(
        "---\ntitle: Legacy\n---\n# H\n\ntext\n", encoding="utf-8"
    )


def add_proposal(slug, kind, **kwargs):
    proposal = Proposal(id=kwargs.pop("id", f"prop-{kind}"), kind=kind, **kwargs)
    create_or_supersede(slug, proposal)
    return proposal


def stamp(index):
    """A deterministic, strictly increasing creation timestamp."""
    return f"2024-01-01T00:{index // 60:02d}:{index % 60:02d}+00:00"


def add_terminal(slug, proposal_id, index, kind="delete", **kwargs):
    """Store an already resolved proposal with a deterministic creation time."""
    proposal = Proposal(
        id=proposal_id,
        kind=kind,
        block_id=kwargs.pop("block_id", f"blk-{proposal_id}"),
        created=stamp(index),
        resolved=True,
        **kwargs,
    )
    create_or_supersede(slug, proposal)
    return proposal


def raw_proposals(slug):
    return json.loads(proposals_path(slug).read_text(encoding="utf-8"))


class TestMode:
    def test_defaults_on_and_round_trips(self, client):
        slug = create(client)["slug"]
        assert client.get(f"{PREFIX}/api/notes/{slug}/proposals-mode").get_json() == {
            "enabled": True
        }
        assert client.post(
            f"{PREFIX}/api/notes/{slug}/proposals-mode", json={"enabled": False}
        ).get_json() == {"enabled": False}
        assert client.get(f"{PREFIX}/api/notes/{slug}/proposals-mode").get_json() == {
            "enabled": False
        }

    def test_unknown_slug_404(self, client):
        assert client.get(f"{PREFIX}/api/notes/nope/proposals-mode").status_code == 404
        assert (
            client.post(
                f"{PREFIX}/api/notes/nope/proposals-mode", json={"enabled": True}
            ).status_code
            == 404
        )

    def test_markdown_reads_enabled_but_write_refused(self, client, notes_dir):
        make_legacy(notes_dir)
        assert client.get(f"{PREFIX}/api/notes/legacy/proposals-mode").get_json() == {
            "enabled": True
        }
        response = client.post(
            f"{PREFIX}/api/notes/legacy/proposals-mode", json={"enabled": False}
        )
        assert response.status_code == 409


class TestStore:
    def test_create_writes_file_without_touching_document(self, client, notes_dir):
        slug = create(client)["slug"]
        before = client.get(f"{PREFIX}/api/notes/{slug}").get_json()["meta"]["version"]
        revisions_before = revisions_path(slug).read_text(encoding="utf-8")
        add_proposal(slug, "delete", block_id="blk-x")
        assert proposals_path(slug).exists()
        after = client.get(f"{PREFIX}/api/notes/{slug}").get_json()["meta"]["version"]
        assert before == after
        assert revisions_path(slug).read_text(encoding="utf-8") == revisions_before

    def test_supersede_replaces_same_target(self, client):
        slug = create(client)["slug"]
        add_proposal(slug, "delete", block_id="blk-x", id="first")
        add_proposal(slug, "delete", block_id="blk-x", id="second")
        stored = load_proposals(slug)
        assert set(stored) == {"first", "second"}
        superseded = stored["first"]
        assert superseded.state == "superseded"
        assert superseded.resolved is True
        assert superseded.outcome is not None
        assert superseded.outcome.state == "superseded"
        assert superseded.outcome.replacement_proposal_id == "second"
        assert stored["second"].state == "pending"
        assert stored["second"].resolved is False

    def test_supersede_keeps_other_targets(self, client):
        slug = create(client)["slug"]
        add_proposal(slug, "delete", block_id="blk-x", id="a")
        add_proposal(slug, "move", block_id="blk-y", id="b")
        add_proposal(slug, "delete", block_id="blk-x", id="c")
        stored = load_proposals(slug)
        assert set(stored) == {"a", "b", "c"}
        assert stored["a"].state == "superseded"
        assert stored["a"].outcome.replacement_proposal_id == "c"
        assert stored["b"].state == "pending"
        assert stored["c"].state == "pending"

    def test_get_lists_only_unresolved_with_version(self, client):
        slug = create(client)["slug"]
        add_proposal(slug, "delete", block_id="blk-x", id="open")
        resolved = Proposal(id="done", kind="delete", block_id="blk-y", resolved=True)
        create_or_supersede(slug, resolved)
        body = client.get(f"{PREFIX}/api/notes/{slug}/proposals").get_json()
        assert [p["id"] for p in body["proposals"]] == ["open"]
        assert body["version"] == 1

    def test_reject_retains_outcome_and_never_changes_document(self, client):
        slug = _review_note().meta.slug
        _propose(
            slug,
            "write",
            id="p1",
            block_id="blk-a",
            payload={"text": "rejected"},
        )
        revisions_before = revisions_path(slug).read_text(encoding="utf-8")
        response = client.post(f"{PREFIX}/api/notes/{slug}/proposals/p1/reject")
        body = response.get_json()
        assert response.status_code == 200
        assert body["proposals"] == []
        assert body["version"] == 1
        assert body["outcome"]["state"] == "rejected"
        assert (
            client.get(f"{PREFIX}/api/notes/{slug}/proposals").get_json()["proposals"]
            == []
        )
        stored = load_proposals(slug)["p1"]
        assert stored.state == "rejected"
        assert stored.resolved is True
        assert stored.outcome.state == "rejected"
        assert (
            client.get(f"{PREFIX}/api/notes/{slug}").get_json()["meta"]["version"] == 1
        )
        assert revisions_path(slug).read_text(encoding="utf-8") == revisions_before

    def test_reject_conflicted_records_dismissed(self, client):
        slug = create(client)["slug"]
        # Missing target: a conflict, so rejecting dismisses rather than rejects.
        add_proposal(slug, "delete", block_id="blk-missing", id="c1")
        body = client.post(f"{PREFIX}/api/notes/{slug}/proposals/c1/reject").get_json()
        assert body["outcome"]["state"] == "dismissed"
        assert body["proposals"] == []
        stored = load_proposals(slug)["c1"]
        assert stored.state == "dismissed"
        assert stored.outcome.state == "dismissed"

    def test_repeated_reject_is_byte_idempotent(self, client):
        slug = _review_note().meta.slug
        _propose(
            slug,
            "write",
            id="p1",
            block_id="blk-a",
            payload={"text": "rejected"},
        )
        first = client.post(f"{PREFIX}/api/notes/{slug}/proposals/p1/reject")
        assert first.status_code == 200
        after_first = proposals_path(slug).read_bytes()
        outcome_first = first.get_json()["outcome"]
        again = client.post(f"{PREFIX}/api/notes/{slug}/proposals/p1/reject")
        assert again.status_code == 200
        assert proposals_path(slug).read_bytes() == after_first
        assert again.get_json()["outcome"] == outcome_first
        assert again.get_json()["outcome"]["state"] == "rejected"

    def _accepted_proposal(self, slug, proposal_id):
        proposal = Proposal(
            id=proposal_id,
            kind="delete",
            block_id="blk-x",
            resolved=True,
            state="accepted",
            outcome=ProposalOutcome(state="accepted", applied_version=1),
        )
        create_or_supersede(slug, proposal)
        return proposal

    def test_reject_accepted_is_structured_409(self, client):
        slug = create(client)["slug"]
        self._accepted_proposal(slug, "acc")
        before = proposals_path(slug).read_bytes()
        response = client.post(f"{PREFIX}/api/notes/{slug}/proposals/acc/reject")
        body = response.get_json()
        assert response.status_code == 409
        assert body["reason"] == "proposal_invalid"
        assert body["proposal"]["id"] == "acc"
        assert body["version"] == 1
        assert body["proposals"] == []
        assert proposals_path(slug).read_bytes() == before

    def test_reject_superseded_is_structured_409(self, client):
        slug = create(client)["slug"]
        add_proposal(slug, "delete", block_id="blk-x", id="first")
        add_proposal(slug, "delete", block_id="blk-x", id="second")
        # "first" was superseded by "second"; rejecting it must not rewrite it.
        response = client.post(f"{PREFIX}/api/notes/{slug}/proposals/first/reject")
        body = response.get_json()
        assert response.status_code == 409
        assert body["reason"] == "proposal_invalid"
        assert body["proposal"]["id"] == "first"
        assert body["version"] == 1
        assert [p["id"] for p in body["proposals"]] == ["second"]
        assert load_proposals(slug)["first"].state == "superseded"

    def test_reject_unknown_is_404(self, client):
        slug = create(client)["slug"]
        response = client.post(f"{PREFIX}/api/notes/{slug}/proposals/missing/reject")
        assert response.status_code == 404
        assert load_proposals(slug) == {}

    def test_reject_unknown_note_is_404(self, client):
        response = client.post(f"{PREFIX}/api/notes/nope/proposals/p1/reject")
        assert response.status_code == 404

    def test_reject_corrupt_store_is_500_and_preserved(self, client):
        slug = create(client)["slug"]
        add_proposal(slug, "delete", block_id="blk-x", id="p1")
        proposals_path(slug).write_text("{not valid json", encoding="utf-8")
        corrupt = proposals_path(slug).read_bytes()
        response = client.post(f"{PREFIX}/api/notes/{slug}/proposals/p1/reject")
        assert response.status_code == 500
        assert proposals_path(slug).read_bytes() == corrupt


class TestAccept:
    def _make_note(self, client):
        return create(client, "Doc", "# H\n\nsome text")

    def test_accept_write_applies_one_revision(self, client):
        slug = self._make_note(client)["slug"]
        document = load_document(slug)
        target = document.blocks[1]
        proposal = Proposal(
            id="prop-write",
            kind="write",
            block_id=target.id,
            payload={"text": "new text"},
        )
        assert _propose_or_none(slug, proposal) is not None
        response = client.post(
            f"{PREFIX}/api/notes/{slug}/proposals/prop-write/accept",
            json={"version": 1},
        )
        body = response.get_json()
        assert response.status_code == 200, body
        assert body["version"] == 2
        assert body["applied"] == {"block_id": target.id, "noop": False}
        assert body["proposals"] == []
        doc = load_document(slug)
        assert doc.blocks[1].data["text"] == "new text"
        entries = [
            json.loads(line)
            for line in revisions_path(slug).read_text(encoding="utf-8").splitlines()
        ]
        assert entries[-1]["author"] == "agent"

    def test_accept_insert_uses_reserved_id(self, client):
        slug = self._make_note(client)["slug"]
        proposal = Proposal(
            id="prop-insert",
            kind="insert",
            block_id_hint="blk-reserved",
            payload={"type": "paragraph", "text": "added"},
        )
        assert _propose_or_none(slug, proposal) is not None
        response = client.post(
            f"{PREFIX}/api/notes/{slug}/proposals/prop-insert/accept",
            json={"version": 1},
        )
        body = response.get_json()
        assert response.status_code == 200, body
        assert body["applied"] == {"block_id": "blk-reserved", "noop": False}
        assert load_document(slug).has_block("blk-reserved")

    def test_stale_unrelated_version_accept_succeeds(self, client):
        slug = self._make_note(client)["slug"]
        document = load_document(slug)
        target = document.blocks[1]
        proposal = Proposal(
            id="prop-write",
            kind="write",
            block_id=target.id,
            payload={"text": "new"},
        )
        assert _propose_or_none(slug, proposal) is not None
        response = client.post(
            f"{PREFIX}/api/notes/{slug}/proposals/prop-write/accept",
            json={"version": 5},
        )
        body = response.get_json()
        assert response.status_code == 200, body
        assert body["version"] == 2
        assert load_document(slug).get_block(target.id).data["text"] == "new"

    def test_changed_fingerprint_409_leaves_document(self, client):
        slug = self._make_note(client)["slug"]
        document = load_document(slug)
        target = document.blocks[1]
        proposal = Proposal(
            id="prop-write",
            kind="write",
            block_id=target.id,
            payload={"text": "new"},
        )
        assert _propose_or_none(slug, proposal) is not None
        stored = load_proposals(slug)
        stored["prop-write"].fingerprint = "deadbeef"
        save_proposals(slug, stored)
        response = client.post(
            f"{PREFIX}/api/notes/{slug}/proposals/prop-write/accept",
            json={"version": 1},
        )
        body = response.get_json()
        assert response.status_code == 409, body
        assert body["reason"] == "target_changed"
        assert load_document(slug).meta.version == 1

    def test_second_accept_of_insert_is_noop(self, client):
        slug = self._make_note(client)["slug"]
        proposal = Proposal(
            id="prop-insert",
            kind="insert",
            block_id_hint="blk-reserved",
            payload={"type": "paragraph", "text": "added"},
        )
        assert _propose_or_none(slug, proposal) is not None
        first = client.post(
            f"{PREFIX}/api/notes/{slug}/proposals/prop-insert/accept",
            json={"version": 1},
        )
        assert first.status_code == 200, first.get_data(as_text=True)
        response = client.post(
            f"{PREFIX}/api/notes/{slug}/proposals/prop-insert/accept",
            json={"version": 2},
        )
        body = response.get_json()
        assert response.status_code == 200, body
        assert body["applied"]["noop"] is True
        assert body["version"] == 2
        assert body["outcome"] == first.get_json()["outcome"]
        doc = load_document(slug)
        assert [b.id for b in doc.blocks].count("blk-reserved") == 1


class TestFileLifecycle:
    def test_rename_moves_and_delete_removes(self, client, notes_dir):
        slug = create(client, "Movable")["slug"]
        add_proposal(slug, "delete", block_id="blk-x")
        assert proposals_path(slug).exists()
        renamed = client.put(
            f"{PREFIX}/api/notes/{slug}",
            json={"version": 1, "meta": {"title": "Moved Away"}},
        )
        assert renamed.status_code == 200, renamed.get_data(as_text=True)
        moved_slug = renamed.get_json()["slug"]
        assert moved_slug != slug
        assert proposals_path(moved_slug).exists()
        assert not proposals_path(slug).exists()
        assert client.delete(f"{PREFIX}/api/notes/{moved_slug}").status_code == 200
        assert not proposals_path(moved_slug).exists()


class TestAcceptedInsertOps:
    """An accepted insert records exactly one added block, not the whole note."""

    def test_an_insert_revision_adds_one_block(self, client, notes_dir):
        from wichy.tools.notes.blocks import create_document
        from wichy.tools.notes import set_scratchpad_state
        from wichy.tools.notes.revisions import get_revision

        document = create_document(
            "Big",
            [
                {"type": "paragraph", "data": {"text": "one"}},
                {"type": "paragraph", "data": {"text": "two"}},
                {"type": "paragraph", "data": {"text": "three"}},
            ],
        )
        slug = document.meta.slug
        set_scratchpad_state(slug)
        version = document.meta.version
        proposal = Proposal(
            id="prop-insert",
            kind="insert",
            anchor_id=None,
            payload={"type": "paragraph", "text": "four"},
            block_id_hint="blk-hint0001",
        )
        assert _propose_or_none(slug, proposal) is not None
        response = client.post(
            f"{PREFIX}/api/notes/{slug}/proposals/prop-insert/accept",
            json={"version": version},
        )
        assert response.status_code == 200, response.get_data(as_text=True)
        new_version = response.get_json()["version"]

        after = client.get(f"{PREFIX}/api/notes/{slug}").get_json()
        assert len(after["blocks"]) == 4

        entry = get_revision(slug, new_version)
        adds = [op for op in entry["ops"] if op["op"] == "add"]
        assert len(adds) == 1, entry["ops"]
        assert adds[0]["block_id"] == "blk-hint0001"


class TestAnswerQuestionProposal:
    def test_an_answer_is_proposed_and_applied_as_a_flag(self, client, notes_dir):
        from wichy.tools.notes.agent_tools import AnswerQuestionTool
        from wichy.tools.notes.blocks import create_document
        from wichy.tools.notes import set_scratchpad_state

        document = create_document(
            "Q", [{"type": "question", "data": {"text": "Which?", "answered": False}}]
        )
        set_scratchpad_state(document.meta.slug)
        block_id = document.blocks[0].id

        result = AnswerQuestionTool().execute(block_id=block_id)
        assert "review" in result.lower()
        (proposal,) = load_proposals(document.meta.slug).values()
        assert proposal.payload == {"answer": True}

        version = load_document(document.meta.slug).meta.version
        response = client.post(
            f"{PREFIX}/api/notes/{document.meta.slug}/proposals/{proposal.id}/accept",
            json={"version": version},
        )
        assert response.status_code == 200, response.get_data(as_text=True)
        block = load_document(document.meta.slug).blocks[0]
        assert block.data["answered"] is True
        assert block.data["text"] == "Which?"


class TestSequenceOrdering:
    """Same-anchor inserts survive independently with increasing sequences."""

    def test_same_anchor_inserts_all_survive_with_increasing_sequences(self, client):
        slug = create(client)["slug"]
        for index in range(4):
            add_proposal(
                slug,
                "insert",
                id=f"ins-{index}",
                anchor_id="anchor-1",
                block_id_hint=f"blk-{index}",
                payload={"type": "paragraph", "text": str(index)},
            )
        stored = load_proposals(slug)
        assert set(stored) == {"ins-0", "ins-1", "ins-2", "ins-3"}
        sequences = [stored[f"ins-{i}"].sequence for i in range(4)]
        assert sequences == [1, 2, 3, 4]
        assert all(
            p.state == "pending" and p.resolved is False for p in stored.values()
        )
        assert load_proposal_state(slug)["next_sequence"] == 5


class TestScopedSupersession:
    """Write and change_type share a scope; delete, move, answer stay separate."""

    def test_write_and_change_type_supersede_each_other(self, client):
        slug = create(client)["slug"]
        add_proposal(slug, "write", id="w1", block_id="blk-x")
        add_proposal(slug, "change_type", id="c1", block_id="blk-x")
        add_proposal(slug, "change_type", id="c2", block_id="blk-x")
        stored = load_proposals(slug)
        assert stored["w1"].state == "superseded"
        assert stored["w1"].outcome.replacement_proposal_id == "c1"
        assert stored["c1"].state == "superseded"
        assert stored["c1"].outcome.replacement_proposal_id == "c2"
        assert stored["c2"].state == "pending"

    def test_delete_move_answer_are_independent_on_one_block(self, client):
        slug = create(client)["slug"]
        add_proposal(slug, "delete", id="d1", block_id="blk-x")
        add_proposal(slug, "move", id="m1", block_id="blk-x")
        add_proposal(slug, "write", id="a1", block_id="blk-x", payload={"answer": True})
        add_proposal(slug, "delete", id="d2", block_id="blk-x")
        stored = load_proposals(slug)
        assert stored["d1"].state == "superseded"
        assert stored["d1"].outcome.replacement_proposal_id == "d2"
        assert stored["m1"].state == "pending"
        assert stored["a1"].state == "pending"
        assert stored["d2"].state == "pending"

    def test_unknown_legacy_kind_neither_supersedes_nor_is_superseded(self, client):
        slug = create(client)["slug"]
        save_proposals(
            slug,
            {
                "legacy": Proposal(
                    id="legacy",
                    kind="teleport",
                    block_id="blk-x",
                    sequence=1,
                    state="pending",
                )
            },
        )
        add_proposal(slug, "write", id="valid", block_id="blk-x")
        stored = load_proposals(slug)
        assert stored["legacy"].state == "pending"
        assert stored["legacy"].resolved is False
        assert stored["legacy"].outcome is None
        assert stored["valid"].state == "pending"
        assert stored["valid"].outcome is None

    def test_new_unknown_kind_rejected(self, client):
        slug = create(client)["slug"]
        with pytest.raises(ProposalStoreError):
            create_or_supersede(slug, Proposal(id="odd", kind="teleport", block_id="b"))
        assert load_proposals(slug) == {}

    def test_old_superseded_outcome_and_replacement_id_are_retained(self, client):
        slug = create(client)["slug"]
        add_proposal(slug, "write", id="first", block_id="blk-x")
        add_proposal(slug, "change_type", id="second", block_id="blk-x")
        add_proposal(slug, "change_type", id="third", block_id="blk-x")
        add_proposal(slug, "delete", id="fourth", block_id="blk-x")
        stored = load_proposals(slug)
        first = stored["first"]
        assert first.state == "superseded"
        assert first.resolved is True
        assert first.outcome is not None
        assert first.outcome.state == "superseded"
        assert first.outcome.replacement_proposal_id == "second"
        assert stored["second"].state == "superseded"
        assert stored["second"].outcome is not None
        assert stored["second"].outcome.replacement_proposal_id == "third"
        assert stored["third"].state == "pending"
        assert stored["fourth"].state == "pending"


class TestCorruption:
    """Strict errors and byte-for-byte preservation of unreadable storage."""

    @pytest.mark.parametrize(
        "raw",
        [
            b"{not valid json",
            b"[]",
            b'{"broken": {"kind": "delete"}}',
        ],
        ids=["malformed-json", "non-object-json", "invalid-proposal"],
    )
    def test_corrupt_proposal_file_errors_and_preserves_bytes(self, notes_dir, raw):
        slug = "corrupt-note"
        proposals_path(slug).write_bytes(raw)
        assert not proposal_state_path(slug).exists()

        with pytest.raises(ProposalStoreError):
            load_proposals(slug)
        assert proposals_path(slug).read_bytes() == raw

        with pytest.raises(ProposalStoreError):
            create_or_supersede(slug, Proposal(id="new", kind="delete", block_id="b"))
        assert proposals_path(slug).read_bytes() == raw
        assert not proposal_state_path(slug).exists()

        with pytest.raises(ProposalStoreError):
            save_proposals(slug, {})
        assert proposals_path(slug).read_bytes() == raw
        assert not proposal_state_path(slug).exists()

    def test_corrupt_auxiliary_state_errors_and_preserves_both_files(self, notes_dir):
        slug = "corrupt-aux-note"
        add_proposal(slug, "delete", id="keep", block_id="blk-x")
        proposal_bytes = proposals_path(slug).read_bytes()
        corrupt = b"{bad auxiliary"
        proposal_state_path(slug).write_bytes(corrupt)

        with pytest.raises(ProposalStoreError):
            load_proposal_state(slug)
        assert proposal_state_path(slug).read_bytes() == corrupt

        with pytest.raises(ProposalStoreError):
            create_or_supersede(slug, Proposal(id="new", kind="delete", block_id="b"))
        assert proposal_state_path(slug).read_bytes() == corrupt
        assert proposals_path(slug).read_bytes() == proposal_bytes

        with pytest.raises(ProposalStoreError):
            save_proposals(slug, {})
        assert proposal_state_path(slug).read_bytes() == corrupt
        assert proposals_path(slug).read_bytes() == proposal_bytes

    def test_direct_save_state_preserves_corrupt_existing_bytes(self, notes_dir):
        slug = "direct-save-corrupt"
        corrupt = b"{not json"
        proposal_state_path(slug).write_bytes(corrupt)

        with pytest.raises(ProposalStoreError):
            save_proposal_state(
                slug,
                {"next_sequence": 5, "accepted_inserts": [], "recovery": []},
            )
        assert proposal_state_path(slug).read_bytes() == corrupt

    def test_direct_save_state_writes_when_no_existing_file(self, notes_dir):
        slug = "direct-save-fresh"
        save_proposal_state(
            slug,
            {"next_sequence": 3, "accepted_inserts": [], "recovery": []},
        )
        assert load_proposal_state(slug)["next_sequence"] == 3

    def test_non_utf8_proposal_file_errors_and_preserves_bytes(self, notes_dir):
        slug = "non-utf8-proposals"
        raw = b'{"p": {"kind": "delete", "block_id": "b\xff\xfex"}}'
        proposals_path(slug).write_bytes(raw)

        with pytest.raises(ProposalStoreError):
            load_proposals(slug)
        assert proposals_path(slug).read_bytes() == raw

        with pytest.raises(ProposalStoreError):
            save_proposals(
                slug,
                {"new": Proposal(id="new", kind="delete", block_id="blk-y")},
            )
        assert proposals_path(slug).read_bytes() == raw
        assert not proposal_state_path(slug).exists()

    def test_non_utf8_auxiliary_state_errors_and_preserves_bytes(self, notes_dir):
        slug = "non-utf8-state"
        raw = b'{"next_sequence": 1, "note": "\xff\xfe"}'
        proposal_state_path(slug).write_bytes(raw)

        with pytest.raises(ProposalStoreError):
            load_proposal_state(slug)
        assert proposal_state_path(slug).read_bytes() == raw

        with pytest.raises(ProposalStoreError):
            save_proposal_state(
                slug,
                {"next_sequence": 3, "accepted_inserts": [], "recovery": []},
            )
        assert proposal_state_path(slug).read_bytes() == raw

    def test_direct_save_nonempty_keeps_corrupt_proposal_bytes(self, notes_dir):
        slug = "direct-save-nonempty-corrupt"
        raw = b'{"broken": {"kind": "delete"}}'
        proposals_path(slug).write_bytes(raw)

        with pytest.raises(ProposalStoreError):
            save_proposals(
                slug,
                {"keep": Proposal(id="keep", kind="delete", block_id="blk-z")},
            )
        assert proposals_path(slug).read_bytes() == raw
        assert not proposal_state_path(slug).exists()


class TestDuplicateProposalId:
    def test_terminal_id_rejected_and_not_resurrected(self, client):
        slug = create(client)["slug"]
        add_proposal(slug, "delete", id="done", block_id="blk-x", resolved=True)
        stored = load_proposals(slug)["done"]
        stored.state = "accepted"
        stored.resolved = True
        stored.outcome = ProposalOutcome(state="accepted", applied_version=2)
        save_proposals(slug, {**load_proposals(slug), "done": stored})
        before = proposals_path(slug).read_bytes()

        with pytest.raises(ProposalStoreError):
            create_or_supersede(
                slug, Proposal(id="done", kind="delete", block_id="blk-x")
            )
        assert proposals_path(slug).read_bytes() == before
        after = load_proposals(slug)["done"]
        assert after.state == "accepted"
        assert after.resolved is True
        assert after.outcome.state == "accepted"
        assert after.outcome.applied_version == 2


class TestLegacySequenceMigration:
    def test_none_entries_assign_in_created_id_order_and_load_writes_nothing(
        self, notes_dir
    ):
        slug = "legacy-note"
        legacy = {
            "zeta": {"id": "zeta", "kind": "write", "created": stamp(0)},
            "alpha": {"id": "alpha", "kind": "write", "created": stamp(0)},
            "third": {"id": "third", "kind": "write", "created": stamp(5)},
        }
        proposals_path(slug).write_text(json.dumps(legacy), encoding="utf-8")
        before = proposals_path(slug).read_bytes()

        loaded = load_proposals(slug)
        assert all(p.sequence is None for p in loaded.values())
        assert proposals_path(slug).read_bytes() == before
        assert not proposal_state_path(slug).exists()

        fresh = add_proposal(slug, "delete", id="fresh", block_id="blk-new")
        stored = load_proposals(slug)
        assert stored["alpha"].sequence == 1
        assert stored["zeta"].sequence == 2
        assert stored["third"].sequence == 3
        assert fresh.sequence == 4
        assert load_proposal_state(slug)["next_sequence"] == 5

    def test_next_create_persists_legacy_assignments_in_file(self, client):
        slug = create(client)["slug"]
        legacy = {
            "b": {"id": "b", "kind": "write", "created": stamp(0)},
            "a": {"id": "a", "kind": "write", "created": stamp(0)},
        }
        proposals_path(slug).write_text(json.dumps(legacy), encoding="utf-8")
        add_proposal(slug, "delete", id="next", block_id="blk-new")
        raw = raw_proposals(slug)
        assert raw["a"]["sequence"] == 1
        assert raw["b"]["sequence"] == 2
        assert raw["next"]["sequence"] == 3


class TestSequenceHighWater:
    def test_existing_high_water_never_decreases(self, notes_dir):
        slug = "high-water"
        save_proposal_state(
            slug,
            {"next_sequence": 100, "accepted_inserts": [], "recovery": []},
        )
        created = add_proposal(slug, "delete", id="p1", block_id="blk-x")
        assert created.sequence == 100
        assert load_proposal_state(slug)["next_sequence"] == 101

    def test_sequences_derive_from_max_existing_above_state(self, notes_dir):
        slug = "derive"
        save_proposals(
            slug,
            {
                "big": Proposal(id="big", kind="delete", sequence=90),
                "small": Proposal(id="small", kind="delete", sequence=3),
            },
        )
        created = add_proposal(slug, "delete", id="new", block_id="blk-x")
        assert created.sequence == 91
        assert load_proposal_state(slug)["next_sequence"] == 92


class TestTerminalCap:
    def test_cap_keeps_newest_fifty_and_prunes_oldest_first(self, notes_dir):
        slug = "cap-note"
        for index in range(55):
            add_terminal(slug, f"t{index:02d}", index)
        stored = load_proposals(slug)
        assert len(stored) == MAX_TERMINAL_OUTCOMES == 50
        assert set(stored) == {f"t{index:02d}" for index in range(5, 55)}

    def test_pending_applying_ledger_and_sequence_survive_pruning(self, notes_dir):
        slug = "cap-mixed"
        for index in range(50):
            add_terminal(slug, f"t{index:02d}", index)
        record_accepted_insert(slug, 60, "blk-ledger", "anchor-1")
        current = load_proposals(slug)
        current["pending"] = Proposal(
            id="pending", kind="delete", block_id="blk-pending", created=stamp(90)
        )
        current["applying"] = Proposal(
            id="applying",
            kind="delete",
            block_id="blk-applying",
            created=stamp(91),
            state="applying",
        )
        save_proposals(slug, current)

        # Assigning the two legacy pending/applying entries advances the high
        # water to 63 before the new terminal proposal is stored.
        new = add_terminal(slug, "new", 99)
        assert new.sequence == 63

        stored = load_proposals(slug)
        assert "t00" not in stored
        assert "t01" in stored
        assert "new" in stored
        assert stored["pending"].state == "pending"
        assert stored["applying"].state == "applying"
        terminal = [
            p
            for p in stored.values()
            if p.resolved
            or p.state
            in {
                "superseded",
                "accepted",
                "rejected",
                "dismissed",
            }
        ]
        assert len(terminal) == MAX_TERMINAL_OUTCOMES

        state = load_proposal_state(slug)
        assert state["next_sequence"] == 64
        assert state["accepted_inserts"] == [
            {"sequence": 60, "block_id": "blk-ledger", "anchor_id": "anchor-1"}
        ]


class TestResolutionAtOutcomeCap:
    @staticmethod
    def _fill_outcomes(slug: str) -> None:
        for index in range(MAX_TERMINAL_OUTCOMES):
            create_or_supersede(
                slug,
                Proposal(
                    id=f"t{index:02d}",
                    kind="delete",
                    block_id=f"other-{index}",
                    state="rejected",
                    resolved=True,
                    outcome=ProposalOutcome(state="rejected", decided=stamp(index)),
                ),
            )

    def test_oldest_pending_rejected_last_retains_its_fresh_outcome(self, client):
        slug = _review_note().meta.slug
        _propose(
            slug,
            "write",
            id="old",
            block_id="blk-a",
            payload={"text": "rejected"},
        )
        self._fill_outcomes(slug)

        response = client.post(f"{PREFIX}/api/notes/{slug}/proposals/old/reject")
        assert response.status_code == 200, response.get_json()
        outcome = response.get_json()["outcome"]
        stored = load_proposals(slug)
        assert len(stored) == MAX_TERMINAL_OUTCOMES
        assert stored["old"].outcome is not None
        assert stored["old"].outcome.model_dump() == outcome
        assert "t00" not in stored
        assert "t01" in stored

        before = proposals_path(slug).read_bytes()
        repeated = client.post(f"{PREFIX}/api/notes/{slug}/proposals/old/reject")
        assert repeated.status_code == 200
        assert repeated.get_json()["outcome"] == outcome
        assert proposals_path(slug).read_bytes() == before

    def test_oldest_pending_accepted_last_applies_once_and_retains_outcome(
        self, client
    ):
        from wichy.tools.notes.state import peek_agent_changes

        slug = _review_note().meta.slug
        _propose(
            slug,
            "write",
            id="old",
            block_id="blk-a",
            payload={"text": "accepted"},
        )
        self._fill_outcomes(slug)

        response = client.post(
            f"{PREFIX}/api/notes/{slug}/proposals/old/accept", json={"version": 1}
        )
        assert response.status_code == 200, response.get_json()
        outcome = response.get_json()["outcome"]
        stored = load_proposals(slug)
        assert len(stored) == MAX_TERMINAL_OUTCOMES
        assert stored["old"].outcome is not None
        assert stored["old"].outcome.model_dump() == outcome
        assert "t00" not in stored
        assert load_document(slug).get_block("blk-a").data["text"] == "accepted"
        assert load_document(slug).meta.version == 2
        assert len(_agent_revisions(slug)) == 1
        queued = peek_agent_changes(slug)
        assert len(queued) == 1

        repeated = client.post(
            f"{PREFIX}/api/notes/{slug}/proposals/old/accept", json={"version": 1}
        )
        assert repeated.status_code == 200
        assert repeated.get_json()["outcome"] == outcome
        assert load_document(slug).meta.version == 2
        assert len(_agent_revisions(slug)) == 1
        assert peek_agent_changes(slug) == queued


class TestAuxiliaryHelpers:
    def test_accepted_insert_ledger_round_trips_and_advances_high_water(
        self, notes_dir
    ):
        slug = "ledger-note"
        record_accepted_insert(slug, 4, "blk-a", "anchor-1")
        record_accepted_insert(slug, 9, "blk-b", None)
        state = load_proposal_state(slug)
        assert state["accepted_inserts"] == [
            {"sequence": 4, "block_id": "blk-a", "anchor_id": "anchor-1"},
            {"sequence": 9, "block_id": "blk-b", "anchor_id": None},
        ]
        assert state["next_sequence"] == 10

    def test_recovery_record_round_trip_replace_and_clear(self, notes_dir):
        slug = "recovery-note"
        record_recovery(slug, "p1", [{"op": "add", "block_id": "b1"}], 2)
        record_recovery(slug, "p1", [{"op": "add", "block_id": "b2"}], 3)
        record_recovery(slug, "p2", [{"op": "remove", "block_id": "b3"}], 4)
        state = load_proposal_state(slug)
        assert [
            (entry["proposal_id"], entry["ops"], entry["version"])
            for entry in state["recovery"]
        ] == [
            ("p1", [{"op": "add", "block_id": "b2"}], 3),
            ("p2", [{"op": "remove", "block_id": "b3"}], 4),
        ]
        assert all(
            entry["process"] == proposals_module._PROCESS_TOKEN
            for entry in state["recovery"]
        )
        clear_recovery(slug, "p1")
        remaining = load_proposal_state(slug)["recovery"]
        assert [entry["proposal_id"] for entry in remaining] == ["p2"]
        clear_recovery(slug, "unknown")
        assert load_proposal_state(slug)["recovery"] == remaining


class TestAuxiliaryDurability:
    def test_aux_write_failure_never_writes_proposal_file(self, notes_dir, monkeypatch):
        slug = "aux-fault"
        add_proposal(slug, "delete", id="keep", block_id="blk-x")
        before = proposals_path(slug).read_bytes()
        state_before = proposal_state_path(slug).read_bytes()
        proposal_writes: list[str] = []
        real_write = proposals_module.atomic_write

        def selective(path, content, encoding=None):
            if path == str(proposal_state_path(slug)):
                raise OSError("auxiliary write failed")
            proposal_writes.append(path)
            return real_write(path, content, encoding)

        monkeypatch.setattr(proposals_module, "atomic_write", selective)
        with pytest.raises(ProposalStoreError, match="auxiliary write failed"):
            add_proposal(slug, "delete", id="replacement", block_id="blk-x")

        assert proposal_writes == []
        assert proposals_path(slug).read_bytes() == before
        assert proposal_state_path(slug).read_bytes() == state_before
        stored = load_proposals(slug)
        assert stored["keep"].state == "pending"
        assert stored["keep"].outcome is None
        assert "replacement" not in stored

    def test_proposal_write_failure_after_aux_leaves_monotonic_gap(
        self, notes_dir, monkeypatch
    ):
        slug = "proposal-fault"
        add_proposal(slug, "delete", id="keep", block_id="blk-x")
        real_write = proposals_module.atomic_write

        def selective(path, content, encoding=None):
            if path == str(proposals_path(slug)):
                raise OSError("proposal write failed")
            return real_write(path, content, encoding)

        monkeypatch.setattr(proposals_module, "atomic_write", selective)
        with pytest.raises(ProposalStoreError, match="proposal write failed"):
            add_proposal(slug, "delete", id="failed", block_id="blk-y")

        assert "failed" not in load_proposals(slug)
        advanced = load_proposal_state(slug)["next_sequence"]
        assert advanced > 1

        monkeypatch.setattr(proposals_module, "atomic_write", real_write)
        created = add_proposal(slug, "delete", id="after", block_id="blk-z")
        # The failed attempt consumed sequence 2, so the next call continues at
        # the advanced high-water mark and never reuses the skipped value.
        assert created.sequence == advanced
        assert created.sequence > 2


class TestEmptySaveSequence:
    def test_legacy_proposals_only_empty_save_does_not_reuse_first_sequence(
        self, notes_dir
    ):
        slug = "legacy-empty-save"
        legacy = {"legacy": {"id": "legacy", "kind": "write", "created": stamp(0)}}
        proposals_path(slug).write_text(json.dumps(legacy), encoding="utf-8")
        assert not proposal_state_path(slug).exists()

        save_proposals(slug, {})

        assert not proposals_path(slug).exists()
        assert proposal_state_path(slug).exists()
        assert load_proposal_state(slug)["next_sequence"] == 2
        created = add_proposal(slug, "delete", id="fresh", block_id="blk-x")
        assert created.sequence == 2
        assert created.sequence != 1


class TestLedgerHighWater:
    def test_stale_aux_next_sequence_is_below_ledger_then_normalized(self, notes_dir):
        slug = "stale-ledger"
        proposal_state_path(slug).write_text(
            json.dumps(
                {
                    "next_sequence": 2,
                    "accepted_inserts": [
                        {"sequence": 40, "block_id": "blk-ledger", "anchor_id": None}
                    ],
                    "recovery": [],
                }
            ),
            encoding="utf-8",
        )
        assert load_proposal_state(slug)["next_sequence"] == 2

        created = add_proposal(slug, "insert", id="after-ledger", anchor_id=None)

        assert created.sequence == 41
        state = load_proposal_state(slug)
        assert state["next_sequence"] == 42
        assert state["next_sequence"] > 40


class TestLegacyTerminalOutcome:
    def test_created_resolved_pending_proposal_gets_rejected_outcome(self, notes_dir):
        slug = "resolved-legacy"
        add_proposal(slug, "delete", id="done", block_id="blk-x", resolved=True)
        stored = load_proposals(slug)["done"]
        assert stored.resolved is True
        assert stored.state == "rejected"
        assert stored.outcome is not None
        assert stored.outcome.state == "rejected"

    def test_stored_resolved_pending_proposal_gets_outcome(self, notes_dir):
        slug = "stored-resolved-legacy"
        proposals_path(slug).write_text(
            json.dumps({"old": {"id": "old", "kind": "delete", "resolved": True}}),
            encoding="utf-8",
        )
        save_proposals(slug, load_proposals(slug))
        stored = load_proposals(slug)["old"]
        assert stored.state == "rejected"
        assert stored.outcome is not None
        assert stored.outcome.state == "rejected"


class TestUnknownAuxiliaryKeys:
    def test_unknown_auxiliary_key_is_rejected_and_bytes_preserved(self, notes_dir):
        slug = "unknown-aux-key"
        raw = json.dumps(
            {
                "next_sequence": 9,
                "accepted_inserts": [],
                "recovery": [],
                "unexpected": True,
            }
        ).encode()
        proposal_state_path(slug).write_bytes(raw)

        with pytest.raises(ProposalStoreError):
            load_proposal_state(slug)
        assert proposal_state_path(slug).read_bytes() == raw

        with pytest.raises(ProposalStoreError):
            create_or_supersede(slug, Proposal(id="new", kind="delete", block_id="b"))
        assert proposal_state_path(slug).read_bytes() == raw
        assert not proposals_path(slug).exists()

        with pytest.raises(ProposalStoreError):
            save_proposals(slug, {})
        assert proposal_state_path(slug).read_bytes() == raw


class TestForgetProposals:
    def test_forget_removes_both_files_and_is_idempotent(self, notes_dir):
        slug = "forget-note"
        add_proposal(slug, "delete", id="p1", block_id="blk-x")
        record_accepted_insert(slug, 2, "blk-a", None)
        assert proposals_path(slug).exists()
        assert proposal_state_path(slug).exists()

        forget_proposals(slug)
        assert not proposals_path(slug).exists()
        assert not proposal_state_path(slug).exists()

        forget_proposals(slug)
        assert not proposals_path(slug).exists()
        assert not proposal_state_path(slug).exists()


class TestResolveProposal:
    def test_unknown_id_returns_false_and_writes_nothing(self, notes_dir):
        slug = "resolve-unknown"
        add_proposal(slug, "delete", id="keep", block_id="blk-x")
        before = proposals_path(slug).read_bytes()

        assert resolve_proposal(slug, "missing") is False

        assert proposals_path(slug).read_bytes() == before
        assert load_proposals(slug)["keep"].state == "pending"

    def test_pending_becomes_rejected_with_outcome(self, notes_dir):
        slug = "resolve-pending"
        add_proposal(slug, "delete", id="pending", block_id="blk-x")

        assert resolve_proposal(slug, "pending") is True

        stored = load_proposals(slug)["pending"]
        assert stored.state == "rejected"
        assert stored.resolved is True
        assert stored.outcome is not None
        assert stored.outcome.state == "rejected"

    def test_already_terminal_is_unchanged_and_idempotent(self, notes_dir):
        slug = "resolve-terminal"
        add_proposal(slug, "delete", id="done", block_id="blk-x")
        assert resolve_proposal(slug, "done") is True
        snapshot = load_proposals(slug)["done"].model_dump()

        assert resolve_proposal(slug, "done") is True

        assert load_proposals(slug)["done"].model_dump() == snapshot

    def test_corrupt_store_raises_and_preserves_bytes(self, notes_dir):
        slug = "resolve-corrupt"
        raw = b"{not valid json"
        proposals_path(slug).write_bytes(raw)

        with pytest.raises(ProposalStoreError):
            resolve_proposal(slug, "anything")

        assert proposals_path(slug).read_bytes() == raw
        assert not proposal_state_path(slug).exists()


class TestApplyingScope:
    def test_applying_same_scope_survives_new_write_while_pending_is_superseded(
        self, notes_dir
    ):
        slug = "applying-scope"
        add_proposal(slug, "write", id="pending", block_id="blk-x")
        current = load_proposals(slug)
        current["running"] = Proposal(
            id="running",
            kind="write",
            block_id="blk-x",
            created=stamp(50),
            state="applying",
        )
        save_proposals(slug, current)

        add_proposal(slug, "write", id="replacement", block_id="blk-x")

        stored = load_proposals(slug)
        assert stored["pending"].state == "superseded"
        assert stored["pending"].outcome.replacement_proposal_id == "replacement"
        assert stored["running"].state == "applying"
        assert stored["running"].resolved is False
        assert stored["running"].outcome is None
        assert stored["replacement"].state == "pending"


class TestCapAfterPruning:
    def test_new_pending_after_pruning_uses_fresh_sequence(self, notes_dir):
        slug = "cap-fresh-sequence"
        for index in range(55):
            add_terminal(slug, f"t{index:02d}", index)
        stored = load_proposals(slug)
        assert len(stored) == MAX_TERMINAL_OUTCOMES
        stored_high = max(p.sequence for p in stored.values())

        record_accepted_insert(slug, 70, "blk-ledger", None)

        created = add_proposal(slug, "delete", id="fresh", block_id="blk-new")

        assert stored_high == 55
        assert created.sequence == 71
        assert created.sequence > stored_high
        assert created.sequence > 70
        assert load_proposals(slug)["fresh"].state == "pending"
        state = load_proposal_state(slug)
        assert state["next_sequence"] == 72
        assert state["next_sequence"] > created.sequence


class TestAuxiliaryCorruptionPropagation:
    def test_aux_helpers_raise_and_preserve_bytes(self, notes_dir):
        slug = "aux-corrupt-helpers"
        add_proposal(slug, "delete", id="keep", block_id="blk-x")
        proposal_bytes = proposals_path(slug).read_bytes()
        corrupt = b"{bad auxiliary"
        proposal_state_path(slug).write_bytes(corrupt)

        operations = [
            lambda: record_accepted_insert(slug, 3, "blk-a", None),
            lambda: record_recovery(slug, "p1", [{"op": "add"}], 1),
            lambda: clear_recovery(slug, "p1"),
        ]
        for operation in operations:
            with pytest.raises(ProposalStoreError):
                operation()
            assert proposal_state_path(slug).read_bytes() == corrupt
            assert proposals_path(slug).read_bytes() == proposal_bytes


def _review_note():
    from wichy.tools.notes.blocks import create_document

    return create_document(
        "Review",
        [
            {"id": "blk-a", "type": "paragraph", "data": {"text": "alpha"}},
            {"id": "blk-b", "type": "header", "data": {"text": "Beta", "level": 2}},
            {"id": "blk-c", "type": "paragraph", "data": {"text": "gamma"}},
            {"id": "blk-d", "type": "paragraph", "data": {"text": "delta"}},
        ],
    )


def _propose(slug, kind, **kwargs):
    from wichy.tools.notes.agent_tools import _propose_or_none

    proposal_id = kwargs.pop("id", f"prop-{kind}")
    proposal = Proposal(id=proposal_id, kind=kind, **kwargs)
    result = _propose_or_none(slug, proposal)
    assert result is not None
    assert "pending review" in result.lower()
    return proposal, load_proposals(slug)[proposal_id]


def _assert_snapshot(snapshot, *, block_id, type, data, plain_text, position):
    from wichy.tools.notes.models import BlockSnapshot

    assert isinstance(snapshot, BlockSnapshot)
    assert snapshot.block_id == block_id
    assert snapshot.type == type
    assert snapshot.data == data
    assert snapshot.plain_text == plain_text
    assert snapshot.position == position


def _raw_review(slug, proposal_id):
    return raw_proposals(slug)[proposal_id]["review"]


class TestProposalReviewSnapshots:
    def test_write_review_persists_full_snapshots(self):
        document = _review_note()
        slug = document.meta.slug
        original = load_document(slug).get_block("blk-b")
        _, stored = _propose(
            slug,
            "write",
            block_id="blk-b",
            payload={"text": "changed"},
        )

        assert stored.state == "pending"
        assert stored.resolved is False
        assert stored.fingerprint == fingerprint_block(original)
        assert stored.target_type == "header"
        assert stored.review is not None
        _assert_snapshot(
            stored.review.before,
            block_id="blk-b",
            type="header",
            data={"text": "Beta", "level": 2},
            plain_text="Beta",
            position=1,
        )
        _assert_snapshot(
            stored.review.after,
            block_id="blk-b",
            type="header",
            data={"text": "changed", "level": 1},
            plain_text="changed",
            position=1,
        )
        _assert_snapshot(
            stored.review.target,
            block_id="blk-b",
            type="header",
            data={"text": "Beta", "level": 2},
            plain_text="Beta",
            position=1,
        )
        assert stored.review.anchor is None
        _assert_snapshot(
            stored.review.previous,
            block_id="blk-a",
            type="paragraph",
            data={"text": "alpha"},
            plain_text="alpha",
            position=0,
        )
        _assert_snapshot(
            stored.review.next,
            block_id="blk-c",
            type="paragraph",
            data={"text": "gamma"},
            plain_text="gamma",
            position=2,
        )
        assert _raw_review(slug, stored.id)["target"]["block_id"] == "blk-b"
        assert load_document(slug).meta.version == document.meta.version

    def test_change_type_review_carries_converted_data(self):
        document = _review_note()
        slug = document.meta.slug
        original = load_document(slug).get_block("blk-a")
        _, stored = _propose(
            slug,
            "change_type",
            block_id="blk-a",
            payload={"type": "list"},
        )

        assert stored.fingerprint == fingerprint_block(original)
        assert stored.target_type == "paragraph"
        assert stored.review is not None
        _assert_snapshot(
            stored.review.before,
            block_id="blk-a",
            type="paragraph",
            data={"text": "alpha"},
            plain_text="alpha",
            position=0,
        )
        _assert_snapshot(
            stored.review.after,
            block_id="blk-a",
            type="list",
            data={"items": ["alpha"], "style": "unordered"},
            plain_text="alpha",
            position=0,
        )
        assert stored.review.previous is None
        _assert_snapshot(
            stored.review.next,
            block_id="blk-b",
            type="header",
            data={"text": "Beta", "level": 2},
            plain_text="Beta",
            position=1,
        )
        assert _raw_review(slug, stored.id)["after"]["data"] == {
            "items": ["alpha"],
            "style": "unordered",
        }
        assert load_document(slug).meta.version == document.meta.version

    def test_insert_after_anchor_review_and_question_default_parity(self):
        document = _review_note()
        slug = document.meta.slug
        original = load_document(slug)
        _, stored = _propose(
            slug,
            "insert",
            anchor_id="blk-b",
            block_id_hint="blk-ins",
            payload={"type": "paragraph", "text": "inserted"},
        )

        assert stored.block_id_hint == "blk-ins"
        assert stored.fingerprint is None
        assert stored.target_type is None
        assert stored.anchor_fingerprint == fingerprint_block(
            original.get_block("blk-b")
        )
        assert stored.review is not None
        assert stored.review.before is None
        assert stored.review.target is None
        _assert_snapshot(
            stored.review.after,
            block_id="blk-ins",
            type="paragraph",
            data={"text": "inserted"},
            plain_text="inserted",
            position=2,
        )
        _assert_snapshot(
            stored.review.anchor,
            block_id="blk-b",
            type="header",
            data={"text": "Beta", "level": 2},
            plain_text="Beta",
            position=1,
        )
        _assert_snapshot(
            stored.review.previous,
            block_id="blk-b",
            type="header",
            data={"text": "Beta", "level": 2},
            plain_text="Beta",
            position=1,
        )
        _assert_snapshot(
            stored.review.next,
            block_id="blk-c",
            type="paragraph",
            data={"text": "gamma"},
            plain_text="gamma",
            position=2,
        )
        assert _raw_review(slug, stored.id)["anchor"]["block_id"] == "blk-b"
        assert load_document(slug).meta.version == document.meta.version

        _, question = _propose(
            slug,
            "insert",
            id="prop-question-insert",
            anchor_id="blk-d",
            block_id_hint="blk-question",
            payload={"type": "question", "text": "Ready?"},
        )
        assert question.review is not None
        _assert_snapshot(
            question.review.after,
            block_id="blk-question",
            type="question",
            data={"text": "Ready?", "answered": False},
            plain_text="Ready?",
            position=4,
        )
        assert question.review.after.data["answered"] is False
        assert _raw_review(slug, "prop-question-insert")["after"]["data"] == {
            "text": "Ready?",
            "answered": False,
        }

    def test_insert_append_review_uses_end_position_and_last_block(self):
        document = _review_note()
        slug = document.meta.slug
        _, stored = _propose(
            slug,
            "insert",
            anchor_id=None,
            block_id_hint="blk-tail",
            payload={"type": "paragraph", "text": "tail"},
        )

        assert stored.anchor_id is None
        assert stored.anchor_fingerprint is None
        assert stored.review is not None
        assert stored.review.before is None
        assert stored.review.target is None
        assert stored.review.anchor is None
        _assert_snapshot(
            stored.review.after,
            block_id="blk-tail",
            type="paragraph",
            data={"text": "tail"},
            plain_text="tail",
            position=4,
        )
        _assert_snapshot(
            stored.review.previous,
            block_id="blk-d",
            type="paragraph",
            data={"text": "delta"},
            plain_text="delta",
            position=3,
        )
        assert stored.review.next is None
        assert _raw_review(slug, stored.id)["after"]["position"] == 4
        assert load_document(slug).meta.version == document.meta.version

    def test_delete_review_has_no_after_and_keeps_neighbors(self):
        document = _review_note()
        slug = document.meta.slug
        original = load_document(slug).get_block("blk-b")
        _, stored = _propose(slug, "delete", block_id="blk-b")

        assert stored.fingerprint == fingerprint_block(original)
        assert stored.target_type == "header"
        assert stored.review is not None
        _assert_snapshot(
            stored.review.before,
            block_id="blk-b",
            type="header",
            data={"text": "Beta", "level": 2},
            plain_text="Beta",
            position=1,
        )
        assert stored.review.after is None
        _assert_snapshot(
            stored.review.target,
            block_id="blk-b",
            type="header",
            data={"text": "Beta", "level": 2},
            plain_text="Beta",
            position=1,
        )
        _assert_snapshot(
            stored.review.previous,
            block_id="blk-a",
            type="paragraph",
            data={"text": "alpha"},
            plain_text="alpha",
            position=0,
        )
        _assert_snapshot(
            stored.review.next,
            block_id="blk-c",
            type="paragraph",
            data={"text": "gamma"},
            plain_text="gamma",
            position=2,
        )
        assert _raw_review(slug, stored.id)["after"] is None
        assert load_document(slug).meta.version == document.meta.version

    def test_move_review_uses_post_removal_destination_and_neighbors(self):
        document = _review_note()
        slug = document.meta.slug
        original = load_document(slug)
        _, stored = _propose(
            slug,
            "move",
            block_id="blk-a",
            payload={"after_block_id": "blk-c"},
        )

        assert stored.anchor_id == "blk-c"
        assert stored.anchor_fingerprint == fingerprint_block(
            original.get_block("blk-c")
        )
        assert stored.review is not None
        _assert_snapshot(
            stored.review.before,
            block_id="blk-a",
            type="paragraph",
            data={"text": "alpha"},
            plain_text="alpha",
            position=0,
        )
        _assert_snapshot(
            stored.review.after,
            block_id="blk-a",
            type="paragraph",
            data={"text": "alpha"},
            plain_text="alpha",
            position=2,
        )
        _assert_snapshot(
            stored.review.anchor,
            block_id="blk-c",
            type="paragraph",
            data={"text": "gamma"},
            plain_text="gamma",
            position=2,
        )
        _assert_snapshot(
            stored.review.previous,
            block_id="blk-c",
            type="paragraph",
            data={"text": "gamma"},
            plain_text="gamma",
            position=1,
        )
        _assert_snapshot(
            stored.review.next,
            block_id="blk-d",
            type="paragraph",
            data={"text": "delta"},
            plain_text="delta",
            position=2,
        )
        assert _raw_review(slug, stored.id)["after"]["position"] == 2
        assert load_document(slug).meta.version == document.meta.version

    def test_answer_review_records_answered_true_and_answer_scope(self):
        from wichy.tools.notes.blocks import create_document

        document = create_document(
            "Question",
            [
                {
                    "id": "blk-q",
                    "type": "question",
                    "data": {"text": "Which?", "answered": False},
                }
            ],
        )
        slug = document.meta.slug
        original = load_document(slug).get_block("blk-q")
        proposal, stored = _propose(
            slug,
            "write",
            block_id="blk-q",
            payload={"answer": True},
        )

        assert proposal.kind == "write"
        assert stored.kind == "write"
        assert stored.scope == "answer"
        assert stored.payload == {"answer": True}
        assert stored.fingerprint == fingerprint_block(original)
        assert stored.target_type == "question"
        assert stored.review is not None
        _assert_snapshot(
            stored.review.before,
            block_id="blk-q",
            type="question",
            data={"text": "Which?", "answered": False},
            plain_text="Which?",
            position=0,
        )
        _assert_snapshot(
            stored.review.after,
            block_id="blk-q",
            type="question",
            data={"text": "Which?", "answered": True},
            plain_text="Which?",
            position=0,
        )
        assert stored.review.before.data["answered"] is False
        assert stored.review.after.data["answered"] is True
        assert stored.review.previous is None
        assert stored.review.next is None
        assert _raw_review(slug, stored.id)["after"]["data"]["answered"] is True
        assert load_document(slug).meta.version == document.meta.version


def _review_get(client, slug):
    response = client.get(f"{PREFIX}/api/notes/{slug}/proposals")
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()


def _review_by_id(body):
    return {proposal["id"]: proposal for proposal in body["proposals"]}


def _snap(block_id, block_type, data, plain_text, position):
    return {
        "block_id": block_id,
        "type": block_type,
        "data": data,
        "plain_text": plain_text,
        "position": position,
    }


def _frozen(stored, field):
    snap = getattr(stored.review, field)
    return snap.model_dump(mode="json") if snap is not None else None


def _assert_conflict(proposal, reason):
    assert proposal["state"] == "conflicted"
    assert proposal["conflicted"] is True
    assert proposal["reason"] == reason
    assert proposal["conflict"] == {"reason": reason}
    assert proposal["review"]["conflict"] == {"reason": reason}


def _raw_file(slug, payload):
    proposals_path(slug).write_text(json.dumps(payload), encoding="utf-8")
    return proposals_path(slug).read_bytes()


def _question_note():
    from wichy.tools.notes.blocks import create_document

    return create_document(
        "Question",
        [
            {
                "id": "blk-q",
                "type": "question",
                "data": {"text": "Which?", "answered": False},
            }
        ],
    )


def _empty_note():
    from wichy.tools.notes.blocks import create_document

    return create_document("Empty", [])


class TestReviewPayloadGet:
    def _assert_pending(self, proposal):
        assert proposal["state"] == "pending"
        assert proposal["conflicted"] is False
        assert proposal["reason"] is None
        assert "conflict" not in proposal
        assert set(proposal["review"]) == {
            "before",
            "after",
            "target",
            "anchor",
            "previous",
            "next",
            "current",
        }
        assert "conflict" not in proposal["review"]

    def test_insert_reports_frozen_preview_and_live_neighbors(self, client):
        document = _review_note()
        slug = document.meta.slug
        _, stored = _propose(
            slug,
            "insert",
            anchor_id="blk-b",
            payload={"type": "paragraph", "text": "new"},
        )

        body = _review_get(client, slug)
        assert body["proposalsEnabled"] is True
        assert body["version"] == 1
        proposal = _review_by_id(body)["prop-insert"]
        self._assert_pending(proposal)
        assert proposal["position"] == 1

        review = proposal["review"]
        for field in ("before", "after", "target", "anchor", "previous", "next"):
            assert review[field] == _frozen(stored, field)
        assert review["after"]["type"] == "paragraph"
        assert review["after"]["data"] == {"text": "new"}

        current = review["current"]
        assert current["target"] is None
        assert current["anchor"] == _snap(
            "blk-b", "header", {"text": "Beta", "level": 2}, "Beta", 1
        )
        assert current["previous"] == _snap(
            "blk-b", "header", {"text": "Beta", "level": 2}, "Beta", 1
        )
        assert current["next"] == _snap(
            "blk-c", "paragraph", {"text": "gamma"}, "gamma", 2
        )
        assert current["position"] == 1

    def test_write_reports_live_target_and_neighbors(self, client):
        document = _review_note()
        slug = document.meta.slug
        _, stored = _propose(
            slug, "write", block_id="blk-b", payload={"text": "Changed"}
        )

        body = _review_get(client, slug)
        assert body["proposalsEnabled"] is True
        proposal = _review_by_id(body)["prop-write"]
        self._assert_pending(proposal)
        assert proposal["position"] == 1

        review = proposal["review"]
        for field in ("before", "after", "target", "anchor", "previous", "next"):
            assert review[field] == _frozen(stored, field)
        assert review["after"]["data"] == {"text": "Changed", "level": 1}
        assert review["anchor"] is None

        current = review["current"]
        assert current["target"] == _snap(
            "blk-b", "header", {"text": "Beta", "level": 2}, "Beta", 1
        )
        assert current["anchor"] is None
        assert current["previous"] == _snap(
            "blk-a", "paragraph", {"text": "alpha"}, "alpha", 0
        )
        assert current["next"] == _snap(
            "blk-c", "paragraph", {"text": "gamma"}, "gamma", 2
        )
        assert current["position"] == 1

    def test_change_type_reports_frozen_after_and_live_target(self, client):
        document = _review_note()
        slug = document.meta.slug
        _, stored = _propose(
            slug, "change_type", block_id="blk-c", payload={"type": "header"}
        )

        body = _review_get(client, slug)
        assert body["proposalsEnabled"] is True
        proposal = _review_by_id(body)["prop-change_type"]
        self._assert_pending(proposal)
        assert proposal["position"] == 2

        review = proposal["review"]
        for field in ("before", "after", "target", "anchor", "previous", "next"):
            assert review[field] == _frozen(stored, field)
        assert review["after"]["type"] == "header"

        current = review["current"]
        assert current["target"] == _snap(
            "blk-c", "paragraph", {"text": "gamma"}, "gamma", 2
        )
        assert current["previous"] == _snap(
            "blk-b", "header", {"text": "Beta", "level": 2}, "Beta", 1
        )
        assert current["next"] == _snap(
            "blk-d", "paragraph", {"text": "delta"}, "delta", 3
        )
        assert current["position"] == 2

    def test_delete_reports_no_after_and_live_neighbors(self, client):
        document = _review_note()
        slug = document.meta.slug
        _, stored = _propose(slug, "delete", block_id="blk-d")

        body = _review_get(client, slug)
        assert body["proposalsEnabled"] is True
        proposal = _review_by_id(body)["prop-delete"]
        self._assert_pending(proposal)
        assert proposal["position"] == 3

        review = proposal["review"]
        for field in ("before", "after", "target", "anchor", "previous", "next"):
            assert review[field] == _frozen(stored, field)
        assert review["after"] is None

        current = review["current"]
        assert current["target"] == _snap(
            "blk-d", "paragraph", {"text": "delta"}, "delta", 3
        )
        assert current["previous"] == _snap(
            "blk-c", "paragraph", {"text": "gamma"}, "gamma", 2
        )
        assert current["next"] is None
        assert current["position"] == 3

    def test_move_reports_anchor_and_post_removal_neighbors(self, client):
        document = _review_note()
        slug = document.meta.slug
        _, stored = _propose(
            slug, "move", block_id="blk-a", payload={"after_block_id": "blk-c"}
        )

        body = _review_get(client, slug)
        assert body["proposalsEnabled"] is True
        proposal = _review_by_id(body)["prop-move"]
        self._assert_pending(proposal)
        assert proposal["position"] == 0

        review = proposal["review"]
        for field in ("before", "after", "target", "anchor", "previous", "next"):
            assert review[field] == _frozen(stored, field)
        assert review["anchor"]["block_id"] == "blk-c"

        current = review["current"]
        assert current["target"] == _snap(
            "blk-a", "paragraph", {"text": "alpha"}, "alpha", 0
        )
        assert current["anchor"] == _snap(
            "blk-c", "paragraph", {"text": "gamma"}, "gamma", 2
        )
        assert current["previous"] is None
        assert current["next"] == _snap(
            "blk-b", "header", {"text": "Beta", "level": 2}, "Beta", 1
        )
        assert current["position"] == 0

    def test_answer_reports_question_target_and_no_neighbors(self, client):
        document = _question_note()
        slug = document.meta.slug
        _, stored = _propose(slug, "write", block_id="blk-q", payload={"answer": True})

        body = _review_get(client, slug)
        assert body["proposalsEnabled"] is True
        proposal = _review_by_id(body)["prop-write"]
        self._assert_pending(proposal)
        assert proposal["position"] == 0

        review = proposal["review"]
        for field in ("before", "after", "target", "anchor", "previous", "next"):
            assert review[field] == _frozen(stored, field)
        assert review["before"]["data"]["answered"] is False
        assert review["after"]["data"]["answered"] is True

        current = review["current"]
        assert current["target"] == _snap(
            "blk-q",
            "question",
            {"text": "Which?", "answered": False},
            "Which?",
            0,
        )
        assert current["previous"] is None
        assert current["next"] is None
        assert current["position"] == 0

    def test_mode_false_is_reported_with_pending_proposal(self, client):
        document = _review_note()
        slug = document.meta.slug
        _propose(
            slug,
            "insert",
            anchor_id="blk-b",
            payload={"type": "paragraph", "text": "x"},
        )
        live = load_document(slug)
        live.meta.proposals_enabled = False
        save_document(live)

        body = _review_get(client, slug)
        assert body["proposalsEnabled"] is False
        assert [p["id"] for p in body["proposals"]] == ["prop-insert"]
        self._assert_pending(body["proposals"][0])

    def test_target_content_change_marks_target_changed_and_shows_live_text(
        self, client
    ):
        document = _review_note()
        slug = document.meta.slug
        _, stored = _propose(
            slug, "write", block_id="blk-b", payload={"text": "Changed"}
        )
        frozen_before = _frozen(stored, "before")
        frozen_after = _frozen(stored, "after")

        live = load_document(slug)
        live.get_block("blk-b").data["text"] = "Beta edited"
        live.meta.version += 1
        save_document(live)

        body = _review_get(client, slug)
        proposal = _review_by_id(body)["prop-write"]
        _assert_conflict(proposal, "target_changed")
        assert proposal["review"]["before"] == frozen_before
        assert proposal["review"]["after"] == frozen_after
        current = proposal["review"]["current"]
        assert current["target"]["data"]["text"] == "Beta edited"
        assert current["target"]["position"] == 1
        assert current["previous"]["block_id"] == "blk-a"
        assert current["next"]["block_id"] == "blk-c"

    def test_unrelated_edit_and_version_bump_stays_pending(self, client):
        document = _review_note()
        slug = document.meta.slug
        _propose(slug, "write", block_id="blk-b", payload={"text": "Changed"})

        live = load_document(slug)
        live.get_block("blk-d").data["text"] = "delta edited"
        live.meta.version += 1
        save_document(live)

        body = _review_get(client, slug)
        proposal = _review_by_id(body)["prop-write"]
        assert proposal["state"] == "pending"
        assert proposal["reason"] is None
        assert body["version"] == live.meta.version

    def test_equal_position_inserts_keep_creation_sequence_not_lexical_id(self, client):
        document = _review_note()
        slug = document.meta.slug
        for proposal_id in ("z-insert", "m-insert", "a-insert"):
            _propose(
                slug,
                "insert",
                id=proposal_id,
                anchor_id="blk-b",
                payload={"type": "paragraph", "text": proposal_id},
            )

        body = _review_get(client, slug)
        ids = [p["id"] for p in body["proposals"]]
        assert ids == ["z-insert", "m-insert", "a-insert"]
        assert [p["position"] for p in body["proposals"]] == [1, 1, 1]
        assert [p["sequence"] for p in body["proposals"]] == [1, 2, 3]

    def test_repeated_get_is_identical_and_writes_nothing(self, client):
        document = _review_note()
        slug = document.meta.slug
        for proposal_id in ("z-insert", "a-insert"):
            _propose(
                slug,
                "insert",
                id=proposal_id,
                anchor_id="blk-b",
                payload={"type": "paragraph", "text": proposal_id},
            )
        _propose(slug, "write", block_id="blk-c", payload={"text": "changed"})

        proposal_bytes = proposals_path(slug).read_bytes()
        aux_existed = proposal_state_path(slug).exists()
        aux_bytes = proposal_state_path(slug).read_bytes() if aux_existed else None

        first = client.get(f"{PREFIX}/api/notes/{slug}/proposals")
        second = client.get(f"{PREFIX}/api/notes/{slug}/proposals")
        assert first.status_code == 200
        assert first.get_data() == second.get_data()

        assert proposals_path(slug).read_bytes() == proposal_bytes
        assert proposal_state_path(slug).exists() is aux_existed
        if aux_existed:
            assert proposal_state_path(slug).read_bytes() == aux_bytes

    def test_equal_position_across_kinds_orders_by_sequence(self, client):
        document = _review_note()
        slug = document.meta.slug
        _propose(
            slug,
            "insert",
            id="first-insert",
            anchor_id="blk-a",
            payload={"type": "paragraph", "text": "x"},
        )
        _propose(
            slug, "write", id="then-write", block_id="blk-a", payload={"text": "y"}
        )

        body = _review_get(client, slug)
        ids = [p["id"] for p in body["proposals"]]
        assert ids == ["first-insert", "then-write"]
        assert [p["position"] for p in body["proposals"]] == [0, 0]

    def test_missing_target_sorts_last_and_is_stable(self, client):
        document = _review_note()
        slug = document.meta.slug
        _propose(slug, "write", id="normal", block_id="blk-b", payload={"text": "y"})
        stored = load_proposals(slug)
        stored["ghost"] = Proposal(
            id="ghost",
            kind="delete",
            block_id="missing-block",
            sequence=2,
            created=stamp(9),
        )
        save_proposals(slug, stored)

        first = _review_get(client, slug)
        second = _review_get(client, slug)
        assert first == second
        ids = [p["id"] for p in first["proposals"]]
        assert ids == ["normal", "ghost"]
        ghost = _review_by_id(first)["ghost"]
        assert ghost["state"] == "conflicted"
        assert ghost["reason"] == "target_missing"
        assert ghost["position"] is None
        assert ghost["review"]["current"]["target"] is None
        assert ghost["review"]["current"]["position"] is None


class TestReviewConflictReasons:
    def test_target_missing_is_reported_with_available_payload(self, client):
        document = _review_note()
        slug = document.meta.slug
        raw = _raw_file(
            slug,
            {
                "ghost": {
                    "id": "ghost",
                    "kind": "write",
                    "block_id": "missing-block",
                    "payload": {"text": "x"},
                }
            },
        )

        body = _review_get(client, slug)
        proposal = _review_by_id(body)["ghost"]
        _assert_conflict(proposal, "target_missing")
        assert proposal["review"]["current"]["target"] is None
        assert proposal["review"]["current"]["previous"] is None
        assert proposal["review"]["current"]["next"] is None
        assert proposal["review"]["current"]["position"] is None
        assert proposals_path(slug).read_bytes() == raw
        assert not proposal_state_path(slug).exists()

    def test_anchor_missing_is_reported_for_insert(self, client):
        document = _review_note()
        slug = document.meta.slug
        _raw_file(
            slug,
            {
                "ghost-anchor": {
                    "id": "ghost-anchor",
                    "kind": "insert",
                    "anchor_id": "missing-anchor",
                    "block_id_hint": "new-id",
                    "payload": {"type": "paragraph", "text": "x"},
                }
            },
        )

        body = _review_get(client, slug)
        proposal = _review_by_id(body)["ghost-anchor"]
        _assert_conflict(proposal, "anchor_missing")
        assert proposal["review"]["current"]["anchor"] is None
        assert proposal["position"] is None

    def test_dependency_changed_is_reported_when_anchor_changes(self, client):
        document = _review_note()
        slug = document.meta.slug
        live = load_document(slug)
        anchor_text = live.get_block("blk-b").data["text"]
        _propose(
            slug,
            "insert",
            anchor_id="blk-b",
            payload={"type": "paragraph", "text": "x"},
        )
        stored = load_proposals(slug)["prop-insert"]
        assert stored.anchor_fingerprint is not None

        live.get_block("blk-b").data["text"] = "Beta edited"
        live.meta.version += 1
        save_document(live)

        body = _review_get(client, slug)
        proposal = _review_by_id(body)["prop-insert"]
        _assert_conflict(proposal, "dependency_changed")
        assert proposal["review"]["current"]["anchor"]["data"]["text"] == (
            "Beta edited"
        )
        assert proposal["review"]["anchor"] == _frozen(stored, "anchor")
        assert anchor_text == "Beta"

    def test_invalid_modern_payload_reports_proposal_invalid(self, client):
        document = _review_note()
        slug = document.meta.slug
        _raw_file(
            slug,
            {
                "bad": {
                    "id": "bad",
                    "kind": "write",
                    "block_id": "blk-a",
                    "payload": {},
                }
            },
        )

        body = _review_get(client, slug)
        proposal = _review_by_id(body)["bad"]
        _assert_conflict(proposal, "proposal_invalid")

    def test_occupied_insert_hint_is_conflicted_in_listing(self, client):
        from wichy.tools.notes.blocks import insert_block_at

        document = _review_note()
        slug = document.meta.slug
        _, stored = _propose(
            slug,
            "insert",
            anchor_id="blk-b",
            payload={"type": "paragraph", "text": "proposed"},
        )
        hint = stored.block_id_hint
        assert hint is not None
        live = load_document(slug)
        insert_block_at(
            live,
            block_type="paragraph",
            data={"text": "different"},
            author="user",
            index=2,
            block_id=hint,
        )
        live.meta.version += 1
        save_document(live)

        body = _review_get(client, slug)
        _assert_conflict(_review_by_id(body)[stored.id], "proposal_invalid")

    def test_legacy_entry_lacking_dependency_reports_version_stale(self, client):
        document = _review_note()
        slug = document.meta.slug
        raw = _raw_file(
            slug,
            {
                "legacy": {
                    "id": "legacy",
                    "kind": "write",
                    "block_id": "blk-a",
                    "payload": {"text": "x"},
                }
            },
        )
        assert not proposal_state_path(slug).exists()

        body = _review_get(client, slug)
        proposal = _review_by_id(body)["legacy"]
        _assert_conflict(proposal, "version_stale")
        assert proposal["position"] == 0
        assert proposal["review"]["before"] is None
        assert proposal["review"]["after"] is None
        assert proposal["review"]["current"]["target"] == _snap(
            "blk-a", "paragraph", {"text": "alpha"}, "alpha", 0
        )
        assert proposal["sequence"] is None
        assert proposals_path(slug).read_bytes() == raw
        assert not proposal_state_path(slug).exists()

    def test_target_missing_wins_over_invalid_and_stale(self, client):
        document = _review_note()
        slug = document.meta.slug
        _raw_file(
            slug,
            {
                "both": {
                    "id": "both",
                    "kind": "bogus",
                    "block_id": "missing-block",
                    "payload": {},
                }
            },
        )

        body = _review_get(client, slug)
        proposal = _review_by_id(body)["both"]
        assert proposal["state"] == "conflicted"
        assert proposal["reason"] == "target_missing"

    def test_anchor_missing_wins_over_dependency_and_invalid(self, client):
        document = _review_note()
        slug = document.meta.slug
        _raw_file(
            slug,
            {
                "both": {
                    "id": "both",
                    "kind": "insert",
                    "anchor_id": "missing-anchor",
                    "anchor_fingerprint": "stale",
                    "payload": {},
                }
            },
        )

        body = _review_get(client, slug)
        proposal = _review_by_id(body)["both"]
        assert proposal["state"] == "conflicted"
        assert proposal["reason"] == "anchor_missing"

    def test_conflicted_legacy_sorts_after_pending_modern_despite_earlier_position(
        self, client
    ):
        document = _review_note()
        slug = document.meta.slug
        _propose(slug, "write", block_id="blk-d", payload={"text": "modern"})
        modern_sequence = load_proposals(slug)["prop-write"].sequence
        raw = json.loads(proposals_path(slug).read_text(encoding="utf-8"))
        raw["legacy"] = {
            "id": "legacy",
            "kind": "write",
            "block_id": "blk-a",
            "payload": {"text": "legacy"},
            "created": stamp(9),
            "fingerprint": "wrong-so-it-is-conflicted",
        }
        proposals_path(slug).write_text(json.dumps(raw), encoding="utf-8")

        first = _review_get(client, slug)
        second = _review_get(client, slug)
        assert first == second
        ids = [p["id"] for p in first["proposals"]]
        # The legacy entry has an earlier position, but it is conflicted and sorts last.
        assert ids == ["prop-write", "legacy"]
        by_id = _review_by_id(first)
        assert by_id["legacy"]["sequence"] is None
        assert by_id["prop-write"]["sequence"] == modern_sequence

    def test_legacy_none_sequence_order_is_deterministic(self, client):
        document = _review_note()
        slug = document.meta.slug
        created = stamp(0)
        _raw_file(
            slug,
            {
                "b": {
                    "id": "b",
                    "kind": "write",
                    "block_id": "blk-a",
                    "payload": {"text": "b"},
                    "created": created,
                },
                "a": {
                    "id": "a",
                    "kind": "write",
                    "block_id": "blk-a",
                    "payload": {"text": "a"},
                    "created": created,
                },
            },
        )

        first = _review_get(client, slug)
        second = _review_get(client, slug)
        assert first == second
        assert [p["id"] for p in first["proposals"]] == ["a", "b"]
        assert all(p["sequence"] is None for p in first["proposals"])

    def test_applying_reconciles_and_terminal_proposals_are_omitted(self, client):
        document = _review_note()
        slug = document.meta.slug
        raw = _raw_file(
            slug,
            {
                "applying": {
                    "id": "applying",
                    "kind": "delete",
                    "block_id": "blk-a",
                    "state": "applying",
                },
                "resolved-pending": {
                    "id": "resolved-pending",
                    "kind": "delete",
                    "block_id": "blk-a",
                    "resolved": True,
                    "state": "pending",
                },
                "accepted": {
                    "id": "accepted",
                    "kind": "delete",
                    "block_id": "blk-a",
                    "resolved": True,
                    "state": "accepted",
                },
            },
        )

        body = _review_get(client, slug)
        assert [p["id"] for p in body["proposals"]] == ["applying"]
        assert body["proposals"][0]["reason"] == "version_stale"
        assert proposals_path(slug).read_bytes() != raw
        assert proposal_state_path(slug).exists()

    def test_empty_document_append_and_missing_target_do_not_raise(self, client):
        document = _empty_note()
        slug = document.meta.slug
        _propose(
            slug,
            "insert",
            id="append",
            payload={"type": "paragraph", "text": "first"},
        )

        body = _review_get(client, slug)
        assert body["proposalsEnabled"] is True
        assert [p["id"] for p in body["proposals"]] == ["append"]
        append = _review_by_id(body)["append"]
        assert append["state"] == "pending"
        assert append["position"] == 0
        assert append["review"]["current"]["target"] is None
        assert append["review"]["current"]["previous"] is None
        assert append["review"]["current"]["next"] is None

        stored = load_proposals(slug)
        stored["ghost"] = Proposal(
            id="ghost",
            kind="write",
            block_id="missing-block",
            payload={"text": "x"},
            sequence=2,
        )
        save_proposals(slug, stored)

        body = _review_get(client, slug)
        # The append is pending and sorts first; the missing target is last even
        # though its sequence is higher.
        assert [p["id"] for p in body["proposals"]] == ["append", "ghost"]
        ghost = _review_by_id(body)["ghost"]
        assert ghost["state"] == "conflicted"
        assert ghost["reason"] == "target_missing"
        assert ghost["position"] is None
        assert ghost["review"]["current"]["previous"] is None
        assert ghost["review"]["current"]["next"] is None

    def test_conflicted_still_present_proposals_sort_last_despite_position(
        self, client
    ):
        document = _review_note()
        slug = document.meta.slug
        # Pending entries at later positions, with higher sequences.
        _propose(
            slug, "write", id="pending-early", block_id="blk-a", payload={"text": "one"}
        )
        _propose(
            slug, "write", id="pending-late", block_id="blk-d", payload={"text": "two"}
        )
        # A target_changed conflict whose target still exists at position 1 and
        # whose sequence is LOWER than every pending entry.
        _propose(
            slug,
            "write",
            id="conflict-target",
            block_id="blk-b",
            payload={"text": "three"},
        )
        # An insert whose anchor still exists but whose anchor changed.
        _propose(
            slug,
            "insert",
            id="conflict-anchor",
            anchor_id="blk-c",
            payload={"type": "paragraph", "text": "four"},
        )

        live = load_document(slug)
        live.get_block("blk-b").data["text"] = "Beta edited"
        live.get_block("blk-c").data["text"] = "gamma edited"
        live.meta.version += 1
        save_document(live)

        stored = load_proposals(slug)
        stored["conflict-target"].sequence = 1
        stored["conflict-anchor"].sequence = 2
        stored["pending-early"].sequence = 3
        stored["pending-late"].sequence = 4
        save_proposals(slug, stored)

        first = _review_get(client, slug)
        second = _review_get(client, slug)
        assert first == second
        assert [p["id"] for p in first["proposals"]] == [
            "pending-early",
            "pending-late",
            "conflict-target",
            "conflict-anchor",
        ]
        reasons = {p["id"]: p["reason"] for p in first["proposals"]}
        assert reasons["conflict-target"] == "target_changed"
        assert reasons["conflict-anchor"] == "dependency_changed"
        # The conflicted target still exists, yet its position does not lift it.
        assert _review_by_id(first)["conflict-target"]["position"] == 1

    def test_append_and_missing_target_share_no_fabricated_position(self, client):
        document = _review_note()
        slug = document.meta.slug
        # An append sits at the end of a four-block document.
        _propose(
            slug,
            "insert",
            id="append",
            payload={"type": "paragraph", "text": "last"},
        )
        stored = load_proposals(slug)
        # A missing target once shared the fabricated end-of-document sentinel.
        stored["ghost"] = Proposal(
            id="ghost",
            kind="write",
            block_id="missing-block",
            payload={"text": "x"},
        )
        save_proposals(slug, stored)

        first = _review_get(client, slug)
        second = _review_get(client, slug)
        assert first == second
        assert [p["id"] for p in first["proposals"]] == ["append", "ghost"]
        assert _review_by_id(first)["append"]["position"] == 4
        ghost = _review_by_id(first)["ghost"]
        assert ghost["position"] is None
        assert ghost["review"]["current"]["position"] is None
        assert ghost["state"] == "conflicted"


# ---------------------------------------------------------------------------
# Stage 4: safe acceptance, dependency validation and crash recovery
# ---------------------------------------------------------------------------


def _stage4_note(client):
    return create(client, "Stage Four", "# H\n\nfirst\n\nsecond\n\nthird")


def _accept(client, slug, proposal_id, version=None):
    payload = {} if version is None else {"version": version}
    return client.post(
        f"{PREFIX}/api/notes/{slug}/proposals/{proposal_id}/accept", json=payload
    )


def _agent_revisions(slug):
    from wichy.tools.notes.revisions import all_entries

    return [entry for entry in all_entries(slug) if entry.get("author") == "agent"]


class TestAcceptedStaleSuppliedVersion:
    def test_unrelated_edit_with_stale_supplied_version_still_accepts(self, client):
        slug = _stage4_note(client)["slug"]
        document = load_document(slug)
        target = document.blocks[1]
        from wichy.tools.notes.agent_tools import _propose_or_none

        assert (
            _propose_or_none(
                slug,
                Proposal(
                    id="w",
                    kind="write",
                    block_id=target.id,
                    payload={"text": "changed"},
                ),
            )
            is not None
        )
        # Unrelated block edited after the proposal, advancing the version.
        from wichy.tools.notes.blocks import locked_document, replace_block

        with locked_document(slug, None, author="user") as live:
            replace_block(
                live,
                document.blocks[3].id,
                data={"text": "unrelated edit"},
                author="user",
                block_type="paragraph",
            )
        stale = 1
        response = _accept(client, slug, "w", stale)
        assert response.status_code == 200, response.get_data(as_text=True)
        body = response.get_json()
        assert body["outcome"]["state"] == "accepted"
        assert body["outcome"]["applied_version"] == 3
        assert load_document(slug).get_block(target.id).data["text"] == "changed"
        assert load_document(slug).blocks[3].data["text"] == "unrelated edit"
        assert load_document(slug).meta.version == 3
        assert len(_agent_revisions(slug)) == 1

    def test_changed_target_conflict_reports_reason_and_remaining(self, client):
        slug = _stage4_note(client)["slug"]
        document = load_document(slug)
        target = document.blocks[1]
        fingerprint = fingerprint_block(target)
        add_proposal(
            slug,
            "write",
            id="w",
            block_id=target.id,
            payload={"text": "changed"},
            fingerprint=fingerprint,
        )
        add_proposal(slug, "delete", id="keep", block_id=document.blocks[2].id)
        from wichy.tools.notes.blocks import locked_document, replace_block

        with locked_document(slug, None, author="user") as live:
            replace_block(
                live,
                target.id,
                data={"text": "user changed it"},
                author="user",
                block_type="paragraph",
            )
        response = _accept(client, slug, "w", load_document(slug).meta.version)
        body = response.get_json()
        assert response.status_code == 409, body
        assert body["reason"] == "target_changed"
        assert body["proposal"]["id"] == "w"
        assert body["version"] == load_document(slug).meta.version
        assert [p["id"] for p in body["proposals"]] == ["w", "keep"]
        assert (
            load_document(slug).get_block(target.id).data["text"] == "user changed it"
        )

    def test_legacy_version_stale_is_refused_not_applied(self, client):
        document = _review_note()
        slug = document.meta.slug
        _raw_file(
            slug,
            {
                "legacy": {
                    "id": "legacy",
                    "kind": "write",
                    "block_id": "blk-a",
                    "payload": {"text": "legacy edit"},
                }
            },
        )
        response = _accept(client, slug, "legacy", load_document(slug).meta.version)
        body = response.get_json()
        assert response.status_code == 409, body
        assert body["reason"] == "version_stale"
        assert load_document(slug).get_block("blk-a").data["text"] == "alpha"


class TestAcceptedAllKindsAccepted:
    def test_every_kind_applies_once_with_agent_attribution(self, client):
        from wichy.tools.notes.agent_tools import _propose_or_none

        document = _review_note()
        slug = document.meta.slug
        from wichy.tools.notes.blocks import insert_block as _ins

        live = load_document(slug)
        _ins(
            live,
            block_type="question",
            data={"text": "q", "answered": False},
            author="user",
            block_id="blk-q",
        )
        live.meta.version += 1
        save_document(live)
        proposals = [
            Proposal(
                id="ins",
                kind="insert",
                anchor_id="blk-a",
                payload={"type": "paragraph", "text": "inserted"},
            ),
            Proposal(
                id="wr", kind="write", block_id="blk-b", payload={"text": "rewritten"}
            ),
            Proposal(
                id="ct",
                kind="change_type",
                block_id="blk-c",
                payload={"type": "header"},
            ),
            Proposal(
                id="mv",
                kind="move",
                block_id="blk-a",
                payload={"after_block_id": "blk-d"},
            ),
            Proposal(id="del", kind="delete", block_id="blk-d"),
            Proposal(
                id="ans", kind="write", block_id="blk-q", payload={"answer": True}
            ),
        ]
        for proposal in proposals:
            assert _propose_or_none(slug, proposal) is not None
        ids_before = [block.id for block in load_document(slug).blocks]
        revisions_before = len(_agent_revisions(slug))
        base_version = load_document(slug).meta.version
        expected_versions = 0
        for proposal in proposals:
            response = _accept(
                client, slug, proposal.id, load_document(slug).meta.version
            )
            assert response.status_code == 200, (
                proposal.id,
                response.get_data(as_text=True),
            )
            expected_versions += 1
        assert len(_agent_revisions(slug)) == revisions_before + len(proposals)
        final = load_document(slug)
        ids_after = [block.id for block in final.blocks]
        assert "blk-q" in ids_after
        assert final.get_block("blk-q").data["answered"] is True
        assert set(ids_before) - set(ids_after) == {"blk-d"}
        assert any(block.id.startswith("blk-") for block in final.blocks)
        # One accept is one version bump, whatever kind it is.
        assert final.meta.version == base_version + expected_versions


class TestAcceptedOutOfOrderInserts:
    def test_sequence_position_orders_out_of_order_siblings(self):
        from wichy.tools.notes.blocks import (
            create_document,
            insert_block_at,
        )
        from wichy.tools.notes.proposals import insert_position

        document = create_document(
            "Seq",
            [
                {"id": "anchor", "type": "paragraph", "data": {"text": "a"}},
                {"id": "tail", "type": "paragraph", "data": {"text": "t"}},
            ],
        )
        for sequence in (3, 1, 2):
            index = insert_position(document, "anchor", sequence)
            assert index is not None
            insert_block_at(
                document,
                block_type="paragraph",
                data={"text": f"s{sequence}"},
                author="agent",
                index=index,
                block_id=f"blk-{sequence}",
                insert_sequence=sequence,
                insert_proposal_id=f"p{sequence}",
                insert_anchor_id="anchor",
            )
        order = [
            block.id
            for block in document.blocks
            if getattr(block.meta, "insert_sequence", None) is not None
        ]
        assert order == ["blk-1", "blk-2", "blk-3"]
        first = next(b for b in document.blocks if b.id == "blk-1")
        assert first.meta.insert_proposal_id == "p1"
        assert first.meta.insert_anchor_id == "anchor"
        assert first.meta.insert_sequence == 1

    def test_missing_original_anchor_has_no_insert_position(self):
        from wichy.tools.notes.blocks import create_document
        from wichy.tools.notes.proposals import insert_position

        document = create_document(
            "NoAnchor",
            [{"id": "keep", "type": "paragraph", "data": {"text": "k"}}],
        )
        assert insert_position(document, "gone", 2) is None


class TestAcceptedRecoveryReconcile:
    def _applying(self, slug, proposal_id="p", kind="write", block_id="blk-a"):
        from wichy.tools.notes.models import BlockSnapshot as _BS, ProposalReview as _PR

        stored = load_proposals(slug)
        original = load_document(slug).get_block(block_id)
        assert original is not None
        stored[proposal_id] = Proposal(
            id=proposal_id,
            kind=kind,
            block_id=block_id,
            payload={"text": "applied text"},
            state="applying",
            fingerprint=fingerprint_block(original),
            target_type=original.type,
            sequence=1,
            review=_PR(
                before=_BS(
                    block_id=block_id,
                    type="paragraph",
                    data={"text": "alpha"},
                    plain_text="alpha",
                    position=0,
                ),
                after=_BS(
                    block_id=block_id,
                    type="paragraph",
                    data={"text": "applied text"},
                    plain_text="applied text",
                    position=0,
                ),
            ),
        )
        save_proposals(slug, stored)

    def test_exactly_applied_reconciles_to_accepted(self, notes_dir):
        from wichy.tools.notes.blocks import create_document, replace_block
        from wichy.tools.notes.proposals import reconcile_applying

        document = create_document(
            "Rec",
            [{"id": "blk-a", "type": "paragraph", "data": {"text": "alpha"}}],
        )
        slug = document.meta.slug
        self._applying(slug)
        replace_block(document, "blk-a", data={"text": "applied text"}, author="agent")
        document.meta.version += 1
        save_document(document)
        reconcile_applying(slug)
        stored = load_proposals(slug)["p"]
        assert stored.state == "accepted"
        assert stored.resolved is True
        assert stored.outcome is not None
        assert stored.outcome.state == "accepted"

    def test_unapplied_reconciles_back_to_pending_without_reapplying(self, notes_dir):
        from wichy.tools.notes.blocks import create_document
        from wichy.tools.notes.proposals import reconcile_applying

        document = create_document(
            "Rec",
            [{"id": "blk-a", "type": "paragraph", "data": {"text": "alpha"}}],
        )
        slug = document.meta.slug
        self._applying(slug)
        reconcile_applying(slug)
        stored = load_proposals(slug)["p"]
        assert stored.state == "pending"
        assert stored.outcome is None
        assert load_document(slug).get_block("blk-a").data["text"] == "alpha"

    def test_mismatched_document_reconciles_as_conflict_not_reapplied(self, notes_dir):
        from wichy.tools.notes.blocks import create_document, replace_block
        from wichy.tools.notes.proposals import reconcile_applying, list_review_payloads

        document = create_document(
            "Rec",
            [{"id": "blk-a", "type": "paragraph", "data": {"text": "alpha"}}],
        )
        slug = document.meta.slug
        self._applying(slug)
        replace_block(document, "blk-a", data={"text": "something else"}, author="user")
        document.meta.version += 1
        save_document(document)
        reconcile_applying(slug)
        stored = load_proposals(slug)["p"]
        assert stored.state == "pending"
        payloads = list_review_payloads(load_proposals(slug), load_document(slug))
        (payload,) = payloads
        assert payload["state"] == "conflicted"
        assert payload["reason"] == "target_changed"
        assert load_document(slug).get_block("blk-a").data["text"] == "something else"


class TestAcceptedRecoveryFaults:
    def _write_proposal(self, client):
        from wichy.tools.notes.blocks import create_document

        document = create_document(
            "Recovery", [{"id": "blk-a", "type": "paragraph", "data": {"text": "old"}}]
        )
        slug = document.meta.slug
        assert (
            _propose_or_none(
                slug,
                Proposal(
                    id="write",
                    kind="write",
                    block_id="blk-a",
                    payload={"text": "new"},
                ),
            )
            is not None
        )
        return slug

    def test_document_failure_restores_pending_without_content_change(
        self, client, monkeypatch
    ):
        slug = self._write_proposal(client)
        from wichy.tools.notes import blocks as blocks_module

        original_save = blocks_module.save_document
        monkeypatch.setattr(
            blocks_module,
            "save_document",
            lambda document: (_ for _ in ()).throw(OSError("injected")),
        )
        response = _accept(client, slug, "write", 1)
        assert response.status_code == 500
        assert load_document(slug).get_block("blk-a").data["text"] == "old"
        assert load_proposals(slug)["write"].state == "applying"

        monkeypatch.setattr(blocks_module, "save_document", original_save)
        body = _review_get(client, slug)
        assert body["proposals"][0]["state"] == "pending"
        assert load_document(slug).get_block("blk-a").data["text"] == "old"
        response = _accept(client, slug, "write", 1)
        assert response.status_code == 200
        assert load_document(slug).get_block("blk-a").data["text"] == "new"

    def test_queue_failure_reconciles_outcome_and_restores_delivery(
        self, client, monkeypatch
    ):
        from wichy.tools.notes.state import peek_agent_changes

        slug = self._write_proposal(client)
        from wichy.tools.notes import blocks as blocks_module

        original_queue = blocks_module.queue_agent_change
        monkeypatch.setattr(
            blocks_module,
            "queue_agent_change",
            lambda slug, op: (_ for _ in ()).throw(OSError("injected")),
        )
        response = _accept(client, slug, "write", 1)
        assert response.status_code == 500
        assert load_document(slug).get_block("blk-a").data["text"] == "new"
        assert load_proposals(slug)["write"].state == "applying"

        monkeypatch.setattr(blocks_module, "queue_agent_change", original_queue)
        body = _review_get(client, slug)
        assert body["proposals"] == []
        stored = load_proposals(slug)["write"]
        assert stored.state == "accepted"
        assert stored.outcome.applied_version == 2
        queued = peek_agent_changes(slug)
        assert len(queued) == 1
        assert queued[0]["block_id"] == "blk-a"
        assert queued[0]["data"]["text"] == "new"
        assert len(_agent_revisions(slug)) == 1

    def test_outcome_failure_is_repaired_without_duplicate_queue(
        self, client, monkeypatch
    ):
        from wichy.tools.notes.state import peek_agent_changes

        slug = self._write_proposal(client)
        original_outcome = api.record_accepted_outcome
        monkeypatch.setattr(
            api,
            "record_accepted_outcome",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                ProposalStoreError("injected")
            ),
        )
        response = _accept(client, slug, "write", 1)
        assert response.status_code == 500
        queued = peek_agent_changes(slug)
        assert len(queued) == 1
        assert load_proposals(slug)["write"].state == "applying"

        monkeypatch.setattr(api, "record_accepted_outcome", original_outcome)
        assert _review_get(client, slug)["proposals"] == []
        assert load_proposals(slug)["write"].state == "accepted"
        assert peek_agent_changes(slug) == queued
        assert load_document(slug).meta.version == 2
        response = _accept(client, slug, "write", 2)
        assert response.status_code == 200
        assert response.get_json()["outcome"]["state"] == "accepted"
        assert peek_agent_changes(slug) == queued
        assert len(_agent_revisions(slug)) == 1

    def test_restart_does_not_replay_stale_recovery(self, client, monkeypatch):
        from wichy.tools.notes.state import peek_agent_changes

        slug = self._write_proposal(client)
        original_outcome = api.record_accepted_outcome
        monkeypatch.setattr(
            api,
            "record_accepted_outcome",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                ProposalStoreError("injected")
            ),
        )
        assert _accept(client, slug, "write", 1).status_code == 500
        monkeypatch.setattr(api, "record_accepted_outcome", original_outcome)
        monkeypatch.setattr(proposals_module, "_PROCESS_TOKEN", "new-process")
        reset_state()
        assert peek_agent_changes(slug) == []
        assert _review_get(client, slug)["proposals"] == []
        assert load_proposals(slug)["write"].state == "accepted"
        assert peek_agent_changes(slug) == []
        assert load_proposal_state(slug)["recovery"] == []


class TestAcceptedInsertLedger:
    def test_http_out_of_order_acceptance_and_pruning_keep_creation_order(self, client):
        from wichy.tools.notes.blocks import create_document

        document = create_document("Ordered inserts", [])
        slug = document.meta.slug
        total = MAX_TERMINAL_OUTCOMES + 3
        for index in range(total):
            assert (
                _propose_or_none(
                    slug,
                    Proposal(
                        id=f"insert-{index}",
                        kind="insert",
                        payload={"type": "paragraph", "text": f"text-{index}"},
                    ),
                )
                is not None
            )
        for index in list(range(1, total, 2)) + list(range(0, total, 2)):
            response = _accept(
                client, slug, f"insert-{index}", load_document(slug).meta.version
            )
            assert response.status_code == 200, response.get_data(as_text=True)
        final = load_document(slug)
        assert [block.data["text"] for block in final.blocks] == [
            f"text-{index}" for index in range(total)
        ]
        state = load_proposal_state(slug)
        assert len(state["accepted_inserts"]) == total
        assert len(load_proposals(slug)) == MAX_TERMINAL_OUTCOMES
        reset_state()
        assert [block.data["text"] for block in load_document(slug).blocks] == [
            f"text-{index}" for index in range(total)
        ]

    def test_deleted_and_moved_siblings_do_not_change_sequence_placement(self):
        from wichy.tools.notes.blocks import (
            create_document,
            delete_block,
            insert_block_at,
            move_block,
        )
        from wichy.tools.notes.proposals import insert_position

        document = create_document(
            "Placement", [{"id": "anchor", "type": "paragraph", "data": {"text": "a"}}]
        )

        def add_insert(sequence):
            insert_block_at(
                document,
                block_type="paragraph",
                data={"text": str(sequence)},
                author="agent",
                index=insert_position(document, "anchor", sequence),
                block_id=f"blk-{sequence}",
                insert_sequence=sequence,
                insert_proposal_id=f"p-{sequence}",
                insert_anchor_id="anchor",
            )

        add_insert(2)
        add_insert(4)
        move_block(document, "blk-2", after_block_id="blk-4")
        add_insert(3)
        assert [block.id for block in document.blocks] == [
            "anchor",
            "blk-2",
            "blk-3",
            "blk-4",
        ]

        delete_block(document, "blk-4")
        add_insert(1)
        assert [block.id for block in document.blocks] == [
            "anchor",
            "blk-1",
            "blk-2",
            "blk-3",
        ]


class TestConcurrentAcceptance:
    def test_duplicate_insert_requests_apply_once(self, client):
        import threading
        from wichy.tools.notes.state import peek_agent_changes

        document = _review_note()
        slug = document.meta.slug
        assert (
            _propose_or_none(
                slug,
                Proposal(
                    id="race",
                    kind="insert",
                    anchor_id="blk-a",
                    payload={"type": "paragraph", "text": "raced"},
                ),
            )
            is not None
        )
        hint = load_proposals(slug)["race"].block_id_hint
        barrier = threading.Barrier(2)
        responses = []

        def request():
            with client.application.test_client() as threaded:
                barrier.wait(timeout=5)
                responses.append(
                    threaded.post(
                        f"{PREFIX}/api/notes/{slug}/proposals/race/accept",
                        json={"version": 1},
                    )
                )

        threads = [threading.Thread(target=request) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
            assert not thread.is_alive()
        assert [response.status_code for response in responses] == [200, 200]
        assert [block.id for block in load_document(slug).blocks].count(hint) == 1
        assert load_document(slug).meta.version == 2
        assert len(_agent_revisions(slug)) == 1
        assert len(peek_agent_changes(slug)) == 1


# ---------------------------------------------------------------------------
# Stage 6: conversation-log outcome cursors
# ---------------------------------------------------------------------------


class _LogContext:
    """A real-context stand-in exposing only what read_outcomes may touch."""

    def __init__(self):
        self.logs = []

    def add_log(self, data):
        self.logs.append({**data, "type": "log"})


def _terminal(slug, proposal_id, kind="delete", **kwargs):
    proposal = Proposal(
        id=proposal_id,
        kind=kind,
        block_id=kwargs.pop("block_id", f"blk-{proposal_id}"),
        resolved=True,
        **kwargs,
    )
    create_or_supersede(slug, proposal)
    return proposal


def _cursor_logs(context):
    return [e for e in context.logs if e.get("kind") == "notes_proposal_outcome_cursor"]


class TestReadOutcomes:
    @pytest.fixture
    def slug(self, notes_dir):
        return "outcomes"

    def test_returns_only_terminal_with_outcome_in_sequence_order(self, slug):
        _terminal(slug, "p-a")
        create_or_supersede(slug, Proposal(id="p-pending", kind="delete", block_id="b"))
        _terminal(slug, "p-b")
        outcomes = read_outcomes(slug)
        assert [o["id"] for o in outcomes] == ["p-a", "p-b"]
        assert all(o["state"] == "rejected" for o in outcomes)
        assert [o["sequence"] for o in outcomes] == [1, 3]
        # No full review snapshot leaks into the summary.
        assert all("review" not in o and "payload" not in o for o in outcomes)

    def test_pending_and_applying_are_excluded(self, slug):
        create_or_supersede(slug, Proposal(id="p-pending", kind="delete", block_id="a"))
        create_or_supersede(
            slug,
            Proposal(id="p-applying", kind="delete", block_id="b", state="applying"),
        )
        assert read_outcomes(slug) == []

    def test_cursor_advances_once_and_next_read_is_empty(self, slug):
        context = _LogContext()
        _terminal(slug, "p-1")
        from wichy.tools.notes import execution

        reset = execution.execution_hook(execution.execution_kwargs(context, "root"))
        try:
            first = read_outcomes(slug)
            second = read_outcomes(slug)
        finally:
            reset()
        assert [o["id"] for o in first] == ["p-1"]
        assert second == []
        logs = _cursor_logs(context)
        assert len(logs) == 1
        assert logs[0]["slug"] == slug
        assert logs[0]["last_sequence"] == 1

    def test_only_new_outcomes_returned_after_cursor(self, slug):
        context = _LogContext()
        _terminal(slug, "p-1")
        from wichy.tools.notes import execution

        reset = execution.execution_hook(execution.execution_kwargs(context, "root"))
        try:
            read_outcomes(slug)
            _terminal(slug, "p-2")
            later = read_outcomes(slug)
        finally:
            reset()
        assert [o["id"] for o in later] == ["p-2"]
        assert len(_cursor_logs(context)) == 2

    def test_two_contexts_are_independent(self, slug):
        one, two = _LogContext(), _LogContext()
        _terminal(slug, "p-1")
        from wichy.tools.notes import execution

        for context in (one, two):
            reset = execution.execution_hook(
                execution.execution_kwargs(context, "root")
            )
            try:
                assert [o["id"] for o in read_outcomes(slug)] == ["p-1"]
            finally:
                reset()
        assert len(_cursor_logs(one)) == 1
        assert len(_cursor_logs(two)) == 1

    def test_missing_context_returns_all_every_time_without_logs(self, slug):
        _terminal(slug, "p-1")
        assert [o["id"] for o in read_outcomes(slug)] == ["p-1"]
        assert [o["id"] for o in read_outcomes(slug)] == ["p-1"]

    def test_invalid_cursor_log_is_ignored(self, slug):
        context = _LogContext()
        context.logs.append(
            {
                "type": "log",
                "kind": "notes_proposal_outcome_cursor",
                "slug": slug,
                "last_sequence": "not-an-int",
            }
        )
        _terminal(slug, "p-1")
        from wichy.tools.notes import execution

        reset = execution.execution_hook(execution.execution_kwargs(context, "root"))
        try:
            assert [o["id"] for o in read_outcomes(slug)] == ["p-1"]
        finally:
            reset()

    def test_missing_file_reads_as_empty(self, slug):
        assert read_outcomes(slug) == []

    def test_corrupt_store_raises_and_does_not_advance(self, slug):
        context = _LogContext()
        _terminal(slug, "p-1")
        proposals_path(slug).write_bytes(b'{"x": \xff\xfe}')
        from wichy.tools.notes import execution

        reset = execution.execution_hook(execution.execution_kwargs(context, "root"))
        try:
            with pytest.raises(ProposalStoreError):
                read_outcomes(slug)
            assert _cursor_logs(context) == []
        finally:
            reset()

    def test_fifty_bound_returns_the_newest(self, slug):
        for index in range(MAX_TERMINAL_OUTCOMES + 3):
            _terminal(slug, f"p-{index:03d}")
        outcomes = read_outcomes(slug)
        assert len(outcomes) == MAX_TERMINAL_OUTCOMES
        assert outcomes[0]["id"] == "p-003"
        assert outcomes[-1]["id"] == "p-052"
