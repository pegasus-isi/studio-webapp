"""Settings, paths and the ignore rules for automatic change tracking.

Everything here is read on every call rather than frozen at import: tests (and
the OOD launcher) point HOME / STUDIO_WORKSPACE_DIR somewhere else *after*
the app modules are imported, and a tracker that had captured the old values
would watch one tree and write history for another.
"""

from __future__ import annotations

import fnmatch
import hashlib
import hmac
import os
import re
import secrets

import workspace

ENV_FLAG = "STUDIO_CHANGE_TRACKING"

#: Where a change's actor label came from: an explicit claim made by the code
#: path that did the write, a hook claim (Jupyter save hook, after the fact),
#: an inference (bot search window, live terminal), or nothing at all.
ACTOR_SOURCES = ("explicit", "hook", "inferred", "none")

#: Same rule as project_rename.validate_name: a project id is a folder name a
#: user could have typed. Anything else under workflows/ is not a project.
PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")


def enabled() -> bool:
    return os.environ.get(ENV_FLAG, "1") != "0"


def _env_float(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if value > 0 else default


def research_timing() -> bool:
    """Research mode on and the event writer running
    (services.research.events.active()).

    Switches the tracker to per-save code states: a short quiet window, a
    content snapshot at seal, no folding of queued batches, attribution
    after a grace period, and the extra research ignore globs. With
    research mode off the tracker keeps v1's behaviour exactly. Any
    error → False (v1).
    """
    try:
        from services.research import events

        return bool(events.active())
    except Exception:  # noqa: BLE001
        return False


def quiet_s() -> float:
    """Seal a project's batch after this long without a new event.

    An explicit STUDIO_CHANGE_TRACKING_QUIET_S always wins; otherwise 1.5 s,
    or the research quiet window (0.25 s) under research timing.
    """
    explicit = _env_float("STUDIO_CHANGE_TRACKING_QUIET_S", 0.0)
    if explicit > 0:
        return explicit
    if research_timing():
        try:
            from services.research import config as research_config

            return research_config.quiet_s()
        except Exception:  # noqa: BLE001
            pass
    return 1.5


def max_wait_s() -> float:
    """Seal a batch at the latest this long after its first event, so a
    process that writes continuously still gets checkpoints."""
    return _env_float("STUDIO_CHANGE_TRACKING_MAX_WAIT_S", 10.0)


def max_file_bytes() -> int:
    """Files bigger than this are not recorded (datasets, model weights): one
    copy per edit in the shadow repo would fill the home volume."""
    return int(_env_float("STUDIO_CHANGE_TRACKING_MAX_BYTES", 10 * 1024 * 1024))


def git_timeout_s() -> float:
    return _env_float("STUDIO_CHANGE_TRACKING_GIT_TIMEOUT_S", 30.0)


def max_project_bytes() -> int:
    """Most file bytes one commit pass hashes into a project's shadow repo.

    Files beyond it are left for the next pass (the worker queues one), so a
    project that suddenly holds many gigabytes of small-enough files makes
    progress in bounded steps instead of one `update-index` that never
    finishes inside the git timeout — and fails the whole commit, every pass.
    """
    return int(_env_float("STUDIO_CHANGE_TRACKING_MAX_PROJECT_BYTES", 1024 ** 3))


def max_diff_bytes() -> int:
    """Cap on the patch text GET /api/history/<id>/diff returns (a baseline
    commit's diff is every file in the project)."""
    return int(_env_float("STUDIO_CHANGE_TRACKING_MAX_DIFF_BYTES", 2 * 1024 * 1024))


def poll_s() -> float:
    """Reconcile interval when the watcher is unavailable (polling mode)."""
    return _env_float("STUDIO_CHANGE_TRACKING_POLL_S", 30.0)


def projects_root() -> str:
    return os.path.realpath(workspace.workflows_dir())


def history_root() -> str:
    """``$HOME/.studio/history`` — next to studio.db, outside the workspace
    tree users are told to work in (and outside the watched projects root, so
    our own commits never generate events)."""
    home = os.environ.get("HOME") or "/tmp"
    return os.path.join(home, ".studio", "history")


def repo_path(project_id: str) -> str:
    return os.path.join(history_root(), f"{project_id}.git")


def valid_project_id(pid: str) -> bool:
    return bool(pid) and pid not in (".", "..") and bool(PROJECT_ID_RE.fullmatch(pid))


def _resolve(path: str) -> str:
    """realpath of the parent + the leaf name as given.

    Resolving the parent maps /var → /private/var, $HOME symlinks, etc. Not
    resolving the leaf matters: a symlink *inside* a project pointing outside
    it is still a project file, and a deleted path has nothing to resolve.
    """
    path = os.path.normpath(os.path.abspath(path))
    parent, leaf = os.path.split(path)
    if not leaf:
        return path
    return os.path.join(os.path.realpath(parent), leaf)


def split_project_path(
    abs_path: str, root: str | None = None, *, resolve: bool = True
) -> tuple[str, str] | None:
    """``(project_id, rel_posix)`` for a path under the projects root.

    ``rel_posix`` is "" for the project directory itself. None for the root
    itself, anything outside it, or a top-level name that is not a valid
    project id. ``resolve=False`` skips the realpath syscalls for paths that
    are already canonical (watcher events under the realpath'd root).
    """
    try:
        root = root or projects_root()
        path = _resolve(abs_path) if resolve else os.path.normpath(abs_path)
    except (OSError, ValueError):
        return None
    if not path.startswith(root + os.sep):
        return None
    rel = path[len(root) + 1:]
    parts = rel.split(os.sep)
    pid = parts[0]
    if not valid_project_id(pid):
        return None
    return pid, "/".join(parts[1:])


# --- Ignore rules -----------------------------------------------------------
#
# Two consumers: is_ignored() (watcher thread + the staging filter) and
# EXCLUDE_LINES (the shadow repo's info/exclude, so `git ls-files -o` does not
# even walk these). They must agree; both are generated from these tables.

#: Directory names skipped at any depth: VCS metadata (a project's own .git is
#: never read or written), caches, environments.
_ANY_DIRS = (
    ".git", ".hg", ".svn", "__pycache__", ".ipynb_checkpoints", ".pytest_cache",
    ".mypy_cache", "node_modules", ".venv", "venv", ".condor",
    "wf-scratch", "wf-output",
    # credential stores people copy (or symlink) into a project to make a job
    # work: SSH keys, cloud CLIs' config/token dirs, HTCondor IDTOKENs.
    ".ssh", ".aws", ".kube", ".docker", ".gnupg", ".azure", "gcloud", "tokens.d",
)

#: Names skipped only directly under the project: Pegasus submit dirs, run_flow
#: scratch, plan output. Run artifacts, not authored files — and large.
_TOP_DIRS = ("submit", ".studio", "output")

#: Basename globs skipped at any depth (and matched against every component).
_GLOBS = (
    # Pegasus run-dir markers / databases
    "*.stampede.db", "*.replicas.db", "braindump.yml",
    # Studio's own temp files
    "*.studio-rename", ".studio-build-*.def", ".studio-restore-*",
    # container images
    "*.sif",
    # secrets / credentials: never copy these into a second place on disk
    ".env", ".env.*", "*.env", ".envrc", "*.pem", "*.key",
    "id_rsa*", "id_ed25519*", "id_ecdsa*", "id_dsa*", ".netrc", ".pgpass",
    "*.p12", "*.pfx", "*.jks", "*.keystore", "*.kdbx", "*.ovpn",
    # `credentials.*` covers Pegasus' credentials.conf
    "credentials", "credentials.*", "credentials*.json",
    "service-account*.json", "application_default_credentials.json",
    "kubeconfig*", ".git-credentials", ".npmrc", ".pypirc", ".my.cnf",
    ".htpasswd", "x509up_u*", "secrets.*", "*.token", ".pegasusrc",
    # Terraform: variables and state routinely hold cloud secrets in clear
    "*.tfvars", "*.tfstate", "*.tfstate.*",
    # editor / Jupyter temp files
    ".~*", "*.swp", "*~", ".DS_Store", ".#*", "4913",
)

#: Extra secret-file globs applied only under research timing (so research
#: off stays byte-identical to v1). Not in EXCLUDE_LINES for the same
#: reason: is_ignored() alone keeps them out of the staging pass.
RESEARCH_GLOBS: tuple[str, ...] = (
    "*.gpg", "*.asc", "*.ppk", "*.keytab", "client_secret*.json", "token.json",
    "*secret*.json", "*secret*.yml", "*secret*.yaml", ".boto", "auth.json", "*.age",
    "*.sops.*", ".vault-token",
)

_ANY_DIRS_SET = frozenset(_ANY_DIRS)
_TOP_DIRS_SET = frozenset(_TOP_DIRS)
# One compiled regex instead of a fnmatch loop: is_ignored runs in the watcher
# thread for every event.
_GLOB_RE = re.compile("|".join(f"(?:{fnmatch.translate(g)})" for g in _GLOBS))
_RESEARCH_GLOB_RE = re.compile(
    "|".join(f"(?:{fnmatch.translate(g)})" for g in RESEARCH_GLOBS)
)


def is_ignored(rel_posix: str) -> bool:
    """True if a project-relative path is never recorded."""
    if not rel_posix:
        return False
    parts = rel_posix.split("/")
    if parts[0] in _TOP_DIRS_SET:
        return True
    for part in parts:
        if part in _ANY_DIRS_SET or _GLOB_RE.match(part):
            return True
    if any(_RESEARCH_GLOB_RE.match(part) for part in parts) and research_timing():
        return True
    return False


EXCLUDE_LINES: list[str] = (
    ["# Written by Studio change tracking; regenerated on start. Do not edit."]
    + list(_ANY_DIRS)
    + [f"/{d}" for d in _TOP_DIRS]
    + list(_GLOBS)
)


# --- Claim token ------------------------------------------------------------


def claim_token() -> str:
    """Shared secret for POST /api/history/claim (the Jupyter save hook).

    Derived from STUDIO_INTERNAL_SECRET when one is set (both processes have
    it); otherwise a random token in a 0600 file next to the history repos,
    which the Jupyter hook (same user) reads. Known limitation: anything
    running as the user — including an AI `run_command` — can read it too.
    """
    secret = os.environ.get("STUDIO_INTERNAL_SECRET", "")
    if secret:
        return hmac.new(secret.encode(), b"studio-change-claim", hashlib.sha256).hexdigest()
    root = history_root()
    path = os.path.join(root, ".claim-token")
    try:
        with open(path, encoding="utf-8") as fh:
            token = fh.read().strip()
        if token:
            return token
    except OSError:
        pass
    os.makedirs(root, mode=0o700, exist_ok=True)
    token = secrets.token_urlsafe(32)
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(token)
    try:
        # link() fails if another process won the race: use theirs, so the
        # hook and the API never disagree.
        os.link(tmp, path)
    except FileExistsError:
        with open(path, encoding="utf-8") as fh:
            token = fh.read().strip() or token
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    return token
