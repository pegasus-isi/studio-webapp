"""services/annex: the user's HTCondor annex, as htcondor annex status reads it."""

from __future__ import annotations

import asyncio

from services import annex


def _request(rid, status=1):
    return {"hpc_annex_name": "alice", "hpc_annex_request_id": rid, "JobStatus": status}


def _slot(rid, cpus=8, busy=(2, 1), start=1000, stop=5000):
    return {
        "Name": f"slot1@node-{rid}",
        "PartitionableSlot": True,
        "TotalSlotCpus": cpus,
        "ChildCpus": list(busy),
        "DaemonStartTime": start,
        "DaemonStopTime": stop,
        "hpc_annex_request_id": rid,
    }


def test_summarize_nothing_requested():
    s = annex.summarize("alice", [], [], [])
    assert s["established"] is False
    assert s["nodes"] == 0 and s["total_cpus"] == 0
    assert s["requests"] == {"total": 0, "pending": 0, "active": 0, "retired": 0, "held": 0, "untracked": 0}
    assert s["jobs"] == {"total": 0, "running": 0, "idle": 0, "held": 0}


def test_summarize_states_mirror_upstream():
    # r1: slots registered -> active; r2: granted (idle request job) but no
    # slots -> retired; r3: request job not idle -> pending.
    s = annex.summarize(
        "alice",
        [_request("r1"), _request("r2"), _request("r3", status=2)],
        [_slot("r1"), _slot("r1", start=900, stop=4000)],
        [{"JobStatus": 2}, {"JobStatus": 1}, {"JobStatus": 5}],
    )
    assert s["established"] is True
    assert s["nodes"] == 2
    assert s["total_cpus"] == 16
    assert s["busy_cpus"] == 6
    assert s["requests"] == {"total": 3, "pending": 1, "active": 1, "retired": 1, "held": 0, "untracked": 0}
    assert s["jobs"] == {"total": 3, "running": 1, "idle": 1, "held": 1}
    assert s["oldest_started_at"] == 900
    assert s["oldest_retires_at"] == 4000


def test_summarize_ignores_dynamic_slots_and_is_case_insensitive():
    dyn = {"name": "slot1_1@node", "partitionableslot": False, "totalslotcpus": 4,
           "hpc_annex_request_id": "r1"}
    s = annex.summarize("alice", [_request("r1")], [_slot("r1"), dyn], [])
    assert s["nodes"] == 1 and s["total_cpus"] == 8


def test_summarize_lists_each_node():
    """The node list behind the card's totals (#713): one entry per node, from
    its partitionable slot, as condor_status -json writes the attributes."""
    vm = {
        **_slot("r1", cpus=4, busy=(1,)),
        "Machine": "82472384-1d13-47e9-99a2-6da040717b19-node1.novalocal",
        "OpSysAndVer": "Rocky9", "Arch": "X86_64",
        "TotalSlotMemory": 7681, "ChildMemory": [1024],
        "TotalSlotDisk": 33488884.0, "Disk": 28246004,
        "HasSingularity": True, "NumDynamicSlots": 1,
        "MyAddress": "<23.134.233.66:40529?CCBID=x&addrs=23.134.233.66-40529+[2001-400--1]-40529&noUDP>",
    }
    old = {**_slot("gone", cpus=2, busy=()), "Machine": "studio", "Disk": 4_000_000,
           "TotalSlotDisk": 4_000_000, "HasSingularity": False}
    dyn = {"Name": "slot1_1@node1", "PartitionableSlot": False, "hpc_annex_request_id": "r1"}
    s = annex.summarize("alice", [_request("r1")], [vm, old, dyn], [])
    nodes = {n["name"]: n for n in s["node_list"]}
    assert list(nodes) == sorted(nodes) and len(nodes) == 2
    n1 = nodes["82472384-1d13-47e9-99a2-6da040717b19-node1.novalocal"]
    assert n1["os"] == "Rocky9" and n1["address"] == "23.134.233.66"
    assert (n1["cpus"], n1["busy_cpus"], n1["steps"]) == (4, 1, 1)
    assert (n1["memory_mb"], n1["busy_memory_mb"]) == (7681, 1024)
    assert (n1["disk_mb"], n1["free_disk_mb"]) == (32703, 27583)
    assert n1["apptainer"] is True and n1["untracked"] is False
    assert n1["started_at"] == 1000 and n1["retires_at"] == 5000
    st = nodes["studio"]
    assert st["untracked"] is True and st["apptainer"] is False and st["disk_mb"] == 3906


def test_get_status_not_enabled(monkeypatch):
    annex._cache["data"] = None
    monkeypatch.setattr(annex, "_config", {"enabled": "", "collector": ""})
    monkeypatch.setattr(annex, "annex_name", lambda: "alice")
    s = asyncio.run(annex.get_status(force=True))
    assert s["available"] is False
    assert "not enabled" in s["error"]
    assert s["name"] == "alice"


def test_get_status_queries_and_caches(monkeypatch):
    annex._cache["data"] = None
    monkeypatch.setattr(annex, "_config", {"enabled": "true", "collector": "ap:9618?sock=ap_collector", "require_job": "true"})
    monkeypatch.setattr(annex, "annex_name", lambda: "alice")
    calls = []

    async def fake_run(cmd, timeout=0):
        calls.append(cmd)
        if cmd[0] == "condor_status":
            assert cmd[cmd.index("-pool") + 1] == "ap:9618?sock=ap_collector"
            assert 'AnnexName == "alice"' in cmd
            return [_slot("r1")], None
        if "hpc_annex_name ==" in " ".join(cmd):
            return [_request("r1")], None
        return [{"JobStatus": 2}], None

    monkeypatch.setattr(annex, "_run_json", fake_run)

    async def go():
        first = await annex.get_status(force=True)
        second = await annex.get_status()
        return first, second

    first, second = asyncio.run(go())
    assert first["available"] is True
    assert first["established"] is True and first["jobs"]["running"] == 1
    assert first["requires_jobs"] is True
    assert second is first
    assert len(calls) == 3


def test_get_status_collector_down_is_unknown_not_empty(monkeypatch):
    # The annex collector always runs on the access point, so failing to
    # reach it is an outage; an empty slot list would retire every request.
    annex._cache["data"] = None
    monkeypatch.setattr(annex, "_config", {"enabled": "true", "collector": "ap:9618"})
    monkeypatch.setattr(annex, "annex_name", lambda: "alice")

    async def fake_run(cmd, timeout=0):
        if cmd[0] == "condor_status":
            return None, "condor_status failed"
        return [_request("r1")], None

    monkeypatch.setattr(annex, "_run_json", fake_run)
    s = asyncio.run(annex.get_status(force=True))
    assert s["available"] is False
    assert s["error"] == "condor_status failed"
    assert "requests" not in s


def test_get_status_refuses_odd_name(monkeypatch):
    annex._cache["data"] = None
    monkeypatch.setattr(annex, "annex_name", lambda: 'x" || true')
    s = asyncio.run(annex.get_status(force=True))
    assert s["available"] is False and "unusable" in s["error"]


def test_deployment_detection(monkeypatch, tmp_path):
    from services import site_config

    for var in ("STUDIO_DEPLOYMENT", "STUDIO_SITE_CATALOG_FILE", "STUDIO_SITE_CATALOG"):
        monkeypatch.delenv(var, raising=False)
    assert site_config.deployment() == "hosted"
    monkeypatch.setenv("STUDIO_SITE_CATALOG", "unity.yml")
    assert site_config.deployment() == "ood"
    monkeypatch.delenv("STUDIO_SITE_CATALOG")
    cat = tmp_path / "site.yml"
    cat.write_text("sites: []\n")
    monkeypatch.setenv("STUDIO_SITE_CATALOG_FILE", str(cat))
    assert site_config.deployment() == "ood"
    monkeypatch.setenv("STUDIO_DEPLOYMENT", "HOSTED")
    assert site_config.deployment() == "hosted"


# --- bundle and actions (#534) ---


def _fake_create(tmp_path, monkeypatch, rc=0, queue=None):
    """`queue` is the schedd's view of the request jobs, as working
    directories; None means the schedd cannot be asked."""
    class _Calls(list):
        pass

    calls = _Calls()
    in_queue = [] if queue is None else queue

    async def run_json(cmd):
        calls.append((cmd, None))
        if queue is False:
            return None, "schedd down"
        return [{"Iwd": d} for d in in_queue], None

    monkeypatch.setattr(annex, "_run_json", run_json)

    async def run(cmd, timeout, cwd=None):
        calls.append((cmd, cwd))
        if cmd[:3] == ["htcondor", "annex", "create"] and rc == 0:
            (__import__("pathlib").Path(cwd) / f"annex-{cmd[3]}.tar").write_bytes(b"tar!")
            return 0, "Please copy the file annex-alice.tar to the HPC system"
        if cmd[:3] == ["htcondor", "annex", "shutdown"]:
            return 0, "done"
        return rc, "annex create failed: no token"

    monkeypatch.setattr(annex, "_run_text", run)
    monkeypatch.setattr(annex, "annex_name", lambda: "alice")
    monkeypatch.setenv("STUDIO_ANNEX_DIR", str(tmp_path / "annex"))
    monkeypatch.setenv("STUDIO_DEPLOYMENT", "hosted")
    calls.in_queue = in_queue  # type: ignore[attr-defined]
    return calls


def test_create_bundle_keeps_newest_only(tmp_path, monkeypatch):
    calls = _fake_create(tmp_path, monkeypatch)
    first = asyncio.run(annex.create_bundle())
    # No request job uses the first directory any more, so it can go.
    assert first["ok"] and first["bundle"]["filename"] == "annex-alice.tar"
    # A second create replaces the first (each holds a live token), even
    # within the same second: directories are unique, not timestamps.
    second = asyncio.run(annex.create_bundle())
    assert second["bundle"]["path"] != first["bundle"]["path"]
    assert len(list((tmp_path / "annex").iterdir())) == 1
    assert annex.current_bundle()["path"] == second["bundle"]["path"]
    # Nothing is left staging, and staging is never "current".
    (tmp_path / "annex" / ".staging-x").mkdir()
    (tmp_path / "annex" / ".staging-x" / "annex-alice.tar").write_bytes(b"half")
    assert annex.current_bundle()["path"] == second["bundle"]["path"]
    assert all(
        cmd[:3] == ["htcondor", "annex", "create"] or cmd[0] == "condor_q" for cmd, _ in calls
    )


def test_create_bundle_failure_leaves_nothing(tmp_path, monkeypatch):
    _fake_create(tmp_path, monkeypatch, rc=1)
    res = asyncio.run(annex.create_bundle())
    assert res["ok"] is False and "no token" in res["error"]
    assert annex.current_bundle() is None


def test_create_bundle_with_empty_queue_is_said_plainly(tmp_path, monkeypatch):
    _fake_create(tmp_path, monkeypatch)

    async def run(cmd, timeout, cwd=None):
        return 1, "No jobs for 'alice' are in the queue. Use 'htcondor job submit --annex-name' to add them first."

    monkeypatch.setattr(annex, "_run_text", run)
    res = asyncio.run(annex.create_bundle())
    assert res["ok"] is False
    assert res["error"].startswith("Nothing is queued for your annex yet")
    assert "htcondor job submit" not in res["error"]


def test_bundle_endpoints(client, tmp_path, monkeypatch):
    _fake_create(tmp_path, monkeypatch)
    assert client.get("/api/provisioning/annex/bundle").status_code == 404
    res = client.post("/api/provisioning/annex/bundle")
    assert res.status_code == 200 and res.json()["bundle"]["filename"] == "annex-alice.tar"
    dl = client.get("/api/provisioning/annex/bundle")
    assert dl.status_code == 200 and dl.content == b"tar!"
    assert "attachment" in dl.headers["content-disposition"]
    assert "annex-alice.tar" in dl.headers["content-disposition"]
    res = client.post("/api/provisioning/annex/shutdown")
    assert res.status_code == 200 and res.json()["ok"] is True


def test_annex_actions_refused_on_ood(client, tmp_path, monkeypatch):
    _fake_create(tmp_path, monkeypatch)
    monkeypatch.setenv("STUDIO_DEPLOYMENT", "ood")
    assert client.post("/api/provisioning/annex/bundle").status_code == 404
    assert client.post("/api/provisioning/annex/shutdown").status_code == 404
    assert client.get("/api/provisioning/annex/bundle").status_code == 404


# --- the VM version of the setup file (#704) ---


def _real_bundle(path, top="annex-alice"):
    """A tarball laid out like `htcondor annex create`'s."""
    import io
    import tarfile

    files = {
        "annex.record": b"JOB_NAME=alice\n",
        "annex.token": b"secret-token\n",
        "annex-setup.sh": b"#!/bin/bash\necho setup\n",
    }
    with tarfile.open(path, "w") as tar:
        d = tarfile.TarInfo(top)
        d.type = tarfile.DIRTYPE
        d.mode = 0o755
        tar.addfile(d)
        for name, data in files.items():
            info = tarfile.TarInfo(f"{top}/{name}")
            info.size = len(data)
            info.mode = 0o755 if name.endswith(".sh") else 0o600
            tar.addfile(info, io.BytesIO(data))
    return files


def test_vm_bundle_adds_the_join_script(tmp_path):
    import io
    import tarfile

    src = tmp_path / "annex-alice.tar"
    files = _real_bundle(src)
    name, data = annex.vm_bundle({"path": str(src)})
    assert name == "annex-alice-vm.tar"
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        names = tar.getnames()
        # Everything the cluster version has, unchanged and in one directory,
        # so `sudo ./annex-alice/vm-join.sh` finds its files beside it.
        for f, content in files.items():
            assert tar.extractfile(f"annex-alice/{f}").read() == content
        assert tar.getmember("annex-alice/annex.token").mode == 0o600
        join = tar.getmember("annex-alice/vm-join.sh")
        assert join.mode == 0o755
        assert tar.extractfile(join).read() == annex.VM_JOIN_SCRIPT.read_bytes()
        assert names.count("annex-alice/vm-join.sh") == 1


def test_vm_bundle_refuses_an_unexpected_layout(tmp_path):
    import io
    import tarfile

    src = tmp_path / "annex-alice.tar"
    with tarfile.open(src, "w") as tar:
        for name in ("a/annex.record", "b/annex.token"):
            info = tarfile.TarInfo(name)
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))
    try:
        annex.vm_bundle({"path": str(src)})
    except ValueError as e:
        assert "layout" in str(e)
    else:
        raise AssertionError("a two-directory tarball was accepted")


def test_vm_bundle_endpoint(client, tmp_path, monkeypatch):
    import io
    import tarfile
    from pathlib import Path

    _fake_create(tmp_path, monkeypatch)
    assert client.get("/api/provisioning/annex/vm-bundle").status_code == 404
    res = client.post("/api/provisioning/annex/bundle")
    path = Path(res.json()["bundle"]["path"])
    # The fake create writes "tar!", which is not a tarball: said, not a 500.
    bad = client.get("/api/provisioning/annex/vm-bundle")
    assert bad.status_code == 502 and "VM setup file" in bad.json()["detail"]
    _real_bundle(path)
    dl = client.get("/api/provisioning/annex/vm-bundle")
    assert dl.status_code == 200
    assert 'filename="annex-alice-vm.tar"' in dl.headers["content-disposition"]
    assert "attachment" in dl.headers["content-disposition"]
    with tarfile.open(fileobj=io.BytesIO(dl.content)) as tar:
        assert "annex-alice/vm-join.sh" in tar.getnames()
    monkeypatch.setenv("STUDIO_DEPLOYMENT", "ood")
    assert client.get("/api/provisioning/annex/vm-bundle").status_code == 404


def test_vm_join_script_is_valid_shell_and_keeps_its_fixes():
    import shutil
    import subprocess

    text = annex.VM_JOIN_SCRIPT.read_text()
    if shutil.which("bash"):
        subprocess.run(["bash", "-n", str(annex.VM_JOIN_SCRIPT)], check=True)
    # Each line below was a failure on a real VM before it was there.
    assert "STARTD_NOCLAIM_SHUTDOWN = 0" in text  # idle node exits, VM keeps billing
    assert 'ln -s ../lib "$t/$top/usr/libexec/lib"' in text  # Ubuntu tarball RPATH
    assert "Restart=on-failure" in text  # a clean condor_off stays down
    # Pegasus finds apptainer with `which`; the node's copy was only HTCondor's (#707).
    assert 'ln -sfn "$A/usr/libexec/apptainer" /usr/bin/apptainer' in text
    # Administrators run /usr/bin/apptainer as root: its target must not be
    # writable by studio-annex, which owns everything under $D.
    assert "A=/opt/studio-annex/apptainer" in text and "chown -R root:root /opt/studio-annex" in text
    # ...and root unpacks it from its own download, never from the user's cached
    # tarball, which any workflow step could have replaced before a rerun.
    assert 'tar xzf "$tarball" -C "$u" --no-same-owner --no-same-permissions' in text
    assert 'tar xzf "$f" -C "$t"' not in text.split("as_annex 'for f in")[0]
    # Everything comes from the setup file and HTCondor's tarball, not a package repo.
    assert "install apptainer" not in text and "apt-get install" not in text
    # /etc/os-release defines NAME; a script variable of that name was clobbered.
    assert "$NAME" not in text and "${NAME}" not in text


def test_status_reports_bundle(tmp_path, monkeypatch):
    _fake_create(tmp_path, monkeypatch)
    annex._cache["data"] = None
    monkeypatch.setattr(annex, "_config", {"enabled": "", "collector": ""})
    asyncio.run(annex.create_bundle())
    s = asyncio.run(annex.get_status(force=True))
    assert s["bundle"]["filename"] == "annex-alice.tar"



# --- the first live annex test (#558) ---


def test_create_runs_where_the_bundle_is_published(tmp_path, monkeypatch):
    """The request job's working directory is where the command ran, and the
    schedd restarts it there, so that directory must be the published one,
    never a staging directory renamed afterwards."""
    calls = _fake_create(tmp_path, monkeypatch)
    res = asyncio.run(annex.create_bundle())
    cwd = next(c for cmd, c in calls if cmd[:3] == ["htcondor", "annex", "create"])
    assert res["bundle"]["path"] == str(__import__("pathlib").Path(cwd) / "annex-alice.tar")
    assert __import__("pathlib").Path(cwd).is_dir()
    assert not (__import__("pathlib").Path(cwd) / annex.CREATING).exists()


def test_create_keeps_a_directory_a_request_still_runs_in(tmp_path, monkeypatch):
    calls = _fake_create(tmp_path, monkeypatch)
    first = asyncio.run(annex.create_bundle())
    first_dir = str(__import__("pathlib").Path(first["bundle"]["path"]).parent)
    calls.in_queue.append(first_dir)
    second = asyncio.run(annex.create_bundle())
    assert __import__("pathlib").Path(first_dir).is_dir()  # still in use
    assert annex.current_bundle()["path"] == second["bundle"]["path"]


def test_create_deletes_nothing_when_the_schedd_cannot_be_asked(tmp_path, monkeypatch):
    _fake_create(tmp_path, monkeypatch, queue=False)
    first = asyncio.run(annex.create_bundle())
    asyncio.run(annex.create_bundle())
    assert __import__("pathlib").Path(first["bundle"]["path"]).is_file()


def test_unfinished_bundle_is_not_current(tmp_path, monkeypatch):
    _fake_create(tmp_path, monkeypatch)
    d = tmp_path / "annex" / "20261020-000000-abcd"
    d.mkdir(parents=True)
    (d / "annex-alice.tar").write_bytes(b"half")
    (d / annex.CREATING).touch()
    assert annex.current_bundle() is None


def test_summarize_reports_a_held_request_and_its_reason():
    held = _request("r1", status=5)
    held["HoldReason"] = 'Cannot access initial working directory "/x"'
    s = annex.summarize("alice", [held], [], [])
    assert s["requests"]["held"] == 1 and s["requests"]["pending"] == 0
    assert "initial working directory" in s["hold_reason"]
    assert s["established"] is False


def test_summarize_ignores_removed_and_completed_requests():
    s = annex.summarize("alice", [_request("r1", status=3), _request("r2", status=4)], [], [])
    assert s["requests"]["total"] == 0 and s["requests"]["pending"] == 0


def test_close_requests_removes_this_annexs_request_jobs(tmp_path, monkeypatch):
    _fake_create(tmp_path, monkeypatch)
    seen = []

    async def run(cmd, timeout, cwd=None):
        seen.append(cmd)
        return 0, "All jobs matching constraint have been marked for removal"

    monkeypatch.setattr(annex, "_run_text", run)
    res = asyncio.run(annex.close_requests())
    assert res["ok"] is True
    assert seen == [["condor_rm", "-constraint", 'hpc_annex_name == "alice"']]


def test_close_endpoint(client, tmp_path, monkeypatch):
    _fake_create(tmp_path, monkeypatch)

    async def run(cmd, timeout, cwd=None):
        return 1, "Couldn't find/remove all jobs matching constraint"

    monkeypatch.setattr(annex, "_run_text", run)
    assert client.post("/api/provisioning/annex/close").json()["ok"] is True
    monkeypatch.setenv("STUDIO_DEPLOYMENT", "ood")
    assert client.post("/api/provisioning/annex/close").status_code == 404


def test_shutdown_runs_on_the_access_point(tmp_path, monkeypatch):
    """Annex nodes are reached through the AP's connection broker, which
    connects back to the asker; from the pod that never completes (#564)."""
    from services import remote_exec

    _fake_create(tmp_path, monkeypatch)
    seen = {}

    async def remote(argv, *, cwd, scratch_dir, timeout=None):
        seen["argv"] = argv
        return 0, "Shutting down annex 'alice'"

    async def local(cmd, timeout, cwd=None):
        raise AssertionError("shutdown must not run in the pod when the AP is reachable")

    monkeypatch.setattr(remote_exec, "available", lambda: True)
    monkeypatch.setattr(remote_exec, "run_on_submit_host", remote)
    monkeypatch.setattr(annex, "_run_text", local)
    assert asyncio.run(annex.shutdown())["ok"] is True
    assert seen["argv"] == ["htcondor", "annex", "shutdown", "alice"]


def test_shutdown_falls_back_to_the_pod(tmp_path, monkeypatch):
    from services import remote_exec

    calls = _fake_create(tmp_path, monkeypatch)
    monkeypatch.setattr(remote_exec, "available", lambda: False)
    assert asyncio.run(annex.shutdown())["ok"] is True
    assert ["htcondor", "annex", "shutdown", "alice"] in [c for c, _ in calls]


def test_summarize_counts_gpus(tmp_path=None):
    """A GPU node's partitionable slot advertises TotalSlotGPUs, and its
    claimed children ChildGPUs (#570); a CPU node has neither."""
    gpu = _slot("r1", cpus=10, busy=(2,))
    gpu.update({"TotalSlotGPUs": 1, "ChildGPUs": [1]})
    s = annex.summarize("alice", [_request("r1")], [gpu, _slot("r1")], [])
    assert s["total_gpus"] == 1 and s["busy_gpus"] == 1
    assert annex.summarize("alice", [_request("r1")], [_slot("r1")], [])["total_gpus"] == 0


def test_bundle_request_open_is_its_own_request_not_any(tmp_path, monkeypatch):
    """A setup file's request is the one running in the file's directory;
    another open request must not make this file look usable (#574)."""
    _fake_create(tmp_path, monkeypatch)
    asyncio.run(annex.create_bundle())
    bundle_dir_ = str(__import__("pathlib").Path(annex.current_bundle()["path"]).parent)
    monkeypatch.setattr(annex, "_config", None, raising=False)

    async def config():
        return {"enabled": True, "collector": "ap:9618", "require_job": True}

    def make_query(dirs):
        async def run_json(cmd):
            if cmd[0] == "condor_q" and "hpc_annex_name" in " ".join(cmd):
                return [{"JobStatus": 2, "Iwd": d, "hpc_annex_request_id": f"r{i}"} for i, d in enumerate(dirs)], None
            return [], None
        return run_json

    monkeypatch.setattr(annex, "_condor_config", config)
    monkeypatch.setattr(annex, "_run_json", make_query([str(tmp_path / "some-other-dir")]))
    annex._cache["data"] = None
    s = asyncio.run(annex.get_status(force=True))
    assert s["bundle"]["request_open"] is False
    assert "_open_request_dirs" not in s

    monkeypatch.setattr(annex, "_run_json", make_query([bundle_dir_]))
    s = asyncio.run(annex.get_status(force=True))
    assert s["bundle"]["request_open"] is True


def test_summarize_reports_nodes_from_a_closed_request_apart():
    """A node from a setup file whose request was closed still counts as
    capacity, but not as an active request (#584)."""
    s = annex.summarize("alice", [_request("r2", status=2)], [_slot("r-closed")], [])
    assert s["established"] is True and s["nodes"] == 1 and s["total_cpus"] == 8
    assert s["requests"]["active"] == 0 and s["requests"]["untracked"] == 1
    assert s["requests"]["total"] == 1 and s["requests"]["pending"] == 1
    assert s["untracked_nodes"] == 1


def test_summarize_matches_a_request_id_condor_q_left_as_an_expression():
    """`htcondor annex create` sets hpc_annex_request_id = GlobalJobId, and
    condor_q -json prints it unevaluated. The node carries the evaluated id,
    so it must match through GlobalJobId, or a live request's node reads as
    coming from a closed one (seen on the hosted AP, 2026-12-07)."""
    gid = "ap.pegasus-ai.org#18877.0#1796501885"
    req = {
        "hpc_annex_name": "alice",
        "hpc_annex_request_id": "/Expr(GlobalJobID)/",
        "GlobalJobId": gid,
        "JobStatus": 1,
    }
    s = annex.summarize("alice", [req], [_slot(gid)], [])
    assert s["established"] is True and s["nodes"] == 1
    assert s["untracked_nodes"] == 0 and s["requests"]["untracked"] == 0
    assert s["requests"]["total"] == 1


def test_request_id_prefers_a_literal_value():
    assert annex._request_id({"hpc_annex_request_id": "r1", "globaljobid": "g"}) == "r1"
    assert annex._request_id({"hpc_annex_request_id": "/Expr(GlobalJobId)/"}) == "/Expr(GlobalJobId)/"


def test_image_condor_config_names_the_annex_token_domain():
    """`htcondor annex status` counts only slots authenticated as
    <user>@$(ANNEX_TOKEN_DOMAIN); unset, that was the pod's hostname and the
    command reported no nodes while three were connected (#711)."""
    from pathlib import Path

    conf = Path(__file__).resolve().parents[2] / "docker" / "htcondor" / "90-studio.conf"
    lines = [line.split("#", 1)[0].strip() for line in conf.read_text().splitlines()]
    assert "ANNEX_TOKEN_DOMAIN = studio.pegasus-ai.org" in lines
