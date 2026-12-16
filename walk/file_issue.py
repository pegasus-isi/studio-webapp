#!/usr/bin/env python3
"""Tell GitHub what the morning walk found, one open issue per image.

    file_issue.py <report-dir> --tag main [--repo owner/name] [--dry-run]

A failing walk opens "Daily walk: the :<tag> image is failing", or, when that
issue is already open, adds the day's summary as a comment, so a failure that
lasts a week is one issue with seven dated comments rather than seven issues.
A passing walk closes the issue with a note. Nothing is filed for a walk that
passes with no issue open.

The token comes from $GITHUB_TOKEN or the file $WALK_GITHUB_TOKEN_FILE
(default ~/studio-walk/.github-token, which should be 0600). It needs issue
read/write on the one repository and nothing else. Without a token this says
so and exits 0: a missing credential must not turn every walk red.

Stdlib only, because the host that runs the walk has no gh.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.github.com"
# GitHub refuses a body over 65536 characters; leave room for the framing.
_BODY_LIMIT = 60_000


def _token() -> str | None:
    if os.environ.get("GITHUB_TOKEN"):
        return os.environ["GITHUB_TOKEN"].strip()
    path = os.environ.get(
        "WALK_GITHUB_TOKEN_FILE", os.path.expanduser("~/studio-walk/.github-token")
    )
    try:
        with open(path) as f:
            return f.read().strip() or None
    except OSError:
        return None


def _call(token: str, method: str, path: str, payload: dict | None = None) -> dict:
    req = urllib.request.Request(
        API + path,
        method=method,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "studio-walk",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def _open_issue(token: str, repo: str, title: str) -> dict | None:
    """The open issue with exactly this title, if there is one. Listed rather
    than searched: the search index lags by minutes, and a walk that re-runs
    inside that window would open a second issue."""
    for page in range(1, 6):
        issues = _call(
            token, "GET", f"/repos/{repo}/issues?state=open&per_page=100&page={page}"
        )
        for issue in issues:
            if "pull_request" not in issue and issue["title"] == title:
                return issue
        if len(issues) < 100:
            break
    return None


def _clip(text: str) -> str:
    if len(text) <= _BODY_LIMIT:
        return text
    return text[:_BODY_LIMIT] + "\n\n(cut here; the full summary is on the host)\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("report_dir")
    ap.add_argument("--tag", required=True, help="image tag walked, e.g. main")
    ap.add_argument("--repo", default="pegasus-isi/studio-webapp")
    ap.add_argument("--dry-run", action="store_true", help="print, send nothing")
    args = ap.parse_args()

    with open(os.path.join(args.report_dir, "summary.md")) as f:
        summary = f.read()
    with open(os.path.join(args.report_dir, "results.json")) as f:
        stats = json.load(f).get("stats", {})
    # "unexpected" is Playwright's count of tests that did not do what they
    # were expected to: the failures and the timeouts.
    failed = int(stats.get("unexpected", 0))
    host = os.uname().nodename
    where = f"Report on `{host}`: `{os.path.abspath(args.report_dir)}`"
    title = f"Daily walk: the :{args.tag} image is failing"

    token = _token()
    if not token and not args.dry_run:
        print("file_issue: no GitHub token, nothing filed", file=sys.stderr)
        return 0

    try:
        existing = None if args.dry_run else _open_issue(token, args.repo, title)
        if failed:
            body = _clip(f"{summary}\n\n{where}\n")
            if args.dry_run:
                print(f"would open or comment on: {title}\n\n{body}")
            elif existing:
                _call(token, "POST", f"/repos/{args.repo}/issues/{existing['number']}/comments",
                      {"body": body})
                print(f"file_issue: commented on #{existing['number']}")
            else:
                intro = (
                    "The morning walk of the Studio GUI found failures in "
                    f"`ghcr.io/{args.repo}:{args.tag}`. Each later walk that still "
                    "fails adds a comment here; the first walk that passes closes "
                    "this issue.\n\n"
                )
                made = _call(token, "POST", f"/repos/{args.repo}/issues",
                             {"title": title, "body": _clip(intro + body)})
                print(f"file_issue: opened #{made['number']}")
        elif existing:
            _call(token, "POST", f"/repos/{args.repo}/issues/{existing['number']}/comments",
                  {"body": f"The walk of `:{args.tag}` passes again.\n\n{where}\n"})
            _call(token, "PATCH", f"/repos/{args.repo}/issues/{existing['number']}",
                  {"state": "closed", "state_reason": "completed"})
            print(f"file_issue: closed #{existing['number']}")
        elif args.dry_run:
            print(f"walk of :{args.tag} passed; nothing to file")
    except (urllib.error.URLError, KeyError, ValueError) as exc:
        # Filing is a courtesy on top of the report. GitHub being down, or a
        # token that expired, is reported and does not change the walk's exit.
        print(f"file_issue: could not reach GitHub: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
