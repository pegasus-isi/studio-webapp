"""Re-run from a step: intermediates nothing in the plan reads (#775).

Shaped like the gw workflow, where starting from the last step still ran 58
jobs: condition writes a deliverable (cond.json, staged out) and an
intermediate (cond.hdf5) that only the skipped filter step reads. Pegasus
drops a step only when every output is listed, so without listing cond.hdf5
condition ran again, and fetch with it.

    fetch -> condition -> filter -> report
                  \\________________/   (report reads cond.json)
"""

from __future__ import annotations

import os
import sqlite3
import time

import pytest
import yaml

from services import rerun


def _workflow() -> dict:
    def job(jid, inputs, outputs):
        return {
            "type": "job", "id": jid, "name": jid,
            "uses": [{"lfn": i, "type": "input"} for i in inputs]
            + [{"lfn": o, "type": "output", "stageOut": staged} for o, staged in outputs],
        }

    return {
        "pegasus": "5.0.4",
        "name": "gwlike",
        "jobs": [
            job("fetch", ["raw.txt"], [("strain.hdf5", False)]),
            job("condition", ["strain.hdf5"], [("cond.hdf5", False), ("cond.json", True)]),
            job("filter", ["cond.hdf5"], [("res.json", True)]),
            job("report", ["cond.json", "res.json"], [("report.pdf", True)]),
        ],
        "jobDependencies": [
            {"id": "fetch", "children": ["condition"]},
            {"id": "condition", "children": ["filter", "report"]},
            {"id": "filter", "children": ["report"]},
        ],
    }


@pytest.fixture()
def project(tmp_path):
    p = str(tmp_path / "gwlike")
    os.makedirs(p)
    wf = _workflow()
    with open(os.path.join(p, "workflow.yml"), "w") as f:
        yaml.safe_dump(wf, f)

    t0 = 1_000_000.0
    run_dir = os.path.join(p, "submit", "u", "pegasus", "gwlike", "run0001")
    os.makedirs(run_dir)
    out = os.path.join(p, "output")
    stamp = time.strftime("%Y%m%dT%H%M%S+0000", time.gmtime(t0 - 10))
    with open(os.path.join(run_dir, "braindump.yml"), "w") as f:
        f.write(
            f'dax: "{p}/workflow.yml"\nsubmit_dir: "{run_dir}"\ntimestamp: "{stamp}"\n'
            f'planner_arguments: "\\"--dir submit -s compute -o local '
            f'--output-dir {out} --submit workflow.yml \\""\n'
        )
    with open(os.path.join(run_dir, "workflow.yml"), "w") as f:
        yaml.safe_dump(wf, f)
    con = sqlite3.connect(os.path.join(run_dir, "gwlike-0.stampede.db"))
    con.executescript(
        """
        CREATE TABLE task (task_id INTEGER, job_id INTEGER, abs_task_id TEXT);
        CREATE TABLE job_instance (job_instance_id INTEGER, job_id INTEGER,
            job_submit_seq INTEGER, exitcode INTEGER);
        CREATE TABLE jobstate (job_instance_id INTEGER, state TEXT, timestamp REAL);
        """
    )
    for n, jid in enumerate(("fetch", "condition", "filter", "report"), start=1):
        con.execute("INSERT INTO task VALUES (?,?,?)", (n, n, jid))
        con.execute("INSERT INTO job_instance VALUES (?,?,?,?)", (n, n, 1, 0))
        con.execute("INSERT INTO jobstate VALUES (?,?,?)", (n, "SUBMIT", t0 + n))
    con.commit()
    con.close()
    # Only staged-out files survive: scratch was cleaned up.
    os.makedirs(out)
    for lfn in ("cond.json", "res.json", "report.pdf"):
        with open(os.path.join(out, lfn), "w") as f:
            f.write("x")
        os.utime(os.path.join(out, lfn), (t0 + 100, t0 + 100))
    return p


def _plan(project, step):
    return rerun.prepare(project, step, os.path.join(project, "workflow.yml"))


def test_last_step_runs_alone(project):
    plan = _plan(project, "report")
    assert [g["name"] for g in plan.summary()["run"]] == ["report"]
    assert {g["name"] for g in plan.summary()["reused"]} == {"fetch", "condition", "filter"}
    # fetch then goes by the cascade (all its children dropped): no entry needed.
    assert plan.unneeded == ["cond.hdf5"]
    assert plan.summary()["missing"] == []


def test_an_intermediate_a_rerun_step_reads_is_not_faked(project):
    # filter reads cond.hdf5, which nobody kept: condition (and fetch) must run.
    plan = _plan(project, "filter")
    assert {g["name"] for g in plan.summary()["run"]} == {"fetch", "condition", "filter", "report"}
    assert "cond.hdf5" not in plan.unneeded
    assert plan.summary()["missing"] == [{"file": "cond.hdf5", "step": "condition"}]


def test_a_missing_deliverable_still_runs_its_step(project):
    os.remove(os.path.join(project, "output", "cond.json"))
    plan = _plan(project, "report")
    assert {"fetch", "condition"} <= {g["name"] for g in plan.summary()["run"]}
    assert "cond.hdf5" not in plan.unneeded


def test_rc_lists_unneeded_at_a_path_that_does_not_exist(project):
    plan = _plan(project, "report")
    text = open(rerun.write_rc(project, plan)).read()
    line = next(ln for ln in text.splitlines() if ln.startswith('"cond.hdf5"'))
    path = line.split('"')[3][len("file://"):]
    assert "/.studio/reuse/not-kept/" in path
    assert not os.path.exists(path)
    # Reused files are still listed where they are.
    assert f'"file://{project}/output/cond.json"' in text
