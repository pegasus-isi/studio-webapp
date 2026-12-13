"""Pegasus-aware tools for the builtin chat.

Read-only wrappers over the same services the Workflows UI uses
(workflow_scanner, workflow_monitor, run_diagnosis, run_outputs), exposed to
the model as tools. Before these, answering "what's the status?" meant the
model shelling out to `pegasus-status` through run_command and parsing text;
now it reads the same structured data the UI shows.

Scope defaulting is the point: with an active chat context (see chat_scope),
`run_id`/`project_id` fall back to the scoped entity, so "why did it fail?"
becomes `diagnose_run()` with no arguments. Without a scope the tools ask for
an explicit id in their error text — the model relays that instead of
guessing.

Everything here is read-only and confined to what the run/project directories
already expose, so none of it goes through the shell-approval gate — with one
exception, listed in WRITE_TOOLS: ``restore_project_version`` puts a project's
files back to an earlier version from its change history (routers/history.py).
It writes, so both engines ask the user before it runs: the builtin loop
through its approval card, OpenCode through a permission rule
(knowledge/opencode.py). ``list_project_history`` and
``preview_project_restore`` are its read-only halves: find the version, then
show the user what would change.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
from collections.abc import Iterator
from typing import Any

import structlog

log = structlog.get_logger()

# Bounds so one tool result can't flood the model context. chat.py clips again
# on top of these; the caps here keep the *structure* useful (drop rows, not
# the closing brace).
_MAX_RUNS = 50
_MAX_JOBS = 100
_MAX_OUTPUT_FILES = 50
_MAX_CARD_STDERR = 1000
_MAX_HISTORY = 100
_MAX_HISTORY_FILES = 20
_MAX_RESTORE_ROWS = 100
_MAX_RESTORE_PATHS = 50

_PROJECT_ID_PARAM = {
    "type": "string",
    "description": (
        "Workflow project id (list_workflow_projects). Defaults to the"
        " active workflow context."
    ),
}
_REV_PARAM = {
    "type": "string",
    "description": (
        "A version's commit id from list_project_history (7-40 hex"
        " characters). Files end up as they were right after that version,"
        " so to undo a change pass the version before it."
    ),
}
_PATHS_PARAM = {
    "type": "array",
    "items": {"type": "string"},
    "description": (
        "Optional project-relative files or directories to limit the restore"
        " to, e.g. [\"workflow.py\"]. Omit to restore the whole project."
    ),
}
_DELETE_NEW_PARAM = {
    "type": "boolean",
    "description": (
        "Also delete files created after that version. Default false: they"
        " are kept and listed. Only set it when the user asked for the"
        " project to be exactly as it was."
    ),
}

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_workflow_projects",
            "description": (
                "List the user's Pegasus workflow projects with their actual"
                " directory names. Use this to resolve an existing workflow"
                " before reading or editing it. Match by project_id /"
                " project_dir; do not assume a `-workflow` suffix."
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_workflow_runs",
            "description": (
                "List Pegasus workflow runs with live status and job counts."
                " With an active workflow context, defaults to that project's"
                " runs; pass project_id to filter explicitly."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "project_id": {
                        "type": "string",
                        "description": (
                            "Only runs belonging to this project (optional;"
                            " defaults to the active workflow context)"
                        ),
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_run_status",
            "description": (
                "Live status and job counts for one workflow run. run_id"
                " defaults to the run in the active chat context."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "run_id": {
                        "type": "string",
                        "description": "Workflow run id (optional with a run context)",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_run_jobs",
            "description": (
                "Job-level detail for one workflow run (id, transformation,"
                " status, exit code, site, duration). run_id defaults to the"
                " run in the active chat context."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "run_id": {
                        "type": "string",
                        "description": "Workflow run id (optional with a run context)",
                    },
                    "status": {
                        "type": "string",
                        "description": (
                            "Only jobs in this state, e.g. 'failed' or"
                            " 'running' (optional)"
                        ),
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "diagnose_run",
            "description": (
                "Classified failure diagnosis for one workflow run: each"
                " failed job with plain-language cause, suggested action, exit"
                " code and stderr excerpt, plus any HTCondor hold reasons."
                " The right first call for 'why did it fail?'. run_id defaults"
                " to the run in the active chat context."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "run_id": {
                        "type": "string",
                        "description": "Workflow run id (optional with a run context)",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_run_outputs",
            "description": (
                "The files a workflow run produced (name, size, path). run_id"
                " defaults to the run in the active chat context."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "run_id": {
                        "type": "string",
                        "description": "Workflow run id (optional with a run context)",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_project_history",
            "description": (
                "List a workflow project's change history, newest first."
                " Studio snapshots every save automatically in its own"
                " git store (the project's own .git is never touched), so"
                " each version has a commit id, a time, who made it"
                " (user, ai:<assistant>, or unknown for edits from outside"
                " Studio) and the files it changed. Use it when the user"
                " wants to undo a change, go back to an earlier version or"
                " see what changed and who changed it."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "project_id": _PROJECT_ID_PARAM,
                    "path": {
                        "type": "string",
                        "description": (
                            "Optional project-relative file to show only"
                            " the versions that changed it."
                        ),
                    },
                    "limit": {
                        "type": "integer",
                        "description": "How many versions (default 20, max 100).",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "preview_project_restore",
            "description": (
                "Show what restore_project_version would do, without"
                " changing anything: for each file, restore (changed"
                " since), recreate (deleted since), keep or delete (created"
                " since), or skip with a reason. Call this before"
                " restore_project_version and tell the user what will"
                " change."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "project_id": _PROJECT_ID_PARAM,
                    "rev": _REV_PARAM,
                    "paths": _PATHS_PARAM,
                    "delete_new_files": _DELETE_NEW_PARAM,
                },
                "required": ["rev"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "restore_project_version",
            "description": (
                "Put a workflow project's files back the way they were at"
                " an earlier version from list_project_history. Only when"
                " the user asked to restore, undo or go back, and after"
                " preview_project_restore of that rev in this conversation."
                " Studio shows the user an approval card before it runs,"
                " and that card is their confirmation: once they have asked"
                " for the restore or said yes to it, call this directly; do"
                " not preview the same rev again or ask again in chat."
                " Nothing is lost: the restore is"
                " recorded as a new version, and what it overwrote stays in"
                " history, so it can be undone by restoring the version"
                " just before it."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "project_id": _PROJECT_ID_PARAM,
                    "rev": _REV_PARAM,
                    "paths": _PATHS_PARAM,
                    "delete_new_files": _DELETE_NEW_PARAM,
                },
                "required": ["rev"],
            },
        },
    },
]

TOOL_NAMES = {t["function"]["name"] for t in TOOL_DEFINITIONS}

# Tools that change the user's files. Each engine must ask before running one:
# routers/chat.py gates these on every call, knowledge/opencode.py sets an
# "ask" permission for each. Everything else in TOOL_NAMES is read-only.
WRITE_TOOLS = frozenset({"restore_project_version"})

_HISTORY_TOOLS = frozenset(
    {"list_project_history", "preview_project_restore", "restore_project_version"}
)

# Who a write tool acts as, for the change history's attribution. The builtin
# loop sets ("ai:pegasus-chat", request id), the MCP endpoint ("ai:opencode",
# None). A context variable rather than another execute() argument so the loop's
# tests can keep faking _execute_tool with its current signature.
_ACTOR: contextvars.ContextVar[tuple[str, str | None]] = contextvars.ContextVar(
    "chat_tools_actor", default=("ai:assistant", None)
)
# The tool call doing the writing (builtin loop only), so the change history
# can name the exact call and not just the turn. Separate from _ACTOR so the
# (actor, session) pair keeps its shape for the code and tests reading it.
_TOOL_CALL: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "chat_tools_tool_call", default=None
)


@contextlib.contextmanager
def acting_as(
    actor: str, session_id: str | None = None, tool_call_id: str | None = None
) -> Iterator[None]:
    """Attribute writes made by tools called inside the block."""
    token = _ACTOR.set((actor, session_id))
    call_token = _TOOL_CALL.set(tool_call_id)
    try:
        yield
    finally:
        _TOOL_CALL.reset(call_token)
        _ACTOR.reset(token)


def _scoped(scope: dict[str, Any] | None, scope_type: str) -> str | None:
    if scope and scope.get("type") == scope_type and scope.get("id"):
        return str(scope["id"])
    return None


def _need_run_id() -> str:
    return (
        "Error: no run_id given and no run is selected in the chat context."
        " Pass run_id explicitly (list_workflow_runs shows them), or ask the"
        " user to pick a run in the context selector above the chat input."
    )


async def _run_dir_for(run_id: str) -> str | None:
    from services.chat_scope import _resolve_run_dir

    return await _resolve_run_dir(run_id)


def _compact_run_row(run: dict[str, Any], detail: dict[str, Any]) -> dict[str, Any]:
    return {
        "run_id": run.get("run_id"),
        "run_name": run.get("run_name"),
        "workflow": run.get("name"),
        "run_dir": run.get("run_dir"),
        "status": detail.get("status"),
        "total_jobs": detail.get("total_jobs", 0),
        "completed_jobs": detail.get("completed_jobs", 0),
        "failed_jobs": detail.get("failed_jobs", 0),
        "running_jobs": detail.get("running_jobs", 0),
    }


async def execute(
    name: str, arguments: dict[str, Any], scope: dict[str, Any] | None = None
) -> str | None:
    """Run one Pegasus tool; None means "not one of ours" (caller falls
    through to the generic file/shell tools). Errors come back as strings —
    the model can read them and adjust, same contract as _execute_tool."""
    if name not in TOOL_NAMES:
        return None
    try:
        if name == "list_workflow_projects":
            return await _list_projects()
        if name == "list_workflow_runs":
            project_id = arguments.get("project_id") or _scoped(scope, "workflow")
            return await _list_runs(project_id)
        if name in _HISTORY_TOOLS:
            return await _history_tool(name, arguments, scope)

        # Everything below is per-run.
        run_id = arguments.get("run_id") or _scoped(scope, "run")
        if not run_id:
            return _need_run_id()
        run_dir = await _run_dir_for(run_id)
        if not run_dir:
            return f"Error: no workflow run found with run_id {run_id!r}."

        if name == "get_run_status":
            return await _run_status(run_id, run_dir)
        if name == "get_run_jobs":
            return await _run_jobs(run_dir, arguments.get("status"))
        if name == "diagnose_run":
            return await _diagnose(run_dir)
        if name == "list_run_outputs":
            return await _outputs(run_dir)
    except Exception as e:  # noqa: BLE001 — a broken tool must answer, not raise
        log.warning("chat_tool_failed", tool=name, error=str(e))
        return f"Error executing {name}: {e}"
    return None


async def _list_projects() -> str:
    from services.workflow_scanner import discover_projects_async

    projects = await discover_projects_async()
    rows = [
        {
            "project_id": p.get("project_id"),
            "name": p.get("name"),
            "project_dir": p.get("project_dir"),
            "status": p.get("status"),
            "generator_file": p.get("generator_file"),
            "runs": [
                {
                    "run_id": r.get("run_id"),
                    "run_name": r.get("run_name"),
                    "status": r.get("status"),
                }
                for r in (p.get("submitted_runs") or [])[:_MAX_RUNS]
            ],
        }
        for p in projects
    ]
    return json.dumps({"projects": rows}, indent=1)


async def _list_runs(project_id: str | None) -> str:
    import os

    from services.workflow_monitor import get_workflow_detail
    from services.workflow_scanner import discover_runs_async

    runs = await discover_runs_async()

    if project_id:
        from services.workflow_scanner import discover_projects_async

        project = next(
            (
                p
                for p in await discover_projects_async()
                if p.get("project_id") == project_id
            ),
            None,
        )
        if not project:
            return f"Error: no workflow project found with project_id {project_id!r}."
        project_dir = os.path.realpath(project.get("project_dir") or "")
        runs = [
            r
            for r in runs
            if os.path.realpath(r.get("run_dir") or "").startswith(
                project_dir + os.sep
            )
        ]

    truncated = len(runs) > _MAX_RUNS
    rows = []
    for run in runs[:_MAX_RUNS]:
        detail = await get_workflow_detail(run["run_dir"])
        rows.append(_compact_run_row(run, detail))
    payload: dict[str, Any] = {"runs": rows}
    if project_id:
        payload["project_id"] = project_id
    if truncated:
        payload["note"] = f"showing {_MAX_RUNS} of {len(runs)} runs"
    return json.dumps(payload, indent=1)


async def _run_status(run_id: str, run_dir: str) -> str:
    from services.workflow_monitor import get_workflow_detail

    detail = await get_workflow_detail(run_dir)
    return json.dumps(
        {
            "run_id": run_id,
            "run_dir": run_dir,
            "status": detail.get("status"),
            "total_jobs": detail.get("total_jobs", 0),
            "completed_jobs": detail.get("completed_jobs", 0),
            "failed_jobs": detail.get("failed_jobs", 0),
            "running_jobs": detail.get("running_jobs", 0),
            "exec_site": detail.get("exec_site"),
        },
        indent=1,
    )


async def _run_jobs(run_dir: str, status_filter: Any) -> str:
    from services.workflow_monitor import get_workflow_jobs

    jobs = await get_workflow_jobs(run_dir)
    if status_filter:
        wanted = str(status_filter).lower()
        jobs = [j for j in jobs if str(j.get("status") or "").lower() == wanted]
    truncated = len(jobs) > _MAX_JOBS
    rows = [
        {
            "job_id": j.get("job_id"),
            "transformation": j.get("transformation"),
            "status": j.get("status"),
            "exitcode": j.get("exitcode"),
            "site": j.get("site"),
            "duration": j.get("duration"),
        }
        for j in jobs[:_MAX_JOBS]
    ]
    payload: dict[str, Any] = {"jobs": rows}
    if truncated:
        payload["note"] = f"showing {_MAX_JOBS} of {len(jobs)} jobs"
    return json.dumps(payload, indent=1)


async def _diagnose(run_dir: str) -> str:
    from services import run_diagnosis
    from services.workflow_monitor import get_workflow_detail, get_workflow_jobs

    detail = await get_workflow_detail(run_dir)
    jobs = await get_workflow_jobs(run_dir)
    cards = run_diagnosis.diagnose_jobs(jobs)

    # Hold reasons ride the cached condor snapshot; an unreachable queue means
    # no hold cards, not a failed diagnosis.
    try:
        from services import condor_pool

        status = await condor_pool.get_status()
        demand = status.get("demand") or {}
        cards.extend(
            run_diagnosis.diagnose_holds(demand.get("held_reasons") or [])
        )
    except Exception:  # noqa: BLE001 — best-effort enrichment
        pass

    for card in cards:
        technical = str(card.get("technical") or "")
        if len(technical) > _MAX_CARD_STDERR:
            card["technical"] = technical[:_MAX_CARD_STDERR] + " …[truncated]"

    return json.dumps(
        {
            "status": detail.get("status"),
            "failed_jobs": detail.get("failed_jobs", 0),
            "cards": cards,
            "hint": (
                "Each card names the failed step, a plain-language cause and a"
                " suggested action; 'technical' is the stderr excerpt."
            ),
        },
        indent=1,
    )


async def _outputs(run_dir: str) -> str:
    from services import run_outputs
    from services.workflow_scanner import project_roots

    loop = asyncio.get_event_loop()
    # The listing walks the filesystem (NFS in production) — keep it off the
    # event loop, same as the /outputs endpoint.
    result = await loop.run_in_executor(
        None,
        lambda: run_outputs.listing(
            run_dir, project_roots(), offset=0, limit=_MAX_OUTPUT_FILES
        ),
    )
    return json.dumps(result, indent=1)


# --- change history (list / preview / restore) -------------------------------


def _need_project_id() -> str:
    return (
        "Error: no project_id given and no workflow is selected in the chat"
        " context. Pass project_id explicitly (list_workflow_projects shows"
        " them), or ask the user which workflow they mean."
    )


def _restore_paths(arguments: dict[str, Any]) -> list[str] | None | str:
    """The ``paths`` argument as a list, None for "whole project", or an
    error string."""
    raw = arguments.get("paths")
    if raw in (None, "", []):
        return None
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list) or not all(isinstance(p, str) for p in raw):
        return "Error: paths must be a list of project-relative file paths."
    if len(raw) > _MAX_RESTORE_PATHS:
        return f"Error: at most {_MAX_RESTORE_PATHS} paths per restore."
    # Tolerate the "./x" and "x/" spellings models produce; the router still
    # refuses anything that is not a normalized relative path. Normalize
    # before filtering: "./", "." and "/" are how a model says "the whole
    # project", and they would otherwise reach the router as "" or "." and
    # come back as "Invalid path".
    out: list[str] = []
    for p in raw:
        norm = p.strip().removeprefix("./").rstrip("/")
        if norm in ("", "."):
            return None  # the whole project covers every other path given
        out.append(norm)
    return out or None


def _as_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes")
    return bool(value)


def _version_row(c: dict[str, Any]) -> dict[str, Any]:
    files = c.get("files") or []
    row: dict[str, Any] = {
        "rev": str(c.get("sha", ""))[:12],
        "time": c.get("ts"),
        "by": c.get("actor"),
        "summary": c.get("subject"),
        "files": [
            f"{f.get('change_type')} {f.get('path')}"
            + (f" (from {f['old_path']})" if f.get("old_path") else "")
            for f in files[:_MAX_HISTORY_FILES]
        ],
    }
    if len(files) > _MAX_HISTORY_FILES:
        row["files_total"] = len(files)
    if c.get("session_id"):
        row["chat_session"] = c["session_id"]
    if c.get("baseline"):
        row["baseline"] = True
    return row


async def _history_tool(
    name: str, arguments: dict[str, Any], scope: dict[str, Any] | None
) -> str:
    """The three history tools. HTTP refusals from the history router come
    back as error text — the same reasons the History screen gives."""
    from fastapi import HTTPException

    from routers import history

    project_id = arguments.get("project_id") or _scoped(scope, "workflow")
    if not project_id:
        return _need_project_id()
    project_id = str(project_id)
    try:
        if name == "list_project_history":
            return await _list_history(history, project_id, arguments)

        rev = str(arguments.get("rev") or "").strip().lower()
        if not rev:
            return "Error: rev is required — a commit id from list_project_history."
        paths = _restore_paths(arguments)
        if isinstance(paths, str):
            return paths
        plan = await history.plan_restore(
            project_id, rev, paths,
            delete_new_files=_as_bool(arguments.get("delete_new_files")),
        )
        if name == "preview_project_restore":
            return _format_restore(plan, applied=False)
        actor, session_id = _ACTOR.get()
        result = await history.apply_restore(
            plan, actor=actor, session_id=session_id, tool_call_id=_TOOL_CALL.get()
        )
        log.info(
            "chat_history_restore", project_id=project_id, rev=plan["rev"],
            actor=actor, files=len(result["files"]),
        )
        return _format_restore(result, applied=True)
    except HTTPException as exc:
        detail = str(exc.detail)
        if exc.status_code == 404 and detail == "No history for this project":
            detail += (
                f" ({project_id!r}). Change history covers projects under"
                " ~/workflows; list_workflow_projects shows their ids."
            )
        return f"Error: {detail}"


async def _list_history(history: Any, project_id: str, arguments: dict[str, Any]) -> str:
    from services.change_tracking import store

    history._require_enabled()
    history._require_repo(project_id)
    path = arguments.get("path") or None
    rel = history._resolve_path(project_id, str(path))[0] if path else None
    try:
        limit = int(arguments.get("limit") or 20)
    except (TypeError, ValueError):
        limit = 20
    limit = max(1, min(limit, _MAX_HISTORY))
    commits = await history._store_call(
        "log", project_id, store.log(project_id, path=rel, limit=limit)
    )
    return json.dumps(
        {
            "project_id": project_id,
            "path": rel,
            "versions": [_version_row(c) for c in commits],
            "note": (
                "Newest first. A baseline version is the project as it was"
                " when tracking started. Pass a version's rev to"
                " preview_project_restore."
            ),
        },
        indent=1,
    )


def _format_restore(plan: dict[str, Any], *, applied: bool) -> str:
    files = plan.get("files") or []
    counts: dict[str, int] = {}
    for f in files:
        counts[f["action"]] = counts.get(f["action"], 0) + 1
    out: dict[str, Any] = {
        "project_id": plan.get("project_id"),
        "rev": str(plan.get("rev", ""))[:12],
        "version": plan.get("commit"),
        "counts": counts,
        "files": files[:_MAX_RESTORE_ROWS],
    }
    if len(files) > _MAX_RESTORE_ROWS:
        out["files_total"] = len(files)
    if applied:
        failed = [f for f in files if f.get("ok") is False]
        out["failed"] = len(failed)
        out["note"] = (
            "Restored. This is recorded as a new version; to undo it, restore"
            " the newest version from before this one."
            if not failed
            else "Some files could not be restored; see each file's error."
        )
    elif not any(f["action"] in ("restore", "recreate", "delete") for f in files):
        out["note"] = "Nothing to restore: these files already match that version."
    else:
        # A weak model read "if they want it" as "ask", and on the user's
        # "yes" previewed again and asked again, never restoring (seen
        # 2026-12-08). The approval card is the confirmation; say so.
        out["note"] = (
            "Preview only; nothing was changed. If the user has already"
            " asked for this restore (\"undo that\", \"go back\", \"yes\","
            " \"do it\"), call restore_project_version now with the same"
            " arguments: Studio shows them an approval card first, and that"
            " is their confirmation, so do not ask again in chat. Otherwise"
            " tell them what will change and ask whether to restore."
        )
    return json.dumps(out, indent=1)
