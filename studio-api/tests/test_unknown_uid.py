"""A uid the image has no passwd entry for still gets an account.

`docker run -u 501:20` (local-test-instance.sh on a Mac) used to leave
getpwuid() empty, and Hadoop's login, which every SparkContext goes through,
died with "invalid null input: name". The entrypoint now serves an entry for
the uid through nss_wrapper.

These run the real apply_passwd_entry() from docker/entrypoint.sh with `id`
and `getent` faked, and the library search pointed at a stand-in file.
"""

from __future__ import annotations

import glob
import os
import re
import shutil
import subprocess

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_ENTRYPOINT = os.path.join(_REPO, "docker", "entrypoint.sh")
_LIB_SEARCH = "/usr/lib/*/libnss_wrapper.so /usr/lib/libnss_wrapper.so"

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None, reason="bash is required to run the entrypoint"
)


def _function() -> str:
    with open(_ENTRYPOINT, encoding="utf-8") as fh:
        script = fh.read()
    match = re.search(
        r"^apply_passwd_entry\(\) \{\n.*?^\}$", script, re.MULTILINE | re.DOTALL
    )
    assert match, "apply_passwd_entry() not found in docker/entrypoint.sh"
    assert _LIB_SEARCH in match.group(0), "library search path changed; update the test"
    return match.group(0)


def _run(tmp_path, *, known: str, lib: str | None, env: dict[str, str] | None = None):
    """Run apply_passwd_entry as uid 4242 gid 4243.

    ``known`` lists the "passwd X" / "group X" lookups that succeed. ``lib`` is
    the nss_wrapper path the search finds, or None for not installed.
    """
    fn = _function().replace(_LIB_SEARCH, lib or str(tmp_path / "absent.so"))
    fakes = (
        'id() { case "$1" in -u) echo 4242 ;; -g) echo 4243 ;; esac; }\n'
        'getent() { case " $FAKE_KNOWN " in *" $1:$2 "*) return 0 ;; esac; return 2; }\n'
    )
    show = (
        'printf "%s\\n%s\\n%s\\n" "${LD_PRELOAD:-}" "${NSS_WRAPPER_PASSWD:-}" '
        '"${NSS_WRAPPER_GROUP:-}"'
    )
    base = {
        k: v for k, v in os.environ.items()
        if not k.startswith("NSS_WRAPPER") and k not in ("LD_PRELOAD", "USER")
    }
    proc = subprocess.run(
        ["bash", "-c", f"set -euo pipefail\n{fakes}{fn}\napply_passwd_entry\n"
         f"bash -c '{show}'"],
        capture_output=True,
        text=True,
        env={**base, "TMPDIR": str(tmp_path), "HOME": "/home/me",
             "FAKE_KNOWN": known, **(env or {})},
    )
    preload, passwd, group = (proc.stdout.split("\n") + ["", "", ""])[:3]
    return proc, preload, passwd, group


def _stand_in_lib(tmp_path) -> str:
    lib = tmp_path / "libnss_wrapper.so"
    lib.write_text("")
    return str(lib)


def test_a_uid_that_resolves_is_left_alone(tmp_path):
    """sssd in production, the image's studio entry for 1000 locally."""
    proc, preload, passwd, _ = _run(
        tmp_path, known="passwd:4242", lib=_stand_in_lib(tmp_path)
    )
    assert proc.returncode == 0, proc.stderr
    assert (preload, passwd) == ("", "")
    assert not (tmp_path / "studio-nss-4242").exists()


def test_an_unknown_uid_gets_an_entry_with_studio_home(tmp_path):
    lib = _stand_in_lib(tmp_path)
    proc, preload, passwd, group = _run(
        tmp_path, known="", lib=lib, env={"USER": "brendan"}
    )
    assert proc.returncode == 0, proc.stderr
    # Exported, so supervisord and every kernel it starts inherit it.
    assert preload == lib
    lines = open(passwd, encoding="utf-8").read().splitlines()
    # The image's own accounts still resolve; the new one comes last, with
    # $HOME as its home so Java's user.home needs no override.
    assert lines[-1] == "brendan:x:4242:4243::/home/me:/bin/bash"
    with open("/etc/passwd", encoding="utf-8") as fh:
        assert lines[:-1] == fh.read().splitlines()
    assert open(group, encoding="utf-8").read().splitlines()[-1] == "brendan:x:4243:"
    assert oct(os.stat(os.path.dirname(passwd)).st_mode & 0o777) == "0o700"


def test_a_known_gid_is_not_added_again(tmp_path):
    _, _, _, group = _run(
        tmp_path, known="group:4243", lib=_stand_in_lib(tmp_path), env={"USER": "me"}
    )
    with open("/etc/group", encoding="utf-8") as fh:
        assert open(group, encoding="utf-8").read().splitlines() == fh.read().splitlines()


@pytest.mark.parametrize("user, known", [(None, ""), ("root", "passwd:root")])
def test_the_name_never_shadows_another_account(tmp_path, user, known):
    env = {"USER": user} if user else {}
    _, _, passwd, _ = _run(tmp_path, known=known, lib=_stand_in_lib(tmp_path), env=env)
    last = open(passwd, encoding="utf-8").read().splitlines()[-1]
    assert last.startswith("studio-4242:x:4242:4243:")


def test_an_existing_preload_is_kept(tmp_path):
    lib = _stand_in_lib(tmp_path)
    _, preload, _, _ = _run(
        tmp_path, known="", lib=lib, env={"LD_PRELOAD": "/x/other.so"}
    )
    assert preload == f"{lib} /x/other.so"


def test_without_nss_wrapper_it_warns_and_carries_on(tmp_path):
    proc, preload, passwd, _ = _run(tmp_path, known="", lib=None)
    assert proc.returncode == 0
    assert "no passwd entry" in proc.stderr
    assert (preload, passwd) == ("", "")


_REAL_LIB = (glob.glob("/usr/lib/*/libnss_wrapper.so") or [None])[0]


@pytest.mark.skipif(_REAL_LIB is None, reason="libnss-wrapper is not installed")
def test_the_real_wrapper_resolves_the_uid(tmp_path):
    """In the image: the entry is what getpwuid() returns, which is what the
    JVM (and so Hadoop's login) asks for."""
    _, preload, passwd, group = _run(tmp_path, known="", lib=_REAL_LIB, env={"USER": "me"})
    out = subprocess.run(
        ["getent", "passwd", "4242"],
        capture_output=True, text=True,
        env={"LD_PRELOAD": preload, "NSS_WRAPPER_PASSWD": passwd,
             "NSS_WRAPPER_GROUP": group, "PATH": os.environ.get("PATH", "")},
    )
    assert out.stdout.strip() == "me:x:4242:4243::/home/me:/bin/bash"
