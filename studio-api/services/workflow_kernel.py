"""Which Python runs a project's workflow generator: the one its notebooks use.

Studio ran every ``workflow.py`` as ``python3``, the image's interpreter, while
JupyterLab runs notebooks on whatever kernel they name. With user environments
(``studio-env``) and the class kernel that split the two: a generator that
imported pyspark, or anything else installed only in an environment, worked
cell by cell in a notebook and failed with ``ModuleNotFoundError`` the moment
Generate or Run started it.

So a generator now runs on a Jupyter kernel, named the way a notebook names
one:

1. ``<project>/.studio-kernel``, one line: a kernel name (``student-kernel``,
   an env made with ``studio-env create``, or ``python3`` for the image's own
   Python). The project's explicit choice, and the way out of a default that
   does not suit it.
2. Otherwise JupyterLab's default kernel (``MappingKernelManager.
   default_kernel_name`` in ``jupyter_server_config.json``), so the generator
   follows the same default a new notebook gets. A class image (CLASS_ENV=1)
   sets that to ``student-kernel``; every other image sets nothing.
3. Otherwise ``python3``, exactly as before.

The kernelspec, not just its interpreter, is what is reused: its ``env``
carries what activation would have set (the env's ``bin`` first on PATH,
CONDA_PREFIX, and for the class kernel JAVA_HOME, SPARK_HOME and
PYSPARK_PYTHON), and without it a PySpark generator starts the wrong Java or
sends Spark's workers to a Python without pyspark. ``Pegasus.api`` is
importable there because ``studio-env`` and the class build link the image's
Pegasus into every env (a ``pegasus.pth``).

Only the generator moves. pegasus-plan, pegasus-run and the jobs keep the
image's tools: a job runs wherever HTCondor sends it, and nothing guarantees
an execute point can see this pod's environments.
"""

from __future__ import annotations

import json
import os
import string
import sys
from dataclasses import dataclass, field
from pathlib import Path

import structlog

log = structlog.get_logger()

#: Project file naming the kernel its generator runs on.
PROJECT_KERNEL_FILE = ".studio-kernel"

#: The image's own kernel: "python3" means the system interpreter, as before.
SYSTEM_KERNEL = "python3"

#: System-wide Jupyter config dirs, searched after the user's own. Module-level
#: so tests can point them at a tmp dir.
SYSTEM_CONFIG_DIRS: list[str] = ["/usr/local/etc/jupyter", "/etc/jupyter"]

#: Jupyter data dirs (each holds ``kernels/``) after the user's: this
#: interpreter's prefix, then system-wide, in jupyter_core.paths' order.
SYSTEM_DATA_DIRS: list[str] = [
    os.path.join(sys.prefix, "share", "jupyter"),
    "/usr/local/share/jupyter",
    "/usr/share/jupyter",
]


class KernelError(Exception):
    """The project names a kernel the generator cannot run on."""


@dataclass
class GeneratorRuntime:
    """How to start a generator: interpreter, environment additions, a label."""

    kernel: str
    python: str
    env: dict[str, str] = field(default_factory=dict)
    display_name: str = ""
    # Where the choice came from: "project", "default" or "system".
    source: str = "system"

    def describe(self) -> str:
        """One line for a run log: which kernel, and why that one."""
        name = self.display_name or self.kernel
        why = {
            "project": f"set in {PROJECT_KERNEL_FILE}",
            "default": "JupyterLab's default kernel",
        }.get(self.source, "the image's Python")
        return f"Running the generator on {name} ({why})."


def _system() -> GeneratorRuntime:
    return GeneratorRuntime(
        kernel=SYSTEM_KERNEL, python="python3", display_name="Python 3 (Studio)",
        source="system",
    )


def _config_dirs() -> list[str]:
    user = os.environ.get("JUPYTER_CONFIG_DIR") or str(Path.home() / ".jupyter")
    return [user, *SYSTEM_CONFIG_DIRS]


def _kernel_dirs() -> list[str]:
    """Jupyter's kernel search path, in its order (jupyter_core.paths)."""
    dirs = [p for p in os.environ.get("JUPYTER_PATH", "").split(os.pathsep) if p]
    dirs.append(
        os.environ.get("JUPYTER_DATA_DIR")
        or str(Path.home() / ".local" / "share" / "jupyter")
    )
    dirs.extend(SYSTEM_DATA_DIRS)
    seen: set[str] = set()
    out = []
    for d in dirs:
        k = os.path.join(d, "kernels")
        if k not in seen:
            seen.add(k)
            out.append(k)
    return out


def default_kernel_name() -> str | None:
    """JupyterLab's default kernel, from the JSON server config, if one is set.

    The user's own config is read first, as Jupyter does. Only the JSON files:
    the image writes its default there (a ``.py`` config would mean executing
    it), and that is the one a class image sets.
    """
    for d in _config_dirs():
        path = os.path.join(d, "jupyter_server_config.json")
        try:
            with open(path) as f:
                cfg = json.load(f)
        except (OSError, ValueError):
            continue
        name = (cfg.get("MappingKernelManager") or {}).get("default_kernel_name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    return None


def project_kernel_name(project_dir: str) -> str | None:
    """The kernel named in the project's ``.studio-kernel``, if any."""
    try:
        text = Path(project_dir, PROJECT_KERNEL_FILE).read_text()
    except OSError:
        return None
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            return line
    return None


def find_kernelspec(name: str) -> tuple[str, dict] | None:
    """(path, parsed kernel.json) for a kernel name, first match wins."""
    for kdir in _kernel_dirs():
        path = os.path.join(kdir, name, "kernel.json")
        try:
            with open(path) as f:
                return path, json.load(f)
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as e:
            log.warning("kernelspec_unreadable", path=path, error=str(e))
            continue
    return None


def installed_kernels() -> list[str]:
    names: set[str] = set()
    for kdir in _kernel_dirs():
        try:
            for entry in os.listdir(kdir):
                if os.path.isfile(os.path.join(kdir, entry, "kernel.json")):
                    names.add(entry)
        except OSError:
            continue
    return sorted(names)


def _runtime_from_spec(name: str, spec: dict, source: str) -> GeneratorRuntime:
    """Turn a kernelspec into a way of starting a script, or raise KernelError."""
    argv = spec.get("argv") or []
    language = str(spec.get("language", "python")).lower()
    if language != "python" or not argv:
        raise KernelError(
            f"Kernel '{name}' is not a Python kernel, so it cannot run a "
            "workflow generator."
        )
    exe = str(argv[0])
    # A spec that names a bare `python` means "whatever is on PATH", which for
    # the image's own kernel is the system interpreter.
    if os.sep not in exe:
        python = "python3" if exe in ("python", "python3", sys.executable) else exe
    elif not os.access(exe, os.X_OK):
        raise KernelError(
            f"Kernel '{name}' points at {exe}, which does not exist any more "
            "(was its environment removed?). Recreate it with studio-env, or "
            f"pick another kernel in {PROJECT_KERNEL_FILE}."
        )
    else:
        python = exe

    # jupyter_client expands ${VAR} in kernelspec env values against the
    # server's environment; do the same so a spec behaves identically here.
    raw_env = spec.get("env") or {}
    env = {
        str(k): string.Template(str(v)).safe_substitute(os.environ)
        for k, v in raw_env.items()
    }
    return GeneratorRuntime(
        kernel=name,
        python=python,
        env=env,
        display_name=str(spec.get("display_name") or name),
        source=source,
    )


def resolve(project_dir: str) -> GeneratorRuntime:
    """The runtime for this project's generator. Raises KernelError.

    A kernel the project names must exist: falling back would run the
    generator somewhere the user did not ask for and report a confusing import
    error instead of the real problem. A missing *default* kernel falls back
    to the system Python, since the project asked for nothing.
    """
    explicit = project_kernel_name(project_dir)
    if explicit is not None:
        if explicit == SYSTEM_KERNEL:
            rt = _system()
            rt.source = "project"
            return rt
        found = find_kernelspec(explicit)
        if found is None:
            available = ", ".join(installed_kernels()) or "none"
            raise KernelError(
                f"This project's {PROJECT_KERNEL_FILE} asks for kernel "
                f"'{explicit}', which is not installed (installed: {available})."
            )
        return _runtime_from_spec(explicit, found[1], "project")

    default = default_kernel_name()
    if default and default != SYSTEM_KERNEL:
        found = find_kernelspec(default)
        if found is None:
            log.warning("default_kernel_missing", kernel=default)
            return _system()
        try:
            return _runtime_from_spec(default, found[1], "default")
        except KernelError as e:
            log.warning("default_kernel_unusable", kernel=default, error=str(e))
            return _system()
    return _system()


def python_kernels() -> list[dict[str, str]]:
    """Installed kernels a generator can run on: Python, with a live interpreter.

    What the Run form offers. A kernel whose environment was deleted is left
    out rather than offered and then refused.
    """
    out = []
    for name in installed_kernels():
        found = find_kernelspec(name)
        if found is None:
            continue
        try:
            rt = _runtime_from_spec(name, found[1], "project")
        except KernelError:
            continue
        out.append({"name": name, "display_name": rt.display_name})
    # Studio's own Python first, then the user's environments.
    out = [k for k in out if k["name"] != SYSTEM_KERNEL]
    out.insert(0, {"name": SYSTEM_KERNEL, "display_name": "Python 3 (Studio)"})
    return out


def default_runtime() -> GeneratorRuntime:
    """What a project with no .studio-kernel runs on."""
    default = default_kernel_name()
    if default and default != SYSTEM_KERNEL:
        found = find_kernelspec(default)
        if found is not None:
            try:
                return _runtime_from_spec(default, found[1], "default")
            except KernelError:
                pass
    return _system()


def set_project_kernel(project_dir: str, name: str | None) -> None:
    """Write the project's .studio-kernel, or remove it for ``None``.

    Removing it means "follow JupyterLab's default", which is not the same as
    writing python3: a project set to python3 stays there in a class pod.
    """
    path = Path(project_dir, PROJECT_KERNEL_FILE)
    if name is None:
        path.unlink(missing_ok=True)
        return
    path.write_text(
        "# The Jupyter kernel Studio runs this project's workflow script on\n"
        "# (set from the Run form). python3 is Studio's own Python; delete this\n"
        "# file to use JupyterLab's default kernel.\n"
        f"{name}\n"
    )


def child_env(rt: GeneratorRuntime, base: dict[str, str] | None = None) -> dict[str, str]:
    """``base`` (default: this process's environment) with the kernel's env on top."""
    env = dict(os.environ if base is None else base)
    env.update(rt.env)
    return env
