#!/usr/bin/env python3
"""Rank file churn to seed the explore mode scope.

Read-only: git log --numstat over the recent history. Never fetches.
"""

import argparse
import json
import subprocess
import sys
from collections import defaultdict


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=".", help="path to the git repo")
    parser.add_argument("--commits", type=int, default=300, help="how many recent commits to scan")
    parser.add_argument("--since", help="alternative cutoff date YYYY-MM-DD")
    args = parser.parse_args()

    rev = f"--max-count={args.commits}" if not args.since else f"--since={args.since}"

    result = subprocess.run(
        ["git", "-C", args.repo, "log", rev, "--numstat", "--format=%H"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        print(f"git log failed: {result.stderr.strip()}", file=sys.stderr)
        sys.exit(2)

    stats = defaultdict(lambda: {"commits": 0, "adds": 0, "dels": 0})
    commits_seen = 0
    in_commit = False
    for line in result.stdout.splitlines():
        if line.strip() and len(line.split()) == 1 and not line[0].isdigit():
            commits_seen += 1
            in_commit = True
            continue
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        adds, dels, path = parts
        if path.endswith(("/", ".lock")):
            continue
        entry = stats[path]
        entry["commits"] += 1
        entry["adds"] += 0 if adds == "-" else int(adds)
        entry["dels"] += 0 if dels == "-" else int(dels)

    paths = sorted(
        ({"path": p, **s} for p, s in stats.items()),
        key=lambda e: (e["commits"], e["adds"] + e["dels"]),
        reverse=True,
    )[:30]

    print(
        json.dumps(
            {"paths": paths, "truncated": len(stats) > 30, "commits_scanned": commits_seen},
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
