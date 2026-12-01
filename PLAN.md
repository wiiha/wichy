# Notes Proposal Review -- Implementation Plan

Status: Locked by user (Harnessed Build Phase B complete). `SPEC.md` is locked. Begin Phase C, Stage 1 only after compaction.

## Architecture Decisions

1. **Retain the per-note proposal file** as a JSON object keyed by proposal ID. Extend it additively with snapshots, sequence, lifecycle, dependencies, and outcomes. No database or new service.
2. **Reuse `document_lock(slug)` for every proposal read/check/write**, including listing, migration, cursor advancement, and reconciliation. This existing re-entrant process/file lock is the transaction boundary; do not add a second lock.
3. **Conflicted is a derived review state**, backed by a pending stored proposal. Accepted, rejected, superseded, and dismissed are persisted terminal outcomes. A conflict does not destroy the proposal.
4. **Dismiss uses the existing reject route with `outcome: "dismiss"`**, allowed only for a conflicted proposal. Ordinary rejection records `rejected`. No dismiss or bulk route.
5. **Store a transient `applying` state** before document mutation to support crash reconciliation. Public GET maps it through reconciliation before returning; it is not a user-facing lifecycle state.
6. **Accept validates operation dependencies, not whole-document equality.** A stale request version proceeds when dependencies are unchanged. `version_stale` is returned only when an old persisted proposal lacks enough dependency data for safe revalidation. Reason precedence is target missing, anchor missing, target changed, dependency changed, invalid proposal, then stale version.
7. **Same-anchor inserts use durable sequence ordering, not predecessor acceptance.** Block metadata and an auxiliary ledger record accepted block ID, original anchor, and sequence. Insert before the first accepted sibling with a higher sequence; otherwise after the lower-sequence sibling nearest in sequence; otherwise after the original anchor/append. A later insert can therefore be accepted while an earlier sibling is pending, and accepting the earlier one later places it before the higher sibling. A deleted predecessor does not block independent acceptance; a missing original non-null anchor is `anchor_missing`. Pending blocks cannot be anchors.
8. **Keep accepted content on the existing agent-change queue.** The proposal module never applies document operations itself. An acceptance event merely asks the block editor to run its existing pending-change poll promptly.
9. **Frontend state remains separated.** `notes.js` owns selection/title, `notes_blocks.js` owns editor/dirty/version/apply/ack, and `notes_proposals.js` owns proposal cache/review DOM/focus/actions. Communication uses additive events.
10. **Outcome cursors live in the existing conversation log.** `_tool_call` supplies a generic notes-owned `ContextVar` with the actual `ContextHandler` and agent ID, not a copied session identifier. Notes reads persist a per-note last-returned sequence in `ContextHandler.logs`, which already survives compaction/resume and ends with the conversation. No cursor registry, session-end hook, or server lifecycle change. Missing context returns currently retained outcomes without advancing a cursor; agent ID is only a fallback identity for direct tool tests. `BaseTool` invokes a generic registered execution hook before kill-argument snapshots, event consumers, hooks, and schema validation, and resets it in `finally`; event previews omit hidden kwargs.
11. **Mode-off review is manually seeded and cached.** Proposal mode comes from the proposals GET, not a separate note GET. When off, there is no background polling or new agent proposal; one explicit GET on note/sheet open seeds the per-slug cache and permits review of preserved pending work. Re-enabling refreshes immediately.
12. **Counts include pending and conflicted items.** Bulk accept snapshots only pending, non-dirty, non-conflicted items and rechecks each before POST. Bulk reject includes pending and conflicted items. Both continue after per-item failures and report aggregate results.
13. **Use separate mutating and already-applied accept paths.** Normal acceptance calls `locked_document(..., expected_version=None)` after dependency validation, with `on_committed(document, entry)` after document/revision save and browser queueing, still under the document lock. That hook persists the accepted outcome and exact committed ops/version needed for same-process recovery. Already-applied/no-op/replay acceptance writes only the proposal outcome under `document_lock`: no document write, version bump, revision, or duplicate queue. A post-commit failure may return 500 although content applied; reconciliation repairs the outcome and idempotently restores any missing same-process notification. After process restart, ordinary browser document refetch is recovery; do not replay stale queued ops.
14. **Keep review diffing local.** Use a small line/word diff over stored plain-text snapshots with explicit old/new labels; add no client dependency.

## Data Contracts

### Persistent proposal additions

Add to `Proposal` in `src/wichy/tools/notes/models.py`:

- `sequence: int | None`: immutable monotonic per-note sequence; `None` identifies a legacy entry awaiting one-time assignment.
- `state`: `pending | applying | superseded | accepted | rejected | dismissed`.
- `scope`: `insert | write | delete | move | answer`; `change_type` maps to `write`.
- `anchor_fingerprint`, `target_type`: dependency validation data.
- `review`: full before/after/target/anchor/neighbor snapshots with block ID, type, data, plain text, and original position.
- `outcome`: terminal state, decision timestamp, reason, replacement proposal ID, applied version/block ID where relevant.
- `resolved`: compatibility mirror of terminal state, not the new state authority.

Add insert provenance to `BlockMeta`: proposal ID, original insert anchor ID, and insert sequence. These remain server-side metadata and are not accepted from the browser.

Add persisted `<slug>.proposal-state.json` containing a monotonic `next_sequence` high-water mark, per-original-anchor accepted-insert ledger (`sequence`, accepted `block_id`, original anchor), and same-process recovery records containing exact committed ops/version. Terminal outcomes remain in `<slug>.proposals.json`, capped at 50 and pruned oldest first. The sequence high-water mark and insert ledger survive that pruning. Pending and conflicted work is never pruned. Conversation cursors are per-note log entries in `ContextHandler.logs`, not in the auxiliary file. Include the auxiliary file in rename/delete/has-state lifecycle; test-only `reset_state` does not delete persistent files.

### Compatibility and corruption

- Missing new fields receive safe defaults. Legacy pending entries retain their original creation order using `(created, id)` only for one-time sequence assignment; persist assignments on the next legitimate write.
- Legacy entries without snapshots/dependency fingerprints show their available proposed payload and return `version_stale` rather than guessing when safe acceptance cannot be established.
- Only `FileNotFoundError` means empty. Any other read error, malformed JSON, or invalid model raises `ProposalStoreError`; GET returns 500 and tools return an error. Every list/create/accept/reject/reconcile helper propagates it, and no save path may replace or unlink a file that was not successfully parsed. Original corrupt bytes remain untouched.
- Proposal IDs are generated, never supplied by callers. Reusing a terminal ID is rejected rather than resurrected.

### Additive API representation

`GET /proposals` returns `proposalsEnabled`, current version, and pending plus derived-conflicted proposals. It reconciles first and never emits `applying`. For each:

- Existing proposal fields plus sequence and review lifecycle.
- Stored before/after and neighboring snapshots.
- Live `current` target/anchor snapshots and positions.
- Exact conflict `reason` when conflicted: `target_changed | target_missing | anchor_missing | dependency_changed | version_stale | proposal_invalid`.

Accept/reject success retains existing fields, including accept's `applied`, and additively returns `proposals`, `version`, and `outcome`. Repeat accept of a retained accepted proposal returns the same outcome without reapplying; unknown IDs return 404. A 409 returns `reason`, `proposal`, `proposals`, and `version`. Malformed request JSON is 400; an invalid stored proposal/kind/payload/hint is 409 `proposal_invalid`. Corrupt storage returns 500 without mutation.

### Frontend events

- Extend `wichy:note-opened` detail with `{slug, title}` when known; mode comes only from proposals GET. Capture the prior slug before selection changes.
- Add `wichy:note-closed` with the old slug on deletion/deselection. Both proposals and block-editor modules clear note-scoped state and stop polling it. Rename invalidates the old epoch and opens the new slug.
- Keep `wichy:note-version`; proposal module treats it only as a request cursor.
- Add read-only dirty query/response: query carries `{slug, requestId}`; response echoes those and carries the editor's own `openEpoch` plus `dirtyBlockIds`. Validate by slug/request ID, not by comparing unrelated epoch counters. No response within 250ms or no block editor means unknown/dirty: skip accept with a visible save-first/unavailable explanation. The responder never saves or mutates editor state.
- Add `wichy:proposals-accepted` with slug, proposal IDs, and accepted version. `notes_blocks.js` responds only by invoking its existing pending-change poll and adopts the response version even when there are no applicable changes. It never accepts operations in the event.

## Data Flow

```text
Agent block tool
  -> document lock + load current document/proposals
  -> validate target, anchor, desired data, no-op, and insert hint
  -> capture full review/dependency snapshots + next sequence
  -> explicitly supersede only compatible same-target pending proposal
  -> atomic proposal-file write
  -> generic pending-proposal tool result

Browser proposal refresh
  -> document lock + reconcile any `applying` records
  -> load document + proposal store as one consistent snapshot
  -> derive current context, conflicts, and document-position/sequence order
  -> keyed DOM reconciliation; unchanged nodes/focus/scroll survive

Accept
  -> query editor dirty snapshot; skip dirty target/dependencies with explanation
  -> document lock + reconcile + dependency validation
  -> persist `applying`
  -> apply one agent-attributed document mutation through shared commit discipline
  -> shared commit queues revision ops, then post-commit hook persists accepted outcome
  -> prune only old terminal outcomes; preserve sequence and insert ledgers
  -> return remaining review state
  -> browser requests existing pending-change poll; no direct editor mutation

Reject / dismiss / supersede
  -> document lock
  -> record terminal outcome without document-content mutation
  -> retain last 50 outcomes and expose each once per conversation cursor

Note read by agent
  -> notes-owned execution context supplies actual conversation context
  -> read per-note cursor from ContextHandler.logs
  -> append outcome summaries after cursor to normal note-read output
  -> persist advanced cursor in the same conversation log; repeated reads return none
```

## File Inventory

### Backend

- `src/wichy/tools/notes/models.py`: proposal review/outcome models, lifecycle enums, sequence/dependency fields, insert provenance, migration defaults.
- `src/wichy/tools/notes/proposals.py`: strict storage errors, locked store helpers, sequence/ledger persistence, scoped supersession, outcome cap, recovery reconciliation, conversation-log cursor helpers.
- `src/wichy/tools/notes/agent_tools.py`: no-op and anchor/hint validation, stale `expected_version` rejection before proposal creation, snapshot construction, answer scope, proposal result, outcome rendering in `read_blocks`/`get_block`/`find_block_id_for_string`, notes-only execution-context consumption.
- `src/wichy/tools/notes/api.py`: consistent locked listing, review/current serialization, deterministic ordering, conflict errors, separate mutating/already-applied accept paths, reject/dismiss, idempotent replay, dependency checks, sequence-positioned inserts.
- `src/wichy/tools/notes/blocks.py`: shared metadata-only save, generic post-commit hook, insert-at-ID/provenance support, auxiliary-state rename/delete lifecycle. Preserve `locked_document` nesting and commit invariants.
- `src/wichy/tools/notes/state.py`: stdlib-safe has-state/reset forwarding only; retain existing browser queues and avoid notes-model imports or persistence ownership.
- `src/wichy/tools/notes/execution.py` (new): notes-owned `ContextVar` holding the actual conversation context and agent ID; register its generic set/reset adapter with `BaseTool`.
- `src/wichy/tools/read_note.py`: expose outcomes on the primary note read in both render styles and advance its conversation-log cursor only after output is successfully constructed.
- `src/wichy/agent/core.py`: pass the actual context and agent ID through hidden kwargs; omit all hidden kwargs from event previews.
- `src/wichy/tools/base.py`: pop hidden context/identity before kill snapshots/hooks/validation and invoke registered generic execution adapters around `execute()` with `finally` reset; no notes import or public tool parameter.

### Frontend

- `src/wichy/static/notes_proposals.js`: review snapshots/diffs, keyed reconciliation, guarded polling, serialized single/bulk actions, dirty pre-gate, conflict/dismiss states, focus containment, count/status announcements.
- `src/wichy/static/notes.js`: additive open title metadata and prior-slug note-closed event; no editor lifecycle rewrite.
- `src/wichy/static/notes_blocks.js`: note-closed cleanup, read-only dirty-state responder, and accepted-proposal poll/version adoption; retain ownership of dirty/apply/ack/conflicts.
- `src/wichy/templates/notes.html`: note-aware dialog heading/help, bulk controls, announcer, ARIA relationships, review containers.
- `src/wichy/static/notes.css`: diff/snapshot/expander/conflict/bulk states, mobile overflow, 44px targets, visible focus, reduced motion.

### Tests

- `tests/test_notes_proposals.py`: store, migration, review, ordering, conflicts, resolution, idempotency, recovery, mode, and file lifecycle.
- `tests/test_notes_agent_tools.py`: proposal creation/no-op/scopes, direct-mode regression, outcome/cursor reads.
- `tests/test_notes_changes_api.py`: accepted operations still use the existing queue with correct version/authorship.
- `tests/test_notes_api.py`: mode and settings integration plus corrupt-store HTTP behavior.
- `tests/test_notes_revisions.py`: accepted content revision attribution and no revision for metadata-only toggles.
- `tests/test_notes_blocks.py`, `tests/test_notes_state.py`, `tests/test_notes_markdown.py`: shared commit, auxiliary-state file lifecycle, locks/reset, and markdown regression.
- `tests/test_agent_core.py`, `tests/test_tool_manager.py`: generic hidden identity and execution-context cleanup without schema/hook/kill-record leakage.
- `tests/e2e/conftest.py`: seed valid proposals through real in-process agent tools/store helpers, with cleanup; no production test-only HTTP route.
- `tests/e2e/test_notes.py`: isolated browser journeys for proposal review, polling stability, note scope, bulk, dirty edits, keyboard/mobile, and direct mode.
- `tests/e2e/README.md`: only if new test invocation or fixture requirements are introduced.

`tests/test_notes_frontend.py` does not exist as source; do not recreate stale string-contract tests when Playwright can assert behavior.

## Stage Decomposition

Stages are sequential. A later stage may use earlier contracts but may not begin until every earlier gate passes. Only files listed for the active stage may change.

| Stage | Deliverable | Files | Gate |
| ---- | ---- | ---- | ---- |
| 1. Store and model foundation | Additive models/defaults, persistent next-sequence high-water mark and insert ledger, strict corruption error, independent inserts, `(scope, block_id)` supersession with retained outcome, terminal cap, auxiliary file lifecycle | `models.py`, `proposals.py`, `state.py`, `blocks.py` (file lifecycle only), `agent_tools.py` (store-error guard only), `tests/test_notes_proposals.py`, `tests/test_notes_blocks.py`, `tests/test_notes_state.py` | `py_compile` touched Python; targeted proposals/block/state/tool tests; inserts survive; delete/move/write/answer scopes independent; superseded outcome retained; corrupt bytes preserved; cap=50 with sequence continuing afterward |
| 2. Proposal creation correctness | Full snapshots/dependencies, no-op checks before creation, stale `expected_version` rejection, anchor/hint validation, answer scope, no direct-mode change | `agent_tools.py`, `proposals.py`, `tests/test_notes_agent_tools.py`, `tests/test_notes_proposals.py` | Targeted agent/proposal tests; no-op/missing-anchor/stale-read cases; direct-mode suite |
| 3. Review listing and conflicts | Locked consistent GET with `proposalsEnabled`, full stored snapshots + live current context, exact reason taxonomy, document-position/sequence order, conflicted-last stability; never emit `applying` | `api.py`, `proposals.py`, `tests/test_notes_proposals.py`, `tests/test_notes_api.py` | Proposal API tests for every kind explicitly assert `proposalsEnabled`, equal-position order, repeated GET stability, conflict response shape, legacy `version_stale` fixture |
| 4. Safe acceptance and recovery | Dependency validation with `expected_version=None` in shared commit, stale unrelated version success, additive `applied`+`outcome`, distinct normal and already-applied/no-op paths, sequence-positioned independent inserts, post-commit outcome and recovery records | `api.py`, `proposals.py`, `blocks.py`, `tests/test_notes_proposals.py`, `tests/test_notes_changes_api.py`, `tests/test_notes_revisions.py`, `tests/test_notes_blocks.py` | Targeted accept/revision/queue/block tests; out-of-order same-anchor inserts end in creation order after pruning/restart/delete/move; duplicate/no-op accept causes no bump; faults before queue/after queue/after commit reconcile without duplicate content and restore same-process browser delivery |
| 5. Resolution and mode completion | Reject/dismiss outcomes, bounded pruning, idempotent terminal semantics, metadata-only save without version/revision bump, pending work preserved while off | `api.py`, `proposals.py`, `blocks.py`, `tests/test_notes_proposals.py`, `tests/test_notes_api.py`, `tests/test_notes_blocks.py`, `tests/test_notes_state.py`, `tests/test_notes_markdown.py` | Proposal/API/revision/block/state/markdown tests; 400/404/409/500 mappings; backend mode-off and duplicate-request cases |
| 6. Agent outcome continuity | Hidden actual context/agent identity, notes-owned execution context, outcome reads on `read_note`/`read_blocks`/`get_block`/`find_block_id_for_string`, conversation-log cursors surviving compaction/resume and independent contexts | `agent/core.py`, `tools/base.py`, `tools/read_note.py`, `notes/execution.py`, `notes/agent_tools.py`, `notes/proposals.py`, `tests/test_notes_agent_tools.py`, `tests/test_notes_proposals.py`, `tests/test_agent_core.py`, `tests/test_tool_manager.py` | Targeted tool/store/core tests; hidden kwargs absent from previews/schemas/hooks/kill records/public params; each outcome once per context across resume; missing-context behavior returns retained outcomes without advancing |
| 7. Review presentation and note scope | Browser seeding fixture; note-aware accessible dialog; per-kind old/new/local diff/context; expanders; keyed DOM row reuse; conflict/dismiss and explicit storage-error UI; note switch/delete closure in both modules; visible help + dedicated `#proposal-announcer` | `notes_proposals.js`, `notes.js`, `notes_blocks.js` (closed listener only), `notes.html`, `notes.css`, `tests/e2e/conftest.py`, `tests/e2e/test_notes.py`, `tests/e2e/README.md` | Non-e2e suite unchanged; focused Playwright review/context/unchanged-focus/note-switch/storage-error tests; mobile viewport and no browser errors |
| 8. Stable actions and bulk review | Configured guarded polling from `#notes-settings`, remove separate mode GET, hidden/mode-off background pause with explicit seed GET, in-flight serialization, dirty query/timeout pre-gate, fixed-snapshot sequential bulk excluding conflicts, reason-gated single stale retry, accepted poll/version adoption, re-enable refresh | `notes_proposals.js`, `notes_blocks.js`, `tests/e2e/test_notes.py` | Playwright request interception and real seed fixtures prove unchanged node/focus/scroll, one POST per duplicate click/revision, dirty/no-responder skip, bulk partial failure, zero background requests while off apart from one explicitly triggered seed, accepted visibility/subsequent save; announcer MutationObserver sees no unchanged-poll chatter |
| 9. Full verification loop | Reconcile all invariants/scenarios to code and tests; independent read-only reviews; fix confirmed gaps without changing scope | Only previously listed files needed for confirmed gaps; `VERIFICATION.md` | Full non-mutating gates below; two independent reviews; invariant/scenario matrix complete |
| 10. Deterministic guard | Full test/type/lint/format/browser gates and final diff audit | No feature changes; fixes only for demonstrated gate failures | All commands below pass; `git diff --check`; no server lifecycle/unrelated files changed |

## Stage Gates and Commands

Use `/workspace/venv/bin` in the container. Run targeted tests at each stage and the complete non-e2e gates at Stages 6, 8, 9, and 10.

```bash
venv/bin/python -m py_compile <touched-python-files>
venv/bin/pytest tests/test_notes_proposals.py tests/test_notes_agent_tools.py --tb=short
venv/bin/pytest tests/test_notes_changes_api.py tests/test_notes_api.py tests/test_notes_revisions.py tests/test_notes_blocks.py tests/test_notes_state.py tests/test_notes_markdown.py --tb=short
venv/bin/pytest tests/test_agent_core.py tests/test_tool_manager.py --tb=short
venv/bin/pytest tests/e2e/test_notes.py -o addopts= -m e2e --tb=short
venv/bin/pytest tests/ --tb=short
venv/bin/ruff check src/ tests/
venv/bin/black --check --target-version py310 src/ tests/
venv/bin/mypy src/
git diff --check
```

Browser tests use the existing isolated ephemeral server and temporary state. Do not test against the live agent or its installed wheel. If Chromium is unavailable, report the browser gate as blocked rather than claiming it passed.

## Verification Coverage

| Requirement cluster | Primary executable coverage |
| ---- | ---- |
| INV-001/004, scenarios 1/16 | Store independence; equal-position sequence; sequence-positioned final order; unchanged poll stability |
| INV-002/011/018, scenarios 10/11 | Existing direct-write/no-op suites; mode version/log unchanged; revision author and block-ID tests |
| INV-003, scenarios 2/3/14 | API snapshots/current context; browser diff, expander, keyboard/mobile presentation |
| INV-005/007/012, scenarios 6/7/8 | Accepted replay; hint mismatch; dependency reasons; stale unrelated version; injected crash recovery |
| INV-006/017, scenario 9 | Explicit outcomes, cap 50, cursor once-per-context, rename/delete/restart |
| INV-008 | Queue ops match accepted revision; existing block poll applies without manual reload |
| INV-009/010, scenarios 5/8 | Keyed node/focus/scroll identity; no duplicate announcements; in-flight duplicate guard |
| INV-013, scenario 4 | Fixed sequential bulk, conflict exclusion, partial failure counts, dirty re-check per item |
| INV-014, scenario 12 | Switch/delete closes and clears sheet; stale response/request cannot target prior slug |
| INV-015 | Count deltas/results announced once; visible per-note help; conflicted included in count |
| INV-016, scenario 13 | Missing vs corrupt/unreadable distinction; 500/tool error; byte preservation; restart recovery |
| Scenario 15 | Dirty target/anchor blocks POST and remains pending with visible save-first explanation |

## Risk Register

- **Cross-file crash window:** document and proposal outcome are separate atomic writes. Mitigate with `applying`, document-first ordering, exact committed-op recovery records, post-commit outcome persistence, and fault tests before queue, after queue, and after outcome. Requeue only same-process missing delivery; after restart the browser refetches document state.
- **Sequence-positioned insert correctness:** outcome pruning must not erase sequence/ledger state. Test individual out-of-order acceptance, same-anchor creation order, moved/deleted siblings, browser-save metadata preservation, and restart.
- **Existing tests encode old semantics:** deliberately replace stale-version-409, delete-on-resolution, and second-accept-404 expectations with the locked contract; never weaken assertions merely to retain tests.
- **Proposal-store lock discipline:** every helper, migration, cursor update, and test direct call must reuse `document_lock`. Detect accidental nested `locked_document` bodies rather than allowing stale-copy overwrites.
- **Mode-only storage:** do not call the normal content commit path for a toggle. Prove version and revision log remain byte/semantically unchanged while metadata persists.
- **Dirty-editor race:** synchronous dirty query is a pre-gate, not distributed locking. Keep server dependency checks and existing apply-time dirty fence; test typing immediately before accept and preserve conflicted user content.
- **Poll/resolution races:** epoch alone handles note changes, not same-note stale polls. Use request sequence and last-resolution sequence; no `innerHTML` list rebuild.
- **Outcome cursor semantics:** the actual conversation context owns per-note cursors in its existing logs. Hidden context must never reach previews, schemas, hooks, kill records, or public parameters; cursor advancement occurs only after successfully rendered read output. Missing context never advances a cursor.
- **Snapshot growth:** pending snapshots are necessary; retain only the latest 50 terminal outcomes. Conversation logs own cursor lifetime, so no identity registry needs eviction. Do not cap or silently prune pending work.
- **XSS/mobile/accessibility:** all note/proposal content uses text nodes or existing sanitized rendering; no payload `innerHTML`. Verify long content, focus trap/restore, expanders, 320px layout, and reduced motion.
- **Accepted-content timing:** trigger the existing pending-change poll after acceptance. Do not directly edit Editor.js or introduce a second operation channel.
- **Legacy proposals:** missing snapshots cannot be reconstructed reliably. Show available payload and require safe revalidation; never fabricate before content or silently accept.

## Explicit Boundaries

- No commit until the user reviews the implementation diff and approves.
- `SPEC.md`, `PLAN.md`, and `VERIFICATION.md` remain untracked; production code/tests must not reference them or their invariant IDs.
- No feature-specific behavior enters unrelated core except generic hidden execution-context propagation owned/registered by notes; no server lifecycle changes.
- No new dependencies, environment variables, public tools, bulk endpoint, note-list badges, or history UI.
- No implementation before the user explicitly says **“Plan locked.”**
