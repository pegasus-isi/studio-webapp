"""In-process terminal sessions (JupyterLab / terminado-style).

Ported from LoomAI (loomai-dev backend/app/terminal_sessions.py). The server
owns the PTY: a session holds the child process + master fd, a background
reader that broadcasts output to every attached WebSocket client and into a
bounded scrollback buffer, and the current terminal size. A browser reload
reattaches to the same session and replays the buffer to redraw the screen.
Shells survive browser disconnects and reconnects (including from another
browser/machine — multiple clients share one view); they do not survive a
backend process restart.

Auth note: unlike LoomAI there is no ticket layer — in every studio deployment
the WebSocket only reaches this per-user backend after the gateway (nginx
basic-auth/vouch, or JupyterHub in container mode) has authenticated the user.
"""

from __future__ import annotations

import asyncio
import codecs
import fcntl
import os
import pty
import re
import signal
import struct
import subprocess
import termios
import time
import uuid

import structlog

log = structlog.get_logger()

# Bytes are decoded to text incrementally (so multibyte chars split across
# reads aren't corrupted); the scrollback is capped in characters.
SCROLLBACK_CHARS = 200_000
_READ_CHUNK = 65536

# DEC private modes a full-screen program turns on and is meant to turn off
# again on exit: mouse tracking and its encodings, focus reporting, and the
# alternate screen. A program that crashes (opencode died of SIGILL in a hosted
# pod, #736) leaves them on, and with mouse tracking on xterm.js reports every
# mouse movement as `ESC[<35;col;rowM`; readline swallows the `ESC[<` and types
# the rest at the prompt. Bracketed paste (2004) is not here: bash sets and
# clears that itself around every prompt.
_STICKY_MODES = frozenset(
    {9, 1000, 1001, 1002, 1003, 1004, 1005, 1006, 1015, 1016, 47, 1047, 1049}
)
_ALT_SCREEN_MODES = frozenset({47, 1047, 1049})
_PRIVATE_MODE_RE = re.compile(r"\x1b\[\?([0-9;]+)([hl])")
# Longest tail of one read kept to match a sequence split across two reads.
_MODE_SCAN_CARRY = 32


class TerminalSession:
    def __init__(
        self,
        session_id: str,
        type: str,
        label: str,
        proc: subprocess.Popen,
        master_fd: int,
    ):
        self.id = session_id
        self.type = type
        self.label = label or type
        self.created = int(time.time())
        self.proc = proc
        self.master_fd = master_fd
        self.cols = 120
        self.rows = 30
        self.detached_at = 0
        self.closed = False

        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._buffer = ""  # decoded scrollback (text)
        self._clients: set[asyncio.Queue] = set()
        self._reader_task: asyncio.Task | None = None

        # Only a shell hands the terminal to other programs. In a tool session
        # the session process *is* the full-screen program, and its modes are
        # its own for as long as it lives.
        self.is_shell = type == "bash"
        self._modes_on: set[int] = set()
        self._mode_carry = ""

    # --- output ---------------------------------------------------------
    def _ingest(self, data: bytes) -> str:
        text = self._decoder.decode(data)
        if text and self.is_shell:
            text += self._restore_if_shell_foreground(text)
        if text:
            self._buffer += text
            if len(self._buffer) > SCROLLBACK_CHARS:
                self._buffer = self._buffer[-SCROLLBACK_CHARS:]
        return text

    def _track_modes(self, text: str) -> None:
        scan = self._mode_carry + text
        for m in _PRIVATE_MODE_RE.finditer(scan):
            on = m.group(2) == "h"
            for part in m.group(1).split(";"):
                if not part.isdigit() or int(part) not in _STICKY_MODES:
                    continue
                if on:
                    self._modes_on.add(int(part))
                else:
                    self._modes_on.discard(int(part))
        # Re-scanning the carry re-applies its last few matches in order, which
        # leaves the state where the previous read left it.
        self._mode_carry = scan[-_MODE_SCAN_CARRY:]

    def _shell_in_foreground(self) -> bool:
        """True when the shell itself owns the terminal, i.e. no program it
        started is running in the foreground. setsid() made the shell's pid
        its process group."""
        try:
            return os.tcgetpgrp(self.master_fd) == self.proc.pid
        except OSError:
            return False  # can't tell (fd closed, or a platform that refuses)

    def _restore_if_shell_foreground(self, text: str) -> str:
        """The "off" sequences for modes a program left on, if the shell has
        the terminal back; otherwise "".

        They go to attached clients *and* into the scrollback: a live view
        recovers, and a reload, which replays the scrollback including the
        dead program's "on" sequences, ends with them off again. While the
        program is still in the foreground nothing is touched, so reattaching
        to a running vim or opencode keeps its mouse."""
        self._track_modes(text)
        if not self._modes_on or not self._shell_in_foreground():
            return ""
        modes = self._modes_on
        self._modes_on = set()
        self._mode_carry = ""
        restore = "".join(
            f"\x1b[?{n}l" for n in sorted(modes - _ALT_SCREEN_MODES)
        )
        if modes & _ALT_SCREEN_MODES:
            # Leave the alternate screen last, and show the cursor the
            # program probably hid.
            restore += "\x1b[?1049l\x1b[?25h"
        log.info(
            "terminal_modes_restored", session_id=self.id, modes=sorted(modes)
        )
        return restore

    def snapshot(self) -> str:
        """Recent output to replay so a (re)attaching client redraws."""
        return self._buffer

    # --- client (WebSocket) attach/detach -------------------------------
    def attach(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        self._clients.add(q)
        self.detached_at = 0
        return q

    def detach(self, q: asyncio.Queue) -> None:
        self._clients.discard(q)
        if not self._clients:
            self.detached_at = int(time.time())

    @property
    def attached(self) -> int:
        return len(self._clients)

    # --- input / resize -------------------------------------------------
    def write(self, data: str) -> None:
        try:
            os.write(self.master_fd, data.encode("utf-8"))
        except OSError:
            pass

    def resize(self, cols: int, rows: int) -> None:
        self.cols, self.rows = cols, rows
        try:
            fcntl.ioctl(
                self.master_fd,
                termios.TIOCSWINSZ,
                struct.pack("HHHH", rows, cols, 0, 0),
            )
        except OSError:
            pass


_sessions: dict[str, TerminalSession] = {}


async def _run_reader(session: TerminalSession) -> None:
    """Drain the PTY master without holding a thread: the fd is non-blocking,
    so we read what's available and sleep briefly when idle. Cancelled by
    kill()."""
    try:
        while not session.closed:
            try:
                data = os.read(session.master_fd, _READ_CHUNK)
            except (BlockingIOError, InterruptedError):
                await asyncio.sleep(0.02)  # nothing ready yet
                continue
            except OSError:
                break  # fd closed
            if not data:
                break  # EOF — child exited
            text = session._ingest(data)
            if text:
                for q in list(session._clients):
                    q.put_nowait(text)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        log.debug("terminal_reader_stopped", session_id=session.id, exc_info=True)
    finally:
        session.closed = True
        for q in list(session._clients):
            q.put_nowait(None)  # signal end-of-stream to attached clients


def create(
    *,
    type: str,
    command: list[str],
    label: str = "",
    cwd: str | None = None,
    env: dict | None = None,
) -> TerminalSession:
    """Spawn a PTY-backed session and start its reader. Must be called with a
    running event loop (i.e. from an async route/test).

    *command* is the argv (e.g. ``["/bin/bash"]`` or an AI tool binary). *env*
    is an overlay merged onto the process environment — secrets go here, never
    onto the argv.
    """
    session_id = uuid.uuid4().hex[:12]
    master_fd, slave_fd = pty.openpty()
    os.set_blocking(master_fd, False)  # reader polls; never holds a thread
    # Sane initial size so the first paint isn't garbled before the client's
    # resize arrives.
    try:
        fcntl.ioctl(
            master_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 120, 0, 0)
        )
    except OSError:
        pass

    # Prepend the tool bin dirs (HOME npm prefix, ~/.local/bin, image prefix) so
    # a PTY launching an AI CLI — or a user typing `agy`/`codex`/`claude` in the
    # shell — finds binaries installed into HOME, not just the image-baked ones.
    from services.tool_env import with_tool_paths

    full_env = with_tool_paths({**os.environ, "TERM": "xterm-256color"})
    if env:
        full_env.update(env)
    run_cwd = cwd if (cwd and os.path.isdir(cwd)) else None

    proc = subprocess.Popen(
        command,
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        cwd=run_cwd,
        preexec_fn=os.setsid,
        env=full_env,
        close_fds=True,
    )
    os.close(slave_fd)

    session = TerminalSession(session_id, type, label, proc, master_fd)
    session._reader_task = asyncio.create_task(_run_reader(session))
    _sessions[session_id] = session
    log.info("terminal_session_created", session_id=session_id, type=type)
    return session


def get(session_id: str) -> TerminalSession | None:
    return _sessions.get(session_id)


def exists(session_id: str) -> bool:
    return session_id in _sessions


def meta(session: TerminalSession) -> dict:
    return {
        "id": session.id,
        "type": session.type,
        "label": session.label,
        "created": session.created,
        "attached": session.attached,
    }


def list_sessions() -> list[dict]:
    return [meta(s) for s in _sessions.values()]


def kill(session_id: str) -> bool:
    session = _sessions.pop(session_id, None)
    if not session:
        return False
    session.closed = True
    if session._reader_task:
        session._reader_task.cancel()
    try:
        os.killpg(os.getpgid(session.proc.pid), signal.SIGTERM)
    except Exception:  # noqa: BLE001
        try:
            session.proc.terminate()
        except Exception:  # noqa: BLE001
            pass
    try:
        os.close(session.master_fd)
    except OSError:
        pass
    log.info("terminal_session_killed", session_id=session_id)
    return True


def prune_idle(max_idle_seconds: int) -> int:
    """Kill exited sessions and sessions with no attached client idle longer
    than *max_idle_seconds*. Returns the number killed."""
    now = int(time.time())
    killed = 0
    for sid, s in list(_sessions.items()):
        if s.closed:
            kill(sid)
            killed += 1
            continue
        if s.attached == 0 and s.detached_at and now - s.detached_at > max_idle_seconds:
            kill(sid)
            killed += 1
    return killed
