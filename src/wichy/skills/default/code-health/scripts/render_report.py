#!/usr/bin/env python3
"""Validate a candidates JSON file and render the self-contained HTML report.

Read-only for the repo: refuses to write inside a git worktree without
--force. No network: CDN assets load in the browser only.
"""

import argparse
import datetime
import json
import subprocess
import sys
import tempfile
from html import escape
from pathlib import Path

STRENGTH_CLASSES = {
    "strong": "bg-emerald-100 text-emerald-800",
    "worth_exploring": "bg-amber-100 text-amber-800",
    "speculative": "bg-slate-100 text-slate-800",
}
DEP_LABELS = {
    "in_process": "in-process",
    "local_substitutable": "local-substitutable",
    "ports_adapters": "ports & adapters",
    "mock": "mock",
}
REQUIRED = [
    "title",
    "strength",
    "dependency_tag",
    "files",
    "problem",
    "solution",
    "before",
    "after",
]


def validate(data: dict) -> list[str]:
    errors = []
    candidates = data.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        errors.append("candidates: missing or empty list")
        return errors
    for i, c in enumerate(candidates):
        for field in REQUIRED:
            if field not in c or c[field] in (None, "", []):
                errors.append(f"candidates[{i}].{field}: missing or empty")
        if c.get("strength") not in STRENGTH_CLASSES:
            errors.append(f"candidates[{i}].strength: must be one of {sorted(STRENGTH_CLASSES)}")
        if c.get("dependency_tag") not in DEP_LABELS:
            errors.append(f"candidates[{i}].dependency_tag: must be one of {sorted(DEP_LABELS)}")
    return errors


def mermaid_block(source: str) -> str:
    if "```mermaid" in source:
        inner = source.split("```mermaid")[1].split("```")[0].strip()
    else:
        inner = escape(source.strip())
    return (
        '<pre class="mermaid bg-slate-50 rounded p-3 text-xs overflow-x-auto">'
        f"{escape(inner)}"
        "</pre>"
    )


def render(data: dict) -> str:
    cards = []
    for c in data["candidates"]:
        strength = escape(c["strength"])
        badge = STRENGTH_CLASSES[c["strength"]]
        dep = DEP_LABELS[c["dependency_tag"]]
        files = "".join(f"<code>{escape(f)}</code><br>" for f in c.get("files", []))
        wins = "".join(f"<li>{escape(w)}</li>" for w in c.get("wins", []))
        adr = ""
        if c.get("adr"):
            adr = (
                '<div class="mt-2 text-xs border-l-2 border-slate-400 pl-2 italic">'
                f"ADR: {escape(c['adr'])}</div>"
            )
        cards.append(
            f"""<article id="c{len(cards)}" class="border rounded-lg p-4 mb-4 bg-white shadow-sm">
  <h2 class="text-lg font-bold">{escape(c['title'])}</h2>
  <div class="mt-1 flex gap-2 text-xs">
    <span class="px-2 py-0.5 rounded {badge}">{strength}</span>
    <span class="px-2 py-0.5 rounded bg-slate-100 text-slate-700">{escape(dep)}</span>
  </div>
  <div class="mt-2 font-mono text-xs text-slate-600">{files}</div>
  <div class="mt-3 grid grid-cols-2 gap-4">
    <div><h3 class="text-xs font-semibold mb-1">Before</h3>{mermaid_block(c['before'])}</div>
    <div><h3 class="text-xs font-semibold mb-1">After</h3>{mermaid_block(c['after'])}</div>
  </div>
  <p class="mt-3 text-sm"><strong>Problem:</strong> {escape(c['problem'])}</p>
  <p class="mt-1 text-sm"><strong>Solution:</strong> {escape(c['solution'])}</p>
  <ul class="mt-2 list-disc pl-5 text-sm">{wins}</ul>
  {adr}
</article>"""
        )

    top = ""
    if data.get("top_recommendation"):
        top = f"""<div class="border-2 border-slate-900 rounded-lg p-4 mb-4 bg-white">
  <h2 class="text-lg font-bold">Top recommendation: {escape(data['top_recommendation'])}</h2>
</div>"""

    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>code-health report</title>
<script src="https://cdn.tailwindcss.com"></script>
<script type="module">import mermaid from 'https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.esm.min.mjs'; mermaid.initialize({{startOnLoad: true}});</script>
</head>
<body class="bg-slate-100 max-w-4xl mx-auto p-6">
<h1 class="text-xl font-bold">{escape(data.get('repo', 'repo'))} - code-health {escape(data.get('date', ''))}</h1>
<p class="text-xs text-slate-600 mt-1">solid box = module, dashed line = seam, red arrow = leakage, thick dark box = deep module</p>
{top}
{''.join(cards)}
</body></html>"""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidates", required=True, help="path to candidates JSON")
    parser.add_argument("--out", help="output path, defaults to a temp file")
    parser.add_argument("--check", action="store_true", help="validate only, no render")
    parser.add_argument("--open", action="store_true", help="open the report in a browser")
    parser.add_argument("--force", action="store_true", help="allow writing inside a git worktree")
    args = parser.parse_args()

    try:
        data = json.loads(Path(args.candidates).read_text())
    except (OSError, json.JSONDecodeError) as exc:
        print(f"cannot read candidates JSON: {exc}", file=sys.stderr)
        sys.exit(4)

    errors = validate(data)
    if errors:
        for e in errors:
            print(f"schema error: {e}", file=sys.stderr)
        sys.exit(4)
    if args.check:
        print(json.dumps({"ok": True, "candidates": len(data["candidates"])}))
        return

    out_path = Path(args.out) if args.out else Path(tempfile.gettempdir()) / (
        "code-health-report-" + datetime.datetime.now().strftime("%Y%m%d-%H%M%S") + ".html"
    )
    if not args.force:
        worktree = subprocess.run(
            ["git", "-C", str(out_path.parent), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
        )
        if worktree.returncode == 0:
            print("refusing to write inside a git worktree; use --force", file=sys.stderr)
            sys.exit(1)

    out_path.write_text(render(data))
    print(json.dumps({"path": str(out_path.resolve()), "candidates": len(data["candidates"])}))

    if args.open:
        import webbrowser

        webbrowser.open(f"file://{out_path.resolve()}")


if __name__ == "__main__":
    main()
