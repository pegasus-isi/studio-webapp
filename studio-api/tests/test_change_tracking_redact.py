"""Secret masking for the change log's diffs (services/change_tracking/redact.py)."""

from __future__ import annotations

import pytest

from services.change_tracking.redact import redact

# Built at runtime so this file itself does not trip secret scanners.
AWS_ID = "AKIA" + "IOSFODNN7EXAMPLE"
AWS_SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCY" + "EXAMPLEKEY"
GITHUB = "ghp_" + "a1" * 18
GITHUB_PAT = "github_pat_" + "B" * 30
OPENAI = "sk-proj-" + "c" * 40
ANTHROPIC = "sk-ant-api03-" + "d" * 40
SLACK = "xoxb-" + "123456789012-abcdefghijkl"
GOOGLE = "AIza" + "e" * 35
JWT = "eyJhbGciOiJIUzI1NiJ9." + "eyJzdWIiOiIxMjM0NSJ9." + "SflKxwRJSMeKKF2QT4fwpMeJf36P"


@pytest.mark.parametrize("line,secret,kind", [
    (f"+AWS_KEY={AWS_ID}", AWS_ID, "aws_access_key_id"),
    (f"+aws_secret_access_key = {AWS_SECRET}", AWS_SECRET, "aws_secret_access_key"),
    (f"+tok = '{GITHUB}'", GITHUB, "github_token"),
    (f"+tok = '{GITHUB_PAT}'", GITHUB_PAT, "github_token"),
    (f'+OpenAI(api_key="{OPENAI}")', OPENAI, "openai_key"),
    (f"+ANTHROPIC_API_KEY='{ANTHROPIC}'", ANTHROPIC, "anthropic_key"),
    (f"+slack {SLACK}", SLACK, "slack_token"),
    ("+hook https://hooks.slack.com/services/T000/B000/XXXX", "T000/B000/XXXX", "slack_webhook"),
    (f"+key {GOOGLE}", GOOGLE, "google_api_key"),
    ("+creds ya29." + "f" * 30, "ya29." + "f" * 30, "google_oauth_token"),
    (f"+jwt {JWT}", JWT, "jwt"),
    ("+h = {'Authorization': 'Bearer abcdef0123456789xyz'}", "abcdef0123456789xyz", "bearer_token"),
    ("+password = hunter2", "hunter2", "password"),
    ('+  "db_password": "p@ss w0rd"', "p@ss w0rd", "password"),
    ("+secret: s3cr3tvalue", "s3cr3tvalue", "password"),
    ("+url = 'postgres://bob:s3cr3t@db.example.com/x'", "s3cr3t", "url_password"),
])
def test_secret_is_masked(line, secret, kind):
    out, redacted = redact(line)
    assert redacted is True
    assert secret not in out
    assert f"[REDACTED:{kind}]" in out


@pytest.mark.parametrize("line", [
    "+x = 1",
    "+password = os.environ['PW']",
    "+def login(password: str) -> None:",
    "+if password == other:",
    "+token = None",
    "+api_key = ${API_KEY}",
    " context line mentioning a password field",
])
def test_ordinary_code_is_left_alone(line):
    assert redact(line) == (line, False)


def test_private_key_block_keeps_the_diff_shape():
    diff = (
        " before\n"
        "+-----BEGIN RSA PRIVATE KEY-----\n"
        "+MIIEpAIBAAKCAQEAsecretbody\n"
        "+morebase64morebase64\n"
        "+-----END RSA PRIVATE KEY-----\n"
        " after"
    )
    out, redacted = redact(diff)
    assert redacted
    assert "secretbody" not in out and "morebase64" not in out
    lines = out.split("\n")
    assert len(lines) == len(diff.split("\n"))
    assert lines[1] == "+-----BEGIN RSA PRIVATE KEY-----"
    assert lines[2] == "+[REDACTED:private_key]"
    assert lines[-1] == " after"


def test_private_key_cut_by_the_diff_cap_is_masked_to_the_end():
    out, redacted = redact("+-----BEGIN OPENSSH PRIVATE KEY-----\n+b3BlbnNzaC1rZXktdjEAAAA")
    assert redacted and "b3BlbnNzaC1" not in out


def test_empty_text():
    assert redact("") == ("", False)
