"""@-mention search (/api/files/search): what it skips and how it is bounded."""

from __future__ import annotations

import os


def _touch(path: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write("x")


def _paths(client, q: str) -> set[str]:
    r = client.get("/api/files/search", params={"q": q, "limit": 50})
    assert r.status_code == 200, r.text
    return {e["path"] for e in r.json()}


def test_search_skips_run_artifacts(client):
    """Run artifacts are most of a project's files; walking them made every
    keystroke after '@' slow, and they are never what the user means."""
    proj = os.path.join(client.workspace_root, "workflows", "demo")
    _touch(os.path.join(proj, "sample.py"))
    _touch(os.path.join(proj, "submit", "run0001", "sample.sub"))
    _touch(os.path.join(proj, "output", "sample.out"))
    _touch(os.path.join(proj, "wf-scratch", "sample.tmp"))
    _touch(os.path.join(proj, "src", "wf-output", "sample.dat"))
    # "submit" deeper than the project top is an ordinary folder
    _touch(os.path.join(proj, "src", "submit", "sample_helper.py"))

    found = _paths(client, "sample")
    assert "workflows/demo/sample.py" in found
    assert "workflows/demo/src/submit/sample_helper.py" in found
    assert not any("/submit/run0001" in p for p in found)
    assert not any("/output/" in p for p in found)
    assert not any("wf-scratch" in p or "wf-output" in p for p in found)


def test_search_walk_is_bounded(client, monkeypatch):
    import routers.files as files

    proj = os.path.join(client.workspace_root, "workflows", "big")
    for i in range(50):
        _touch(os.path.join(proj, f"d{i:02d}", "f.txt"))
    _touch(os.path.join(proj, "zz", "needle.txt"))
    # One directory level, then stop: deterministic whatever order
    # scandir returns entries in.
    monkeypatch.setattr(files, "_SEARCH_MAX_ENTRIES", 1)
    # Stops long before reaching the needle; still answers, without error.
    assert "workflows/big/zz/needle.txt" not in _paths(client, "needle")
