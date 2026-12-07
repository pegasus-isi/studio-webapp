"""Unit tests for change-tracking config rules and the shadow-git store.

Store tests run against a tmp workspace (HOME == STUDIO_WORKSPACE_DIR) and
commit through a private ChangeTracker so they exercise the real staging rules
(candidate list, ignore filter, size cap, literal pathspecs) rather than a
re-implementation of them.
"""

from __future__ import annotations

import asyncio
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

_STUDIO_API = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _STUDIO_API not in sys.path:
    sys.path.insert(0, _STUDIO_API)


# --------------------------------------------------------------------------- config


@pytest.mark.parametrize("rel", [
    ".git/HEAD",
    "sub/.git/config",
    ".hg/store",
    ".svn/entries",
    "__pycache__/mod.cpython-312.pyc",
    "pkg/__pycache__/mod.pyc",
    ".ipynb_checkpoints/z",
    "nb/.ipynb_checkpoints/a-checkpoint.ipynb",
    ".pytest_cache/v/cache",
    ".mypy_cache/x.json",
    "node_modules/left-pad/index.js",
    ".venv/bin/python",
    "venv/lib/x.py",
    "submit/run0001/braindump.yml",
    "submit/anything",
    ".studio/remote/x",
    "wf-scratch/a",
    "output/f.a",
    "wf-output/f.a",
    "run.stampede.db",
    "a.replicas.db",
    "run0001/braindump.yml",
    "sites.yml.studio-rename",
    ".studio-build-1234.def",
    "image.sif",
    "containers/image.sif",
    ".env",
    ".env.local",
    "conf/.env",
    "cert.pem",
    "server.key",
    "id_rsa",
    "id_rsa.pub",
    "id_ed25519",
    ".netrc",
    ".pgpass",
    "c.p12",
    "c.pfx",
    "credentials.json",
    "credentials-prod.json",
    "secrets.yaml",
    "api.token",
    ".pegasusrc",
    ".condor/tokens.d/t",
    ".~notebook.ipynb",
    ".studio-restore-abc123",
    "file.py.swp",
    "file.py~",
    ".DS_Store",
    ".#file.py",
    "4913",
    # secrets and credential stores (review round 2)
    "id_ecdsa",
    "keys/id_ecdsa.pub",
    "id_dsa",
    "kubeconfig",
    "kubeconfig-prod.yaml",
    "credentials",
    "credentials.conf",
    "conf/credentials.ini",
    "service-account.json",
    "gcp/service-account-ci.json",
    "application_default_credentials.json",
    ".git-credentials",
    ".npmrc",
    ".pypirc",
    "x509up_u1000",
    ".envrc",
    "prod.env",
    "infra/terraform.tfvars",
    "terraform.tfstate",
    "terraform.tfstate.backup",
    ".htpasswd",
    "store.jks",
    "release.keystore",
    ".my.cnf",
    "vault.kdbx",
    "client.ovpn",
    ".ssh/config",
    "home/.ssh/authorized_keys",
    ".aws/credentials",
    "cfg/.aws/config",
    ".kube/config",
    ".docker/config.json",
    ".gnupg/pubring.kbx",
    ".azure/msal_token_cache.json",
    "gcloud/credentials.db",
    "conf/gcloud/access_tokens.db",
    "tokens.d/condor-token",
])
def test_is_ignored(rel):
    from services.change_tracking import config

    assert config.is_ignored(rel) is True


@pytest.mark.parametrize("rel", [
    "README.md",
    "workflow_generator.py",
    "bin/wrapper.py",
    "data/input.csv",
    "analysis.ipynb",
    "src/submit.py",
    "output.txt",
    "notes/env.md",
    "Apptainer/image.def",
    "sites.yml",
    "pegasus.properties",
    "environment.yml",
    "docs/credentials-howto.md",
    "src/tokens.py",
    "envs/dev.yaml",
    "kube/deployment.yaml",
    "my.cnf.example",
])
def test_is_not_ignored(rel):
    from services.change_tracking import config

    assert config.is_ignored(rel) is False


_AGREEMENT_PATHS = [
    # (a sample of) everything above, plus look-alikes on both sides
    ".git/HEAD", "sub/.git/config", "pkg/__pycache__/m.pyc", "submit/x", "a/submit/x",
    ".studio/remote/x", "a/.studio/x", "output/f", "a/output/f", "wf-output/f",
    "run.stampede.db", "image.sif", ".env", ".env.local", "conf/.env", "prod.env",
    "id_rsa.pub", "id_ecdsa", "id_dsa", "kubeconfig", "credentials", "credentials.conf",
    "credentials-prod.json", "service-account-ci.json",
    "application_default_credentials.json", ".git-credentials", ".npmrc", ".pypirc",
    "x509up_u1000", ".envrc", "t.tfvars", "t.tfstate", "t.tfstate.backup", ".htpasswd",
    "a.jks", "a.keystore", ".my.cnf", "v.kdbx", "c.ovpn", ".ssh/config", "x/.aws/c",
    ".kube/config", ".docker/config.json", ".gnupg/k", ".azure/t", "gcloud/c",
    "a/tokens.d/t", ".condor/tokens.d/t", "secrets.yaml", "api.token", ".pegasusrc",
    "file.py~", ".#file.py", "4913",
    "README.md", "src/submit.py", "output.txt", "notes/env.md", "environment.yml",
    "docs/credentials-howto.md", "src/tokens.py", "kube/deployment.yaml",
    "my.cnf.example", "analysis.ipynb",
]


def test_is_ignored_agrees_with_exclude_lines(tmp_path):
    """is_ignored (watcher + staging filter) and EXCLUDE_LINES (git's own
    candidate walk) are two encodings of one rule set; git is the judge."""
    from services.change_tracking import config

    repo = tmp_path / "r"
    repo.mkdir()
    assert _raw_git("init", "-q", cwd=repo).returncode == 0
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "exclude").write_text("\n".join(config.EXCLUDE_LINES) + "\n")
    proc = subprocess.run(
        ["git", "-c", "core.excludesFile=/dev/null", "check-ignore", "--no-index",
         "-z", "--stdin"],
        cwd=repo, input=b"".join(p.encode() + b"\0" for p in _AGREEMENT_PATHS),
        capture_output=True,
        env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
    )
    assert proc.returncode in (0, 1), proc.stderr
    by_git = {p.decode() for p in proc.stdout.split(b"\0") if p}
    for rel in _AGREEMENT_PATHS:
        assert config.is_ignored(rel) == (rel in by_git), rel


def test_exclude_lines_cover_the_basics():
    from services.change_tracking import config

    text = "\n".join(config.EXCLUDE_LINES)
    for needle in (".git", "__pycache__", "*.sif", ".env", "braindump.yml"):
        assert needle in text, needle


@pytest.mark.parametrize("pid,ok", [
    ("abc", True),
    ("my-wf_1.2", True),
    ("A", True),
    ("x" * 100, True),
    ("x" * 101, False),
    ("", False),
    (".", False),
    ("..", False),
    ("-x", False),
    (".hidden", False),
    ("a/b", False),
    ("a b", False),
    ("a\x00b", False),
])
def test_valid_project_id(pid, ok):
    from services.change_tracking import config

    assert config.valid_project_id(pid) is ok


def test_split_project_path(tmp_path):
    from services.change_tracking import config

    root = Path(os.path.realpath(tmp_path)) / "workflows"
    (root / "p").mkdir(parents=True)
    (root / "p" / "a.txt").write_text("x")
    r = str(root)

    assert config.split_project_path(str(root / "p" / "a.txt"), r) == ("p", "a.txt")
    assert config.split_project_path(str(root / "p"), r) == ("p", "")
    # Nonexistent paths still split (deletes are reported after the fact).
    assert config.split_project_path(str(root / "q" / "new" / "f.txt"), r) == ("q", "new/f.txt")
    assert config.split_project_path(str(root / "p" / ".." / "q" / "x"), r) == ("q", "x")
    assert config.split_project_path(r, r) is None
    assert config.split_project_path(str(Path(r).parent / "elsewhere" / "f"), r) is None
    assert config.split_project_path("/etc/passwd", r) is None
    # A sibling whose name starts like the root is outside it.
    assert config.split_project_path(r + "2/p/a.txt", r) is None


def test_split_project_path_resolves_symlinked_paths(tmp_path):
    """macOS: /var is a symlink to /private/var — both spellings must agree."""
    from services.change_tracking import config

    real = Path(os.path.realpath(tmp_path)) / "workflows"
    (real / "p").mkdir(parents=True)
    link = Path(os.path.realpath(tmp_path)) / "link"
    link.symlink_to(real)
    assert config.split_project_path(str(link / "p" / "f.txt"), str(real)) == ("p", "f.txt")


def test_split_project_path_default_root(tmp_path, monkeypatch):
    from services.change_tracking import config

    home = Path(os.path.realpath(tmp_path)) / "home"
    (home / "workflows" / "p").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("STUDIO_WORKSPACE_DIR", str(home))
    assert config.projects_root() == str(home / "workflows")
    assert config.split_project_path(str(home / "workflows" / "p" / "x.py")) == ("p", "x.py")
    assert config.history_root() == str(home / ".studio" / "history")
    assert config.repo_path("p") == str(home / ".studio" / "history" / "p.git")


def test_enabled_reads_env_each_call(monkeypatch):
    from services.change_tracking import config

    monkeypatch.setenv("STUDIO_CHANGE_TRACKING", "0")
    assert config.enabled() is False
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING", "1")
    assert config.enabled() is True
    monkeypatch.delenv("STUDIO_CHANGE_TRACKING")
    assert config.enabled() is True


def test_claim_token(tmp_path, monkeypatch):
    import hashlib
    import hmac

    from services.change_tracking import config

    home = Path(os.path.realpath(tmp_path)) / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    monkeypatch.setenv("STUDIO_INTERNAL_SECRET", "s3cret")
    assert config.claim_token() == hmac.new(
        b"s3cret", b"studio-change-claim", hashlib.sha256).hexdigest()

    monkeypatch.delenv("STUDIO_INTERNAL_SECRET")
    tok = config.claim_token()
    assert tok and tok == config.claim_token()  # stable
    f = home / ".studio" / "history" / ".claim-token"
    assert f.read_text().strip() == tok
    assert stat.S_IMODE(f.stat().st_mode) == 0o600


# --------------------------------------------------------------------------- store


@pytest.fixture
def ws(tmp_path, monkeypatch):
    """A tmp workspace with tracking on; returns the workflows dir."""
    home = Path(os.path.realpath(tmp_path)) / "home"
    (home / "workflows").mkdir(parents=True)
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("STUDIO_WORKSPACE_DIR", str(home))
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING", "1")
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING_MAX_BYTES", "1000")
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING_QUIET_S", "0.2")
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING_MAX_WAIT_S", "1")
    monkeypatch.setenv("STUDIO_CHANGE_TRACKING_POLL_S", "3600")
    return home / "workflows"


def _raw_git(*args: str, cwd: str | os.PathLike | None = None) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    return subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-c", "user.name=Test",
         "-c", "user.email=test@example.invalid", "-c", "safe.directory=*", *args],
        cwd=cwd, env=env, capture_output=True,
    )


async def _tree(pid: str) -> list[tuple[str, str, str]]:
    """[(mode, type, path)] at the shadow repo's HEAD."""
    from services.change_tracking import store

    out = (await store.git(pid, "ls-tree", "-r", "-z", "HEAD")).decode()
    entries = []
    for rec in out.split("\0"):
        if not rec:
            continue
        meta, path = rec.split("\t", 1)
        mode, kind, _ = meta.split()
        entries.append((mode, kind, path))
    return entries


def _with_tracker(ws, body):
    """Run ``body(tracker)`` with a private tracker started on a real DB."""
    from db import Database
    from services.change_tracking.worker import ChangeTracker

    async def go():
        # <tmp>/home/workflows -> <tmp>/studio.db, outside the workspace.
        db = Database(db_path=str(ws.parent.parent / "studio.db"))
        await db.connect()
        tracker = ChangeTracker()
        await tracker.start(db)
        try:
            return await body(tracker, db)
        finally:
            await tracker.stop()
            await db.close()

    return asyncio.run(go())


def test_ensure_repo_is_bare_without_worktree(ws):
    from services.change_tracking import config, store

    (ws / "p").mkdir()
    (ws / "p" / "a.txt").write_text("x\n")

    repo = asyncio.run(store.ensure_repo("p"))
    assert repo == config.repo_path("p")
    assert store.repo_exists("p")
    assert not store.repo_exists("q")
    assert _raw_git("--git-dir", repo, "config", "--get", "core.bare").stdout.strip() == b"true"
    # core.worktree would pin the repo to one path; a rename would then
    # silently commit against the old location.
    assert _raw_git("--git-dir", repo, "config", "--get", "core.worktree").returncode != 0
    exclude = Path(repo, "info", "exclude").read_text()
    assert ".env" in exclude and "__pycache__" in exclude
    # Never a .git inside the user's project.
    assert not (ws / "p" / ".git").exists()
    assert stat.S_IMODE(os.stat(config.history_root()).st_mode) == 0o700
    # Idempotent.
    assert asyncio.run(store.ensure_repo("p")) == repo
    assert asyncio.run(store.head("p")) is None


def test_nested_repo_without_commits_does_not_break_commits(ws):
    (ws / "p").mkdir()
    (ws / "p" / "top.txt").write_text("top\n")
    (ws / "p" / "sub").mkdir()
    assert _raw_git("init", "-q", cwd=ws / "p" / "sub").returncode == 0
    (ws / "p" / "sub" / "inner.txt").write_text("inner\n")

    async def body(tracker, db):
        from services.change_tracking import store

        await tracker.flush("p")
        assert await store.head("p")
        (ws / "p" / "later.txt").write_text("later\n")
        await tracker.flush("p")
        return await _tree("p")

    tree = _with_tracker(ws, body)
    paths = {p for _, _, p in tree}
    assert {"top.txt", "later.txt"} <= paths
    assert not any(mode == "160000" or kind == "commit" for mode, kind, _ in tree), tree
    assert not any(p.startswith("sub/.git") for p in paths)


def test_over_cap_ignored_and_magic_named_files(ws):
    """Literal pathspecs: a file named like pathspec magic only adds itself.

    If pathspecs were interpreted, ``:(glob)*`` / ``*`` would match every file
    and pull in big.bin and .env past the size cap and ignore rules.
    """
    p = ws / "p"
    p.mkdir()
    (p / "small.txt").write_text("small\n")
    (p / "big.bin").write_bytes(b"\0" * 5000)
    (p / ".env").write_text("TOKEN=1\n")
    (p / ":(glob)*").write_text("magic name\n")
    (p / "*").write_text("star\n")

    async def body(tracker, db):
        await tracker.flush("p")
        return await _tree("p")

    paths = {path for _, _, path in _with_tracker(ws, body)}
    assert {"small.txt", ":(glob)*", "*"} <= paths
    assert "big.bin" not in paths
    assert ".env" not in paths


def test_show_file_log_and_diff_across_delete(ws):
    from services.change_tracking import store

    p = ws / "p"
    p.mkdir()
    (p / "keep.txt").write_text("keep\n")
    (p / "gone.txt").write_text("soon deleted\n")

    async def body(tracker, db):
        await tracker.flush("p")
        rev1 = await store.head("p")
        (p / "gone.txt").unlink()
        await tracker.flush("p")
        rev2 = await store.head("p")
        assert rev1 and rev2 and rev1 != rev2

        assert await store.show_file("p", rev1, "gone.txt") == b"soon deleted\n"
        assert await store.show_file("p", rev2, "gone.txt") is None
        assert await store.show_file("p", rev2, "keep.txt") == b"keep\n"
        assert await store.show_file("p", rev1, "never.txt") is None

        assert await store.resolve_rev("p", rev1[:7]) == rev1
        assert await store.resolve_rev("p", "0" * 40) is None

        entries = await store.log("p", path="gone.txt")
        assert [e["sha"] for e in entries][:1] == [rev2]
        top = entries[0]
        assert any(f["change_type"] == "delete" and f["path"] == "gone.txt"
                   for f in top["files"])
        for k in ("sha", "ts", "subject", "actor", "actor_source", "session_id", "files"):
            assert k in top, k

        d = await store.diff("p", rev2, "gone.txt")
        assert "-soon deleted" in d
        return True

    assert _with_tracker(ws, body)


def test_commit_rows_rebuild_matches_index(ws):
    from services.change_tracking import store

    p = ws / "p"

    async def body(tracker, db):
        p.mkdir()
        (p / "a.txt").write_text("a\n")
        await asyncio.sleep(0)  # let the watcher see a brand-new project
        for _ in range(100):
            await asyncio.sleep(0.1)
            if store.repo_exists("p") and await store.head("p"):
                break
        await tracker.flush("p")
        (p / "a.txt").write_text("a2\n")
        await tracker.flush("p")
        indexed = await db.list_file_changes("p")
        rebuilt = await store.commit_rows("p")
        return indexed, rebuilt

    indexed, rebuilt = _with_tracker(ws, body)

    def key(r):
        return (r["commit_sha"], r["path"], r["change_type"], r["actor"], r["actor_source"])

    # Baseline commits are excluded from both, so the two must agree exactly.
    assert {key(r) for r in rebuilt} == {key(r) for r in indexed}


def test_move_repo_archives_existing_target(ws):
    from services.change_tracking import config, store

    (ws / "a").mkdir()
    (ws / "a" / "f.txt").write_text("a\n")
    (ws / "b").mkdir()
    (ws / "b" / "f.txt").write_text("b\n")

    asyncio.run(store.ensure_repo("a"))
    asyncio.run(store.ensure_repo("b"))
    marker = Path(config.repo_path("b")) / "MARKER-B"
    marker.write_text("old b repo\n")

    assert asyncio.run(store.move_repo("a", "b")) is True
    assert not os.path.exists(config.repo_path("a"))
    assert os.path.isdir(config.repo_path("b"))
    assert not (Path(config.repo_path("b")) / "MARKER-B").exists()

    hist = Path(config.history_root())
    archived = [d for d in hist.iterdir() if d.name.startswith("b.git.archived-")]
    assert len(archived) == 1
    assert (archived[0] / "MARKER-B").read_text() == "old b repo\n"

    # Nothing to move -> False, and nothing created.
    assert asyncio.run(store.move_repo("nope", "nope2")) is False
    assert not os.path.exists(config.repo_path("nope2"))


def test_read_timeout_outside_worker_keeps_locks(ws, monkeypatch):
    """A history read that times out (or is cancelled by a client hanging up)
    must not delete index.lock: the worker may be mid-commit holding it. Only
    the worker's own git calls (store.OWNS_LOCKS) clear stale locks."""
    from services.change_tracking import config, store

    (ws / "p").mkdir()
    (ws / "p" / "a.txt").write_text("x\n")
    asyncio.run(store.ensure_repo("p"))
    lock = Path(config.repo_path("p")) / "index.lock"

    async def timeout(*a, **k):
        raise asyncio.TimeoutError

    monkeypatch.setattr(store, "communicate_or_kill", timeout)

    lock.write_text("")
    with pytest.raises(store.GitError):
        asyncio.run(store.git("p", "rev-parse", "HEAD"))
    assert lock.exists(), "a non-worker call removed the worker's lock"

    async def as_worker():
        store.OWNS_LOCKS.set(True)
        await store.git("p", "rev-parse", "HEAD")

    with pytest.raises(store.GitError):
        asyncio.run(as_worker())
    assert not lock.exists(), "the worker's timed-out call should clear its stale lock"
