"""Test fixtures for studio-api."""

from __future__ import annotations

import os
import tempfile

import pytest
from fastapi.testclient import TestClient

# Freeze the scan root to a throwaway dir at collection time — BEFORE any test
# imports workflow_scanner (whose module-level SCAN_ROOT is captured on first
# import). Without this, a test that imports the scanner before the `client`
# fixture patches HOME would freeze SCAN_ROOT to the developer's real $HOME, and
# every discover_runs()/notification scan would then recursively glob the whole
# home directory — turning the suite from seconds into minutes. STUDIO_SCAN_DIR
# takes precedence over HOME in that constant, so an empty temp dir makes the
# scan instant. Individual tests may still monkeypatch SCAN_ROOT on top.
os.environ.setdefault("STUDIO_SCAN_DIR", tempfile.mkdtemp())

# The same hazard for everything else read from $HOME, and also at import:
# workflow_scanner.WORKFLOWS_DIR (the projects list), site_config's
# ~/.studio/site-catalogs (whether Studio's own pool is offered), the DB and
# tool configs. The `client` fixture repoints HOME per test, but only after
# the first import froze the module constants, so on a machine whose real home
# has ~/workflows or ~/.studio the suite read them: the dashboard counted the
# user's three projects and the execution sites offered an extra condorpool
# (#688). On a laptop and in CI those directories do not exist, which is why
# it passed there. Set unconditionally: the suite must never see the real
# home, wherever it runs. The image's catalog path is pointed away for the
# same reason, since a Studio container has one.
os.environ["HOME"] = tempfile.mkdtemp()
os.environ["STUDIO_SITE_REPO_IMAGE"] = os.path.join(os.environ["HOME"], "no-image-catalogs")


def pytest_configure(config):
    # A background subprocess that outlives its test's event loop is reported
    # only as a warning, and CI showed the warning's traceback as red failure
    # annotations on a job that passed (#715). As an error, a new leak fails
    # the test it surfaces in, with the transport named in the message.
    config.addinivalue_line("filterwarnings", "error::pytest.PytestUnraisableExceptionWarning")


@pytest.fixture(autouse=True)
def _no_schedd_nudge(request, monkeypatch):
    """No background condor_reschedule from code under test (#494).

    A successful submit nudges the schedd from a background task. Under test
    that task would outlive the event loop and, worse, run through whatever
    fake a test installed for asyncio.create_subprocess_exec. Its own tests
    exercise it directly.
    """
    if request.node.module.__name__.endswith("test_schedd"):
        return
    import services.schedd as sd

    monkeypatch.setattr(sd, "nudge", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _no_submit_host(request, monkeypatch):
    """No local-universe job on whatever schedd the machine has (#688).

    remote_exec.available() is true wherever condor_submit and condor_wait
    are on PATH. On a host with a live schedd, a test that reached
    annex._on_access_point() or run_flow's planning submitted a real job
    (`htcondor annex shutdown alice`), which failed; on one with the binaries
    but no schedd it waited out a timeout before falling back to the test's
    own fake. Tests that exercise remote execution set it back to True and
    fake run_on_submit_host themselves; test_remote_exec owns the module.
    """
    if request.node.module.__name__.endswith("test_remote_exec"):
        return
    from services import remote_exec

    monkeypatch.setattr(remote_exec, "available", lambda: False)


@pytest.fixture(autouse=True)
def _no_chat_engine_restart(request, monkeypatch):
    """No background `supervisorctl restart opencode` from code under test (#715).

    The LLM propagator restarts the chat engine, never awaited, whenever the
    generated opencode.json changed, which under test is every app startup
    and provider save. Each test's event loop then closed under a running
    supervisorctl (CI installs supervisor), and its transport was collected
    later as "Event loop is closed": 284 of them a run, shown by CI as red
    failure annotations on a job that passed. test_opencode_server tests
    restart() itself; test_opencode_engine_restart installs its own fake.
    """
    if request.node.module.__name__.endswith("test_opencode_server"):
        return
    from services import opencode_server

    async def no_restart() -> bool:
        return False

    monkeypatch.setattr(opencode_server, "restart", no_restart)


@pytest.fixture
def tmp_db(tmp_path):
    """Create a temporary SQLite database path."""
    return str(tmp_path / "test_studio.db")


@pytest.fixture
def client(tmp_db, monkeypatch):
    """Create a TestClient with a patched database path."""
    # Patch the database path before importing main
    monkeypatch.setenv("HOME", tempfile.mkdtemp())

    # Keep startup hermetic: don't seed image-bundled tools (would run real
    # knowledge adapters if e.g. opencode is on the dev machine's PATH).
    monkeypatch.setenv("STUDIO_DEFAULT_TOOLS", "")
    # The catalog fills blank descriptions from GitHub; tests must not reach
    # the network, and CI would burn the unauthenticated rate limit doing it.
    monkeypatch.setenv("STUDIO_MARKETPLACE_ENRICH", "0")

    # Set KNOWLEDGE_ROOT to a temp dir for tests
    knowledge_dir = tempfile.mkdtemp()
    monkeypatch.setenv("KNOWLEDGE_ROOT", knowledge_dir)

    # Create required knowledge subdirs
    for subdir in ("skills", "agents", "templates", "examples", "references"):
        os.makedirs(os.path.join(knowledge_dir, subdir), exist_ok=True)

    import sys
    # Ensure studio-api is on the path
    studio_api_dir = os.path.dirname(os.path.dirname(__file__))
    if studio_api_dir not in sys.path:
        sys.path.insert(0, studio_api_dir)

    from db import Database
    from main import app

    # Replace the module-level db with our test db
    import main
    main.db = Database(db_path=tmp_db)

    # routers/files.py freezes WORKSPACE_ROOT from $HOME at import time, which
    # is before (or independent of) the HOME patch above — so anything writing
    # through the files API lands in the developer's *real* ~/work. The upload
    # endpoint made that visible by creating files there; repoint the constant
    # so no test can write outside its tmpdir. Same hazard, and same fix, as
    # STUDIO_SCAN_DIR at the top of this file.
    import routers.files

    workspace = tempfile.mkdtemp()
    monkeypatch.setattr(routers.files, "WORKSPACE_ROOT", workspace)

    with TestClient(app) as tc:
        tc.workspace_root = workspace  # type: ignore[attr-defined]
        yield tc
