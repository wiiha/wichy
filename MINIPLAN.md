# Proposal Mode: Reduced-Scope Finish

**Decision:** Cut scope now. Finish only safeguards required to avoid lost work or contradictory editor state. Do not restart the full Stage 8-10 plan. No new architecture, bulk actions, polling optimizations, visual polish, or broad refactors.

## Parallel workstreams

### Agent A: Duplicate-action protection

**Own:** `src/wichy/static/notes_proposals.js`, focused additions to `tests/e2e/test_notes.py`.

- Serialize accept/reject/dismiss actions per proposal and globally while one action is in flight.
- Disable affected controls immediately and restore them in `finally`.
- Ignore duplicate clicks. Preserve existing API idempotency and error handling.
- Do not add bulk actions, polling changes, or dirty-editor logic.

**Gate:** Browser test holds one response pending, proves a second click sends no request, then proves controls recover on success and failure.

### Agent B: Dirty-editor acceptance safeguard

**Own:** `src/wichy/static/notes_blocks.js`, `src/wichy/templates/notes.html` only if an existing status element is insufficient.

- Add a read-only responder for the current proposal target's dirty state. Keep editor ownership here.
- Do not change save, version, conflict, apply, or acknowledgment behavior.

**Gate:** Focused browser/unit harness proves clean and dirty target responses without changing editor content.

### Agent C: Accepted-content and version adoption

**Own:** `src/wichy/static/notes_proposals.js` only after coordinating with Agent A; `tests/e2e/test_notes.py` accepted-sync tests.

- After acceptance, adopt the response version and let the existing editor pending-change path apply/ack accepted content.
- Do not reconstruct the editor or create a second update mechanism.
- Keep proposal responses and editor state consistent.

**Gate:** Browser accept shows the accepted block in the open editor and a subsequent save uses the accepted version without a stale 409.

## Integration, not a new feature phase

**Manager:** Resolve file overlap sequentially: A then B then C. Run only:

```bash
PLAYWRIGHT_BROWSERS_PATH=/home/wichy/.cache/ms-playwright \
  venv/bin/python -m pytest tests/e2e/test_notes.py -o addopts= -m e2e -q
venv/bin/python -m pytest tests/test_agent_core.py tests/test_tool_manager.py \
  tests/test_notes_agent_tools.py tests/test_notes_changes_api.py \
  tests/test_notes_proposals.py tests/test_notes_api.py tests/test_notes_revisions.py \
  tests/test_notes_blocks.py tests/test_notes_state.py tests/test_notes_markdown.py -q
venv/bin/mypy src/wichy/
node --check src/wichy/static/notes_proposals.js
node --check src/wichy/static/notes.js
node --check src/wichy/static/notes_blocks.js
git diff --check
```

Present the resulting diff for user review. Commit only with explicit approval. Keep `SPEC.md`, `PLAN.md`, and this file untracked.

## Explicitly deferred

Bulk accept/reject, polling-frequency/hidden-tab optimizations, aggregate counters, more viewport/test matrices, additional review rounds, visual refinements, and architectural cleanup.
