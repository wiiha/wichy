#!/usr/bin/env python3
"""Gate the review fixed point and emit diff stats for sub-agent briefs.

Read-only: runs git rev-parse, merge-base, diff --numstat, log --oneline.
Never fetches, never writes to the repo.
"""

import argparse
import json
import subprocess
import sys


def run_git(repo: str, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", repo, *args],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        print(f"git {' '.join(args)} failed: {result.stderr.strip()}", file=sys.stderr)
        sys.exit(2)
    return result.stdout


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=".", help="path to the git repo")
    parser.add_argument("--fixed-point", required=True, help="ref to compare against")
    args = parser.parse_args()

    # Verify the fixed point resolves before anything else.
    fp_check = subprocess.run(
        [
            "git",
            "-C",
            args.repo,
            "rev-parse",
            "--verify",
            "--end-of-options",
            args.fixed_point + "^{commit}",
        ],
        capture_output=True,
        text=True,
    )
    if fp_check.returncode != 0:
        print(f"bad ref: {args.fixed_point}", file=sys.stderr)
        sys.exit(2)
    fixed_sha = fp_check.stdout.strip()

    head = run_git(args.repo, "rev-parse", "HEAD")
    merge_base = run_git(args.repo, "merge-base", args.fixed_point, "HEAD")

    numstat = run_git(args.repo, "diff", "--numstat", f"{args.fixed_point}...HEAD")
    files = []
    total_adds = total_dels = 0
    for line in numstat.splitlines():
        if not line.strip():
            continue
        adds, dels, path = line.split("\t", 2)
        adds = 0 if adds == "-" else int(adds)
        dels = 0 if dels == "-" else int(dels)
        files.append({"path": path, "adds": adds, "dels": dels})
        total_adds += adds
        total_dels += dels

    if not files:
        print("empty diff", file=sys.stderr)
        sys.exit(3)

    log = run_git(args.repo, "log", "--oneline", f"{args.fixed_point}..HEAD")
    commits = [l for l in log.splitlines() if l.strip()]

    print(
        json.dumps(
            {
                "ok": True,
                "fixed_point": args.fixed_point,
                "sha": fixed_sha,
                "merge_base": merge_base.strip(),
                "head": head.strip(),
                "commits": commits,
                "files": files,
                "totals": {"adds": total_adds, "dels": total_dels},
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
