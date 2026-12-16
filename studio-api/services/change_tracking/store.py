"""Shadow git repositories: one per project, outside the project.

``~/.studio/history/<project_id>.git`` is a *bare* repository whose work tree
is passed on every command (GIT_WORK_TREE) and never written to config, so:

* a project's own ``.git`` is never read or written — ours lives elsewhere,
  and ``.git`` is in the exclude rules besides;
* deleting or moving the project folder cannot take its history with it;
* nothing in the user's git config (hooks, signing, filters, fsmonitor,
  templates) runs: every GIT_* variable is stripped, global and system config
  are disabled, and the dangerous knobs are pinned with ``-c``;
* content is stored byte-exact: ``<repo>/info/attributes`` (which outranks
  any in-tree ``.gitattributes``) turns off EOL conversion, filters, ident
  and working-tree-encoding, and the XDG/system attribute files are not read.

The project's own ``.gitignore`` files ARE honoured (deliberately — it is the
cheapest limit on bloat, and what the user already said is not source). Empty
directories are not recordable (git tracks files).

All git runs through :func:`git`, which bounds it with a timeout that kills
the child (procutil.communicate_or_kill) and cleans up a stale index.lock.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
import time
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import structlog

from services.procutil import communicate_or_kill

from . import config

_log = structlog.get_logger()

# Pinned on every invocation. gc.auto=0: an automatic gc in the middle of a
# commit can take minutes on a large history and would hit our timeout; the
# worker runs `gc --auto` itself, rarely.
_CONFIG = (
    "-c", "gc.auto=0",
    "-c", "core.hooksPath=/dev/null",
    "-c", "commit.gpgsign=false",
    "-c", "core.autocrlf=false",
    "-c", "core.fsmonitor=false",
    "-c", "core.quotepath=false",
    "-c", "core.symlinks=true",
    "-c", "safe.directory=*",
    "-c", "advice.detachedHead=false",
    # Not covered by GIT_CONFIG_GLOBAL=/dev/null: git reads
    # $XDG_CONFIG_HOME/git/{ignore,attributes} by default even with no
    # config at all, and a user's global ignore must not decide what is
    # recorded (nor their attributes how).
    "-c", "core.excludesFile=/dev/null",
    "-c", "core.attributesFile=/dev/null",
)

#: <repo>/info/attributes: highest-precedence attributes, so a project's own
#: `.gitattributes` (`* text eol=crlf`, `filter=lfs`, `ident`) cannot make the
#: shadow repo store something other than the bytes on disk — a restore must
#: give back exactly what was there.
ATTRIBUTES_LINES = (
    "# Written by Studio change tracking: store every file byte-exact.",
    "* -text -eol -filter -ident -working-tree-encoding",
)

#: update-index paths per call: bounds one git's runtime (and its timeout)
#: on a huge first commit, so a slow volume stalls one chunk, not the pass.
STAGE_CHUNK = 2000
#: Hashing throughput assumed when scaling a staging call's timeout by the
#: bytes it reads. Deliberately pessimistic (network home volumes).
_STAGE_BYTES_PER_S = 8 * 1024 * 1024

COMMITTER_NAME = "Studio Change Tracking"
COMMITTER_EMAIL = "change-tracking@studio.invalid"

_TRAILER_KEYS = {
    "Studio-Project": "project_id",
    "Studio-Actor": "actor",
    "Studio-Actor-Source": "actor_source",
    "Studio-Session": "session_id",
    "Studio-Baseline": "baseline",
    "Studio-Tool-Call": "tool_call_id",
    "Studio-Operation": "operation",
    "Studio-Restore-Source": "restore_source",
}

_CHANGE_TYPES = {"A": "create", "M": "modify", "T": "modify", "D": "delete", "R": "rename"}

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_EMAIL_RE = re.compile(r"[^A-Za-z0-9._+-]")

_empty_tree: dict[str, str] = {}


class GitError(Exception):
    def __init__(self, message: str, returncode: int | None = None, stderr: str = "") -> None:
        super().__init__(message)
        self.returncode = returncode
        self.stderr = stderr


def repo_exists(project_id: str) -> bool:
    if not config.valid_project_id(project_id):
        return False
    return os.path.isfile(os.path.join(config.repo_path(project_id), "HEAD"))


def list_repos() -> list[str]:
    """Project ids that have a shadow repo."""
    try:
        names = os.listdir(config.history_root())
    except OSError:
        return []
    out = []
    for name in sorted(names):
        if name.endswith(".git"):
            pid = name[: -len(".git")]
            if repo_exists(pid):
                out.append(pid)
    return out


def project_dir(project_id: str) -> str:
    return os.path.join(config.projects_root(), project_id)


def _env(extra: dict[str, str] | None = None) -> dict[str, str]:
    # Strip every GIT_* the server inherited (a dev shell may export GIT_DIR,
    # GIT_INDEX_FILE, GIT_CONFIG_PARAMETERS...): any of them would redirect or
    # reconfigure our commands.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL="/dev/null",
        GIT_TERMINAL_PROMPT="0",
        GIT_OPTIONAL_LOCKS="0",
        # Paths are data, never patterns: a file literally named `*.py` or
        # `:(top)x` must stage only itself.
        GIT_LITERAL_PATHSPECS="1",
        # /etc/gitattributes: same reason as core.attributesFile above.
        GIT_ATTR_NOSYSTEM="1",
    )
    if extra:
        env.update(extra)
    return env


#: True only inside the commit worker's task (it sets this once at its top;
#: child awaits inherit it). Lock files are the worker's: a history *read*
#: that times out or is cancelled (a client hanging up on /diff) must never
#: delete them, or it would pull index.lock out from under a commit the worker
#: is making at that moment and two writers would share one index.
OWNS_LOCKS: ContextVar[bool] = ContextVar("change_tracking_owns_locks", default=False)


def remove_stale_lock(project_id: str) -> None:
    """Remove <repo>/index.lock left by a killed git. Only the tracker's
    single worker writes to a shadow repo, so a lock seen when it is not
    running a command is always stale."""
    repo = config.repo_path(project_id)
    for name in ("index.lock", "index.studio-group.lock", "HEAD.lock", "refs/heads/main.lock"):
        with contextlib.suppress(OSError):
            os.unlink(os.path.join(repo, name))


async def _read_capped(
    proc: asyncio.subprocess.Process, limit: int
) -> tuple[bytes, bytes, bool]:
    """Read at most ``limit`` bytes of stdout, then stop the child.

    For output whose size the caller does not control (a baseline commit's
    patch is the whole project): communicate() would buffer all of it.
    """
    assert proc.stdout is not None and proc.stderr is not None
    err_task = asyncio.ensure_future(proc.stderr.read())
    buf = bytearray()
    truncated = False
    try:
        while True:
            chunk = await proc.stdout.read(65536)
            if not chunk:
                break
            buf += chunk
            if len(buf) > limit:
                truncated = True
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                break
        err = await err_task
        await proc.wait()
    except BaseException:
        err_task.cancel()
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await asyncio.shield(proc.wait())
        raise
    return bytes(buf[:limit]), err, truncated


async def _run(
    argv: list[str],
    *,
    env: dict[str, str],
    cwd: str,
    stdin: bytes | None,
    project_id: str | None,
    timeout: float | None = None,
    limit: int | None = None,
) -> tuple[int, bytes, bytes, bool]:
    """(returncode, stdout, stderr, truncated). ``limit`` caps stdout (see
    _read_capped); a child killed for exceeding it reports returncode 0."""
    timeout = timeout or config.git_timeout_s()
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
        env=env,
    )
    truncated = False
    try:
        if limit is not None and stdin is None:
            try:
                out, err, truncated = await asyncio.wait_for(_read_capped(proc, limit), timeout)
            except asyncio.TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await proc.wait()
                raise
        else:
            out, err = await communicate_or_kill(proc, timeout, input=stdin)
    except asyncio.TimeoutError:
        if project_id and OWNS_LOCKS.get():
            remove_stale_lock(project_id)
        raise GitError(f"git timed out after {timeout:g}s") from None
    except asyncio.CancelledError:
        # Shutdown cancelled us mid-command: don't leave the child running
        # (or its index.lock behind) for the next start to trip over.
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await asyncio.shield(proc.wait())
        if project_id and OWNS_LOCKS.get():
            remove_stale_lock(project_id)
        raise
    return (0 if truncated else proc.returncode or 0), out, err, truncated


async def _git(
    project_id: str,
    args: tuple[str, ...],
    *,
    stdin: bytes | None,
    check: bool,
    work_tree: str | None,
    env: dict[str, str] | None,
    timeout: float | None,
    limit: int | None,
) -> tuple[bytes, bool]:
    repo = config.repo_path(project_id)
    extra = {"GIT_DIR": repo}
    if work_tree:
        extra["GIT_WORK_TREE"] = work_tree
    if env:
        extra.update(env)
    argv = ["git", *_CONFIG, *args]
    cwd = work_tree if work_tree and os.path.isdir(work_tree) else repo
    rc, out, err, truncated = await _run(
        argv, env=_env(extra), cwd=cwd, stdin=stdin, project_id=project_id,
        timeout=timeout, limit=limit,
    )
    if check and rc != 0:
        msg = err.decode("utf-8", "replace").strip()
        raise GitError(f"git {args[0] if args else ''} failed: {msg[:500]}", rc, msg)
    return out, truncated


async def git(
    project_id: str,
    *args: str,
    stdin: bytes | None = None,
    check: bool = True,
    work_tree: str | None = None,
    env: dict[str, str] | None = None,
    timeout: float | None = None,
) -> bytes:
    """Run git against a project's shadow repo; returns stdout.

    ``work_tree`` None runs without a work tree (history reads must work
    after the project folder is gone). Raises GitError on non-zero exit when
    ``check``. ``timeout`` overrides config.git_timeout_s() for a call whose
    work scales with its input.
    """
    out, _ = await _git(project_id, args, stdin=stdin, check=check, work_tree=work_tree,
                        env=env, timeout=timeout, limit=None)
    return out


def _write_exclude(repo: str) -> None:
    _write_info(repo, "exclude", config.EXCLUDE_LINES)
    _write_info(repo, "attributes", ATTRIBUTES_LINES)


def _write_info(repo: str, name: str, lines: list[str] | tuple[str, ...]) -> None:
    info = os.path.join(repo, "info")
    os.makedirs(info, exist_ok=True)
    text = "\n".join(lines) + "\n"
    path = os.path.join(info, name)
    try:
        with open(path, encoding="utf-8") as fh:
            if fh.read() == text:
                return
    except OSError:
        pass
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


def ensure_history_root() -> str:
    root = config.history_root()
    os.makedirs(root, mode=0o700, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(root, 0o700)
    return root


async def ensure_repo(project_id: str) -> str:
    """Create the shadow repo if missing; refresh its exclude rules and
    attributes (rewritten only when they differ)."""
    if not config.valid_project_id(project_id):
        raise GitError(f"invalid project id {project_id!r}")
    root = ensure_history_root()
    repo = config.repo_path(project_id)
    if not os.path.isfile(os.path.join(repo, "HEAD")):
        # Bare, and no GIT_WORK_TREE at init: nothing records core.worktree,
        # so the repo never points at (or gets used as) the project's git.
        # --template= : no sample hooks, no description file.
        argv = ["git", *_CONFIG, "init", "--bare", "-q", "--template=", "-b", "main", repo]
        rc, _out, err, _ = await _run(argv, env=_env(), cwd=root, stdin=None, project_id=None)
        if rc != 0:
            raise GitError(f"git init failed: {err.decode('utf-8', 'replace')[:500]}", rc)
        _log.info("change_tracking_repo_created", project_id=project_id)
    _write_exclude(repo)
    return repo


async def head(project_id: str) -> str | None:
    if not repo_exists(project_id):
        return None
    out = await git(project_id, "rev-parse", "--verify", "--quiet", "HEAD", check=False)
    sha = out.decode().strip()
    return sha or None


async def resolve_rev(project_id: str, rev: str) -> str | None:
    if not repo_exists(project_id):
        return None
    out = await git(
        project_id, "rev-parse", "--verify", "--quiet", "--end-of-options",
        f"{rev}^{{commit}}", check=False,
    )
    sha = out.decode().strip()
    return sha or None


async def empty_tree(project_id: str) -> str:
    sha = _empty_tree.get(project_id)
    if not sha:
        sha = (await git(project_id, "mktree", stdin=b"")).decode().strip()
        _empty_tree[project_id] = sha
    return sha


# --- Reading history ---------------------------------------------------------


@dataclass
class Change:
    status: str            # git raw status letter: A M D R T
    path: str
    old_path: str | None
    dst_mode: str
    dst_sha: str

    @property
    def change_type(self) -> str:
        return _CHANGE_TYPES.get(self.status, "modify")

    @property
    def paths(self) -> list[str]:
        return [self.old_path, self.path] if self.old_path else [self.path]


def _parse_raw(tokens: list[bytes], i: int) -> tuple[list[Change], int]:
    """Parse `--raw -z` records starting at tokens[i]; stops at the first
    token that is not a raw record (a log header). Paths are consumed by
    count, never sniffed, so a file name cannot impersonate a header."""
    changes: list[Change] = []
    while i < len(tokens):
        tok = tokens[i].lstrip(b"\n")
        if not tok.startswith(b":"):
            break
        meta = tok[1:].decode("ascii", "replace").split(" ")
        if len(meta) < 5:
            break
        _src_mode, dst_mode, _src_sha, dst_sha, status = meta[:5]
        letter = status[:1]
        if letter in ("R", "C"):
            if i + 2 >= len(tokens):
                break
            old = tokens[i + 1].decode("utf-8", "surrogateescape")
            new = tokens[i + 2].decode("utf-8", "surrogateescape")
            if letter == "C":
                changes.append(Change("A", new, None, dst_mode, dst_sha))
            else:
                changes.append(Change("R", new, old, dst_mode, dst_sha))
            i += 3
        else:
            if i + 1 >= len(tokens):
                break
            path = tokens[i + 1].decode("utf-8", "surrogateescape")
            changes.append(Change(letter, path, None, dst_mode, dst_sha))
            i += 2
    return changes, i


def parse_raw(out: bytes) -> list[Change]:
    tokens = out.split(b"\0")
    changes, _ = _parse_raw(tokens, 0)
    return changes


_LOG_FORMAT = "--format=%x1e%H%x1f%aI%x1f%s%x1f%(trailers:only,unfold)%x1f"


def _iso_utc(git_date: str) -> str:
    try:
        dt = datetime.fromisoformat(git_date.replace("Z", "+00:00"))
    except ValueError:
        return git_date
    return dt.astimezone(timezone.utc).isoformat()


def _parse_log(out: bytes) -> list[dict[str, Any]]:
    tokens = out.split(b"\0")
    commits: list[dict[str, Any]] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i].lstrip(b"\n")
        i += 1
        if not tok.startswith(b"\x1e"):
            continue
        fields = tok[1:].decode("utf-8", "replace").split("\x1f")
        if len(fields) < 4:
            continue
        sha, date, subject, trailers = fields[:4]
        info: dict[str, Any] = {
            "sha": sha,
            "ts": _iso_utc(date),
            "subject": subject,
            "project_id": None,
            "actor": "unknown",
            "actor_source": "none",
            "session_id": None,
            "baseline": False,
            "tool_call_id": None,
            "operation": None,
            "restore_source": None,
        }
        for line in trailers.splitlines():
            key, sep, value = line.partition(":")
            field = _TRAILER_KEYS.get(key.strip())
            if not sep or not field:
                continue
            value = value.strip()
            if field == "baseline":
                info["baseline"] = value == "1"
            elif field in ("session_id", "tool_call_id", "operation", "restore_source"):
                info[field] = None if value in ("", "-") else value
            else:
                info[field] = value
        changes, i = _parse_raw(tokens, i)
        info["files"] = [
            {"change_type": c.change_type, "path": c.path, "old_path": c.old_path}
            for c in changes
        ]
        info["_changes"] = changes
        commits.append(info)
    return commits


async def log(project_id: str, *, path: str | None = None, limit: int = 50) -> list[dict]:
    """Newest-first commits: {sha, ts, subject, actor, actor_source,
    session_id, baseline, files: [{change_type, path, old_path}]}."""
    if not await head(project_id):
        return []
    args = ["log", "-z", "--raw", "-M", "--no-abbrev", _LOG_FORMAT,
            f"--max-count={max(1, int(limit))}", "HEAD"]
    if path:
        args += ["--", path]
    commits = _parse_log(await git(project_id, *args))
    for c in commits:
        c.pop("_changes", None)
    return commits


async def commit_info(project_id: str, sha: str) -> dict | None:
    """One commit in ``log``'s shape, or None. ``sha`` must already be
    resolved (``resolve_rev``): it goes into argv as a revision."""
    commits = _parse_log(await git(
        project_id, "log", "-z", "--raw", "-M", "--no-abbrev", _LOG_FORMAT,
        "--max-count=1", sha,
    ))
    if not commits:
        return None
    commits[0].pop("_changes", None)
    return commits[0]


async def changed_since(project_id: str, sha: str) -> list[tuple[str, str]]:
    """``(status, path)`` for every path that differs between ``sha`` and HEAD,
    renames split into a delete and an add. Status is git's, read from sha's
    side: ``A`` exists now but not at sha, ``D`` existed at sha but not now,
    ``M``/``T`` differ. Empty when sha is HEAD or there is no HEAD."""
    current = await head(project_id)
    if not current or current == sha:
        return []
    out = await git(project_id, "diff", "--name-status", "-z", "--no-renames",
                    sha, current)
    tokens = [t.decode("utf-8", "surrogateescape") for t in out.split(b"\0")]
    pairs: list[tuple[str, str]] = []
    for i in range(0, len(tokens) - 1, 2):
        status, path = tokens[i].strip(), tokens[i + 1]
        if status and path:
            pairs.append((status[0], path))
    return pairs


async def blob_sizes(project_id: str, shas: list[str]) -> dict[str, int]:
    wanted = sorted({s for s in shas if s and set(s) != {"0"}})
    if not wanted:
        return {}
    out = await git(
        project_id, "cat-file", "--batch-check=%(objectname) %(objectsize)",
        stdin=("\n".join(wanted) + "\n").encode(),
    )
    sizes: dict[str, int] = {}
    for line in out.decode().splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].isdigit():
            sizes[parts[0]] = int(parts[1])
    return sizes


def change_rows(
    project_id: str,
    commit_sha: str,
    ts: str,
    changes: list[Change],
    actor: str,
    actor_source: str,
    session_id: str | None,
    sizes: dict[str, int],
    *,
    tool_call_id: str | None = None,
    operation: str | None = None,
    restore_source: str | None = None,
) -> list[dict[str, Any]]:
    """file_changes rows for one commit. The last three keys are not columns
    of the SQLite index (add_file_changes takes only its own columns); the
    change log sends them."""
    return [
        {
            "project_id": project_id,
            "commit_sha": commit_sha,
            "ts": ts,
            "change_type": c.change_type,
            "path": c.path,
            "old_path": c.old_path,
            "actor": actor,
            "actor_source": actor_source,
            "session_id": session_id,
            "bytes": None if c.status == "D" else sizes.get(c.dst_sha),
            "tool_call_id": tool_call_id,
            "operation": operation,
            "restore_source": restore_source,
        }
        for c in changes
    ]


async def commit_rows(project_id: str) -> list[dict]:
    """Every change row, reconstructed from the commits and their trailers —
    the DB index is a cache of this. Baseline commits are skipped."""
    if not await head(project_id):
        return []
    out = await git(project_id, "log", "--reverse", "-z", "--raw", "-M", "--no-abbrev",
                    _LOG_FORMAT, "HEAD")
    commits = _parse_log(out)
    sizes = await blob_sizes(
        project_id, [c.dst_sha for info in commits for c in info["_changes"]]
    )
    rows: list[dict] = []
    for info in commits:
        if info["baseline"]:
            continue
        rows.extend(change_rows(
            project_id, info["sha"], info["ts"], info["_changes"],
            info["actor"], info["actor_source"], info["session_id"], sizes,
            tool_call_id=info["tool_call_id"], operation=info["operation"],
            restore_source=info["restore_source"],
        ))
    return rows


async def commits_after(project_id: str, since: str | None) -> list[dict]:
    """Oldest-first commits after ``since`` (all of them when None), in
    ``log``'s shape plus ``rows`` (their change rows, as commit_rows builds
    them). Baseline commits are included, flagged ``baseline``; the caller
    decides. Raises GitError if ``since`` is not an ancestor of HEAD."""
    if not await head(project_id):
        return []
    rng = f"{since}..HEAD" if since else "HEAD"
    out = await git(project_id, "log", "--reverse", "-z", "--raw", "-M", "--no-abbrev",
                    _LOG_FORMAT, rng)
    commits = _parse_log(out)
    sizes = await blob_sizes(
        project_id, [c.dst_sha for info in commits for c in info["_changes"]]
    )
    for info in commits:
        info["rows"] = change_rows(
            project_id, info["sha"], info["ts"], info["_changes"],
            info["actor"], info["actor_source"], info["session_id"], sizes,
            tool_call_id=info["tool_call_id"], operation=info["operation"],
            restore_source=info["restore_source"],
        )
    return commits


async def is_ancestor(project_id: str, sha: str, of: str = "HEAD") -> bool:
    """True if ``sha`` is a commit reachable from ``of``."""
    if not sha or not all(ch in "0123456789abcdef" for ch in sha):
        return False
    try:
        # Exit 1 = not an ancestor; 128 = not a commit here (a purged and
        # recreated repo). Both mean "resend from the start".
        await git(project_id, "merge-base", "--is-ancestor", sha, of)
    except GitError:
        return False
    return True


async def count_commits(project_id: str, *, include_baseline: bool = False) -> int:
    if not await head(project_id):
        return 0
    total = int((await git(project_id, "rev-list", "--count", "HEAD")).decode().strip() or 0)
    if include_baseline:
        return total
    base = int((await git(
        project_id, "rev-list", "--count", "--grep=^Studio-Baseline: 1$", "HEAD",
    )).decode().strip() or 0)
    return total - base


async def show_file(project_id: str, rev: str, rel_path: str) -> bytes | None:
    """File content at ``rev``; None if the path is not a file there."""
    if not repo_exists(project_id):
        return None
    out = await git(project_id, "ls-tree", "-z", "--full-tree", rev, "--", rel_path, check=False)
    for entry in out.split(b"\0"):
        meta, _, name = entry.partition(b"\t")
        parts = meta.split()
        if len(parts) != 3 or name.decode("utf-8", "surrogateescape") != rel_path:
            continue
        if parts[1] != b"blob":
            return None
        return await git(project_id, "cat-file", "blob", parts[2].decode())
    return None


async def diff_limited(
    project_id: str,
    rev: str,
    rel_path: str | None = None,
    base: str | None = None,
    *,
    max_bytes: int | None = None,
) -> tuple[str, bool]:
    """(patch text, truncated). ``base`` None → the changes introduced by
    ``rev``. At most ``max_bytes`` (default config.max_diff_bytes()) of
    patch are read: git is stopped beyond that, so a baseline commit's
    whole-project patch costs neither the memory nor the time."""
    common = ["--no-color", "--no-ext-diff", "--no-textconv", "-M"]
    if base is None:
        args = ["diff-tree", "-p", "--root", "--no-commit-id", *common, rev]
    else:
        args = ["diff", *common, base, rev]
    if rel_path:
        args += ["--", rel_path]
    limit = config.max_diff_bytes() if max_bytes is None else max_bytes
    out, truncated = await _git(project_id, tuple(args), stdin=None, check=True,
                                work_tree=None, env=None, timeout=None, limit=limit)
    # A cut through a multi-byte character becomes one U+FFFD, not an error.
    return out.decode("utf-8", "replace"), truncated


async def file_diff(
    project_id: str,
    sha: str,
    path: str,
    old_path: str | None = None,
    *,
    max_bytes: int,
) -> tuple[str, bool]:
    """(patch, truncated): one file's change in commit ``sha`` against its
    parent. A rename needs both names in the pathspec, or git sees an add."""
    common = ["--no-color", "--no-ext-diff", "--no-textconv", "-M"]
    args = ["diff-tree", "-p", "--root", "--no-commit-id", *common, sha, "--"]
    args += [old_path, path] if old_path else [path]
    out, truncated = await _git(project_id, tuple(args), stdin=None, check=True,
                                work_tree=None, env=None, timeout=None, limit=max_bytes)
    return out.decode("utf-8", "replace"), truncated


async def diff(
    project_id: str, rev: str, rel_path: str | None = None, base: str | None = None
) -> str:
    """Patch text (capped like diff_limited, without saying so)."""
    return (await diff_limited(project_id, rev, rel_path, base))[0]


# --- Staging -------------------------------------------------------------------


async def reset_index(project_id: str, work_tree: str | None) -> None:
    """Make the index match HEAD again (after a failed cycle left it
    half-staged, and once per project per start). Unborn HEAD → empty index.

    ``read-tree -m`` (a one-tree merge), not plain ``read-tree``: the plain
    form zeroes every entry's cached stat data, and with no stat data
    ``ls-files -m`` must re-hash every tracked file on every pass — nothing
    else ever rewrites the entries of files that did not change, so a big
    project paid that forever, and past the git timeout never committed
    again. The refresh then (re)records stat data for entries that have
    none yet (an index written by an older version, or replaced after an
    error): one hashing pass, persisted, instead of one per commit.
    """
    if not await head(project_id):
        with contextlib.suppress(OSError):
            os.unlink(os.path.join(config.repo_path(project_id), "index"))
        return
    try:
        await git(project_id, "read-tree", "-m", "HEAD", work_tree=work_tree)
    except GitError:
        # An unreadable or conflicted index refuses a merge: start over from
        # HEAD with no stat data (the refresh below rebuilds it).
        with contextlib.suppress(OSError):
            os.unlink(os.path.join(config.repo_path(project_id), "index"))
        await git(project_id, "read-tree", "HEAD", work_tree=work_tree)
    if work_tree and os.path.isdir(work_tree):
        try:
            # -q: "needs update" (a modified file) is not an error here;
            # --ignore-missing: neither is a deleted one. A generous timeout:
            # this is the one call that may hash the whole project, and
            # giving up just means the next pass's ls-files does it instead.
            await git(project_id, "update-index", "-q", "--ignore-missing", "--refresh",
                      work_tree=work_tree, check=False,
                      timeout=config.git_timeout_s() * 10)
        except GitError as e:
            _log.info("change_tracking_index_refresh_failed", project_id=project_id,
                      error=str(e))


async def list_candidates(
    project_id: str, work_tree: str, skip_dirs: set[str] | frozenset[str] = frozenset()
) -> list[str]:
    """Paths that differ between the work tree and the index: untracked
    (honouring the excludes), modified, deleted. Untracked nested
    repositories come back as ``dir/`` and are dropped by the caller —
    staging them would record a gitlink.

    ``skip_dirs``: project-relative directories (environment prefixes) git
    must not descend into for untracked files. Tracked paths under them can
    still come back as modified/deleted; the caller filters those.
    """
    excludes = [f"--exclude={config.exclude_pattern(d)}" for d in sorted(skip_dirs)]
    out = await git(
        project_id, "ls-files", "-z", "-o", "-m", "-d", "--exclude-standard", *excludes,
        work_tree=work_tree,
    )
    seen: dict[str, None] = {}
    for entry in out.split(b"\0"):
        if entry:
            seen[entry.decode("utf-8", "surrogateescape")] = None
    return list(seen)


async def stage(
    project_id: str,
    work_tree: str,
    paths: list[str],
    sizes: dict[str, int] | None = None,
) -> None:
    """Stage exactly these paths (adds, modifications, removals).

    update-index rather than `git add -A --pathspec-from-file`: add aborts
    the whole batch when one path vanished between listing and staging
    (Jupyter's atomic save, editor temp files), update-index --remove just
    drops it. It also never recurses into a directory, so it cannot pick up
    a nested repo or an ignored subtree. Never -f.

    In chunks of STAGE_CHUNK paths, each with a timeout scaled by the bytes
    it hashes (``sizes``: rel → bytes, when the caller knows them): one
    fixed timeout for a 1 GiB first commit is a commit that never happens.
    A failed chunk raises; earlier chunks stay staged (the caller resets).
    """
    if not paths:
        return
    base = config.git_timeout_s()
    for i in range(0, len(paths), STAGE_CHUNK):
        chunk = paths[i:i + STAGE_CHUNK]
        data = b"".join(p.encode("utf-8", "surrogateescape") + b"\0" for p in chunk)
        nbytes = sum(sizes.get(p, 0) for p in chunk) if sizes else 0
        await git(
            project_id, "update-index", "--add", "--remove", "-z", "--stdin",
            stdin=data, work_tree=work_tree,
            timeout=base + nbytes / _STAGE_BYTES_PER_S,
        )


async def staged_changes(project_id: str, work_tree: str | None) -> list[Change]:
    """Index vs HEAD (or the empty tree), with rename detection."""
    base = await head(project_id) or await empty_tree(project_id)
    out = await git(
        project_id, "diff-index", "--cached", "-z", "-M", "--raw", "--no-abbrev",
        base, work_tree=work_tree,
    )
    return parse_raw(out)


async def tree_for(
    project_id: str, changes: list[Change], *, whole_index: bool, work_tree: str | None
) -> str:
    """Tree object for HEAD + ``changes``.

    ``whole_index``: every staged change goes in → write the index as is.
    Otherwise build it in a scratch index from HEAD plus exactly these
    entries (modes and blob ids taken from the staged diff, so a file that
    changed again since staging cannot leak into this commit).
    """
    if whole_index:
        return (await git(project_id, "write-tree", work_tree=work_tree)).decode().strip()
    repo = config.repo_path(project_id)
    scratch = os.path.join(repo, "index.studio-group")
    env = {"GIT_INDEX_FILE": scratch}
    try:
        parent = await head(project_id)
        if parent:
            await git(project_id, "read-tree", parent, env=env)
        else:
            await git(project_id, "read-tree", "--empty", env=env)
        zero = "0" * 40
        records = []
        for c in changes:
            if c.old_path:
                records.append(f"0 {zero}\t{c.old_path}")
            if c.status == "D":
                records.append(f"0 {zero}\t{c.path}")
            else:
                records.append(f"{c.dst_mode} {c.dst_sha}\t{c.path}")
        data = b"".join(r.encode("utf-8", "surrogateescape") + b"\0" for r in records)
        await git(project_id, "update-index", "-z", "--index-info", stdin=data, env=env)
        return (await git(project_id, "write-tree", env=env)).decode().strip()
    finally:
        with contextlib.suppress(OSError):
            os.unlink(scratch)


# --- Writing -------------------------------------------------------------------


def _clean(text: str) -> str:
    return _CTRL_RE.sub("?", text)


def commit_message(
    project_id: str,
    changes: list[Change],
    actor: str,
    actor_source: str,
    session_id: str | None,
    *,
    baseline: bool = False,
    tool_call_id: str | None = None,
    operation: str | None = None,
    restore_source: str | None = None,
) -> str:
    if baseline:
        subject = f"baseline ({len(changes)} files)"
    elif changes:
        first = changes[0]
        subject = f"{first.change_type} {_clean(first.path)}"
        if len(changes) > 1:
            subject += f" (+{len(changes) - 1} more)"
    else:
        subject = "update"
    lines = [
        subject,
        "",
        f"Studio-Project: {_clean(project_id)}",
        f"Studio-Actor: {_clean(actor)}",
        f"Studio-Actor-Source: {_clean(actor_source)}",
        f"Studio-Session: {_clean(session_id) if session_id else '-'}",
    ]
    if baseline:
        lines.append("Studio-Baseline: 1")
    # Only when set, so commits without them read exactly as before.
    if tool_call_id:
        lines.append(f"Studio-Tool-Call: {_clean(tool_call_id)}")
    if operation:
        lines.append(f"Studio-Operation: {_clean(operation)}")
    if restore_source:
        lines.append(f"Studio-Restore-Source: {_clean(restore_source)}")
    return "\n".join(lines) + "\n"


async def write_commit(
    project_id: str,
    tree: str,
    parent: str | None,
    message: str,
    actor: str,
    ts: float,
) -> str:
    """commit-tree + compare-and-swap update of HEAD. Plumbing on purpose:
    `git commit` would consult hooks, templates and commit.* config."""
    date = f"{int(ts)} +0000"
    email = (_EMAIL_RE.sub("-", actor) or "unknown") + "@studio.invalid"
    env = {
        "GIT_AUTHOR_NAME": _clean(actor) or "unknown",
        "GIT_AUTHOR_EMAIL": email,
        "GIT_AUTHOR_DATE": date,
        "GIT_COMMITTER_NAME": COMMITTER_NAME,
        "GIT_COMMITTER_EMAIL": COMMITTER_EMAIL,
        "GIT_COMMITTER_DATE": date,
    }
    args = ["commit-tree", tree, "-F", "-"]
    if parent:
        args[2:2] = ["-p", parent]
    sha = (await git(project_id, *args, stdin=message.encode(), env=env)).decode().strip()
    # "" as the old value = the ref must not exist yet (first commit).
    await git(project_id, "update-ref", "HEAD", sha, parent or "")
    return sha


async def move_repo(old_id: str, new_id: str) -> bool:
    """Rename a project's shadow repo. An existing repo at the new id (a
    project of that name was deleted earlier) is archived, never merged or
    overwritten. Returns False if there was nothing to move."""
    if not (config.valid_project_id(old_id) and config.valid_project_id(new_id)):
        return False
    old = config.repo_path(old_id)
    new = config.repo_path(new_id)
    if not os.path.isdir(old):
        return False
    _empty_tree.pop(old_id, None)
    _empty_tree.pop(new_id, None)
    if os.path.lexists(new):
        archived = f"{new}.archived-{int(time.time())}"
        os.rename(new, archived)
        _log.info("change_tracking_repo_archived", project_id=new_id, path=archived)
    os.rename(old, new)
    return True


async def delete_repo(project_id: str) -> bool:
    if not config.valid_project_id(project_id):
        return False
    repo = config.repo_path(project_id)
    if not os.path.isdir(repo):
        return False
    _empty_tree.pop(project_id, None)
    await asyncio.to_thread(shutil.rmtree, repo, True)
    return True


async def gc(project_id: str) -> None:
    # Override our own gc.auto=0 (a later -c wins).
    await git(project_id, "-c", "gc.auto=6700", "gc", "--auto", "-q", check=False)
