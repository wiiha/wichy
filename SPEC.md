# Notes Proposal Review -- Specification

Status: Locked by user (Harnessed Build Phase A complete)

## 1. Overview

Improve the existing notes editor when proposal mode is enabled. Agent edits must remain pending until the user approves them, but reviewing those edits must be understandable, reliable, and efficient.

This work corrects proposal-loss behavior and improves the existing review workflow. It does not redesign the notes editor, change server-mode lifecycle, or add a general collaboration system.

### Goals

1. Preserve every independent agent edit; never silently discard pending work.
2. Let the user understand what will change, where, and from what prior state before accepting.
3. Present proposals in stable document order and support efficient review of multi-block edits.
4. Keep review state stable while polling and provide explicit recovery from stale or conflicting proposals.
5. Make pending work discoverable in the open note and retain a bounded record of review outcomes for subsequent agent turns.
6. Preserve the existing direct-edit mode and its behavior.

### Non-goals

- Real-time multi-user collaboration or operational-transform merging.
- A general revision-history redesign.
- Automatic acceptance based on model confidence or content classification.
- Rewriting Editor.js integration or replacing Editor.js.
- Server lifecycle, server management, chat, graph, or landing-page changes.
- Live GUI testing as part of specification research; implementation verification may use isolated browser tests.

## 2. User Experience Contract

### Proposal creation and discovery

- With proposal mode on, every independent agent block mutation creates a reviewable proposal rather than mutating the document.
- Multiple inserts with the same anchor remain independent, including multiple appends. Inserts never supersede one another. A repeated unresolved proposal supersedes an earlier one only when both have the same target `block_id` and compatible kind: `write` and `change_type` form one scope; `delete`, `move`, and question answering each have their own scope. Supersession leaves an explicit outcome.
- The open-note toolbar shows the pending count. New pending work is announced accessibly without stealing editor focus. General note-list badges are deferred.
- The review surface names the current note. Switching or deleting the note immediately closes the review surface, clears rendered rows and note-specific status, invalidates outstanding responses, and prevents further actions against the prior slug.

### Review presentation

- Each proposal identifies its operation, target or insertion location, and enough surrounding document context to locate it unambiguously.
- Text replacement shows old and new content, with an inline or structured diff. Insert shows the full new content and insertion location. Delete shows the content to be removed. Move shows source and destination context. Type changes show old and new types and the affected content. Question resolution identifies the question and answer state.
- Each snapshot is clamped to 12 lines or 2,000 characters, whichever comes first, with an accessible `aria-expanded` control to reveal the full stored snapshot.
- Proposals are ordered by current target position; inserts use their anchor position and pending appends follow existing blocks. Ties use a monotonic per-note creation sequence, never UUID or timestamp alone. Missing/conflicted targets sort last by that sequence. Ordering is stable across unchanged polls, and conflicted items remain visible until dismissed or rejected.
- Resolving a proposal produces a visible outcome in the open document through the existing browser change path. The review state and document state must not contradict one another.

### Resolution workflow

- Individual Accept and Reject remain available.
- The user can accept or reject all currently listed, applicable proposals in one explicit action. Conflict items are excluded from bulk accept and reported separately.
- Bulk actions sequentially invoke the existing single-item endpoints; no all-or-nothing transaction or new bulk route is required. The snapshot of actionable proposal IDs is fixed when the action begins. Each item has an independent outcome; the final result reports applied, rejected, conflicted, and failed counts. Successful items leave the pending list and unsuccessful items remain actionable.
- Buttons involved in an in-flight resolution are disabled. Duplicate submissions cannot apply an edit twice.
- No-op writes and type changes are rejected at creation with the same “no change” semantics as direct mode; they do not enter the review queue.
- Reject and accept retain an auditable proposal outcome. Superseded and rejected work must not silently disappear. The initial scope may retain bounded outcome metadata without adding a separate history UI.

### Conflict and error recovery

- Acceptance validity is based on target and dependency fingerprints, not an unrelated whole-document version. A stale supplied version is not a content conflict when every dependency remains unchanged. Any client retry using that rule is limited to one transparent refresh/revalidation; a subsequent failure becomes visible.
- A changed or missing target produces a specific conflict state and message, not an indefinitely repeated generic refresh.
- Conflicted proposals cannot be accepted blindly. The user can dismiss them; where sufficient snapshots exist, the UI presents the proposed content alongside the current content.
- Accepting one proposal must not silently invalidate dependents. Dependent insert, move, delete, and write relationships are revalidated, with any conflicts explicitly identified after the action.
- Network and server errors preserve the pending proposal and expose the actual recoverable error. They do not report success.

### Interaction stability and accessibility

- Background polling reconciles by proposal ID, reusing unchanged DOM nodes and preserving focus and scroll. It does not overwrite an in-flight action's status or announce unchanged items. Proposal refresh uses the configured notes polling interval, pauses while the document is hidden, and issues no proposal requests when proposal mode is off.
- Opening the sheet moves focus into it; Tab and Shift+Tab remain within it; Escape closes it; closing restores focus to the invoking control when possible.
- New counts, resolution results, and conflicts use appropriate live-region semantics without announcing unchanged content every poll.
- Touch targets and responsive behavior retain the existing mobile support. Proposal mode's meaning and per-note scope are available as visible or accessible help, not only a hover tooltip.

## 3. API / Domain Contract

Existing routes and agent tool names remain compatible. Response additions are additive. Bulk actions use the existing single-item routes sequentially; this increment adds no bulk route.

### Existing HTTP surface

| Method | Path | Required behavior |
| ---- | ---- | ---- |
| GET | `/tools/notes/api/notes/<slug>/proposals` | Return unresolved proposals with review context, stable ordering, conflict state where determinable, and current document version. |
| POST | `/tools/notes/api/notes/<slug>/proposals/<proposal_id>/accept` | Apply one still-valid proposal once, record its outcome, queue accepted operations for the browser, and return remaining proposals plus per-item result. |
| POST | `/tools/notes/api/notes/<slug>/proposals/<proposal_id>/reject` | Record rejection without mutating document content; return remaining proposals and per-item result. |
| POST | `/tools/notes/api/notes/<slug>/proposals-mode` | Change only the per-note mode. No document revision or content version bump occurs when no block changed. Preserve pending proposals when disabling mode. |

### Proposal review representation

Each listed proposal includes, directly or through an additive `review` object:

- Stable proposal ID, operation kind, creation time, and base version.
- Target block ID and/or anchor ID as applicable.
- Current target position and stable ordering information.
- Operation-specific before and after snapshots sufficient for the presentation contract.
- Previous and next neighboring block excerpts for target/anchor context, each using the same display clamp and expander.
- Lifecycle state: `pending`, `superseded`, `accepted`, `rejected`, `dismissed`, or `conflicted`.
- For conflicts, a machine-readable `reason`: exactly one of `target_changed`, `target_missing`, `anchor_missing`, `dependency_changed`, `version_stale`, or `proposal_invalid`.
- Proposed payload remains available for compatibility but is not the sole source of review context.

### Agent tool contract

- Existing block-writing tools retain their names and parameters.
- In proposal mode, successful creation identifies the proposal and its pending state.
- Independent inserts are never coalesced implicitly. Supersession follows the explicit target/kind scopes in Section 2; inserts never supersede one another.
- A no-op returns a no-change result and creates no proposal.
- Agent-visible note reads expose proposal mode. The last 50 outcomes per note are retained, oldest pruned first. Note reads include outcomes after the last returned outcome cursor and advance that cursor, so each outcome is returned once per agent context. No new agent tool or separate history UI is required.

### Error semantics

- `400`: malformed request or invalid proposal payload; no mutation.
- `404`: unknown note or proposal; no mutation.
- `409`: stale version or proposal conflict, with `reason`, the affected proposal review representation, current document version, and remaining proposals; no partial application of that item.
- `5xx`: storage or unexpected failure; pending work is retained and the UI does not claim success.

## 4. Invariant List (Non-Negotiable)

1. **[INV-001]** Independent pending edits are never silently deleted, including same-anchor inserts.
2. **[INV-002]** Proposal mode never mutates document content until explicit acceptance; direct mode remains unchanged.
3. **[INV-003]** Every proposal is reviewable with operation-specific before/after content and target or insertion context.
4. **[INV-004]** Proposal ordering is deterministic, document-oriented, and stable across unchanged polls.
5. **[INV-005]** An accepted operation is applied at most once, even under duplicate clicks or retries.
6. **[INV-006]** Accept, reject, supersede, and conflict outcomes are explicit and auditable; pending work never vanishes without an outcome.
7. **[INV-007]** Acceptance rechecks target and relevant anchor/dependency validity under the document lock and cannot overwrite changed content blindly.
8. **[INV-008]** Successful acceptance uses the existing browser notification path; accepted content becomes visible without manual reload or editor destruction during ordinary polling.
9. **[INV-009]** Polling never replaces unchanged review DOM, resets focus, or overwrites in-flight resolution status.
10. **[INV-010]** Resolution requests are serialized or otherwise guarded in the client; in-flight controls prevent duplicate submission.
11. **[INV-011]** No-op proposals are not created; toggling mode alone creates no content revision.
12. **[INV-012]** Errors retain pending work, distinguish stale version from content conflict, and never display false success.
13. **[INV-013]** Bulk resolution sequentially processes a fixed set of proposal IDs, has per-item outcomes, and excludes conflicted items from acceptance.
14. **[INV-014]** Review state is scoped to the open note; switching notes cannot leave actions targeted at an unnamed prior note.
15. **[INV-015]** Pending counts and new outcomes are discoverable without hover and announced accessibly without repeated-poll chatter.
16. **[INV-016]** Proposal persistence remains atomic and restart-safe; corrupt storage is surfaced rather than treated as an empty queue and overwritten silently.
17. **[INV-017]** Retained outcome data and agent notifications are bounded; repeated polling or agent turns do not grow or replay them indefinitely.
18. **[INV-018]** Existing document version, fingerprint, revision attribution, and block-ID safety guarantees are preserved or strengthened.

## 5. State Model

### Persistent

- Existing document JSON, block IDs, metadata, version, and revision log remain authoritative for document content.
- Proposal storage remains per note and restart-safe. It is extended as needed with before/after review snapshots, creation/sequence metadata, lifecycle outcome, and conflict information.
- Proposal mode remains per note in document metadata.
- Accepted content continues to be attributed to the agent in revisions; user review decisions are recorded as proposal outcomes, not misattributed content authorship.

### Browser

- Open note slug, pending proposals, review status, dialog focus, and in-flight resolution state.
- Existing pending user operations, dirty blocks, conflicts, and Editor.js state remain owned by their current modules.
- Poll responses are applied by note/epoch and item identity so stale responses cannot overwrite a newer note or action.

### Agent-visible

- Existing note/block read and write tool results.
- Proposal mode and pending/proposal outcome information needed to avoid duplicate work.

## 6. Concurrency Model

- Document mutations and validity checks remain serialized by the existing per-document lock.
- Proposal creation, supersession, listing, and resolution must use a defined lock or atomic transaction discipline covering the read-modify-write of the proposal store; document locking alone is insufficient if proposal files can change independently.
- The document lock is not held across browser requests, agent callbacks, or other external I/O.
- Browser note epochs prevent stale responses from a previous note. Per-action identity/state prevents an older poll from overwriting a newer resolution response.
- Accept applies an operation at most once. A repeat after a recorded accepted outcome returns that outcome successfully without reapplying content; an unknown proposal remains a 404.
- A proposal's insert `block_id_hint` must be absent from the document at creation. At acceptance, an existing hint counts as already applied only when the existing block's type and data match the proposal; otherwise it is `proposal_invalid`.
- A crash between document and proposal-outcome writes recovers by comparing the stored before/after snapshots with the document: an exactly applied mutation is recorded as accepted; an unapplied valid mutation remains pending; anything else is conflicted. Neither recovery path reapplies content blindly.
- Conflict checks include every dependency required by the operation, not merely a whole-document version.

## 7. Dependencies and Configuration

- Backend: existing Flask notes blueprint, Pydantic models, JSON document/proposal persistence, and atomic file writes.
- Frontend: existing browser JavaScript, Editor.js, notes templates and CSS, DOM events, and pending-change polling.
- Browser notification path: existing agent-change queue; no second document-update channel.
- No new environment variables, external service, database, or GUI framework are required by this specification.
- Any new client-side diff dependency must be justified in Phase B; prefer existing rendering/diff facilities or a small local implementation.

## 8. Security and Safety Model

- Preserve the existing single-user deployment and authorization assumptions; this feature adds no authentication boundary.
- Proposal content is rendered as text or through existing sanitized block rendering, never untrusted raw HTML.
- Slug, proposal ID, block data, and operation validation remain server-side; client-disabled controls are not a security control.
- Reject, conflict, and failure responses do not expose filesystem paths or internal traces.
- Bulk actions require an explicit user gesture and operate only on the named note's listed proposal IDs or a server-derived equivalent.

## 9. Acceptance Scenarios

1. **Independent appends:** Agent proposes three appends. All three appear in creation order and survive polling. Bulk acceptance chains same-anchor inserts through the previously accepted sibling (or uses an equivalent ordering rule), so the final document order equals proposal creation order and each block appears exactly once.
2. **Meaningful write review:** Agent rewrites one paragraph. User sees its location, old text, new text, and a readable change diff before deciding.
3. **Safe delete and move:** Delete identifies the exact content; move identifies source and destination. Missing or moved dependencies produce explicit conflicts.
4. **Efficient bulk review:** User accepts ten valid proposals with one action. Ten operations apply once; any conflicts are retained and reported individually.
5. **Stable polling:** New proposals arrive while the sheet is open. Focus and unchanged rows remain intact; the new count and items are announced once.
6. **Changed target:** User edits a proposed block before accepting. The proposal becomes conflicted with old, proposed, and current content where available; it cannot blindly overwrite the user's edit.
7. **Recoverable stale version:** An unrelated document edit changes the version but not proposal dependencies. Acceptance succeeds after transparent refresh/revalidation without a false error.
8. **No duplicate application:** Double-clicking Accept or retrying a successful request cannot duplicate an inserted block or apply a write twice.
9. **Outcome continuity:** Rejected and superseded work has a bounded audit outcome; a subsequent agent turn can learn the decision without indefinite notification replay.
10. **Direct-mode regression:** With proposals off, agent writes apply directly and existing tests and user-change behavior remain intact.
11. **Mode toggle:** Switching proposal mode preserves pending work and adds no empty content revision.
12. **Note switching:** Switching notes closes the sheet and clears old status; no action can be mistaken for belonging to the previous note.
13. **Storage fault:** Corrupt proposal data is reported and preserved for recovery rather than displayed as “No proposed changes” and overwritten by the next write.
14. **Keyboard and mobile review:** Dialog focus is contained and restored to Review Proposals or the toolbar, controls remain usable at mobile widths, long snapshots expand accessibly, and meaning does not depend on hover.
15. **Unsaved target edit:** A proposal whose target is dirty in the open editor cannot record acceptance behind the existing conflict UI. It either remains pending with a visible unsaved-edit explanation or enters the existing conflict decision before its outcome is recorded.
16. **Equal-position ordering:** Multiple inserts at one anchor and proposals with equal target positions retain monotonic sequence order across polls and resolutions.

## 10. Phase A Decision Points

Unless the user requests changes during review, the defaults are:

- Fix correctness and review UX together; do not ship visual improvements while same-anchor inserts can still vanish.
- Keep the existing per-note proposal store and HTTP/tool surface, with additive representations and minimal route additions.
- Provide individual and bulk resolution, but no separate proposal-history screen in this increment.
- Treat same-target compatible writes as explicit supersession, while all inserts remain independent.
- Preserve accepted-content browser updates through the current pending-change queue.

Phase B may begin only after the user explicitly says **“Spec locked.”**
