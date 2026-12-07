"""End-to-end tests for automatic change tracking.

These run the real lifespan (watchdog observer + commit worker) against a tmp
workspace, then read the result back through /api/history and the shadow git
repo. Timing: the debounce is shortened (quiet 0.2 s, max wait 1 s) and every
assertion polls with a deadline — FSEvents on macOS delivers with a few hundred
ms of latency and coalesces, inotify on Linux is near-instant, so a fixed sleep
would be either flaky on one or slow on the other.

Implementation modules are imported inside fixtures/tests, not at module top,
so collection never depends on them.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest

_STUDIO_API = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _STUDIO_API not in sys.path:
    sys.path.insert(0, _STUDIO_API)


# --------------------------------------------------------------------------- helpers


def wait_for(cond: Callable[[], Any], timeout: float = 20.0, interval: float = 0.1,
             msg: str = "") -> Any:
    """Poll ``cond`` until truthy; return its value or fail with the last one."""
    deadline = time.monotonic() + timeout
    last: Any = None
    while True:
        last = cond()
        if last:
            return last
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {timeout}s: {msg} (last={last!r})")
        time.sleep(interval)


def _tracker():
    # Same import the history router uses; main.py's `change_tracking.tracker`
    # is the re-export of this object.
    from services.change_tracking.worker import tracker

    return tracker


def flush(client, pid: str | None = None) -> None:
    """Commit pending batches now, on the tracker's own loop (the app's)."""
    client.portal.call(_tracker().flush, pid)


def settle(client, pid: str, cond: Callable[[], Any], *, timeout: float = 20.0,
           flush_after: float = 3.0) -> Any:
    """Wait for ``cond``, letting the watcher deliver first.

    Attribution is resolved from watcher event timestamps; a flush that beats
    the event falls back to file mtime. Giving the watcher a head start keeps
    the common path the one being tested; flushing after ``flush_after`` keeps
    a missed event from turning into a timeout.
    """
    start = time.monotonic()
    last_flush = 0.0

    def check():
        nonlocal last_flush
        now = time.monotonic()
        if now - start >= flush_after and now - last_flush >= 1.0:
            last_flush = now
            flush(client, pid)
        return cond()

    return wait_for(check, timeout=timeout, msg=f"project {pid}")


def changes(client, pid: str, **params) -> list[dict]:
    r = client.get(f"/api/history/{pid}/changes", params=params)
    if r.status_code == 404:  # no shadow repo yet
        return []
    assert r.status_code == 200, r.text
    return r.json()["changes"]


def rows_for(client, pid: str, path: str, **params) -> list[dict]:
    return [c for c in changes(client, pid, **params) if c["path"] == path]


def api_write(client, pid: str, rel: str, content: str) -> None:
    r = client.post("/api/files/write", json={"path": f"workflows/{pid}/{rel}",
                                              "content": content})
    assert r.status_code == 200, r.text


def project_dir(client, pid: str) -> Path:
    return client.home / "workflows" / pid


def shadow_repo(client, pid: str) -> Path:
    return client.home / ".studio" / "history" / f"{pid}.git"


def _clean_git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def git(cwd: str | os.PathLike | None, *args: str, optional_locks: bool = True) -> str:
    """Run git for a test-made repo: never signs, never auto-gcs."""
    env = _clean_git_env()
    if not optional_locks:
        env["GIT_OPTIONAL_LOCKS"] = "0"
    out = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false",
         "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
         "-c", "gc.auto=0", "-c", "maintenance.auto=false",
         "-c", "core.fsmonitor=false", *args],
        cwd=cwd, env=env, capture_output=True, check=True,
    )
    return out.stdout.decode()


def shadow_tree(client, pid: str) -> list[tuple[str, str]]:
    """[(object type, path)] at the shadow repo's HEAD."""
    out = git(None, "--git-dir", str(shadow_repo(client, pid)), "-c", "safe.directory=*",
              "ls-tree", "-r", "HEAD")
    entries = []
    for line in out.splitlines():
        meta, path = line.split("\t", 1)
        entries.append((meta.split()[1], path))
    return entries


def bootstrap(client, pid: str, rel: str = "README.md", content: str = "seed\n") -> dict:
    """Create a project through the files API and wait for its first commit.

    The first commit of a project born while tracking runs must come from the
    watcher (a flush that beats the first event could take the baseline path),
    so this waits without flushing for a while.
    """
    api_write(client, pid, rel, content)
    rows = settle(client, pid, lambda: rows_for(client, pid, rel), flush_after=10.0)
    return rows[0]


async def _ai_tool(name: str, args: dict, request_id: str) -> list[dict]:
    from routers import chat

    events = []
    async for ev in chat._run_tool_gated(
        name, {**args, "_call_id": "call-1"},
        request_id=request_id, require_approval=False,
    ):
        events.append(ev)
    return events


def ai_tool(client, name: str, args: dict, request_id: str) -> str:
    """Drive the builtin chat's tool runner on the app loop (where the tracker lives)."""
    from routers import chat

    events = client.portal.call(_ai_tool, name, args, request_id)
    out = next(e["_final_result"] for e in events if "_final_result" in e)
    return out.text if isinstance(out, chat.ToolOutcome) else out


# --------------------------------------------------------------------------- fixtures


@pytest.fixture
def tracking(tmp_path, monkeypatch):
    """Factory: ``with tracking.client(**env) as tc`` runs the app with tracking on.

    HOME == STUDIO_WORKSPACE_DIR == <tmp>/home (realpath'd: on macOS tmp lives
    under /var -> /private/var and FSEvents reports the resolved path).
    """
    # Import before HOME moves so module-level WORKSPACE_ROOT constants keep
    # their original value for whatever runs after this test.
    import main  # noqa: F401
    import routers.chat
    import routers.files
    import routers.marketplace
    import routers.workflows
    from services import chat_turn, terminal_sessions, workflow_scanner
    from services.change_tracking.ledger import ledger

    base = Path(os.path.realpath(tmp_path))
    home = base / "home"
    (home / "workflows").mkdir(parents=True)
    knowledge = base / "knowledge"
    for sub in ("skills", "agents", "templates", "examples", "references"):
        (knowledge / sub).mkdir(parents=True)

    for var in ("STUDIO_INTERNAL_SECRET", "STUDIO_AUTH_TOKEN", "GIT_DIR",
                "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY"):
        monkeypatch.delenv(var, raising=False)
    env = {
        "HOME": str(home),
        "STUDIO_WORKSPACE_DIR": str(home),
        "STUDIO_CHANGE_TRACKING": "1",
        "STUDIO_CHANGE_TRACKING_QUIET_S": "0.2",
        "STUDIO_CHANGE_TRACKING_MAX_WAIT_S": "1",
        # Periodic polling would race the assertions; the watcher + flush are
        # what is under test.
        "STUDIO_CHANGE_TRACKING_POLL_S": "3600",
        "STUDIO_DEFAULT_TOOLS": "",
        "STUDIO_MARKETPLACE_ENRICH": "0",
        "KNOWLEDGE_ROOT": str(knowledge),
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)

    monkeypatch.setattr(routers.files, "WORKSPACE_ROOT", str(home))
    monkeypatch.setattr(routers.chat, "WORKSPACE_ROOT", str(home))
    monkeypatch.setattr(routers.workflows, "WORKSPACE_ROOT", str(home))
    if hasattr(routers.marketplace, "WORKSPACE_ROOT"):
        monkeypatch.setattr(routers.marketplace, "WORKSPACE_ROOT", str(home))
    if hasattr(routers.marketplace, "WORKFLOWS_DIR"):
        monkeypatch.setattr(routers.marketplace, "WORKFLOWS_DIR", str(home / "workflows"))
    monkeypatch.setattr(workflow_scanner, "WORKSPACE_ROOT", str(home))
    monkeypatch.setattr(workflow_scanner, "WORKFLOWS_DIR", str(home / "workflows"))
    monkeypatch.setattr(chat_turn, "manager", chat_turn.ChatTurnManager())

    # No live terminals: a bash session would make out-of-band writes
    # "user/inferred" instead of "unknown/none".
    monkeypatch.setattr(terminal_sessions, "_sessions", {})
    monkeypatch.setattr(terminal_sessions, "list_sessions", lambda: [])

    # The ledger is a process singleton: a run_command window from a previous
    # test must not attribute this test's writes.
    ledger.clear()

    db_path = str(base / "studio.db")

    class Factory:
        pass

    factory = Factory()
    factory.home = home
    factory.db_path = db_path

    @contextlib.contextmanager
    def client(**extra_env: str) -> Iterator[Any]:
        from fastapi.testclient import TestClient

        import main
        from db import Database

        for k, v in extra_env.items():
            monkeypatch.setenv(k, v)
        main.db = Database(db_path=db_path)
        with TestClient(main.app) as tc:
            tc.home = home  # type: ignore[attr-defined]
            yield tc

    factory.client = client
    yield factory
    ledger.clear()


@pytest.fixture
def tracking_client(tracking):
    with tracking.client() as tc:
        yield tc


# --------------------------------------------------------------------------- tests


def test_user_write_is_attributed_to_user(tracking_client):
    """(a) files API write -> create, then modify, both user/explicit."""
    c = tracking_client
    assert _tracker().running
    row = bootstrap(c, "proj-a", "notes.txt", "one\n")
    assert row["change_type"] == "create"
    assert row["actor"] == "user"
    assert row["actor_source"] == "explicit"
    assert row["project_id"] == "proj-a"

    api_write(c, "proj-a", "notes.txt", "one\ntwo\n")
    rows = settle(c, "proj-a", lambda: [
        r for r in rows_for(c, "proj-a", "notes.txt") if r["change_type"] == "modify"
    ])
    assert rows[0]["actor"] == "user"
    assert rows[0]["actor_source"] == "explicit"

    listed = c.get("/api/history").json()
    assert listed["enabled"] is True
    assert "proj-a" in listed["projects"]


def test_ai_write_file_is_attributed_to_chat(tracking_client):
    """(b) builtin chat write_file -> ai:pegasus-chat, session = request id."""
    c = tracking_client
    bootstrap(c, "proj-b")

    out = ai_tool(c, "write_file",
                  {"path": "workflows/proj-b/ai.txt", "content": "from the model\n"},
                  "req-test-1")
    assert not out.startswith("Error"), out
    assert (project_dir(c, "proj-b") / "ai.txt").read_text() == "from the model\n"

    row = settle(c, "proj-b", lambda: rows_for(c, "proj-b", "ai.txt"))[0]
    assert row["change_type"] == "create"
    assert row["actor"] == "ai:pegasus-chat"
    assert row["actor_source"] == "explicit"
    assert row["session_id"] == "req-test-1"

    # The same attribution is readable straight from the commit trailers.
    commits = c.get("/api/history/proj-b/commits", params={"path": "ai.txt"}).json()["commits"]
    assert commits and commits[0]["actor"] == "ai:pegasus-chat"
    assert commits[0]["session_id"] == "req-test-1"

    # Filters on the change index.
    by_session = changes(c, "proj-b", session_id="req-test-1")
    assert [r["path"] for r in by_session] == ["ai.txt"]
    assert all(r["actor"] == "user" for r in changes(c, "proj-b", actor="user"))


def test_ai_run_command_mv_is_a_rename(tracking_client):
    """(c) run_command `mv a b` -> one rename row attributed to the chat."""
    c = tracking_client
    bootstrap(c, "proj-c")
    api_write(c, "proj-c", "a.txt", "rename me please\n" * 20)
    settle(c, "proj-c", lambda: rows_for(c, "proj-c", "a.txt"))

    # No utime() here on purpose: mv keeps the file's mtime but bumps its
    # ctime, and the tracker's no-event fallback uses max(mtime, ctime), so a
    # flush that beats the watcher still lands inside the command's window.
    out = ai_tool(c, "run_command",
                  {"command": "mv workflows/proj-c/a.txt workflows/proj-c/b.txt"},
                  "req-test-2")
    assert "exit code: 0" in out, out
    assert (project_dir(c, "proj-c") / "b.txt").exists()

    row = settle(c, "proj-c", lambda: [
        r for r in rows_for(c, "proj-c", "b.txt") if r["change_type"] == "rename"
    ])[0]
    assert row["old_path"] == "a.txt"
    assert row["actor"] == "ai:pegasus-chat"
    assert row["actor_source"] == "explicit"
    assert row["session_id"] == "req-test-2"


def test_out_of_band_write_is_unknown(tracking_client):
    """(d) a plain open() with no claim and no live terminal -> unknown/none."""
    c = tracking_client
    from services import terminal_sessions

    assert terminal_sessions.list_sessions() == []
    bootstrap(c, "proj-d")

    (project_dir(c, "proj-d") / "oob.txt").write_text("nobody claimed this\n")
    row = settle(c, "proj-d", lambda: rows_for(c, "proj-d", "oob.txt"))[0]
    assert row["change_type"] == "create"
    assert row["actor"] == "unknown"
    assert row["actor_source"] == "none"
    assert not row.get("session_id")


def test_all_change_types(tracking_client):
    """(e) create, modify, rename and delete all land in the index."""
    c = tracking_client
    pid = "proj-e"
    body = "line of content\n" * 20
    bootstrap(c, pid, "c.txt", body)

    api_write(c, pid, "c.txt", body + "more\n")
    settle(c, pid, lambda: [r for r in rows_for(c, pid, "c.txt")
                            if r["change_type"] == "modify"])

    os.rename(project_dir(c, pid) / "c.txt", project_dir(c, pid) / "r.txt")
    settle(c, pid, lambda: [r for r in rows_for(c, pid, "r.txt")
                            if r["change_type"] == "rename"])

    r = c.delete("/api/files", params={"path": f"workflows/{pid}/r.txt"})
    assert r.status_code == 200, r.text
    deleted = settle(c, pid, lambda: [x for x in rows_for(c, pid, "r.txt")
                                      if x["change_type"] == "delete"])[0]
    assert deleted["actor"] == "user"
    assert deleted["bytes"] is None

    types = {x["change_type"] for x in changes(c, pid)}
    assert types >= {"create", "modify", "rename", "delete"}


def _three_versions(c, pid: str) -> tuple[list[str], list[str]]:
    """Write f.txt three times (flush between) -> (shas oldest first, contents)."""
    versions = [
        "line one\nline two v1\n",
        "line one\nline two v2\n",
        "line one\nline two v3\nline three\n",
    ]
    bootstrap(c, pid, "f.txt", versions[0])
    for i, v in enumerate(versions[1:], start=2):
        api_write(c, pid, "f.txt", v)
        flush(c, pid)
        settle(c, pid, lambda n=i: len(rows_for(c, pid, "f.txt")) >= n)
    rows = rows_for(c, pid, "f.txt")  # newest first
    assert len(rows) == 3, rows
    assert [r["change_type"] for r in rows] == ["modify", "modify", "create"]
    shas = [r["commit_sha"] for r in reversed(rows)]
    assert len(set(shas)) == 3
    return shas, versions


def test_successive_edits_are_separate_commits(tracking_client):
    """(f) three edits -> three commits; each revision's bytes are exact."""
    c = tracking_client
    pid = "proj-f"
    shas, versions = _three_versions(c, pid)

    commits = c.get(f"/api/history/{pid}/commits", params={"path": "f.txt"}).json()["commits"]
    assert {cm["sha"] for cm in commits} == set(shas)
    assert len(commits) == 3

    for sha, content in zip(shas, versions):
        r = c.get(f"/api/history/{pid}/file", params={"path": "f.txt", "rev": sha})
        assert r.status_code == 200, r.text
        assert r.content == content.encode()
        # Short revs resolve too.
        r7 = c.get(f"/api/history/{pid}/file", params={"path": "f.txt", "rev": sha[:7]})
        assert r7.content == content.encode()

    d = c.get(f"/api/history/{pid}/diff", params={"rev": shas[2], "path": "f.txt"})
    assert d.status_code == 200, d.text
    text = d.json()["diff"]
    assert "-line two v2" in text and "+line two v3" in text and "+line three" in text

    based = c.get(f"/api/history/{pid}/diff",
                  params={"rev": shas[2], "base": shas[0], "path": "f.txt"}).json()["diff"]
    assert "-line two v1" in based and "+line two v3" in based

    # Validation: bad rev -> 400, unknown rev -> 404, path escape -> 400/403.
    assert c.get(f"/api/history/{pid}/file",
                 params={"path": "f.txt", "rev": "not-a-sha"}).status_code == 400
    assert c.get(f"/api/history/{pid}/file",
                 params={"path": "f.txt", "rev": "0" * 40}).status_code == 404
    assert c.get(f"/api/history/{pid}/file",
                 params={"path": "../../.studio/studio.db", "rev": shas[0]}
                 ).status_code in (400, 403)
    assert c.get("/api/history/no-such-project/changes").status_code == 404


def test_restore_writes_old_version_as_new_change(tracking_client):
    """(g) restore v1 -> disk == v1 and a new user/explicit modify row."""
    c = tracking_client
    pid = "proj-g"
    shas, versions = _three_versions(c, pid)

    r = c.post(f"/api/history/{pid}/restore", json={"path": "f.txt", "rev": shas[0]})
    assert r.status_code == 200, r.text
    assert r.json()["bytes"] == len(versions[0].encode())
    assert (project_dir(c, pid) / "f.txt").read_bytes() == versions[0].encode()

    rows = settle(c, pid, lambda: (lambda rs: rs if len(rs) >= 4 else None)(
        rows_for(c, pid, "f.txt")))
    newest = rows[0]
    assert newest["change_type"] == "modify"
    assert newest["actor"] == "user"
    assert newest["actor_source"] == "explicit"
    got = c.get(f"/api/history/{pid}/file",
                params={"path": "f.txt", "rev": newest["commit_sha"]})
    assert got.content == versions[0].encode()

    # No restore temp file is left behind or recorded.
    leftovers = [p.name for p in project_dir(c, pid).iterdir()
                 if p.name.startswith(".studio-restore-")]
    assert leftovers == []
    assert not any(x["path"].startswith(".studio-restore-") for x in changes(c, pid))

    # Absent at rev -> 404.
    missing = c.post(f"/api/history/{pid}/restore", json={"path": "nope.txt", "rev": shas[0]})
    assert missing.status_code == 404


def _git_snapshot(proj: Path) -> dict:
    gitdir = proj / ".git"
    files = sorted(
        str(p.relative_to(gitdir)) for p in gitdir.rglob("*") if p.is_file()
    )
    return {
        "HEAD": (gitdir / "HEAD").read_bytes(),
        "index": (gitdir / "index").read_bytes(),
        "head_sha": git(proj, "rev-parse", "HEAD").strip(),
        "files": files,
    }


def _porcelain(proj: Path) -> set[str]:
    # GIT_OPTIONAL_LOCKS=0: plain `git status` refreshes and rewrites the
    # index, which would make this test's own probe the thing that changes it.
    out = git(proj, "status", "--porcelain", optional_locks=False)
    return {line for line in out.splitlines() if line}


def test_project_git_repo_is_untouched(tracking_client):
    """(h) a project's own .git is never written, and never enters the shadow tree."""
    c = tracking_client
    pid = "proj-h"
    proj = project_dir(c, pid)
    proj.mkdir()
    git(proj, "init", "-q")
    (proj / "tracked.txt").write_text("committed by the user\n")
    git(proj, "add", "tracked.txt")
    git(proj, "commit", "-q", "-m", "init")

    settle(c, pid, lambda: rows_for(c, pid, "tracked.txt"), flush_after=10.0)
    before = _git_snapshot(proj)
    assert _porcelain(proj) == set()

    api_write(c, pid, "tracked.txt", "edited in studio\n")
    api_write(c, pid, "new.txt", "brand new\n")
    flush(c, pid)
    settle(c, pid, lambda: rows_for(c, pid, "new.txt") and [
        r for r in rows_for(c, pid, "tracked.txt") if r["change_type"] == "modify"
    ])
    flush(c, pid)

    after = _git_snapshot(proj)
    assert after == before
    assert _porcelain(proj) == {" M tracked.txt", "?? new.txt"}

    tree = shadow_tree(c, pid)
    paths = [p for _, p in tree]
    assert "tracked.txt" in paths and "new.txt" in paths
    assert not any(p == ".git" or p.startswith(".git/") for p in paths), paths
    assert all(kind == "blob" for kind, _ in tree), tree  # no gitlinks
    assert not any(r["path"].startswith(".git") for r in changes(c, pid))


def test_ignored_and_oversized_files_are_not_tracked(tracking):
    """(i) ignore rules and the size cap keep files out of history entirely."""
    with tracking.client(STUDIO_CHANGE_TRACKING_MAX_BYTES="1000") as c:
        pid = "proj-i"
        bootstrap(c, pid)
        proj = project_dir(c, pid)
        ignored = [
            ".env",
            "x.sif",
            "__pycache__/y.pyc",
            "submit/run0001/braindump.yml",
            ".ipynb_checkpoints/z",
        ]
        for rel in ignored:
            (proj / rel).parent.mkdir(parents=True, exist_ok=True)
            (proj / rel).write_text("secret-ish\n")
        (proj / "big.dat").write_bytes(b"x" * 2000)
        (proj / "keep.txt").write_text("small and ordinary\n")

        settle(c, pid, lambda: rows_for(c, pid, "keep.txt"))
        flush(c, pid)

        recorded = {r["path"] for r in changes(c, pid)}
        assert "keep.txt" in recorded
        for rel in ignored + ["big.dat"]:
            assert rel not in recorded, rel
        tree = {p for _, p in shadow_tree(c, pid)}
        assert "keep.txt" in tree
        for rel in ignored + ["big.dat"]:
            assert rel not in tree, rel

        # Ignored paths are not readable through the history API either.
        head = c.get(f"/api/history/{pid}/commits").json()["commits"][0]["sha"]
        r = c.get(f"/api/history/{pid}/file", params={"path": ".env", "rev": head})
        assert r.status_code in (400, 403, 404)


def test_off_switch(tracking):
    """(j) STUDIO_CHANGE_TRACKING=0: no watcher, writes work, history is 503."""
    with tracking.client(STUDIO_CHANGE_TRACKING="0") as c:
        assert _tracker().running is False
        api_write(c, "proj-j", "a.txt", "still works\n")
        assert (project_dir(c, "proj-j") / "a.txt").read_text() == "still works\n"

        for url in ("/api/history/proj-j/changes", "/api/history/proj-j/commits"):
            r = c.get(url)
            assert r.status_code == 503, (url, r.status_code, r.text)
        # The status endpoint still answers: it is how the UI learns tracking is off.
        root = c.get("/api/history")
        assert root.status_code == 200, root.text
        assert root.json() == {"enabled": False, "running": False, "projects": []}

        # Hooks stay silent and harmless with tracking off.
        claim = c.post("/api/history/claim", json={
            "paths": [str(project_dir(c, "proj-j") / "a.txt")],
            "actor": "user", "actor_source": "hook"})
        assert claim.status_code == 204
        assert not shadow_repo(c, "proj-j").exists()
        # Nor does the research instrument leave anything behind.
        assert not (c.home / ".studio" / "research").exists()


def test_actors_split_into_separate_commits(tracking_client):
    """(k) one batch with a user write and an unclaimed write -> two commits."""
    c = tracking_client
    pid = "proj-k"
    bootstrap(c, pid)

    api_write(c, pid, "u.txt", "user wrote this\n")
    (project_dir(c, pid) / "o.txt").write_text("nobody claimed this\n")

    settle(c, pid, lambda: rows_for(c, pid, "u.txt") and rows_for(c, pid, "o.txt"))
    u = rows_for(c, pid, "u.txt")[0]
    o = rows_for(c, pid, "o.txt")[0]
    assert (u["actor"], u["actor_source"]) == ("user", "explicit")
    assert (o["actor"], o["actor_source"]) == ("unknown", "none")
    assert u["commit_sha"] != o["commit_sha"]


def test_index_rebuilt_from_commit_trailers(tracking):
    """(l) losing the DB rows is recoverable: restart rebuilds them from git."""
    from db import Database

    pid = "proj-l"

    def key(r: dict) -> tuple:
        return (r["commit_sha"], r["path"], r["change_type"], r.get("old_path"),
                r["actor"], r["actor_source"], r.get("session_id") or None)

    with tracking.client() as c:
        bootstrap(c, pid, "a.txt", "first\n")
        api_write(c, pid, "a.txt", "second\n")
        (project_dir(c, pid) / "b.txt").write_text("out of band\n")
        flush(c, pid)
        settle(c, pid, lambda: len(changes(c, pid)) >= 3)
        flush(c, pid)
        original = {key(r) for r in changes(c, pid)}
    assert len(original) >= 3

    async def wipe() -> int:
        db = Database(db_path=tracking.db_path)
        await db.connect()
        try:
            await db.delete_file_changes(pid)
            return len(await db.list_file_changes(pid))
        finally:
            await db.close()

    assert asyncio.run(wipe()) == 0

    with tracking.client() as c:
        rebuilt = settle(c, pid, lambda: (lambda rs: rs if len(rs) >= len(original) else None)(
            changes(c, pid)))
        assert {key(r) for r in rebuilt} == original


def test_project_rename_moves_history(tracking_client, monkeypatch):
    """(m) renaming a project through the API carries its history to the new id."""
    import routers.workflows as wf
    from services import workflow_scanner

    c = tracking_client
    old, new = "proj-m", "proj-m-renamed"
    first = bootstrap(c, old, "workflow_generator.py", "print('hi')\n")
    api_write(c, old, "notes.txt", "before the rename\n")
    settle(c, old, lambda: rows_for(c, old, "notes.txt"))
    flush(c, old)
    old_shas = {r["commit_sha"] for r in changes(c, old)}
    assert first["commit_sha"] in old_shas

    root = c.home / "workflows"

    async def _projects(ws=None):
        d = root / old
        if not d.is_dir():
            return []
        return [{"project_id": old, "project_dir": str(d), "submitted_runs": []}]

    monkeypatch.setattr(wf, "discover_projects_async", _projects)
    monkeypatch.setattr(workflow_scanner, "project_roots", lambda: [str(root)])

    r = c.post(f"/api/workflows/projects/{old}/rename", json={"name": new})
    assert r.status_code == 200, r.text
    assert r.json()["project_id"] == new

    wait_for(lambda: shadow_repo(c, new).is_dir() and not shadow_repo(c, old).exists(),
             msg="shadow repo moved")
    moved = settle(c, new, lambda: (lambda rs: rs if old_shas <= {x["commit_sha"] for x in rs}
                                    else None)(changes(c, new)))
    assert all(x["project_id"] == new for x in moved)
    commits = c.get(f"/api/history/{new}/commits").json()["commits"]
    assert old_shas <= {cm["sha"] for cm in commits}
    wait_for(lambda: c.get(f"/api/history/{old}/changes").status_code == 404,
             msg="old id gone")

    # The rename itself is not a delete-everything + create-everything commit.
    assert not any(x["change_type"] == "delete" for x in changes(c, new))

    # And tracking continues under the new id.
    api_write(c, new, "after.txt", "after the rename\n")
    row = settle(c, new, lambda: rows_for(c, new, "after.txt"))[0]
    assert row["actor"] == "user"
    assert not (root / old).exists()


def test_claim_endpoint_attributes_hook_saves(tracking_client, monkeypatch):
    """(n) the Jupyter hook's claim makes the next save user/hook, and only
    a local, unrelayed caller holding the token can make one."""
    import routers.history as history
    from services.change_tracking import config

    c = tracking_client
    pid = "proj-n"
    bootstrap(c, pid)
    nb = project_dir(c, pid) / "analysis.ipynb"
    token = config.claim_token()
    body = {"paths": [str(nb)], "actor": "user", "actor_source": "hook"}

    # TestClient's peer is "testclient", not loopback.
    r = c.post("/api/history/claim", json=body, headers={"X-Studio-Claim": token})
    assert r.status_code == 403

    monkeypatch.setattr(history, "_is_loopback", lambda host: True)
    assert c.post("/api/history/claim", json=body,
                  headers={"X-Studio-Claim": "wrong"}).status_code == 403
    assert c.post("/api/history/claim", json=body,
                  headers={"X-Studio-Claim": token,
                           "X-Forwarded-For": "10.0.0.1"}).status_code == 403
    # Callers cannot pick the actor.
    forged = {**body, "actor": "ai:pegasus-chat"}
    assert c.post("/api/history/claim", json=forged,
                  headers={"X-Studio-Claim": token}).status_code == 422

    r = c.post("/api/history/claim", json=body, headers={"X-Studio-Claim": token})
    assert r.status_code == 204, r.text
    nb.write_text('{"cells": [], "nbformat": 4, "nbformat_minor": 5, "metadata": {}}\n')

    row = settle(c, pid, lambda: rows_for(c, pid, "analysis.ipynb"))[0]
    assert (row["actor"], row["actor_source"]) == ("user", "hook")


def test_lifespan_creates_claim_token_for_the_jupyter_hook(tracking):
    """With no STUDIO_INTERNAL_SECRET the Jupyter hook can only authenticate
    with the token file, and it never asks the API to create one — so the
    API's startup must. Nothing here calls config.claim_token() first."""
    from pathlib import Path as _P

    token_file = tracking.home / ".studio" / "history" / ".claim-token"
    assert not token_file.exists()
    assert "STUDIO_INTERNAL_SECRET" not in os.environ

    with tracking.client() as c:
        assert token_file.exists()
        token = token_file.read_text().strip()
        assert token

        # The hook's own reader (exec'd the way Jupyter loads its config)
        # finds the same token.
        config_py = _P(__file__).resolve().parents[2] / "docker" / "jupyter" / \
            "jupyter_server_config.py"

        class _Bag:
            def __getattr__(self, name):
                if name.startswith("__"):
                    raise AttributeError(name)
                child = _Bag()
                object.__setattr__(self, name, child)
                return child

            def __contains__(self, key):
                return False

        cfg = _Bag()
        glb = {"get_config": lambda: cfg, "__name__": "jupyter_server_config",
               "__file__": str(config_py)}
        exec(compile(config_py.read_text(), str(config_py), "exec"), glb)
        assert glb["_studio_claim_token"]() == token

        # And the API accepts it.
        from services.change_tracking import config

        assert config.claim_token() == token
        assert c.get("/api/history").json()["running"] is True
