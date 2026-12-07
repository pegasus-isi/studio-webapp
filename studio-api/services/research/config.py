"""Research-mode flags, paths and tokens.

Read on every call, like change_tracking.config: tests (and launchers) point
HOME somewhere else after the modules are imported.

An empty environment variable counts as unset everywhere here: compose files
pass ``STUDY_SALT: ""`` when the operator left it blank, and an empty salt or
an empty participant id must never be used as if it were a value.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets

ENV_FLAG = "STUDIO_RESEARCH_MODE"

DEFAULT_SOURCES = frozenset({"files", "chat", "workflows", "notebook", "bot"})
#: Off by default: they need their own flag on top of STUDIO_RESEARCH_SOURCES.
OPT_IN_SOURCES = {
    "editor": "STUDIO_RESEARCH_EDITOR_EVENTS",
    "terminal": "STUDIO_RESEARCH_TERMINAL_EVENTS",
}


def env(name: str) -> str | None:
    """The variable's value, or None when unset or empty/blank."""
    value = os.environ.get(name)
    if value is None or not value.strip():
        return None
    return value


def _env_float(name: str, default: float, *, allow_zero: bool = False) -> float:
    raw = env(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if value != value or value in (float("inf"), float("-inf")):
        return default
    if value > 0 or (allow_zero and value == 0):
        return value
    return default


def _env_int(name: str, default: int) -> int:
    return int(_env_float(name, float(default)))


def research_mode() -> bool:
    return env(ENV_FLAG) == "1"


def sources() -> frozenset[str]:
    raw = env("STUDIO_RESEARCH_SOURCES")
    if raw is None:
        return DEFAULT_SOURCES
    return frozenset(s.strip() for s in raw.split(",") if s.strip())


def source_enabled(name: str) -> bool:
    if name == "system":
        return True
    flag = OPT_IN_SOURCES.get(name)
    if flag is not None:
        return env(flag) == "1"
    return name in sources()


def study_id() -> str:
    return (env("STUDY_ID") or "default").strip()[:128]


def research_root() -> str:
    home = env("HOME") or "/tmp"
    return os.path.join(home, ".studio", "research")


def ensure_root() -> str:
    root = research_root()
    os.makedirs(root, mode=0o700, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    return root


def events_db_path() -> str:
    return os.path.join(research_root(), "events.db")


def exports_dir() -> str:
    return os.path.join(research_root(), "exports")


def inbox_dir() -> str:
    return os.path.join(research_root(), "inbox")


def quiet_s() -> float:
    """Debounce for a project's batch in research timing: one code state
    per save, not per 1.5 s of activity."""
    return _env_float("STUDIO_RESEARCH_QUIET_S", 0.25)


def attribution_grace_s() -> float:
    """How long after a batch's last event its attribution is resolved: the
    Jupyter save hook's claim arrives up to ~1 s after the save. 0 allowed
    (tests use it to show the grace matters)."""
    return _env_float("STUDIO_RESEARCH_ATTRIBUTION_GRACE_S", 1.5, allow_zero=True)


def capture_text() -> bool:
    return env("STUDIO_RESEARCH_CAPTURE_TEXT") != "0"


def max_field_bytes() -> int:
    return _env_int("STUDIO_RESEARCH_MAX_FIELD_BYTES", 65536)


def max_payload_bytes() -> int:
    return _env_int("STUDIO_RESEARCH_MAX_PAYLOAD_BYTES", 262144)


def queue_max() -> int:
    return _env_int("STUDIO_RESEARCH_QUEUE_MAX", 10000)


def capture_max_files() -> int:
    """A sealed batch with more paths than this is not snapshotted (an
    untar, a clone): it falls back to v1's commit-time disk staging."""
    return _env_int("STUDIO_RESEARCH_CAPTURE_MAX_FILES", 32)


def capture_budget_bytes() -> int:
    """Bytes held in memory across sealed-but-uncommitted batches."""
    return _env_int("STUDIO_RESEARCH_CAPTURE_MAX_BYTES", 256 * 1024 * 1024)


def _token_file(name: str) -> str:
    """Read or create a 0600 random token file under research_root().

    link() makes creation race-free across processes (the Jupyter server
    and the API may both create it): the loser reads the winner's token.
    """
    root = ensure_root()
    path = os.path.join(root, name)
    try:
        with open(path, encoding="utf-8") as fh:
            token = fh.read().strip()
        if token:
            return token
    except OSError:
        pass
    token = secrets.token_urlsafe(32)
    tmp = f"{path}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(token)
    try:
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


def ingest_token() -> str:
    """Shared secret for POST /api/research/ingest (the Jupyter recorder).

    Derived from STUDIO_INTERNAL_SECRET when set (both processes have it),
    with a label distinct from the change-claim token; else a 0600 file.
    """
    secret = env("STUDIO_INTERNAL_SECRET")
    if secret:
        return hmac.new(secret.encode(), b"studio-research-ingest", hashlib.sha256).hexdigest()
    return _token_file(".ingest-token")


def export_token() -> str:
    """Token for POST /api/research/export: a file only, never derived — the
    export hands out the whole dataset, so only someone who can read the
    research dir may ask for one."""
    return _token_file(".export-token")
