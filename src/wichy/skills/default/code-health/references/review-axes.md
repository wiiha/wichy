# Review axes

Two axes, deliberately separate: code can pass one and fail the other.
Reporting them separately stops one axis from masking the other.

## Standards axis

Does the code conform to this repo's documented coding standards?

Source priority: repo standards docs (`CODING_STANDARDS.md`,
`CONTRIBUTING.md`, other named docs) override the smell baseline. The repo
rules win. Tooling-enforced items (linters, formatters) are skipped: no
point reviewing what a machine already gates.

## Smell baseline (paste verbatim into the Standards sub-agent)

1. Mysterious Name
2. Duplicated Code
3. Long Function
4. Long Parameter List
5. Global Data
6. Mutable Data
7. Divergent Change
8. Shotgun Surgery
9. Feature Envy
10. Primitive Obsession
11. Refused Bequest
12. Comments-as-Deodorant

Every finding is a judgement call. Cite `path:line` plus a short quote.

## Spec axis

Does the code faithfully implement the originating issue or spec?

Spec discovery order:

1. Issue refs in commit messages (`#123`, `Closes #45`, `!67`).
2. A path the user provides.
3. Files under `docs/`, `specs/`.

If no spec exists: skip the axis and note "no spec available".

## Aggregation rules

- Reports are presented verbatim or lightly cleaned, under `## Standards`
  and `## Spec`.
- Do not merge findings. Do not rerank across axes.
- One-line summary: total findings per axis, and the worst issue within
  each axis. Never a cross-axis winner.
