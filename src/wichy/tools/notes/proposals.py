"""Proposal storage: agent edits awaiting accept or reject.

The proposal file ``<slug>.proposals.json`` is keyed by proposal id and is the
sole authority for proposal state. A companion ``<slug>.proposal-state.json``
keeps the monotonic sequence high-water mark, the accepted-insert ledger, and
recovery records that must outlive terminal-outcome pruning.
"""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any, Mapping, cast

from pydantic import ValidationError

from wichy.tools.file_safety import atomic_write
from wichy.tools.notes.blocks import document_lock, notes_dir
from wichy.tools.notes.models import (
    Block,
    BlockDocument,
    BlockSnapshot,
    Proposal,
    ProposalConflictReason,
    ProposalOutcome,
    ProposalScope,
    ProposalTerminalState,
)


#: A proposal store read, validation, or write failed.
class ProposalStoreError(RuntimeError):
    """The on-disk proposal store could not be read, parsed, or written."""


#: Terminal states retained, oldest first, up to this many per note.
MAX_TERMINAL_OUTCOMES = 50

_TERMINAL_STATES: frozenset[str] = frozenset(
    {"superseded", "accepted", "rejected", "dismissed"}
)


def proposals_path(slug: str) -> Path:
    """The proposal file for ``slug``, beside its document."""
    return notes_dir() / f"{slug}.proposals.json"


def proposal_state_path(slug: str) -> Path:
    """The auxiliary proposal-state file for ``slug``."""
    return notes_dir() / f"{slug}.proposal-state.json"


def fingerprint_block(block: Block) -> str:
    """A stable hash of a block's type and data, ignoring its meta."""
    canonical = json.dumps(
        {"type": block.type, "data": block.data},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _read_object(path: Path, label: str) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except UnicodeError as e:
        raise ProposalStoreError(f"Could not read {label} {path.name}: {e}") from e
    except OSError as e:
        raise ProposalStoreError(f"Could not read {label} {path.name}: {e}") from e
    try:
        payload = json.loads(raw)
    except (ValueError, TypeError) as e:
        raise ProposalStoreError(f"Could not parse {label} {path.name}: {e}") from e
    if not isinstance(payload, dict):
        raise ProposalStoreError(f"{label.capitalize()} {path.name} is not an object.")
    return payload


def _load_proposals_unlocked(slug: str) -> dict[str, Proposal]:
    payload = _read_object(proposals_path(slug), "proposal file")
    proposals: dict[str, Proposal] = {}
    for proposal_id, item in payload.items():
        if not isinstance(proposal_id, str) or not isinstance(item, dict):
            raise ProposalStoreError(
                f"Proposal file {proposals_path(slug).name} has an invalid entry."
            )
        try:
            proposals[proposal_id] = Proposal.model_validate(item)
        except ValidationError as e:
            raise ProposalStoreError(f"Proposal {proposal_id!r} is invalid: {e}") from e
    return proposals


def _default_state() -> dict[str, Any]:
    return {"next_sequence": 1, "accepted_inserts": [], "recovery": []}


def _validate_aux(payload: dict[str, Any], slug: str) -> dict[str, Any]:
    unknown = sorted(set(payload) - {"next_sequence", "accepted_inserts", "recovery"})
    if unknown:
        raise ProposalStoreError(
            f"Proposal state for {slug!r} has unknown keys: {', '.join(unknown)}."
        )
    state = _default_state()
    if "next_sequence" in payload:
        value = payload["next_sequence"]
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ProposalStoreError(
                f"Proposal state for {slug!r} has an invalid next_sequence."
            )
        state["next_sequence"] = value
    inserts = payload.get("accepted_inserts", [])
    if not isinstance(inserts, list):
        raise ProposalStoreError(
            f"Proposal state for {slug!r} has invalid accepted_inserts."
        )
    for entry in inserts:
        if not isinstance(entry, dict):
            raise ProposalStoreError(
                f"Proposal state for {slug!r} has an invalid insert entry."
            )
        sequence = entry.get("sequence")
        block_id = entry.get("block_id")
        anchor_id = entry.get("anchor_id")
        if (
            isinstance(sequence, bool)
            or not isinstance(sequence, int)
            or not isinstance(block_id, str)
            or not (anchor_id is None or isinstance(anchor_id, str))
        ):
            raise ProposalStoreError(
                f"Proposal state for {slug!r} has an invalid insert entry."
            )
        state["accepted_inserts"].append(
            {"sequence": sequence, "block_id": block_id, "anchor_id": anchor_id}
        )
    recovery = payload.get("recovery", [])
    if not isinstance(recovery, list):
        raise ProposalStoreError(
            f"Proposal state for {slug!r} has invalid recovery records."
        )
    for entry in recovery:
        if not isinstance(entry, dict):
            raise ProposalStoreError(
                f"Proposal state for {slug!r} has an invalid recovery record."
            )
        proposal_id = entry.get("proposal_id")
        ops = entry.get("ops")
        version = entry.get("version")
        if (
            not isinstance(proposal_id, str)
            or not isinstance(ops, list)
            or isinstance(version, bool)
            or not isinstance(version, int)
        ):
            raise ProposalStoreError(
                f"Proposal state for {slug!r} has an invalid recovery record."
            )
        record: dict[str, Any] = {
            "proposal_id": proposal_id,
            "ops": ops,
            "version": version,
        }
        if isinstance(entry.get("process"), str):
            record["process"] = entry["process"]
        state["recovery"].append(record)
    return state


def _load_state_unlocked(slug: str) -> dict[str, Any]:
    return _validate_aux(
        _read_object(proposal_state_path(slug), "proposal state file"), slug
    )


def _write_atomic(path: Path, content: str, label: str) -> None:
    """Write ``path`` atomically, surfacing OSError as ProposalStoreError."""
    try:
        atomic_write(str(path), content, encoding="utf-8")
    except OSError as e:
        raise ProposalStoreError(f"Could not write {label} {path.name}: {e}") from e


def _remove_file(path: Path, label: str) -> None:
    """Remove ``path``, ignoring only an absent file and wrapping other OSErrors."""
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError as e:
        raise ProposalStoreError(f"Could not remove {label} {path.name}: {e}") from e


def _save_state_unlocked(slug: str, state: Mapping[str, Any]) -> None:
    _load_state_unlocked(slug)
    normalized = _validate_aux(dict(state), slug)
    ledger_high = max(
        (entry["sequence"] for entry in normalized["accepted_inserts"]), default=0
    )
    normalized["next_sequence"] = max(normalized["next_sequence"], ledger_high + 1)
    _write_atomic(
        proposal_state_path(slug),
        json.dumps(normalized, indent=2, ensure_ascii=False),
        "proposal state file",
    )


def load_proposal_state(slug: str) -> dict[str, Any]:
    """Load ``slug``'s auxiliary state, returning safe defaults when absent."""
    with document_lock(slug):
        return _load_state_unlocked(slug)


def save_proposal_state(slug: str, state: Mapping[str, Any]) -> None:
    """Replace ``slug``'s auxiliary state after validating it."""
    with document_lock(slug):
        _save_state_unlocked(slug, state)


_SCOPE_BY_KIND: dict[str, ProposalScope] = {
    "insert": "insert",
    "change_type": "write",
    "write": "write",
    "delete": "delete",
    "move": "move",
}


def _derive_scope(proposal: Proposal) -> ProposalScope | None:
    if proposal.scope is not None:
        return proposal.scope
    if proposal.kind == "insert":
        return "insert"
    if proposal.payload.get("answer") is True:
        return "answer"
    return _SCOPE_BY_KIND.get(proposal.kind)


def _is_terminal(proposal: Proposal) -> bool:
    return proposal.resolved or proposal.state in _TERMINAL_STATES


def _high_water(state: Mapping[str, Any], proposals: Mapping[str, Proposal]) -> int:
    highest = int(state["next_sequence"])
    for entry in state["accepted_inserts"]:
        sequence = entry["sequence"]
        if sequence >= highest:
            highest = sequence + 1
    for proposal in proposals.values():
        if proposal.sequence is not None and proposal.sequence >= highest:
            highest = proposal.sequence + 1
    return max(highest, 1)


def _assign_legacy_sequences(proposals: Mapping[str, Proposal], start: int) -> int:
    pending = [
        (proposal_id, proposal)
        for proposal_id, proposal in proposals.items()
        if proposal.sequence is None
    ]
    pending.sort(key=lambda item: (item[1].created, item[0]))
    for _, proposal in pending:
        proposal.sequence = start
        start += 1
    return start


def _terminal_order(proposal: Proposal) -> tuple[str, bool, int, str, str, str]:
    decided = proposal.outcome.decided if proposal.outcome is not None else ""
    sequence = proposal.sequence
    return (
        decided,
        sequence is None,
        sequence if sequence is not None else 0,
        proposal.created,
        proposal.id,
        proposal.state,
    )


def _prune_terminal(proposals: dict[str, Proposal]) -> None:
    terminal = [p for p in proposals.values() if _is_terminal(p)]
    if len(terminal) <= MAX_TERMINAL_OUTCOMES:
        return
    terminal.sort(key=_terminal_order)
    for proposal in terminal[: len(terminal) - MAX_TERMINAL_OUTCOMES]:
        proposals.pop(proposal.id, None)


def _ensure_terminal_outcome(proposals: Mapping[str, Proposal]) -> None:
    for proposal in proposals.values():
        if proposal.resolved and proposal.state == "pending":
            proposal.state = "rejected"
        if proposal.outcome is not None or not _is_terminal(proposal):
            continue
        terminal = "rejected"
        if proposal.state in _TERMINAL_STATES:
            terminal = proposal.state
        proposal.outcome = ProposalOutcome(state=cast(ProposalTerminalState, terminal))


def _save_unlocked(slug: str, proposals: dict[str, Proposal]) -> None:
    existing = _load_proposals_unlocked(slug)
    state = _load_state_unlocked(slug)
    _ensure_terminal_outcome(proposals)
    high = _high_water(state, proposals)
    high = _assign_legacy_sequences(proposals, high)
    if not proposals:
        prior_high = _high_water(state, existing)
        high = max(high, _assign_legacy_sequences(existing, prior_high))
    _prune_terminal(proposals)
    state["next_sequence"] = max(int(state["next_sequence"]), high)
    _save_state_unlocked(slug, state)
    path = proposals_path(slug)
    if proposals:
        payload = {
            proposal_id: proposal.model_dump()
            for proposal_id, proposal in proposals.items()
        }
        _write_atomic(
            path,
            json.dumps(payload, indent=2, ensure_ascii=False),
            "proposal file",
        )
        return
    _remove_file(path, "proposal file")


def _save_with_state_unlocked(
    slug: str, proposals: dict[str, Proposal], state: dict[str, Any]
) -> None:
    """Write supplied ``state`` first, then the proposal file, with one ledger view."""
    existing = _load_proposals_unlocked(slug)
    _load_state_unlocked(slug)
    normalized = _validate_aux(dict(state), slug)
    _ensure_terminal_outcome(proposals)
    high = _high_water(normalized, proposals)
    high = _assign_legacy_sequences(proposals, high)
    if not proposals:
        prior_high = _high_water(normalized, existing)
        high = max(high, _assign_legacy_sequences(existing, prior_high))
    _prune_terminal(proposals)
    ledger_high = max(
        (entry["sequence"] for entry in normalized["accepted_inserts"]), default=0
    )
    normalized["next_sequence"] = max(
        int(normalized["next_sequence"]), high, ledger_high + 1
    )
    _write_atomic(
        proposal_state_path(slug),
        json.dumps(normalized, indent=2, ensure_ascii=False),
        "proposal state file",
    )
    path = proposals_path(slug)
    if proposals:
        payload = {
            proposal_id: proposal.model_dump()
            for proposal_id, proposal in proposals.items()
        }
        _write_atomic(
            path,
            json.dumps(payload, indent=2, ensure_ascii=False),
            "proposal file",
        )
        return
    _remove_file(path, "proposal file")


def load_proposals(slug: str) -> dict[str, Proposal]:
    """Every proposal recorded for ``slug``, or {} when the file is absent."""
    with document_lock(slug):
        return _load_proposals_unlocked(slug)


def save_proposals(slug: str, proposals: Mapping[str, Proposal]) -> None:
    """Write ``proposals`` atomically, or remove the file when there are none."""
    with document_lock(slug):
        _save_unlocked(slug, dict(proposals))


#: Conversation-log entry kind that records how far a context has read outcomes.
OUTCOME_CURSOR_KIND = "notes_proposal_outcome_cursor"


def _outcome_entry(proposal: Proposal) -> dict[str, Any]:
    """A compact outcome summary: never the full review snapshot."""
    outcome = proposal.outcome
    entry: dict[str, Any] = {
        "id": proposal.id,
        "state": outcome.state if outcome is not None else proposal.state,
        "sequence": proposal.sequence,
    }
    if outcome is not None:
        if outcome.replacement_proposal_id is not None:
            entry["replacement_id"] = outcome.replacement_proposal_id
        if outcome.applied_block_id is not None:
            entry["applied_id"] = outcome.applied_block_id
        if outcome.applied_version is not None:
            entry["applied_version"] = outcome.applied_version
    return entry


def _retained_outcomes_unlocked(slug: str, after_sequence: int) -> list[Proposal]:
    """Terminal outcomes after the cursor, oldest first, capped at the bound."""
    proposals = _load_proposals_unlocked(slug)
    retained: list[Proposal] = []
    for proposal in proposals.values():
        # Pending and applying work is never an outcome.
        if proposal.state not in _TERMINAL_STATES:
            continue
        if proposal.outcome is None:
            continue
        sequence = proposal.sequence
        if isinstance(sequence, bool) or not isinstance(sequence, int):
            continue
        if sequence <= after_sequence:
            continue
        retained.append(proposal)
    retained.sort(key=lambda item: (item.sequence, item.created, item.id))
    if len(retained) > MAX_TERMINAL_OUTCOMES:
        retained = retained[-MAX_TERMINAL_OUTCOMES:]
    return retained


def _context_cursor(context: Any, slug: str) -> int:
    """The last valid cursor this actual context recorded for ``slug``."""
    for entry in reversed(getattr(context, "logs", []) or []):
        if not isinstance(entry, dict):
            continue
        if entry.get("kind") != OUTCOME_CURSOR_KIND:
            continue
        if entry.get("slug") != slug:
            continue
        value = entry.get("last_sequence")
        if isinstance(value, bool) or not isinstance(value, int):
            continue
        return value
    return 0


def read_outcomes(slug: str, after_sequence: int | None = None) -> list[dict[str, Any]]:
    """Read terminal outcomes after this context's per-note cursor.

    The actual conversation context owns the cursor in its existing logs, so it
    survives compaction/resume and independent contexts never share progress.
    Missing context returns every retained outcome without writing a log. When
    outcomes are returned, exactly one cursor-advancement log is appended.
    """
    from wichy.tools.notes.execution import get_execution_context

    execution = get_execution_context()
    context = execution.context if execution is not None else None
    with document_lock(slug):
        if after_sequence is None:
            cursor = _context_cursor(context, slug) if context is not None else 0
        else:
            cursor = after_sequence
        retained = _retained_outcomes_unlocked(slug, cursor)
        entries = [_outcome_entry(proposal) for proposal in retained]
        if context is not None and entries:
            add_log = getattr(context, "add_log", None)
            if callable(add_log):
                add_log(
                    {
                        "type": "log",
                        "kind": OUTCOME_CURSOR_KIND,
                        "slug": slug,
                        "last_sequence": retained[-1].sequence,
                    }
                )
        return entries


def create_or_supersede(slug: str, proposal: Proposal) -> Proposal:
    """Store ``proposal`` and supersede pending proposals in its scope."""
    with document_lock(slug):
        proposals = _load_proposals_unlocked(slug)
        state = _load_state_unlocked(slug)
        existing = proposals.get(proposal.id)
        if existing is not None and _is_terminal(existing):
            raise ProposalStoreError(
                f"Proposal id {proposal.id!r} already names a terminal outcome."
            )
        if existing is not None:
            raise ProposalStoreError(f"Proposal id {proposal.id!r} is already in use.")

        high = _high_water(state, proposals)
        high = _assign_legacy_sequences(proposals, high)
        proposal.sequence = high
        derived_scope = _derive_scope(proposal)
        if derived_scope is None:
            raise ProposalStoreError(
                f"Proposal kind {proposal.kind!r} has no write scope."
            )
        proposal.scope = derived_scope
        if not proposal.resolved:
            proposal.state = "pending"
        elif proposal.state == "pending":
            proposal.state = "rejected"

        if proposal.kind != "insert":
            scope = derived_scope
            for other in proposals.values():
                if _is_terminal(other):
                    continue
                if other.state == "applying":
                    continue
                if (
                    _derive_scope(other) == scope
                    and other.block_id == proposal.block_id
                ):
                    other.state = "superseded"
                    other.resolved = True
                    other.outcome = ProposalOutcome(
                        state="superseded",
                        replacement_proposal_id=proposal.id,
                    )

        proposals[proposal.id] = proposal
        _save_unlocked(slug, proposals)
        return proposal


def resolve_proposal(
    slug: str,
    proposal_id: str,
    state: ProposalTerminalState = "rejected",
) -> bool:
    """Mark ``proposal_id`` with a terminal ``state``; False when it is unknown.

    ``state`` is restricted to ``'rejected'`` or ``'dismissed'``. An already
    terminal proposal is left byte-for-byte unchanged, so repeated resolution is
    idempotent and a prior different terminal decision is never rewritten. An
    invalid requested state raises ``ValueError`` before any store is touched.
    """
    if state not in ("rejected", "dismissed"):
        raise ValueError(
            f"Proposal terminal state must be 'rejected' or 'dismissed', got {state!r}."
        )
    with document_lock(slug):
        proposals = _load_proposals_unlocked(slug)
        proposal = proposals.get(proposal_id)
        if proposal is None:
            return False
        if _is_terminal(proposal):
            return True
        proposal.state = state
        proposal.resolved = True
        proposal.outcome = ProposalOutcome(state=state)
        _save_unlocked(slug, proposals)
        return True


def record_accepted_insert(
    slug: str, sequence: int, block_id: str, anchor_id: str | None
) -> None:
    """Append an accepted insert to the durable ledger."""
    with document_lock(slug):
        state = _load_state_unlocked(slug)
        state["accepted_inserts"].append(
            {"sequence": sequence, "block_id": block_id, "anchor_id": anchor_id}
        )
        state["next_sequence"] = max(int(state["next_sequence"]), sequence + 1)
        _save_state_unlocked(slug, state)


def record_recovery(
    slug: str, proposal_id: str, ops: list[dict[str, Any]], version: int
) -> None:
    """Persist the exact committed operations for same-process recovery."""
    with document_lock(slug):
        state = _load_state_unlocked(slug)
        state["recovery"] = [
            entry for entry in state["recovery"] if entry["proposal_id"] != proposal_id
        ]
        state["recovery"].append(
            {
                "proposal_id": proposal_id,
                "ops": ops,
                "version": version,
                "process": _PROCESS_TOKEN,
            }
        )
        _save_state_unlocked(slug, state)


def clear_recovery(slug: str, proposal_id: str) -> None:
    """Drop the recovery record for ``proposal_id`` if present."""
    with document_lock(slug):
        state = _load_state_unlocked(slug)
        state["recovery"] = [
            entry for entry in state["recovery"] if entry["proposal_id"] != proposal_id
        ]
        _save_state_unlocked(slug, state)


def forget_proposals(slug: str) -> None:
    """Remove both proposal files for ``slug``, ignoring only absent files."""
    with document_lock(slug):
        _remove_file(proposals_path(slug), "proposal file")
        _remove_file(proposal_state_path(slug), "proposal state file")


_CONFLICT_PRECEDENCE: tuple[ProposalConflictReason, ...] = (
    "target_missing",
    "anchor_missing",
    "target_changed",
    "dependency_changed",
    "proposal_invalid",
    "version_stale",
)


def _plain_text(block_type: str | None, data: Mapping[str, Any] | None) -> str:
    from wichy.tools.notes.agent_tools import plain_text_of

    if not block_type or data is None:
        return ""
    try:
        return plain_text_of(block_type, data)
    except (KeyError, TypeError, ValueError, AttributeError):
        return ""


def _snapshot(block: Block, position: int) -> BlockSnapshot:
    data = copy.deepcopy(dict(block.data))
    return BlockSnapshot(
        block_id=block.id,
        type=block.type,
        data=data,
        plain_text=_plain_text(block.type, data),
        position=position,
    )


def _position_of(document: BlockDocument, block_id: str | None) -> int | None:
    if not block_id:
        return None
    index = document.block_index(block_id)
    return index if index >= 0 else None


def _target_position(proposal: Proposal, document: BlockDocument) -> int | None:
    """Live target index, anchor index for inserts, or None when missing."""
    kind = proposal.kind
    if proposal.payload.get("answer") is True:
        kind = "answer"

    if kind == "insert":
        if proposal.anchor_id:
            return _position_of(document, proposal.anchor_id)
        return len(document.blocks)

    if kind in ("write", "change_type", "delete", "move", "answer"):
        return _position_of(document, proposal.block_id)

    return _position_of(document, proposal.block_id or proposal.anchor_id)


def _neighbor_positions(
    proposal: Proposal, document: BlockDocument, position: int | None
) -> tuple[int | None, int | None]:
    """Live neighboring block indices for this proposal."""
    if position is None:
        return None, None
    kind = proposal.kind
    if proposal.payload.get("answer") is True:
        kind = "answer"
    if kind == "insert":
        if proposal.anchor_id:
            return position, position + 1
        return position - 1, None
    return position - 1, position + 1


def _snapshot_at(document: BlockDocument, index: int | None) -> dict[str, Any] | None:
    if index is None or not 0 <= index < len(document.blocks):
        return None
    return _snapshot(document.blocks[index], index).model_dump()


def _current_snapshot(
    document: BlockDocument, block_id: str | None
) -> dict[str, Any] | None:
    position = _position_of(document, block_id)
    if position is None:
        return None
    return _snapshot(document.blocks[position], position).model_dump()


def _answer_target(proposal: Proposal) -> bool:
    return proposal.kind == "write" and proposal.payload.get("answer") is True


def _dependency_stale(proposal: Proposal, target: Block | None) -> bool:
    kind = proposal.kind

    if kind == "insert":
        if not proposal.block_id_hint:
            return True
        if proposal.payload.get("type") in (None, ""):
            return True
        if proposal.anchor_id is not None and proposal.anchor_fingerprint is None:
            return True
        if proposal.anchor_id is None and proposal.review is None:
            return True
        return False

    if kind in ("write", "change_type", "delete"):
        if proposal.fingerprint is None:
            return True
        if target is not None and proposal.target_type is None:
            return True
        if kind != "delete" and proposal.review is None:
            return True
        if _answer_target(proposal):
            if not isinstance(proposal.payload.get("answer"), bool):
                return True
            if proposal.scope not in (None, "answer"):
                return True
        return False

    if kind == "move":
        if proposal.fingerprint is None:
            return True
        if proposal.anchor_id is not None and proposal.anchor_fingerprint is None:
            return True
        if proposal.review is None:
            return True
        return False

    return proposal.review is None


def _proposal_invalid(proposal: Proposal) -> bool:
    if proposal.kind not in _SCOPE_BY_KIND:
        return True

    derived_scope = _derive_scope(proposal)
    if derived_scope is None:
        return True
    if proposal.scope is not None and proposal.scope != derived_scope:
        return True

    hint = proposal.block_id_hint
    if hint is not None and (not isinstance(hint, str) or not hint.strip()):
        return True

    if proposal.kind in ("write", "change_type", "delete", "move"):
        if not proposal.block_id:
            return True

    payload = proposal.payload
    if proposal.kind == "write":
        if "answer" in payload:
            return payload.get("answer") is not True
        return "text" not in payload
    if proposal.kind == "change_type":
        return payload.get("type") in (None, "")
    if proposal.kind == "insert":
        if payload.get("type") in (None, ""):
            return True
        return "text" not in payload
    return False


def _conflict_reason(
    proposal: Proposal, document: BlockDocument, target: Block | None
) -> ProposalConflictReason | None:
    kind = proposal.kind
    checks: dict[ProposalConflictReason, bool] = {}

    if kind == "insert":
        checks["target_missing"] = False
        checks["anchor_missing"] = (
            proposal.anchor_id is not None
            and not document.has_block(proposal.anchor_id)
        )
        checks["target_changed"] = False
    else:
        checks["target_missing"] = not proposal.block_id or not document.has_block(
            proposal.block_id
        )
        checks["anchor_missing"] = (
            kind == "move"
            and proposal.anchor_id is not None
            and not document.has_block(proposal.anchor_id)
        )
        changed = False
        if target is not None:
            if proposal.fingerprint is not None:
                changed = proposal.fingerprint != fingerprint_block(target)
            else:
                changed = (
                    proposal.target_type is not None
                    and proposal.target_type != target.type
                )
            if not changed and _answer_target(proposal) and target.type != "question":
                changed = True
        checks["target_changed"] = changed

    anchor_changed = False
    if kind in ("insert", "move") and proposal.anchor_id is not None:
        anchor = document.get_block(proposal.anchor_id)
        if anchor is not None and proposal.anchor_fingerprint is not None:
            anchor_changed = proposal.anchor_fingerprint != fingerprint_block(anchor)
    checks["dependency_changed"] = anchor_changed

    checks["proposal_invalid"] = _proposal_invalid(proposal)
    checks["version_stale"] = _dependency_stale(proposal, target)

    for reason in _CONFLICT_PRECEDENCE:
        if checks.get(reason):
            return reason
    return None


def proposal_conflict_reason(
    proposal: Proposal, document: BlockDocument
) -> ProposalConflictReason | None:
    """Public conflict reason, including an occupied insert hint with wrong content."""
    target = document.get_block(proposal.block_id) if proposal.block_id else None
    reason = _conflict_reason(proposal, document, target)
    if reason is None and proposal.kind == "insert" and proposal.block_id_hint:
        existing = document.get_block(proposal.block_id_hint)
        if existing is not None:
            after = proposal.review.after if proposal.review else None
            if after is None or not _same_content(existing, after.model_dump()):
                return "proposal_invalid"
    return reason


def _sort_key(
    proposal: Proposal,
    document: BlockDocument,
    reason: ProposalConflictReason | None,
) -> tuple[int, int, int, int, str, str]:
    """Order pending items by position and sequence, then conflicts by sequence."""
    sequence = proposal.sequence
    sequence_group = 0 if sequence is not None else 1
    sequence_value = sequence if sequence is not None else 0
    if reason is not None:
        return (1, 0, sequence_group, sequence_value, proposal.created, proposal.id)
    position = _target_position(proposal, document)
    return (
        0,
        -1 if position is None else position,
        sequence_group,
        sequence_value,
        proposal.created,
        proposal.id,
    )


def _review_payload(
    proposal: Proposal,
    document: BlockDocument,
    reason: ProposalConflictReason | None,
) -> dict[str, Any]:
    payload = proposal.model_dump()
    position = _target_position(proposal, document)
    payload["position"] = position
    payload["state"] = "conflicted" if reason is not None else "pending"
    payload["conflicted"] = reason is not None
    review: dict[str, Any] = {}
    stored = proposal.review
    if stored is not None:
        for field in ("before", "after", "target", "anchor", "previous", "next"):
            value = getattr(stored, field)
            review[field] = value.model_dump() if value is not None else None
    else:
        for field in ("before", "after", "target", "anchor", "previous", "next"):
            review[field] = None
    previous_index, next_index = _neighbor_positions(proposal, document, position)
    review["current"] = {
        "target": _current_snapshot(document, proposal.block_id),
        "anchor": _current_snapshot(document, proposal.anchor_id),
        "previous": _snapshot_at(document, previous_index),
        "next": _snapshot_at(document, next_index),
        "position": position,
    }
    if reason is not None:
        review["conflict"] = {"reason": reason}
        payload["conflict"] = {"reason": reason}
    payload["reason"] = reason
    payload["review"] = review
    return payload


def list_review_payloads(
    proposals: Mapping[str, Proposal], document: BlockDocument
) -> list[dict[str, Any]]:
    """Pending proposals as additive review payloads, ordered for display."""
    pending = [
        proposal
        for proposal in proposals.values()
        if proposal.state == "pending" and not _is_terminal(proposal)
    ]
    ordered = []
    for proposal in pending:
        reason = proposal_conflict_reason(proposal, document)
        ordered.append((_sort_key(proposal, document, reason), proposal, reason))
    ordered.sort(key=lambda entry: entry[0])
    return [
        _review_payload(proposal, document, reason) for _, proposal, reason in ordered
    ]


#: Process identity stamped on recovery records so a restart never replays them.
_PROCESS_TOKEN = __import__("secrets").token_hex(8)


def next_sequence(slug: str) -> int:
    """Reserve and return the next monotonic proposal sequence for ``slug``."""
    with document_lock(slug):
        state = _load_state_unlocked(slug)
        proposals = _load_proposals_unlocked(slug)
        high = _high_water(state, proposals)
        state["next_sequence"] = high + 1
        _save_state_unlocked(slug, state)
        return high


def _same_content(block: Block, snapshot: dict[str, Any] | None) -> bool:
    if snapshot is None:
        return False
    return block.type == snapshot.get("type") and dict(block.data) == dict(
        snapshot.get("data") or {}
    )


def _insert_applied(proposal: Proposal, document: BlockDocument) -> bool:
    hint = proposal.block_id_hint
    if not hint:
        return False
    block = document.get_block(hint)
    if block is None:
        return False
    after = proposal.review.after if proposal.review else None
    return _same_content(block, after.model_dump() if after is not None else None)


def _mutation_applied(proposal: Proposal, document: BlockDocument) -> bool:
    """Whether the document exactly reflects this proposal's committed change."""
    kind = proposal.kind
    review = proposal.review
    if kind == "insert":
        return _insert_applied(proposal, document)
    target = document.get_block(proposal.block_id) if proposal.block_id else None
    if kind == "delete":
        return target is None
    if target is None or review is None or review.after is None:
        return False
    if kind in ("write", "change_type"):
        return _same_content(target, review.after.model_dump())
    if kind == "move":
        index = document.block_index(target.id)
        if index < 0 or not _same_content(target, review.after.model_dump()):
            return False
        position = review.after.position
        previous = review.previous.block_id if review.previous else None
        following = review.next.block_id if review.next else None
        actual_previous = document.blocks[index - 1].id if index > 0 else None
        actual_following = (
            document.blocks[index + 1].id if index + 1 < len(document.blocks) else None
        )
        if previous is not None or following is not None:
            return actual_previous == previous and actual_following == following
        return position is not None and index == position
    return False


def _mutation_dependable(proposal: Proposal, document: BlockDocument) -> bool:
    """Whether the proposal could still be applied without a dependency conflict."""
    return (
        _conflict_reason(
            proposal,
            document,
            document.get_block(proposal.block_id) if proposal.block_id else None,
        )
        is None
    )


def insert_position(
    document: BlockDocument, anchor_id: str | None, sequence: int
) -> int | None:
    """Where an accepted insert with ``sequence`` belongs, or None if its anchor is gone."""
    if anchor_id is not None and not document.has_block(anchor_id):
        return None
    siblings = [
        (block.meta.insert_sequence, index)
        for index, block in enumerate(document.blocks)
        if block.meta.insert_sequence is not None
        and block.meta.insert_anchor_id == anchor_id
    ]
    higher = [entry for entry in siblings if entry[0] > sequence]
    lower = [entry for entry in siblings if entry[0] < sequence]
    lower_after = None
    if lower:
        nearest = max(sequence_value for sequence_value, _ in lower)
        lower_after = max(index for value, index in lower if value == nearest) + 1
    if higher:
        nearest = min(sequence_value for sequence_value, _ in higher)
        higher_index = min(index for value, index in higher if value == nearest)
        # A user move can leave the nearest lower sibling after the higher one;
        # the lower sibling still wins, so never insert before it.
        if lower_after is not None:
            return max(higher_index, lower_after)
        return higher_index
    if lower_after is not None:
        return lower_after
    if anchor_id is not None:
        return document.block_index(anchor_id) + 1
    return len(document.blocks)


def _terminalize(
    proposal: Proposal,
    *,
    state: str,
    applied_version: int | None,
    applied_block_id: str | None,
) -> None:
    proposal.state = cast(ProposalTerminalState, state)
    proposal.resolved = True
    proposal.outcome = ProposalOutcome(
        state=cast(ProposalTerminalState, state),
        applied_version=applied_version,
        applied_block_id=applied_block_id,
    )


def _reconcile_unlocked(slug: str, document: BlockDocument) -> bool:
    """Resolve every ``applying`` proposal against ``document``; True if any changed."""
    proposals = _load_proposals_unlocked(slug)
    applying = [p for p in proposals.values() if p.state == "applying"]
    if not applying:
        return False
    state = _load_state_unlocked(slug)
    recovery = {entry["proposal_id"]: entry for entry in state["recovery"]}
    from wichy.tools.notes.state import peek_agent_changes, queue_agent_change

    changed = False
    for proposal in applying:
        record = recovery.get(proposal.id)
        if _mutation_applied(proposal, document):
            version = record["version"] if record else document.meta.version
            if proposal.kind == "insert":
                block_id: str | None = proposal.block_id_hint
            else:
                block_id = proposal.block_id
            _terminalize(
                proposal,
                state="accepted",
                applied_version=version,
                applied_block_id=block_id,
            )
            if proposal.kind == "insert" and proposal.sequence is not None:
                if proposal.block_id_hint and not any(
                    entry["block_id"] == proposal.block_id_hint
                    for entry in state["accepted_inserts"]
                ):
                    state["accepted_inserts"].append(
                        {
                            "sequence": proposal.sequence,
                            "block_id": proposal.block_id_hint,
                            "anchor_id": proposal.anchor_id,
                        }
                    )
            entry = recovery.get(proposal.id)
            if entry is not None:
                pending_ids = {
                    str(op.get("block_id") or "") for op in peek_agent_changes(slug)
                }
                if entry.get("process") == _PROCESS_TOKEN:
                    for op in entry["ops"]:
                        if str(op.get("block_id") or "") not in pending_ids:
                            queue_agent_change(
                                slug,
                                {**op, "author": "agent", "version": entry["version"]},
                            )
                state["recovery"] = [
                    other
                    for other in state["recovery"]
                    if other["proposal_id"] != proposal.id
                ]
        else:
            # Unapplied: valid work returns to pending; anything else becomes a
            # pending derived conflict. Never reapply content blindly.
            proposal.state = "pending"
            proposal.resolved = False
            proposal.outcome = None
            state["recovery"] = [
                other
                for other in state["recovery"]
                if other["proposal_id"] != proposal.id
            ]
        changed = True
    _save_with_state_unlocked(slug, proposals, state)
    return changed


def reconcile_applying(slug: str, document: BlockDocument | None = None) -> None:
    """Reconcile ``applying`` records and any leftover same-process recovery."""
    with document_lock(slug):
        if document is None:
            from wichy.tools.notes.blocks import load_document

            document = load_document(slug)
        _reconcile_unlocked(slug, document)
        state = _load_state_unlocked(slug)
        if not state["recovery"]:
            return
        from wichy.tools.notes.state import peek_agent_changes, queue_agent_change

        for entry in state["recovery"]:
            if entry["version"] > document.meta.version:
                continue
            if entry.get("process") != _PROCESS_TOKEN:
                continue
            pending_ids = {
                str(op.get("block_id") or "") for op in peek_agent_changes(slug)
            }
            for op in entry["ops"]:
                if str(op.get("block_id") or "") not in pending_ids:
                    queue_agent_change(
                        slug,
                        {**op, "author": "agent", "version": entry["version"]},
                    )
        state["recovery"] = [
            entry
            for entry in state["recovery"]
            if entry["version"] > document.meta.version
        ]
        _save_state_unlocked(slug, state)


def accepted_outcome_payload(proposal: Proposal) -> dict[str, Any]:
    """The additive ``outcome`` object for an already-accepted proposal."""
    if proposal.outcome is None:
        return {"state": "accepted"}
    return proposal.outcome.model_dump()


def already_applied(
    slug: str, proposal: Proposal, document: BlockDocument
) -> tuple[bool, int | None, str | None]:
    """Whether ``proposal`` is already applied: ``(applied, version, block_id)``."""
    if proposal.kind == "insert":
        hint = proposal.block_id_hint
        if not hint or not document.has_block(hint):
            return False, None, None
        block = document.get_block(hint)
        after = proposal.review.after if proposal.review else None
        if (
            after is None
            or block is None
            or not _same_content(block, after.model_dump())
        ):
            return False, None, None
        return True, None, hint
    return False, None, None


def record_accepted_outcome(
    slug: str,
    proposal_id: str,
    *,
    applied_version: int | None,
    applied_block_id: str | None,
    ops: list[dict[str, Any]] | None = None,
    register_insert: bool = False,
) -> Proposal | None:
    """Persist an accepted terminal outcome, optional ledger row and recovery ops.

    All state is written together under the document lock so the outcome, the
    insert ledger and the same-process recovery record cannot disagree.
    """
    with document_lock(slug):
        proposals = _load_proposals_unlocked(slug)
        proposal = proposals.get(proposal_id)
        if proposal is None:
            return None
        state = _load_state_unlocked(slug)
        if not _is_terminal(proposal):
            _terminalize(
                proposal,
                state="accepted",
                applied_version=applied_version,
                applied_block_id=applied_block_id,
            )
        if (
            register_insert
            and proposal.kind == "insert"
            and proposal.sequence is not None
            and proposal.block_id_hint
        ):
            if not any(
                entry["block_id"] == proposal.block_id_hint
                for entry in state["accepted_inserts"]
            ):
                state["accepted_inserts"].append(
                    {
                        "sequence": proposal.sequence,
                        "block_id": proposal.block_id_hint,
                        "anchor_id": proposal.anchor_id,
                    }
                )
        if ops is not None and applied_version is not None:
            state["recovery"] = [
                entry
                for entry in state["recovery"]
                if entry["proposal_id"] != proposal_id
            ]
            state["recovery"].append(
                {
                    "proposal_id": proposal_id,
                    "ops": ops,
                    "version": applied_version,
                    "process": _PROCESS_TOKEN,
                }
            )
        _save_with_state_unlocked(slug, proposals, state)
        return proposal
