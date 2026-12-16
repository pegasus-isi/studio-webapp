#!/usr/bin/env python3
"""Turn a walk's report/results.json into the page someone reads in the morning.

    summarize.py <report-dir>  ->  <report-dir>/summary.md, and prints it

Failures first, each with what the page showed and the requests that failed
under it, then the soft findings (4xx, console errors) that failed nothing but
are worth a look. Stdlib only.
"""

from __future__ import annotations

import json
import os
import re
import sys

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _tests(suite: dict, path: tuple[str, ...] = ()):
    for spec in suite.get("specs", []):
        for t in spec["tests"]:
            yield " › ".join((*path, spec["title"])), t
    for child in suite.get("suites", []):
        yield from _tests(child, (*path, child["title"]) if child.get("title") else path)


def summarize(report_dir: str) -> tuple[str, int]:
    with open(os.path.join(report_dir, "results.json")) as f:
        data = json.load(f)

    def _read(name: str) -> str:
        try:
            with open(os.path.join(report_dir, name)) as f:
                return f.read().strip()
        except OSError:
            return ""

    passed: list[str] = []
    failed: list[tuple[str, str, list[dict]]] = []
    skipped: list[tuple[str, str]] = []
    soft: dict[str, set[str]] = {}
    for top in data.get("suites", []):
        for name, t in _tests(top):
            name = name.removeprefix("walk.spec.ts › ")
            result = t["results"][-1] if t["results"] else {"status": "skipped"}
            notes = t.get("annotations", [])
            if result["status"] == "passed":
                passed.append(name)
            elif result["status"] == "skipped":
                why = next((a.get("description", "") for a in notes if a["type"] == "skip"), "")
                skipped.append((name, why))
            else:
                msg = _ANSI.sub("", (result.get("error") or {}).get("message", ""))
                failed.append((name, msg.strip(), notes))
            for a in notes:
                if a["type"] in ("client error", "console error"):
                    soft.setdefault(a["type"], set()).add(a.get("description", ""))

    out = [f"# Studio walk — {_read('image.txt') or 'unknown image'}", ""]
    out.append(f"- Image id: `{_read('image-digest.txt') or 'unknown'}`")
    out.append(f"- Started: {data.get('stats', {}).get('startTime', 'unknown')}")
    out.append(f"- **{len(failed)} failed**, {len(passed)} passed, {len(skipped)} skipped")
    out.append("")
    if failed:
        out.append("## Failed")
        for name, msg, notes in failed:
            out.append(f"### {name}")
            first = "\n".join(msg.splitlines()[:12])
            out.append("```\n" + first + "\n```")
            hard = sorted(
                {a.get("description", "") for a in notes
                 if a["type"] in ("server error", "uncaught exception")}
            )
            if hard:
                out.append("Under it:")
                out.extend(f"- `{h}`" for h in hard)
            out.append("")
    for kind, items in sorted(soft.items()):
        out.append(f"## Not failing, worth a look: {kind}")
        out.extend(f"- `{i}`" for i in sorted(items))
        out.append("")
    if skipped:
        out.append("## Skipped")
        out.extend(f"- {n}: {w}" for n, w in skipped)
        out.append("")
    text = "\n".join(out)
    with open(os.path.join(report_dir, "summary.md"), "w") as f:
        f.write(text + "\n")
    return text, len(failed)


if __name__ == "__main__":
    text, n_failed = summarize(sys.argv[1])
    print(text)
    sys.exit(1 if n_failed else 0)
