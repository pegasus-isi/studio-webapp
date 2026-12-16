"""Image build hardening from the August review (#639).

Both images are built from text files no test otherwise reads, and every one
of these regressed or stayed open for months because nothing failed when it
did: an unpinned rebuild, a lockfile quietly ignored, a world-writable
directory on PATH. These pin the decisions down.
"""

from __future__ import annotations

import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DOCKERFILE = os.path.join(ROOT, "Dockerfile")
OOD_DEF = os.path.join(ROOT, "ood-app", "studio-el9.def")
CHAT_EXT = os.path.join(ROOT, "jupyter-pegasusai-chat")

# The JupyterLab stack installed in one `pip install` block in each image.
_STACK = ("jupyterlab", "jupyterlab-git", "notebook", "ipykernel", "numpy",
          "pandas", "matplotlib", "scipy", "pypdf")


def _code(path: str) -> str:
    """The file without comment lines."""
    with open(path, encoding="utf-8") as fh:
        return "".join(l for l in fh if not l.lstrip().startswith("#"))


def _pins(path: str) -> dict[str, str]:
    """{package: spec} for the JupyterLab stack and supervisor."""
    out: dict[str, str] = {}
    for name in (*_STACK, "supervisor"):
        m = re.search(
            rf"""(?:^|\s)"?{re.escape(name)}([=<>!~][^\s"\\]*)?"?(?:\s*\\)?\s*$""",
            _code(path), re.MULTILINE,
        )
        assert m, f"{name} is no longer installed in {os.path.basename(path)}"
        out[name] = m.group(1) or ""
    return out


def test_dockerfile_pins_the_whole_jupyter_stack_exactly():
    pins = _pins(DOCKERFILE)
    loose = {k: v for k, v in pins.items() if not re.fullmatch(r"==[\w.]+", v)}
    assert not loose, f"unpinned in the Dockerfile: {loose}"


def test_ood_image_pins_the_same_versions():
    assert _pins(OOD_DEF) == _pins(DOCKERFILE)


def test_web_build_installs_only_from_the_lockfile():
    code = _code(DOCKERFILE)
    assert re.search(r"^RUN npm ci\b", code, re.MULTILINE)
    assert "|| npm install" not in code, "the npm ci fallback ignores the lockfile"
    assert os.path.isfile(os.path.join(ROOT, "studio-web", "package-lock.json"))


def test_chat_extension_builds_from_its_committed_lockfile():
    assert os.path.isfile(os.path.join(CHAT_EXT, "yarn.lock"))
    with open(os.path.join(CHAT_EXT, ".gitignore"), encoding="utf-8") as fh:
        assert "yarn.lock" not in fh.read().split()
    for path in (DOCKERFILE, OOD_DEF):
        code = _code(path)
        assert "touch yarn.lock" not in code, path
        assert "jlpm install --immutable" in code, path


def test_image_npm_prefix_is_not_writable_by_the_user():
    # On PATH ahead of /usr/bin and holding the opencode binary supervisord
    # runs as the chat engine.
    for path in (DOCKERFILE, OOD_DEF):
        code = _code(path)
        assert not re.search(r"chmod\s+(-R\s+)?(777|a\+rwX)\s+/opt/npm-global", code), path
        assert "chmod -R a+rX,go-w /opt/npm-global" in code, path


def test_startup_reconcile_installs_where_the_installer_does():
    # Not into the env's NPM_CONFIG_PREFIX, which is the root-owned image one.
    with open(os.path.join(ROOT, "studio-api", "main.py"), encoding="utf-8") as fh:
        main = fh.read()
    assert 'os.environ.get("NPM_CONFIG_PREFIX", "/opt/npm-global")' not in main
    assert "tool_env import npm_prefix" in main


def test_dockerfile_cites_no_missing_makefile():
    assert not os.path.exists(os.path.join(ROOT, "Makefile"))
    with open(DOCKERFILE, encoding="utf-8") as fh:
        assert "Makefile" not in fh.read()
