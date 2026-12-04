# Report format

## Candidates JSON schema

```json
{
  "repo": "string",
  "date": "YYYY-MM-DD",
  "candidates": [
    {
      "title": "string",
      "strength": "strong | worth_exploring | speculative",
      "dependency_tag": "in_process | local_substitutable | ports_adapters | mock",
      "files": ["path/to/file.go"],
      "problem": "one sentence",
      "solution": "one sentence",
      "before": "mermaid graph or SVG source",
      "after": "mermaid graph or SVG source",
      "adr": "optional: one sentence naming a load-bearing rejection",
      "wins": ["max 6 words each"]
    }
  ],
  "top_recommendation": "candidate title or null"
}
```

Required per candidate: title, strength, dependency_tag, files, problem,
solution, before, after. Everything else optional.

## HTML report scaffold

One self-contained HTML file. Tailwind and Mermaid loaded from CDN in the
browser only. No scripts of our own run inside the report.

- Header: repo, date, legend (solid box = module, dashed line = seam,
  red arrow = leakage, thick dark box = deep module). No intro prose.
- Each candidate is an `<article>`: title, badge row (strength color:
  strong = emerald, worth_exploring = amber, speculative = slate), files in
  monospace, before/after diagrams side by side, problem, solution, wins
  bullets, optional ADR callout.
- Last: Top recommendation card with a one-sentence why and an anchor link.
