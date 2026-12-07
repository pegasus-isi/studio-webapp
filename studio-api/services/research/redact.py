"""Redaction: pure functions, no I/O (identifiers and $HOME are read from the
environment when not passed).

``text`` caps a string FIRST (so the regexes never run over an unbounded
input), then replaces secrets, emails, IP addresses, absolute ``$HOME`` paths
and the participant's raw identifiers. It is idempotent: redacting redacted
text changes nothing, so the export can re-apply it safely.

Known limits (documented, not fixed): regexes miss secrets with no
recognisable shape (a bare random password), and IPv4 matching also hits
four-part version strings. The export's leak scan is the last line.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import re
from typing import Any, Iterable

REDACTED = "[REDACTED]"
USER_TOKEN = "<user>"

MAX_DEPTH = 8
MAX_LIST = 200
MAX_KEY_LEN = 256

#: Secret-named keys, matched per word of the key (snake_case, kebab-case and
#: camelCase are split into words first). Word-wise rather than substring so
#: ``input_tokens`` / ``max_tokens`` survive while ``token``, ``api_key``,
#: ``apiKey``, ``session-token`` and ``Authorization`` are dropped.
SECRET_KEY_RE = re.compile(
    r"(?:^|_)(?:api_?key|apikey|password|passwd|passphrase|secret|token|authorization|"
    r"auth|cookies?|private_?key|credentials?|access_?key|client_?secret)(?:_|$)"
)

_CAMEL_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def is_secret_key(key: str) -> bool:
    try:
        norm = _CAMEL_RE.sub("_", str(key)).lower().replace("-", "_").replace(" ", "_")
    except Exception:  # noqa: BLE001
        return False
    return bool(SECRET_KEY_RE.search(norm))


# --- patterns, applied in this order -------------------------------------------

_PEM_RE = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----[\s\S]*?"
    r"(?:-----END (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----|\Z)"
)
_SECRET_RES = (
    re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9])"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bsk-ant-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bsk-(?:proj-|svcacct-|live-|test-)?[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{8,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}"),
)
_BEARER_RE = re.compile(r"(?i)\b(bearer)\s+(?!\[REDACTED\])[A-Za-z0-9._~+/=-]{8,}")
_ASSIGN_RE = re.compile(
    r"(?i)\b([\w.-]*(?:password|passwd|secret|token|api[_-]?key)[\w.-]*[\"']?\s*[:=]\s*)"
    r"([\"'])([^\"'\n]{1,512})\2"
)
_URL_CRED_RE = re.compile(r"\b([A-Za-z][A-Za-z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b")
_IPV4_RE = re.compile(
    r"(?<![\d.])(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}"
    r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(?![\d.])"
)
_H = r"[0-9A-Fa-f]{1,4}"
_IPV6_RE = re.compile(
    rf"(?<![\w:])(?:(?:{_H}:){{7}}{_H}|(?:{_H}:){{1,7}}:(?:{_H}(?::{_H}){{0,6}})?)(?![\w:])"
)

#: Bytes-level, high confidence only: used to keep a file out of the shadow
#: repo (staging) and out of an export. False positives cost a code state.
_HIGH_CONF_RE = re.compile(
    rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"
    rb"|(?<![A-Za-z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9])"
    rb"|\bghp_[A-Za-z0-9]{36}"
    rb"|\bgithub_pat_[A-Za-z0-9_]{22,}"
    rb"|\bsk-ant-[A-Za-z0-9_-]{20,}"
    rb"|\bsk-proj-[A-Za-z0-9_-]{20,}"
    rb"|\bsk-[A-Za-z0-9]{32,}"
)
_HIGH_CONF_LIMIT = 1024 * 1024


def _home_paths() -> list[str]:
    home = os.environ.get("HOME") or ""
    out: list[str] = []
    for h in (home, os.path.realpath(home) if home else ""):
        h = h.rstrip("/")
        if len(h) > 1 and h not in out:
            out.append(h)
    # Longest first: /private/var/... before /var/...
    return sorted(out, key=len, reverse=True)


@functools.lru_cache(maxsize=64)
def _home_re(homes: tuple[str, ...]) -> re.Pattern[str] | None:
    if not homes:
        return None
    return re.compile("|".join(re.escape(h) for h in homes) + r"(?![\w.-])")


@functools.lru_cache(maxsize=64)
def _ident_re(idents: tuple[str, ...]) -> re.Pattern[str] | None:
    if not idents:
        return None
    alts = "|".join(re.escape(i) for i in sorted(idents, key=len, reverse=True))
    return re.compile(rf"(?<![A-Za-z0-9_])(?:{alts})(?![A-Za-z0-9_])")


def _default_identifiers() -> tuple[str, ...]:
    try:
        from . import identity

        return tuple(sorted(identity.raw_identifiers()))
    except Exception:  # noqa: BLE001
        return ()


def cap(s: str, max_bytes: int | None) -> str:
    """UTF-8-safe truncation to ``max_bytes`` with a marker suffix."""
    if max_bytes is None or max_bytes <= 0:
        return s
    if len(s) * 4 <= max_bytes:
        return s  # cannot exceed: no encode needed
    data = s.encode("utf-8", "surrogatepass")
    if len(data) <= max_bytes:
        return s
    cut = data[:max_bytes].decode("utf-8", "ignore")
    return f"{cut}…[truncated {len(data) - len(cut.encode('utf-8', 'surrogatepass'))} bytes]"


def _default_max() -> int:
    try:
        from . import config

        return config.max_field_bytes()
    except Exception:  # noqa: BLE001
        return 65536


def text(
    s: str,
    *,
    max_bytes: int | None = None,
    identifiers: Iterable[str] | None = None,
) -> str:
    if not isinstance(s, str):
        s = str(s)
    s = cap(s, max_bytes if max_bytes is not None else _default_max())
    if not s:
        return s
    s = _PEM_RE.sub(REDACTED, s)
    for rx in _SECRET_RES:
        s = rx.sub(REDACTED, s)
    s = _BEARER_RE.sub(lambda m: f"{m.group(1)} {REDACTED}", s)
    s = _ASSIGN_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}{m.group(2)}", s)
    s = _URL_CRED_RE.sub(lambda m: f"{m.group(1)}{REDACTED}@", s)
    s = _EMAIL_RE.sub(REDACTED, s)
    s = _IPV4_RE.sub(REDACTED, s)
    s = _IPV6_RE.sub(REDACTED, s)
    hre = _home_re(tuple(_home_paths()))
    if hre is not None:
        s = hre.sub("~", s)
    idents = tuple(sorted(identifiers)) if identifiers is not None else _default_identifiers()
    idents = tuple(i for i in idents if i and len(i) >= 3)
    ire = _ident_re(idents)
    if ire is not None:
        s = ire.sub(USER_TOKEN, s)
    return s


def payload(obj: Any, *, max_field_bytes: int | None = None, _depth: int = 0) -> Any:
    """JSON-safe deep copy with secret-named keys dropped and text() applied
    to every string (keys included). Never raises."""
    try:
        idents = _default_identifiers() if _depth == 0 else None
        return _payload(obj, max_field_bytes if max_field_bytes is not None else _default_max(),
                        _depth, idents)
    except Exception:  # noqa: BLE001
        return {"_unserialisable": True}


def _payload(obj: Any, mx: int, depth: int, idents: tuple[str, ...] | None) -> Any:
    if obj is None or isinstance(obj, bool) or isinstance(obj, int):
        return obj
    if isinstance(obj, float):
        return obj if obj == obj and obj not in (float("inf"), float("-inf")) else str(obj)
    if isinstance(obj, str):
        return text(obj, max_bytes=mx, identifiers=idents)
    if depth >= MAX_DEPTH:
        return "[depth limit]"
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            key = k if isinstance(k, str) else str(k)
            if is_secret_key(key):
                continue
            key = text(key[:MAX_KEY_LEN], max_bytes=MAX_KEY_LEN, identifiers=idents)
            out[key] = _payload(v, mx, depth + 1, idents)
        return out
    if isinstance(obj, (list, tuple, set, frozenset)):
        items = list(obj)
        out_l = [_payload(v, mx, depth + 1, idents) for v in items[:MAX_LIST]]
        if len(items) > MAX_LIST:
            out_l.append(f"[{len(items) - MAX_LIST} more items]")
        return out_l
    if isinstance(obj, (bytes, bytearray)):
        return digest(bytes(obj))
    return text(str(obj), max_bytes=mx, identifiers=idents)


def path(p: str) -> str:
    """An absolute path made shareable: under $HOME → "~/…"; raw identifiers
    → <user>. Relative paths only get the identifier rewrite."""
    if not isinstance(p, str):
        p = str(p)
    for h in _home_paths():
        if p == h:
            p = "~"
            break
        if p.startswith(h + "/"):
            p = "~" + p[len(h):]
            break
    ire = _ident_re(tuple(i for i in _default_identifiers() if len(i) >= 3))
    if ire is not None:
        p = ire.sub(USER_TOKEN, p)
    return p


def digest(s: str | bytes) -> dict[str, Any]:
    data = s.encode("utf-8", "surrogatepass") if isinstance(s, str) else bytes(s)
    return {"len": len(s), "sha256": hashlib.sha256(data).hexdigest()}


def content(s: str | None) -> str | dict | None:
    """The value to store for free text: the (capped) text when text capture
    is on, else ``{len, sha256}``.

    Only capped here, not regex-redacted: the events writer thread applies
    text() to every payload string before the INSERT (lead's ruling R4: the
    caller's thread does only cheap work). Anything that stores the result
    somewhere other than events.emit must call text() itself.
    """
    if s is None:
        return None
    if not isinstance(s, str):
        s = str(s)
    try:
        from . import config

        if not config.capture_text():
            return digest(s)
    except Exception:  # noqa: BLE001 — unknown setting: the safer choice
        return digest(s)
    return cap(s, _default_max())


def has_high_confidence_secret(data: bytes) -> bool:
    if not data:
        return False
    if isinstance(data, str):
        data = data.encode("utf-8", "surrogatepass")
    return _HIGH_CONF_RE.search(data[:_HIGH_CONF_LIMIT]) is not None


def find_leaks(s: str, identifiers: Iterable[str], home: str) -> list[str]:
    """Kinds of leak found in ``s`` (never the values): ``identifier``,
    ``home``, ``email``, ``secret``. The export's final scan."""
    found: list[str] = []
    idents = tuple(i for i in identifiers if i and len(i) >= 3)
    ire = _ident_re(tuple(sorted(idents)))
    if ire is not None and ire.search(s):
        found.append("identifier")
    h = (home or "").rstrip("/")
    if len(h) > 1 and h in s:
        found.append("home")
    if _EMAIL_RE.search(s):
        found.append("email")
    if _PEM_RE.search(s) or any(rx.search(s) for rx in _SECRET_RES):
        found.append("secret")
    return found


def json_size(obj: Any) -> int:
    try:
        return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
    except Exception:  # noqa: BLE001
        return 0
