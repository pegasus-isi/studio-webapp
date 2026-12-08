"""ProgSnap2 export of the research event log (+ code states, + bot records).

``python -m services.research export --out DIR …`` and the internal-only
``POST /api/research/export`` both end up in :func:`run`. The core,
:func:`run_async`, takes an iterable of event dicts (rows as
``events.iter_events`` yields them) and a :class:`CodeStateReader`, so it can be
driven without the event writer or a shadow repo.

Output (ProgSnap2 v8 spec, Directory code-state representation)::

    OUT/ README.txt  DatasetMetadata.csv  MainTable.csv  X-Export.json
         CodeStates/empty/   CodeStates/<tree[:2]>/<tree>/<project files>
         LinkTables/X-Request.csv               (with --bot-jsonl)
         Resources/X-BotRounds.csv              (with --bot-jsonl)
         X-Provenance/<tree[:2]>/<tree>/<path>.csv  (with --include-provenance)

Privacy, in the order it is applied:

* ids: SubjectID, ProjectID, request and conversation ids are HMAC pseudonyms
  under an export key that is never written into OUT (the same mapping is used
  for bot rows, so the join survives);
* payload text is redacted again (``redact.payload``), the raw project name
  in ``old_project_id`` is pseudonymised, and every raw project name exported
  is replaced by its pseudonym inside payload strings (paths, tool results,
  run details); ``--no-text`` reduces text fields to ``{len, sha256}``;
* file names (CodeStateSection, code-state files) get the identifier rewrite
  (``<user>``) the event log applies to paths, so the two still match;
* code states are written from git trees by content (tree-deduplicated, so no
  commit metadata or trailers leave), skipping symlinks, gitlinks, every path
  the tracker ignores (v1 + research globs) and any file with a high-confidence
  secret; text files are redacted in place without changing line numbers;
* a final leak scan (``redact.find_leaks``) runs over every byte written and
  every written path. The export is written into ``OUT.partial`` and renamed to
  OUT only when the scan passes (or with ``--allow-leaks``): a failed export
  stays ``OUT.partial`` so nobody mistakes it for a dataset, and the CLI exits 3.

Filesystem safety: OUT must be empty (``--force`` clears only the entries an
export writes); every file is created with O_CREAT|O_EXCL|O_NOFOLLOW through
directory fds opened with O_NOFOLLOW, under directories this run created; tree
entry names are validated (no absolute, no ``..``/empty/``.git`` component, no
NUL or control characters, normalized) before anything is joined.
"""

from __future__ import annotations

import asyncio
import csv
import importlib
import io
import json
import os
import posixpath
import re
import secrets
import shutil
import stat as _stat
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Protocol

import structlog

from services.change_tracking import config as ct_config
from services.change_tracking import store

from . import botjoin

log = structlog.get_logger()

PROGSNAP_VERSION = "6"
RESEARCH_SCHEMA_VERSION = "1"
EMPTY_STATE = "empty"
#: A File row whose commit is no longer readable (history purged, repo moved
#: away): pointing it at "empty" or at the previous state would be a lie.
UNAVAILABLE_STATE = "unavailable"

_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_BLOB_CHUNK = 64
_MAX_NAME_BYTES = 255
_MAX_PATH_BYTES = 4096
#: Provenance per project is bounded: blame on every file of a big project
#: would turn an export into minutes of git.
_PROV_MAX_FILES = 500
_PROV_MAX_BYTES = 1024 * 1024

MAIN_COLUMNS = (
    "EventType", "EventID", "Order", "SubjectID", "ToolInstances", "CodeStateID",
    "CodeStateSection", "DestinationCodeStateSection", "ServerTimestamp", "ServerTimezone",
    "ClientTimestamp", "ClientTimezone", "SessionID", "ProjectID", "ParentEventID",
    "EventInitiator", "EditType", "CompileResult", "CompileMessageType", "CompileMessageData",
    "ExecutionID", "ExecutionResult",
    "X-Source", "X-Actor", "X-ActorSource", "X-RequestID", "X-ConversationID",
    "X-ExecutionKind", "X-Observed", "X-Captured", "X-FsEventCount", "X-ObservedFirstTimestamp",
    "X-RestoreSourceCodeStateID", "X-EmittedTimestamp", "X-StudyID", "X-Payload",
)

PROVENANCE_COLUMNS = (
    "X-Line", "X-OriginCodeStateID", "X-OriginEventID", "X-Actor", "X-ActorSource",
    "X-RequestID", "X-ObservedTimestamp",
)

#: Every X- column the export can write, documented in README.txt. A test
#: checks each written X- header appears there.
X_COLUMN_DOCS: dict[str, str] = {
    "X-Source": "Which Studio subsystem recorded the event: files, chat, workflows, notebook, "
                "bot, editor, terminal or system.",
    "X-Actor": "Studio's attribution label for who made the change: user, ai:pegasus-chat, "
               "ai:pegasus-bot, ai:opencode, ai:<tool> (an AI CLI in the terminal) or unknown.",
    "X-ActorSource": "How X-Actor was established: explicit (the code path that wrote claimed it), "
                     "hook (Jupyter save hook), inferred (time-window inference), none.",
    "X-RequestID": "Pseudonymous id (req_…) of the chat or bot request the event belongs to; "
                   "the same value appears in LinkTables/X-Request.csv and Resources/X-BotRounds.csv.",
    "X-ConversationID": "Pseudonymous id (conv_…) of the chat conversation.",
    "X-ExecutionKind": "For Run.Program rows: notebook-cell (a Jupyter cell execution) or "
                       "chat-command (a shell command run by the chat assistant).",
    "X-Observed": "File.* rows: true when the change was seen by the filesystem watcher (its "
                  "timestamp is the observed time of the last write); false when found by a later "
                  "reconcile pass (timestamp is the commit time).",
    "X-Captured": "File.* rows: true when the code state holds the bytes read at the moment the "
                  "save settled; false when it holds the bytes on disk at commit time.",
    "X-FsEventCount": "File.* rows: number of filesystem events in the burst that ended in this save.",
    "X-ObservedFirstTimestamp": "File.* rows: UTC time of the first filesystem event of the burst.",
    "X-RestoreSourceCodeStateID": "Restore rows: the CodeStateID the file was restored from.",
    "X-EmittedTimestamp": "UTC time the event was handed to the event log (file events are logged "
                          "after their commit, so this is later than ServerTimestamp).",
    "X-StudyID": "Study identifier configured for the deployment (STUDY_ID).",
    "X-Payload": "Remaining event-specific fields as JSON, after redaction (see Privacy). An aborted "
                 "notebook cell (an earlier cell failed or the kernel was interrupted) has "
                 "ExecutionResult Error and \"status\": \"aborted\" here.",
    "X-Line": "X-Provenance files: 1-based line number in the final code state.",
    "X-OriginCodeStateID": "X-Provenance files: CodeStateID of the state that introduced the line, "
                           "when that state is part of this export (blank otherwise).",
    "X-OriginEventID": "X-Provenance files: EventID of the File.* event that introduced the line, "
                       "when known and exported.",
    "X-ObservedTimestamp": "X-Provenance files: UTC observed time of the change that introduced the line.",
    "X-BotCollections": "Bot server collections that held records for this request (chat, cellbutton, feedback).",
    "X-Rounds": "Number of LLM rounds (chat / cellbutton documents) for this request.",
    "X-FirstInvoked": "UTC time the first round was invoked on the bot server.",
    "X-LastResponse": "UTC time the last round's response was received by the bot server.",
    "X-Providers": "LLM providers used (;-separated).",
    "X-Models": "LLM models used (;-separated).",
    "X-InputTokens": "Input tokens (summed over rounds in the link table).",
    "X-OutputTokens": "Output tokens (summed over rounds in the link table).",
    "X-LatencyNsTotal": "Sum of the rounds' LLM latencies in nanoseconds.",
    "X-ToolCallNames": "JSON list of tool names the model requested over all rounds (never arguments).",
    "X-FeedbackValue": "Value of the latest feedback record for this request.",
    "X-FeedbackLabel": "Label of the latest feedback record for this request.",
    "X-Round": "1-based round number within the request, ordered by invocation time.",
    "X-BotCollection": "Collection the round came from (chat or cellbutton).",
    "X-BotDocID": "Pseudonymous id (bdoc_…) of the bot server document.",
    "X-Route": "Bot server route (chat or search).",
    "X-Type": "Bot server request type (allowed or non-allowed).",
    "X-Provider": "LLM provider of the round.",
    "X-Model": "LLM model of the round.",
    "X-InvokedTimestamp": "UTC time the round was invoked (converted from the bot server's naive time "
                          "using --bot-tz).",
    "X-ResponseTimestamp": "UTC time the round's response arrived.",
    "X-LatencyNs": "LLM latency of the round in nanoseconds.",
    "X-ToolCalls": "JSON list of tool names requested in the round.",
    "X-Response": "The model's response text, redacted (or {len, sha256} when exported with --no-text).",
}

#: X- *values* in standard columns.
X_VALUE_DOCS: dict[str, str] = {
    "EditType X-Restore": "The edit restored the file from an earlier code state "
                          "(see X-RestoreSourceCodeStateID).",
    "EventInitiator X-Unknown": "Studio could not attribute the change to the user or a tool.",
    f"CodeStateID {EMPTY_STATE}": "No code state yet (no project, or no file event before this one); "
                                  "CodeStates/empty/ is an empty directory.",
    f"CodeStateID {UNAVAILABLE_STATE}": "The event had a code state but its history was purged or "
                                        "is unreadable; CodeStates/unavailable/ is empty.",
}

#: X- event types Studio emits (plan §1.2). Unknown X- types found in the data
#: are listed too, so the README always covers every value in the table.
X_EVENT_DOCS: dict[str, str] = {
    "X-CodeState.Baseline": "First snapshot of a project that already had files when tracking began.",
    "X-Research.ConsentGranted": "The participant granted consent (protocol version in X-Payload).",
    "X-Research.Dropped": "Events were lost (queue full, database error, no consent); count in X-Payload.",
    "X-Research.Redacted": "A file was kept out of the code states because it looked like a secret "
                           "(path only).",
    "X-Project.Rename": "A project folder was renamed (old ProjectID pseudonym in X-Payload).",
    "X-Project.Delete": "A project was deleted.",
    "X-History.Purge": "The participant deleted a project's change history.",
    "X-History.Restore": "The participant restored a file from an earlier version.",
    "X-Chat.UserMessage": "A message the participant sent to the Studio chat assistant.",
    "X-Chat.AssistantReply": "The assistant's reply to a chat message.",
    "X-Chat.ToolCall": "The assistant requested a tool (file write, shell command, …).",
    "X-Chat.ToolResult": "Result of a tool call (ParentEventID = the ToolCall).",
    "X-Chat.ToolDenied": "A tool call was refused (by the participant or a policy).",
    "X-Chat.Approval": "The participant approved or denied a gated tool call.",
    "X-Chat.Feedback": "Feedback the participant gave on a chat reply.",
    "X-Chat.Stop": "The participant stopped a chat turn.",
    "X-Chat.OpenCodeActivity": "Activity in the OpenCode chat engine (method and route only).",
    "X-Workflow.Generate": "A Pegasus workflow was generated.",
    "X-Workflow.Build": "A workflow container image build.",
    "X-Workflow.Cancel": "A workflow run was cancelled.",
    "X-Workflow.Delete": "A workflow run was deleted.",
    "X-Workflow.RunStage": "A stage of the one-button Run changed state.",
    "X-Workflow.StatusChange": "A submitted workflow's status changed.",
    "X-Workflow.Error": "A workflow operation failed.",
    "X-Bot.Request": "A request to the PegasusAI Bot (cell button).",
    "X-Bot.Response": "The PegasusAI Bot's response.",
    "X-Bot.Feedback": "Feedback on a PegasusAI Bot response.",
    "X-Editor.Open": "Editor: a file was opened.", "X-Editor.Close": "Editor: a file was closed.",
    "X-Editor.Change": "Editor: content changed (counts only).", "X-Editor.Focus": "Editor focus.",
    "X-Editor.Blur": "Editor lost focus.", "X-Editor.Paste": "Editor: a paste (length only).",
    "X-Editor.NotebookChange": "Notebook content changed (counts only).",
    "X-Terminal.Command": "A command line entered in a Studio terminal (redacted).",
}

#: Payload keys that are reported as columns, or that are internal (shadow
#: commit shas mean nothing outside the container).
_PAYLOAD_COLUMN_KEYS = frozenset({
    "X-ExecutionKind", "observed", "captured", "n_fs_events", "first_observed_ms",
    "restore_source_commit", "source_commit", "parent_commit",
})
#: Free-text payload keys; --no-text reduces them to {len, sha256}.
_TEXT_KEYS = frozenset({
    "content", "response", "result", "code", "output_tail", "line", "command", "evalue",
    "detail", "message",
})


class ExportError(Exception):
    """A usage problem (bad --out, unknown timezone, unreadable key …): exit 2."""


@dataclass
class ExportOptions:
    study: str | None = None
    participants: list[str] | None = None
    since_ms: int | None = None
    until_ms: int | None = None
    #: (collection or None, path) pairs; see botjoin.parse_spec.
    bot_jsonl: list[tuple[str | None, str]] = field(default_factory=list)
    bot_tz: str = "UTC"
    include_provenance: bool = False
    no_text: bool = False
    redact_code: bool = True
    #: Rename OUT.partial to OUT even when the leak scan failed (--allow-leaks).
    allow_leaks: bool = False
    #: README.txt contact; else STUDY_CONTACT_NAME / STUDY_CONTACT_EMAIL; else
    #: a placeholder (and a warning) — never an invented contact.
    contact_name: str | None = None
    contact_email: str | None = None
    export_key_file: str | None = None
    #: Explicit key (tests, endpoint); wins over the file/env/generated key.
    export_key: bytes | None = None
    force: bool = False
    db_path: str | None = None
    #: Override the identifier list / HOME used by redaction and the leak scan.
    identifiers: list[str] | None = None
    home: str | None = None


@dataclass
class ExportResult:
    path: str
    events: int
    code_states: int
    bot_rows: int
    leaks: list[dict[str, Any]]
    #: README.txt carries a placeholder contact (name or e-mail).
    contact_placeholder: bool = False

    @property
    def leak_scan_passed(self) -> bool:
        return not self.leaks


@dataclass(frozen=True)
class TreeEntry:
    mode: str
    kind: str
    sha: str
    name: bytes


class CodeStateReader(Protocol):
    async def tree_of(self, project_id: str, commit: str) -> str | None: ...
    async def list_tree(self, project_id: str, tree: str) -> list[TreeEntry]: ...
    async def read_blobs(self, project_id: str, shas: list[str]) -> dict[str, bytes]: ...
    async def blame(self, project_id: str, commit: str, path: str) -> list[Any]: ...


# --- research modules (A) are imported late: keeps this importable without them


def _mod(name: str) -> Any:
    return importlib.import_module(f"services.research.{name}")


# --- git-backed reader ----------------------------------------------------------


def _parse_ls_tree(out: bytes) -> list[TreeEntry]:
    entries: list[TreeEntry] = []
    for rec in out.split(b"\0"):
        if not rec:
            continue
        meta, sep, name = rec.partition(b"\t")
        parts = meta.split(b" ")
        if not sep or len(parts) != 3:
            continue
        entries.append(TreeEntry(parts[0].decode("ascii", "replace"),
                                 parts[1].decode("ascii", "replace"),
                                 parts[2].decode("ascii", "replace"), name))
    return entries


def _parse_cat_file_batch(out: bytes) -> dict[str, bytes]:
    blobs: dict[str, bytes] = {}
    i = 0
    n = len(out)
    while i < n:
        nl = out.find(b"\n", i)
        if nl < 0:
            break
        header = out[i:nl].decode("ascii", "replace").split(" ")
        i = nl + 1
        if len(header) != 3 or not header[2].isdigit():
            continue  # "<sha> missing"
        size = int(header[2])
        blobs[header[0]] = out[i:i + size]
        i += size + 1
    return blobs


class GitCodeStateReader:
    """Reads code states from the shadow repos via store.git (hardened env)."""

    async def tree_of(self, project_id: str, commit: str) -> str | None:
        if not (ct_config.valid_project_id(project_id) and _SHA_RE.match(commit or "")):
            return None
        if not store.repo_exists(project_id):
            return None
        out = await store.git(project_id, "rev-parse", "--verify", "--quiet", "--end-of-options",
                              f"{commit}^{{tree}}", check=False)
        tree = out.decode("ascii", "replace").strip()
        return tree if _SHA_RE.match(tree) else None

    async def list_tree(self, project_id: str, tree: str) -> list[TreeEntry]:
        if not _SHA_RE.match(tree or ""):
            return []
        out = await store.git(project_id, "ls-tree", "-r", "-z", "--full-tree",
                              "--end-of-options", tree)
        return _parse_ls_tree(out)

    async def read_blobs(self, project_id: str, shas: list[str]) -> dict[str, bytes]:
        wanted = [s for s in shas if _SHA_RE.match(s)]
        if not wanted:
            return {}
        out = await store.git(project_id, "cat-file", "--batch",
                              stdin=("\n".join(wanted) + "\n").encode())
        return _parse_cat_file_batch(out)

    async def blame(self, project_id: str, commit: str, path: str) -> list[Any]:
        provenance = importlib.import_module("services.research.provenance")
        return await provenance.line_provenance(project_id, commit, path)


# --- safe output writer ---------------------------------------------------------


_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)


def check_rel_name(name: str | bytes) -> str | None:
    """A tree entry / output path as a safe relative posix path, or None.

    Git itself refuses most of these in trees it builds, but a crafted object
    (mktree from a script, a fetched repo) is just bytes: nothing about where
    the data came from is trusted here.
    """
    if isinstance(name, bytes):
        try:
            name = name.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if not name or len(name.encode("utf-8")) > _MAX_PATH_BYTES:
        return None
    if _CTRL_RE.search(name) or name.startswith("/"):
        return None
    parts = name.split("/")
    for part in parts:
        if part in ("", ".", "..") or part.casefold() == ".git":
            return None
        if len(part.encode("utf-8")) > _MAX_NAME_BYTES:
            return None
    if posixpath.normpath(name) != name:
        return None
    return name


class SafeWriter:
    """Creates files strictly below ``root`` and remembers what it wrote.

    Every component is opened with O_NOFOLLOW relative to its parent's fd, so
    neither a symlink planted before the run nor one swapped in during it can
    redirect a write; files are O_EXCL, so nothing pre-existing is overwritten.
    """

    def __init__(self, root: str) -> None:
        self.root = root
        self.written: list[str] = []

    def _open_dir(self, parts: list[str]) -> int:
        fd = os.open(self.root, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC)
        try:
            for comp in parts:
                try:
                    os.mkdir(comp, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                nfd = os.open(comp, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC, dir_fd=fd)
                os.close(fd)
                fd = nfd
        except BaseException:
            os.close(fd)
            raise
        return fd

    def mkdirs(self, rel: str) -> None:
        if check_rel_name(rel) is None:
            raise ValueError("unsafe output path")
        os.close(self._open_dir(rel.split("/")))

    def write(self, rel: str, data: bytes) -> None:
        if check_rel_name(rel) is None:
            raise ValueError("unsafe output path")
        parts = rel.split("/")
        dfd = self._open_dir(parts[:-1])
        try:
            fd = os.open(parts[-1], os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC,
                         0o600, dir_fd=dfd)
        finally:
            os.close(dfd)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        self.written.append(rel)


#: The only names --force removes from a non-empty OUT.
_EXPORT_ENTRIES = ("README.txt", "DatasetMetadata.csv", "MainTable.csv", "X-Export.json",
                   "CodeStates", "LinkTables", "Resources", "X-Provenance")


def prepare_out(out_dir: str, *, force: bool) -> str:
    """Absolute OUT. Refuses a symlink, a non-directory, and a non-empty
    directory unless ``force`` (then only export entries go). A missing OUT
    is not created here: the export goes to OUT.partial first (see
    :func:`prepare_partial`), and OUT appears only once the scan passed."""
    if not out_dir:
        raise ExportError("--out is required")
    out = os.path.abspath(out_dir)
    try:
        st = os.lstat(out)
    except FileNotFoundError:
        parent = os.path.dirname(out)
        if not os.path.isdir(parent):
            raise ExportError("parent of --out does not exist")
        return out
    if _stat.S_ISLNK(st.st_mode) or not _stat.S_ISDIR(st.st_mode):
        raise ExportError("--out exists and is not a directory")
    existing = os.listdir(out)
    if existing and not force:
        raise ExportError("--out is not empty (use --force to replace a previous export)")
    if existing:
        for name in _EXPORT_ENTRIES:
            p = os.path.join(out, name)
            try:
                st = os.lstat(p)
            except FileNotFoundError:
                continue
            if _stat.S_ISDIR(st.st_mode):
                shutil.rmtree(p)   # never follows symlinks inside
            else:
                os.unlink(p)
        leftover = [n for n in os.listdir(out) if n not in _EXPORT_ENTRIES]
        if leftover:
            log.info("research_export_out_has_other_files", count=len(leftover))
    return out


PARTIAL_SUFFIX = ".partial"


def prepare_partial(out: str, *, force: bool) -> str:
    """A fresh, empty 0700 ``OUT.partial`` to write into.

    One left by an earlier failed export (leak scan, crash) is replaced only
    with ``force``, like OUT itself: it may be the only copy someone is
    inspecting. Never follows a symlink there."""
    partial = out + PARTIAL_SUFFIX
    try:
        st = os.lstat(partial)
    except FileNotFoundError:
        os.mkdir(partial, 0o700)
        return partial
    if _stat.S_ISLNK(st.st_mode) or not _stat.S_ISDIR(st.st_mode):
        raise ExportError("--out.partial exists and is not a directory")
    if os.listdir(partial):
        if not force:
            raise ExportError("a failed export is left at --out.partial (use --force to replace it)")
        shutil.rmtree(partial)   # never follows symlinks inside
        os.mkdir(partial, 0o700)
    return partial


def promote_partial(partial: str, out: str) -> None:
    """Move a passed export from OUT.partial to OUT. OUT is missing or empty
    (a plain rename), or a --force target still holding unrelated files (then
    the export's own entries move in one by one; prepare_out cleared them)."""
    try:
        existing = os.listdir(out)
    except FileNotFoundError:
        os.rename(partial, out)
        return
    if not existing:
        os.rmdir(out)
        os.rename(partial, out)
        return
    for name in os.listdir(partial):
        os.rename(os.path.join(partial, name), os.path.join(out, name))
    os.rmdir(partial)


# --- helpers ----------------------------------------------------------------------


def _fmt_ms(ms: Any) -> str:
    try:
        return botjoin.fmt_utc(datetime.fromtimestamp(int(ms) / 1000.0, tz=timezone.utc))
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _csv_bytes(columns: Iterable[str], rows: Iterable[dict[str, Any]]) -> bytes:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=list(columns), extrasaction="ignore")
    w.writeheader()
    for row in rows:
        w.writerow({k: ("" if v is None else v) for k, v in row.items()})
    return buf.getvalue().encode("utf-8")


def _studio_version() -> str:
    """main.__version__ without importing main (which builds the whole app)."""
    try:
        here = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        with open(os.path.join(here, "main.py"), encoding="utf-8") as fh:
            m = re.search(r'^__version__\s*=\s*"([^"]+)"', fh.read(), re.M)
        return m.group(1) if m else "unknown"
    except OSError:
        return "unknown"


def _tool_label(s: Any) -> str:
    return re.sub(r"[;\x00-\x1f\x7f]", " ", str(s or "")).strip()[:120]


def tool_instances(ev: dict[str, Any], payload: dict[str, Any], version: str) -> str:
    tools = [f"Studio {version}"]
    actor = ev.get("actor") or ""
    provider, model = _tool_label(payload.get("provider")), _tool_label(payload.get("model"))
    if actor == "ai:pegasus-chat":
        suffix = f" {provider}/{model}" if provider or model else ""
        tools.append(f"PegasusAI Chat (builtin){suffix}")
    elif actor == "ai:opencode":
        tools.append("OpenCode")
    elif actor == "ai:pegasus-bot":
        tools.append(f"PegasusAI Bot {model}".strip())
    elif actor.startswith("ai:"):
        tools.append(f"{_tool_label(actor[3:])} CLI")
    if payload.get("X-ExecutionKind") == "notebook-cell":
        tools.append("JupyterLab")
    return ";".join(tools)


def load_export_key(options: ExportOptions) -> bytes:
    """--export-key-file, else STUDY_EXPORT_KEY, else a generated 0600
    research_root()/export.key. Shared across containers, it makes the same
    person/project map to the same pseudonym in every export."""
    if options.export_key:
        return options.export_key
    if options.export_key_file:
        try:
            with open(options.export_key_file, "rb") as fh:
                key = fh.read().strip()
        except OSError as exc:
            raise ExportError("cannot read --export-key-file") from exc
        if len(key) < 16:
            raise ExportError("export key is too short (need >= 16 bytes)")
        return key
    env = os.environ.get("STUDY_EXPORT_KEY", "")
    if env:
        return env.encode("utf-8")
    rconfig = _mod("config")
    root = rconfig.ensure_root() if hasattr(rconfig, "ensure_root") else rconfig.research_root()
    path = os.path.join(root, "export.key")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW, 0o600)
    except FileExistsError:
        with open(path, "rb") as fh:
            key = fh.read().strip()
        if key:
            return key
        raise ExportError("export.key is empty")
    key = secrets.token_hex(32).encode()
    with os.fdopen(fd, "wb") as fh:
        fh.write(key)
    return key


# --- the export -----------------------------------------------------------------


def _filter_events(evs: Iterable[dict[str, Any]], options: ExportOptions) -> list[dict[str, Any]]:
    wanted = set(options.participants or [])
    out = []
    for ev in evs:
        if wanted and ev.get("participant_id") not in wanted:
            continue
        if options.study and ev.get("study_id") != options.study:
            continue
        ts = int(ev.get("ts_ms") or 0)
        if options.since_ms is not None and ts < options.since_ms:
            continue
        if options.until_ms is not None and ts > options.until_ms:
            continue
        out.append(ev)
    return out


def _payload_of(ev: dict[str, Any]) -> dict[str, Any]:
    p = ev.get("payload")
    if isinstance(p, str):
        try:
            p = json.loads(p)
        except ValueError:
            p = {"_unparseable": True}
    return dict(p) if isinstance(p, dict) else {}


def _csid(tree: str) -> str:
    return f"{tree[:2]}/{tree}"


#: Characters a project folder name may contain (ct_config.PROJECT_ID_RE): a
#: raw project id is replaced only where it is a whole name, so "lab1" goes in
#: "~/workflows/lab1/x.py" and "lab1/util.py" but not in "lab10" or "lab1.py".
#: A trailing "." still counts as a boundary when no name character follows
#: ("…in lab1.").
_PID_CHARS = "A-Za-z0-9_.-"


def _project_re(pids: Iterable[str]) -> re.Pattern[str] | None:
    alts = "|".join(re.escape(p) for p in sorted(set(pids), key=len, reverse=True) if p)
    if not alts:
        return None
    return re.compile(rf"(?<![{_PID_CHARS}])(?:{alts})(?![A-Za-z0-9_-]|\.[A-Za-z0-9_-])")


_CONTACT_NAME_PLACEHOLDER = "<PLACEHOLDER: contact name>"
_CONTACT_EMAIL_PLACEHOLDER = "<PLACEHOLDER: contact email>"


def _contact_value(explicit: str | None, env_name: str) -> str | None:
    raw = explicit if explicit is not None else os.environ.get(env_name)
    value = _CTRL_RE.sub(" ", raw or "").strip()[:200]
    return value or None


class _Exporter:
    def __init__(self, out: str, options: ExportOptions, reader: CodeStateReader) -> None:
        self.out = out
        self.options = options
        self.reader = reader
        self.writer = SafeWriter(out)
        self.redact = _mod("redact")
        self.identity = _mod("identity")
        self.key = load_export_key(options)
        if options.identifiers is not None:
            self.identifiers = list(options.identifiers)
        else:
            try:
                self.identifiers = sorted(self.identity.raw_identifiers())
            except Exception:  # noqa: BLE001 — the scan then relies on patterns only
                self.identifiers = []
        self.home = options.home if options.home is not None else os.environ.get("HOME", "")
        self.leaks: list[dict[str, Any]] = []
        self.skipped: list[dict[str, str]] = []
        self.redacted: list[dict[str, str]] = []
        self.tree_cache: dict[tuple[str, str], str | None] = {}
        self.missing_code_states = 0
        self.version = _studio_version()
        self.project_re: re.Pattern[str] | None = None
        self.contact_name = _contact_value(options.contact_name, "STUDY_CONTACT_NAME")
        self.contact_email = _contact_value(options.contact_email, "STUDY_CONTACT_EMAIL")

    # ids --------------------------------------------------------------------------
    def P(self, prefix: str, kind: str, value: str, n: int = 16) -> str:
        return self.identity.pseudonym(prefix, kind, value, self.key, n)

    def subject(self, participant_id: str | None) -> str:
        if not participant_id or participant_id == "UNKNOWN":
            return "UNKNOWN"
        return self.P("s_", "subject", participant_id)

    def project(self, project_id: str | None) -> str:
        return self.P("proj_", "project", project_id, 12) if project_id else ""

    def scrub_projects(self, s: str) -> str:
        """Every raw project id in ``s`` → its ProjectID pseudonym: the
        folder name is as identifying in a tool result or a path as in the
        ProjectID column."""
        if self.project_re is None or not s:
            return s
        return self.project_re.sub(lambda m: self.project(m.group(0)), s)

    def scrub_projects_in(self, obj: Any, depth: int = 0) -> Any:
        if isinstance(obj, str):
            return self.scrub_projects(obj)
        if depth >= 16:
            return obj   # redact.payload cuts deeper levels anyway
        if isinstance(obj, dict):
            return {(self.scrub_projects(k) if isinstance(k, str) else k):
                    self.scrub_projects_in(v, depth + 1) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [self.scrub_projects_in(v, depth + 1) for v in obj]
        return obj

    def name(self, rel: str) -> str:
        """A project-relative file name as exported: identifiers → <user>,
        exactly as events._finalise stores path/dest_path."""
        return self.redact.rewrite_identifiers(rel, self.identifiers)

    # text -------------------------------------------------------------------------
    def text(self, s: str) -> str:
        return self.redact.text(self.scrub_projects(s), identifiers=self.identifiers)

    def text_or_digest(self, s: str) -> str:
        if self.options.no_text:
            return json.dumps(self.redact.digest(s), sort_keys=True)
        return self.text(s)

    def redact_code(self, data: bytes) -> bytes:
        """Redact a UTF-8 file in place, keeping every line where it was."""
        try:
            s = data.decode("utf-8")
        except UnicodeDecodeError:
            return data   # binary: the leak scan still sees it
        cap = len(data) + 1
        red = self.redact.text(s, max_bytes=cap, identifiers=self.identifiers)
        if red.count("\n") != s.count("\n"):
            # A multi-line pattern collapsed lines: redact line by line so
            # provenance/line numbers still line up with the original.
            red = "".join(self.redact.text(line, max_bytes=cap, identifiers=self.identifiers)
                          for line in s.splitlines(keepends=True))
        return red.encode("utf-8")

    # write + scan -----------------------------------------------------------------
    def write(self, rel: str, data: bytes) -> None:
        self.writer.write(rel, data)
        self.scan(rel, data)

    def scan(self, rel: str, data: bytes) -> None:
        try:
            body = data.decode("utf-8", "replace")
            if rel == "README.txt" and self.contact_email:
                # The operator's own contact address is the one e-mail that
                # belongs in the dataset.
                body = body.replace(self.contact_email, "")
            hits = list(self.redact.find_leaks(body, self.identifiers, self.home))
            hits += list(self.redact.find_leaks(rel, self.identifiers, self.home))
        except Exception as exc:  # noqa: BLE001 — a scan that cannot run is a failed scan
            log.warning("research_export_scan_failed", error=type(exc).__name__)
            hits = ["scan-error"]
        if hits:
            # Never the matched text: only where, and how many.
            self.leaks.append({"file": rel, "count": len(hits)})

    # code states ------------------------------------------------------------------
    async def tree_of(self, pid: str | None, commit: str | None) -> str | None:
        if not pid or not commit or not ct_config.valid_project_id(pid) or not _SHA_RE.match(commit):
            return None
        key = (pid, commit)
        if key not in self.tree_cache:
            try:
                self.tree_cache[key] = await self.reader.tree_of(pid, commit)
            except Exception as exc:  # noqa: BLE001 — a lost repo is a missing state, not a failed export
                log.warning("research_export_tree_failed", error=type(exc).__name__)
                self.tree_cache[key] = None
        tree = self.tree_cache[key]
        return tree if tree and _SHA_RE.match(tree) else None

    def _export_ignored(self, rel: str) -> bool:
        if ct_config.is_ignored(rel):
            return True
        # Research globs apply only while research timing is on in the API
        # process; the export always applies them.
        globs = getattr(ct_config, "RESEARCH_GLOBS", ())
        if globs:
            import fnmatch

            return any(fnmatch.fnmatch(part, g) for part in rel.split("/") for g in globs)
        return False

    async def write_code_state(self, pid: str, tree: str) -> list[tuple[str, str]]:
        """Write CodeStates/<t[:2]>/<t>/…; returns the text files written as
        (path in the git tree, exported name)."""
        base = f"CodeStates/{_csid(tree)}"
        self.writer.mkdirs(base)
        entries = await self.reader.list_tree(pid, tree)
        todo: list[tuple[str, str, TreeEntry]] = []
        for e in entries:
            rel = check_rel_name(e.name)
            if rel is None:
                self.skipped.append({"code_state": _csid(tree), "path": "<unsafe name>",
                                     "reason": "unsafe-name"})
                continue
            # The exported name, validated again: the rewrite must not be
            # able to produce a name the checks above would have refused.
            shown = check_rel_name(self.name(rel))
            if shown is None:
                self.skipped.append({"code_state": _csid(tree), "path": "<unsafe name>",
                                     "reason": "unsafe-name"})
                continue
            if e.mode == "120000":
                self.skipped.append({"code_state": _csid(tree), "path": shown, "reason": "symlink"})
                continue
            if e.mode == "160000" or e.kind == "commit":
                self.skipped.append({"code_state": _csid(tree), "path": shown, "reason": "gitlink"})
                continue
            if e.kind != "blob" or e.mode not in ("100644", "100755") or not _SHA_RE.match(e.sha):
                self.skipped.append({"code_state": _csid(tree), "path": shown, "reason": "not-a-file"})
                continue
            # Ignore rules see the real name: "<user>" must not hide a ".env".
            if self._export_ignored(rel):
                self.redacted.append({"code_state": _csid(tree), "path": shown,
                                      "reason": "secret-name"})
                continue
            todo.append((rel, shown, e))
        texts: list[tuple[str, str]] = []
        for i in range(0, len(todo), _BLOB_CHUNK):
            chunk = todo[i:i + _BLOB_CHUNK]
            blobs = await self.reader.read_blobs(pid, sorted({e.sha for _, _, e in chunk}))
            for rel, shown, e in chunk:
                data = blobs.get(e.sha)
                if data is None:
                    self.skipped.append({"code_state": _csid(tree), "path": shown,
                                         "reason": "missing-blob"})
                    continue
                if self.redact.has_high_confidence_secret(data):
                    self.redacted.append({"code_state": _csid(tree), "path": shown,
                                          "reason": "secret-content"})
                    continue
                if self.options.redact_code:
                    data = self.redact_code(data)
                try:
                    self.write(f"{base}/{shown}", data)
                except (OSError, ValueError) as exc:
                    # O_EXCL hit (a crafted tree with a duplicate, or two
                    # names the identifier rewrite made equal) or a name the
                    # OS refuses: skip the file, keep the export.
                    self.skipped.append({"code_state": _csid(tree), "path": shown,
                                         "reason": f"write-failed:{type(exc).__name__}"})
                    continue
                if len(data) <= _PROV_MAX_BYTES:
                    try:
                        data.decode("utf-8")
                        texts.append((rel, shown))
                    except UnicodeDecodeError:
                        pass
        return texts

    # main table -------------------------------------------------------------------
    def clean_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        p = {k: v for k, v in payload.items() if k not in _PAYLOAD_COLUMN_KEYS}
        if isinstance(p.get("old_project_id"), str):
            p["old_project_id"] = self.project(p["old_project_id"])
        if self.options.no_text:
            for k in list(p):
                if k in _TEXT_KEYS and isinstance(p[k], str):
                    p[k] = self.redact.digest(p[k])
        try:
            return self.redact.payload(self.scrub_projects_in(p))
        except Exception:  # noqa: BLE001 — never export an unredacted payload
            return {"_unredactable": True}

    async def run(self, events: list[dict[str, Any]]) -> ExportResult:
        opts = self.options
        events.sort(key=lambda e: (str(e.get("participant_id") or ""), int(e.get("ts_ms") or 0),
                                   int(e.get("seq") or 0)))
        exported_ids = {e.get("event_id") for e in events if e.get("event_id")}
        raw_pids = {e.get("project_id") for e in events if isinstance(e.get("project_id"), str)}
        for e in events:
            old = _payload_of(e).get("old_project_id")
            if isinstance(old, str):
                raw_pids.add(old)
        self.project_re = _project_re(p for p in raw_pids if p)

        self.writer.mkdirs(f"CodeStates/{EMPTY_STATE}")
        states: dict[str, str] = {}               # tree -> project to read it from
        last_state: dict[tuple[str, str], str] = {}
        final_commit: dict[str, tuple[int, int, str, str]] = {}  # pid -> (ts, seq, commit, tree)
        order: dict[str, int] = {}
        rows: list[dict[str, Any]] = []
        used_unavailable = False
        event_types: set[str] = set()

        for ev in events:
            payload = _payload_of(ev)
            pid_raw = ev.get("project_id") or None
            pid_ok = pid_raw if pid_raw and ct_config.valid_project_id(pid_raw) else None
            subj = self.subject(ev.get("participant_id"))
            order[subj] = order.get(subj, 0) + 1
            etype = str(ev.get("event_type") or "")
            event_types.add(etype)

            commit = ev.get("code_state_id")
            if commit:
                tree = ev.get("tree_sha")
                tree = tree if isinstance(tree, str) and _SHA_RE.match(tree) else None
                if tree is None:
                    tree = await self.tree_of(pid_ok, commit)
                if tree and pid_ok:
                    csid = _csid(tree)
                    states.setdefault(tree, pid_ok)
                    key = (int(ev.get("ts_ms") or 0), int(ev.get("seq") or 0))
                    prev = final_commit.get(pid_ok)
                    if prev is None or key >= prev[:2]:
                        final_commit[pid_ok] = (key[0], key[1], commit, tree)
                else:
                    csid = UNAVAILABLE_STATE
                    used_unavailable = True
                    self.missing_code_states += 1
                if pid_raw:
                    last_state[(subj, pid_raw)] = csid
            elif pid_raw:
                csid = last_state.get((subj, pid_raw), EMPTY_STATE)
            else:
                csid = EMPTY_STATE

            restore_csid = ""
            src = payload.get("restore_source_commit") or payload.get("source_commit")
            if isinstance(src, str) and pid_ok:
                rtree = await self.tree_of(pid_ok, src)
                if rtree:
                    states.setdefault(rtree, pid_ok)
                    restore_csid = _csid(rtree)

            compile_data = ""
            if etype == "Compile" and isinstance(payload.get("output_tail"), str):
                compile_data = self.text_or_digest(payload["output_tail"])

            exec_result = ev.get("execution_result") or ""
            if exec_result == "X-Aborted":
                # ProgSnap2's ExecutionResult is a closed enum (Success,
                # Timeout, Error, TestFailed; no X- extension). events.db keeps
                # X-Aborted; the export says Error and keeps the detail.
                exec_result = "Error"
                payload.setdefault("status", "aborted")

            req = botjoin.sanitise_id(ev.get("request_id"))
            conv = botjoin.sanitise_id(ev.get("conversation_id"))
            parent = ev.get("parent_event_id")
            observed = payload.get("observed")
            captured = payload.get("captured")
            rows.append({
                "EventType": etype,
                "EventID": ev.get("event_id") or "",
                "Order": order[subj],
                "SubjectID": subj,
                "ToolInstances": tool_instances(ev, payload, self.version),
                "CodeStateID": csid,
                # Same rewrite as the CodeStates file names (events written
                # before _finalise applied it still hold the raw name).
                "CodeStateSection": self.name(ev["path"]) if ev.get("path") else "",
                "DestinationCodeStateSection": self.name(ev["dest_path"]) if ev.get("dest_path") else "",
                "ServerTimestamp": _fmt_ms(ev.get("ts_ms")),
                "ServerTimezone": "+0000",
                "ClientTimestamp": _fmt_ms(ev["client_ts_ms"]) if ev.get("client_ts_ms") else "",
                "ClientTimezone": "+0000" if ev.get("client_ts_ms") else "",
                "SessionID": ev.get("session_id") or "",
                "ProjectID": self.project(pid_raw),
                "ParentEventID": parent if parent in exported_ids else "",
                "EventInitiator": ev.get("initiator") or "",
                "EditType": ev.get("edit_type") or "",
                "CompileResult": ev.get("compile_result") or "",
                "CompileMessageType": ev.get("compile_message_type") or "",
                "CompileMessageData": compile_data,
                "ExecutionID": ev.get("execution_id") or "",
                "ExecutionResult": exec_result,
                "X-Source": ev.get("source") or "",
                "X-Actor": ev.get("actor") or "",
                "X-ActorSource": ev.get("actor_source") or "",
                "X-RequestID": self.P("req_", "request", req) if req else "",
                "X-ConversationID": self.P("conv_", "conversation", conv) if conv else "",
                "X-ExecutionKind": payload.get("X-ExecutionKind") or "",
                "X-Observed": "" if observed is None else ("true" if observed else "false"),
                "X-Captured": "" if captured is None else ("true" if captured else "false"),
                "X-FsEventCount": payload.get("n_fs_events") if payload.get("n_fs_events") is not None else "",
                "X-ObservedFirstTimestamp": _fmt_ms(payload["first_observed_ms"])
                if payload.get("first_observed_ms") else "",
                "X-RestoreSourceCodeStateID": restore_csid,
                "X-EmittedTimestamp": _fmt_ms(ev.get("emitted_ms")) if ev.get("emitted_ms") else "",
                "X-StudyID": ev.get("study_id") or "",
                "X-Payload": "",
                "_payload": payload,
            })

        for row in rows:
            cleaned = self.clean_payload(row.pop("_payload"))
            row["X-Payload"] = json.dumps(cleaned, sort_keys=True, ensure_ascii=False) if cleaned else ""
        if used_unavailable:
            self.writer.mkdirs(f"CodeStates/{UNAVAILABLE_STATE}")

        # Code states, deduplicated by tree.
        texts_by_tree: dict[str, list[tuple[str, str]]] = {}
        for tree in sorted(states):
            try:
                texts_by_tree[tree] = await self.write_code_state(states[tree], tree)
            except Exception as exc:  # noqa: BLE001 — one unreadable tree must not sink the export
                log.warning("research_export_code_state_failed", error=type(exc).__name__)
                self.skipped.append({"code_state": _csid(tree), "path": "", "reason": "unreadable-tree"})

        # Bot join.
        bot_rows = 0
        bot_stats: dict[str, Any] = {}
        x_columns: set[str] = {c for c in MAIN_COLUMNS if c.startswith("X-")}
        if opts.bot_jsonl:
            try:
                tz = botjoin.resolve_tz(opts.bot_tz)
            except ValueError as exc:
                raise ExportError(str(exc)) from exc
            stats = botjoin.LoadStats()
            docs: list[botjoin.BotDoc] = []
            for coll, path in opts.bot_jsonl:
                try:
                    docs.extend(botjoin.iter_jsonl(path, coll, stats))
                except OSError as exc:
                    raise ExportError("cannot read a --bot-jsonl file") from exc
            request_ids = {r for r in (botjoin.sanitise_id(e.get("request_id")) for e in events) if r}
            joined = botjoin.join(docs, request_ids, pseudo=self.P, tz=tz,
                                  response_text=self.text_or_digest)
            # ProgSnap2 names a link table after its key column minus "ID":
            # X-RequestID → X-Request.csv.
            self.write("LinkTables/X-Request.csv", _csv_bytes(botjoin.LINK_COLUMNS, joined.link_rows))
            self.write("Resources/X-BotRounds.csv", _csv_bytes(botjoin.ROUND_COLUMNS, joined.round_rows))
            x_columns |= set(botjoin.LINK_COLUMNS) | set(botjoin.ROUND_COLUMNS)
            bot_rows = len(joined.round_rows) + len(joined.link_rows)
            bot_stats = {
                "lines": stats.lines, "bad_lines": stats.bad_lines,
                "unknown_shape": stats.unknown_shape, "by_collection": stats.by_collection,
                "kept_docs": joined.kept_docs, "dropped_foreign": joined.dropped_foreign,
                "dropped_no_request_id": joined.dropped_no_id,
                "requests": len(joined.link_rows), "rounds": len(joined.round_rows),
            }

        # Provenance of each project's final code state.
        prov_files = 0
        if opts.include_provenance:
            x_columns |= set(PROVENANCE_COLUMNS)
            # Keyed on exported names: event paths and git paths differ when
            # a name held an identifier.
            id_by_commit_path = {
                (e.get("code_state_id"), self.name(e.get("dest_path") or e.get("path") or "")):
                e.get("event_id")
                for e in events if e.get("code_state_id")
            }
            for pid in sorted(final_commit):
                _ts, _seq, commit, tree = final_commit[pid]
                for rel, shown in texts_by_tree.get(tree, [])[:_PROV_MAX_FILES]:
                    try:
                        lines = await self.reader.blame(pid, commit, rel)
                    except Exception as exc:  # noqa: BLE001 — provenance is optional per file
                        log.info("research_export_blame_skipped", error=type(exc).__name__)
                        continue
                    prow = []
                    for ln in lines:
                        otree = await self.tree_of(pid, ln.commit)
                        ocsid = _csid(otree) if otree and otree in states else ""
                        oev = ln.event_id or id_by_commit_path.get(
                            (ln.commit, self.name(getattr(ln, "origin_path", None) or rel)))
                        sess = botjoin.sanitise_id(ln.session_id)
                        prow.append({
                            "X-Line": ln.line_no,
                            "X-OriginCodeStateID": ocsid,
                            "X-OriginEventID": oev if oev in exported_ids else "",
                            "X-Actor": ln.actor,
                            "X-ActorSource": ln.actor_source,
                            "X-RequestID": self.P("req_", "request", sess)
                            if sess and ln.actor == "ai:pegasus-chat" else "",
                            "X-ObservedTimestamp": _fmt_ms(ln.observed_ms) if ln.observed_ms else "",
                        })
                    try:
                        self.write(f"X-Provenance/{_csid(tree)}/{shown}.csv",
                                   _csv_bytes(PROVENANCE_COLUMNS, prow))
                        prov_files += 1
                    except (OSError, ValueError):
                        continue

        self.write("MainTable.csv", _csv_bytes(MAIN_COLUMNS, rows))
        studies = sorted({str(e.get("study_id")) for e in events if e.get("study_id")})
        study = opts.study or ";".join(studies)
        exported_at = botjoin.fmt_utc(datetime.now(timezone.utc))
        meta = [
            ("Version", PROGSNAP_VERSION),
            ("IsEventOrderingConsistent", "true"),
            ("EventOrderScope", "Restricted"),
            ("EventOrderScopeColumns", "SubjectID"),
            ("CodeStateRepresentation", "Directory"),
            ("X-StudyID", study),
            ("X-ResearchSchemaVersion", RESEARCH_SCHEMA_VERSION),
            ("X-ExportedAt", exported_at),
        ]
        self.write("DatasetMetadata.csv",
                   _csv_bytes(("Property", "Value"), ({"Property": k, "Value": v} for k, v in meta)))
        contact_placeholder = not (self.contact_name and self.contact_email)
        if contact_placeholder:
            log.warning("research_export_contact_placeholder",
                        hint="set --contact-name/--contact-email or STUDY_CONTACT_NAME/STUDY_CONTACT_EMAIL")
        self.write("README.txt", render_readme(
            x_columns, event_types, study, exported_at,
            contact_name=self.contact_name, contact_email=self.contact_email,
        ).encode("utf-8"))

        summary = {
            "format": "ProgSnap2", "progsnap2_version": PROGSNAP_VERSION,
            "research_schema_version": RESEARCH_SCHEMA_VERSION, "exported_at": exported_at,
            "study": study, "events": len(rows), "subjects": len(order),
            "code_states": len(states), "missing_code_states": self.missing_code_states,
            "provenance_files": prov_files, "bot": bot_stats,
            "options": {"no_text": opts.no_text, "redact_code": opts.redact_code,
                        "include_provenance": opts.include_provenance, "bot_tz": opts.bot_tz,
                        "bot_files": len(opts.bot_jsonl)},
            "skipped": self.skipped, "redacted": self.redacted,
            "leak_scan": {"passed": not self.leaks, "files": list(self.leaks)},
        }
        self.write("X-Export.json", json.dumps(summary, indent=2, sort_keys=True).encode("utf-8"))
        log.info("research_export_written", events=len(rows), code_states=len(states),
                 bot_rows=bot_rows, leaks=len(self.leaks))
        return ExportResult(self.out, len(rows), len(states), bot_rows, list(self.leaks),
                            contact_placeholder=contact_placeholder)


def render_readme(x_columns: Iterable[str], event_types: Iterable[str], study: str,
                  exported_at: str, *, contact_name: str | None = None,
                  contact_email: str | None = None) -> str:
    lines = [
        "Studio change-tracking research export (ProgSnap2)",
        "==================================================",
        "",
        f"Study: {study or '<PLACEHOLDER: study id>'}",
        f"Exported: {exported_at} (UTC)",
        f"Contact: {contact_name or _CONTACT_NAME_PLACEHOLDER} "
        f"{contact_email or _CONTACT_EMAIL_PLACEHOLDER}",
        "IRB protocol: <PLACEHOLDER: IRB protocol id>",
        "",
        "Format",
        "------",
        "ProgSnap2 (spec v8). MainTable.csv is one row per event; DatasetMetadata.csv holds the",
        "dataset properties; code states use the Directory representation: CodeStates/<CodeStateID>/",
        "holds the project's files after the event. CodeStateIDs are '<tree[:2]>/<tree>' (a",
        "content hash of the project's files), so identical states share one directory.",
        "Events without their own code state carry the CodeStateID of the latest earlier event",
        "of the same subject and project, or 'empty'.",
        "Order is a dense rank over (ServerTimestamp, insertion sequence) within each SubjectID",
        "(EventOrderScope=Restricted, EventOrderScopeColumns=SubjectID). Timestamps are UTC.",
        "File events carry the time the change was OBSERVED on disk; they are logged after the",
        "change is committed, so X-EmittedTimestamp is later. Within one save batch, a change",
        "attributed to one actor may share a code state with a slightly later change by another.",
        "",
        "Privacy",
        "-------",
        "SubjectID (s_…), ProjectID (proj_…), X-RequestID (req_…), X-ConversationID (conv_…) and",
        "X-BotDocID (bdoc_…) are keyed HMAC pseudonyms; the key is not part of this export.",
        "Text was redacted for secrets, e-mail and IP addresses, home-directory paths and the",
        "participant's user names. Code-state files were redacted in place (line numbers kept);",
        "files that looked like credentials were left out (listed in X-Export.json). Bot server",
        "user names, prompts, cell sources, outputs and tool arguments are never exported.",
        "Residual risk: a file or folder name chosen by the participant may still identify them.",
        "",
        "X- columns",
        "----------",
    ]
    for col in sorted(x_columns):
        lines.append(f"{col}: {X_COLUMN_DOCS.get(col, 'Studio-specific column (see SPEC.md).')}")
    lines += ["", "X- values in standard columns", "-----------------------------"]
    for k in sorted(X_VALUE_DOCS):
        lines.append(f"{k}: {X_VALUE_DOCS[k]}")
    lines += ["", "X- event types", "--------------"]
    seen = sorted(set(X_EVENT_DOCS) | {t for t in event_types if t.startswith("X-")})
    for t in seen:
        lines.append(f"{t}: {X_EVENT_DOCS.get(t, 'Studio-specific event (see SPEC.md).')}")
    lines += [
        "",
        "Other files",
        "-----------",
        "X-Export.json: export summary (counts, files skipped or left out, leak-scan result).",
        "LinkTables/X-Request.csv: one row per X-RequestID joined from the PegasusAI Bot server.",
        "Resources/X-BotRounds.csv: one row per bot server LLM round.",
        "X-Provenance/<CodeStateID>/<path>.csv: who wrote each line of each project's final code state.",
        "",
    ]
    return "\n".join(lines)


async def run_async(
    out_dir: str,
    *,
    options: ExportOptions,
    events: Iterable[dict[str, Any]] | None = None,
    reader: CodeStateReader | None = None,
) -> ExportResult:
    """Write an export to ``out_dir``. ``events`` defaults to the event log
    (``events.iter_events``); ``reader`` to the shadow repos."""
    if events is None:
        events_mod = _mod("events")
        events = events_mod.iter_events(since_ms=options.since_ms, until_ms=options.until_ms,
                                        db_path=options.db_path)
    evs = _filter_events(events, options)
    out = prepare_out(out_dir, force=options.force)
    partial = prepare_partial(out, force=options.force)
    exporter = _Exporter(partial, options, reader or GitCodeStateReader())
    result = await exporter.run(evs)
    if result.leaks and not options.allow_leaks:
        # Left as OUT.partial: inspectable, but never where a dataset is
        # expected. result.path says where it is.
        log.warning("research_export_left_partial", leaks=len(result.leaks))
        return result
    promote_partial(partial, out)
    result.path = out
    return result


def run(
    out_dir: str,
    *,
    options: ExportOptions,
    events: Iterable[dict[str, Any]] | None = None,
    reader: CodeStateReader | None = None,
) -> ExportResult:
    """Synchronous entry (CLI; the endpoint calls it in a worker thread)."""
    return asyncio.run(run_async(out_dir, options=options, events=events, reader=reader))
