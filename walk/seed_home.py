#!/usr/bin/env python3
"""Seed a Studio home with one project per run outcome, for the GUI walk.

The walk has to look at the pages a user with real history sees. A fresh home
shows empty lists, and an empty list is the one state that cannot expose a
status the API fails to serialise: #730 answered 500 on /api/workflows only for
a home that held a removed run, and nothing that started from an empty home
could have seen it.

Stdlib only, so it runs on the host before the container starts. The run
directories record their own absolute path (braindump.yml, the stampede DB), so
they are written with the path the container will see, not the host's.

    seed_home.py <host-home-dir> --container-home /home/<user>

The record shapes follow studio-api/tests/test_stampede_workflow_scope.py,
which models them on real Pegasus 6.0 / HTCondor runs. Add an outcome here
whenever the scanner learns a new one, and name it in tests/walk.spec.ts.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import uuid

_SCHEMA = """
    CREATE TABLE workflow (wf_id INTEGER PRIMARY KEY, wf_uuid TEXT,
        dax_label TEXT, submit_dir TEXT, user TEXT, planner_version TEXT,
        timestamp REAL, parent_wf_id INTEGER, root_wf_id INTEGER);
    CREATE TABLE workflowstate (wf_id INTEGER, state TEXT, timestamp REAL,
        restart_count INTEGER, status INTEGER,
        PRIMARY KEY (wf_id, state, timestamp));
    CREATE TABLE job (job_id INTEGER PRIMARY KEY, wf_id INTEGER,
        exec_job_id TEXT, type_desc TEXT, UNIQUE (wf_id, exec_job_id));
    CREATE TABLE job_instance (job_instance_id INTEGER PRIMARY KEY,
        job_id INTEGER, host_id INTEGER, job_submit_seq INTEGER, site TEXT,
        exitcode INTEGER, stdout_file TEXT, stderr_file TEXT,
        stderr_text TEXT, local_duration REAL, cluster_duration REAL,
        subwf_id INTEGER);
    CREATE TABLE jobstate (job_instance_id INTEGER, state TEXT,
        timestamp REAL, jobstate_submit_seq INTEGER);
    CREATE TABLE task (task_id INTEGER PRIMARY KEY, wf_id INTEGER,
        job_id INTEGER, transformation TEXT);
    CREATE TABLE invocation (invocation_id INTEGER PRIMARY KEY,
        wf_id INTEGER, job_instance_id INTEGER, task_submit_seq INTEGER,
        exitcode INTEGER, maxrss INTEGER, transformation TEXT,
        remote_duration REAL);
"""

_T0 = 1_794_330_327.0

_JOB_SUBMITTED = (
    "000 (112.000.000) 2026-11-10 17:02:08 Job submitted from host: <172.17.0.2:9618>\n"
    "...\n"
    "001 (112.000.000) 2026-11-10 17:02:12 Job executing on host: <172.17.0.2:9618>\n"
    "...\n"
)
_JOB_REMOVED = (
    "009 (112.000.000) 2026-11-10 17:04:37 Job was aborted.\n"
    "\tvia condor_rm (by user submit)\n"
    "...\n"
)


def _job_terminated(code: int) -> str:
    return (
        "005 (112.000.000) 2026-11-10 17:10:02 Job terminated.\n"
        f"\t(1) Normal termination (return value {code})\n"
        "...\n"
    )


def _dagman_out(status_line: str, exit_code: int) -> str:
    return (
        "12/01/26 10:00:00 ** condor_scheduniv_exec.112.0 (CONDOR_DAGMAN) STARTING UP\n"
        f"12/01/26 10:05:00 DAG status: {status_line}\n"
        "12/01/26 10:05:00 Of 3 nodes total:\n"
        "12/01/26 10:05:00 **** condor_scheduniv_exec.112.0 (condor_DAGMAN) pid 1 "
        f"EXITING WITH STATUS {exit_code}\n"
    )


# name -> workflow exit status, per-step (name, exitcode or None, last state),
# dagman.out, schedd log for the DAGMan job. Step exit codes are raw POSIX wait
# statuses, as monitord stores them: 256 is "exited with 1", a bare 1 would be
# "killed by signal 1".
OUTCOMES: dict[str, dict] = {
    "walk-succeeded": {
        "wf_status": 0,
        "steps": [
            ("preprocess", 0, "POST_SCRIPT_SUCCESS"),
            ("analyze", 0, "POST_SCRIPT_SUCCESS"),
            ("report", 0, "POST_SCRIPT_SUCCESS"),
        ],
        "dagman_out": _dagman_out("0 (DAG_STATUS_OK)", 0),
        "job_log": _JOB_SUBMITTED + _job_terminated(0),
    },
    "walk-failed": {
        "wf_status": 2,
        "steps": [
            ("preprocess", 0, "POST_SCRIPT_SUCCESS"),
            ("analyze", 256, "POST_SCRIPT_FAILED"),
            ("report", None, None),
        ],
        "dagman_out": _dagman_out("2 (DAG_STATUS_NODE_FAILED)", 1),
        "job_log": _JOB_SUBMITTED + _job_terminated(1),
    },
    # Taken out of the queue while "report" waited (#687). monitord records
    # this exactly like a failure; only DAGMan's own files tell them apart.
    "walk-removed": {
        "wf_status": 2,
        "steps": [
            ("preprocess", 0, "POST_SCRIPT_SUCCESS"),
            ("analyze", 0, "POST_SCRIPT_SUCCESS"),
            ("report", None, "SUBMIT"),
        ],
        "dagman_out": _dagman_out("4 (DAG_STATUS_RM)", 2),
        "job_log": _JOB_SUBMITTED + _JOB_REMOVED,
    },
}

# A project with a workflow but no run yet: the "ready to run" state.
NEVER_RUN = "walk-never-run"


def _workflow_yml(name: str, steps: list[str]) -> str:
    jobs = "".join(f"- {{type: job, name: proc, id: {s}}}\n" for s in steps)
    return f"pegasus: '5.0'\nname: {name}\njobs:\n{jobs}"


def _seed_run(host_run: str, container_run: str, name: str, spec: dict) -> None:
    os.makedirs(host_run)
    wf_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"studio-walk/{name}"))
    with open(os.path.join(host_run, "braindump.yml"), "w") as f:
        f.write(
            f'root_wf_uuid: "{wf_uuid}"\nwf_uuid: "{wf_uuid}"\n'
            f'submit_dir: "{container_run}"\n'
        )

    con = sqlite3.connect(os.path.join(host_run, f"{name}-0.stampede.db"))
    con.executescript(_SCHEMA)
    con.execute(
        "INSERT INTO workflow VALUES (1,?,?,?,'walk','6.0',?,NULL,1)",
        (wf_uuid, name, container_run, _T0),
    )
    con.executemany(
        "INSERT INTO workflowstate VALUES (1,?,?,0,?)",
        [
            ("WORKFLOW_STARTED", _T0, None),
            ("WORKFLOW_TERMINATED", _T0 + 49.0, spec["wf_status"]),
        ],
    )
    for n, (step, exitcode, state) in enumerate(spec["steps"], start=1):
        con.execute("INSERT INTO job VALUES (?,1,?,'compute')", (n, f"proc_{step}"))
        if state is None:
            continue  # never submitted: DAGMan stopped before reaching it
        con.execute(
            "INSERT INTO job_instance VALUES (?,?,NULL,?,'condorpool',?,"
            "NULL,NULL,NULL,?,NULL,NULL)",
            (n, n, n, exitcode, 45.0 if exitcode is not None else None),
        )
        con.execute(
            "INSERT INTO jobstate VALUES (?,?,?,1)", (n, state, _T0 + 10.0 * n)
        )
    con.commit()
    con.close()

    with open(os.path.join(host_run, f"{name}-0.dag.dagman.out"), "w") as f:
        f.write(spec["dagman_out"])
    with open(os.path.join(host_run, f"{name}-0.dag.dagman.log"), "w") as f:
        f.write(spec["job_log"])


def seed(host_home: str, container_home: str) -> dict:
    """Write the projects; return what the walk should expect to find."""
    expected: dict[str, str] = {}
    for name, spec in OUTCOMES.items():
        project = os.path.join(host_home, "workflows", name)
        steps = [s for s, _, _ in spec["steps"]]
        os.makedirs(project)
        with open(os.path.join(project, "workflow.yml"), "w") as f:
            f.write(_workflow_yml(name, steps))
        rel = os.path.join("workflows", name, "submit", "run0001")
        _seed_run(
            os.path.join(host_home, rel),
            os.path.join(container_home, rel),
            name,
            spec,
        )
        expected[name] = name.removeprefix("walk-")

    project = os.path.join(host_home, "workflows", NEVER_RUN)
    os.makedirs(project)
    with open(os.path.join(project, "workflow.yml"), "w") as f:
        f.write(_workflow_yml(NEVER_RUN, ["preprocess", "analyze"]))
    return {"runs": expected, "never_run": NEVER_RUN}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("host_home", help="directory mounted as the container's home")
    ap.add_argument(
        "--container-home",
        required=True,
        help="that directory's path inside the container, e.g. /home/runner",
    )
    args = ap.parse_args()
    print(json.dumps(seed(args.host_home, args.container_home), indent=2))


if __name__ == "__main__":
    main()
