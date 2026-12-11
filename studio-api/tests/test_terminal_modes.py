"""Terminal modes a crashed full-screen program leaves on (#736).

A TUI that dies without restoring the terminal leaves xterm.js in mouse
tracking mode, so every mouse movement types `35;col;rowM` at the bash prompt,
and the scrollback replay put a reloaded page straight back into that mode.
The session now turns those modes off once the shell has the terminal back.
"""

from __future__ import annotations

import asyncio
import shutil
import sys
import time

import pytest

from services import terminal_sessions as ts


class _Proc:
    pid = 4242


def _session(type: str = "bash", shell_fg: bool = True) -> ts.TerminalSession:
    s = ts.TerminalSession("t", type, "Terminal", _Proc(), -1)  # type: ignore[arg-type]
    s._shell_in_foreground = lambda: shell_fg  # type: ignore[method-assign]
    return s


ENABLE = "\x1b[?1049h\x1b[?1000h\x1b[?1002h\x1b[?1003h\x1b[?1006h\x1b[?1004h"


def test_modes_left_on_are_turned_off_when_the_shell_is_back():
    s = _session()
    out = s._ingest((ENABLE + "tui output, then a crash\r\n$ ").encode())
    for n in (1000, 1002, 1003, 1004, 1006):
        assert f"\x1b[?{n}l" in out
    assert out.endswith("\x1b[?1049l\x1b[?25h")
    # The scrollback ends with them off too, so a reload does not re-enable.
    assert s.snapshot() == out


def test_running_program_keeps_its_modes():
    s = _session(shell_fg=False)
    out = s._ingest(ENABLE.encode())
    assert out == ENABLE
    # ...and they are restored once it has gone.
    s._shell_in_foreground = lambda: True  # type: ignore[method-assign]
    out = s._ingest(b"$ ")
    assert "\x1b[?1003l" in out


def test_clean_exit_adds_nothing():
    s = _session()
    seq = "\x1b[?1000h\x1b[?1006hwork\x1b[?1006l\x1b[?1000l$ "
    assert s._ingest(seq.encode()) == seq


def test_combined_and_split_sequences_are_tracked():
    s = _session(shell_fg=False)
    s._ingest(b"\x1b[?1000;10")
    s._ingest(b"06h")
    assert s._modes_on == {1000, 1006}


def test_bracketed_paste_is_left_to_bash():
    s = _session()
    seq = "\x1b[?2004h$ "
    assert s._ingest(seq.encode()) == seq


def test_tool_sessions_are_not_touched():
    # There the session process *is* the TUI; its modes are its own.
    s = _session(type="tool:opencode")
    assert s._ingest(ENABLE.encode()) == ENABLE


@pytest.mark.skipif(
    not sys.platform.startswith("linux") or shutil.which("bash") is None,
    reason="tcgetpgrp on a PTY master reports the slave's foreground group on Linux",
)
def test_real_pty_restores_after_a_program_dies_with_modes_on():
    async def run() -> str:
        s = ts.create(type="bash", command=["bash", "--norc", "-i"], label="t")
        try:
            # An external program (not the printf builtin) that enables mouse
            # tracking and is killed before it can turn it off.
            s.write(
                "sh -c \"printf '\\033[?1000h\\033[?1006h'; kill -9 \\$\\$\"\n"
            )
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                await asyncio.sleep(0.1)
                if "\x1b[?1000l" in s.snapshot():
                    break
            return s.snapshot()
        finally:
            ts.kill(s.id)

    snap = asyncio.run(run())
    assert "\x1b[?1000h" in snap
    assert snap.rindex("\x1b[?1000l") > snap.rindex("\x1b[?1000h")
    assert snap.rindex("\x1b[?1006l") > snap.rindex("\x1b[?1006h")
