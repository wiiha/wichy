"""HTTP API for block notes, revisions, and change notification.

Routes live on the notes blueprint, so every path here is served under
``/tools/notes``.

Two rules apply to almost every route and are enforced in one place each rather
than per handler:

- **A slug is validated before use.** The path segment comes straight from a URL,
  and nothing before this point rejects a dot, a slash or whitespace. An invalid
  slug is a 400, not a 404, because it names no document and never could.
- **A ``markdown``-format document refuses block-level writes with a 409.** A
  block write against a legacy ``.md`` would materialise a ``.json`` beside it and
  give one slug two live documents. The same message is used everywhere so the
  browser and the agent tools cannot disagree about what happened.

Change notification is the other half: the browser posts the ops a user made, the
server injects a summary into the agent's context, and the agent's own edits are
queued back for the browser to poll. Agent-authored ops are never injected back
into the agent's own context, or a turn would be reacting to itself.
"""

from __future__ import annotations

import copy
import difflib
from typing import Any, Callable, Iterable, Mapping

from flask import Blueprint, Response, jsonify, request

from wichy.tools.notes import (
    MarkerWriteError,
    get_scratchpad_state,
    set_scratchpad_state,
)
from wichy.tools.notes.blocks import (
    FORMAT_EDITORJS,
    FORMAT_MARKDOWN,
    MARKDOWN_WRITE_REFUSED,
    BlockNotFoundError,
    DocumentDeletionError,
    DocumentExistsError,
    DocumentNotFoundError,
    InvalidDocumentError,
    InvalidSlugError,
    MarkdownDocumentError,
    StaleVersionError,
    block_snapshot_of,
    create_document,
    delete_block,
    delete_document_files,
    document_lock,
    generate_slug,
    insert_block,
    insert_block_at,
    list_documents,
    load_document,
    locked_document,
    current_version,
    make_unique_slug,
    merged_blocks,
    move_block,
    read_blocks,
    rename_document_files,
    replace_block,
    resolve_format,
    slug_exists,
    update_document_metadata,
)
from wichy.tools.notes.proposals import (
    ProposalStoreError,
    accepted_outcome_payload,
    insert_position,
    list_review_payloads,
    load_proposal_state,
    load_proposals,
    proposal_conflict_reason,
    record_accepted_outcome,
    record_recovery,
    reconcile_applying,
    resolve_proposal,
    save_proposals,
)
from wichy.tools.notes.markdown import (
    block_text,
    count_blocks,
    export_legacy,
    export_markdown,
    lossy_features,
    markdown_to_blocks,
)
from wichy.tools.notes.models import (
    Author,
    BlockDataError,
    BlockDocument,
    ProposalTerminalState,
    is_valid_slug,
    now_iso,
)
from wichy.tools.notes.state import (
    buffer_notification,
    clear_agent_changes,
    collapse_by_block,
    count_distinct_blocks,
    describe_pending,
    discard_stale_changes,
    forget_injected,
    forget_pending_notification,
    get_doc_version,
    note_injected,
    peek_pending_notification,
    pending_notification_version,
    set_doc_version,
    set_notify_flush,
    set_notify_settle_seconds,
    was_injected,
)
from wichy.tools.notes.revisions import (
    CorruptRevisionLogError,
    HistoryAnchorError,
    IncompleteHistoryError,
    replay,
    RevisionNotFoundError,
    append_entry,
    browse_entries_with_filters,
    get_revision,
    replay_matches_document,
    restore_document,
    revert_document,
)

#: Message for a slug that names no document at all.
NOT_FOUND = "Note not found"

#: How many distinct blocks may have queued agent ops for one document before
#: the browser is told to re-fetch rather than apply more piecemeal. Counted by
#: DISTINCT BLOCK, not by op: several ops on one block collapse to the latest, so
#: an op count would flag a document the browser can still handle.
MAX_CONFLICT_BLOCKS = 20

#: Brackets around the injected change message, so the agent can tell where a
#: notification starts and ends when several arrive in one context.
#:
#: Names no document: the only document ever delivered is the pinned scratchpad
#: (the agent's tools resolve their target from the pin and take no slug), so a
#: title here would name something the agent has no other word for. It is the
#: scratchpad, always.
CHANGE_MESSAGE_OPEN = "[Note changes]"
CHANGE_MESSAGE_CLOSE = "[End note changes]"

#: Verb per op kind, for the injected summary.
_OP_VERBS = {
    "add": "Added",
    "update": "Updated",
    "remove": "Deleted",
    "move": "Moved",
}

#: How many lines of one block's diff are shown before it is truncated.
#:
#: A change summary exists so the agent need not re-read the document. Pasting a
#: whole large code block back into the context defeats that -- the summary would
#: cost as much as the read it was meant to save -- so a long body is cut and
#: marked, and the agent reads the document when it genuinely needs all of it.
_MAX_DIFF_LINES = 30

#: Indent for a block's content lines, so they cannot be mistaken for the "- "
#: bullets that introduce each change. Without it a removed line ("- gone") and a
#: removal summary ("- Deleted paragraph block") look like the same level.
_BODY_INDENT = "  "


def _truncate_lines(lines: list[str]) -> list[str]:
    """Cut *lines* to the per-block cap, marking what was dropped."""
    if len(lines) <= _MAX_DIFF_LINES:
        return lines
    dropped = len(lines) - _MAX_DIFF_LINES
    return lines[:_MAX_DIFF_LINES] + [f"... ({dropped} more lines)"]


def _block_label(block_type: Any) -> str:
    """The noun for a block in a summary line: "paragraph block" or "block"."""
    # With no type, "Changed block" reads better than "Changed block block".
    return f"{block_type} block" if block_type else "block"


def _render_block_diff(op: Mapping[str, Any]) -> list[str]:
    """The before/after lines for one op, or [] when there is nothing to show.

    An ``update`` shows a line-level diff of the block's rendered text, so the
    agent sees what the text BECAME rather than being told which id changed --
    the same reasoning as the ``replace_text`` tool returning its diff. An ``add``
    shows the new text, a ``remove`` the deleted text.

    The comparison is on RENDERED text, not on the raw data dict: the agent reads
    the note as text, and a diff of JSON would be noise it has to decode before it
    can tell what changed.

    Args:
        op: One operation, possibly carrying ``before`` and ``data``.

    Returns:
        Lines ready to be appended under the op's summary line.
    """
    kind = str(op.get("op"))
    block_type = str(op.get("block_type") or "")
    after_data = op.get("data")
    before = op.get("before")
    before_type = block_type
    before_data = None
    if isinstance(before, Mapping):
        before_type = str(before.get("type") or block_type)
        before_data = before.get("data")

    if kind == "move":
        # Position is the whole of a move; the content did not change.
        index = op.get("index")
        return [f"to position {index}"] if isinstance(index, int) else []

    if kind == "add":
        if after_data is None:
            return []
        return [
            f"+ {line}" if line else "+"
            for line in str(block_text(block_type, after_data)).splitlines()
        ]

    if kind == "remove":
        if before_data is None:
            return []
        return [
            f"- {line}" if line else "-"
            for line in str(block_text(before_type, before_data)).splitlines()
        ]

    # update, or an unrecognised kind: a diff when both sides are known,
    # otherwise whatever content was supplied.
    if before_data is not None and after_data is not None:
        before_text = str(block_text(before_type, before_data))
        after_text = str(block_text(block_type, after_data))
        if before_text == after_text and before_type == block_type:
            # Reachable when only the block's stored metadata moved. Saying
            # "Updated" above an empty diff would be misleading, so the kind is
            # reported and the body is left out.
            return []
        diff = list(
            difflib.unified_diff(
                before_text.splitlines(),
                after_text.splitlines(),
                lineterm="",
                n=2,
            )
        )
        # Drop the two file headers: the op's own line already names the block,
        # so "--- " and "+++ " repeat it and add nothing. Slicing rather than
        # filtering on the prefix, because a content line may itself begin with
        # "--- " (a delimiter, a horizontal rule) and must not be dropped.
        body = diff[2:] if len(diff) >= 2 else []
        return [line if line else " " for line in body]

    if after_data is not None:
        return [
            f"+ {line}" if line else "+"
            for line in str(block_text(block_type, after_data)).splitlines()
        ]
    return []


def change_message(ops: Iterable[Mapping[str, Any]]) -> str:
    """The message injected into the agent's context when a document changes.

    Speaks of "the scratchpad" and names no document. Only the pinned scratchpad
    is ever delivered -- the agent's tools resolve their target from the pin and
    take no slug -- so a title would name something the agent has no other word
    for, and the note's name is not a concept it can act on.

    Each op is followed by the CONTENT it produced -- a diff for an update, the
    new text for an addition, the deleted text for a removal -- so the agent
    learns what the text now says without re-reading it. "Updated block (id:
    blk-3)" told it that something moved, which is exactly the fact it cannot act
    on.

    Args:
        ops: The user's operations, one entry per changed block.

    Returns:
        The message, with one summary line per operation and its content beneath.
    """
    lines = [CHANGE_MESSAGE_OPEN]
    for op in ops:
        verb = _OP_VERBS.get(str(op.get("op")), "Changed")
        block_id = op.get("block_id") or "?"
        header = f"- {verb} {_block_label(op.get('block_type'))} (id: {block_id})"
        body = _truncate_lines(_render_block_diff(op))
        if body:
            # The colon marks a summary line that has content beneath it, so the
            # agent can tell a described change from one with no text to show.
            header += ":"
            lines.append(header)
            lines.extend(_BODY_INDENT + line if line else "" for line in body)
        else:
            lines.append(header)
    lines.append(CHANGE_MESSAGE_CLOSE)
    return "\n".join(lines)


def _error(message: str, status: int):
    """A JSON error response.

    Errors carry a message rather than a bare code, because the browser shows it
    and the agent reads it: "invalid slug" without saying what a valid slug looks
    like leaves both guessing.
    """
    return jsonify({"error": message}), status


def _json_body() -> dict | None:
    """The request body as a dict, or None if it is not a JSON object.

    A JSON body may be an array, a string or a bare number; ``request.get_json``
    returns whatever was sent. Every caller then indexes it as an object, so a
    non-object body would raise ``AttributeError`` and escape as an HTML 500 --
    which the browser cannot parse and which hides the real problem, that the
    request was malformed. This returns None instead, so the route can answer 400.
    """
    body = request.get_json(silent=True)
    if body is None:
        return {}
    return body if isinstance(body, dict) else None


def _validate_slug(slug: str):
    """Return None if ``slug`` is usable, else a 400 response."""
    if not is_valid_slug(slug):
        return _error(
            f"Invalid slug '{slug}'. Slugs may contain only lowercase letters, "
            "digits and hyphens, and must start and end with a letter or digit.",
            400,
        )
    return None


def _expected_version(data: dict) -> tuple[int | None, str | None]:
    """The request's ``version``, or an error message for the caller to return.

    Booleans are rejected explicitly. ``bool`` is a subclass of ``int``, so a
    payload of ``{"version": true}`` passes a bare ``isinstance(x, int)`` check
    and then compares equal to version 1 -- satisfying the optimistic-concurrency
    check on a document that happens to be at version 1, or reporting a stale
    version for the wrong reason. The same guard is applied to ``since_id`` and
    ``up_to_version`` elsewhere for the same reason.

    Returns:
        ``(version, error)``. Exactly one is meaningful: a version, or a message.
    """
    expected = data.get("version")
    if expected is None:
        return None, "A version is required."
    if isinstance(expected, bool) or not isinstance(expected, int):
        return None, "version must be an integer."
    return expected, None


def _build_document(
    slug: str,
    title: str,
    raw_blocks: Iterable[Mapping[str, Any]],
) -> BlockDocument:
    """Create a block document that KEEPS the given slug.

    ``create_document`` allocates a free slug, which is right for a new note and
    wrong for a conversion: the ``.md`` being converted already occupies the slug,
    so the allocator would move the document to ``<slug>-1`` and the converted
    note would become a different document from the one the user asked for.

    The document is therefore built here and written under ``slug`` directly.

    Args:
        slug: The slug the document must have.
        title: Its title.
        raw_blocks: Block mappings.

    Returns:
        The stored document.

    Raises:
        BlockDataError: A block's data does not match its type's schema.
        ValueError: The title is empty.
    """
    from wichy.tools.notes.blocks import (
        notes_dir as _notes_dir,
        make_block,
        save_document,
        set_doc_version,
    )
    from wichy.tools.notes.models import BlockDocument, DocumentMeta
    from wichy.tools.notes.revisions import baseline_entry

    if not title or not title.strip():
        raise ValueError("A document needs a title.")

    stamp = now_iso()
    document = BlockDocument(
        meta=DocumentMeta(
            title=title.strip(),
            slug=slug,
            version=1,
            created=stamp,
            updated=stamp,
            last_author="system",
        )
    )
    for raw in raw_blocks:
        document.blocks.append(
            make_block(
                str(raw.get("type", "")),
                raw.get("data"),
                author="system",
                block_id=raw.get("id"),
                document=document,
            )
        )

    with document_lock(slug):
        # Re-checked under the lock, which is the only check that counts: two
        # concurrent converts would otherwise both pass the caller's test, both
        # write, and both append a revision with id 1.
        if (_notes_dir() / f"{slug}.json").exists():
            raise DocumentExistsError(
                "This note is already a block document; converting it again would "
                "create a second document for the same slug."
            )
        entry = baseline_entry(document)
        # Document first, then the entry: a crash in between leaves a gap in the
        # ids rather than an id the counter will hand out again.
        save_document(document)
        set_doc_version(slug, document.meta.version)
        append_entry(slug, entry)
    return document


def _move_marker(old_slug: str, new_slug: str) -> None:
    """Repoint the scratchpad marker after a rename.

    Without this the marker would name a slug that no longer exists, so the agent
    tools would be aiming at a document that is gone. Both ``primary`` and the
    pinned list are rewritten: the pinned list is presentation state, but leaving
    a stale entry in it would render a marker for a document that is not there.
    """
    state = get_scratchpad_state()
    primary = new_slug if state["primary"] == old_slug else state["primary"]
    pinned = [new_slug if entry == old_slug else entry for entry in state["pinned"]]
    if primary != state["primary"] or pinned != state["pinned"]:
        # Deliberately NOT caught here. A rename that could not repoint the
        # marker has left the pin naming a slug that no longer exists, and the
        # caller must fail the request rather than return a slug whose scratchpad
        # the agent tools can no longer find.
        set_scratchpad_state(primary, pinned)


def _apply_locked(
    slug: str,
    expected_version: int | None,
    author: Author,
    mutate: Callable[[BlockDocument], None],
    **kwargs: Any,
):
    """Run ``mutate`` inside the document lock and report what happened.

    Every mutating route funnels through here so that slug validation, the
    markdown refusal, the version check and the error mapping are identical
    everywhere. A route that forgot one of them would be a hole nothing else
    closes.

    Args:
        slug: The document slug from the URL.
        expected_version: The caller's version, or None to skip the check.
        author: Who is making the change.
        mutate: Called with the open document; may raise BlockNotFoundError.
        **kwargs: Passed through to the lock (summary, extra_ops).

    Returns:
        ``(document, error_response)``; exactly one is None.
    """
    invalid = _validate_slug(slug)
    if invalid is not None:
        return None, invalid

    written: dict[str, BlockDocument] = {}
    try:
        with locked_document(
            slug, expected_version, author=author, **kwargs
        ) as document:
            mutate(document)
            # Captured from INSIDE the lock. Re-reading after the block exits
            # would race: a concurrent writer could bump the version again, so
            # the response would report a version this request did not produce,
            # and a concurrent delete would turn a successful write into a 404.
            written["document"] = document
        return written["document"], None
    except InvalidSlugError as e:
        return None, _error(str(e), 400)
    except DocumentNotFoundError:
        return None, _error(NOT_FOUND, 404)
    except MarkdownDocumentError:
        return None, _error(MARKDOWN_WRITE_REFUSED, 409)
    except StaleVersionError as e:
        return None, _error(str(e), 409)
    except DocumentExistsError as e:
        # A rename onto a live slug, or onto a slug whose in-memory state still
        # belongs to another document. A conflict with existing state, not a
        # malformed request -- and without this clause it would fall through to
        # the ValueError arm below and be reported as a 400.
        return None, _error(str(e), 409)
    except BlockNotFoundError as e:
        return None, _error(str(e), 404)
    except BlockDataError as e:
        return None, _error(str(e), 400)
    except InvalidDocumentError as e:
        # A stored document that cannot be parsed is the server's problem, not
        # the caller's: the request itself may have been perfectly well formed.
        return None, _error(f"Note '{slug}' could not be read: {e}", 500)
    except (ValueError, AttributeError, TypeError) as e:
        # A malformed body reaches deep enough to raise one of these: a non-list
        # `blocks`, a non-dict block entry, a string where an object belongs.
        # All are the caller's mistake, so they map to 400 rather than escaping
        # as an HTML 500 the browser cannot read.
        return None, _error(str(e), 400)
    except MarkerWriteError as e:
        # Before the OSError clause, because MarkerWriteError IS an OSError: the
        # generic message would hide that it was the scratchpad marker, not the
        # document, and the two call for different recovery.
        return None, _error(str(e), 500)
    except OSError as e:
        return None, _error(f"Could not write the note: {e}", 500)


def _document_payload(document, fmt: str) -> dict:
    """The wire form of a document: meta, blocks and format."""
    return {
        "meta": document.meta.model_dump(mode="json"),
        "blocks": [block.model_dump(mode="json") for block in document.blocks],
        "format": fmt,
    }


def _deliver_notification(slug: str) -> bool:
    """Inject *slug*'s buffered ops into the agent's context.

    Called from the settle timer's thread, after the edits have stopped, so the
    message describes a finished burst rather than every intermediate keystroke.

    Everything the injection needs is re-read here rather than captured when the
    ops were accepted: the buffered batch may have grown since, and the session
    may have been replaced. Returns False to ask for a retry -- the ops stay
    buffered, because the browser was told they were accepted and has already
    discarded its own copy.

    Only the PINNED note is delivered. The agent's block tools resolve their
    target from the pin and take no slug, so a change to any other note is
    something it can neither act on nor reach: injecting it would spend context
    on a document it cannot open. The pin is re-read here rather than at accept
    time, because the user may pin a different note while a burst is settling.
    A change to an unpinned note is dropped as "nothing to deliver" (True) and
    not retried -- the pin is not expected to change back, and retrying would
    hold the buffer indefinitely.

    Args:
        slug: The document slug.

    Returns:
        True when delivered, dropped as unpinned, or deliberately dropped as a
        duplicate; False when delivery should be retried.
    """
    ops = peek_pending_notification(slug)
    if not ops:
        return True
    version = pending_notification_version(slug)

    from wichy.tools.notes import get_scratchpad_slug

    if get_scratchpad_slug() != slug:
        # Not the pinned document. Reportable to nobody the agent can act for.
        return True

    # A retry of an already-notified version is the same notification: the browser
    # parks ops on a transient failure and re-sends them, and a retry that arrives
    # after a lost response must not append a second copy of the summary. Checked
    # here, immediately before the injection it guards, because this is the moment
    # the two could otherwise both get through. Dropped as a duplicate returns
    # True: there is nothing to retry, the notification has been delivered once.
    if was_injected(slug, version):
        return True

    from wichy.wichy_server.api import get_active_session

    session = get_active_session()
    root_agent = getattr(session, "root_agent", None) if session is not None else None
    if root_agent is None:
        # No agent to deliver to right now. NOT a failure of the ops: the user may
        # simply not have sent anything yet. Returning False keeps them buffered
        # for the retry, which is what stops a notification going missing when the
        # agent is momentarily unreachable.
        return False

    message = change_message(ops)
    try:
        # context.add(), not steer(): steer prints to the console on every call,
        # and this is an automatic notification, not a user command.
        root_agent.context.add("user", message)
    except Exception as e:  # pragma: no cover - depends on context internals
        print(f"[wichy] could not inject a note change notification: {e}")
        return False

    # Recorded only AFTER the injection succeeded. Recording first would let a
    # failed injection suppress its own retry: the client would be told its retry
    # was a duplicate of a notification the agent never received.
    note_injected(slug, version)
    return True


def install_notification_delivery() -> None:
    """Point the notification buffer at the code that can reach the agent.

    Registered from :func:`register_routes`, which runs at app setup in every
    mode. It cannot be done from the state module itself: delivering a
    notification means importing the server API and the agent, and the state
    module is imported by the agent base class, so the dependency has to point
    this way or it becomes a cycle.

    Idempotent, because the server can be created more than once in one process
    (a REPL starts a background Flask app) and each creation re-registers
    blueprints.
    """
    from wichy.config import settings as app_settings

    set_notify_settle_seconds(app_settings.notes_change_settle_seconds)
    set_notify_flush(_deliver_notification)


def register_routes(bp: Blueprint):
    """Register all API routes on the given blueprint.

    Some routes here have no caller in the shipped frontend: the five
    ``/blocks`` routes, ``GET /revisions/<id>``, and ``GET /settings``. The block
    routes exist because the agent tools reach the same operations in-process
    rather than over HTTP, and the settings route because the template injects
    the same values as JSON. They are kept, with tests, as the API's own surface
    rather than deleted as unused code: they are the documented contract for a
    non-browser client, and removing them would make the HTTP API an incomplete
    mirror of what a document supports.
    """
    install_notification_delivery()

    # -------------------------------------------------------------------------
    # Documents
    # -------------------------------------------------------------------------

    @bp.route("/api/notes")
    def list_notes():
        """List every document, one row per slug."""
        try:
            return jsonify({"notes": list_documents()})
        except OSError as e:
            return _error(f"Could not list notes: {e}", 500)

    @bp.route("/api/notes", methods=["POST"])
    def create_note():
        """Create a document.

        A body of markdown is converted to blocks on the way in, so the browser's
        "new note" path does not have to know the conversion rules.
        """
        data = _json_body()
        if data is None:
            return _error("The request body must be a JSON object.", 400)
        title = str(data.get("title") or "").strip()
        if not title:
            return _error("A document needs a title.", 400)

        try:
            raw_blocks = data.get("blocks")
            if raw_blocks is not None and not isinstance(raw_blocks, list):
                return _error("blocks must be a list.", 400)
            if raw_blocks is None:
                # No blocks given: start from the markdown content if there is
                # any, otherwise an empty document.
                raw_blocks = markdown_to_blocks(str(data.get("content") or ""))
            document = create_document(title, raw_blocks, author="user")
        except BlockDataError as e:
            return _error(str(e), 400)
        except (ValueError, AttributeError, TypeError) as e:
            return _error(str(e), 400)
        except OSError as e:
            return _error(f"Could not create the note: {e}", 500)

        return (
            jsonify(
                {
                    "slug": document.meta.slug,
                    "title": document.meta.title,
                    "version": document.meta.version,
                    "created": document.meta.created,
                    "updated": document.meta.updated,
                    "format": FORMAT_EDITORJS,
                }
            ),
            201,
        )

    @bp.route("/api/notes/scratchpad")
    def scratchpad_status():
        """The pinned scratchpad's primary slug and title, plus the pinned list."""
        try:
            state = get_scratchpad_state()
        except OSError as e:
            return _error(f"Could not read the scratchpad marker: {e}", 500)

        primary = state["primary"]
        title = None
        if primary and resolve_format(primary) is not None:
            # An unreadable pinned file must not fail the whole route; only its title is dropped.
            try:
                title = load_document(primary).meta.title
            except (
                InvalidSlugError,
                InvalidDocumentError,
                UnicodeDecodeError,
                OSError,
            ):
                title = None
        return jsonify({"primary": primary, "title": title, "pinned": state["pinned"]})

    @bp.route("/api/notes/<slug>")
    def get_note(slug: str):
        """Read one document. A legacy ``.md`` is served as a markdown document."""
        invalid = _validate_slug(slug)
        if invalid is not None:
            return invalid

        try:
            document, fmt = load_document(slug, with_format=True)
        except InvalidSlugError as e:
            return _error(str(e), 400)
        except DocumentNotFoundError:
            return _error(NOT_FOUND, 404)
        except (InvalidDocumentError, UnicodeDecodeError, OSError) as e:
            return _error(f"Note '{slug}' exists but could not be read: {e}", 500)

        return jsonify(_document_payload(document, fmt))

    @bp.route("/api/notes/<slug>", methods=["PUT"])
    def update_note(slug: str):
        """Replace a block document's whole block list, or rename it.

        A ``markdown`` document is refused: it has no block-level write path, and
        writing one would create a ``.json`` beside the ``.md``.
        """
        invalid = _validate_slug(slug)
        if invalid is not None:
            return invalid

        data = _json_body()

        if data is None:

            return _error("The request body must be a JSON object.", 400)
        expected, version_error = _expected_version(data)
        if version_error is not None:
            return _error(version_error, 400)

        try:
            current, fmt = load_document(slug, with_format=True)
        except InvalidSlugError as e:
            return _error(str(e), 400)
        except DocumentNotFoundError:
            return _error(NOT_FOUND, 404)
        except (InvalidDocumentError, UnicodeDecodeError, OSError) as e:
            return _error(f"Note '{slug}' could not be read: {e}", 500)

        if fmt == FORMAT_MARKDOWN:
            return _error(MARKDOWN_WRITE_REFUSED, 409)

        meta = data.get("meta")
        if meta is not None and not isinstance(meta, dict):
            return _error("meta must be an object.", 400)
        raw_title = (meta or {}).get("title")
        if raw_title is not None and not isinstance(raw_title, str):
            return _error("meta.title must be a string.", 400)
        new_title = (raw_title or "").strip()
        incoming = data.get("blocks")
        if incoming is not None and not isinstance(incoming, list):
            return _error("blocks must be a list.", 400)
        renaming = bool(new_title) and new_title != current.meta.title

        # One locked body: a rejected request moves nothing.
        target_slug = slug
        rename_to: list[str] = []

        def mutate(document):
            nonlocal target_slug
            # Merged FIRST, so invalid incoming blocks raise before anything has
            # been moved.
            merged = (
                merged_blocks(document, incoming, "user")
                if incoming is not None
                else None
            )
            if renaming:
                candidate = make_unique_slug(generate_slug(new_title))
                if candidate != slug:
                    rename_document_files(slug, candidate)
                    _move_marker(slug, candidate)
                target_slug = candidate
                rename_to.append(candidate)
                document.meta.title = new_title
                # The document carries its own slug, so the write lands on the
                # renamed file rather than recreating the old one.
                document.meta.slug = candidate
            if merged is not None:
                document.blocks = merged

        document, error = _apply_locked(slug, expected, "user", mutate)
        if error is not None:
            return error
        return jsonify(
            {
                "slug": target_slug,
                "version": document.meta.version,
                "updated": document.meta.updated,
            }
        )

    @bp.route("/api/notes/<slug>", methods=["DELETE"])
    def delete_note(slug: str):
        """Delete every file for a slug, and clear the marker if it pointed here."""
        invalid = _validate_slug(slug)
        if invalid is not None:
            return invalid

        if not slug_exists(slug):
            return _error(NOT_FOUND, 404)

        try:
            delete_document_files(slug)
        except DocumentDeletionError as e:
            return _error(str(e), 500)
        except InvalidSlugError as e:
            return _error(str(e), 400)
        except OSError as e:
            return _error(f"Could not delete the note: {e}", 500)

        # The slug is reusable; a fresh document must not inherit them.
        clear_agent_changes(slug)
        forget_injected(slug)
        # A buffered notification for a deleted document would be delivered as a
        # change to a slug that no longer names anything, and the slug is
        # reusable -- so it must not carry over to whatever is created next.
        forget_pending_notification(slug)

        # A marker left pointing at a deleted slug would aim the agent tools at a
        # document that no longer exists.
        state = get_scratchpad_state()
        marker_error = None
        if state["primary"] == slug or slug in state["pinned"]:
            primary = None if state["primary"] == slug else state["primary"]
            pinned = [entry for entry in state["pinned"] if entry != slug]
            try:
                set_scratchpad_state(primary, pinned)
            except MarkerWriteError as e:
                # The note IS deleted. The marker could not be repointed, so the
                # sidebar would keep showing a pin for something gone -- worth
                # telling the caller, but not worth reporting the delete as
                # having failed.
                marker_error = str(e)

        if marker_error is not None:
            return jsonify({"success": True, "marker_error": marker_error})
        return jsonify({"success": True})

    # -------------------------------------------------------------------------
    # Conversion and export
    # -------------------------------------------------------------------------

    @bp.route("/api/notes/<slug>/conversion-preview")
    def conversion_preview(slug: str):
        """What a conversion would produce, and what it would lose."""
        invalid = _validate_slug(slug)
        if invalid is not None:
            return invalid

        try:
            document, fmt = load_document(slug, with_format=True)
        except InvalidSlugError as e:
            return _error(str(e), 400)
        except DocumentNotFoundError:
            return _error(NOT_FOUND, 404)
        except (InvalidDocumentError, UnicodeDecodeError, OSError) as e:
            return _error(f"Note '{slug}' could not be read: {e}", 500)

        if fmt == FORMAT_EDITORJS:
            # Already converted: report the document's own state, never the
            # stale backup's, so the UI does not offer conversion.
            return jsonify(
                {"lossy_features": [], "blocks_estimate": len(document.blocks)}
            )

        body = document.blocks[0].data.get("text", "") if document.blocks else ""
        return jsonify(
            {
                "lossy_features": lossy_features(body),
                "blocks_estimate": count_blocks(body),
            }
        )

    @bp.route("/api/notes/<slug>/convert", methods=["POST"])
    def convert_note(slug: str):
        """Convert a legacy markdown note to a block document.

        The ``.md`` is kept as a backup and becomes inert afterwards. Re-running
        this is a 409 rather than a re-conversion, so a slug can never hold two
        live documents.
        """
        invalid = _validate_slug(slug)
        if invalid is not None:
            return invalid

        # Resolved ONCE and kept, so a file appearing between two checks cannot
        # make the route read a block document and treat its first block as
        # markdown. The authoritative re-check happens under the lock below.
        resolved = resolve_format(slug)
        if resolved == FORMAT_EDITORJS:
            return _error(
                "This note is already a block document; converting it again would "
                "create a second document for the same slug.",
                409,
            )
        if resolved is None:
            return _error(NOT_FOUND, 404)

        try:
            legacy = load_document(slug)
        except (
            DocumentNotFoundError,
            InvalidDocumentError,
            UnicodeDecodeError,
            OSError,
        ) as e:
            return _error(f"Note '{slug}' could not be read: {e}", 500)

        body = legacy.blocks[0].data.get("text", "") if legacy.blocks else ""
        blocks = markdown_to_blocks(body)
        title = legacy.meta.title or slug

        # The converted document must KEEP the slug it was asked for, so it is the
        # same document before and after conversion rather than a new one. The
        # create path allocates a unique slug, which here collides with the very
        # ``.md`` being converted, so the document is built directly under the
        # intended slug instead of being created and then renamed.
        try:
            document = _build_document(slug, title, blocks)
        except DocumentExistsError as e:
            return _error(str(e), 409)
        except (BlockDataError, ValueError) as e:
            return _error(str(e), 400)
        except OSError as e:
            return _error(f"Could not convert '{slug}': {e}", 500)

        return jsonify(
            {
                "slug": slug,
                "format": FORMAT_EDITORJS,
                "converted_blocks": len(document.blocks),
            }
        )

    @bp.route("/api/notes/<slug>/export")
    def export_note(slug: str):
        """Export as markdown. Read-only: no revision, no version bump."""
        invalid = _validate_slug(slug)
        if invalid is not None:
            return invalid

        try:
            document, fmt = load_document(slug, with_format=True)
        except InvalidSlugError as e:
            return _error(str(e), 400)
        except DocumentNotFoundError:
            return _error(NOT_FOUND, 404)
        except (InvalidDocumentError, UnicodeDecodeError, OSError) as e:
            return _error(f"Note '{slug}' could not be read: {e}", 500)

        if fmt == FORMAT_MARKDOWN:
            body = document.blocks[0].data.get("text", "") if document.blocks else ""
            text = export_legacy(
                body,
                document.meta.title,
                document.meta.created,
                document.meta.updated,
            )
        else:
            text = export_markdown(document)

        disposition = "attachment" if request.args.get("download") == "1" else "inline"
        return Response(
            text,
            mimetype="text/markdown",
            headers={
                "Content-Disposition": f'{disposition}; filename="{slug}.md"',
            },
        )

    # -------------------------------------------------------------------------
    # Pinning
    # -------------------------------------------------------------------------

    @bp.route("/api/notes/<slug>/pin", methods=["POST"])
    def pin_note(slug: str):
        """Pin a document as the scratchpad, or unpin it.

        Pinning a legacy ``.md`` is allowed: it becomes the scratchpad and the
        agent tools then refuse with the markdown message. Refusing to pin it
        would give the user no way to reach a note they can still read.
        """
        invalid = _validate_slug(slug)
        if invalid is not None:
            return invalid

        if resolve_format(slug) is None:
            return _error(NOT_FOUND, 404)

        data = _json_body()

        if data is None:

            return _error("The request body must be a JSON object.", 400)
        pinned = bool(data.get("pinned", True))
        state = get_scratchpad_state()

        try:
            if pinned:
                entries = list(state["pinned"])
                if slug not in entries:
                    entries.append(slug)
                set_scratchpad_state(slug, entries)
            else:
                primary = None if state["primary"] == slug else state["primary"]
                entries = [entry for entry in state["pinned"] if entry != slug]
                set_scratchpad_state(primary, entries)
        except MarkerWriteError as e:
            # The pin did not take. Saying so is the point: a silently failed
            # write left the sidebar showing a pin the agent tools would not
            # honour, and nothing anywhere said why.
            return _error(str(e), 500)

        fresh = get_scratchpad_state()
        return jsonify({"primary": fresh["primary"], "pinned": fresh["pinned"]})

    # -------------------------------------------------------------------------
    # Blocks
    # -------------------------------------------------------------------------

    @bp.route("/api/notes/<slug>/blocks")
    def get_blocks(slug: str):
        """Read blocks, optionally filtered by type or index range."""
        invalid = _validate_slug(slug)
        if invalid is not None:
            return invalid

        try:
            document, fmt = load_document(slug, with_format=True)
        except InvalidSlugError as e:
            return _error(str(e), 400)
        except DocumentNotFoundError:
            return _error(NOT_FOUND, 404)
        except (InvalidDocumentError, UnicodeDecodeError, OSError) as e:
            return _error(f"Note '{slug}' could not be read: {e}", 500)

        block_type = request.args.get("type")
        start = request.args.get("start", type=int)
        end = request.args.get("end", type=int)

        try:
            selected = read_blocks(
                document, block_type=block_type, start=start, end=end
            )
        except ValueError as e:
            return _error(str(e), 400)

        return jsonify(
            {
                "version": document.meta.version,
                "format": fmt,
                "blocks": [block.model_dump(mode="json") for block in selected],
            }
        )

    @bp.route("/api/notes/<slug>/blocks/<block_id>", methods=["PATCH"])
    def patch_block(slug: str, block_id: str):
        """Replace one block's data, keeping its id."""
        data = _json_body()
        if data is None:
            return _error("The request body must be a JSON object.", 400)
        expected, version_error = _expected_version(data)
        if version_error is not None:
            return _error(version_error, 400)
        block_type = data.get("block_type")
        if not block_type:
            return _error("block_type is required.", 400)
        if "data" not in data:
            return _error("data is required.", 400)

        def mutate(document):
            replace_block(
                document,
                block_id,
                data=data.get("data") or {},
                author="user",
                block_type=block_type,
            )

        document, error = _apply_locked(slug, expected, "user", mutate)
        if error is not None:
            return error
        return jsonify(
            {
                "version": document.meta.version,
                "block": document.get_block(block_id).model_dump(mode="json"),
            }
        )

    @bp.route("/api/notes/<slug>/blocks", methods=["POST"])
    def add_block(slug: str):
        """Insert a new block, after an anchor or at the end."""
        data = _json_body()
        if data is None:
            return _error("The request body must be a JSON object.", 400)
        expected, version_error = _expected_version(data)
        if version_error is not None:
            return _error(version_error, 400)
        block_type = data.get("block_type")
        if not block_type:
            return _error("block_type is required.", 400)

        created: dict = {}

        def mutate(document):
            block = insert_block(
                document,
                block_type=block_type,
                data=data.get("data") or {},
                author="user",
                after_block_id=data.get("after_block_id"),
            )
            created["block"] = block

        document, error = _apply_locked(slug, expected, "user", mutate)
        if error is not None:
            return error
        return (
            jsonify(
                {
                    "version": document.meta.version,
                    "block": document.get_block(created["block"].id).model_dump(
                        mode="json"
                    ),
                }
            ),
            201,
        )

    @bp.route("/api/notes/<slug>/blocks/<block_id>", methods=["DELETE"])
    def remove_block(slug: str, block_id: str):
        """Delete one block."""
        # From the query string, so a bool cannot arrive here: flask's `type=int`
        # rejects anything that is not an integer and yields None. The explicit
        # bool check is kept anyway, so every version-bearing route applies the
        # same rule rather than relying on that being true.
        expected = request.args.get("version", type=int)
        if expected is None or isinstance(expected, bool):
            return _error("A version is required to delete a block.", 400)

        def mutate(document):
            delete_block(document, block_id)

        document, error = _apply_locked(slug, expected, "user", mutate)
        if error is not None:
            return error
        return jsonify({"version": document.meta.version, "deleted": block_id})

    @bp.route("/api/notes/<slug>/blocks/<block_id>/move", methods=["POST"])
    def reorder_block(slug: str, block_id: str):
        """Move one block to a new position."""
        data = _json_body()
        if data is None:
            return _error("The request body must be a JSON object.", 400)
        expected, version_error = _expected_version(data)
        if version_error is not None:
            return _error(version_error, 400)

        def mutate(document):
            move_block(document, block_id, after_block_id=data.get("after_block_id"))

        document, error = _apply_locked(slug, expected, "user", mutate)
        if error is not None:
            return error
        return jsonify({"version": document.meta.version, "block_id": block_id})

    # -------------------------------------------------------------------------
    # Proposals
    # -------------------------------------------------------------------------

    @bp.route("/api/notes/<slug>/proposals-mode")
    def get_proposals_mode(slug: str):
        """Whether agent edits on this note are recorded as proposals."""
        invalid = _validate_slug(slug)
        if invalid is not None:
            return invalid

        try:
            document = load_document(slug)
        except InvalidSlugError as e:
            return _error(str(e), 400)
        except DocumentNotFoundError:
            return _error(NOT_FOUND, 404)
        except (InvalidDocumentError, UnicodeDecodeError, OSError) as e:
            return _error(f"Note '{slug}' could not be read: {e}", 500)

        return jsonify({"enabled": bool(document.meta.proposals_enabled)})

    @bp.route("/api/notes/<slug>/proposals-mode", methods=["POST"])
    def set_proposals_mode(slug: str):
        """Turn proposal review for this note on or off."""
        data = _json_body()
        if data is None:
            return _error("The request body must be a JSON object.", 400)
        if "enabled" not in data or not isinstance(data["enabled"], bool):
            return _error("enabled must be a boolean.", 400)
        enabled = data["enabled"]
        expected = data.get("version")
        if expected is not None and (
            isinstance(expected, bool) or not isinstance(expected, int)
        ):
            return _error("version must be an integer.", 400)

        def mutate(document):
            document.meta.proposals_enabled = enabled

        # Metadata-only: this must not bump the version or append a revision,
        # so it goes through update_document_metadata rather than _apply_locked.
        try:
            document = update_document_metadata(slug, expected, mutate)
        except InvalidSlugError as e:
            return _error(str(e), 400)
        except DocumentNotFoundError:
            return _error(NOT_FOUND, 404)
        except MarkdownDocumentError:
            return _error(MARKDOWN_WRITE_REFUSED, 409)
        except StaleVersionError as e:
            return _error(str(e), 409)
        except (InvalidDocumentError, UnicodeDecodeError, OSError) as e:
            return _error(f"Note '{slug}' could not be read: {e}", 500)

        return jsonify({"enabled": bool(document.meta.proposals_enabled)})

    def _open_proposals(
        slug: str, document: BlockDocument | None = None
    ) -> list[dict[str, Any]]:
        """Pending proposals with review context, in display order."""
        if document is None:
            with document_lock(slug):
                return list_review_payloads(load_proposals(slug), load_document(slug))
        return list_review_payloads(load_proposals(slug), document)

    @bp.route("/api/notes/<slug>/proposals")
    def list_proposals(slug: str):
        """List pending proposals and the version of the document read with them."""
        invalid = _validate_slug(slug)
        if invalid is not None:
            return invalid

        try:
            with document_lock(slug):
                document = load_document(slug)
                reconcile_applying(slug, document)
                load_proposal_state(slug)
                proposals = _open_proposals(slug, document)
                version = document.meta.version
                enabled = bool(document.meta.proposals_enabled)
        except InvalidSlugError as e:
            return _error(str(e), 400)
        except DocumentNotFoundError:
            return _error(NOT_FOUND, 404)
        except ProposalStoreError as e:
            return _error(f"The proposal store could not be read: {e}", 500)
        except (InvalidDocumentError, UnicodeDecodeError, OSError) as e:
            return _error(f"Note '{slug}' could not be read: {e}", 500)

        return jsonify(
            {"proposals": proposals, "version": version, "proposalsEnabled": enabled}
        )

    @bp.route("/api/notes/<slug>/proposals/<proposal_id>/reject", methods=["POST"])
    def reject_proposal(slug: str, proposal_id: str):
        """Record a rejection, or dismiss a conflicted pending proposal.

        The document is never touched: a normal pending proposal becomes
        ``rejected`` and a conflicted pending proposal becomes ``dismissed`` --
        the latter is how a conflicted item is cleared without a separate route.
        Both outcomes are durable, and an already-terminal proposal is never
        rewritten. Terminal items other than rejected/dismissed (accepted or
        superseded) cannot be rejected and answer a structured 409.
        """
        invalid = _validate_slug(slug)
        if invalid is not None:
            return invalid

        if resolve_format(slug) is None:
            return _error(NOT_FOUND, 404)

        # Under the lock: the proposals file is the sole authority, so a bare
        # read-modify-write would lose a proposal an agent stored concurrently.
        try:
            with document_lock(slug):
                document = load_document(slug)
                reconcile_applying(slug, document)
                proposals = load_proposals(slug)
                proposal = proposals.get(proposal_id)
                if proposal is None:
                    return _error("Proposal not found", 404)

                if proposal.state in ("rejected", "dismissed"):
                    # Already decided: return the stored outcome, write nothing.
                    outcome = (
                        proposal.outcome.model_dump()
                        if proposal.outcome is not None
                        else {"state": proposal.state}
                    )
                    return jsonify(
                        {
                            "proposals": list_review_payloads(
                                load_proposals(slug), document
                            ),
                            "version": document.meta.version,
                            "outcome": outcome,
                        }
                    )

                if proposal.resolved or proposal.state != "pending":
                    # Accepted or superseded work must not be silently rewritten.
                    reviewed = copy.deepcopy(proposal)
                    reviewed.state = "pending"
                    reviewed.resolved = False
                    reviewed.outcome = None
                    affected_items = list_review_payloads(
                        {proposal.id: reviewed}, document
                    )
                    affected = (
                        affected_items[0] if affected_items else proposal.model_dump()
                    )
                    return (
                        jsonify(
                            {
                                "error": "The proposal cannot be rejected.",
                                "reason": "proposal_invalid",
                                "proposal": affected,
                                "proposals": list_review_payloads(
                                    load_proposals(slug), document
                                ),
                                "version": document.meta.version,
                            }
                        ),
                        409,
                    )

                reason = proposal_conflict_reason(proposal, document)
                state: ProposalTerminalState = (
                    "dismissed" if reason is not None else "rejected"
                )
                resolve_proposal(slug, proposal_id, state=state)
                terminal = load_proposals(slug)[proposal_id]
                outcome = (
                    terminal.outcome.model_dump()
                    if terminal.outcome is not None
                    else {"state": terminal.state}
                )
                return jsonify(
                    {
                        "proposals": list_review_payloads(
                            load_proposals(slug), document
                        ),
                        "version": document.meta.version,
                        "outcome": outcome,
                    }
                )
        except DocumentNotFoundError:
            return _error(NOT_FOUND, 404)
        except ProposalStoreError as e:
            return _error(f"The proposal store could not be read: {e}", 500)
        except (InvalidDocumentError, UnicodeDecodeError, OSError) as e:
            return _error(f"Note '{slug}' could not be read: {e}", 500)

    @bp.route("/api/notes/<slug>/proposals/<proposal_id>/accept", methods=["POST"])
    def accept_proposal(slug: str, proposal_id: str):
        """Apply one valid proposal and retain its accepted outcome."""
        invalid = _validate_slug(slug)
        if invalid is not None:
            return invalid
        data = _json_body()
        if data is None:
            return _error("The request body must be a JSON object.", 400)
        _expected, version_error = _expected_version(data)
        if version_error is not None:
            return _error(version_error, 400)

        from wichy.tools.notes.agent_tools import convert_data, text_to_data

        def remaining(document: BlockDocument) -> list[dict[str, Any]]:
            return list_review_payloads(load_proposals(slug), document)

        def success(document: BlockDocument, proposal, noop: bool):
            outcome = accepted_outcome_payload(proposal)
            return jsonify(
                {
                    "proposals": remaining(document),
                    "version": document.meta.version,
                    "applied": {
                        "block_id": outcome.get("applied_block_id"),
                        "noop": noop,
                    },
                    "outcome": outcome,
                }
            )

        def conflict(document: BlockDocument, proposal, reason: str):
            reviewed = copy.deepcopy(proposal)
            reviewed.state = "pending"
            reviewed.resolved = False
            reviewed.outcome = None
            affected_items = list_review_payloads({proposal.id: reviewed}, document)
            affected = affected_items[0] if affected_items else proposal.model_dump()
            return (
                jsonify(
                    {
                        "error": "The proposal conflicts with the current document.",
                        "reason": reason,
                        "proposal": affected,
                        "proposals": remaining(document),
                        "version": document.meta.version,
                    }
                ),
                409,
            )

        def mutate(document: BlockDocument, proposal):
            if proposal.kind == "insert":
                after = proposal.review.after if proposal.review else None
                if (
                    after is None
                    or after.type is None
                    or after.data is None
                    or proposal.sequence is None
                ):
                    raise ValueError(
                        "The insert proposal lacks a complete review snapshot."
                    )
                index = insert_position(document, proposal.anchor_id, proposal.sequence)
                if index is None:
                    raise BlockNotFoundError("The insert anchor no longer exists.")
                return insert_block_at(
                    document,
                    block_type=after.type,
                    data=after.data,
                    author="agent",
                    index=index,
                    block_id=proposal.block_id_hint,
                    insert_sequence=proposal.sequence,
                    insert_proposal_id=proposal.id,
                    insert_anchor_id=proposal.anchor_id,
                )
            target = document.get_block(proposal.block_id or "")
            if target is None:
                raise BlockNotFoundError("The proposal target no longer exists.")
            if proposal.kind == "write":
                if "answer" in proposal.payload:
                    data = {**target.data, "answered": True}
                    block_type = "question"
                else:
                    block_type = target.type
                    data = text_to_data(
                        target.type, str(proposal.payload.get("text") or "")
                    )
                return replace_block(
                    document,
                    target.id,
                    data=data,
                    author="agent",
                    block_type=block_type,
                )
            if proposal.kind == "change_type":
                block_type = str(proposal.payload["type"])
                return replace_block(
                    document,
                    target.id,
                    data=convert_data(target.type, target.data, block_type),
                    author="agent",
                    block_type=block_type,
                )
            if proposal.kind == "delete":
                return delete_block(document, target.id)
            if proposal.kind == "move":
                return move_block(
                    document,
                    target.id,
                    after_block_id=proposal.payload.get("after_block_id"),
                )
            raise ValueError(f"Unknown proposal kind '{proposal.kind}'.")

        try:
            with document_lock(slug):
                fmt = resolve_format(slug)
                if fmt is None:
                    raise DocumentNotFoundError(slug)
                if fmt == FORMAT_MARKDOWN:
                    raise MarkdownDocumentError(MARKDOWN_WRITE_REFUSED)
                document = load_document(slug)
                reconcile_applying(slug, document)
                proposals = load_proposals(slug)
                proposal = proposals.get(proposal_id)
                if proposal is None:
                    return _error("Proposal not found", 404)
                if proposal.state == "accepted":
                    return success(document, proposal, True)
                if proposal.resolved or proposal.state != "pending":
                    return conflict(document, proposal, "proposal_invalid")

                reason = proposal_conflict_reason(proposal, document)
                if proposal.kind == "insert" and proposal.block_id_hint:
                    existing = document.get_block(proposal.block_id_hint)
                    after = proposal.review.after if proposal.review else None
                    if existing is not None and (
                        after is None
                        or existing.type != after.type
                        or dict(existing.data) != dict(after.data or {})
                    ):
                        reason = "proposal_invalid"
                if reason is not None:
                    return conflict(document, proposal, reason)

                trial = copy.deepcopy(document)
                changed = mutate(trial, proposal)
                if block_snapshot_of(trial) == block_snapshot_of(document):
                    accepted = record_accepted_outcome(
                        slug,
                        proposal_id,
                        applied_version=None,
                        applied_block_id=changed.id,
                    )
                    return success(document, accepted or proposal, True)

                proposal.state = "applying"
                proposal.resolved = False
                proposal.outcome = None
                save_proposals(slug, proposals)
                applied_block_id = changed.id

                def saved(document: BlockDocument, entry: dict) -> None:
                    record_recovery(
                        slug,
                        proposal_id,
                        list(entry["ops"]),
                        document.meta.version,
                    )

                def committed(document: BlockDocument, entry: dict) -> None:
                    record_accepted_outcome(
                        slug,
                        proposal_id,
                        applied_version=document.meta.version,
                        applied_block_id=applied_block_id,
                        ops=list(entry["ops"]),
                        register_insert=proposal.kind == "insert",
                    )

                with locked_document(
                    slug,
                    expected_version=None,
                    author="agent",
                    on_saved=saved,
                    on_committed=committed,
                ) as locked:
                    changed = mutate(locked, proposal)
                    applied_block_id = changed.id
                    committed_document = locked
                accepted = load_proposals(slug)[proposal_id]
                return success(committed_document, accepted, False)
        except DocumentNotFoundError:
            if resolve_format(slug) is not None:
                return _error(
                    "The note could not be committed; retry after review.", 500
                )
            return _error(NOT_FOUND, 404)
        except MarkdownDocumentError:
            return _error(MARKDOWN_WRITE_REFUSED, 409)
        except ProposalStoreError as e:
            return _error(f"The proposal store could not be written: {e}", 500)
        except (BlockNotFoundError, BlockDataError, ValueError, TypeError) as e:
            return _error(str(e), 409)
        except OSError as e:
            return _error(f"Could not write the note: {e}", 500)

    # -------------------------------------------------------------------------
    # Revisions
    # -------------------------------------------------------------------------

    @bp.route("/api/notes/<slug>/revisions")
    def list_revisions(slug: str):
        """Read a document's revisions, newest first."""
        invalid = _validate_slug(slug)
        if invalid is not None:
            return invalid

        if resolve_format(slug) is None:
            return _error(NOT_FOUND, 404)

        try:
            revisions, warning, total = browse_entries_with_filters(
                slug,
                limit=request.args.get("limit", type=int),
                since_id=request.args.get("since_id", type=int),
                author=request.args.get("author"),
            )
        except InvalidSlugError as e:
            return _error(str(e), 400)
        except (UnicodeDecodeError, OSError) as e:
            # The revision log is a file on disk too: a non-UTF-8 one raises
            # UnicodeDecodeError, which is a ValueError and would otherwise
            # escape as an HTML 500 the browser cannot read.
            return _error(f"Could not read revisions: {e}", 500)

        payload: dict[str, Any] = {
            "revisions": revisions,
            # The total comes from the same tolerant read, before filtering: a
            # torn tail must not turn the count into a refusal either.
            "total": total,
        }
        # A torn live-log tail does not hide the rest: the readable history is
        # served WITH its warning, because a browse that blanks on the newest
        # line would cost the user everything still intact. Restoring still
        # refuses; only browsing degrades.
        if warning is not None:
            payload["history_warning"] = warning
        return jsonify(payload)

    @bp.route("/api/notes/<slug>/revisions/<int:revision_id>")
    def show_revision(slug: str, revision_id: int):
        """One revision by id, with the document as it stood at that revision.

        The entry alone says what CHANGED; the history browser needs what the
        document SAID, which is only available by replaying the log. Both are
        returned so a caller can show either without a second request.

        The content is reported with its completeness: replaying a log whose
        earliest entries are gone produces a state that looks real but is not, so
        ``complete`` and ``reason`` travel with it and the caller can say so
        rather than presenting a partial past as fact.
        """
        invalid = _validate_slug(slug)
        if invalid is not None:
            return invalid

        try:
            entry = get_revision(slug, revision_id)
        except RevisionNotFoundError as e:
            return _error(str(e), 404)
        except InvalidSlugError as e:
            return _error(str(e), 400)
        except (CorruptRevisionLogError, UnicodeDecodeError, OSError) as e:
            # The revision log is a file on disk too: a non-UTF-8 one raises
            # UnicodeDecodeError, which is a ValueError and would otherwise
            # escape as an HTML 500 the browser cannot read. A torn live-log
            # tail is reported with its own message, so a truncated history
            # is disclosed rather than served as if nothing were missing.
            return _error(f"Could not read revisions: {e}", 500)

        try:
            state = replay(slug, upto_id=revision_id + 1)
        except RevisionNotFoundError:
            state = None
        except (
            CorruptRevisionLogError,
            InvalidSlugError,
            UnicodeDecodeError,
            OSError,
        ) as e:
            return _error(f"Could not read revisions: {e}", 500)

        payload: dict[str, Any] = {"revision": entry}
        if state is not None:
            payload["blocks"] = [block.to_editor_block() for block in state.blocks]
            payload["complete"] = state.complete
            payload["reason"] = state.reason
            # True when this revision is the boundary itself: the earliest state
            # the log can rebuild. Shown as "history starts here" rather than as
            # a problem, because it is not one -- it is where the record begins.
            payload["is_anchor"] = bool(entry.get("baseline"))
        # Whether the rebuilt history agrees with the document on screen. A log
        # damaged before the anchor existed can replay to a different document,
        # and a caller must be able to say so rather than present a wrong past as
        # fact. None means "could not compare", which is not a mismatch.
        payload["matches_document"] = replay_matches_document(slug)
        return jsonify(payload)

    @bp.route("/api/notes/<slug>/revisions/<int:revision_id>/revert", methods=["POST"])
    def revert(slug: str, revision_id: int):
        """Restore the state as of before ``revision_id``, as a new revision."""
        invalid = _validate_slug(slug)
        if invalid is not None:
            return invalid

        data = _json_body()

        if data is None:

            return _error("The request body must be a JSON object.", 400)
        expected, version_error = _expected_version(data)
        if version_error is not None:
            return _error(version_error, 400)
        assert expected is not None  # the helper returns a version or an error

        # The format is checked before the revision is looked up. A markdown note
        # keeps no revision log, so a lookup-first order would answer 404 ("no such
        # revision") for a document that is present and readable, hiding the real
        # reason: a markdown document has no block-level write path at all.
        try:
            _document, fmt = load_document(slug, with_format=True)
        except InvalidSlugError as e:
            return _error(str(e), 400)
        except DocumentNotFoundError:
            return _error(NOT_FOUND, 404)
        except (InvalidDocumentError, UnicodeDecodeError, OSError) as e:
            return _error(f"Note '{slug}' could not be read: {e}", 500)
        if fmt == FORMAT_MARKDOWN:
            return _error(MARKDOWN_WRITE_REFUSED, 409)

        try:
            document, _entry = revert_document(
                slug, revision_id, expected_version=expected
            )
        except RevisionNotFoundError as e:
            return _error(str(e), 404)
        except IncompleteHistoryError as e:
            # The history does not reach back far enough to rebuild the state
            # exactly. Reported as a conflict with the request rather than a
            # server fault, because a revert built on a partial history would
            # silently drop blocks the log never saw.
            return _error(str(e), 409)
        except HistoryAnchorError as e:
            # The target names the history anchor, so "the state before it" was
            # never recorded. A 409 rather than a 404: the revision exists and is
            # readable, but reverting to it conflicts with how the history
            # begins. Restoring AT the anchor is a different request and works.
            return _error(str(e), 409)
        except InvalidSlugError as e:
            return _error(str(e), 400)
        except DocumentNotFoundError:
            return _error(NOT_FOUND, 404)
        except MarkdownDocumentError:
            return _error(MARKDOWN_WRITE_REFUSED, 409)
        except StaleVersionError as e:
            return _error(str(e), 409)
        except BlockDataError as e:
            return _error(str(e), 400)
        except (CorruptRevisionLogError, OSError) as e:
            # The state to revert to is rebuilt by reading the log; a torn
            # live tail is reported here too rather than reverted from a
            # history that silently ends early.
            return _error(f"Could not revert: {e}", 500)

        return jsonify(
            {
                "slug": slug,
                "version": document.meta.version,
                "updated": document.meta.updated,
            }
        )

    @bp.route("/api/notes/<slug>/revisions/<int:revision_id>/restore", methods=["POST"])
    def restore(slug: str, revision_id: int):
        """Restore the document to the state AS OF ``revision_id``.

        Distinct from the sibling ``revert``, which restores the state BEFORE the
        given revision. This one is what the history browser offers: the user
        picked a revision they can see, and "put it back to how it looked then"
        is what that means. A revert is "undo that particular change".
        """
        invalid = _validate_slug(slug)
        if invalid is not None:
            return invalid

        data = _json_body()
        if data is None:
            return _error("The request body must be a JSON object.", 400)
        expected, version_error = _expected_version(data)
        if version_error is not None:
            return _error(version_error, 400)
        assert expected is not None  # the helper returns a version or an error

        # Format checked before the revision lookup, for the same reason the
        # revert route does it: a markdown note keeps no log, and answering
        # "no such revision" would hide the real reason it cannot be written.
        try:
            _document, fmt = load_document(slug, with_format=True)
        except InvalidSlugError as e:
            return _error(str(e), 400)
        except DocumentNotFoundError:
            return _error(NOT_FOUND, 404)
        except (InvalidDocumentError, UnicodeDecodeError, OSError) as e:
            return _error(f"Note '{slug}' could not be read: {e}", 500)
        if fmt == FORMAT_MARKDOWN:
            return _error(MARKDOWN_WRITE_REFUSED, 409)

        try:
            document, _entry = restore_document(
                slug, revision_id, expected_version=expected, at=True
            )
        except RevisionNotFoundError as e:
            return _error(str(e), 404)
        except IncompleteHistoryError as e:
            # The surviving history does not reach back far enough to rebuild
            # that state exactly. A 409 rather than a 500: the request conflicts
            # with what is recorded, and a partial restore would silently drop
            # blocks the log never saw.
            return _error(str(e), 409)
        except InvalidSlugError as e:
            return _error(str(e), 400)
        except DocumentNotFoundError:
            return _error(NOT_FOUND, 404)
        except MarkdownDocumentError:
            return _error(MARKDOWN_WRITE_REFUSED, 409)
        except StaleVersionError as e:
            return _error(str(e), 409)
        except BlockDataError as e:
            return _error(str(e), 400)
        except (CorruptRevisionLogError, OSError) as e:
            return _error(f"Could not restore: {e}", 500)

        return jsonify(
            {
                "slug": slug,
                "version": document.meta.version,
                "updated": document.meta.updated,
            }
        )

    # -------------------------------------------------------------------------
    # Change notification
    # -------------------------------------------------------------------------

    @bp.route("/api/changes/pending")
    def pending_changes():
        """What the browser polls for: queued agent ops, the version, and busy."""
        slug = request.args.get("slug")
        if not slug:
            return _error("A slug is required.", 400)
        invalid = _validate_slug(slug)
        if invalid is not None:
            return invalid

        # The cache is only a fast path; the file is authoritative. A document
        # this process has not seen yet reports its real version rather than 0,
        # which the browser would read as "everything you have is stale".
        # The document must exist. Reporting an empty queue for a slug that
        # names nothing would look to the browser like "no changes" rather than
        # "you are polling a document that is not there", and it would keep
        # polling forever.
        if resolve_format(slug) is None:
            return _error(NOT_FOUND, 404)

        try:
            # Read the version under the document lock. Warming the cache from an
            # unlocked read could overwrite a concurrent write's newer version,
            # and because the warm-up only runs on a cache miss it would then
            # report the stale value forever -- so the browser's own staleness
            # check could never fire.
            with document_lock(slug):
                if get_doc_version(slug) == 0:
                    set_doc_version(slug, load_document(slug).meta.version)
                pending = describe_pending(slug)
        except DocumentNotFoundError:
            return _error(NOT_FOUND, 404)
        except (
            InvalidDocumentError,
            InvalidSlugError,
            UnicodeDecodeError,
            OSError,
        ) as e:
            return _error(f"Could not read pending changes: {e}", 500)

        changes = collapse_by_block(pending["changes"])
        pending["changes"] = changes
        pending["slug"] = slug
        # Too many distinct blocks means applying the queue piecemeal is no
        # longer safe, so the browser is told to re-fetch instead.
        pending["conflicted"] = count_distinct_blocks(changes) > MAX_CONFLICT_BLOCKS
        return jsonify(pending)

    @bp.route("/api/changes/ack", methods=["POST"])
    def ack_changes():
        """Acknowledge ops the browser has applied, dropping anything older."""
        data = _json_body()
        if data is None:
            return _error("The request body must be a JSON object.", 400)
        slug = data.get("slug")
        if not slug or not isinstance(slug, str):
            return _error("A slug is required.", 400)
        invalid = _validate_slug(slug)
        if invalid is not None:
            return invalid

        up_to = data.get("up_to_version")
        if not isinstance(up_to, int) or isinstance(up_to, bool):
            return _error("up_to_version must be an integer.", 400)

        if resolve_format(slug) is None:
            return _error(NOT_FOUND, 404)

        # An ack ahead of the document version would discard queued and future ops.
        try:
            current = current_version(slug)
        except DocumentNotFoundError:
            # Deleted between the format check above and this read. A 404, not a
            # 500: the slug simply names nothing any more.
            return _error(NOT_FOUND, 404)
        except (
            InvalidDocumentError,
            InvalidSlugError,
            UnicodeDecodeError,
            OSError,
        ) as e:
            return _error(f"Could not read the note: {e}", 500)
        if up_to > current:
            return _error(
                f"up_to_version {up_to} is ahead of the document (at {current}).",
                400,
            )

        try:
            discard_stale_changes(slug, up_to)
        except (TypeError, ValueError) as e:
            # A queued op with an unusable version. Reported rather than raised,
            # because the client cannot read an HTML 500.
            return _error(f"Could not acknowledge changes: {e}", 400)
        return jsonify({"status": "ok"})

    @bp.route("/api/changes", methods=["POST"])
    def post_changes():
        """Accept the user's ops and inject a summary into the agent's context.

        This route IS the user-to-agent channel, so authorship is stamped here
        rather than trusted from the request; see the comment at the stamp. Agent
        ops never arrive here, because the browser does not post back what the
        agent just sent it -- so a turn is never handed a description of its own
        edits.
        """
        data = _json_body()
        if data is None:
            return _error("The request body must be a JSON object.", 400)
        slug = data.get("slug")
        if not slug or not isinstance(slug, str):
            return _error("A slug is required.", 400)
        invalid = _validate_slug(slug)
        if invalid is not None:
            return invalid

        ops = data.get("ops")
        if not isinstance(ops, list):
            return _error("ops must be a list.", 400)
        for op in ops:
            if not isinstance(op, dict):
                return _error("Each op must be an object.", 400)

        try:
            document = load_document(slug)
        except DocumentNotFoundError:
            return _error(NOT_FOUND, 404)
        except (
            InvalidDocumentError,
            InvalidSlugError,
            UnicodeDecodeError,
            OSError,
        ) as e:
            return _error(f"Note '{slug}' could not be read: {e}", 500)

        # The session is checked separately from the root agent so the two 503
        # bodies stay distinct. The client branches on the STATUS CODE, so what
        # matters is that both are 503; the body is for a human reading logs.
        from wichy.wichy_server.api import get_active_session

        session = get_active_session()
        if session is None:
            return _error("no active session", 503)
        root_agent = getattr(session, "root_agent", None)
        if root_agent is None:
            return _error("no active root agent", 503)

        version = document.meta.version
        expected, version_error = _expected_version(data)
        if version_error is not None:
            return _error(version_error, 400)
        if expected != version:
            return _error(
                f"Version mismatch: expected {expected}, found {version}", 409
            )

        # Every op here is a user edit; authorship is stamped, not claimed.
        user_ops = [{**op, "version": version, "author": "user"} for op in ops]

        # An empty batch has nothing to describe. Injecting here would put a
        # "[Document changes for: X]" with no lines under it into the agent's
        # context, which reads as "something changed" while saying nothing about
        # what -- worse than no notification at all.
        if not user_ops:
            return jsonify({"status": "ok", "injected": False})

        # The session and root agent are checked HERE, at accept time, so the 503
        # contract the browser branches on is unchanged: a client that is told its
        # ops were accepted can rely on there being an agent to deliver them to.
        # The delivery itself is deferred and re-reads the session, which may have
        # been replaced by then.
        #
        # Idempotency is checked at DELIVERY, not here, because that is when the
        # notification is actually injected: a retry of the same version that
        # arrives while the first is still buffered must merge into the same
        # notification rather than be pre-emptively judged a duplicate.
        buffer_notification(slug, user_ops, version)
        return jsonify({"status": "ok", "injected": False, "pending": True})

    # -------------------------------------------------------------------------
    # Settings for the frontend
    # -------------------------------------------------------------------------

    @bp.route("/api/notes/settings")
    def notes_settings():
        """The intervals and mode the frontend needs, so they are not hardcoded."""
        from wichy.config import settings as app_settings

        return jsonify(
            {
                "poll_interval_ms": app_settings.notes_poll_interval_ms,
                "change_debounce_ms": app_settings.notes_change_debounce_ms,
                "save_debounce_ms": app_settings.notes_save_debounce_ms,
                "notification_mode": app_settings.notification_default_mode,
            }
        )


__all__ = ["register_routes"]
