"""Line provenance: which commit (and so which actor) wrote each line of a file.

``git blame --porcelain`` over a project's shadow repo, with each origin
commit's Studio trailers read back. Used by the CLI
(``python -m services.research provenance``), the history endpoint
``GET /api/history/{pid}/provenance`` and the export's ``X-Provenance/``.

Everything that reaches git's argv is validated HERE, not only in the router,
because the CLI calls this directly:

* the project id must be a valid folder name (``config.valid_project_id``);
* ``rev`` must be bare lowercase hex, and ``store.resolve_rev`` must confirm it
  names a commit in this repo. ``HEAD~1``, ``--output=x`` and ``-p`` are valid
  git arguments, and an option in a revision slot is how a read turns into a
  write. The resolved sha goes after ``--end-of-options``;
* ``path`` is checked textually (relative, normalized, no ``..``, no NUL, not
  ignored by the tracker) and goes after ``--`` (for blame: in the slot blame
  itself treats as the path, see line_provenance); ``store._env`` sets
  ``GIT_LITERAL_PATHSPECS=1``, so a file literally named ``*.py`` blames only
  itself.

Only regular files are blamed: a symlink's "content" is its target path, and a
gitlink has none.
"""

from __future__ import annotations

import asyncio
import importlib
import posixpath
import re
from dataclasses import asdict, dataclass
from typing import Any, Callable, Iterable

import structlog

from services.change_tracking import config as ct_config
from services.change_tracking import store

log = structlog.get_logger()

#: Same grammar as routers/history.py's _REV_RE: object names only.
REV_RE = re.compile(r"^[0-9a-f]{7,40}$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
MAX_PATH_LEN = 4096

#: Studio trailers read back per origin commit. Studio-Observed-Ms only exists
#: on commits made in research mode.
_TRAILERS = {
    "Studio-Actor": "actor",
    "Studio-Actor-Source": "actor_source",
    "Studio-Session": "session_id",
    "Studio-Observed-Ms": "observed_ms",
}

_FILE_EVENT_TYPES = ("File.Create", "File.Edit", "File.Rename")


class ProvenanceError(ValueError):
    """A request that is invalid on its face (bad id, rev or path)."""


class ProvenanceNotFound(LookupError):
    """No repo, unknown rev, or the path is not a regular file at that rev."""


@dataclass(frozen=True)
class LineOrigin:
    line_no: int
    text: str | None
    commit: str
    actor: str
    actor_source: str
    session_id: str | None
    observed_ms: int | None
    event_id: str | None
    #: Path of the file in the origin commit (differs after a rename).
    origin_path: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


# --- validation ----------------------------------------------------------------


def clean_rel_path(path: str) -> str:
    """Textual checks on a project-relative path; raises ProvenanceError.

    The same rules as routers/history.py's ``_clean_rel_path``, re-implemented
    so the CLI path (which has no router in front of it) gets them too.
    """
    if not isinstance(path, str) or not path or len(path) > MAX_PATH_LEN:
        raise ProvenanceError("invalid path")
    if "\x00" in path:
        raise ProvenanceError("invalid path")
    if path.startswith(("/", "\\")):
        raise ProvenanceError("path must be project-relative")
    if any(part in ("..", "") for part in re.split(r"[\\/]", path)):
        raise ProvenanceError("invalid path")
    if posixpath.normpath(path) != path or path == ".":
        raise ProvenanceError("path must be normalized")
    if ct_config.is_ignored(path):
        raise ProvenanceError("path is not tracked")
    return path


def check_rev(rev: str) -> str:
    if not isinstance(rev, str) or not REV_RE.match(rev):
        raise ProvenanceError("invalid rev")
    return rev


def check_project_id(project_id: str) -> str:
    if not isinstance(project_id, str) or not ct_config.valid_project_id(project_id):
        raise ProvenanceError("invalid project id")
    return project_id


async def resolve(project_id: str, rev: str) -> str:
    """Validated + resolved full commit sha, or raise."""
    check_project_id(project_id)
    check_rev(rev)
    if not store.repo_exists(project_id):
        raise ProvenanceNotFound("no history for this project")
    sha = await store.resolve_rev(project_id, rev)
    if not sha or not _SHA_RE.match(sha):
        raise ProvenanceNotFound("unknown rev")
    return sha


# --- parsing -------------------------------------------------------------------


def parse_porcelain(out: bytes) -> tuple[list[tuple[int, str, bytes]], dict[str, str]]:
    """``git blame --porcelain`` → ([(final_line, commit, text_bytes)], {commit: filename}).

    Line oriented: a content line always starts with TAB and never contains a
    newline, so a file whose lines look like porcelain headers cannot confuse
    this (the header grammar is only consulted for non-TAB lines).
    """
    lines: list[tuple[int, str, bytes]] = []
    filenames: dict[str, str] = {}
    current: str | None = None
    final_line = 0
    for raw in out.split(b"\n"):
        if raw.startswith(b"\t"):
            if current is not None:
                lines.append((final_line, current, raw[1:]))
            continue
        parts = raw.split(b" ")
        head = parts[0].decode("ascii", "replace")
        if len(parts) >= 3 and _SHA_RE.match(head):
            current = head
            try:
                final_line = int(parts[2])
            except ValueError:
                current = None
            continue
        if raw.startswith(b"filename ") and current is not None:
            filenames.setdefault(current, raw[len(b"filename "):].decode("utf-8", "replace"))
    return lines, filenames


def parse_trailers(out: bytes) -> dict[str, dict[str, Any]]:
    """``show -s -z --format=%H%x1f%(trailers:only,unfold)`` → {sha: fields}."""
    info: dict[str, dict[str, Any]] = {}
    for rec in out.split(b"\0"):
        rec = rec.strip(b"\n")
        if not rec:
            continue
        sha_b, _, trailers = rec.partition(b"\x1f")
        sha = sha_b.decode("ascii", "replace").strip()
        if not _SHA_RE.match(sha):
            continue
        fields: dict[str, Any] = {
            "actor": "unknown", "actor_source": "none", "session_id": None, "observed_ms": None,
        }
        for line in trailers.decode("utf-8", "replace").splitlines():
            key, sep, value = line.partition(":")
            name = _TRAILERS.get(key.strip())
            if not sep or not name:
                continue
            value = value.strip()
            if name == "session_id":
                fields[name] = None if value in ("", "-") else value
            elif name == "observed_ms":
                fields[name] = int(value) if value.isdigit() else None
            else:
                fields[name] = value
        info[sha] = fields
    return info


# --- events.db lookup (optional) -----------------------------------------------


def _event_index(project_id: str, commits: Iterable[str]) -> dict[tuple[str, str], tuple[str, int]]:
    """(commit, path) → (event_id, ts_ms) from the research event log.

    Best effort: research may be off, A's events module may be absent, the db
    may not exist. Any failure means "no event ids", never an error.
    """
    wanted = set(commits)
    if not wanted:
        return {}
    try:
        events = importlib.import_module("services.research.events")
        index: dict[tuple[str, str], tuple[str, int]] = {}
        for ev in events.iter_events(project_id=project_id, event_types=_FILE_EVENT_TYPES):
            sha = ev.get("code_state_id")
            if sha not in wanted:
                continue
            target = ev.get("dest_path") or ev.get("path")
            if target:
                index[(sha, target)] = (str(ev.get("event_id") or ""), int(ev.get("ts_ms") or 0))
        return index
    except Exception as exc:  # noqa: BLE001 — provenance must work with research off
        log.debug("provenance_event_lookup_skipped", error=type(exc).__name__)
        return {}


def _stored_path(path: str) -> str:
    """``path`` as events._finalise stored it; unchanged if redact is unavailable."""
    try:
        return importlib.import_module("services.research.redact").path(path)
    except Exception:  # noqa: BLE001 — provenance must work with research off
        return path


# --- main entry ----------------------------------------------------------------


async def _regular_file_at(project_id: str, sha: str, path: str) -> bool:
    out = await store.git(project_id, "ls-tree", "-z", "--full-tree", "--end-of-options",
                          sha, "--", path, check=False)
    for entry in out.split(b"\0"):
        meta, _, name = entry.partition(b"\t")
        parts = meta.split()
        if len(parts) != 3 or name.decode("utf-8", "surrogateescape") != path:
            continue
        return parts[1] == b"blob" and parts[0] in (b"100644", b"100755")
    return False


async def line_provenance(
    project_id: str,
    rev: str,
    path: str,
    *,
    with_text: bool = False,
    event_lookup: Callable[[str, Iterable[str]], dict[tuple[str, str], tuple[str, int]]]
    | None = None,
) -> list[LineOrigin]:
    """One LineOrigin per line of ``path`` as of ``rev``.

    Raises ProvenanceError (400-ish) or ProvenanceNotFound (404-ish); git
    failures surface as store.GitError.
    """
    rel = clean_rel_path(path)
    sha = await resolve(project_id, rev)
    if not await _regular_file_at(project_id, sha, rel):
        raise ProvenanceNotFound("path is not a regular file at that rev")

    # `blame --end-of-options <sha> -- <path>` is refused by git ("bad
    # revision '<path>'"): blame's own argv handling then sees the `--` as a
    # positional. Without the `--`, blame takes the LAST positional as the
    # path and rewrites that slot to `--` itself (builtin/blame.c), so with
    # exactly two positionals after --end-of-options the path is never an
    # option or a revision — a file named `-p` or `--output=x` blames itself
    # (tested). The sha is a validated 40-hex commit besides.
    out = await store.git(project_id, "blame", "--porcelain", "--end-of-options", sha, rel)
    raw_lines, filenames = parse_porcelain(out)
    commits = sorted({c for _, c, _ in raw_lines})
    trailers: dict[str, dict[str, Any]] = {}
    if commits:
        shown = await store.git(
            project_id, "show", "-s", "-z", "--format=%H%x1f%(trailers:only,unfold)",
            "--end-of-options", *commits,
        )
        trailers = parse_trailers(shown)

    lookup = event_lookup or _event_index
    events_by = await asyncio.to_thread(lookup, project_id, commits)

    result: list[LineOrigin] = []
    for line_no, commit, text in raw_lines:
        t = trailers.get(commit, {})
        origin_path = filenames.get(commit, rel)
        # events.db stores paths with the participant's identifiers rewritten
        # to <user> (events._finalise): try the stored form too.
        ev = events_by.get((commit, origin_path)) or events_by.get((commit, _stored_path(origin_path)))
        observed = t.get("observed_ms")
        if observed is None and ev is not None and ev[1]:
            observed = ev[1]
        result.append(LineOrigin(
            line_no=line_no,
            text=text.decode("utf-8", "replace") if with_text else None,
            commit=commit,
            actor=t.get("actor", "unknown"),
            actor_source=t.get("actor_source", "none"),
            session_id=t.get("session_id"),
            observed_ms=observed,
            event_id=(ev[0] or None) if ev else None,
            origin_path=origin_path,
        ))
    return result


def summarize(lines: Iterable[LineOrigin]) -> dict[str, int]:
    """Line count per actor."""
    counts: dict[str, int] = {}
    for line in lines:
        counts[line.actor] = counts.get(line.actor, 0) + 1
    return counts
