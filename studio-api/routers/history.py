"""Change history for workflow projects (automatic change tracking).

Read side of ``services.change_tracking``: the per-project shadow git repos
under ``~/.studio/history`` and the ``file_changes`` index in the DB. Plus two
writes — restore a file from an old revision, and purge a project's history —
and the loopback-only claim endpoint the JupyterLab save hook uses to say "the
user saved this", so a notebook save is not filed as "unknown".

Everything a client sends that reaches git is validated here first, because
the store passes it on as argv:

* ``rev``/``base`` must be bare hex object names. ``HEAD``, ``main~1``,
  ``--output=/x`` and ``-p`` are all valid ``git`` arguments, and an option in a
  revision slot is exactly how a "read" endpoint becomes a write (``git diff
  --output=<file>``). Hex only, then ``store.resolve_rev`` confirms it names a
  commit in *this* repo.
* ``path`` must be a normalized, project-relative posix path that is not
  ignored by the tracker, and must also pass the files API's ``_safe_path`` (the
  workspace / protected-directory boundary users see in the browser). History
  never serves anything the file browser would refuse.

Store failures are logged and turned into short 404/409/500 details: a git
stderr in a response leaks paths and tells a caller nothing actionable.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import inspect
import ipaddress
import json
import os
import posixpath
import re
import secrets
import stat
from typing import Any, Literal

import structlog
from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field, ValidationError

from routers import files as files_router
from security import internal_secret
from services.change_tracking import config, store
from services.change_tracking import ledger as ledger_mod
from services.change_tracking.worker import tracker

log = structlog.get_logger()

router = APIRouter(prefix="/api/history", tags=["history"])

# Full or abbreviated object name, lowercase hex only. Deliberately not a
# general revision grammar: anything else (refs, `~`/`^` suffixes, options)
# is refused before it can reach git's argv.
_REV_RE = re.compile(r"^[0-9a-f]{7,40}$")

_MAX_PATH_LEN = 4096
_MAX_FILTER_LEN = 200

# The claim endpoint is local plumbing; its body is a handful of paths. Read at
# most this much so an oversized body is refused without buffering it.
_MAX_CLAIM_BODY = 64 * 1024
_MAX_CLAIM_PATHS = 100

# Headers a reverse proxy adds. nginx (and Next's dev proxy) connect to us from
# loopback too, so "the peer is 127.0.0.1" is only meaningful when the request
# shows no sign of having been relayed.
_FORWARDED_HEADERS = (
    "x-forwarded-for",
    "x-real-ip",
    "x-forwarded-proto",
    "x-forwarded-host",
    "x-forwarded-prefix",
    "forwarded",
)


# --- helpers ---------------------------------------------------------------


def _require_enabled() -> None:
    if not config.enabled():
        raise HTTPException(status_code=503, detail="change tracking is disabled")


def _check_project_id(project_id: str) -> None:
    if not config.valid_project_id(project_id):
        raise HTTPException(status_code=400, detail="Invalid project id")


def _require_repo(project_id: str) -> None:
    _check_project_id(project_id)
    if not store.repo_exists(project_id):
        raise HTTPException(status_code=404, detail="No history for this project")


def _project_dir(project_id: str) -> str:
    # projects_root() is already realpath'd; realpath again in case the project
    # dir itself is a symlink — the containment checks below compare against it.
    return os.path.realpath(os.path.join(config.projects_root(), project_id))


def _check_rev(value: str, name: str = "rev") -> None:
    if not _REV_RE.match(value or ""):
        raise HTTPException(status_code=400, detail=f"Invalid {name}")


async def _resolve(project_id: str, value: str, name: str = "rev") -> str:
    """Validate a hex object name and resolve it to a commit sha, or 4xx."""
    _check_rev(value, name)
    sha = await _store_call(
        "resolve_rev", project_id, store.resolve_rev(project_id, value)
    )
    if not sha:
        raise HTTPException(status_code=404, detail=f"Unknown {name}")
    return sha


async def _store_call(op: str, project_id: str, aw: Any) -> Any:
    """Await a store coroutine, mapping its failures to short HTTP errors.

    The tracker is best-effort infrastructure; a corrupt repo or a hung git must
    come back as a plain 500, not a stack trace with paths in it.
    """
    try:
        return await aw
    except HTTPException:
        raise
    except asyncio.TimeoutError:
        log.warning("history_store_timeout", op=op, project_id=project_id)
        raise HTTPException(status_code=500, detail="History store timed out")
    except store.GitError as exc:
        log.warning(
            "history_store_failed", op=op, project_id=project_id, error=str(exc)[:500]
        )
        raise HTTPException(status_code=500, detail="History store error")
    except Exception as exc:  # noqa: BLE001 — never leak internals to the client
        log.error(
            "history_store_failed",
            op=op,
            project_id=project_id,
            error=repr(exc)[:500],
        )
        raise HTTPException(status_code=500, detail="History store error")


def _clean_rel_path(path: str) -> str:
    """Textual checks on a client-supplied project-relative path.

    Done before any filesystem call: `_safe_path` realpaths its argument, and a
    NUL byte makes realpath raise ValueError rather than return.
    """
    if not path or len(path) > _MAX_PATH_LEN:
        raise HTTPException(status_code=400, detail="Invalid path")
    if "\x00" in path:
        raise HTTPException(status_code=400, detail="Invalid path")
    if path.startswith(("/", "\\")):
        raise HTTPException(status_code=400, detail="Path must be project-relative")
    # Backslash is a legal filename character on Linux, but `..\..\x` must not
    # be able to mean traversal to anything downstream that treats it as one.
    if any(part == ".." for part in re.split(r"[\\/]", path)):
        raise HTTPException(status_code=400, detail="Invalid path")
    if posixpath.normpath(path) != path or path == ".":
        raise HTTPException(status_code=400, detail="Path must be normalized")
    if config.is_ignored(path):
        # Never recorded (secrets, VCS internals, scratch) — say so rather
        # than 404, which would read as "history lost".
        raise HTTPException(status_code=400, detail="Path is not tracked")
    return path


def _resolve_path(project_id: str, path: str) -> tuple[str, str]:
    """(project-relative posix path, resolved absolute path) or raise.

    Textual checks, then the files API's own boundary (`_safe_path`: inside the
    workspace, outside protected dirs), then containment in this project — a
    symlink inside the project pointing elsewhere resolves outside it and is
    refused.
    """
    rel = _clean_rel_path(path)
    project_real = _project_dir(project_id)
    try:
        resolved = files_router._safe_path(os.path.join(project_real, rel))
    except HTTPException as exc:
        log.warning(
            "history_path_rejected", project_id=project_id, status=exc.status_code
        )
        raise HTTPException(status_code=403, detail="Access denied")
    except (ValueError, OSError):
        raise HTTPException(status_code=400, detail="Invalid path")
    if not resolved.startswith(project_real + os.sep):
        raise HTTPException(status_code=403, detail="Access denied")
    return rel, resolved


def _clean_filter(value: str | None, name: str) -> str | None:
    if value is None or value == "":
        return None
    if len(value) > _MAX_FILTER_LEN or "\x00" in value:
        raise HTTPException(status_code=400, detail=f"Invalid {name}")
    return value


# --- status ----------------------------------------------------------------


def _list_repos() -> list[str]:
    root = config.history_root()
    try:
        names = os.listdir(root)
    except OSError:
        return []
    out = []
    for name in names:
        # `<id>.git` only; `<id>.git.archived-<epoch>` (a rename collision's
        # casualty) is not a live project.
        if not name.endswith(".git"):
            continue
        pid = name[: -len(".git")]
        if config.valid_project_id(pid) and os.path.isdir(os.path.join(root, name)):
            out.append(pid)
    return sorted(out)


@router.get("")
async def history_status() -> dict[str, Any]:
    """Whether tracking is on, whether the tracker is running, and which
    projects have history.

    Answers 200 even when disabled: this is how the UI learns that it is.
    """
    if not config.enabled():
        return {"enabled": False, "running": False, "projects": []}
    projects = await asyncio.to_thread(_list_repos)
    return {
        "enabled": True,
        "running": bool(tracker.running),
        "projects": projects,
    }


# --- claim (JupyterLab save hook) ------------------------------------------


class ClaimRequest(BaseModel):
    paths: list[str] = Field(..., min_length=1, max_length=_MAX_CLAIM_PATHS)
    # Fixed values: this endpoint exists for the Jupyter save hook, and letting
    # a caller pick the actor would let anything local label edits as the AI's
    # (or the user's) at will.
    actor: Literal["user"]
    actor_source: Literal["hook"]
    session_id: str | None = Field(default=None, max_length=_MAX_FILTER_LEN)


def _is_loopback(host: str | None) -> bool:
    """True if the TCP peer is this machine.

    Isolated so tests can drive the real check with a fake peer address.
    `::ffff:127.0.0.1` (IPv4-mapped) is how a dual-stack listener reports an
    IPv4 loopback peer.
    """
    if not host:
        return False
    try:
        addr = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr.is_loopback


def _claim_authorized(request: Request) -> bool:
    """Every check the claim endpoint needs, in order. False -> 403.

    The token is the real control: nginx and the Next server both reach us over
    loopback, so the peer address only rules out remote callers, and the
    forwarded-header check only rules out requests a proxy relayed (a browser
    page cannot reach this endpoint without going through one). The token file
    lives under ~/.studio, which the file API and chat file tools refuse to
    read.
    """
    host = request.client.host if request.client else None
    if not _is_loopback(host):
        log.warning("history_claim_rejected", reason="not_loopback", host=host)
        return False
    present = [h for h in _FORWARDED_HEADERS if h in request.headers]
    if present:
        log.warning("history_claim_rejected", reason="forwarded", headers=present)
        return False

    secret = internal_secret()
    if secret is not None:
        # The middleware already enforces this; checked again so the endpoint
        # does not depend on middleware order or presence.
        provided = request.headers.get("x-studio-internal", "")
        if not hmac.compare_digest(provided.encode(), secret.encode()):
            log.warning("history_claim_rejected", reason="internal_secret")
            return False

    provided_token = request.headers.get("x-studio-claim", "")
    if not provided_token:
        log.warning("history_claim_rejected", reason="no_token")
        return False
    try:
        expected = config.claim_token()
    except Exception as exc:  # noqa: BLE001 — unreadable token file: refuse
        log.warning("history_claim_token_unavailable", error=repr(exc)[:300])
        return False
    if not expected or not hmac.compare_digest(
        provided_token.encode(), expected.encode()
    ):
        log.warning("history_claim_rejected", reason="bad_token")
        return False
    return True


async def _read_limited_body(request: Request, limit: int) -> bytes:
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise HTTPException(status_code=413, detail="Claim body too large")
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/claim", status_code=204)
async def claim(request: Request) -> Response:
    """Record that the user saved these files (Jupyter post-save hook).

    Auth before body parsing, so an unauthorized caller learns nothing about
    the schema. Paths outside any project are dropped silently: the hook fires
    for every save in JupyterLab, most of which are not in a project.
    """
    if not config.enabled():
        return Response(status_code=204)
    if not _claim_authorized(request):
        raise HTTPException(status_code=403, detail="Forbidden")

    raw = await _read_limited_body(request, _MAX_CLAIM_BODY)
    try:
        body = ClaimRequest.model_validate(json.loads(raw or b"null"))
    except (ValueError, ValidationError):
        raise HTTPException(status_code=422, detail="Invalid claim body")

    kept: list[str] = []
    for p in body.paths:
        if (
            not p
            or len(p) > _MAX_PATH_LEN
            or "\x00" in p
            or not os.path.isabs(p)
        ):
            raise HTTPException(status_code=400, detail="Paths must be absolute")
        try:
            if config.split_project_path(p) is not None:
                kept.append(p)
        except (ValueError, OSError):
            continue

    if kept:
        try:
            ledger_mod.ledger.claim(
                kept,
                actor=body.actor,
                actor_source=body.actor_source,
                session_id=body.session_id,
            )
        except Exception as exc:  # noqa: BLE001 — attribution is best-effort
            log.warning("change_claim_failed", source="history_claim", error=repr(exc))
    log.info("history_claim", paths=len(body.paths), kept=len(kept))
    return Response(status_code=204)


# --- reads -------------------------------------------------------------------


@router.get("/{project_id}/changes")
async def list_changes(
    project_id: str,
    path: str | None = Query(None),
    actor: str | None = Query(None),
    session_id: str | None = Query(None),
    limit: int = Query(100, ge=1, le=1000),
) -> dict[str, Any]:
    """Indexed change rows, newest first."""
    _require_enabled()
    _require_repo(project_id)
    rel = _resolve_path(project_id, path)[0] if path else None
    actor = _clean_filter(actor, "actor")
    session_id = _clean_filter(session_id, "session_id")

    from main import db

    try:
        rows = await db.list_file_changes(
            project_id, path=rel, actor=actor, session_id=session_id, limit=limit
        )
    except Exception as exc:  # noqa: BLE001
        log.error("history_changes_failed", project_id=project_id, error=repr(exc)[:500])
        raise HTTPException(status_code=500, detail="History index error")
    return {"changes": rows}


@router.get("/{project_id}/commits")
async def list_commits(
    project_id: str,
    path: str | None = Query(None),
    limit: int = Query(50, ge=1, le=1000),
) -> dict[str, Any]:
    """Commits in the shadow repo, newest first, optionally for one path."""
    _require_enabled()
    _require_repo(project_id)
    rel = _resolve_path(project_id, path)[0] if path else None
    commits = await _store_call(
        "log", project_id, store.log(project_id, path=rel, limit=limit)
    )
    return {"commits": commits}


@router.get("/{project_id}/file")
async def get_file(
    project_id: str,
    path: str = Query(...),
    rev: str = Query(...),
) -> Response:
    """A file's bytes as of `rev`.

    text/plain when it decodes as UTF-8, otherwise octet-stream; nosniff and
    an attachment disposition for binary so the browser never renders
    workspace content as HTML on Studio's origin.
    """
    _require_enabled()
    _require_repo(project_id)
    rel, _ = _resolve_path(project_id, path)
    sha = await _resolve(project_id, rev)
    content = await _store_call(
        "show_file", project_id, store.show_file(project_id, sha, rel)
    )
    if content is None:
        raise HTTPException(status_code=404, detail="File not present at that revision")
    headers = {"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"}
    try:
        content.decode("utf-8")
        media_type = "text/plain; charset=utf-8"
    except UnicodeDecodeError:
        media_type = "application/octet-stream"
        headers["Content-Disposition"] = "attachment"
    return Response(content=content, media_type=media_type, headers=headers)


@router.get("/{project_id}/diff")
async def get_diff(
    project_id: str,
    rev: str = Query(...),
    path: str | None = Query(None),
    base: str | None = Query(None),
) -> dict[str, Any]:
    """Patch text: what `rev` changed, or `base..rev` when base is given.

    At most STUDIO_CHANGE_TRACKING_MAX_DIFF_BYTES (2 MiB) of it, with
    ``truncated`` saying whether that cut it short — a baseline commit's
    patch is the entire project, which nobody reads in a browser.
    """
    _require_enabled()
    _require_repo(project_id)
    rel = _resolve_path(project_id, path)[0] if path else None
    # Validate both textually before resolving either, so a bad base is a 400
    # even when rev is unknown.
    _check_rev(rev, "rev")
    if base is not None:
        _check_rev(base, "base")
    sha = await _resolve(project_id, rev)
    base_sha = await _resolve(project_id, base, "base") if base is not None else None
    text, truncated = await _store_call(
        "diff",
        project_id,
        store.diff_limited(project_id, sha, rel_path=rel, base=base_sha),
    )
    return {"diff": text, "truncated": truncated}


@router.get("/{project_id}/provenance")
async def get_provenance(
    project_id: str,
    rev: str = Query(...),
    path: str = Query(...),
    text: bool = Query(False),
) -> dict[str, Any]:
    """Who wrote each line of `path` as of `rev` (git blame + Studio trailers).

    Same validation as the other reads (hex rev resolved in this repo, path
    through `_resolve_path`); provenance.py repeats its own textual checks
    because the CLI calls it without this router in front.
    """
    _require_enabled()
    _require_repo(project_id)
    rel, _ = _resolve_path(project_id, path)
    sha = await _resolve(project_id, rev)

    from services.research import provenance

    async def blame() -> list[Any]:
        try:
            return await provenance.line_provenance(project_id, sha, rel, with_text=text)
        except provenance.ProvenanceError:
            raise HTTPException(status_code=400, detail="Invalid request")
        except provenance.ProvenanceNotFound:
            raise HTTPException(status_code=404, detail="File not present at that revision")

    lines = await _store_call("blame", project_id, blame())
    return {
        "rev": sha,
        "path": rel,
        "lines": [ln.as_dict() for ln in lines],
        "summary": provenance.summarize(lines),
    }


# --- writes ------------------------------------------------------------------


class RestoreRequest(BaseModel):
    # No length limits here: both are validated in the handler, so a bad value
    # is the same 400 it is on the read endpoints rather than a 422.
    path: str
    rev: str


def _write_atomically(project_real: str, rel: str, content: bytes) -> None:
    """Replace project_real/rel with content via a temp file + os.replace.

    Runs in a worker thread. Re-checks the no-symlink invariant after creating
    parent directories, and opens the temp file O_EXCL|O_NOFOLLOW, so a symlink
    swapped in between the request's checks and the write cannot redirect it.
    The temp name matches the tracker's `.studio-restore-*` ignore rule, so a
    half-written temp is never recorded.
    """
    target = os.path.join(project_real, rel)
    parent = os.path.dirname(target)
    os.makedirs(parent, exist_ok=True)
    if os.path.realpath(parent) != parent:
        raise PermissionError("symlink in restore path")
    if os.path.islink(target):
        raise PermissionError("restore target is a symlink")
    if os.path.isdir(target):
        raise IsADirectoryError(target)

    mode = 0o644
    with contextlib.suppress(FileNotFoundError):
        mode = os.stat(target, follow_symlinks=False).st_mode & 0o7777

    tmp = os.path.join(parent, f".studio-restore-{secrets.token_hex(8)}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


async def _blob_mode(project_id: str, sha: str, rel: str) -> str | None:
    """The git file mode of rel at sha ("100644", "120000", ...), or None."""
    out = await _store_call(
        "ls_tree", project_id, store.git(project_id, "ls-tree", "-z", sha, "--", rel)
    )
    for entry in (out or b"").split(b"\x00"):
        if entry:
            return entry.split(b" ", 1)[0].decode("ascii", "replace")
    return None


def _window_accepts(window: Any, name: str) -> bool:
    """True if ``window`` declares keyword ``name`` explicitly.

    A ``**kw`` catch-all does not count: the v1 tests' fake ledger takes
    anything and asserts the exact keywords it was given.
    """
    try:
        params = inspect.signature(window).parameters
    except (TypeError, ValueError):
        return False
    return name in params


def _restore_window(
    target: str, sha: str, *, actor: str = "user", session_id: str | None = None
) -> Any:
    """The explicit claim around a restore's write.

    The actor is the user for the History screen's Restore button and the
    assistant when a chat tool restores on the user's say-so. The v2 ledger
    takes ``operation``/``detail`` (so the File.Edit event is marked X-Restore
    with its source commit); v1's does not, and an older or fake ledger must
    still get a window — hence the signature check and the TypeError fallback.
    """
    window = ledger_mod.ledger.window
    base: dict[str, Any] = {"actor": actor, "actor_source": "explicit"}
    if session_id:
        base["session_id"] = session_id
    if _window_accepts(window, "operation") and _window_accepts(window, "detail"):
        try:
            return window([target], **base, operation="restore", detail=sha)
        except TypeError:
            pass
    return window([target], **base)


def _emit_restore(
    project_id: str, rel: str, sha: str, size: int, *,
    actor: str = "user", removed: bool = False,
) -> None:
    """Record X-History.Restore in the research log. Never raises, never blocks:
    research may be off or its modules absent, and the restore already happened."""
    try:
        from services.research import events as research_events

        payload: dict[str, Any] = {"source_commit": sha, "bytes": size}
        if removed:
            payload["removed"] = True
        research_events.emit(
            "X-History.Restore",
            source="files",
            initiator="ToolReaction" if actor.startswith("ai:") else "UserDirectAction",
            actor=actor,
            actor_source="explicit",
            project_id=project_id,
            path=rel,
            payload=payload,
        )
    except Exception as exc:  # noqa: BLE001 — research logging is best-effort
        log.debug("history_restore_emit_skipped", error=type(exc).__name__)


def _restore_target(project_id: str, rel: str) -> tuple[str, str]:
    """(project dir, absolute target) for a validated rel, or 409."""
    project_real = _project_dir(project_id)
    target = os.path.join(project_real, rel)
    # No symlink anywhere on the way: `_resolve_path` only proved the final
    # resolution is inside the project; a hop through an in-project symlink
    # would still write somewhere other than the path the user picked.
    if os.path.realpath(target) != target:
        raise HTTPException(status_code=409, detail="Path goes through a symlink")
    if not os.path.isdir(project_real):
        # Never recreate a deleted project as a side effect of a restore.
        raise HTTPException(status_code=409, detail="Project directory no longer exists")
    return project_real, target


async def restore_path(
    project_id: str, rel: str, sha: str, *,
    actor: str = "user", session_id: str | None = None,
) -> int:
    """Write ``rel`` back as it was at ``sha``; returns the bytes written.

    ``rel`` must have come through `_resolve_path` and ``sha`` through
    `_resolve`. Raises HTTPException, so the endpoint and the chat tools give
    the same refusals for the same reasons.
    """
    project_real, target = _restore_target(project_id, rel)

    mode = await _blob_mode(project_id, sha, rel)
    if mode is None:
        raise HTTPException(status_code=404, detail="File not present at that revision")
    if mode == "120000":
        raise HTTPException(status_code=409, detail="Cannot restore a symlink")
    if not mode.startswith("100"):
        raise HTTPException(status_code=409, detail="Not a regular file at that revision")

    content = await _store_call(
        "show_file", project_id, store.show_file(project_id, sha, rel)
    )
    if content is None:
        raise HTTPException(status_code=404, detail="File not present at that revision")

    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(
                _restore_window(target, sha, actor=actor, session_id=session_id)
            )
        except Exception as exc:  # noqa: BLE001 — attribution is best-effort
            log.warning("change_claim_failed", source="history_restore", error=repr(exc))
        try:
            await asyncio.to_thread(_write_atomically, project_real, rel, content)
        except IsADirectoryError:
            raise HTTPException(status_code=409, detail="A directory exists at that path")
        except PermissionError:
            raise HTTPException(status_code=409, detail="Path goes through a symlink")
        except OSError as exc:
            log.error(
                "history_restore_failed",
                project_id=project_id,
                path=rel,
                error=repr(exc)[:500],
            )
            raise HTTPException(status_code=500, detail="Could not write the file")

    log.info(
        "history_restored", project_id=project_id, path=rel, rev=sha,
        bytes=len(content), actor=actor,
    )
    _emit_restore(project_id, rel, sha, len(content), actor=actor)
    return len(content)


def _unlink_regular(target: str) -> None:
    """Remove target if it is a regular file. Runs in a worker thread."""
    st = os.lstat(target)
    if stat.S_ISLNK(st.st_mode):
        raise PermissionError("restore target is a symlink")
    if not stat.S_ISREG(st.st_mode):
        raise IsADirectoryError(target)
    os.unlink(target)


async def remove_path(
    project_id: str, rel: str, sha: str, *,
    actor: str = "user", session_id: str | None = None,
) -> None:
    """Delete ``rel``, which did not exist at ``sha`` — the other half of
    putting a whole project back the way it was. The delete is recorded as a
    change like any other, so the file stays recoverable from history."""
    _, target = _restore_target(project_id, rel)
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(
                _restore_window(target, sha, actor=actor, session_id=session_id)
            )
        except Exception as exc:  # noqa: BLE001 — attribution is best-effort
            log.warning("change_claim_failed", source="history_restore", error=repr(exc))
        try:
            await asyncio.to_thread(_unlink_regular, target)
        except FileNotFoundError:
            return
        except IsADirectoryError:
            raise HTTPException(status_code=409, detail="Not a regular file")
        except PermissionError:
            raise HTTPException(status_code=409, detail="Path goes through a symlink")
        except OSError as exc:
            log.error(
                "history_remove_failed", project_id=project_id, path=rel,
                error=repr(exc)[:500],
            )
            raise HTTPException(status_code=500, detail="Could not remove the file")
    log.info("history_removed", project_id=project_id, path=rel, rev=sha, actor=actor)
    _emit_restore(project_id, rel, sha, 0, actor=actor, removed=True)


# A whole-version restore that would touch more files than this is refused:
# the model should narrow it with `paths`, and the user should get a list
# they can actually read before approving it.
MAX_RESTORE_FILES = 200

# What restoring does to a path, keyed by git's status for sha..HEAD.
_RESTORE_ACTIONS = {"M": "restore", "T": "restore", "D": "recreate"}


def _under(path: str, prefixes: list[str]) -> bool:
    return any(path == p or path.startswith(p + "/") for p in prefixes)


async def plan_restore(
    project_id: str,
    rev: str,
    paths: list[str] | None = None,
    *,
    delete_new_files: bool = False,
) -> dict[str, Any]:
    """What putting a project (or some of its paths) back to ``rev`` involves.

    Pending edits are committed first (`tracker.flush`), so the comparison is
    against what is on disk now and everything a restore overwrites is already
    in history — that is what makes a restore undoable. Each file gets an
    action: ``restore`` (changed since), ``recreate`` (deleted since),
    ``delete`` or ``keep`` (created since; kept unless ``delete_new_files``),
    or ``skip`` with a reason. Raises HTTPException.
    """
    _require_enabled()
    _require_repo(project_id)
    sha = await _resolve(project_id, rev)
    prefixes = [_resolve_path(project_id, p)[0] for p in paths] if paths else None

    with contextlib.suppress(Exception):
        await tracker.flush(project_id, timeout=15.0)

    commit = await _store_call(
        "commit_info", project_id, store.commit_info(project_id, sha)
    )
    changed = await _store_call(
        "changed_since", project_id, store.changed_since(project_id, sha)
    )
    files: list[dict[str, Any]] = []
    for status, path in changed:
        if prefixes is not None and not _under(path, prefixes):
            continue
        if status == "A":
            action = "delete" if delete_new_files else "keep"
        else:
            action = _RESTORE_ACTIONS.get(status, "skip")
        entry: dict[str, Any] = {"path": path, "action": action}
        if action == "skip":
            entry["reason"] = f"unsupported change type {status}"
        else:
            try:
                _resolve_path(project_id, path)
            except HTTPException as exc:
                entry.update(action="skip", reason=str(exc.detail))
        files.append(entry)

    acting = [f for f in files if f["action"] in ("restore", "recreate", "delete")]
    if len(acting) > MAX_RESTORE_FILES:
        raise HTTPException(
            status_code=409,
            detail=(
                f"That restore would change {len(acting)} files (limit"
                f" {MAX_RESTORE_FILES}); narrow it with paths"
            ),
        )
    return {
        "project_id": project_id,
        "rev": sha,
        "commit": {
            k: (commit or {}).get(k)
            for k in ("ts", "subject", "actor", "session_id", "baseline")
        },
        "files": files,
    }


async def apply_restore(
    plan: dict[str, Any], *, actor: str, session_id: str | None = None
) -> dict[str, Any]:
    """Carry out a `plan_restore` plan. One file failing does not stop the
    rest; each comes back with its outcome."""
    project_id, sha = plan["project_id"], plan["rev"]
    results: list[dict[str, Any]] = []
    for f in plan["files"]:
        action = f["action"]
        out = dict(f)
        if action in ("restore", "recreate"):
            try:
                out["bytes"] = await restore_path(
                    project_id, f["path"], sha, actor=actor, session_id=session_id
                )
                out["ok"] = True
            except HTTPException as exc:
                out.update(ok=False, error=str(exc.detail))
        elif action == "delete":
            try:
                await remove_path(
                    project_id, f["path"], sha, actor=actor, session_id=session_id
                )
                out["ok"] = True
            except HTTPException as exc:
                out.update(ok=False, error=str(exc.detail))
        results.append(out)
    return {**plan, "files": results}


@router.post("/{project_id}/restore")
async def restore_file(project_id: str, req: RestoreRequest) -> dict[str, Any]:
    """Put a file back the way it was at `rev`.

    The write is the user's (claimed user/explicit for its duration) and is
    itself recorded as a new change — restoring never rewrites history.
    """
    _require_enabled()
    _require_repo(project_id)
    rel, _ = _resolve_path(project_id, req.path)
    sha = await _resolve(project_id, req.rev)
    size = await restore_path(project_id, rel, sha)
    return {"restored": rel, "rev": sha, "bytes": size}


@router.delete("/{project_id}")
async def purge_history(
    project_id: str, confirm: str = Query(...)
) -> dict[str, Any]:
    """Delete a project's shadow repo and its index rows. Irreversible.

    `confirm` must repeat the project id: a stray DELETE (or a typo'd id that
    happens to exist) should not cost someone their history.
    """
    _require_enabled()
    _check_project_id(project_id)
    if not hmac.compare_digest(confirm.encode(), project_id.encode()):
        raise HTTPException(status_code=400, detail="confirm must equal the project id")

    from main import db

    # Through the tracker: it runs the delete as a job on its commit worker,
    # after dropping the project's pending edits, so no commit can land
    # between (or after) the repo and the rows going — which would recreate
    # a half-history. With tracking not running it deletes directly.
    try:
        result = await tracker.purge(project_id, db=db)
    except asyncio.TimeoutError:
        log.warning("history_store_timeout", op="purge", project_id=project_id)
        raise HTTPException(status_code=500, detail="History store timed out")
    except Exception as exc:  # noqa: BLE001
        log.error("history_purge_failed", project_id=project_id, error=repr(exc)[:500])
        raise HTTPException(status_code=500, detail="History store error")
    had_repo, rows = bool(result.get("repo")), int(result.get("rows") or 0)
    if not had_repo and not rows:
        raise HTTPException(status_code=404, detail="No history for this project")
    log.info("history_purged", project_id=project_id, rows=rows)
    return {"purged": project_id, "rows": rows}
