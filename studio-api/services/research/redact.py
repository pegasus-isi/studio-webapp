"""Redaction: pure functions apart from two reads (identifiers and $HOME come
from the environment when not passed; the literal secrets below come from the
environment and a few small files, cached for a couple of seconds).

``text`` caps a string FIRST (so the regexes never run over an unbounded
input), then replaces secrets, emails, IP addresses, absolute ``$HOME`` paths
and the participant's raw identifiers. It is idempotent: redacting redacted
text changes nothing, so the export can re-apply it safely.

Known limits (documented, not fixed): regexes miss secrets with no
recognisable shape (a bare random password), and IPv4 matching also hits
four-part version strings. The export's leak scan is the last line.

Studio's own secrets (``STUDY_SALT``, the export key, the internal secret, the
research token files, the OpenCode password …) are also replaced literally,
wherever they appear: a participant who runs ``env`` or ``cat`` on one must not
put it in the event log, whatever shape it has.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import stat
import time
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
#: Unquoted ``NAME=value`` / ``name: value`` (env dumps, .env files, YAML).
#: Unlike the quoted form this one cannot see where the value ends, so it only
#: fires on values that look like a secret: 6+ chars holding a letter AND a
#: digit, no code punctuation, ending at whitespace/quote/separator. That keeps
#: ``input_tokens: 42``, ``token_count = 3``, ``password = None`` and
#: ``api_key = os.environ[...]`` intact while catching ``password: hunter2``
#: and every generated token. Name parts are bounded ({0,64}) so a long run of
#: ``a.a.a.…`` cannot make this quadratic.
_ASSIGN_BARE_RE = re.compile(
    r"(?i)\b([\w.-]{0,64}(?:password|passwd|passphrase|secret|token|salt|api[_-]?key|_key)"
    r"[\w.-]{0,64}[\"']?\s*[:=][ \t]*)"
    r"(?![\"'])([^\s\"'#,;&(){}\[\]<>]{6,512})(?=[\s\"',;#&]|$)"
)
#: ``--token VALUE`` / ``--password=VALUE`` on a command line. The flag name
#: must END in the secret word, so ``--token-file PATH`` is left alone; the
#: value must not look like the next flag.
_FLAG_RE = re.compile(
    r"(?i)(?<![\w-])(--?(?:[A-Za-z0-9]+[-_]){0,6}"
    r"(?:password|passwd|passphrase|secret|token|api[-_]?key)(?:[ \t]+|=))"
    r"(?![\"']?\[REDACTED\])([\"']?)([^\s\"'-][^\s\"']{3,511})\2"
)
_HAS_LETTER_RE = re.compile(r"[A-Za-z]")
_HAS_DIGIT_RE = re.compile(r"[0-9]")


def _bare_value_is_secret(value: str) -> bool:
    return bool(_HAS_LETTER_RE.search(value) and _HAS_DIGIT_RE.search(value))


def _sub_bare_assign(m: re.Match[str]) -> str:
    if not _bare_value_is_secret(m.group(2)):
        return m.group(0)
    return f"{m.group(1)}{REDACTED}"


def _has_bare_assign(s: str) -> bool:
    return any(_bare_value_is_secret(m.group(2)) for m in _ASSIGN_BARE_RE.finditer(s))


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
    # Case-insensitive: "Alice-Rawname" in a message or a file name is the
    # same person as JUPYTERHUB_USER=alice-rawname.
    return re.compile(rf"(?<![A-Za-z0-9_])(?:{alts})(?![A-Za-z0-9_])", re.IGNORECASE)


# --- literal secrets ------------------------------------------------------------

#: Studio's own secrets, by environment variable. Values shorter than
#: _LITERAL_MIN are skipped: replacing a 3-letter test salt everywhere would
#: destroy text for nothing (and a real secret is never that short).
LITERAL_SECRET_ENV = (
    "STUDY_SALT", "STUDY_EXPORT_KEY", "STUDIO_INTERNAL_SECRET", "STUDIO_SECRET_KEY",
    "STUDIO_AUTH_TOKEN", "JUPYTERHUB_API_TOKEN",
)
#: ...and by file under the research root (salt, export key, endpoint tokens).
LITERAL_SECRET_FILES = ("salt", "export.key", ".ingest-token", ".export-token")
_LITERAL_MIN = 8
_LITERAL_TTL_S = 2.0
_LITERAL_FILE_MAX = 4096
#: (cache key, monotonic time, values). Replaced whole, never mutated, so the
#: events writer thread and request threads can share it without a lock.
_literal_cache: tuple[Any, float, tuple[str, ...]] | None = None


def _read_secret_file(path: str) -> str:
    """The stripped contents of a small regular file, or "" — never raises,
    never blocks: O_NONBLOCK|O_NOFOLLOW, so a FIFO or a symlink planted under
    ~/.studio cannot hang the writer thread or redirect the read."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return ""
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return ""
        return os.read(fd, _LITERAL_FILE_MAX).decode("utf-8", "replace").strip()
    except OSError:
        return ""
    finally:
        os.close(fd)


def _literal_secrets() -> tuple[str, ...]:
    """Current values of Studio's own secrets (>= 8 chars), longest first.

    Read lazily and cached for _LITERAL_TTL_S, keyed on $HOME and the env
    values so a changed environment is seen at once; a file created later
    (the salt on first use) is seen within the TTL. Never raises."""
    global _literal_cache
    try:
        home = os.environ.get("HOME") or ""
        envs = tuple(os.environ.get(n) or "" for n in LITERAL_SECRET_ENV)
        key = (home, envs)
        now = time.monotonic()
        cached = _literal_cache
        if cached is not None and cached[0] == key and now - cached[1] < _LITERAL_TTL_S:
            return cached[2]
        values = {v.strip() for v in envs}
        try:
            from . import config

            root = config.research_root()
        except Exception:  # noqa: BLE001
            root = os.path.join(home or "/tmp", ".studio", "research")
        for name in LITERAL_SECRET_FILES:
            values.add(_read_secret_file(os.path.join(root, name)))
        if home:
            values.add(_read_secret_file(os.path.join(home, ".studio", "opencode-password")))
        out = tuple(sorted((v for v in values if len(v) >= _LITERAL_MIN), key=len, reverse=True))
        _literal_cache = (key, now, out)
        return out
    except Exception:  # noqa: BLE001 — redaction must never fail on this
        return ()


@functools.lru_cache(maxsize=16)
def _literal_re(values: tuple[str, ...]) -> re.Pattern[str] | None:
    if not values:
        return None
    return re.compile("|".join(re.escape(v) for v in values))


def _reset_for_tests() -> None:
    global _literal_cache
    _literal_cache = None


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
    # Literal values first: a salt or token may contain something another
    # pattern would rewrite (an @, a path), and then it would no longer match.
    lre = _literal_re(_literal_secrets())
    if lre is not None:
        s = lre.sub(REDACTED, s)
    for rx in _SECRET_RES:
        s = rx.sub(REDACTED, s)
    s = _BEARER_RE.sub(lambda m: f"{m.group(1)} {REDACTED}", s)
    s = _ASSIGN_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}{m.group(2)}", s)
    s = _FLAG_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}{m.group(2)}", s)
    s = _ASSIGN_BARE_RE.sub(_sub_bare_assign, s)
    s = _URL_CRED_RE.sub(lambda m: f"{m.group(1)}{REDACTED}@", s)
    s = _EMAIL_RE.sub(REDACTED, s)
    s = _IPV4_RE.sub(REDACTED, s)
    s = _IPV6_RE.sub(REDACTED, s)
    hre = _home_re(tuple(_home_paths()))
    if hre is not None:
        s = hre.sub("~", s)
    return rewrite_identifiers(s, identifiers)


def rewrite_identifiers(s: str, identifiers: Iterable[str] | None = None) -> str:
    """Only the raw-identifier → <user> rewrite (no other pattern): for file
    names, where the secret/home patterns have nothing to find and the result
    must stay a usable relative path."""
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
    return rewrite_identifiers(p)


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
    lre = _literal_re(_literal_secrets())
    if (
        _PEM_RE.search(s)
        or any(rx.search(s) for rx in _SECRET_RES)
        or (lre is not None and lre.search(s))
        or _FLAG_RE.search(s)
        or _has_bare_assign(s)
    ):
        found.append("secret")
    return found


def json_size(obj: Any) -> int:
    try:
        return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
    except Exception:  # noqa: BLE001
        return 0
