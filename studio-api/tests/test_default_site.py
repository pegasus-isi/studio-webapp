"""A request that names no execution site plans against the project's default.

Every entry point used to fall back to a hard-coded "condorpool": Pegasus'
built-in pool, which on a hosted install skips the catalog Settings chose and
on a Slurm cluster names a site nothing defines. The Run form always sent the
right site, so only other clients (scripts, older UIs) hit it, silently.
"""

from __future__ import annotations

import asyncio

import pytest

import routers.workflows as wf_router
from services import execution_sites as es


@pytest.fixture
def no_fetch(monkeypatch):
    """Never fetch a published catalog over the network."""

    async def nothing(project_dir, **kw):
        return None

    monkeypatch.setattr(es, "prime_hosted_catalog", nothing)
    monkeypatch.delenv("STUDIO_EXEC_SITE", raising=False)


def _home(tmp_path, monkeypatch, hosted: str | None):
    home = tmp_path / "home"
    home.mkdir()
    if hosted:
        (home / ".pegasusrc").write_text(f"pegasus.catalog.site.repo.file = {hosted}\n")
    monkeypatch.setenv("HOME", str(home))
    project = tmp_path / "proj"
    project.mkdir()
    return str(project)


def test_an_explicit_site_is_kept(tmp_path, monkeypatch, no_fetch):
    project = _home(tmp_path, monkeypatch, "unity.yml")
    assert asyncio.run(es.resolve_site(project, " local ")) == "local"


def test_no_site_on_a_hosted_catalog_resolves_to_compute(tmp_path, monkeypatch, no_fetch):
    project = _home(tmp_path, monkeypatch, "unity.yml")
    for missing in (None, "", "   "):
        assert asyncio.run(es.resolve_site(project, missing)) == "compute"


def test_no_site_and_no_catalog_is_still_the_builtin_pool(tmp_path, monkeypatch, no_fetch):
    project = _home(tmp_path, monkeypatch, None)
    assert asyncio.run(es.resolve_site(project, None)) == "condorpool"


def test_deployment_site_wins_when_none_is_named(tmp_path, monkeypatch, no_fetch):
    project = _home(tmp_path, monkeypatch, "unity.yml")
    monkeypatch.setenv("STUDIO_EXEC_SITE", "anvil")
    assert asyncio.run(es.resolve_site(project, None)) == "anvil"


def test_submit_without_a_site_plans_against_compute(tmp_path, monkeypatch, no_fetch):
    import services.workflow_submitter as ws

    project = _home(tmp_path, monkeypatch, "unity.yml")
    (tmp_path / "proj" / "workflow.yml").write_text("pegasus: '5.0'\njobs: []\n")
    seen: list[tuple] = []

    async def fake_exec(*cmd, **kw):
        seen.append(cmd)

        class P:
            returncode = 1

            async def communicate(self):
                return (b"", b"stubbed planner")

        return P()

    monkeypatch.setattr(ws.asyncio, "create_subprocess_exec", fake_exec)
    asyncio.run(ws.submit_workflow(project))

    argv = list(seen[0])
    assert argv[argv.index("-s") + 1] == "compute"


def test_run_flow_request_without_a_site_starts_on_the_projects_default(
    tmp_path, monkeypatch, no_fetch
):
    project = _home(tmp_path, monkeypatch, "unity.yml")
    started: dict = {}

    async def projects():
        return [{
            "project_id": "p", "project_dir": project, "has_generator": False,
            "has_container_def": False,
        }]

    class FakeFlow:
        def snapshot(self):
            return {"state": "running"}

    def fake_start(**kw):
        started.update(kw)
        return FakeFlow()

    from services import run_flow

    monkeypatch.setattr(wf_router, "discover_projects_async", projects)
    monkeypatch.setattr(run_flow.manager, "start", fake_start)
    req = wf_router.RunFlowRequest()
    assert req.site is None

    asyncio.run(wf_router.start_run_flow("p", req))
    assert started["site"] == "compute"
