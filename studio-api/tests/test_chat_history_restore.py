"""Chat tools over the change history: list versions, preview a restore, restore.

End to end on a real tracker and shadow repo (same harness as
test_change_tracking_store.py), because what matters is what ends up on disk
and in history: the files as they were, the restore recorded as a new version
under the assistant's name, nothing a project created since deleted unless
asked.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest

import routers.files
from routers import history
from services import chat_tools


@pytest.fixture
def ws(tmp_path, monkeypatch):
    home = Path(os.path.realpath(tmp_path)) / "home"
    (home / "workflows").mkdir(parents=True)
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("STUDIO_WORKSPACE_DIR", str(home))
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING", "1")
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING_QUIET_S", "0.2")
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING_MAX_WAIT_S", "1")
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING_POLL_S", "3600")
    monkeypatch.setattr(routers.files, "WORKSPACE_ROOT", str(home))
    return home / "workflows"


def _run(ws, monkeypatch, body):
    """``body(tracker)`` with a private tracker on a real DB, wired into the
    history router (plan_restore flushes through it)."""
    from db import Database
    from services.change_tracking.worker import ChangeTracker

    async def go():
        db = Database(db_path=str(ws.parent.parent / "studio.db"))
        await db.connect()
        tracker = ChangeTracker()
        monkeypatch.setattr(history, "tracker", tracker)
        await tracker.start(db)
        try:
            return await body(tracker)
        finally:
            await tracker.stop()
            await db.close()

    return asyncio.run(go())


async def _call(name, args, scope=None):
    out = await chat_tools.execute(name, args, scope)
    assert out is not None
    return out


SCOPE = {"type": "workflow", "id": "p"}


def _project(ws):
    p = ws / "p"
    p.mkdir()
    (p / "workflow.py").write_text("def main():\n    return 1\n")
    (p / "notes.txt").write_text("keep me\n")
    return p


def test_history_tools_are_declared_and_restore_is_the_only_write():
    names = chat_tools.TOOL_NAMES
    assert {"list_project_history", "preview_project_restore",
            "restore_project_version"} <= names
    assert chat_tools.WRITE_TOOLS == {"restore_project_version"}
    assert chat_tools.WRITE_TOOLS <= names


def test_list_preview_restore_round_trip(ws, monkeypatch):
    from services.change_tracking import store

    p = _project(ws)

    async def body(tracker):
        await tracker.flush("p")
        good = await store.head("p")

        # The "assistant" rewrites workflow.py, deletes notes.txt, adds a file.
        (p / "workflow.py").write_text("broken\n")
        (p / "notes.txt").unlink()
        (p / "scratch.py").write_text("print('new')\n")
        await tracker.flush("p")
        bad = await store.head("p")
        assert bad != good

        listed = json.loads(await _call("list_project_history", {}, SCOPE))
        revs = [v["rev"] for v in listed["versions"]]
        assert revs[0] == bad[:12] and good[:12] in revs

        preview = json.loads(await _call(
            "preview_project_restore", {"rev": good[:12]}, SCOPE
        ))
        actions = {f["path"]: f["action"] for f in preview["files"]}
        assert actions == {
            "workflow.py": "restore", "notes.txt": "recreate", "scratch.py": "keep",
        }
        assert "Preview only" in preview["note"]
        # A preview writes nothing.
        assert (p / "workflow.py").read_text() == "broken\n"
        assert not (p / "notes.txt").exists()

        with chat_tools.acting_as("ai:pegasus-chat", "req-1"):
            done = json.loads(await _call(
                "restore_project_version", {"rev": good[:12]}, SCOPE
            ))
        assert done["failed"] == 0
        assert (p / "workflow.py").read_text() == "def main():\n    return 1\n"
        assert (p / "notes.txt").read_text() == "keep me\n"
        # Created after that version, and delete_new_files was not asked for.
        assert (p / "scratch.py").exists()

        # Recorded as a new version, under the assistant's name and turn.
        await tracker.flush("p")
        top = (await store.log("p", limit=1))[0]
        assert top["sha"] not in (good, bad)
        assert top["actor"] == "ai:pegasus-chat"
        assert top["session_id"] == "req-1"
        # ...so the version it overwrote is still there to go back to.
        assert await store.show_file("p", bad, "workflow.py") == b"broken\n"
        return True

    assert _run(ws, monkeypatch, body)


def test_restore_limited_to_paths_and_delete_new_files(ws, monkeypatch):
    from services.change_tracking import store

    p = _project(ws)

    async def body(tracker):
        await tracker.flush("p")
        good = await store.head("p")
        (p / "workflow.py").write_text("broken\n")
        (p / "notes.txt").write_text("edited\n")
        (p / "scratch.py").write_text("x\n")
        await tracker.flush("p")

        only = json.loads(await _call(
            "restore_project_version",
            {"rev": good, "paths": ["./workflow.py"]}, SCOPE,
        ))
        assert [f["path"] for f in only["files"]] == ["workflow.py"]
        assert (p / "workflow.py").read_text().startswith("def main")
        assert (p / "notes.txt").read_text() == "edited\n"

        everything = json.loads(await _call(
            "restore_project_version",
            {"rev": good, "delete_new_files": True}, SCOPE,
        ))
        assert {f["path"]: f["action"] for f in everything["files"]}["scratch.py"] == "delete"
        assert not (p / "scratch.py").exists()
        assert (p / "notes.txt").read_text() == "keep me\n"
        return True

    assert _run(ws, monkeypatch, body)


def test_nothing_to_restore_says_so(ws, monkeypatch):
    from services.change_tracking import store

    _project(ws)

    async def body(tracker):
        await tracker.flush("p")
        head = await store.head("p")
        out = json.loads(await _call("preview_project_restore", {"rev": head}, SCOPE))
        assert out["files"] == []
        assert "Nothing to restore" in out["note"]
        return True

    assert _run(ws, monkeypatch, body)


@pytest.mark.parametrize("rev", ["HEAD", "--output=/tmp/x", "main~1", "zzzzzzz"])
def test_bad_rev_is_refused_before_git(ws, monkeypatch, rev):
    from services.change_tracking import store

    _project(ws)

    async def body(tracker):
        await tracker.flush("p")
        before = await store.head("p")
        out = await _call("restore_project_version", {"rev": rev}, SCOPE)
        assert out.startswith("Error: Invalid rev")
        assert await store.head("p") == before
        return True

    assert _run(ws, monkeypatch, body)


def test_path_escape_is_refused(ws, monkeypatch):
    from services.change_tracking import store

    _project(ws)

    async def body(tracker):
        await tracker.flush("p")
        head = await store.head("p")
        out = await _call(
            "restore_project_version",
            {"rev": head, "paths": ["../other/x.py"]}, SCOPE,
        )
        assert out.startswith("Error:")
        return True

    assert _run(ws, monkeypatch, body)


def test_project_id_needed_without_scope():
    out = asyncio.run(_call("list_project_history", {}))
    assert "no project_id given" in out


def test_unknown_project_points_at_list_workflow_projects(ws, monkeypatch):
    async def body(tracker):
        out = await _call("list_project_history", {"project_id": "nope"})
        assert out.startswith("Error: No history for this project")
        assert "list_workflow_projects" in out
        return True

    assert _run(ws, monkeypatch, body)


def test_tracking_off_is_an_error_not_a_crash(monkeypatch):
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING", "0")
    out = asyncio.run(_call("list_project_history", {"project_id": "p"}))
    assert out == "Error: change tracking is disabled"


@pytest.mark.parametrize(
    "paths, expected",
    [
        (["./"], None),
        (["."], None),
        (["/"], None),
        (["./", "a.py"], None),  # the whole project already covers a.py
        (["./src/", " a.py "], ["src", "a.py"]),
        (["  "], None),
    ],
)
def test_restore_paths_normalizes_before_filtering(paths, expected):
    """'./' means the whole project; it used to become '' and fail as
    'Invalid path' instead of previewing a whole-project restore."""
    assert chat_tools._restore_paths({"paths": paths}) == expected
