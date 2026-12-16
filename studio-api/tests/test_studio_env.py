"""docker/micromamba/studio-env, run for real against a fake micromamba and a
fake environment python: how it finds micromamba's root, and the kernelspec
`register` writes (and that the generator runtime reads it like Jupyter).

conftest's _no_host_jupyter_kernels points JUPYTER_DATA_DIR at an empty tmp
tree, so the kernelspecs written here never touch the host's.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

import services.workflow_kernel as wk

STUDIO_ENV = Path(__file__).resolve().parents[2] / "docker" / "micromamba" / "studio-env"

#: The kernel PATH after the env's bin: the image's standard PATH, ${HOME} literal.
IMAGE_PATH = (
    "${HOME}/.npm-global/bin:${HOME}/.local/bin:/opt/npm-global/bin:"
    "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
)

def _bash4() -> str | None:
    """A bash new enough for the script (the image's is 5; macOS's /bin/bash
    is 3.2, which lacks ${var,,})."""
    for cand in (shutil.which("bash"), "/opt/homebrew/bin/bash", "/usr/local/bin/bash",
                 "/bin/bash"):
        if not cand or not os.access(cand, os.X_OK):
            continue
        out = subprocess.run([cand, "-c", "echo ${BASH_VERSINFO[0]}"],
                             capture_output=True, text=True)
        if out.returncode == 0 and out.stdout.strip().isdigit() and int(out.stdout) >= 4:
            return cand
    return None


BASH = _bash4()
pytestmark = pytest.mark.skipif(BASH is None, reason="studio-env needs bash >= 4")

needs_image_python = pytest.mark.skipif(
    not os.access("/usr/bin/python3", os.X_OK),
    reason="studio-env parses micromamba's JSON with /usr/bin/python3",
)

#: `micromamba info --json` from micromamba 2.10.0 (the version the
#: Dockerfile pins), trimmed.
INFO_2_10 = {
    "base environment": "/home/u/.local/share/mamba",
    "channels": ["https://conda.anaconda.org/conda-forge/linux-64"],
    "env location": "/home/u/.local/share/mamba",
    "environment": "base (not found)",
    "envs directories": ["/home/u/.local/share/mamba/envs"],
    "libmamba version": "2.10.0",
    "micromamba version": "2.10.0",
    "platform": "linux-64",
}


def _executable(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _fake_micromamba(bindir: Path, info: str | None, rc: int = 0) -> None:
    """`micromamba info --json` prints ``info`` and exits ``rc``; any other
    command is a test failure (exit 99)."""
    bindir.mkdir(parents=True, exist_ok=True)
    out = bindir / "info.json"
    out.write_text(info or "")
    _executable(bindir / "micromamba", (
        "#!/bin/sh\n"
        f'if [ "$1 $2" = "info --json" ]; then cat "{out}"; exit {rc}; fi\n'
        'echo "unexpected: micromamba $*" >&2; exit 99\n'
    ))


def _fake_env_python(prefix: Path) -> Path:
    """bin/python that has ipykernel and whose `-m ipykernel install --user`
    writes the kernelspec it was asked for, as ipykernel would."""
    py = prefix / "bin" / "python"
    _executable(py, f"""#!{sys.executable}
import json, os, sys
args = sys.argv[1:]
if args[:1] == ["-c"]:
    sys.exit(0)
assert args[:3] == ["-m", "ipykernel", "install"], args
name, display, env = None, None, {{}}
i = 3
while i < len(args):
    a = args[i]
    if a == "--name":
        name = args[i + 1]; i += 2
    elif a == "--display-name":
        display = args[i + 1]; i += 2
    elif a == "--env":
        env[args[i + 1]] = args[i + 2]; i += 3
    else:
        i += 1
kdir = os.path.join(os.environ["JUPYTER_DATA_DIR"], "kernels", name)
os.makedirs(kdir, exist_ok=True)
with open(os.path.join(kdir, "kernel.json"), "w") as f:
    json.dump({{"argv": [sys.argv[0], "-m", "ipykernel_launcher", "-f", "{{connection_file}}"],
               "display_name": display, "language": "python", "env": env}}, f)
""")
    return py


def _run(tmp_path: Path, *args: str, path: str | None = None,
         **env: str) -> subprocess.CompletedProcess:
    bindir = tmp_path / "bin"
    full = {
        "HOME": str(tmp_path / "home"),
        "JUPYTER_DATA_DIR": os.environ["JUPYTER_DATA_DIR"],
        "PATH": path or f"{bindir}:/usr/bin:/bin",
        # No Pegasus to link in a test: link_pegasus returns quietly.
        "PEGASUS_PYTHON": "false",
    }
    full.update(env)
    return subprocess.run([BASH, str(STUDIO_ENV), *args], env=full,
                          capture_output=True, text=True, timeout=60)


# --- micromamba's root, from its JSON ------------------------------------------------


@needs_image_python
def test_root_prefix_from_micromamba_2_10(tmp_path):
    _fake_micromamba(tmp_path / "bin", json.dumps(INFO_2_10, indent=4))
    r = _run(tmp_path, "list")
    assert r.returncode == 0, r.stderr
    assert "Environments (/home/u/.local/share/mamba/envs):" in r.stdout


@needs_image_python
def test_root_prefix_key_is_accepted(tmp_path):
    _fake_micromamba(tmp_path / "bin", json.dumps({"root_prefix": "/opt/mm"}))
    r = _run(tmp_path, "list")
    assert r.returncode == 0, r.stderr
    assert "Environments (/opt/mm/envs):" in r.stdout


@needs_image_python
def test_root_prefix_that_sed_could_not_read(tmp_path):
    """Escaped quotes, one-line JSON: what the old sed missed or mangled."""
    root = '/home/a b/"q"/mamba'
    _fake_micromamba(tmp_path / "bin", json.dumps({"x": 1, "base environment": root}))
    r = _run(tmp_path, "list")
    assert r.returncode == 0, r.stderr
    assert f"Environments ({root}/envs):" in r.stdout


@needs_image_python
@pytest.mark.parametrize(
    "info,rc,why",
    [
        (json.dumps({"env location": "/x"}), 0, 'no "base environment" or "root_prefix"'),
        (json.dumps({"base environment": ""}), 0, 'no "base environment" or "root_prefix"'),
        (json.dumps(["/x"]), 0, 'no "base environment" or "root_prefix"'),
        ("error: something broke", 0, "not JSON"),
        (json.dumps(INFO_2_10), 1, "'micromamba info --json' failed"),
    ],
)
def test_root_prefix_failures_say_why(tmp_path, info, rc, why):
    _fake_micromamba(tmp_path / "bin", info, rc)
    r = _run(tmp_path, "list")
    assert r.returncode == 1
    assert r.stdout == ""
    assert r.stderr.startswith("studio-env: could not ask micromamba for its root prefix")
    assert why in r.stderr


def test_a_set_root_prefix_is_used_without_asking(tmp_path):
    _fake_micromamba(tmp_path / "bin", None, rc=7)
    r = _run(tmp_path, "list", MAMBA_ROOT_PREFIX="/given")
    assert r.returncode == 0, r.stderr
    assert "Environments (/given/envs):" in r.stdout


# --- the kernelspec `register` writes ------------------------------------------------


def _register(tmp_path: Path, name: str = "rdkit", *, path: str | None = None
              ) -> tuple[Path, dict]:
    root = tmp_path / "mamba"
    prefix = root / "envs" / name
    _fake_env_python(prefix)
    _fake_micromamba(tmp_path / "bin", None, rc=7)
    r = _run(tmp_path, "register", name, path=path, MAMBA_ROOT_PREFIX=str(root))
    assert r.returncode == 0, r.stderr
    spec_file = Path(os.environ["JUPYTER_DATA_DIR"]) / "kernels" / name / "kernel.json"
    return prefix, json.loads(spec_file.read_text())


def test_register_builds_path_from_the_image_not_the_caller(tmp_path):
    """Whatever PATH the calling shell has — another env activated, a
    scratch dir — the kernel gets its env's bin, then the image's PATH."""
    other = tmp_path / "mamba" / "envs" / "other" / "bin"
    caller = f"{other}:{tmp_path / 'bin'}:/tmp/scratch-tools:/usr/bin:/bin"
    prefix, spec = _register(tmp_path, path=caller)
    assert spec["env"]["PATH"] == f"{prefix}/bin:{IMAGE_PATH}"
    assert spec["env"]["CONDA_PREFIX"] == str(prefix)
    assert spec["env"]["PYTHONNOUSERSITE"] == "1"
    # ${HOME} left for jupyter_client; the registering user's home not baked in.
    assert str(tmp_path / "home") not in json.dumps(spec)


def test_register_path_is_the_same_from_any_shell(tmp_path):
    _, a = _register(tmp_path, path=f"{tmp_path / 'bin'}:/usr/bin:/bin")
    _, b = _register(tmp_path, path=f"/somewhere/else:{tmp_path / 'bin'}:/usr/local/bin:/usr/bin:/bin")
    assert a["env"]["PATH"] == b["env"]["PATH"]


def test_registered_kernel_path_expands_home_for_the_generator(tmp_path, monkeypatch):
    """The generator runtime reads the spec like jupyter_client: ${HOME} is
    the home of whoever runs it."""
    prefix, _ = _register(tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    (project / wk.PROJECT_KERNEL_FILE).write_text("rdkit\n")
    monkeypatch.setenv("HOME", "/home/someone")
    rt = wk.resolve(str(project))
    assert rt.python == str(prefix / "bin" / "python")
    assert rt.env["PATH"] == (
        f"{prefix}/bin:/home/someone/.npm-global/bin:/home/someone/.local/bin:"
        "/opt/npm-global/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    )
