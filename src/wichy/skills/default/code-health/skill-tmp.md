---
name: code-health
description: >
  Assesses code quality at three scales: reviews a diff since a fixed point
  on two axes (Standards, Spec), explores a codebase for shallow modules and
  deepening candidates, or deepens one chosen module. Use when the user asks
  to review a branch/PR/"since X", asks where the architecture hurts, why
  code is hard to test, where a seam belongs, or wants to reshape a module
  before refactoring.
safe_scripts: [gate_diff.py, hotspots.py, render_report.py]
metadata:
  tags: [engineering, code-review, architecture, refactoring, design]
---

# code-health

Three modes, one escalation path. Review catches defects in a diff. Explore
finds architecture problems across the codebase. Deepen reshapes one module.
Escalation is one-way and user-confirmed, never automatic.

## Workflow

### Step 0: Route

Pick the mode from the request:

| User wants | Mode |
| --- | --- |
| Review a branch, PR, or "since X" | review |
| Where does the architecture hurt / what is hard to test | explore |
| Deepen / reshape one named module | deepen |

If ambiguous, ask once, in plain text.

### Step 1 (review): gate the diff

Run `./scripts/gate_diff.py --repo . --fixed-point REF`.

The fixed point is whatever the user names: commit SHA, branch, tag, main,
HEAD~5. If the user gave none, ask. Exit 2 = bad ref, 3 = empty diff: stop
and report, do not retry with sub-agents.

Then locate sources:

- Spec: issue refs in commits (`#123`, `Closes #45`, `!67`) -> user-passed
  path -> files under `docs/`, `specs/`. If none found, note "no spec
  available" and skip the Spec axis.
- Standards: `CODING_STANDARDS.md` or `CONTRIBUTING.md` if present, plus
  other repo standards docs. Repo rules override the smell baseline in
  `references/review-axes.md`.

Issue two parallel Task(general-purpose) sub-agents in one message. Each gets:
the diff command (`git diff <fixed-point>...HEAD`, three-dot), the commit
list from the gate output, and its axis material. The Standards sub-agent
gets the standards file list plus the 12-smell baseline from
`references/review-axes.md` pasted in full. The Spec sub-agent gets the spec
text. Both briefs cap output at 400 words.

Aggregate verbatim under `## Standards` and `## Spec`. Do NOT merge or
rerank findings across axes. End with a one-line summary: total findings per
axis and the worst issue within each axis. No edits are made in review mode.

### Step 2 (explore): find candidates

Scope: the user's direction, else run
`./scripts/hotspots.py --repo .` and scope to the churn-heavy paths.
Read `GLOSSARY.md` and `docs/adr/` if they exist.

Send one or two parallel Task(Explore) sub-agents with distinct lenses:
testability, seam leakage. Each looks for shallow modules, missing locality,
untestable interfaces. Apply the deletion test from
`references/vocabulary.md`: a good module's deletion should concentrate
complexity, not remove it.

Collect candidates, each with: title, files (monospace list), one-sentence
problem, one-sentence solution, dependency tag from
`references/deepening.md` (in-process, local-substitutable,
ports-adapters, mock), strength badge (Strong / Worth exploring /
Speculative), and before/after diagram source (Mermaid or SVG, one pair).

Write the candidates JSON per `references/report-format.md` and run
`./scripts/render_report.py --candidates candidates.json`. Report the
absolute path of the HTML file.

Then STOP. Do NOT propose interfaces yet. Ask: which candidate to deepen?

### Step 3 (deepen): reshape one module

For the chosen candidate only:

1. Classify its dependencies per `references/deepening.md`.
2. Frame constraints and a code sketch for the user.
3. Issue three parallel Task(general-purpose) sub-agents, each producing a
   radically different interface under one constraint: minimal entry points;
   maximum flexibility; common-caller-first.
4. Present the three designs, compare on depth, locality, seam placement.
5. Give an opinionated recommendation. Wait for user approval.
6. Only after approval: edit, small single-candidate diffs. Tests follow
   "replace, don't layer": delete old interface-level tests, write tests
   at the new interface asserting observable outcomes.

Offer an ADR entry only for load-bearing rejected designs.

## Gates

1. Gate the diff before any sub-agent (Step 1).
2. No edits until the deepen plan is approved by the user.
3. Review axes are never merged or reranked.
4. Report precedes interface proposals.
5. Evidence or drop: every finding cites `path:line` plus a short quote, or
   it is dropped.

## Available Scripts

### gate_diff.py

**Description:** Resolves and validates the review fixed point; emits diff
stats for sub-agent briefs. Read-only.

**Usage:** `./scripts/gate_diff.py --repo . --fixed-point REF`

**Arguments:**
- `--repo`: path to the git repo, default `.`
- `--fixed-point`: ref to compare against, required

Exit codes: 2 bad ref, 3 empty diff, 1 usage. Output: JSON on stdout.

### hotspots.py

**Description:** Ranks file churn to seed explore scope. Read-only.

**Usage:** `./scripts/hotspots.py --repo . [--commits N] [--since DATE]`

**Arguments:**
- `--repo`: path to the git repo, default `.`
- `--commits`: how many recent commits to scan, default 300
- `--since`: alternative cutoff date (YYYY-MM-DD)

Output: JSON on stdout, `{paths: [{path, commits, adds, dels}], truncated}`.

### render_report.py

**Description:** Validates a candidates JSON file and renders the
self-contained HTML report. Writes outside the repo unless `--force`.

**Usage:** `./scripts/render_report.py --candidates candidates.json [--out PATH] [--check] [--open]`

**Arguments:**
- `--candidates`: path to the candidates JSON file, required
- `--out`: output path, defaults to a temp file
- `--check`: only validate the JSON, report schema errors, exit 4 on error
- `--open`: open the report in a browser after rendering
- `--force`: required to allow an output path inside the git worktree

## Notes

> Vocabulary: use `module`, `interface`, `implementation`, `depth`,
> `seam`, `adapter`, `leverage`, `locality` exactly. Do not substitute
> "component", "service", "API", or "boundary". Definitions in
> `references/vocabulary.md`.

> All three scripts are read-only and offline. The HTML report loads
> Tailwind and Mermaid from CDN in the browser only; the scripts never
> fetch anything.
