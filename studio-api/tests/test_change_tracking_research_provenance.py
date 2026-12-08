"""Line provenance (plan §2.13 "Provenance", owner C): which actor wrote
each line of a file at a revision, via ``git blame --porcelain`` and the
commit trailers, plus its CLI and history endpoint."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

pytest.importorskip("services.research.events")
provenance = pytest.importorskip("services.research.provenance")

from tests.research_support import (  # noqa: E402
    research_home,  # noqa: F401  (fixture)
    run_cli,
)
from tests.test_change_tracking_research_worker import (  # noqa: E402
    put,
    run_research,
    rws,  # noqa: F401  (fixture)
    seed,
)

USER_LINES = "def main():\n    total = 0\n    return total\n"
AI_LINES = "\ndef helper(x):\n    return x * 2\n"


def _build(ws: Path) -> dict:
    """p/app.py: three user lines, then three AI lines appended; plus a file
    literally named '*.py' next to real.py."""
    from services.change_tracking import store
    from services.change_tracking.ledger import claim_safely, window_safely

    seed(ws, "p", {"README.md": "seed\n"})
    out: dict = {}

    async def body(tracker, db):
        await tracker.flush("p")
        claim_safely([str(ws / "p" / "app.py")], actor="user", actor_source="explicit")
        put(tracker, ws, "p", "app.py", USER_LINES, "create")
        await asyncio.sleep(0.4)
        await tracker.flush("p")
        out["user_commit"] = await store.head("p")
        with window_safely([str(ws / "p" / "app.py")], actor="ai:pegasus-chat",
                           actor_source="explicit", session_id="req-prov-1"):
            put(tracker, ws, "p", "app.py", USER_LINES + AI_LINES)
        await asyncio.sleep(0.4)
        await tracker.flush("p")
        out["ai_commit"] = await store.head("p")
        put(tracker, ws, "p", "*.py", "star = 1\nstar = 2\n", "create")
        put(tracker, ws, "p", "real.py", "r = 1\n", "create")
        await asyncio.sleep(0.4)
        await tracker.flush("p")
        out["head"] = await store.head("p")

    run_research(ws, body)
    return out


@pytest.fixture
def repo(rws):
    info = _build(rws)
    info["ws"] = rws
    return info


def test_lines_map_to_actors(repo):
    lines = asyncio.run(provenance.line_provenance("p", repo["head"], "app.py"))
    assert [ln.line_no for ln in lines] == list(range(1, 7))
    actors = [ln.actor for ln in lines]
    assert actors[:3] == ["user"] * 3
    assert actors[3:] == ["ai:pegasus-chat"] * 3
    assert {ln.commit for ln in lines[:3]} == {repo["user_commit"]}
    assert {ln.commit for ln in lines[3:]} == {repo["ai_commit"]}
    assert lines[0].actor_source == "explicit"
    assert lines[4].session_id == "req-prov-1"
    assert all(ln.text is None for ln in lines)
    assert all(ln.observed_ms is None or isinstance(ln.observed_ms, int) for ln in lines)
    # Research mode on: the Observed-Ms trailer (or events.db) supplies the time.
    assert any(ln.observed_ms for ln in lines)

    with_text = asyncio.run(provenance.line_provenance("p", repo["head"], "app.py",
                                                       with_text=True))
    assert with_text[0].text.rstrip("\n") == "def main():"

    # An older revision only has the user's lines; short shas resolve.
    old = asyncio.run(provenance.line_provenance("p", repo["user_commit"][:10], "app.py"))
    assert [ln.actor for ln in old] == ["user"] * 3


def test_literal_glob_name(repo):
    star = asyncio.run(provenance.line_provenance("p", repo["head"], "*.py"))
    assert len(star) == 2  # '*.py' itself, not every .py file


@pytest.mark.parametrize("rev", ["--output=x", "HEAD~1", "HEAD", "-p", "main", "abc", "g" * 40,
                                 "0123456^{tree}"])
def test_bad_revs_rejected(repo, rev, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(Exception):
        asyncio.run(provenance.line_provenance("p", rev, "app.py"))
    assert not (tmp_path / "x").exists()


@pytest.mark.parametrize("path", ["../x", "../../.studio/studio.db", "/etc/passwd", "a\x00b",
                                  "", "--output=x", ".git/config"])
def test_bad_paths_rejected(repo, path):
    with pytest.raises(Exception):
        asyncio.run(provenance.line_provenance("p", repo["head"], path))


@pytest.mark.parametrize("pid", ["../p", "", "p/q", ".hidden"])
def test_bad_project_ids_rejected(repo, pid):
    with pytest.raises(Exception):
        asyncio.run(provenance.line_provenance(pid, repo["head"], "app.py"))


def test_unknown_commit_rejected(repo):
    with pytest.raises(Exception):
        asyncio.run(provenance.line_provenance("p", "0" * 40, "app.py"))


def test_cli(repo):
    r = run_cli("provenance", "p", repo["head"], "app.py", "--json")
    assert r.returncode == 0, r.stderr
    data = json.loads(r.stdout)
    if isinstance(data, dict):
        data = data.get("lines", data)
    assert [d["actor"] for d in data] == ["user"] * 3 + ["ai:pegasus-chat"] * 3
    bad = run_cli("provenance", "p", "HEAD~1", "app.py")
    assert bad.returncode != 0


def test_history_endpoint(repo, monkeypatch):
    from fastapi.testclient import TestClient

    import main
    from db import Database

    monkeypatch.setenv("STUDIO_CHANGE_TRACKING_POLL_S", "3600")
    monkeypatch.setenv("STUDIO_DEFAULT_TOOLS", "")
    monkeypatch.setenv("STUDIO_MARKETPLACE_ENRICH", "0")
    # routers.files freezes WORKSPACE_ROOT from $HOME at first import (see
    # conftest's `client`); the history router's path checks go through it.
    import routers.files

    monkeypatch.setattr(routers.files, "WORKSPACE_ROOT", str(repo["ws"].parent))
    main.db = Database(db_path=str(repo["ws"].parent / "studio.db"))
    with TestClient(main.app) as c:
        url = "/api/history/p/provenance"
        r = c.get(url, params={"rev": repo["head"], "path": "app.py"})
        assert r.status_code == 200, r.text
        body = r.json()
        lines = body if isinstance(body, list) else body.get("lines")
        assert [ln["actor"] for ln in lines] == ["user"] * 3 + ["ai:pegasus-chat"] * 3

        assert c.get(url, params={"rev": "HEAD~1", "path": "app.py"}).status_code == 400
        assert c.get(url, params={"rev": "0" * 40, "path": "app.py"}).status_code == 404
        assert c.get(url, params={"rev": repo["head"], "path": "../../.studio/studio.db"}
                     ).status_code in (400, 403)
        assert c.get(url, params={"rev": repo["head"], "path": "nope.py"}).status_code == 404
        assert c.get("/api/history/no-such/provenance",
                     params={"rev": repo["head"], "path": "app.py"}).status_code == 404
