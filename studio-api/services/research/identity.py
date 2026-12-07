"""Pseudonymous identifiers.

``participant_id`` is a keyed hash of the raw study id (``STUDY_PARTICIPANT_ID``,
else ``JUPYTERHUB_USER``). The key is the study-level ``STUDY_SALT`` when the
operator sets one, so the same person in two containers maps to the same id;
otherwise a random per-home salt file. Never ``STUDIO_INTERNAL_SECRET``: it is
regenerated at every launch, and the id must be stable across restarts.
"""

from __future__ import annotations

import getpass
import hashlib
import hmac
import os
import secrets
import threading
import uuid

from . import config

#: Raw names too generic to treat as identifying: rewriting every "studio" or
#: "user" in a chat message to <user> would destroy the text for nothing.
STOPLIST: frozenset[str] = frozenset(
    {"studio", "jovyan", "user", "root", "admin", "home", "ubuntu", "test", "unknown"}
)

_SESSION_ID = uuid.uuid4().hex
_salt_lock = threading.Lock()
_salt_cache: dict[str, bytes] = {}


def raw_participant() -> str | None:
    return config.env("STUDY_PARTICIPANT_ID") or config.env("JUPYTERHUB_USER")


def salt() -> bytes:
    env_salt = config.env("STUDY_SALT")
    if env_salt:
        return env_salt.encode("utf-8")
    path = os.path.join(config.research_root(), "salt")
    with _salt_lock:
        cached = _salt_cache.get(path)
        if cached:
            return cached
        value = _read_or_create_salt(path)
        _salt_cache[path] = value
        return value


def _read_or_create_salt(path: str) -> bytes:
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read().strip()
        if text:
            return text.encode("utf-8")
    except OSError:
        pass
    config.ensure_root()
    text = secrets.token_hex(32)
    tmp = f"{path}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    try:
        os.link(tmp, path)
    except FileExistsError:
        # Another process won the race: use its salt, or two processes of
        # one participant would write two different ids.
        with open(path, encoding="utf-8") as fh:
            text = fh.read().strip() or text
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    return text.encode("utf-8")


def participant_id() -> str:
    raw = raw_participant()
    if not raw:
        return "UNKNOWN"
    try:
        key = salt()
    except OSError:
        return "UNKNOWN"
    return "p_" + hmac.new(key, raw.strip().encode("utf-8"), hashlib.sha256).hexdigest()[:16]


def session_id() -> str:
    """uuid4 hex, fixed for this process (one studio-api run = one session)."""
    return _SESSION_ID


def raw_identifiers() -> frozenset[str]:
    """Strings that identify the participant and must not survive redaction."""
    cands: set[str] = set()
    for name in ("STUDY_PARTICIPANT_ID", "JUPYTERHUB_USER", "USER", "LOGNAME"):
        v = config.env(name)
        if v:
            cands.add(v.strip())
    try:
        cands.add(getpass.getuser())
    except Exception:  # noqa: BLE001 — no passwd entry (injected uid)
        pass
    home = config.env("HOME")
    if home:
        cands.add(os.path.basename(home.rstrip("/")))
    return frozenset(
        c for c in cands if len(c) >= 3 and c.casefold() not in STOPLIST
    )


def pseudonym(prefix: str, kind: str, value: str, key: bytes, n: int = 16) -> str:
    """prefix + HMAC-SHA256(key, f"{kind}:{value}")[:n]. Export uses it; bot
    rows get the same mapping so joins survive pseudonymisation."""
    digest = hmac.new(key, f"{kind}:{value}".encode("utf-8"), hashlib.sha256).hexdigest()
    return prefix + digest[:n]


def _reset_for_tests() -> None:
    with _salt_lock:
        _salt_cache.clear()
