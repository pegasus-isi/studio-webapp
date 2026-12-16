"""A project's generator runs on the kernel its notebooks would use.

conftest's _no_host_jupyter_kernels points every Jupyter dir at an empty tmp
tree; these tests add the kernelspecs and configs they need on top of it.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys

import pytest

import services.run_flow as rf
import services.workflow_kernel as wk


def _data_dir() -> str:
    return os.environ["JUPYTER_DATA_DIR"]


def _kernel(name: str, argv0: str, env: dict | None = None,
            language: str = "python", data_dir: str | None = None) -> None:
    kdir = os.path.join(data_dir or _data_dir(), "kernels", name)
    os.makedirs(kdir, exist_ok=True)
    spec = {
        "argv": [argv0, "-m", "ipykernel_launcher", "-f", "{connection_file}"],
        "display_name": f"Python ({name})",
        "language": language,
    }
    if env is not None:
        spec["env"] = env
    with open(os.path.join(kdir, "kernel.json"), "w") as f:
        json.dump(spec, f)


def _default_kernel(name: str, config_dir: str | None = None) -> None:
    d = config_dir or os.environ["JUPYTER_CONFIG_DIR"]
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "jupyter_server_config.json"), "w") as f:
        json.dump({"MappingKernelManager": {"default_kernel_name": name}}, f)


def _fake_env(tmp_path, name: str = "myenv") -> str:
    """An 'environment' whose bin/python is a wrapper around this Python.

    The wrapper exports a marker, so a generator can prove it was started
    through the env's interpreter and not the image's python3.
    """
    bindir = tmp_path / "envs" / name / "bin"
    bindir.mkdir(parents=True)
    py = bindir / "python"
    py.write_text(
        "#!/bin/sh\n"
        f"export STARTED_BY_ENV_PYTHON={name}\n"
        f'exec "{sys.executable}" "$@"\n'
    )
    py.chmod(py.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(py)


# --- resolution ------------------------------------------------------------


def test_nothing_configured_keeps_the_image_python(tmp_path):
    rt = wk.resolve(str(tmp_path))
    assert (rt.python, rt.env, rt.source) == ("python3", {}, "system")


def test_jupyterlabs_default_kernel_is_used(tmp_path):
    py = _fake_env(tmp_path, "student-env")
    _kernel("student-kernel", py, env={"JAVA_HOME": "/x/jvm", "SPARK_HOME": "/x/spark"})
    _default_kernel("student-kernel")

    rt = wk.resolve(str(tmp_path))
    assert rt.python == py
    assert rt.source == "default"
    assert rt.env == {"JAVA_HOME": "/x/jvm", "SPARK_HOME": "/x/spark"}
    assert "Python (student-kernel)" in rt.describe()


def test_the_project_file_wins_over_the_default(tmp_path):
    _kernel("student-kernel", _fake_env(tmp_path, "student-env"))
    mine = _fake_env(tmp_path, "rdkit")
    _kernel("rdkit", mine)
    _default_kernel("student-kernel")
    (tmp_path / ".studio-kernel").write_text("# which kernel runs workflow.py\nrdkit\n")

    rt = wk.resolve(str(tmp_path))
    assert (rt.python, rt.source) == (mine, "project")


def test_python3_in_the_project_file_opts_out_of_the_default(tmp_path):
    """How a marketplace template keeps the image's Python in a class pod."""
    _kernel("student-kernel", _fake_env(tmp_path, "student-env"))
    _default_kernel("student-kernel")
    (tmp_path / ".studio-kernel").write_text("python3\n")

    rt = wk.resolve(str(tmp_path))
    assert (rt.python, rt.env, rt.source) == ("python3", {}, "project")


def test_a_named_kernel_that_is_missing_is_an_error_not_a_fallback(tmp_path):
    _kernel("other", _fake_env(tmp_path, "other"))
    (tmp_path / ".studio-kernel").write_text("ghost\n")

    with pytest.raises(wk.KernelError, match="'ghost', which is not installed") as e:
        wk.resolve(str(tmp_path))
    assert "other" in str(e.value)  # lists what is installed


def test_a_named_kernel_whose_env_was_removed_is_an_error(tmp_path):
    _kernel("gone", str(tmp_path / "envs" / "gone" / "bin" / "python"))
    (tmp_path / ".studio-kernel").write_text("gone\n")

    with pytest.raises(wk.KernelError, match="does not exist any more"):
        wk.resolve(str(tmp_path))


def test_a_broken_default_kernel_falls_back_to_the_image_python(tmp_path):
    """The project asked for nothing, so a bad image default must not block it."""
    _kernel("student-kernel", str(tmp_path / "nope" / "python"))
    _default_kernel("student-kernel")
    assert wk.resolve(str(tmp_path)).python == "python3"

    _default_kernel("not-installed")
    assert wk.resolve(str(tmp_path)).python == "python3"


def test_a_non_python_kernel_is_refused(tmp_path):
    _kernel("ir", "/usr/bin/R", language="R")
    (tmp_path / ".studio-kernel").write_text("ir\n")
    with pytest.raises(wk.KernelError, match="not a Python kernel"):
        wk.resolve(str(tmp_path))


def test_a_bare_python_in_the_spec_means_the_image_python(tmp_path):
    _kernel("plain", "python")
    (tmp_path / ".studio-kernel").write_text("plain\n")
    assert wk.resolve(str(tmp_path)).python == "python3"


def test_kernel_env_expands_variables_like_jupyter_client(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", "/home/someone")
    _kernel("k", _fake_env(tmp_path), env={"SPARK_LOCAL_DIRS": "${HOME}/spark-tmp"})
    (tmp_path / ".studio-kernel").write_text("k\n")
    assert wk.resolve(str(tmp_path)).env == {"SPARK_LOCAL_DIRS": "/home/someone/spark-tmp"}


def test_the_users_config_overrides_the_systems(tmp_path, monkeypatch):
    system = tmp_path / "etc-jupyter"
    monkeypatch.setattr(wk, "SYSTEM_CONFIG_DIRS", [str(system)])
    _default_kernel("student-kernel", config_dir=str(system))
    _default_kernel("python3")  # the user's own ~/.jupyter
    assert wk.default_kernel_name() == "python3"


def test_a_kernel_in_a_system_data_dir_is_found(tmp_path, monkeypatch):
    """Where the class build installs student-kernel (--prefix /usr/local)."""
    system = tmp_path / "usr-local-share-jupyter"
    monkeypatch.setattr(wk, "SYSTEM_DATA_DIRS", [str(system)])
    py = _fake_env(tmp_path, "student-env")
    _kernel("student-kernel", py, data_dir=str(system))
    _default_kernel("student-kernel")
    assert wk.resolve(str(tmp_path)).python == py


# --- the secrets still sit on top ------------------------------------------


def test_secrets_layer_over_the_kernel_env(monkeypatch):
    import services.workflow_secrets as ws

    async def overlay():
        return {"JAVA_HOME": "/from/settings", "KAGGLE_KEY": "tok"}

    monkeypatch.setattr(ws, "env_overlay", overlay)
    env = asyncio.run(ws.subprocess_env({"JAVA_HOME": "/from/kernel", "SPARK_HOME": "/s"}))
    assert env["JAVA_HOME"] == "/from/settings"
    assert env["SPARK_HOME"] == "/s"
    assert env["KAGGLE_KEY"] == "tok"
    assert env["PATH"] == os.environ["PATH"]


# --- every place that starts a generator uses it ---------------------------


_GENERATOR = (
    "import json, os, sys\n"
    "with open('ran.json', 'w') as f:\n"
    "    json.dump({'env_python': os.environ.get('STARTED_BY_ENV_PYTHON'),\n"
    "               'kernel_var': os.environ.get('FROM_KERNELSPEC')}, f)\n"
    "with open('workflow.yml', 'w') as fh:\n"
    "    fh.write('pegasus: \"5.0\"\\njobs: []\\n')\n"
)


def _project_on_kernel(tmp_path) -> str:
    project = tmp_path / "proj"
    project.mkdir()
    (project / "workflow_generator.py").write_text(_GENERATOR)
    _kernel("myenv", _fake_env(tmp_path), env={"FROM_KERNELSPEC": "yes"})
    (project / ".studio-kernel").write_text("myenv\n")
    return str(project)


def _drive(project_dir: str) -> rf.RunFlow:
    async def scenario():
        flow = rf.RunFlowManager().start(
            project_id="proj",
            project_dir=project_dir,
            generator_file=os.path.join(project_dir, "workflow_generator.py"),
            has_container_def=False,
            generator_args=[],
            site="condorpool",
            output_site="local",
        )
        await asyncio.wait_for(flow._task, timeout=60)
        return flow

    return asyncio.run(scenario())


def test_the_run_flow_generates_on_the_projects_kernel(tmp_path):
    """End to end, real subprocess: the env's python, with the kernelspec's env."""
    project_dir = _project_on_kernel(tmp_path)
    flow = _drive(project_dir)

    with open(os.path.join(project_dir, "ran.json")) as f:
        ran = json.load(f)
    assert ran == {"env_python": "myenv", "kernel_var": "yes"}
    stages = {s["key"]: s["status"] for s in flow.snapshot()["stages"]}
    assert stages["generate"] == "done"
    lines = [e["line"] for e in flow._events if e.get("type") == "line"]
    assert any("Python (myenv)" in ln and ".studio-kernel" in ln for ln in lines)


def test_the_run_flow_explains_a_missing_kernel(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    (project / "workflow_generator.py").write_text("raise SystemExit('must not run')\n")
    (project / ".studio-kernel").write_text("student-kernel\n")

    flow = _drive(str(project))
    failure = flow.snapshot()["failure"]
    assert failure["stage"] == "generate"
    assert "student-kernel" in failure["cause"]
    assert "studio-env create student-kernel" in failure["action"]


def test_generate_runs_on_the_projects_kernel(client, monkeypatch, tmp_path):
    import routers.workflows as wf

    project_dir = _project_on_kernel(tmp_path)

    async def _projects(ws=None):
        return [{
            "project_id": "proj", "project_dir": project_dir,
            "has_generator": True, "generator_file": "workflow_generator.py",
        }]

    monkeypatch.setattr(wf, "discover_projects_async", _projects)
    resp = client.post("/api/workflows/projects/proj/generate", json={"args": []})
    body = resp.json()
    assert body["status"] == "generated", body
    assert body["output"].startswith("Running the generator on Python (myenv)")
    with open(os.path.join(project_dir, "ran.json")) as f:
        assert json.load(f) == {"env_python": "myenv", "kernel_var": "yes"}


def test_generate_reports_a_missing_kernel_without_running(client, monkeypatch, tmp_path):
    import routers.workflows as wf

    project = tmp_path / "proj"
    project.mkdir()
    (project / ".studio-kernel").write_text("ghost\n")

    async def _projects(ws=None):
        return [{
            "project_id": "proj", "project_dir": str(project),
            "has_generator": True, "generator_file": "workflow_generator.py",
        }]

    async def must_not_spawn(*a, **k):
        raise AssertionError("generator must not start on an unresolved kernel")

    monkeypatch.setattr(wf, "discover_projects_async", _projects)
    monkeypatch.setattr(wf.asyncio, "create_subprocess_exec", must_not_spawn)
    body = client.post("/api/workflows/projects/proj/generate", json={"args": []}).json()
    assert body["status"] == "error"
    assert "'ghost', which is not installed" in body["output"]


def test_introspection_runs_on_the_projects_kernel(tmp_path):
    """A generator that only imports in its env must still produce a form."""
    from services.generator_introspect import introspect_generator

    project = tmp_path / "proj"
    project.mkdir()
    (project / "workflow_generator.py").write_text(
        "import argparse, os\n"
        "assert os.environ.get('STARTED_BY_ENV_PYTHON') == 'myenv', 'wrong python'\n"
        "assert os.environ.get('FROM_KERNELSPEC') == 'yes', 'no kernel env'\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--clusters', type=int, default=3)\n"
        "p.parse_args()\n"
    )
    # With an env block, as every studio-env and class kernel has: the path
    # that once crashed on a missing helper while an env-less spec passed.
    _kernel("myenv", _fake_env(tmp_path), env={"FROM_KERNELSPEC": "yes"})
    (project / ".studio-kernel").write_text("myenv\n")

    schema = asyncio.run(introspect_generator(str(project)))
    assert [p["dest"] for p in schema["params"]] == ["clusters"], schema


# --- the Run form's picker -------------------------------------------------


def _one_project(monkeypatch, project_dir: str) -> None:
    import routers.workflows as wf

    async def _projects(ws=None):
        return [{
            "project_id": "proj", "project_dir": project_dir,
            "has_generator": True, "generator_file": "workflow_generator.py",
        }]

    monkeypatch.setattr(wf, "discover_projects_async", _projects)


def test_the_picker_lists_usable_python_kernels(client, monkeypatch, tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    _kernel("envtest", _fake_env(tmp_path, "envtest"))
    _kernel("gone", str(tmp_path / "nope" / "python"))
    _kernel("ir", "/usr/bin/R", language="R")
    _one_project(monkeypatch, str(project))

    state = client.get("/api/workflows/projects/proj/kernel").json()
    assert [k["name"] for k in state["kernels"]] == ["python3", "envtest"]
    assert state["kernel"] is None
    assert state["effective"]["kernel"] == "python3"
    assert state["default"]["kernel"] == "python3"


def test_choosing_a_kernel_writes_the_project_file(client, monkeypatch, tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    _kernel("envtest", _fake_env(tmp_path, "envtest"))
    _one_project(monkeypatch, str(project))

    state = client.put("/api/workflows/projects/proj/kernel",
                       json={"kernel": "envtest"}).json()
    assert state["kernel"] == "envtest"
    assert state["effective"] == {
        "kernel": "envtest", "display_name": "Python (envtest)", "source": "project",
    }
    assert wk.project_kernel_name(str(project)) == "envtest"

    # null goes back to following JupyterLab's default.
    state = client.put("/api/workflows/projects/proj/kernel", json={"kernel": None}).json()
    assert state["kernel"] is None
    assert not (project / ".studio-kernel").exists()


def test_an_unknown_kernel_is_refused(client, monkeypatch, tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    _one_project(monkeypatch, str(project))

    resp = client.put("/api/workflows/projects/proj/kernel", json={"kernel": "ghost"})
    assert resp.status_code == 400
    assert not (project / ".studio-kernel").exists()


def test_the_picker_reports_a_broken_project_choice(client, monkeypatch, tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    (project / ".studio-kernel").write_text("ghost\n")
    _one_project(monkeypatch, str(project))

    state = client.get("/api/workflows/projects/proj/kernel").json()
    assert state["kernel"] == "ghost"
    assert state["effective"] is None
    assert "'ghost', which is not installed" in state["error"]
