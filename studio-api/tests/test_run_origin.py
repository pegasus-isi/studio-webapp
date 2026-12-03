"""Who submitted a run: the Run button, or an agent Studio launched.

The contract under test: the environment variables Studio gives an agent are
the ones Pegasus turns into the properties the scanner reads back; the scanner
reports the mark on both run listings; a run without one reads as "not
recorded" (None), never as the user; and nothing in a user-writable properties
file can push an arbitrary string into the UI or the model's context.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from services import run_origin as ro

REPO = Path(__file__).resolve().parents[2]


def _pegasus_env_to_property(name: str) -> str:
    """Pegasus's own rule (CommonProperties.retrievePropertiesFromEnvironment):
    strip the leading '_', lower-case, then '__' becomes '.'."""
    assert name.startswith("_PEGASUS")
    return name[1:].lower().replace("__", ".")


def _run(tmp: Path, props: str | None, *, name: str = "pegasus.123.properties") -> tuple[str, dict]:
    run_dir = tmp / "submit" / "alice" / "pegasus" / "wf" / "run0001"
    run_dir.mkdir(parents=True)
    bd = {"wf_uuid": "u-1", "pegasus_wf_name": "wf-0"}
    if props is not None:
        (run_dir / name).write_text(props)
        bd["properties"] = name
    lines = [f'{k}: "{v}"' for k, v in bd.items()]
    (run_dir / "braindump.yml").write_text("\n".join(lines) + "\n")
    return str(run_dir), bd


def test_env_names_become_the_properties_the_scanner_reads():
    env = ro.agent_env("opencode")
    props = {_pegasus_env_to_property(k): v for k, v in env.items()}
    assert props == {ro.PROP_SUBMITTED_BY: "agent", ro.PROP_AGENT: "opencode"}


def test_studio_plan_args_set_the_same_property():
    assert ro.studio_plan_args() == [f"-D{ro.PROP_SUBMITTED_BY}=studio"]


def test_agent_env_drops_an_unusable_tool_id():
    env = ro.agent_env("Bad Tool; rm -rf")
    assert env == {ro.ENV_SUBMITTED_BY: "agent"}


def test_opencode_launcher_exports_the_names_run_origin_reads():
    """The shell script cannot import the module, so pin the spelling."""
    script = (REPO / "docker" / "supervisor" / "scripts" / "opencode.sh").read_text()
    assert f"export {ro.ENV_SUBMITTED_BY}=agent" in script
    assert f"export {ro.ENV_AGENT}=opencode" in script
    # Exported before the engine starts, so every tool shell inherits it.
    assert script.index(ro.ENV_SUBMITTED_BY) < script.index("exec opencode serve")


def test_reads_an_agent_run(tmp_path):
    # As java.util.Properties.store() writes it: a header, then key=value.
    run_dir, bd = _run(
        tmp_path,
        "#Pegasus USER PROPERTIES AT RUNTIME \n"
        "#Mon Dec 01 10:00:00 UTC 2026\n"
        "pegasus.catalog.site.file=/home/alice/sites.yml\n"
        "pegasus.studio.agent=claude-code\n"
        "pegasus.studio.submitted_by=agent\n",
    )
    assert ro.read_origin(run_dir, bd) == {"submitted_by": "agent", "agent": "claude-code"}


def test_reads_a_studio_run(tmp_path):
    run_dir, bd = _run(tmp_path, "pegasus.studio.submitted_by = studio\n")
    assert ro.read_origin(run_dir, bd) == {"submitted_by": "studio", "agent": None}


def test_unescapes_stored_values(tmp_path):
    run_dir, bd = _run(tmp_path, "pegasus.studio.submitted_by=\\u0061gent\npegasus.studio.agent=open\\code\n")
    assert ro.read_origin(run_dir, bd) == {"submitted_by": "agent", "agent": "opencode"}


@pytest.mark.parametrize(
    "props",
    [
        None,  # braindump names no properties file (an old or hand-made run)
        "",  # file with nothing in it
        "pegasus.mode=development\n",  # planned before this existed, or by hand
        "pegasus.studio.submitted_by=the-user\n",  # not a value we write
    ],
)
def test_no_record_reads_as_none(tmp_path, props):
    run_dir, bd = _run(tmp_path, props)
    assert ro.read_origin(run_dir, bd) == {"submitted_by": None, "agent": None}


def test_agent_name_only_with_an_agent_mark(tmp_path):
    run_dir, bd = _run(tmp_path, "pegasus.studio.submitted_by=studio\npegasus.studio.agent=opencode\n")
    assert ro.read_origin(run_dir, bd)["agent"] is None


def test_an_unusable_agent_name_is_dropped(tmp_path):
    run_dir, bd = _run(
        tmp_path,
        "pegasus.studio.submitted_by=agent\npegasus.studio.agent=<img src=x onerror=alert(1)>\n",
    )
    assert ro.read_origin(run_dir, bd) == {"submitted_by": "agent", "agent": None}


def test_refuses_a_properties_path_outside_the_run(tmp_path):
    outside = tmp_path / "elsewhere.properties"
    outside.write_text("pegasus.studio.submitted_by=agent\n")
    run_dir, bd = _run(tmp_path, None)
    bd["properties"] = os.path.relpath(outside, run_dir)
    assert ro.read_origin(run_dir, bd) == {"submitted_by": None, "agent": None}


def test_unreadable_file_never_raises(tmp_path):
    run_dir, bd = _run(tmp_path, None)
    bd["properties"] = "missing.properties"
    assert ro.read_origin(run_dir, bd) == {"submitted_by": None, "agent": None}


def test_both_listings_carry_the_mark(tmp_path):
    from services.workflow_scanner import discover_projects, discover_runs

    project = tmp_path / "wf"
    project.mkdir()
    (project / "workflow_generator.py").write_text("# gen\n")
    _run(project, "pegasus.studio.submitted_by=agent\npegasus.studio.agent=opencode\n")

    runs = discover_runs(workspace=str(tmp_path))
    assert [(r["submitted_by"], r["agent"]) for r in runs] == [("agent", "opencode")]

    (proj,) = discover_projects(workspace=str(tmp_path))
    (run,) = proj["submitted_runs"]
    assert (run["submitted_by"], run["agent"]) == ("agent", "opencode")


def _create_tool_session(client, monkeypatch, *, installed: bool) -> dict:
    """POST /api/terminals for a tool, capturing the env the session gets."""
    import routers.terminal as term

    captured: dict = {}

    def fake_create(**kw):
        captured.update(kw)
        return {"id": "s1"}

    monkeypatch.setattr(
        term,
        "get_tool_info",
        lambda tool_id: {"type": "terminal", "binary": "claude", "name": "Claude Code"},
    )
    monkeypatch.setattr(term.shutil, "which", lambda b: "/usr/bin/claude" if installed else None)
    monkeypatch.setattr(term.ts, "create", fake_create)
    monkeypatch.setattr(term.ts, "meta", lambda s: s)
    resp = client.post("/api/terminals", json={"type": "tool", "tool_id": "claude-code"})
    assert resp.status_code == 200, resp.text
    return captured


def test_an_agent_terminal_is_marked(client, monkeypatch):
    env = _create_tool_session(client, monkeypatch, installed=True)["env"]
    assert env[ro.ENV_SUBMITTED_BY] == "agent"
    assert env[ro.ENV_AGENT] == "claude-code"


def test_the_missing_tool_fallback_shell_is_not_marked(client, monkeypatch):
    """Without the binary the session is plain bash; what the user types there
    is not the agent's."""
    env = _create_tool_session(client, monkeypatch, installed=False)["env"]
    assert ro.ENV_SUBMITTED_BY not in env
    assert ro.ENV_AGENT not in env
