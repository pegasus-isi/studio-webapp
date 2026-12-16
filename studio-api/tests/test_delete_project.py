"""Tests for deleting a whole workflow project.

This removes a directory tree, so the tests weight the guards more heavily than
the happy path: an unknown id must not name something to delete, a project
resolving outside the workflows directory must be refused, and a run that
cannot be removed must abort the whole operation rather than leaving a
half-deleted project with live jobs in the queue.
"""

from __future__ import annotations

import asyncio
import os
import time

from services import project_delete
from services import workflow_submitter as ws


def _project(tmp_path, runs=()):
    project = tmp_path / "workflows" / "my-analysis"
    project.mkdir(parents=True)
    (project / "workflow_generator.py").write_text("pass\n")
    for name in runs:
        run = project / name
        run.mkdir()
        (run / "braindump.yml").write_text("wf_uuid: abc\n")
    return str(project)


def test_deletes_a_project_with_no_runs(tmp_path):
    project = _project(tmp_path)
    result = asyncio.run(ws.delete_project(project))
    assert result["status"] == "deleted"
    assert not os.path.exists(project)


def test_deletes_runs_before_the_project_directory(tmp_path, monkeypatch):
    """Runs go through delete_run so the Condor queue is left consistent.

    rmtree'ing the project outright would leave any queued jobs referencing a
    submit directory that no longer exists, with no way to reach them.
    """
    project = _project(tmp_path, runs=["run0001", "run0002"])
    deleted: list[str] = []

    async def fake_delete_run(run_dir, **kw):
        deleted.append(os.path.basename(run_dir))
        return {"status": "deleted"}

    monkeypatch.setattr(ws, "delete_run", fake_delete_run)

    result = asyncio.run(ws.delete_project(project))
    assert result["status"] == "deleted"
    assert sorted(deleted) == ["run0001", "run0002"]
    assert not os.path.exists(project)


def test_a_run_that_cannot_be_deleted_aborts_the_whole_operation(
    tmp_path, monkeypatch
):
    # A half-deleted project with live jobs is worse than the state we started
    # in, so the project directory must survive for the user to retry.
    project = _project(tmp_path, runs=["run0001"])

    async def stuck(run_dir, **kw):
        return {"status": "error", "output": "device or resource busy"}

    monkeypatch.setattr(ws, "delete_run", stuck)

    result = asyncio.run(ws.delete_project(project))
    assert result["status"] == "error"
    assert "busy" in result["output"]
    assert os.path.isdir(project), "project must survive a blocked run"


def test_deleting_an_already_gone_project_is_not_an_error(tmp_path):
    # Two clicks, or a stale list: the second should report success rather
    # than an error about a directory that is already in the desired state.
    result = asyncio.run(ws.delete_project(str(tmp_path / "not-there")))
    assert result["status"] == "deleted"


def _finished(run_dir):
    """A run DAGMan has closed out: submitted, with a verdict in its log."""
    with open(os.path.join(run_dir, "x-0.dag.dagman.out"), "w") as f:
        f.write(
            "12/16/26 01:00:00 **** condor_scheduniv_exec.1.0 (condor_DAGMAN) "
            "pid 1 EXITING WITH STATUS 0\n"
        )


def _live(run_dir):
    """A submitted run whose DAGMan has not exited."""
    with open(os.path.join(run_dir, "x-0.dag.dagman.out"), "w") as f:
        f.write("12/16/26 01:00:00 ** condor_scheduniv_exec.1.0 (CONDOR_DAGMAN) STARTING UP\n")


def test_finished_runs_are_not_cancelled(tmp_path, monkeypatch):
    """#740: pegasus-remove ran on every submitted run, finished or not,
    which is most of why an 11-run project took 40 s to delete."""
    project = _project(tmp_path, runs=[f"run{i:04d}" for i in range(1, 7)])
    for name in os.listdir(project):
        if name.startswith("run"):
            _finished(os.path.join(project, name))
    removed: list[str] = []

    async def fake_remove(run_dir):
        removed.append(run_dir)

    monkeypatch.setattr(ws, "_pegasus_remove", fake_remove)

    result = asyncio.run(ws.delete_project(project))
    assert result["status"] == "deleted"
    assert removed == []
    assert not os.path.exists(project)


def test_live_runs_are_all_cancelled_before_anything_is_removed(
    tmp_path, monkeypatch
):
    project = _project(tmp_path, runs=["run0001", "run0002", "run0003"])
    _finished(os.path.join(project, "run0001"))
    _live(os.path.join(project, "run0002"))
    _live(os.path.join(project, "run0003"))
    events: list[str] = []

    async def fake_remove(run_dir):
        events.append("cancel " + os.path.basename(run_dir))
        _finished(run_dir)  # DAGMan writes EXITING when it is removed

    real_delete_run = ws.delete_run

    async def tracking_delete_run(run_dir, **kw):
        events.append("rm " + os.path.basename(run_dir))
        return await real_delete_run(run_dir, **kw)

    monkeypatch.setattr(ws, "_pegasus_remove", fake_remove)
    monkeypatch.setattr(ws, "delete_run", tracking_delete_run)

    result = asyncio.run(ws.delete_project(project))
    assert result["status"] == "deleted"
    cancels = [e for e in events if e.startswith("cancel")]
    assert sorted(cancels) == ["cancel run0002", "cancel run0003"]
    first_rm = next(i for i, e in enumerate(events) if e.startswith("rm"))
    assert all(events.index(c) < first_rm for c in cancels)


def test_runs_are_removed_in_parallel_with_progress(tmp_path, monkeypatch):
    project = _project(tmp_path, runs=[f"run{i:04d}" for i in range(1, 9)])
    monkeypatch.setattr(ws, "_PROJECT_DELETE_CONCURRENCY", 4)
    in_flight = 0
    peak = 0

    async def slow_delete_run(run_dir, **kw):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.05)
        in_flight -= 1
        return {"status": "deleted"}

    monkeypatch.setattr(ws, "delete_run", slow_delete_run)
    seen: list[tuple[int, int, str]] = []

    t0 = time.monotonic()
    result = asyncio.run(
        ws.delete_project(project, on_progress=lambda *a: seen.append(a))
    )
    assert result["status"] == "deleted"
    assert peak == 4
    assert time.monotonic() - t0 < 0.4  # 8 runs x 0.05 s serially would be 0.4
    assert seen[-1] == (8, 8, "removing")


# ── endpoint guards ───────────────────────────────────────────────────────


def test_endpoint_404s_for_an_unknown_project(client):
    # The id must name a project the scanner found; it can never be a path.
    res = client.delete("/api/workflows/projects/no-such-project")
    assert res.status_code == 404


def test_endpoint_404s_for_a_traversal_attempt(client):
    res = client.delete("/api/workflows/projects/..%2F..%2Fetc")
    assert res.status_code in (404, 405)


def test_endpoint_deletes_a_project_left_in_the_legacy_directory(
    client, monkeypatch, tmp_path
):
    """A project in $HOME/work/workflows is listed, so it has to be deletable.

    The containment guard used to check only the current workflows directory —
    with the workspace at $HOME (#401) that would show a legacy project with a
    Delete button that always returned 403.
    """
    from routers import workflows as wf
    from services import workflow_scanner as scanner

    legacy_root = tmp_path / "work" / "workflows"
    project = legacy_root / "old-analysis"
    project.mkdir(parents=True)
    (project / "workflow_generator.py").write_text("pass\n")

    monkeypatch.setattr(scanner, "WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(scanner, "WORKFLOWS_DIR", str(tmp_path / "workflows"))

    async def _projects(*a, **kw):
        return [{"project_id": "old-analysis", "project_dir": str(project)}]

    monkeypatch.setattr(wf, "discover_projects_async", _projects)

    res = client.delete("/api/workflows/projects/old-analysis")
    assert res.status_code == 200, res.text
    assert not project.exists()


def test_listing_counts_every_run_on_disk_for_the_dialog(tmp_path, monkeypatch):
    """#740: the dialog said "1 run" for a project the delete removed 11 runs
    from. ``runs_on_disk`` counts what the delete will find."""
    from services import workflow_scanner as scanner

    project = _project(tmp_path, runs=["run0001", "run0002"])
    nested = os.path.join(project, "submit", "me", "pegasus", "x", "run0003")
    os.makedirs(nested)
    with open(os.path.join(nested, "braindump.yml"), "w") as f:
        f.write("wf_uuid: def\n")

    projects = scanner.discover_projects(str(tmp_path / "workflows"))
    proj = next(p for p in projects if p["project_id"] == "my-analysis")
    assert proj["runs_on_disk"] == 3 == len(ws.project_run_dirs(project))


def test_a_retry_during_a_delete_joins_it_instead_of_404(
    client, monkeypatch, tmp_path
):
    """#740: the browser gave up on a long delete and the retry re-discovered
    a half-removed project: 404 for a delete that was succeeding."""
    from routers import workflows as wf
    from services import workflow_scanner as scanner

    project_delete._reset_for_tests()
    root = tmp_path / "workflows"
    project = root / "slow"
    project.mkdir(parents=True)
    (project / "workflow_generator.py").write_text("pass\n")
    monkeypatch.setattr(scanner, "WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(scanner, "WORKFLOWS_DIR", str(root))

    discovered = {"n": 0}

    async def _projects(*a, **kw):
        discovered["n"] += 1
        if discovered["n"] > 1:
            return []  # the first request already removed its braindumps
        return [{"project_id": "slow", "project_dir": str(project)}]

    monkeypatch.setattr(wf, "discover_projects_async", _projects)

    res = client.delete("/api/workflows/projects/slow")
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "deleted"

    # The same project again, now gone from discovery: still "deleted".
    res = client.delete("/api/workflows/projects/slow")
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "deleted"

    res = client.get("/api/workflows/projects/slow/delete")
    assert res.status_code == 200
    assert res.json()["status"] == "deleted"
    project_delete._reset_for_tests()


def test_a_second_start_joins_the_running_delete(tmp_path, monkeypatch):
    project_delete._reset_for_tests()
    release = None

    async def blocked_delete(project_dir, on_progress=None):
        await release.wait()
        return {"status": "deleted"}

    monkeypatch.setattr(ws, "delete_project", blocked_delete)

    async def go():
        nonlocal release
        release = asyncio.Event()
        a = project_delete.start("p", str(tmp_path))
        b = project_delete.start("p", str(tmp_path))
        assert a is b
        assert project_delete.get("p").status == "running"
        release.set()
        await project_delete.wait(a)
        return a

    job = asyncio.run(go())
    assert job.status == "deleted"
    project_delete._reset_for_tests()
