"""docker/micromamba/studio-env, run for real against a fake micromamba:
how it finds micromamba's root.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

STUDIO_ENV = Path(__file__).resolve().parents[2] / "docker" / "micromamba" / "studio-env"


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
