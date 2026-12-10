"""A removed run must not empty the Analyses lists (#730).

#723 taught the scanner to report a run the user removed as "removed" rather
than "failed", but WorkflowStatus and ProjectStatus were not extended, so
building the response raised a ValidationError and GET /api/workflows (and
/api/workflows/projects, while a project's newest run was the removed one)
answered 500 for every run, not just that one. The scanner tests passed; no
test went through the endpoints.
"""

from __future__ import annotations

import os

from models import ProjectStatus, WorkflowStatus
from services import event_reader
from tests.test_stampede_workflow_scope import (
    _DAGMAN_OUT_RM,
    _REMOVED,
    _REMOVED_RUN,
    _SUBMITTED,
    _dagman_out,
    _flat_run,
    _job_log,
)


def _removed_project(home, monkeypatch) -> str:
    """<home>/workflows/pm-held with one submitted run the user removed.

    The scanner froze its roots from $HOME at import (see conftest), so point
    them here rather than at whatever HOME was then.
    """
    from services import workflow_scanner as scanner

    home = os.path.realpath(str(home))
    monkeypatch.setattr(scanner, "SCAN_ROOT", home)
    monkeypatch.setattr(scanner, "WORKFLOWS_DIR", os.path.join(home, "workflows"))
    project = os.path.join(home, "workflows", "pm-held")
    run_dir = os.path.join(project, "submit", "run0001")
    os.makedirs(run_dir)
    with open(os.path.join(project, "workflow.yml"), "w") as f:
        f.write("pegasus: '5.0'\nname: pm-held\njobs: []\n")
    _flat_run(run_dir, _REMOVED_RUN)
    _dagman_out(run_dir, _DAGMAN_OUT_RM)
    _job_log(run_dir, _SUBMITTED, _REMOVED)
    return run_dir


def test_removed_run_is_listed_as_removed(client, monkeypatch, tmp_path):
    run_dir = _removed_project(tmp_path, monkeypatch)

    resp = client.get("/api/workflows")
    assert resp.status_code == 200, resp.text
    runs = {w["run_dir"]: w for w in resp.json()["workflows"]}
    assert runs[run_dir]["status"] == "removed"


def test_project_whose_newest_run_was_removed_is_listed(
    client, monkeypatch, tmp_path
):
    _removed_project(tmp_path, monkeypatch)

    resp = client.get("/api/workflows/projects")
    assert resp.status_code == 200, resp.text
    projects = {p["project_id"]: p for p in resp.json()["projects"]}
    assert projects["pm-held"]["status"] == "removed"
    assert [r["status"] for r in projects["pm-held"]["runs"]] == ["removed"]


def test_one_unlistable_run_does_not_hide_the_others(client, monkeypatch):
    """The next status the scanner learns before the model does costs that
    run its row, not the whole list."""
    import routers.workflows as wf

    async def _runs():
        return [
            {"run_id": "good", "name": "ok", "run_dir": "/x/run0001"},
            {"run_id": "odd", "name": "odd", "run_dir": "/x/run0002"},
        ]

    async def _detail(run_dir):
        return {"status": "succeeded" if run_dir.endswith("1") else "teleported"}

    monkeypatch.setattr(wf, "discover_runs_async", _runs)
    monkeypatch.setattr(wf, "get_workflow_detail", _detail)

    resp = client.get("/api/workflows")
    assert resp.status_code == 200, resp.text
    assert [w["run_id"] for w in resp.json()["workflows"]] == ["good"]


def test_one_unlistable_project_does_not_hide_the_others(client, monkeypatch):
    import routers.workflows as wf

    def _project(pid, status):
        return {
            "project_id": pid, "name": pid, "project_dir": f"/x/{pid}",
            "status": status, "has_generator": False, "has_workflow_yml": True,
            "has_container_def": False, "submitted_runs": [],
        }

    async def _projects(ws=None):
        return [_project("good", "succeeded"), _project("odd", "teleported")]

    monkeypatch.setattr(wf, "discover_projects_async", _projects)

    resp = client.get("/api/workflows/projects")
    assert resp.status_code == 200, resp.text
    assert [p["project_id"] for p in resp.json()["projects"]] == ["good"]


def test_every_ended_run_status_is_a_listable_status():
    """A status added to RUN_ENDED (the run is over) must be one the API can
    return for a run and for the project it ends."""
    run = {s.value for s in WorkflowStatus}
    project = {s.value for s in ProjectStatus}
    assert event_reader.RUN_ENDED <= run
    assert event_reader.RUN_ENDED <= project


# --- the run's graph says what its badge says ---------------------------------


def _graph_run(home, monkeypatch, removed: bool) -> str:
    """A run that ended with one step never finished: removed while that
    step was queued, or, without DAGMan's removal record, a plain failure."""
    import sqlite3

    import routers.workflows as wf

    run_dir = (
        _removed_project(home, monkeypatch)
        if removed
        else _failed_project(home, monkeypatch)
    )
    monkeypatch.setattr(wf, "WORKSPACE_ROOT", os.path.realpath(str(home)))
    with open(os.path.join(os.path.dirname(os.path.dirname(run_dir)), "workflow.yml"), "w") as f:
        f.write(
            "pegasus: '5.0'\nname: pm-held\njobs:\n"
            "- {type: job, name: proc, id: preprocess}\n"
            "- {type: job, name: proc, id: analyze}\n"
            "- {type: job, name: proc, id: report}\n"
        )
    con = sqlite3.connect(os.path.join(run_dir, "pm-zombie-0.stampede.db"))
    con.execute("INSERT INTO job VALUES (3,1,'proc_report','compute')")
    con.execute(
        "INSERT INTO job_instance VALUES (3,3,NULL,3,'condorpool',NULL,"
        "NULL,NULL,NULL,NULL,NULL,NULL)"
    )
    con.execute("INSERT INTO jobstate VALUES (3,'SUBMIT',52.0,1)")
    con.commit()
    con.close()
    return run_dir


def _failed_project(home, monkeypatch) -> str:
    """Same records as _removed_project, minus DAGMan's word that it was removed."""
    from services import workflow_scanner as scanner

    home = os.path.realpath(str(home))
    monkeypatch.setattr(scanner, "SCAN_ROOT", home)
    monkeypatch.setattr(scanner, "WORKFLOWS_DIR", os.path.join(home, "workflows"))
    run_dir = os.path.join(home, "workflows", "pm-held", "submit", "run0001")
    os.makedirs(run_dir)
    _flat_run(run_dir, _REMOVED_RUN)
    return run_dir


def _graph_status(client, run_dir: str) -> str:
    runs = {w["run_dir"]: w for w in client.get("/api/workflows").json()["workflows"]}
    resp = client.get(f"/api/workflows/{runs[run_dir]['run_id']}/graph.json")
    assert resp.status_code == 200, resp.text
    return resp.json()["workflow_status"]


def test_removed_runs_graph_reads_removed(client, monkeypatch, tmp_path):
    run_dir = _graph_run(tmp_path, monkeypatch, removed=True)
    assert _graph_status(client, run_dir) == "removed"


def test_failed_runs_graph_still_reads_failed(client, monkeypatch, tmp_path):
    run_dir = _graph_run(tmp_path, monkeypatch, removed=False)
    assert _graph_status(client, run_dir) == "failed"
