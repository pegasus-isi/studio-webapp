"""Workflow outcomes and usage counters out to the collector (#728)."""

from __future__ import annotations

import asyncio
import os

import pytest

from services import usage_telemetry as ut


def _attrs(kvs):
    return {a["key"]: next(iter(a["value"].values())) for a in kvs}


def _points(metric):
    return {
        tuple(sorted(_attrs(p["attributes"]).items())): p.get("asInt", p.get("asDouble"))
        for p in metric["gauge"]["dataPoints"]
    }


@pytest.fixture
def db(tmp_path):
    from db import Database

    d = Database(str(tmp_path / "u.db"))
    asyncio.run(d.connect())
    yield d
    asyncio.run(d.close())


def test_counter_accepts_only_listed_metrics_and_label_sets(db):
    async def go():
        assert await ut.count(db, "studio.workflows.run_button", outcome="failed", stage="plan")
        assert await ut.count(db, "studio.workflows.run_button", outcome="failed", stage="plan")
        assert not await ut.count(db, "studio.made.up", outcome="x")
        assert not await ut.count(db, "studio.workflows.run_button", outcome="failed")
        return await db.usage_counts()

    rows = asyncio.run(go())
    assert rows == [{
        "metric": "studio.workflows.run_button",
        "labels": {"outcome": "failed", "stage": "plan"},
        "n": 2,
    }]


def test_label_values_are_squeezed_to_slugs(db):
    async def go():
        await ut.count(db, "studio.workflows.run_button",
                       outcome="failed because: my secret text", stage="")
        return await db.usage_counts()

    (row,) = asyncio.run(go())
    assert row["labels"]["outcome"] == "failed_because__my_secret_text"
    assert row["labels"]["stage"] == "unknown"


def test_counter_survives_a_reconnect(tmp_path):
    from db import Database

    async def go():
        d = Database(str(tmp_path / "r.db"))
        await d.connect()
        await ut.count(d, "studio.workflows.run_button", outcome="succeeded", stage="none")
        await d.close()
        d = Database(str(tmp_path / "r.db"))
        await d.connect()
        rows = await d.usage_counts()
        await d.close()
        return rows

    assert asyncio.run(go())[0]["n"] == 1


def test_record_without_a_bound_db_is_a_no_op(monkeypatch):
    monkeypatch.setattr(ut, "_db", None)
    ut.record("studio.workflows.run_button", outcome="failed", stage="plan")


def test_record_counts_in_the_background(db, monkeypatch):
    monkeypatch.setattr(ut, "_db", db)

    async def go():
        ut.record("studio.workflows.run_button", outcome="failed", stage="build")
        await asyncio.gather(*list(ut._pending))
        return await db.usage_counts()

    assert asyncio.run(go())[0]["labels"] == {"outcome": "failed", "stage": "build"}


def test_run_points_zero_fill_so_a_finished_run_leaves_its_old_series():
    pts = dict(
        (tuple(sorted(a.items())), n)
        for a, n in ut.run_points({("succeeded", "agent"): 2})
    )
    assert pts[(("status", "succeeded"), ("submitted_by", "agent"))] == 2
    assert pts[(("status", "running"), ("submitted_by", "agent"))] == 0
    assert len(pts) == len(ut.RUN_STATUSES) * len(ut.RUN_ORIGINS)


def test_engine_scan_tallies_runs_by_status_and_origin(tmp_path, monkeypatch, db):
    import services.notification_engine as ne

    runs = [
        {"run_dir": str(tmp_path / "a"), "run_id": "a", "submitted_by": "agent"},
        {"run_dir": str(tmp_path / "b"), "run_id": "b", "submitted_by": "studio"},
        {"run_dir": str(tmp_path / "c"), "run_id": "c", "submitted_by": None},
    ]

    async def fake_runs(_root):
        return runs

    async def fake_detail(run_dir):
        return {"status": "failed" if run_dir.endswith("c") else "succeeded",
                "failed_jobs": 0, "total_jobs": 1}

    async def fake_status(_):
        return "succeeded"

    monkeypatch.setattr(ne, "discover_runs_async", fake_runs)
    monkeypatch.setattr(ne, "get_workflow_detail", fake_detail)
    monkeypatch.setattr(ne, "get_run_status_async", fake_status)

    eng = ne.NotificationEngine()
    eng._db = db
    eng._workspace_root = str(tmp_path)
    assert eng.run_tally is None
    asyncio.run(eng._scan(seed_only=True))
    assert eng.run_tally == {
        ("succeeded", "agent"): 1,
        ("succeeded", "studio"): 1,
        ("failed", "unrecorded"): 1,
    }


def test_project_origins_tell_a_clone_from_an_authored_project(tmp_path, monkeypatch):
    from services import workflow_scanner as ws

    root = tmp_path / "workflows"
    cloned = root / "earthquake"
    (cloned / ".git").mkdir(parents=True)
    (cloned / ".git" / "config").write_text(
        '[remote "origin"]\n\turl = https://github.com/pegasus-isi/earthquake-workflow\n'
    )
    (cloned / "workflow_generator.py").write_text("")
    authored = root / "mine"
    (authored / ".git").mkdir(parents=True)  # git init, no remote
    (authored / ".git" / "config").write_text("[core]\n")
    (authored / "workflow.yml").write_text("")
    (root / "notes").mkdir()  # not a project
    (root / "notes" / "braindump.yml").write_text("")
    monkeypatch.setattr(ws, "project_roots", lambda: [str(root), str(tmp_path / "gone")])

    assert ut.project_origins() == {"cloned": 1, "authored": 1}


def test_failed_run_outcomes_group_by_category_ai_and_rerun(db):
    async def go():
        base = {"failed_at": "2026-12-16T00:00:00+00:00"}
        await db.add_feedback_episode(run_id="1", failure_category="container", **base)
        await db.add_feedback_episode(run_id="2", failure_category="container",
                                      asked_ai_at="t", rerun_status="succeeded", **base)
        await db.add_feedback_episode(run_id="3", failure_category="container",
                                      asked_ai_at="t", rerun_status="succeeded", **base)
        await db.add_feedback_episode(run_id="4", **base)
        return ut.failed_run_points(await db.failed_run_outcomes())

    pts = {tuple(sorted(a.items())): n for a, n in asyncio.run(go())}
    assert pts == {
        (("asked_ai", "no"), ("category", "container"), ("rerun", "none")): 1,
        (("asked_ai", "yes"), ("category", "container"), ("rerun", "succeeded")): 2,
        (("asked_ai", "no"), ("category", "uncategorized"), ("rerun", "none")): 1,
    }


def test_onboarding_points_carry_the_preexisting_flag():
    pts = ut.onboarding_points({
        "seconds_from_first_seen": {"first_run": 60.0, "first_success": 600.5},
        "preexisting_workspace": True,
    })
    assert pts == [
        ({"milestone": "first_run", "preexisting": "true"}, 60.0),
        ({"milestone": "first_success", "preexisting": "true"}, 600.5),
    ]


def test_collect_sends_every_source(db, tmp_path, monkeypatch):
    from services import onboarding_metrics
    from services import workflow_scanner as ws
    from services.notification_engine import engine

    monkeypatch.setattr(engine, "run_tally", {("running", "studio"): 1})
    monkeypatch.setattr(ws, "project_roots", lambda: [str(tmp_path)])

    async def go():
        await onboarding_metrics.observe(db, has_projects=True)
        await db.add_feedback_episode(run_id="1", failed_at="t", failure_category="held")
        await ut.count(db, "studio.workflows.run_button", outcome="failed", stage="plan")
        return await ut.collect(db, now_ns=5)

    by_name = {m["name"]: m for m in asyncio.run(go())}
    assert set(by_name) == {
        "studio.workflows.runs", "studio.workflows.projects",
        "studio.workflows.failed_runs", "studio.onboarding.seconds",
        "studio.workflows.run_button",
    }
    runs = _points(by_name["studio.workflows.runs"])
    assert runs[(("status", "running"), ("submitted_by", "studio"))] == "1"
    assert _points(by_name["studio.workflows.run_button"]) == {
        (("outcome", "failed"), ("stage", "plan")): "1",
    }


def test_collect_skips_runs_before_the_first_scan(db, tmp_path, monkeypatch):
    from services import workflow_scanner as ws
    from services.notification_engine import engine

    monkeypatch.setattr(engine, "run_tally", None)
    monkeypatch.setattr(ws, "project_roots", lambda: [str(tmp_path)])
    names = {m["name"] for m in asyncio.run(ut.collect(db, now_ns=5))}
    assert "studio.workflows.runs" not in names


def test_nothing_is_sent_without_a_collector(db, monkeypatch):
    monkeypatch.delenv("STUDIO_OTLP_ENDPOINT", raising=False)
    assert asyncio.run(ut.export(db)) is False


def test_export_posts_metrics_under_the_user(db, tmp_path, monkeypatch):
    from services import otlp
    from services import workflow_scanner as ws

    monkeypatch.setenv("STUDIO_OTLP_ENDPOINT", "http://collector:4318")
    monkeypatch.setenv("JUPYTERHUB_USER", "alice")
    monkeypatch.setattr(ws, "project_roots", lambda: [str(tmp_path)])
    sent = []

    async def fake_post(path, payload, event="otlp"):
        sent.append((path, payload))
        return True

    monkeypatch.setattr(otlp, "post", fake_post)
    assert asyncio.run(ut.export(db)) is True
    (path, payload), = sent
    assert path == "/v1/metrics"
    rm = payload["resourceMetrics"][0]
    assert _attrs(rm["resource"]["attributes"])["enduser.id"] == "alice"


def test_a_failing_collector_never_raises(db, tmp_path, monkeypatch):
    from services import workflow_scanner as ws

    monkeypatch.setenv("STUDIO_OTLP_ENDPOINT", "http://127.0.0.1:9")  # nothing listens
    monkeypatch.setattr(ws, "project_roots", lambda: [str(tmp_path)])
    assert asyncio.run(ut.export(db)) is False


def test_the_run_button_counts_its_outcome(monkeypatch):
    from services import run_flow

    calls = []
    monkeypatch.setattr(ut, "record", lambda metric, **kw: calls.append((metric, kw)))
    flow = run_flow.RunFlow.__new__(run_flow.RunFlow)
    flow.state = "failed"
    flow.failure = run_flow.Failure(stage="plan", cause="c", action="a", technical="t")
    flow.run_dir = flow.run_id = flow.submitted_at = None
    flow._emit = lambda event: None
    flow._terminal()
    assert calls == [("studio.workflows.run_button", {"outcome": "failed", "stage": "plan"})]
