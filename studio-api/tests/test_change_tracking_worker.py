"""ChangeTracker / store behaviour fixed after review: background watcher
start, baseline retry, per-pass byte budget and chunked staging, purge as a
worker job, byte-exact storage despite a project's .gitattributes, index stat
data, symlinked project folders, the shutdown budget, the diff cap and
environment prefixes (conda prefixes and venvs, found by marker).

Every wait polls with a deadline; nothing relies on a fixed sleep.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

import pytest

_STUDIO_API = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _STUDIO_API not in sys.path:
    sys.path.insert(0, _STUDIO_API)


@pytest.fixture
def ws(tmp_path, monkeypatch):
    """A tmp workspace with tracking on; returns the workflows dir."""
    home = Path(os.path.realpath(tmp_path)) / "home"
    (home / "workflows").mkdir(parents=True)
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                "STUDIO_INTERNAL_SECRET"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("STUDIO_WORKSPACE_DIR", str(home))
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING", "1")
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING_QUIET_S", "0.2")
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING_MAX_WAIT_S", "1")
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING_POLL_S", "3600")
    from services import terminal_sessions
    from services.change_tracking.ledger import ledger

    monkeypatch.setattr(terminal_sessions, "_sessions", {})
    ledger.clear()
    yield home / "workflows"
    ledger.clear()


async def until(cond: Callable[[], Any], timeout: float = 15.0, msg: str = "") -> Any:
    deadline = time.monotonic() + timeout
    while True:
        value = cond()
        if asyncio.iscoroutine(value):
            value = await value
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {timeout}s: {msg} (last={value!r})")
        await asyncio.sleep(0.05)


def run_tracker(ws: Path, body: Callable[[Any, Any], Awaitable[Any]]) -> Any:
    """Run ``body(tracker, db)`` with a private tracker on a real DB."""
    from db import Database
    from services.change_tracking.worker import ChangeTracker

    async def go():
        db = Database(db_path=str(ws.parent.parent / "studio.db"))
        await db.connect()
        tracker = ChangeTracker()
        await tracker.start(db)
        try:
            return await body(tracker, db)
        finally:
            await tracker.stop()
            await db.close()

    return asyncio.run(go())


async def _log(pid: str) -> list[dict]:
    from services.change_tracking import store

    return await store.log(pid, limit=1000)


async def _tree_paths(pid: str) -> set[str]:
    from services.change_tracking import store

    out = (await store.git(pid, "ls-tree", "-r", "-z", "--name-only", "HEAD")).decode()
    return {p for p in out.split("\0") if p}


# --- watcher start off the startup path ------------------------------------------


@pytest.fixture
def slow_observer(monkeypatch):
    """watchdog's Observer whose start() blocks until ``gate`` is set — a
    stand-in for inotify adding watches to a very large tree."""
    import watchdog.observers as wo

    real = wo.Observer
    state = type("S", (), {})()
    state.gate = threading.Event()
    state.entered = threading.Event()
    state.instances = []

    class Slow(real):  # type: ignore[misc, valid-type]
        def start(self):
            state.instances.append(self)
            state.entered.set()
            state.gate.wait(30)
            return super().start()

    monkeypatch.setattr(wo, "Observer", Slow)
    yield state
    state.gate.set()


def test_start_returns_before_the_watcher_is_up(ws, slow_observer):
    async def body(tracker, db):
        # start() has returned (run_tracker awaited it) while the observer is
        # still blocked in its walk.
        assert tracker.running
        await until(slow_observer.entered.is_set, msg="watcher start entered")
        assert tracker._watcher_starting
        # Not started yet is not dead: the liveness check must not fall back
        # to polling meanwhile.
        tracker._next_liveness = 0
        tracker._tick()
        assert tracker.polling is False

        slow_observer.gate.set()
        await until(lambda: not tracker._watcher_starting, msg="watcher started")
        assert tracker._watcher.alive()
        tracker._next_liveness = 0
        tracker._tick()
        assert tracker.polling is False
        return True

    t0 = time.monotonic()
    assert run_tracker(ws, body)
    assert time.monotonic() - t0 < 10


def test_stop_while_the_watcher_is_still_starting(ws, slow_observer):
    async def body(tracker, db):
        await until(slow_observer.entered.is_set, msg="watcher start entered")
        t0 = time.monotonic()
        await tracker.stop()
        assert time.monotonic() - t0 < 4.0
        assert not tracker.running
        # The walk finishes after the stop: the observer it built must be
        # stopped by the starting thread itself, not left running.
        slow_observer.gate.set()
        obs = slow_observer.instances[0]
        await until(lambda: obs.ident is not None and not obs.is_alive(),
                    msg="late observer stopped")
        return True

    assert run_tracker(ws, body)


# --- claim token -------------------------------------------------------------------


def test_start_creates_the_claim_token(ws):
    from services.change_tracking import config

    token_file = Path(config.history_root()) / ".claim-token"
    assert not token_file.exists()

    async def body(tracker, db):
        return token_file.exists()

    assert run_tracker(ws, body)
    assert token_file.read_text().strip()


# --- baseline ------------------------------------------------------------------------


def test_commitless_repo_still_gets_a_baseline(ws):
    """A first pass that died after `git init` leaves a repo with no commits;
    the project must still be baselined, not recorded as all-new files."""
    from services.change_tracking import store

    p = ws / "p"
    p.mkdir()
    (p / "a.txt").write_text("a\n")
    (p / "b.txt").write_text("b\n")
    asyncio.run(store.ensure_repo("p"))
    assert store.repo_exists("p") and asyncio.run(store.head("p")) is None

    async def body(tracker, db):
        await tracker.flush("p")
        return await _log("p"), await db.list_file_changes("p")

    commits, rows = run_tracker(ws, body)
    assert [c["baseline"] for c in commits] == [True]
    assert {f["path"] for f in commits[0]["files"]} == {"a.txt", "b.txt"}
    assert rows == []


# --- byte budget + chunked staging -----------------------------------------------------


def test_byte_budget_spreads_a_big_project_over_passes(ws, monkeypatch):
    from services.change_tracking import store

    monkeypatch.setenv("STUDIO_CHANGE_TRACKING_MAX_BYTES", "1000")
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING_MAX_PROJECT_BYTES", "350")
    monkeypatch.setattr(store, "STAGE_CHUNK", 2)
    p = ws / "p"
    p.mkdir()
    for i in range(6):
        (p / f"base{i}.txt").write_bytes(b"%d" % i * 100)

    async def body(tracker, db):
        # Pre-existing project: one baseline, assembled over several passes
        # (flush waits for the reconciles the budget queues).
        await tracker.flush("p")
        commits = await _log("p")
        assert [c["baseline"] for c in commits] == [True], commits
        assert await _tree_paths("p") == {f"base{i}.txt" for i in range(6)}

        for i in range(7):
            (p / f"new{i}.txt").write_bytes(b"n" * 100)
        await tracker.flush("p")
        await until(lambda: tracker.wait_idle(5), msg="idle")
        await tracker.flush("p")
        rows = await db.list_file_changes("p")
        return await _log("p"), rows, await _tree_paths("p")

    commits, rows, tree = run_tracker(ws, body)
    assert {f"new{i}.txt" for i in range(7)} <= tree
    assert {r["path"] for r in rows} == {f"new{i}.txt" for i in range(7)}
    assert all(r["change_type"] == "create" for r in rows)
    # 7 x 100 bytes under a 350-byte budget cannot be one commit.
    assert len([c for c in commits if not c["baseline"]]) >= 2


# --- flush as a restore precondition ----------------------------------------------


def test_project_flush_skips_other_projects_reconciles(ws):
    """A restore flushes one project; it must not wait behind every other
    project's low-priority reconcile (startup and the safety sweep queue one
    per project), or the 15 s restore timeout is easy to hit."""
    (ws / "p").mkdir()
    (ws / "p" / "a.txt").write_text("a\n")

    async def body(tracker, db):
        assert await tracker.flush("p")
        orig = tracker._commit_project

        async def slow(pid, sealed):
            if pid.startswith("q"):
                await asyncio.sleep(0.3)
                return None
            return await orig(pid, sealed)

        tracker._commit_project = slow
        for i in range(20):  # 6 s of queued work for other projects
            tracker._enqueue_reconcile(f"q{i}")
        (ws / "p" / "a.txt").write_text("b\n")
        t0 = time.monotonic()
        ok = await tracker.flush("p", timeout=5)
        return ok, time.monotonic() - t0, await _log("p")

    ok, elapsed, commits = run_tracker(ws, body)
    assert ok
    assert elapsed < 3, elapsed
    assert len(commits) == 2


def test_flush_reports_a_failed_pass(ws):
    """flush returning True is what lets a restore overwrite files; a pass
    that failed must not look like one that committed."""
    (ws / "p").mkdir()
    (ws / "p" / "a.txt").write_text("a\n")

    async def body(tracker, db):
        assert await tracker.flush("p")
        orig = tracker._commit_project_inner

        async def broken(pid, work, sealed):
            raise RuntimeError("disk full")

        tracker._commit_project_inner = broken
        (ws / "p" / "a.txt").write_text("b\n")
        failed = await tracker.flush("p")
        tracker._commit_project_inner = orig
        recovered = await tracker.flush("p")
        return failed, recovered

    failed, recovered = run_tracker(ws, body)
    assert failed is False
    assert recovered is True


def test_flush_is_false_when_not_running():
    from services.change_tracking.worker import ChangeTracker

    assert asyncio.run(ChangeTracker().flush("p")) is False


# --- purge ---------------------------------------------------------------------------


def test_purge_while_edits_are_pending(ws, monkeypatch):
    from services.change_tracking import store

    # Batches never seal on their own during the test: the pending edits are
    # still pending when purge runs, and a late watcher event cannot turn
    # into a commit before the assertions.
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING_QUIET_S", "60")
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING_MAX_WAIT_S", "120")
    p = ws / "p"
    p.mkdir()
    (p / "a.txt").write_text("a\n")

    async def body(tracker, db):
        await until(lambda: not tracker._watcher_starting, msg="watcher up")
        await tracker.flush("p")
        (p / "b.txt").write_text("b\n")
        await tracker.flush("p")
        assert await db.list_file_changes("p")

        (p / "c.txt").write_text("c\n")
        (p / "a.txt").write_text("a2\n")
        await until(lambda: {"a.txt", "c.txt"} <= set(
            getattr(tracker._pending.get("p"), "paths", {})), msg="edits pending")
        result = await tracker.purge("p")
        assert result["repo"] is True and result["rows"] >= 1
        # (Not asserting _pending is empty: FSEvents may deliver a duplicate
        # event late, which is a new edit as far as the tracker can tell.)
        assert not store.repo_exists("p")
        assert not os.path.exists(store.config.repo_path("p"))
        assert await db.list_file_changes("p") == []
        # Nothing queued for it either.
        assert not any(j[0] == "batch" and j[1].project_id == "p" for j in tracker._high)
        assert ("reconcile", "p") not in tracker._low
        return True

    assert run_tracker(ws, body)


def test_purge_from_another_loop(ws):
    """The history router may run on a different loop than the tracker
    (TestClient's portal); purge must hop over like flush does."""
    from services.change_tracking import store

    p = ws / "p"
    p.mkdir()
    (p / "a.txt").write_text("a\n")

    async def body(tracker, db):
        await tracker.flush("p")
        assert store.repo_exists("p")
        result = await asyncio.to_thread(asyncio.run, tracker.purge("p"))
        assert result == {"repo": True, "rows": 0}
        return not store.repo_exists("p")

    assert run_tracker(ws, body)


def test_purge_without_a_running_tracker(ws):
    from services.change_tracking import store
    from services.change_tracking.worker import ChangeTracker

    (ws / "p").mkdir()
    asyncio.run(store.ensure_repo("p"))

    class FakeDB:
        async def delete_file_changes(self, pid):
            return 3

    result = asyncio.run(ChangeTracker().purge("p", db=FakeDB()))
    assert result == {"repo": True, "rows": 3}
    assert not store.repo_exists("p")


# --- byte-exact storage ----------------------------------------------------------------


def test_project_gitattributes_cannot_change_stored_bytes(ws):
    from services.change_tracking import config, store

    p = ws / "p"
    p.mkdir()
    (p / ".gitattributes").write_text("* text eol=crlf ident\n")
    crlf = b"line one\r\nline two\r\n$Id: keep-me $\r\n"
    (p / "win.txt").write_bytes(crlf)

    async def body(tracker, db):
        await tracker.flush("p")
        sha = await store.head("p")
        return sha, await store.show_file("p", sha, "win.txt")

    sha, content = run_tracker(ws, body)
    assert sha
    assert content == crlf
    attrs = Path(config.repo_path("p"), "info", "attributes").read_text()
    assert "* -text -eol -filter -ident -working-tree-encoding" in attrs


# --- index stat data -------------------------------------------------------------------


def test_reset_index_keeps_stat_data(ws):
    """After reset_index every entry has cached stat data, so `ls-files -m`
    stats instead of re-hashing the project on every pass."""
    from services.change_tracking import store

    p = ws / "p"
    p.mkdir()
    for i in range(5):
        (p / f"f{i}.txt").write_text(f"{i}\n")

    async def body(tracker, db):
        await tracker.flush("p")
        await store.reset_index("p", str(p))
        return (await store.git("p", "ls-files", "--debug", work_tree=str(p))).decode()

    debug = run_tracker(ws, body)
    mtimes = [line.split(":", 1)[1].strip() for line in debug.splitlines()
              if line.strip().startswith("mtime:")]
    assert len(mtimes) == 5
    assert all(m != "0:0" for m in mtimes), debug


# --- symlinked project folder ----------------------------------------------------------


def test_project_replaced_by_symlink_is_not_recorded_as_deleted(ws, tmp_path):
    from services.change_tracking import store

    p = ws / "p"
    p.mkdir()
    (p / "a.txt").write_text("a\n")
    elsewhere = Path(os.path.realpath(tmp_path)) / "elsewhere"

    async def body(tracker, db):
        await tracker.flush("p")
        before = await store.head("p")
        p.rename(elsewhere)
        p.symlink_to(elsewhere, target_is_directory=True)
        await tracker.reconcile("p")
        await tracker.flush("p")
        assert "p" in tracker._symlink_warned
        return before, await store.head("p"), await db.list_file_changes("p")

    before, after, rows = run_tracker(ws, body)
    assert before and after == before
    assert not any(r["change_type"] == "delete" for r in rows)


# --- shutdown budget -------------------------------------------------------------------


def test_stop_stays_within_budget_with_a_stuck_job(ws, monkeypatch):
    from services.change_tracking.worker import ChangeTracker

    async def stuck(self, pid, sealed):
        await asyncio.sleep(3600)

    monkeypatch.setattr(ChangeTracker, "_commit_project", stuck)
    (ws / "p").mkdir()

    async def go():
        tracker = ChangeTracker()
        await tracker.start(None)
        tracker._on_hints([("p", "x.txt", time.time(), "create")])
        tracker._seal("p")
        await until(lambda: tracker._busy, msg="job running")
        t0 = time.monotonic()
        await tracker.stop()
        return time.monotonic() - t0

    assert asyncio.run(go()) < 4.0


# --- diff cap --------------------------------------------------------------------------


def test_diff_is_capped(ws):
    from services.change_tracking import store

    p = ws / "p"
    p.mkdir()
    (p / "big.txt").write_text("".join(f"line {i}\n" for i in range(5000)))

    async def body(tracker, db):
        # The baseline: its patch is the whole project, the case the cap is for.
        await tracker.flush("p")
        sha = await store.head("p")
        full, full_cut = await store.diff_limited("p", sha, max_bytes=10_000_000)
        cut, was_cut = await store.diff_limited("p", sha, max_bytes=1000)
        return full, full_cut, cut, was_cut

    full, full_cut, cut, was_cut = run_tracker(ws, body)
    assert not full_cut and "+line 4999" in full
    assert was_cut and len(cut.encode()) <= 1000 and full.startswith(cut)


# --- rename notification ---------------------------------------------------------------


def test_rename_notifies_tracker_only_for_tracked_root(ws, monkeypatch):
    import routers.workflows as wf
    from services.change_tracking import tracker

    calls = []
    monkeypatch.setattr(tracker, "notify_project_renamed",
                        lambda old, new: calls.append((old, new)))
    legacy = ws.parent / "work" / "workflows"
    (legacy / "proj").mkdir(parents=True)
    (ws / "proj").mkdir()

    wf._notify_tracker_renamed(str(legacy / "proj"), "proj", "proj2")
    assert calls == []
    wf._notify_tracker_renamed(str(ws / "proj"), "proj", "proj2")
    assert calls == [("proj", "proj2")]


# --- off-loop attribution ----------------------------------------------------------------


def test_big_batch_is_attributed_off_loop_with_seal_time_claims(ws, monkeypatch):
    """A batch over INLINE_ATTRIBUTION paths is attributed in a thread, and
    still from the claims as they were at seal time."""
    import services.change_tracking.worker as worker_mod
    from services.change_tracking.ledger import ledger

    monkeypatch.setattr(worker_mod, "INLINE_ATTRIBUTION", 3)
    p = ws / "p"
    p.mkdir()
    (p / "seed.txt").write_text("seed\n")

    async def body(tracker, db):
        await tracker.flush("p")
        paths = [f"u{i}.txt" for i in range(10)]
        ledger.claim([str(p / r) for r in paths], actor="user")
        now = time.time()
        for r in paths:
            (p / r).write_text(r)
        tracker._on_hints([("p", r, now, "create") for r in paths])
        sealed = tracker._seal("p")
        assert sealed is not None and sealed.tasks  # went to a thread
        await tracker.flush("p")
        return await db.list_file_changes("p")

    rows = run_tracker(ws, body)
    got = {r["path"]: (r["actor"], r["actor_source"]) for r in rows}
    assert {got.get(f"u{i}.txt") for i in range(10)} == {("user", "explicit")}


# --- environment prefixes (conda-meta/, pyvenv.cfg) ----------------------------------


@pytest.mark.parametrize(
    "rel,prefix",
    [
        ("env/conda-meta/history", "env"),
        ("env/conda-meta", "env"),
        ("tools/myvenv/pyvenv.cfg", "tools/myvenv"),
        ("a/env/conda-meta/x.json", "a/env"),
        # an env's own envs/: the inner prefix (the outer is found by its
        # own marker, and covers this one)
        ("env/envs/inner/conda-meta/history", "env/envs/inner"),
        ("outer/conda-meta/../x", "outer"),
        # the project folder itself is never skipped as a whole
        ("conda-meta/history", None),
        ("pyvenv.cfg", None),
        # names that only look alike
        ("env/lib/data.txt", None),
        ("notes/pyvenv.cfg.bak", None),
        ("my-conda-meta/x", None),
        ("pyvenv.cfg/x", None),
    ],
)
def test_env_prefix_of(rel, prefix):
    from services.change_tracking import config

    assert config.env_prefix_of(rel) == prefix


def test_exclude_pattern_matches_only_that_dir(tmp_path):
    """The --exclude patterns handed to ls-files match the directory named,
    literally, and nothing beside it."""
    from services.change_tracking import config

    repo = tmp_path / "r"
    repo.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True, env=env)
    dirs = ["env", "a b/my env", "weird[1]*?", "#hash", "!bang"]
    for d in dirs + ["envx", "a b/other", "weird1"]:
        (repo / d).mkdir(parents=True, exist_ok=True)
        (repo / d / "f.txt").write_text("x")
    args = [f"--exclude={config.exclude_pattern(d)}" for d in dirs]
    out = subprocess.run(
        ["git", "-c", "core.excludesFile=/dev/null", "ls-files", "-z", "-o", *args],
        cwd=repo, capture_output=True, check=True, env=env,
    ).stdout.decode()
    listed = {p for p in out.split("\0") if p}
    assert listed == {"envx/f.txt", "a b/other/f.txt", "weird1/f.txt"}


def _make_envs(p: Path) -> None:
    """A micromamba prefix and a venv under names is_ignored does not know."""
    (p / "env" / "conda-meta").mkdir(parents=True)
    (p / "env" / "conda-meta" / "history").write_text("==> 2026-12-16 <==\n")
    (p / "env" / "lib" / "python3.12").mkdir(parents=True)
    (p / "env" / "lib" / "python3.12" / "site.py").write_text("# installed\n")
    (p / "env" / "bin").mkdir()
    (p / "env" / "bin" / "python").write_text("#!binary\n")
    (p / "myvenv" / "bin").mkdir(parents=True)
    (p / "myvenv" / "pyvenv.cfg").write_text("home = /usr/bin\n")
    (p / "myvenv" / "bin" / "activate").write_text("# activate\n")


def test_env_prefixes_are_not_recorded(ws, monkeypatch):
    """A project's ./env (conda-meta/) and ./myvenv (pyvenv.cfg) are never
    recorded — not in the baseline, not when made live — while a plain
    folder named env, with no marker, is; and once known, git is not even
    asked to walk them."""
    from services.change_tracking import store

    p = ws / "p"
    p.mkdir()
    (p / "main.py").write_text("print(1)\n")
    _make_envs(p)
    (p / "data" / "env").mkdir(parents=True)
    (p / "data" / "env" / "notes.txt").write_text("just a folder\n")

    listed: list[list[str]] = []
    real_list = store.list_candidates

    async def spy(pid, work, skip_dirs=frozenset()):
        out = await real_list(pid, work, skip_dirs)
        listed.append(out)
        return out

    monkeypatch.setattr(store, "list_candidates", spy)

    def env_paths(paths) -> set[str]:
        return {x for x in paths if x.startswith(("env/", "myvenv/", "env2/", "venv2/"))}

    async def body(tracker, db):
        # Pre-existing project: the baseline.
        await tracker.flush("p")
        base = await _tree_paths("p")

        # Made while tracking runs: a second prefix of each kind, more files
        # in the known ones, and ordinary edits.
        (p / "env2" / "conda-meta").mkdir(parents=True)
        (p / "env2" / "conda-meta" / "pkg.json").write_text("{}\n")
        (p / "env2" / "share").mkdir()
        (p / "env2" / "share" / "doc.txt").write_text("doc\n")
        (p / "venv2").mkdir()
        (p / "venv2" / "pyvenv.cfg").write_text("home = /usr/bin\n")
        (p / "venv2" / "lib.py").write_text("x = 1\n")
        (p / "env" / "lib" / "python3.12" / "new.py").write_text("# installed later\n")
        (p / "main.py").write_text("print(2)\n")
        (p / "data" / "env" / "more.txt").write_text("more\n")
        await tracker.flush("p")
        await until(lambda: tracker.wait_idle(5), msg="idle")
        listed.clear()
        # One more pass: every prefix is known now, so git walks none.
        (p / "env" / "lib" / "python3.12" / "newer.py").write_text("# again\n")
        (p / "myvenv" / "bin" / "pip").write_text("# pip\n")
        (p / "main.py").write_text("print(3)\n")
        await tracker.flush("p")
        return base, await _tree_paths("p"), await db.list_file_changes("p")

    base, tree, rows = run_tracker(ws, body)
    assert base == {"main.py", "data/env/notes.txt"}
    assert tree == {"main.py", "data/env/notes.txt", "data/env/more.txt"}
    assert env_paths(r["path"] for r in rows) == set()
    assert {r["path"] for r in rows} >= {"main.py", "data/env/more.txt"}
    assert listed, "no commit pass ran"
    assert env_paths(x for out in listed for x in out) == set()


def test_env_that_loses_its_marker_is_recorded_again(ws):
    """The cached prefix is re-checked on disk: remove conda-meta/ and the
    folder is an ordinary one again."""
    import shutil

    p = ws / "p"
    p.mkdir()
    (p / "main.py").write_text("print(1)\n")
    _make_envs(p)

    async def body(tracker, db):
        await tracker.flush("p")
        before = await _tree_paths("p")
        shutil.rmtree(p / "env" / "conda-meta")
        (p / "env" / "bin" / "python").write_text("now a plain file\n")
        await tracker.flush("p")
        await until(lambda: tracker.wait_idle(5), msg="idle")
        await tracker.flush("p")
        return before, await _tree_paths("p")

    before, after = run_tracker(ws, body)
    assert before == {"main.py"}
    assert after == {"main.py", "env/bin/python", "env/lib/python3.12/site.py"}


def test_hints_under_an_env_prefix_open_no_batch(ws):
    """The loop drops hints inside a known prefix by string match (no stat):
    a `micromamba create` does not keep a project's batch open."""

    async def body(tracker, db):
        now = time.time()
        tracker._on_hints([
            ("p", "env", now, "create"),
            ("p", "env/conda-meta", now, "create"),
            ("p", "env/conda-meta/history", now, "create"),
            ("p", "env/lib/x.py", now, "create"),
            ("p", "v/pyvenv.cfg", now, "create"),
            ("p", "v/bin/python", now, "create"),
            ("p", "main.py", now, "change"),
        ])
        pending = dict(tracker._pending["p"].paths)
        return pending, set(tracker._envs["p"])

    pending, envs = run_tracker(ws, body)
    assert envs == {"env", "v"}
    # "env" itself arrived before its marker: harmless, it holds no files
    # the commit pass will take.
    assert set(pending) == {"env", "main.py"}
