"""Keeping intermediate files for re-runs (#683): services/intermediates.py.

Uses test_rerun's climate workflow: prep_data -> analyze_station x3 ->
aggregate, where prep_data's station_*.csv are intermediates (not staged out).
The risks are deleting something Studio did not keep (a run that never asked,
a run still going, a path outside the project's scratch), reusing a stale
scratch file, and keeping more than the newest successful run.
"""

from __future__ import annotations

import os
import time

import pytest

from services import intermediates, rerun
from tests.test_rerun import STATIONS, _full_run, _run, project  # noqa: F401  (fixture)

T0 = 1_000_000.0


@pytest.fixture(autouse=True)
def hosted(monkeypatch):
    monkeypatch.setenv("STUDIO_DEPLOYMENT", "hosted")


def _mark(run_dir: str) -> None:
    """Make a run look planned by Studio with the keep switch on."""
    with open(os.path.join(run_dir, "braindump.yml"), "a") as f:
        f.write('properties: "pegasus.123.properties"\n')
    with open(os.path.join(run_dir, "pegasus.123.properties"), "w") as f:
        f.write(f"{intermediates.PROP_KEEP}=true\npegasus.studio.submitted_by=studio\n")


def _scratch(project: str, run_dir: str, files: dict[str, float]) -> str:
    """The run's scratch folder with *files* (lfn -> mtime), and the planner
    cache file naming them, as Pegasus lays them out."""
    name = os.path.basename(run_dir)
    scratch = os.path.join(project, "wf-scratch", "LOCAL", "u", "pegasus", "climate", name)
    os.makedirs(scratch, exist_ok=True)
    lines = []
    for lfn, mtime in files.items():
        path = os.path.join(scratch, lfn)
        with open(path, "w") as f:
            f.write("x" * 10)
        os.utime(path, (mtime, mtime))
        lines.append(f'{lfn} file://{scratch}/./{lfn} site="local"')
    with open(os.path.join(run_dir, "climate-0.cache"), "w") as f:
        f.write("\n".join(lines) + "\n")
    return scratch


def _kept_run(project: str, name: str, t0: float) -> tuple[str, str]:
    _full_run(project, name, t0)
    run_dir = os.path.join(project, "submit", "u", "pegasus", "climate", name)
    _mark(run_dir)
    files = {f"station_{s}.csv": t0 + 5 for s in STATIONS}
    files["raw.csv.gz"] = t0 - 50  # a staged-in input copy
    files["prep.py"] = t0 - 50  # a staged executable
    return run_dir, _scratch(project, run_dir, files)


def _status(monkeypatch, mapping: dict[str, str]) -> None:
    import services.workflow_scanner as ws

    monkeypatch.setattr(ws, "get_run_status", lambda d: mapping.get(os.path.basename(d), "succeeded"))


# ── the switch ───────────────────────────────────────────────────────────


def test_off_by_default_and_plans_normally(project):
    assert intermediates.enabled(project) is False
    assert intermediates.plan_args(project) == []


def test_on_plans_with_no_cleanup_and_marks_the_run(project):
    intermediates.set_enabled(project, True)
    assert intermediates.plan_args(project) == [
        "--cleanup", "none", f"-D{intermediates.PROP_KEEP}=true",
    ]


def test_not_offered_off_the_hosted_deployment(project, monkeypatch):
    intermediates.set_enabled(project, True)
    monkeypatch.setenv("STUDIO_DEPLOYMENT", "ood")
    assert intermediates.plan_args(project) == []
    assert intermediates.state(project)["available"] is False


# ── re-runs find kept files ──────────────────────────────────────────────


def test_rerun_mid_workflow_reuses_kept_intermediates(project):
    _kept_run(project, "run0001", T0)
    plan = rerun.prepare(project, "analyze_station", os.path.join(project, "workflow.yml"))
    s = plan.summary()
    assert s["missing"] == []
    assert {"prep_data": 1} == {g["name"]: g["count"] for g in s["reused"]}
    kept = {e.lfn: e.path for e in plan.entries}
    assert set(kept) == {f"station_{x}.csv" for x in STATIONS}
    assert all("/wf-scratch/" in p for p in kept.values())


def test_a_scratch_file_older_than_its_producer_is_not_reused(project):
    run_dir, scratch = _kept_run(project, "run0001", T0)
    stale = os.path.join(scratch, "station_A.csv")
    os.utime(stale, (T0 - 3600, T0 - 3600))
    plan = rerun.prepare(project, "analyze_station", os.path.join(project, "workflow.yml"))
    assert {m["file"] for m in plan.summary()["missing"]} == {"station_A.csv"}


# ── the sweep ────────────────────────────────────────────────────────────


def test_sweep_keeps_only_the_newest_success_trimmed(project, monkeypatch):
    intermediates.set_enabled(project, True)
    old_run, old_scratch = _kept_run(project, "run0001", T0)
    new_run, new_scratch = _kept_run(project, "run0002", T0 + 1000)
    _status(monkeypatch, {})

    result = intermediates.sweep(project, now=T0 + 2000)

    assert not os.path.exists(old_scratch)
    assert result["kept"] == [new_run]
    left = sorted(os.listdir(new_scratch))
    assert left == sorted(f"station_{s}.csv" for s in STATIONS)
    # Outputs, logs and the run directory itself are never touched.
    assert os.path.isfile(os.path.join(old_run, "braindump.yml"))
    assert os.path.isfile(os.path.join(project, "output", "summary.pdf"))


def test_a_partial_rerun_keeps_the_older_runs_intermediates(project, monkeypatch):
    # run0002 re-ran only `aggregate`: it made none of the station files, so
    # run0001's copies are still the ones the next re-run would reuse.
    intermediates.set_enabled(project, True)
    _, full = _kept_run(project, "run0001", T0)
    t1 = T0 + 1000
    _run(project, "run0002", {"aggregate": (0, t1)}, planned=t1 - 10)
    partial = os.path.join(project, "submit", "u", "pegasus", "climate", "run0002")
    _mark(partial)
    partial_scratch = _scratch(project, partial, {"A_trends.csv": t1 - 50})
    _status(monkeypatch, {})

    result = intermediates.sweep(project, now=t1 + 100)

    assert sorted(os.listdir(full)) == sorted(f"station_{s}.csv" for s in STATIONS)
    assert not os.path.exists(partial_scratch)
    assert result["kept"] == [os.path.join(project, "submit", "u", "pegasus", "climate", "run0001")]
    plan = rerun.prepare(project, "analyze_station", os.path.join(project, "workflow.yml"))
    assert plan.summary()["missing"] == []


def test_a_run_still_going_holds_the_whole_project(project, monkeypatch):
    intermediates.set_enabled(project, True)
    _, old_scratch = _kept_run(project, "run0001", T0)
    _, running_scratch = _kept_run(project, "run0002", T0 + 1000)
    _status(monkeypatch, {"run0002": "running"})

    result = intermediates.sweep(project, now=T0 + 2000)
    # Nothing is trimmed or deleted, in either run, until run0002 finishes.
    assert result["waiting_on"] == ["run0002"]
    assert "raw.csv.gz" in os.listdir(running_scratch)
    assert "raw.csv.gz" in os.listdir(old_scratch)


def test_an_active_rerun_keeps_its_reused_files_even_when_switched_off(project, monkeypatch):
    # The Codex review case: run0002 (from the assistant, so unmarked) is a
    # re-run staging station_*.csv in from run0001's scratch. Turning the
    # switch off must not pull them out from under it.
    intermediates.set_enabled(project, True)
    _, kept = _kept_run(project, "run0001", T0)
    t1 = T0 + 1000
    _run(project, "run0002", {}, planned=t1 - 10)
    _status(monkeypatch, {"run0002": "running"})
    intermediates.set_enabled(project, False)

    intermediates.sweep(project, now=t1 + 100)
    assert sorted(os.listdir(kept)) == sorted(
        [f"station_{s}.csv" for s in STATIONS] + ["raw.csv.gz", "prep.py"]
    )

    _status(monkeypatch, {"run0002": "succeeded"})
    intermediates.sweep(project, now=t1 + 200)
    assert not os.path.exists(kept)


def test_a_fresh_plan_holds_the_sweep_but_an_abandoned_one_does_not(project, monkeypatch):
    intermediates.set_enabled(project, True)
    _, kept = _kept_run(project, "run0001", T0)
    _run(project, "run0002", {}, planned=T0 + 990)
    planned = os.path.join(project, "submit", "u", "pegasus", "climate", "run0002")
    _status(monkeypatch, {"run0002": "planned"})
    intermediates.set_enabled(project, False)

    now = time.time()
    os.utime(planned, (now - 600, now - 600))  # planned 10 min ago: about to run
    assert intermediates.sweep(project, now=now)["waiting_on"] == ["run0002"]
    assert os.path.isdir(kept)

    os.utime(planned, (now - 3 * 86400, now - 3 * 86400))  # left planned for days
    intermediates.sweep(project, now=now)
    assert not os.path.exists(kept)


def test_a_failed_newer_run_does_not_cost_the_kept_one(project, monkeypatch):
    # run0002 failed in prep_data: none of its station files are current, so
    # run0001's stay, and run0002's scratch (inputs it staged) goes.
    intermediates.set_enabled(project, True)
    _, good = _kept_run(project, "run0001", T0)
    t1 = T0 + 1000
    _run(project, "run0002", {"prep_data": (1, t1)}, planned=t1 - 10)
    failed_run = os.path.join(project, "submit", "u", "pegasus", "climate", "run0002")
    _mark(failed_run)
    failed = _scratch(project, failed_run, {"raw.csv.gz": t1 - 50})
    _status(monkeypatch, {"run0002": "failed"})

    intermediates.sweep(project, now=t1 + 100)
    assert sorted(os.listdir(good)) == sorted(f"station_{s}.csv" for s in STATIONS)
    assert not os.path.exists(failed)


def test_runs_studio_did_not_mark_are_never_deleted(project, monkeypatch):
    intermediates.set_enabled(project, True)
    _full_run(project, "run0001", T0)
    unmarked = os.path.join(project, "submit", "u", "pegasus", "climate", "run0001")
    scratch = _scratch(project, unmarked, {"station_A.csv": T0 + 5})
    _kept_run(project, "run0002", T0 + 1000)
    _status(monkeypatch, {})

    intermediates.sweep(project, now=T0 + 2000)
    assert os.path.isfile(os.path.join(scratch, "station_A.csv"))


def test_turning_it_off_frees_everything(project, monkeypatch):
    intermediates.set_enabled(project, True)
    _, scratch = _kept_run(project, "run0001", T0)
    _status(monkeypatch, {})
    intermediates.set_enabled(project, False)

    intermediates.sweep(project, now=T0 + 10)
    assert not os.path.exists(scratch)


def test_thirty_days_without_a_run_frees_everything(project, monkeypatch):
    intermediates.set_enabled(project, True)
    run_dir, scratch = _kept_run(project, "run0001", T0)
    _status(monkeypatch, {})
    os.utime(run_dir, (T0, T0))

    intermediates.sweep(project, now=T0 + intermediates.MAX_IDLE_S - 60)
    assert os.path.isdir(scratch)
    intermediates.sweep(project, now=T0 + intermediates.MAX_IDLE_S + 60)
    assert not os.path.exists(scratch)


def test_a_project_that_never_had_the_switch_is_not_read(project, monkeypatch):
    _kept_run(project, "run0001", T0)

    def boom(*a, **k):
        raise AssertionError("read runs of a project that never opted in")

    monkeypatch.setattr(rerun, "project_runs", boom)
    assert intermediates.sweep(project)["deleted"] == []


def test_scratch_outside_the_project_is_refused(project, tmp_path):
    run_dir, _ = _kept_run(project, "run0001", T0)
    elsewhere = tmp_path / "elsewhere" / "run0001"
    elsewhere.mkdir(parents=True)
    with open(os.path.join(run_dir, "climate-0.cache"), "w") as f:
        f.write(f'station_A.csv file://{elsewhere}/station_A.csv site="local"\n')
    assert intermediates.scratch_dir(run_dir, project) is None


# ── what the Run panel reads ─────────────────────────────────────────────


def test_state_reports_the_kept_run_and_its_size(project, monkeypatch):
    intermediates.set_enabled(project, True)
    _kept_run(project, "run0001", T0)
    _status(monkeypatch, {})
    intermediates.sweep(project, now=time.time())

    st = intermediates.state(project)
    assert st["enabled"] is True
    assert st["kept"]["runs"] == ["run0001"]
    assert st["kept"]["bytes"] == 10 * len(STATIONS)
    assert st["kept"]["expires_at"].endswith("Z")


# ── endpoints and the Run flow ───────────────────────────────────────────

from tests.test_rerun import api_project  # noqa: E402,F401  (fixture)


def test_endpoints_turn_keeping_on_and_report_it(client, api_project):
    r = client.get("/api/workflows/projects/climate/intermediates")
    assert r.status_code == 200
    assert r.json() == {"available": True, "enabled": False, "kept": None}

    r = client.put("/api/workflows/projects/climate/intermediates", json={"keep": True})
    assert r.status_code == 200 and r.json()["enabled"] is True
    assert intermediates.enabled(api_project) is True


def test_endpoint_refuses_off_the_hosted_deployment(client, api_project, monkeypatch):
    monkeypatch.setenv("STUDIO_DEPLOYMENT", "ood")
    r = client.put("/api/workflows/projects/climate/intermediates", json={"keep": True})
    assert r.status_code == 409
    assert intermediates.enabled(api_project) is False


def test_run_flow_plans_with_no_cleanup_when_kept(tmp_path, monkeypatch):
    from services import run_flow as rf
    from tests.test_run_flow import _drive
    from tests.test_run_flow import _project as rf_project

    seen: list[list[str]] = []

    async def fake_plan_capture(flow, argv, *, project_dir, mode=None):
        seen.append(list(argv))
        return 1, "stubbed planner"

    monkeypatch.setattr(rf, "_plan_capture", fake_plan_capture)
    project_dir = rf_project(
        tmp_path,
        "with open('workflow.yml', 'w') as fh:\n"
        "    fh.write('pegasus: \"5.0\"\\njobs: []\\n')\n",
    )
    _drive(project_dir)
    assert "--cleanup" not in seen[-1]

    intermediates.set_enabled(project_dir, True)
    _drive(project_dir)
    argv = seen[-1]
    assert argv[argv.index("--cleanup") + 1] == "none"
    assert f"-D{intermediates.PROP_KEEP}=true" in argv
    assert argv[-1].endswith("workflow.yml")


# ── a saved plan whose reused files were swept ───────────────────────────


def _planned_with_stage_in(tmp_path, src_urls: list[str]) -> str:
    planned = tmp_path / "submit" / "run0009"
    (planned / "00" / "00").mkdir(parents=True)
    (planned / "braindump.yml").write_text("x: 1\n")
    import json as _json

    (planned / "00" / "00" / "stage_in_remote_local_0_0.in").write_text(_json.dumps([{
        "type": "transfer", "linkage": "input", "lfn": "station_A.csv", "id": 1,
        "src_urls": [{"site_label": "local", "url": u, "priority": 100} for u in src_urls],
        "dest_urls": [{"site_label": "local", "url": "file:///scratch/station_A.csv"}],
    }]))
    return str(planned)


def _drive_run(monkeypatch, workflow_dir: str, run_dir: str) -> dict:
    import asyncio

    import services.workflow_submitter as ws

    ran: dict = {}

    async def fake_exec(*cmd, **kw):
        ran["pegasus_run"] = cmd[-1]

        class P:
            returncode = 0

            async def communicate(self):
                return (b"", b"")

        return P()

    async def fake_submit(workflow_dir, **kw):
        ran["fresh_plan"] = True
        return {"status": "submitted", "run_dir": "fresh", "output": ""}

    monkeypatch.setattr(ws.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(ws, "submit_workflow", fake_submit)
    asyncio.run(ws.run_planned_workflow(workflow_dir, run_dir=run_dir))
    return ran


def test_a_saved_plan_whose_reused_files_were_swept_is_planned_again(tmp_path, monkeypatch):
    gone = tmp_path / "wf-scratch" / "run0001" / "station_A.csv"
    planned = _planned_with_stage_in(tmp_path, [f"file://{gone}"])
    ran = _drive_run(monkeypatch, str(tmp_path), planned)
    assert ran == {"fresh_plan": True}


def test_a_saved_plan_with_its_inputs_present_is_submitted_as_is(tmp_path, monkeypatch):
    present = tmp_path / "wf-scratch" / "run0001" / "station_A.csv"
    present.parent.mkdir(parents=True)
    present.write_text("x")
    planned = _planned_with_stage_in(tmp_path, [f"file://{present}"])
    ran = _drive_run(monkeypatch, str(tmp_path), planned)
    assert ran == {"pegasus_run": planned}


def test_remote_sources_are_not_judged_missing(tmp_path):
    from services.workflow_submitter import missing_stage_in_sources

    planned = _planned_with_stage_in(
        tmp_path, ["file:///nope/station_A.csv", "https://data.example/station_A.csv"]
    )
    assert missing_stage_in_sources(planned) == []


def test_every_studio_plan_path_honours_the_switch(tmp_path, monkeypatch, client):
    """submit_workflow (also the re-plan fallback above) and the Advanced
    Plan endpoint build their own pegasus-plan command; both keep files."""
    import asyncio

    import routers.workflows as wf
    import services.workflow_submitter as ws

    project = tmp_path / "proj"
    project.mkdir()
    (project / "workflow.yml").write_text("pegasus: '5.0'\njobs: []\n")
    intermediates.set_enabled(str(project), True)
    seen: list[list[str]] = []

    async def fake_exec(*cmd, **kw):
        seen.append(list(cmd))

        class P:
            returncode = 1

            async def communicate(self):
                return (b"", b"stubbed planner")

        return P()

    monkeypatch.setattr(ws.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(wf.asyncio, "create_subprocess_exec", fake_exec)

    async def projects():
        return [{"project_id": "proj", "project_dir": str(project)}]

    monkeypatch.setattr(wf, "discover_projects_async", projects)

    asyncio.run(ws.submit_workflow(str(project), site="compute"))
    client.post("/api/workflows/projects/proj/plan", json={"site": "compute"})

    assert len(seen) == 2
    for argv in seen:
        assert argv[argv.index("--cleanup") + 1] == "none"
        assert f"-D{intermediates.PROP_KEEP}=true" in argv
        assert argv[-1].endswith("workflow.yml")
