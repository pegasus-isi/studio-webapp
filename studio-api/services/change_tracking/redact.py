"""Mask secrets in a diff before it leaves the pod.

The change log (change_log.py) sends each file's diff to the research
database. The tracker already refuses to record the usual credential *files*
(config.is_ignored: ``.env``, ``*.pem``, ``credentials.*``...), but a key
pasted into ``workflow.py`` or a notebook is an ordinary edit, and its diff
would carry it into a shared database. Every match is replaced with
``[REDACTED:<kind>]``; the line structure of the diff is kept, so it still
reads as a diff.

Patterns err towards masking: a false positive costs a researcher one value
in one diff, a false negative publishes a credential. Detection is regex
only — no entropy scoring — so a secret with no recognisable shape or name
still gets through. That is the known limit.
"""

from __future__ import annotations

import re
from typing import Callable

_MASK = "[REDACTED:{}]"


def _mask(kind: str) -> str:
    return _MASK.format(kind)


# --- private keys: whole PEM blocks, line by line ------------------------------

_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"
    r"[\s\S]*?"
    # A diff cut at its size cap may end inside the block: mask to the end.
    r"(?:-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|\Z)"
)


def _mask_pem(m: re.Match[str]) -> str:
    out: list[str] = []
    for line in m.group(0).split("\n"):
        # Keep the BEGIN/END armour lines and each line's diff marker ('+',
        # '-', ' '), so the hunk's line count still adds up. The match starts
        # at "-----BEGIN", so its first line carries no marker.
        if line.startswith("-----") or line[1:].startswith("-----") or not line[1:].strip():
            out.append(line)
            continue
        marker = line[:1] if line[:1] in "+- " else ""
        out.append(marker + _mask("private_key"))
    return "\n".join(out)


# --- tokens with a recognisable shape --------------------------------------------

#: (kind, pattern); a match is masked whole. Order matters where shapes
#: overlap: Anthropic's ``sk-ant-`` before OpenAI's ``sk-``.
_TOKEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("aws_access_key_id", re.compile(r"\b(?:AKIA|ASIA|AGPA|AIDA|AROA|ANPA|ANVA|AIPA)[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,255}|github_pat_[A-Za-z0-9_]{22,255})\b")),
    ("anthropic_key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}")),
    ("openai_key", re.compile(r"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{20,}")),
    ("slack_token", re.compile(r"\bxox[abposr]-[A-Za-z0-9\-]{10,}")),
    ("slack_webhook", re.compile(r"https://hooks\.slack\.com/services/[A-Za-z0-9/_\-]+")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}")),
    ("google_oauth_token", re.compile(r"\bya29\.[0-9A-Za-z_\-]{20,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]*")),
)

# --- secrets recognised by their context: keep the context, mask the value -------

_AWS_SECRET_RE = re.compile(
    r"(?i)(aws_?secret_?access_?key[\"']?\s*[:=]\s*[\"']?)([A-Za-z0-9/+=]{40})"
)

_BEARER_RE = re.compile(r"(?i)(\bbearer\s+)([A-Za-z0-9._~+/\-]{12,}=*)")

#: scheme://user:password@host — keep the user, mask the password.
_URL_CRED_RE = re.compile(r"\b([a-zA-Z][a-zA-Z0-9+.\-]*://[^\s:/@]+:)([^\s/@]+)(@)")

_SECRET_NAME = (
    r"[A-Za-z0-9_.\-]*"
    r"(?:password|passwd|passphrase|pwd|secret|api[_\-]?key|access[_\-]?token"
    r"|auth[_\-]?token|private[_\-]?key|client[_\-]?secret|token)"
    r"[A-Za-z0-9_.\-]*"
)

#: Values that name a secret instead of holding one (an env lookup, a
#: template, a type hint): masking those would only hide useful context.
_NOT_A_VALUE = re.compile(
    r"(?:\[REDACTED|\$|\{|<|%|os\.|getenv|environ|None\b|null\b|True\b|False\b"
    r"|str\b|bytes\b|int\b|bool\b|Optional\b|Any\b|SecretStr\b)"
)

#: name = value / name: "value" / "name": "value". `=` but not `==`; a bare
#: `name: value` (YAML) only when the value is not a type-hint-like word.
_ASSIGN_RE = re.compile(
    r"(?i)(?P<key>[\"']?\b" + _SECRET_NAME + r"[\"']?\s*(?:=(?!=)|:)\s*)"
    r"(?:(?P<q>[\"'])(?P<qval>[^\"'\n]{1,500})(?P=q)|(?P<val>[^\s,;#)\]}\"']{1,500}))"
)


def _mask_assignment(m: re.Match[str]) -> str:
    value = m.group("qval") if m.group("q") else m.group("val")
    if not value or _NOT_A_VALUE.match(value):
        return m.group(0)
    if m.group("q"):
        return f"{m.group('key')}{m.group('q')}{_mask('password')}{m.group('q')}"
    return f"{m.group('key')}{_mask('password')}"


_CONTEXT_PATTERNS: tuple[tuple[re.Pattern[str], Callable[[re.Match[str]], str]], ...] = (
    (_AWS_SECRET_RE, lambda m: m.group(1) + _mask("aws_secret_access_key")),
    (_BEARER_RE, lambda m: m.group(1) + _mask("bearer_token")),
    (_URL_CRED_RE, lambda m: m.group(1) + _mask("url_password") + m.group(3)),
    (_ASSIGN_RE, _mask_assignment),
)


def redact(text: str) -> tuple[str, bool]:
    """(text with secrets masked, whether anything was masked)."""
    if not text:
        return text, False
    out = _PEM_RE.sub(_mask_pem, text)
    for kind, pattern in _TOKEN_PATTERNS:
        out = pattern.sub(_mask(kind), out)
    for pattern, repl in _CONTEXT_PATTERNS:
        out = pattern.sub(repl, out)
    return out, out != text
