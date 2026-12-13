#!/usr/bin/env python3
"""PTY-based integration test for docksh.py."""

import fcntl
import os
import pty
import re
import select
import shutil
import struct
import sys
import tempfile
import termios
import time


def read_until(fd: int, needle: bytes, timeout: float = 5.0) -> bytes:
    buf = b""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rem = max(0.05, deadline - time.monotonic())
        r, _, _ = select.select([fd], [], [], rem)
        if fd in r:
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            if needle in buf:
                return buf
    return buf


def main() -> int:
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    script = os.path.join(repo_root, "docksh.py")
    tmp_home = tempfile.mkdtemp(prefix="docksh_test_home_")
    pid, master_fd = pty.fork()
    if pid == 0:
        os.environ["TERM"] = "xterm-256color"
        os.environ["HOME"] = tmp_home
        os.execvp(sys.executable, [sys.executable, script])
        os._exit(127)

    # Set terminal size to 24x100 (wide enough for right History/Favorites panels)
    fcntl.ioctl(master_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 100, 0, 0))

    try:
        # 1. Wait for scroll region (rows 1..22), right History panel, and READY status
        out = read_until(master_fd, b"READY", timeout=5.0)
        assert b"\x1b[1;22r" in out, f"Missing DECSTBM scroll region in: {out!r}"
        assert b"History (" in out, f"Missing right-hand History panel in: {out!r}"
        assert b"READY" in out, f"Missing READY status in: {out!r}"
        assert re.search(rb"\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\]", out), (
            f"Missing date/time on command line: {out!r}"
        )

        # 2. Run a command and verify output + history panel + bottom bar update
        os.write(master_fd, b"echo DOCKSH_TEST_OK\r")
        out = read_until(master_fd, b"DOCKSH_TEST_OK", timeout=5.0)
        assert b"DOCKSH_TEST_OK" in out, f"Missing command output: {out!r}"
        out2 = read_until(master_fd, b"READY", timeout=5.0)
        assert b"READY" in out2, f"Did not return to READY: {out2!r}"
        assert b"echo DOCKSH_TEST_OK" in out2, f"Command not shown in History panel: {out2!r}"

        # 3. Verify cd updates cwd in status bar
        os.write(master_fd, b"cd /tmp\r")
        out = read_until(master_fd, b"/tmp", timeout=5.0)
        assert b"/tmp" in out, f"Status bar did not update to /tmp: {out!r}"

        # 4. Verify non-zero exit code indicator
        os.write(master_fd, b"false\r")
        out = read_until(master_fd, b"\xe2\x9c\x97 1", timeout=5.0)
        assert b"\xe2\x9c\x97 1" in out, f"Missing exit code badge '✗ 1': {out!r}"

        # 5. Test Favorites with notes and named sets
        os.write(master_fd, b"/fav add echo FAV_CMD_TEST # smoke test\r")
        out = read_until(master_fd, b"FAV_CMD_TEST", timeout=5.0)
        assert b"FAV_CMD_TEST" in out and b"# smoke" in out, f"Favorite/note not shown: {out!r}"

        fav_file = os.path.join(tmp_home, "tests.sh")
        with open(fav_file, "w", encoding="utf-8") as f:
            f.write("# Run unit suite\necho UNIT_OK\n")
        os.write(master_fd, f"/fav load tests {fav_file}\r".encode("utf-8"))
        out = read_until(master_fd, b"tests (1)", timeout=5.0)
        assert b"tests (1)" in out and b"UNIT_OK" in out, f"Named set not loaded: {out!r}"

        os.write(master_fd, b"\x10")  # Ctrl+P picker
        out = read_until(master_fd, b"Run unit suite", timeout=5.0)
        assert b"Run unit suite" in out, f"Note not shown in picker status bar: {out!r}"
        os.write(master_fd, b"\x1b[D")  # Left arrow -> switch back to 'default' set
        out = read_until(master_fd, b"default (1)", timeout=5.0)
        assert b"default (1)" in out, f"Did not switch back to default set: {out!r}"
        os.write(master_fd, b"\r")
        out = read_until(master_fd, b"echo FAV_CMD_TEST", timeout=5.0)
        assert b"echo FAV_CMD_TEST" in out, f"Favorite not loaded into prompt: {out!r}"
        os.write(master_fd, b"\r")
        out = read_until(master_fd, b"FAV_CMD_TEST", timeout=5.0)
        assert b"FAV_CMD_TEST" in out, f"Loaded favorite did not execute: {out!r}"
        out_ready = read_until(master_fd, b"READY", timeout=5.0)
        assert b"READY" in out_ready, f"Did not return to READY after favorite run: {out_ready!r}"

        os.write(master_fd, b"/fav del 1\r")
        out = read_until(master_fd, b"Removed:", timeout=5.0)
        assert b"Removed:" in out, f"Favorite not deleted: {out!r}"

        # 6. Verify /help and live '/' options
        os.write(master_fd, b"/help\r")
        out = read_until(master_fd, b"Bottom-Pinned CLI Help", timeout=5.0)
        assert b"Bottom-Pinned CLI Help" in out, f"/help output missing: {out!r}"

        os.write(master_fd, b"/")
        out = read_until(master_fd, b"Options:", timeout=5.0)
        assert b"Options:" in out and b"/help" in out and b"/fav" in out, (
            f"Live '/' options not shown: {out!r}"
        )
        os.write(master_fd, b"\x03")

        # 7. Exit cleanly with Ctrl+D and verify screen is cleared
        os.write(master_fd, b"\x04")
        out = read_until(master_fd, b"\x1b[r\x1b[2J\x1b[H", timeout=5.0)
        assert b"\x1b[r\x1b[2J\x1b[H" in out, f"Did not reset scroll region & clear screen on exit: {out!r}"

        os.waitpid(pid, 0)
        print("All docksh PTY integration tests passed!")
        return 0
    finally:
        try:
            os.close(master_fd)
        except OSError:
            pass
        shutil.rmtree(tmp_home, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
