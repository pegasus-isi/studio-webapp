"""Security and validation tests for routers/history.py (change tracking).

These drive the router on a bare FastAPI app with the store and ledger
replaced by recording fakes, so every test asserts both the status code AND
that nothing reached git / the ledger when it should not have. End-to-end
tracking behaviour lives in the other test_change_tracking_* modules.
"""

from __future__ import annotations

import os
from contextlib import contextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import routers.files
from routers import history
from services.change_tracking import config, store
from services.change_tracking import ledger as ledger_mod

PID = "proj"
GOOD_REV = "abc1234"
FULL_SHA = "abc1234" + "0" * 33


class FakeLedger:
    def __init__(self) -> None:
        self.claims: list[tuple[list[str], dict]] = []
        self.windows: list[tuple[list[str] | None, dict]] = []

    def claim(self, paths, **kw) -> None:
        self.claims.append((list(paths), kw))

    @contextmanager
    def window(self, paths=None, **kw):
        self.windows.append((list(paths) if paths is not None else None, kw))
        yield


class Calls:
    """Records every store call so tests can assert nothing reached git."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.blobs: dict[str, bytes] = {"a.txt": b"old contents\n"}
        self.modes: dict[str, str] = {}  # git mode per path; default 100644


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("STUDIO_WORKSPACE_DIR", str(home))
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING", "1")
    monkeypatch.delenv("STUDIO_INTERNAL_SECRET", raising=False)
    monkeypatch.setattr(routers.files, "WORKSPACE_ROOT", str(home))

    project = home / "workflows" / PID
    project.mkdir(parents=True)

    rec = Calls()

    def repo_exists(pid):
        return pid == PID

    async def resolve_rev(pid, rev):
        rec.calls.append(("resolve_rev", pid, rev))
        return FULL_SHA if FULL_SHA.startswith(rev) else None

    async def log(pid, *, path=None, limit=50):
        rec.calls.append(("log", pid, path, limit))
        return []

    async def show_file(pid, rev, rel_path):
        rec.calls.append(("show_file", pid, rev, rel_path))
        return rec.blobs.get(rel_path)

    async def diff(pid, rev, rel_path=None, base=None):
        rec.calls.append(("diff", pid, rev, rel_path, base))
        return ""

    async def diff_limited(pid, rev, rel_path=None, base=None):
        return await diff(pid, rev, rel_path, base), False

    async def git(pid, *args, **kw):
        rec.calls.append(("git", pid, *args))
        if args[:1] == ("ls-tree",):
            rel = args[-1]
            if rel in rec.blobs:
                mode = rec.modes.get(rel, "100644")
                return f"{mode} blob {'1' * 40}\t{rel}\x00".encode()
        return b""

    monkeypatch.setattr(store, "repo_exists", repo_exists)
    monkeypatch.setattr(store, "resolve_rev", resolve_rev)
    monkeypatch.setattr(store, "log", log)
    monkeypatch.setattr(store, "show_file", show_file)
    monkeypatch.setattr(store, "diff", diff)
    monkeypatch.setattr(store, "diff_limited", diff_limited)
    monkeypatch.setattr(store, "git", git)

    fake_ledger = FakeLedger()
    monkeypatch.setattr(ledger_mod, "ledger", fake_ledger)

    # No tracker runs here; a restore needs its flush to report success.
    e_flush = {"ok": True, "calls": 0}

    async def flush(pid=None, timeout=30.0):
        e_flush["calls"] += 1
        return e_flush["ok"]

    monkeypatch.setattr(history.tracker, "flush", flush)

    app = FastAPI()
    app.include_router(history.router)

    class Env:
        pass

    e = Env()
    e.home = home
    e.project = project
    e.rec = rec
    e.ledger = fake_ledger
    e.flush = e_flush
    e.client = TestClient(app)  # peer host "testclient": not loopback
    e.local = TestClient(app, client=("127.0.0.1", 50000))
    return e


def _store_calls(e) -> list[tuple]:
    return list(e.rec.calls)


# --- rev / base --------------------------------------------------------------

BAD_REVS = [
    "HEAD",
    "--output=x",
    "--output=/tmp/pwn",
    "abc",
    "-p",
    "ABCDEF1",
    "abc1234~1",
    "abc1234^",
    "main",
    "a" * 41,
    "abc1234 ",
    "",
]


@pytest.mark.parametrize("rev", BAD_REVS)
def test_file_rejects_bad_rev(env, rev):
    r = env.client.get(f"/api/history/{PID}/file", params={"path": "a.txt", "rev": rev})
    assert r.status_code == 400
    assert _store_calls(env) == []


@pytest.mark.parametrize("rev", BAD_REVS)
def test_diff_rejects_bad_rev_and_base(env, rev):
    r = env.client.get(f"/api/history/{PID}/diff", params={"rev": rev})
    assert r.status_code == 400
    r = env.client.get(f"/api/history/{PID}/diff", params={"rev": GOOD_REV, "base": rev})
    assert r.status_code == 400
    assert _store_calls(env) == []


@pytest.mark.parametrize("rev", BAD_REVS)
def test_restore_rejects_bad_rev(env, rev):
    r = env.client.post(f"/api/history/{PID}/restore", json={"path": "a.txt", "rev": rev})
    assert r.status_code == 400
    assert _store_calls(env) == []
    assert env.ledger.windows == []


def test_unknown_rev_is_404(env):
    r = env.client.get(
        f"/api/history/{PID}/file", params={"path": "a.txt", "rev": "deadbeef"}
    )
    assert r.status_code == 404
    assert [c[0] for c in _store_calls(env)] == ["resolve_rev"]


def test_unknown_base_is_404(env):
    r = env.client.get(
        f"/api/history/{PID}/diff", params={"rev": GOOD_REV, "base": "deadbeef"}
    )
    assert r.status_code == 404
    assert not any(c[0] == "diff" for c in _store_calls(env))


def test_resolved_sha_is_what_reaches_the_store(env):
    r = env.client.get(f"/api/history/{PID}/diff", params={"rev": GOOD_REV, "path": "a.txt"})
    assert r.status_code == 200
    assert r.json() == {"diff": "", "truncated": False}
    assert ("diff", PID, FULL_SHA, "a.txt", None) in _store_calls(env)


# --- paths -------------------------------------------------------------------

BAD_PATHS = [
    "../x",
    "../../etc/passwd",
    "a/../../x",
    "a/../b",
    "..\\x",
    "a\\..\\..\\x",
    "/etc/passwd",
    "\\etc\\passwd",
    "a\x00b",
    "./a.txt",
    "a//b",
    "a/",
    ".",
    ".git/config",
    "sub/.git/HEAD",
    ".env",
    "conf/.env.local",
    "x" * 5000,
]


@pytest.mark.parametrize("path", BAD_PATHS)
def test_file_rejects_bad_paths(env, path):
    r = env.client.get(f"/api/history/{PID}/file", params={"path": path, "rev": GOOD_REV})
    assert r.status_code == 400, r.text
    assert _store_calls(env) == []


@pytest.mark.parametrize("path", BAD_PATHS)
def test_other_endpoints_reject_bad_paths(env, path):
    for url, params in (
        (f"/api/history/{PID}/commits", {"path": path}),
        (f"/api/history/{PID}/changes", {"path": path}),
        (f"/api/history/{PID}/diff", {"path": path, "rev": GOOD_REV}),
    ):
        r = env.client.get(url, params=params)
        assert r.status_code == 400, (url, r.text)
    r = env.client.post(f"/api/history/{PID}/restore", json={"path": path, "rev": GOOD_REV})
    assert r.status_code == 400
    assert _store_calls(env) == []
    assert env.ledger.windows == []


def test_symlink_into_protected_dir_is_403(env):
    ssh = env.home / ".ssh"
    ssh.mkdir()
    (ssh / "id").write_text("secret")
    os.symlink(ssh, env.project / "keys")
    r = env.client.get(f"/api/history/{PID}/file", params={"path": "keys/id", "rev": GOOD_REV})
    assert r.status_code == 403
    assert _store_calls(env) == []


def test_symlink_outside_workspace_is_403(env, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(outside, env.project / "out")
    r = env.client.get(f"/api/history/{PID}/commits", params={"path": "out/f"})
    assert r.status_code == 403
    assert _store_calls(env) == []


def test_symlink_into_another_project_is_403(env):
    other = env.home / "workflows" / "other"
    other.mkdir()
    os.symlink(other, env.project / "sib")
    r = env.client.get(f"/api/history/{PID}/commits", params={"path": "sib/f"})
    assert r.status_code == 403
    assert _store_calls(env) == []


# --- project id --------------------------------------------------------------


@pytest.mark.parametrize("pid", [".hidden", "-rf", "a b", "x" * 101, "...", "_x"])
def test_invalid_project_id_is_400(env, pid):
    for url, params in (
        (f"/api/history/{pid}/changes", {}),
        (f"/api/history/{pid}/commits", {}),
        (f"/api/history/{pid}/file", {"path": "a.txt", "rev": GOOD_REV}),
        (f"/api/history/{pid}/diff", {"rev": GOOD_REV}),
    ):
        assert env.client.get(url, params=params).status_code == 400, url
    r = env.client.post(f"/api/history/{pid}/restore", json={"path": "a.txt", "rev": GOOD_REV})
    assert r.status_code == 400
    r = env.client.delete(f"/api/history/{pid}", params={"confirm": pid})
    assert r.status_code == 400
    assert _store_calls(env) == []


def test_unknown_project_is_404(env):
    r = env.client.get("/api/history/nope/commits")
    assert r.status_code == 404
    r = env.client.get("/api/history/nope/file", params={"path": "a.txt", "rev": GOOD_REV})
    assert r.status_code == 404
    assert _store_calls(env) == []


# --- disabled switch ---------------------------------------------------------


def test_disabled_reads_are_503(env, monkeypatch):
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING", "0")
    for url, params in (
        (f"/api/history/{PID}/changes", {}),
        (f"/api/history/{PID}/commits", {}),
        (f"/api/history/{PID}/file", {"path": "a.txt", "rev": GOOD_REV}),
        (f"/api/history/{PID}/diff", {"rev": GOOD_REV}),
    ):
        r = env.client.get(url, params=params)
        assert r.status_code == 503, url
        assert r.json() == {"detail": "change tracking is disabled"}
    r = env.client.post(f"/api/history/{PID}/restore", json={"path": "a.txt", "rev": GOOD_REV})
    assert r.status_code == 503
    r = env.client.delete(f"/api/history/{PID}", params={"confirm": PID})
    assert r.status_code == 503
    assert _store_calls(env) == []
    # Status still answers, so the UI can tell the user why there is no history.
    r = env.client.get("/api/history")
    assert r.status_code == 200
    assert r.json() == {"enabled": False, "running": False, "projects": []}


def test_disabled_claim_is_noop_204(env, monkeypatch):
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING", "0")
    r = env.client.post(
        "/api/history/claim",
        json={"paths": [str(env.project / "a.ipynb")], "actor": "user", "actor_source": "hook"},
    )
    assert r.status_code == 204
    assert env.ledger.claims == []


# --- claim endpoint ----------------------------------------------------------


def _claim_body(env, **over):
    body = {
        "paths": [str(env.project / "nb.ipynb")],
        "actor": "user",
        "actor_source": "hook",
    }
    body.update(over)
    return body


def _token_headers() -> dict[str, str]:
    return {"X-Studio-Claim": config.claim_token()}


def test_claim_accepts_correct_loopback_call(env):
    outside = str(env.home / "notes.ipynb")  # a save outside any project
    r = env.local.post(
        "/api/history/claim",
        json=_claim_body(
            env, paths=[str(env.project / "nb.ipynb"), outside], session_id="k1"
        ),
        headers=_token_headers(),
    )
    assert r.status_code == 204, r.text
    assert len(env.ledger.claims) == 1
    paths, kw = env.ledger.claims[0]
    assert paths == [str(env.project / "nb.ipynb")]
    assert kw == {"actor": "user", "actor_source": "hook", "session_id": "k1"}


def test_claim_rejects_non_loopback(env):
    r = env.client.post("/api/history/claim", json=_claim_body(env), headers=_token_headers())
    assert r.status_code == 403
    remote = TestClient(env.client.app, client=("10.1.2.3", 40000))
    r = remote.post("/api/history/claim", json=_claim_body(env), headers=_token_headers())
    assert r.status_code == 403
    assert env.ledger.claims == []


@pytest.mark.parametrize(
    "header",
    ["X-Forwarded-For", "X-Real-IP", "X-Forwarded-Proto", "Forwarded", "X-Forwarded-Prefix"],
)
def test_claim_rejects_proxied_requests(env, header):
    headers = {**_token_headers(), header: "127.0.0.1"}
    r = env.local.post("/api/history/claim", json=_claim_body(env), headers=headers)
    assert r.status_code == 403
    assert env.ledger.claims == []


def test_claim_rejects_missing_or_wrong_token(env):
    config.claim_token()  # make sure a token exists, so "missing" is the only fault
    r = env.local.post("/api/history/claim", json=_claim_body(env))
    assert r.status_code == 403
    r = env.local.post(
        "/api/history/claim", json=_claim_body(env), headers={"X-Studio-Claim": "nope"}
    )
    assert r.status_code == 403
    assert env.ledger.claims == []


def test_claim_auth_runs_before_body_validation(env):
    r = env.local.post("/api/history/claim", content=b"not json")
    assert r.status_code == 403


@pytest.mark.parametrize(
    "over",
    [
        {"actor": "ai:pegasus-chat"},
        {"actor": "ai:pegasus-bot"},
        {"actor": "unknown"},
        {"actor_source": "explicit"},
        {"actor_source": "inferred"},
        {"paths": []},
        {"paths": "/x"},
    ],
)
def test_claim_rejects_forged_actor_and_bad_body(env, over):
    r = env.local.post(
        "/api/history/claim", json=_claim_body(env, **over), headers=_token_headers()
    )
    assert r.status_code == 422
    assert env.ledger.claims == []


def test_claim_limits_path_count_and_shape(env):
    many = [str(env.project / f"f{i}.ipynb") for i in range(101)]
    r = env.local.post(
        "/api/history/claim", json=_claim_body(env, paths=many), headers=_token_headers()
    )
    assert r.status_code == 422
    for bad in ("relative/nb.ipynb", "", "/a\x00b"):
        r = env.local.post(
            "/api/history/claim", json=_claim_body(env, paths=[bad]), headers=_token_headers()
        )
        assert r.status_code == 400, bad
    assert env.ledger.claims == []


def test_claim_rejects_oversized_body(env):
    body = b'{"paths": ["' + b"a" * (70 * 1024) + b'"]}'
    r = env.local.post(
        "/api/history/claim",
        content=body,
        headers={**_token_headers(), "Content-Type": "application/json"},
    )
    assert r.status_code == 413


def test_claim_requires_internal_secret_when_set(env, monkeypatch):
    monkeypatch.setenv("STUDIO_INTERNAL_SECRET", "s3cret")
    token = config.claim_token()
    r = env.local.post(
        "/api/history/claim", json=_claim_body(env), headers={"X-Studio-Claim": token}
    )
    assert r.status_code == 403
    r = env.local.post(
        "/api/history/claim",
        json=_claim_body(env),
        headers={"X-Studio-Claim": token, "X-Studio-Internal": "wrong"},
    )
    assert r.status_code == 403
    assert env.ledger.claims == []
    r = env.local.post(
        "/api/history/claim",
        json=_claim_body(env),
        headers={"X-Studio-Claim": token, "X-Studio-Internal": "s3cret"},
    )
    assert r.status_code == 204
    assert len(env.ledger.claims) == 1


@pytest.mark.parametrize(
    "host,expected",
    [
        ("127.0.0.1", True),
        ("127.0.0.53", True),
        ("::1", True),
        ("::ffff:127.0.0.1", True),
        ("testclient", False),
        ("10.0.0.1", False),
        ("::ffff:10.0.0.1", False),
        ("0.0.0.0", False),
        ("localhost.evil", False),
        ("", False),
        (None, False),
    ],
)
def test_is_loopback(host, expected):
    assert history._is_loopback(host) is expected


# --- restore -----------------------------------------------------------------


def test_restore_refuses_symlink_hop(env):
    real = env.project / "real"
    real.mkdir()
    (real / "a.txt").write_text("current")
    os.symlink(real, env.project / "lnk")
    env.rec.blobs["lnk/a.txt"] = b"old"
    r = env.client.post(f"/api/history/{PID}/restore", json={"path": "lnk/a.txt", "rev": GOOD_REV})
    assert r.status_code == 409
    assert (real / "a.txt").read_text() == "current"
    assert env.ledger.windows == []


def test_restore_absent_at_rev_is_404(env):
    r = env.client.post(f"/api/history/{PID}/restore", json={"path": "missing.txt", "rev": GOOD_REV})
    assert r.status_code == 404
    assert not (env.project / "missing.txt").exists()


def test_restore_writes_atomically_inside_user_window(env):
    target = env.project / "a.txt"
    target.write_text("new contents")
    os.chmod(target, 0o640)
    r = env.client.post(f"/api/history/{PID}/restore", json={"path": "a.txt", "rev": GOOD_REV})
    assert r.status_code == 200, r.text
    assert r.json() == {"restored": "a.txt", "rev": FULL_SHA, "bytes": len(b"old contents\n")}
    assert target.read_bytes() == b"old contents\n"
    assert (os.stat(target).st_mode & 0o777) == 0o640
    assert not [p for p in os.listdir(env.project) if p.startswith(".studio-restore-")]
    assert env.ledger.windows == [
        ([os.path.join(os.path.realpath(env.project), "a.txt")],
         {"actor": "user", "actor_source": "explicit",
          "operation": "restore", "restore_source": FULL_SHA})
    ]


# --- file response / purge ----------------------------------------------------


def test_binary_file_is_served_as_attachment(env):
    env.rec.blobs["img.bin"] = b"\xff\xfe\x00\x01"
    r = env.client.get(f"/api/history/{PID}/file", params={"path": "img.bin", "rev": GOOD_REV})
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.content == b"\xff\xfe\x00\x01"


def test_store_error_is_short_500(env, monkeypatch):
    async def boom(pid, *, path=None, limit=50):
        raise store.GitError("fatal: /secret/path/repo.git is corrupt")

    monkeypatch.setattr(store, "log", boom)
    r = env.client.get(f"/api/history/{PID}/commits")
    assert r.status_code == 500
    assert "secret" not in r.text


def test_purge_requires_matching_confirm(env):
    r = env.client.delete(f"/api/history/{PID}")
    assert r.status_code == 422
    r = env.client.delete(f"/api/history/{PID}", params={"confirm": "other"})
    assert r.status_code == 400
    assert _store_calls(env) == []


def test_claim_route_not_captured_by_project_routes(env):
    # GET /claim must not be served as a project named "claim".
    r = env.client.get("/api/history/claim")
    assert r.status_code in (404, 405)


def test_restore_refused_when_flush_incomplete(env):
    """An unfinished flush means the file on disk may not be in history:
    overwriting it then could lose an edit for good, so the restore stops."""
    (env.project / "a.txt").write_text("current, never committed")
    env.rec.blobs["a.txt"] = b"old"
    env.flush["ok"] = False
    r = env.client.post(f"/api/history/{PID}/restore", json={"path": "a.txt", "rev": GOOD_REV})
    assert r.status_code == 503
    assert env.flush["calls"] == 1
    assert (env.project / "a.txt").read_text() == "current, never committed"


def test_restore_recreates_executable_bit(env):
    """git records 100755; a deleted script restored as 0644 fails to run."""
    env.rec.blobs["bin/wrapper.sh"] = b"#!/bin/sh\necho hi\n"
    env.rec.modes["bin/wrapper.sh"] = "100755"
    r = env.client.post(
        f"/api/history/{PID}/restore", json={"path": "bin/wrapper.sh", "rev": GOOD_REV}
    )
    assert r.status_code == 200, r.text
    mode = os.stat(env.project / "bin" / "wrapper.sh").st_mode & 0o777
    assert mode & 0o111 == 0o111, oct(mode)


def test_restore_clears_executable_bit_git_did_not_record(env):
    target = env.project / "a.txt"
    target.write_text("current")
    os.chmod(target, 0o750)
    r = env.client.post(f"/api/history/{PID}/restore", json={"path": "a.txt", "rev": GOOD_REV})
    assert r.status_code == 200, r.text
    assert os.stat(target).st_mode & 0o777 == 0o640


def test_restore_before_uses_the_parent_commit(env, monkeypatch):
    """Bringing back a deleted file restores from the delete's parent, which
    has the file even when its only version is the un-indexed baseline."""
    seen = []
    real_resolve = store.resolve_rev

    async def resolve_rev(pid, rev):
        seen.append(rev)
        if rev.endswith("^"):
            return "b" * 40
        return await real_resolve(pid, rev)

    monkeypatch.setattr(store, "resolve_rev", resolve_rev)
    env.rec.blobs["config.yml"] = b"k: v\n"
    r = env.client.post(
        f"/api/history/{PID}/restore",
        json={"path": "config.yml", "rev": GOOD_REV, "before": True},
    )
    assert r.status_code == 200, r.text
    assert r.json()["rev"] == "b" * 40
    assert seen[-1] == f"{FULL_SHA}^"
    assert (env.project / "config.yml").read_bytes() == b"k: v\n"


def test_restore_before_root_commit_is_404(env, monkeypatch):
    real_resolve = store.resolve_rev

    async def resolve_rev(pid, rev):
        if rev.endswith("^"):
            return None
        return await real_resolve(pid, rev)

    monkeypatch.setattr(store, "resolve_rev", resolve_rev)
    r = env.client.post(
        f"/api/history/{PID}/restore",
        json={"path": "a.txt", "rev": GOOD_REV, "before": True},
    )
    assert r.status_code == 404
