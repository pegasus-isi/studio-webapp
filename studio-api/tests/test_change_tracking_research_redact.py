"""redact.py: the pure functions every research payload goes through
(plan §2.4). No writer, no app: just inputs and outputs."""

from __future__ import annotations

import hashlib
import json
import time

import pytest

redact = pytest.importorskip("services.research.redact")

from tests.research_support import (  # noqa: E402
    AWS_KEY,
    EMAIL,
    GHP,
    PEM,
    PEM_BODY_LINE,
    RAW_USER,
    SK_ANT,
    SK_OPENAI,
    research_home,  # noqa: F401  (fixture)
)

JWT = ("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
       "eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkFsaWNlIn0."
       "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c")

# (label, text containing a secret, the substring that must disappear)
SECRETS = [
    ("pem", f"key:\n{PEM}done", PEM_BODY_LINE),
    ("pem-openssh", "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAA\n"
                    "-----END OPENSSH PRIVATE KEY-----", "b3BlbnNzaC1rZXktdjEAAAAA"),
    ("aws-akia", f"aws_access_key_id={AWS_KEY} rest", AWS_KEY),
    ("aws-asia", "creds ASIAY34FZKBOKMUTVV7A here", "ASIAY34FZKBOKMUTVV7A"),
    ("github-ghp", f"token {GHP} ok", GHP),
    ("github-gho", "gho_16C7e42F292c6912E7710c838347Ae178B4a used", "gho_16C7e42F292c6912E7710c838347Ae178B4a"),
    ("github-pat", "github_pat_11ABCDEFG0123456789_abcdefghijklmnopqrstuvwxyzABCDEF012345 x",
     "github_pat_11ABCDEFG0123456789_abcdefghijklmnopqrstuvwxyzABCDEF012345"),
    ("anthropic", f"ANTHROPIC={SK_ANT}", SK_ANT),
    ("openai-proj", f"key {SK_OPENAI}", SK_OPENAI),
    ("openai-legacy", "sk-" + "A1b2C3d4" * 6, "sk-" + "A1b2C3d4" * 6),
    ("slack", "xoxb-123456789012-1234567890123-AbCdEfGhIjKlMnOpQrStUvWx",
     "xoxb-123456789012-1234567890123-AbCdEfGhIjKlMnOpQrStUvWx"),
    ("google", "AIzaSyA1b2C3d4E5f6G7h8I9j0KlMnOpQrStUvW key", "AIzaSyA1b2C3d4E5f6G7h8I9j0KlMnOpQrStUvW"),
    ("jwt", f"session={JWT}", JWT),
    ("bearer", "Authorization: Bearer abcDEF0123456789ghiJKL", "abcDEF0123456789ghiJKL"),
    ("password-assign", 'password = "hunter2-correct-horse"', "hunter2-correct-horse"),
    ("api-key-assign", "api_key: 'k-9f8e7d6c5b4a'", "k-9f8e7d6c5b4a"),
    ("secret-assign", "secret = 's3cr3t-v4lue-123'", "s3cr3t-v4lue-123"),
    ("url-userinfo", "git clone https://bob:pa55w0rd-x@git.example.org/r.git", "pa55w0rd-x"),
]


@pytest.mark.parametrize("label,text,secret", SECRETS, ids=[s[0] for s in SECRETS])
def test_every_secret_pattern_is_redacted(label, text, secret):
    out = redact.text(text, identifiers=())
    assert secret not in out, (label, out)
    assert redact.REDACTED in out, (label, out)


def test_pii_is_redacted():
    s = (f"mail {EMAIL} or Bob.Smith+lab@uni.example.edu; "
         "host 192.168.10.20 and 2001:0db8:85a3:0000:0000:8a2e:0370:7334 and free text")
    out = redact.text(s, identifiers=())
    for needle in (EMAIL, "Bob.Smith+lab@uni.example.edu", "192.168.10.20",
                   "2001:0db8:85a3:0000:0000:8a2e:0370:7334"):
        assert needle not in out, (needle, out)
    assert out.startswith("mail ")
    assert "free text" in out


def test_home_paths_become_tilde(research_home):
    s = f"open('{research_home}/workflows/lab1/data.csv')"
    out = redact.text(s, identifiers=())
    assert str(research_home) not in out
    assert "~/workflows/lab1/data.csv" in out
    assert redact.path(f"{research_home}/workflows/lab1/x.py") == "~/workflows/lab1/x.py"
    # Not under $HOME: kept (modulo identifiers).
    assert redact.path("/opt/pegasus/bin/tool") == "/opt/pegasus/bin/tool"


def test_raw_identifiers_become_user_token():
    out = redact.text(f"/data/{RAW_USER}/x and {RAW_USER}'s notes", identifiers=[RAW_USER])
    assert RAW_USER not in out
    assert out.count(redact.USER_TOKEN) == 2
    # Whole word: a different word that merely contains it stays.
    assert redact.text("alice-rawnames x_alice-rawname", identifiers=[RAW_USER]) \
        == "alice-rawnames x_alice-rawname"


def test_identifiers_match_case_insensitively(research_home):
    """The same person, however the name is capitalised; find_leaks agrees."""
    for variant in ("Alice-Rawname", "ALICE-RAWNAME", "alice-RawName"):
        out = redact.text(f"notes by {variant}.", identifiers=[RAW_USER])
        assert out == f"notes by {redact.USER_TOKEN}.", (variant, out)
        assert redact.find_leaks(f"by {variant}", [RAW_USER], str(research_home)) == ["identifier"]
    assert redact.path(f"{RAW_USER.upper()}/x.py") == f"{redact.USER_TOKEN}/x.py"


def test_payload_uses_the_process_identifiers(research_home):
    """payload() has no identifiers argument: it must pick up the raw
    participant id (JUPYTERHUB_USER) itself."""
    out = redact.payload({"msg": f"hello from {RAW_USER}"})
    assert RAW_USER not in json.dumps(out)
    assert redact.USER_TOKEN in out["msg"]


def test_stoplisted_username_does_not_mangle_text(research_home, monkeypatch):
    monkeypatch.setenv("JUPYTERHUB_USER", "studio")
    text = "Studio runs studio-api; the studio container"
    assert redact.payload({"m": text})["m"] == text
    from services.research import identity

    assert "studio" not in {i.casefold() for i in identity.raw_identifiers()}


def test_secret_named_keys_are_dropped():
    for key in ("api_key", "API-Key", "apikey", "password", "passwd", "secret",
                "client_secret", "token", "access_token", "authorization",
                "Authorization", "cookie", "private_key", "credential", "credentials"):
        assert redact.is_secret_key(key), key
    for key in ("path", "cell_id", "content", "model", "provider", "status"):
        assert not redact.is_secret_key(key), key

    obj = {
        "api_key": AWS_KEY,
        "safe": "value",
        "nested": {"password": "x", "Authorization": "Bearer abc", "ok": 1},
        "items": [{"token": "t", "keep": True}],
    }
    out = redact.payload(obj)
    flat = json.dumps(out)
    assert "api_key" not in out and AWS_KEY not in flat
    assert out["safe"] == "value"
    assert out["nested"] == {"ok": 1}
    assert out["items"] == [{"keep": True}]


def test_payload_caps_lists_and_depth_and_never_raises():
    out = redact.payload({"l": list(range(1000))})
    # 200 items, plus one marker saying how many were cut.
    assert out["l"][:200] == list(range(200))
    assert len(out["l"]) <= 201

    deep: dict = {}
    cur = deep
    for _ in range(30):
        cur["d"] = {}
        cur = cur["d"]

    def depth(o, n=0):
        return max([depth(v, n + 1) for v in o.values()], default=n) if isinstance(o, dict) else n

    assert depth(redact.payload(deep)) <= 10

    loop: dict = {"a": 1}
    loop["self"] = loop
    weird = {"obj": object(), "set": {1, 2}, "bytes": b"\xff\x00", "loop": loop,
             "float": float("nan"), 3: "int key"}
    out = redact.payload(weird)
    json.dumps(out)  # JSON-safe whatever came in


def test_cap_is_applied_before_the_regexes():
    # A field far beyond the cap: the regexes must only ever see ~64 KiB.
    big = ("x" * 1023 + " ") * 5000 + EMAIL  # ~5 MB
    t0 = time.monotonic()
    out = redact.text(big, max_bytes=65536, identifiers=())
    assert time.monotonic() - t0 < 2.0
    assert len(out.encode("utf-8")) <= 65536 + 64
    assert "truncated" in out
    assert EMAIL not in out


def test_cap_is_utf8_safe():
    s = "é" * 50000  # 100 000 bytes
    out = redact.text(s, max_bytes=65536, identifiers=())
    out.encode("utf-8")  # no lone surrogates / split code points
    assert out.startswith("é")
    assert "truncated" in out


def test_payload_applies_the_default_field_cap():
    from services.research import config

    out = redact.payload({"big": "y" * (config.max_field_bytes() * 2)})
    assert len(out["big"].encode()) <= config.max_field_bytes() + 64


def test_redaction_is_idempotent(research_home):
    s = (f"{EMAIL} {AWS_KEY} {RAW_USER} {research_home}/x Bearer abcdef0123456789xyz "
         f"{PEM} 10.0.0.1 {SK_ANT}")
    once = redact.text(s, identifiers=[RAW_USER])
    assert redact.text(once, identifiers=[RAW_USER]) == once
    p1 = redact.payload({"a": s, "b": [s]})
    assert redact.payload(p1) == p1


def test_digest_and_content(monkeypatch):
    d = redact.digest("hello")
    assert d == {"len": 5, "sha256": hashlib.sha256(b"hello").hexdigest()}
    assert redact.digest(b"hello") == d

    monkeypatch.delenv("STUDIO_RESEARCH_CAPTURE_TEXT", raising=False)
    # content() only caps: the regexes run on the events writer thread (R4),
    # so the email is still here and is removed before the INSERT.
    from services.research import config

    assert redact.content(f"write to {EMAIL}") == f"write to {EMAIL}"
    big = "z" * (config.max_field_bytes() * 2)
    assert len(redact.content(big).encode()) <= config.max_field_bytes() + 64
    monkeypatch.setenv("STUDIO_RESEARCH_CAPTURE_TEXT", "0")
    assert redact.content("abc") == redact.digest("abc")
    assert redact.content(None) is None


@pytest.mark.parametrize("data", [
    PEM.encode(),
    f"aws = '{AWS_KEY}'\n".encode(),
    f"GITHUB_TOKEN={GHP}\n".encode(),
    f"client = Anthropic(api_key='{SK_ANT}')\n".encode(),
    f"OPENAI_API_KEY={SK_OPENAI}\n".encode(),
    ("x = 1\n" * 1000 + PEM).encode(),
])
def test_high_confidence_secret_true(data):
    assert redact.has_high_confidence_secret(data)


@pytest.mark.parametrize("data", [
    b"password = input('Password: ')\n",
    b"token = os.environ['GITHUB_TOKEN']\n",
    b"api_key = config.get('api_key')\n",
    b"# set AKIA keys in ~/.aws/credentials\n",
    b"prefix = 'sk-'\n",
    b"import numpy as np\nprint(np.arange(10))\n",
    b"",
    bytes(range(256)) * 10,
])
def test_high_confidence_secret_false(data):
    assert not redact.has_high_confidence_secret(data)


def test_high_confidence_secret_only_reads_the_first_mib():
    data = b"a" * (1024 * 1024 + 10) + PEM.encode()
    assert not redact.has_high_confidence_secret(data)


def test_find_leaks(research_home):
    home = str(research_home)
    assert redact.find_leaks("clean text, nothing here", [RAW_USER], home) == []
    for dirty in (f"by {RAW_USER}", f"{home}/workflows/x", f"mail {EMAIL}", AWS_KEY, PEM):
        assert redact.find_leaks(dirty, [RAW_USER], home), dirty
    # What redact.text produced is, by construction, leak-free.
    assert redact.find_leaks(redact.text(f"{RAW_USER} {EMAIL} {home}/x {AWS_KEY}",
                                         identifiers=[RAW_USER]), [RAW_USER], home) == []


# --------------------------------------------------------------------------- unquoted secrets


# (text, the value that must disappear)
UNQUOTED = [
    ("STUDY_SALT=4f9a8c7e6d5b4a3928171605", "4f9a8c7e6d5b4a3928171605"),
    ("export JUPYTERHUB_API_TOKEN=0a1b2c3d4e5f60718293a4b5c6d7e8f9", "0a1b2c3d4e5f60718293a4b5c6d7e8f9"),
    ("password: hunter2", "hunter2"),
    ("db:\n  password: hunter2  # dev only", "hunter2"),
    ("STUDIO_AUTH_TOKEN=Zk3qPw9xLm2v && run", "Zk3qPw9xLm2v"),
    ('"api_key": k9f8e7d6c5b4a,', "k9f8e7d6c5b4a"),
    ("https://h/x?token=abc123def456&y=1", "abc123def456"),
    ("curl --token abcdefgh1234 https://h", "abcdefgh1234"),
    ("tool --password=hunter --verbose", "hunter"),
    ("app --api-key 'qwertyuiop' run", "qwertyuiop"),
]


@pytest.mark.parametrize("text,secret", UNQUOTED, ids=[t[0][:24] for t in UNQUOTED])
def test_unquoted_assignments_and_cli_flags_are_redacted_and_flagged(text, secret, research_home):
    out = redact.text(text, identifiers=())
    assert secret not in out, out
    assert redact.REDACTED in out, out
    assert "secret" in redact.find_leaks(text, [], str(research_home))
    # Redacted output is leak-free and stable.
    assert "secret" not in redact.find_leaks(out, [], str(research_home))
    assert redact.text(out, identifiers=()) == out


# Rule: an unquoted value is a secret only when it has 6+ characters with a
# letter AND a digit and no code punctuation; flags need a value that is not
# the next flag. Everything below must come through untouched.
BENIGN = [
    "input_tokens: 42",
    '{"input_tokens": 42, "output_tokens": 1337}',
    "token_count = 3",
    "max_tokens=1024",
    "password = None",
    "api_key = os.environ['OPENAI_API_KEY']",
    "token = get_token1(x)",
    "secret_name: my-secret-volume",
    "tokenizer = AutoTokenizer.from_pretrained(model2)",
    "password: [REDACTED]",
    "--token-file /etc/token.txt",
    "--token -v",
    "X-InputTokens: Input tokens (summed over rounds in the link table).",
]


@pytest.mark.parametrize("text", BENIGN)
def test_ordinary_text_is_not_mangled(text, research_home):
    assert redact.text(text, identifiers=()) == text
    assert redact.find_leaks(text, [], str(research_home)) == []


def test_literal_studio_secrets_are_redacted_and_flagged(research_home, monkeypatch):
    """Studio's own secrets have no recognisable shape: their current values
    are redacted literally, from the environment and from the files."""
    from services.research import config

    env_value = "Qm7pLiteralSecretValue"   # no pattern would catch this one
    monkeypatch.setenv("STUDIO_INTERNAL_SECRET", env_value)
    monkeypatch.setenv("STUDIO_SECRET_KEY", "short")   # < 8 chars: ignored
    root = research_home / ".studio" / "research"
    root.mkdir(parents=True, exist_ok=True)
    (root / ".export-token").write_text("FileTokenValue_xyz\n")
    (research_home / ".studio" / "opencode-password").write_text("OpencodePw_Example\n")
    redact._reset_for_tests()
    home = str(research_home)
    for value in (env_value, "FileTokenValue_xyz", "OpencodePw_Example"):
        text = f"printenv says {value} here"
        out = redact.text(text, identifiers=())
        assert value not in out and redact.REDACTED in out, out
        assert redact.find_leaks(text, [], home) == ["secret"]
        assert redact.find_leaks(out, [], home) == []
        assert redact.payload({"m": text})["m"] == out
    # STUDY_SALT from the fixture env is >= 8 chars: redacted too.
    assert config.env("STUDY_SALT") not in redact.text(f"salt {config.env('STUDY_SALT')}",
                                                       identifiers=())
    assert redact.text("short is fine", identifiers=()) == "short is fine"


def test_literal_secret_files_are_read_safely(research_home):
    """A FIFO or a symlink in place of a token file is skipped, not read:
    the writer thread must never block on it."""
    import os

    root = research_home / ".studio" / "research"
    root.mkdir(parents=True, exist_ok=True)
    os.mkfifo(root / "salt")
    target = research_home / "elsewhere.txt"
    target.write_text("SymlinkedSecretValue1")
    os.symlink(target, root / ".ingest-token")
    redact._reset_for_tests()
    t0 = time.monotonic()
    assert redact.text("SymlinkedSecretValue1", identifiers=()) == "SymlinkedSecretValue1"
    assert time.monotonic() - t0 < 2
