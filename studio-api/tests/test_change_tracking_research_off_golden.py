"""Research mode OFF must be change tracking v1, byte for byte.

This is the research-off half of the replay test (plan §3.1 item 10). It
deliberately imports nothing research-only, so it runs against the v1 commit
(1721619) and must keep passing after the research instrument is merged:

- the same scripted session (files-API creates + edits, an out-of-band file, a
  notebook-cell ingest attempt, a rename, a restore) produces exactly the
  commit trees, commit messages/trailers, author/committer identities and
  ``file_changes`` rows (minus commit sha and timestamp) recorded in
  ``tests/fixtures/research/off_golden.json``;
- nothing is written under ``~/.studio/research``;
- ``/api/research/ingest`` stores nothing (404 on v1, 204 once the router
  exists);
- the v1 timing defaults hold: ``quiet_s() == 1.5`` and ``_next_job`` folds
  queued batches of one project.

The module name starts with ``test_change_tracking_research`` so conftest's
``_research_off`` leaves the environment alone; this test therefore sets
``STUDIO_RESEARCH_MODE=0`` itself and clears the STUDY_* variables, which is
what a default deployment looks like.

Regenerate the golden (only when v1 behaviour is meant to change):

    cd studio-api && STUDIO_REGEN_OFF_GOLDEN=1 python -m pytest -q -p no:cacheprovider \\
        tests/test_change_tracking_research_off_golden.py

It was generated against a checkout of 1721619 (``git worktree add <dir>
1721619``) and must never be regenerated from a research-mode build just to
make a diff go away.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from tests.test_change_tracking_integration import (  # noqa: F401  (fixture import)
    _tracker,
    api_write,
    bootstrap,
    changes,
    flush,
    git,
    project_dir,
    rows_for,
    settle,
    shadow_repo,
    tracking,

)

GOLDEN = Path(__file__).resolve().parent / "fixtures" / "research" / "off_golden.json"
REGEN_CMD = (
    "cd studio-api && STUDIO_REGEN_OFF_GOLDEN=1 python -m pytest -q -p no:cacheprovider "
    "tests/test_change_tracking_research_off_golden.py  "
    "(against a `git worktree add <dir> 1721619` checkout of v1)"
)

PID = "lab1"
MAIN_V1 = "".join(f"print('step {i}')\n" for i in range(12))
MAIN_V2 = MAIN_V1 + "print('edited by the user')\n"
UTIL_V1 = "def helper(x):\n    return x * 2\n" + "# padding line\n" * 10
UTIL_V2 = UTIL_V1 + "def other():\n    return 3\n"


@pytest.fixture
def research_env_off(monkeypatch):
    monkeypatch.setenv("STUDIO_RESEARCH_MODE", "0")
    for var in ("STUDY_SALT", "STUDY_PARTICIPANT_ID", "STUDY_EXPORT_KEY",
                "STUDIO_RESEARCH_QUIET_S", "STUDIO_RESEARCH_ATTRIBUTION_GRACE_S"):
        monkeypatch.delenv(var, raising=False)
    # A realistic raw username: research off must not care about it at all.
    monkeypatch.setenv("JUPYTERHUB_USER", "alice-rawname")


# --------------------------------------------------------------------------- snapshot


def _git_dir_args(c, pid: str) -> list[str]:
    return ["--git-dir", str(shadow_repo(c, pid)), "-c", "safe.directory=*"]


def _snapshot(c, pid: str) -> dict[str, Any]:
    """Everything about the shadow history that is not a sha of a commit or a
    timestamp: per commit (oldest first) the message, identities, tree and the
    file_changes rows that point at it."""
    args = _git_dir_args(c, pid)
    raw = git(None, *args, "log", "--reverse", "--format=%H%x1f%an%x1f%ae%x1f%cn%x1f%ce%x1f%T%x1f%B%x1e")
    commits: list[dict[str, Any]] = []
    sha_index: dict[str, int] = {}
    for rec in raw.split("\x1e"):
        rec = rec.strip("\n")
        if not rec:
            continue
        sha, an, ae, cn, ce, tree_sha, body = rec.split("\x1f")
        tree = []
        for line in git(None, *args, "ls-tree", "-r", sha).splitlines():
            meta, path = line.split("\t", 1)
            mode, kind, obj = meta.split()
            tree.append([mode, kind, obj, path])
        sha_index[sha] = len(commits)
        commits.append({
            "author": [an, ae],
            "committer": [cn, ce],
            "message": body,
            "tree_sha": tree_sha,
            "tree": tree,
            "rows": [],
        })
    for row in changes(c, pid, limit=500):
        idx = sha_index.get(row["commit_sha"])
        assert idx is not None, f"file_changes row for an unknown commit: {row}"
        commits[idx]["rows"].append({
            k: row.get(k) for k in ("project_id", "change_type", "path", "old_path",
                                     "actor", "actor_source", "session_id", "bytes")
        })
    for cm in commits:
        cm["rows"].sort(key=lambda r: (r["path"], r["change_type"]))
    return {"commits": commits}


# --------------------------------------------------------------------------- the script


def _ingest_attempt(c) -> int:
    """A notebook-cell report as the Jupyter side would send it. On v1 the
    route does not exist (404); with the research router it must be accepted
    and dropped (204) because research mode is off. Either way: no event."""
    body = {"events": [{
        "type": "Run.Program", "kind": "notebook-cell",
        "ts_ms": int(time.time() * 1000), "started_ms": int(time.time() * 1000) - 40,
        "msg_id": "msg-off-1", "kernel_id": "k1", "cell_id": "cell-1",
        "execution_count": 1, "status": "error",
        "notebook_path": str(project_dir(c, PID) / "analysis.ipynb"),
        "code": "open('/home/alice-rawname/x')", "ename": "FileNotFoundError",
        "evalue": "nope",
    }]}
    return c.post("/api/research/ingest", json=body).status_code


def _run_script(c) -> None:
    proj = project_dir(c, PID)

    # 1. files API: create, then edit main.py (user/explicit).
    bootstrap(c, PID, "main.py", MAIN_V1)
    api_write(c, PID, "main.py", MAIN_V2)
    settle(c, PID, lambda: [r for r in rows_for(c, PID, "main.py")
                            if r["change_type"] == "modify"])

    # 2. files API: util.py created and edited (user/explicit). The edit goes
    #    through the API too: an out-of-band write to a path the API wrote a
    #    moment ago is attributed by the claim grace (5 s), which would make
    #    the golden depend on how fast this machine is.
    api_write(c, PID, "util.py", UTIL_V1)
    settle(c, PID, lambda: rows_for(c, PID, "util.py"))
    api_write(c, PID, "util.py", UTIL_V2)
    settle(c, PID, lambda: [r for r in rows_for(c, PID, "util.py")
                            if r["change_type"] == "modify"])

    # 2b. an out-of-band file no claim ever covered (unknown/none).
    (proj / "notes.txt").write_text("scratch notes, written outside Studio\n")
    settle(c, PID, lambda: rows_for(c, PID, "notes.txt"))

    # 3. a notebook cell execution reported to the research ingest endpoint.
    status = _ingest_attempt(c)
    # openapi() rather than app.routes: included routers appear there as
    # router objects with no .path of their own.
    if "/api/research/ingest" in c.app.openapi().get("paths", {}):
        assert status == 204, status
    else:
        assert status == 404, status

    # 4. rename main.py -> app.py outside Studio (unknown/none).
    os.rename(proj / "main.py", proj / "app.py")
    settle(c, PID, lambda: [r for r in rows_for(c, PID, "app.py")
                            if r["change_type"] == "rename"])

    # 5. restore util.py to its create commit (user/explicit modify).
    create_sha = next(r["commit_sha"] for r in rows_for(c, PID, "util.py")
                      if r["change_type"] == "create")
    r = c.post(f"/api/history/{PID}/restore", json={"path": "util.py", "rev": create_sha})
    assert r.status_code == 200, r.text
    assert (proj / "util.py").read_text() == UTIL_V1
    settle(c, PID, lambda: len([x for x in rows_for(c, PID, "util.py")
                                if x["change_type"] == "modify"]) >= 2)
    flush(c, PID)


# --------------------------------------------------------------------------- tests


def test_research_off_matches_v1_golden(tracking, research_env_off):
    with tracking.client() as c:
        assert _tracker().running
        _run_script(c)
        snap = _snapshot(c, PID)

        # Nothing research-shaped on disk, ever.
        assert not (tracking.home / ".studio" / "research").exists()
        flat = json.dumps(snap)
        assert "Studio-Observed-Ms" not in flat

    if os.environ.get("STUDIO_REGEN_OFF_GOLDEN") == "1":
        GOLDEN.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN.write_text(json.dumps({
            "_comment": "Research-off golden: change tracking v1 (1721619) output for the "
                        "scripted session in test_change_tracking_research_off_golden.py. "
                        "Commit shas and timestamps are excluded; blob/tree shas are content "
                        "hashes and must match exactly.",
            "_regenerate": REGEN_CMD,
            **snap,
        }, indent=2, sort_keys=True) + "\n")
        pytest.skip(f"regenerated {GOLDEN}")

    golden = json.loads(GOLDEN.read_text())
    expected = {"commits": golden["commits"]}
    assert snap == expected


def test_research_off_timing_is_v1(monkeypatch, research_env_off):
    """quiet_s() is v1's 1.5 s with no explicit override, and the worker
    still folds queued batches of one project into one commit pass."""
    from services.change_tracking import config
    from services.change_tracking.worker import ChangeTracker, _Sealed

    monkeypatch.delenv("STUDIO_CHANGE_TRACKING_QUIET_S", raising=False)
    assert config.quiet_s() == 1.5
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING_QUIET_S", "60")
    assert config.quiet_s() == 60.0

    t = ChangeTracker()
    a, b, other = _Sealed("p", 1.0), _Sealed("p", 2.0), _Sealed("q", 3.0)
    t._high.extend([("batch", a), ("batch", other), ("batch", b)])
    kind, first = t._next_job()
    assert (kind, first) == ("batch", a)
    assert first.first_ts == 1.0
    # b was folded into a; only q's batch is left.
    assert [j[1] for j in t._high] == [other]


def test_research_off_no_research_dir_without_tracking_either(tracking, research_env_off):
    """Tracking off and research off: the app starts and writes nothing under
    ~/.studio/research (the research package must not create it on import or
    lifespan)."""
    with tracking.client(STUDIO_CHANGE_TRACKING="0") as c:
        api_write(c, "lab2", "a.txt", "x\n")
        assert c.get("/api/history").json()["enabled"] is False
    assert not (tracking.home / ".studio" / "research").exists()
