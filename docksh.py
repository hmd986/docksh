#!/usr/bin/env python3
"""Bottom-pinned CLI shell wrapper.

Keeps the command input line anchored at the bottom of the terminal while
preserving normal terminal functionality (scrollback output, colors, job
control, Ctrl+C, interactive prompts, and full-screen TUI apps like vim/less)
via a real PTY and ANSI scroll regions (DECSTBM).
"""

from __future__ import annotations

from datetime import datetime
import errno
import fcntl
import glob
import json
import os
import pty
import re
import select
import shutil
import signal
import struct
import sys
import tempfile
import termios
import tty
from typing import Optional

OSC_PREFIX = b"\x1b]777;ready;"
OSC_BEL = b"\x07"

ALT_SCREEN_ENTER = (b"\x1b[?1049h", b"\x1b[?47h", b"\x1b[?1047h")
ALT_SCREEN_EXIT = (b"\x1b[?1049l", b"\x1b[?47l", b"\x1b[?1047l")

HISTORY_FILE = os.path.expanduser("~/.bottom_cli_history")
FAVORITES_FILE = os.path.expanduser("~/.bottom_cli_favorites")
FAVORITES_JSON = os.path.expanduser("~/.bottom_cli_favorites.json")
MAX_HISTORY = 1000

SLASH_COMMANDS: list[tuple[str, str]] = [
    ("/help", "Show shortcuts and /fav commands"),
    ("/?", "Alias for /help"),
    ("/fav", "Open Favorites picker"),
    ("/fav add", "<cmd> [# note]"),
    ("/fav del", "<#>"),
    ("/fav sets", "List named sets"),
    ("/fav use", "<set>"),
    ("/fav load", "<set> <file>"),
    ("/fav delset", "<set>"),
    ("/fav help", "Show help"),
]


def get_winsize(fd: int) -> tuple[int, int]:
    """Return (rows, cols) for the given tty file descriptor."""
    try:
        packed = fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\x00" * 8)
        rows, cols, _, _ = struct.unpack("HHHH", packed)
        if rows > 0 and cols > 0:
            return rows, cols
    except OSError:
        pass
    size = shutil.get_terminal_size((80, 24))
    return size.lines, size.columns


def set_winsize(fd: int, rows: int, cols: int) -> None:
    """Set (rows, cols) on the child PTY."""
    try:
        packed = struct.pack("HHHH", max(1, rows), max(1, cols), 0, 0)
        fcntl.ioctl(fd, termios.TIOCSWINSZ, packed)
    except OSError:
        pass


def create_rcfile() -> str:
    """Create a temporary bash rcfile that loads ~/.bashrc and adds OSC prompt hook."""
    rc_content = r"""
if [ -f "$HOME/.bashrc" ]; then
    source "$HOME/.bashrc"
fi
export TERM="${TERM:-xterm-256color}"
PS1=""
PS2="> "
__bottom_cli_prompt() {
    local ec=$?
    printf '\033]777;ready;%d;%s\007' "$ec" "$PWD"
}
PROMPT_COMMAND="__bottom_cli_prompt"
"""
    fd, path = tempfile.mkstemp(prefix="bottom_cli_rc_", suffix=".sh")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(rc_content)
    return path


class BottomCLI:
    """PTY-backed shell with a bottom-pinned command input bar."""

    def __init__(self, shell: str = "/bin/bash") -> None:
        self.shell = shell
        self.stdin_fd = sys.stdin.fileno()
        self.stdout_fd = sys.stdout.fileno()

        self.rows, self.cols = get_winsize(self.stdin_fd)
        self.master_fd: Optional[int] = None
        self.child_pid: Optional[int] = None
        self.rcfile: Optional[str] = None
        self.orig_termios = None

        # State: "running" (waiting on shell/command) or "idle" (editing bottom prompt)
        self.state = "running"
        self.alt_screen = False
        self.running = True

        # Shell metadata updated via OSC 777
        self.cwd = os.getcwd()
        self.last_exit_code = 0

        # Line editor state
        self.buf = ""
        self.cursor = 0
        self.history: list[str] = self._load_history()
        self.favorite_sets: dict[str, list[dict[str, str]]] = {}
        self.active_fav_set = "default"
        self._load_favorites()
        self.history_idx = len(self.history)
        self.draft_buf = ""

        # Right-panel picker state (Ctrl+P)
        self.picker_active = False
        self.picker_section = "favorites"  # "favorites" | "history"
        self.picker_idx = 0
        self.status_notice = ""

        # Streaming buffers
        self._pty_osc_buf = b""
        self._stdin_esc_buf = b""
        self._winch_pending = False

        # Scroll region cursor row tracking (1-indexed, stays inside 1..scroll_bottom)
        self.scroll_row = 1

    def _load_history(self) -> list[str]:
        if not os.path.exists(HISTORY_FILE):
            return []
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8", errors="replace") as f:
                lines = [line.rstrip("\n") for line in f if line.strip()]
            return lines[-MAX_HISTORY:]
        except OSError:
            return []

    def _save_history_entry(self, cmd: str) -> None:
        if not cmd.strip():
            return
        if not self.history or self.history[-1] != cmd:
            self.history.append(cmd)
            if len(self.history) > MAX_HISTORY:
                self.history = self.history[-MAX_HISTORY:]
            try:
                with open(HISTORY_FILE, "a", encoding="utf-8") as f:
                    f.write(cmd + "\n")
            except OSError:
                pass
        self.history_idx = len(self.history)

    @property
    def favorites(self) -> list[dict[str, str]]:
        return self.favorite_sets.setdefault(self.active_fav_set, [])

    def _parse_cmd_and_note(self, raw: str) -> tuple[str, str]:
        """Split a command string and an optional unquoted inline # note."""
        in_single = False
        in_double = False
        escaped = False
        for idx, ch in enumerate(raw):
            if escaped:
                escaped = False
                continue
            if ch == "\\" and not in_single:
                escaped = True
                continue
            if ch == "'" and not in_double:
                in_single = not in_single
            elif ch == '"' and not in_single:
                in_double = not in_double
            elif ch == "#" and not in_single and not in_double:
                cmd = raw[:idx].strip()
                note = raw[idx + 1 :].strip()
                return cmd, note
        return raw.strip(), ""

    def _load_favorites(self) -> None:
        if os.path.exists(FAVORITES_JSON):
            try:
                with open(FAVORITES_JSON, "r", encoding="utf-8") as f:
                    data = json.load(f)
                sets = data.get("sets", {})
                if isinstance(sets, dict) and sets:
                    self.favorite_sets = {}
                    for name, items in sets.items():
                        clean_items: list[dict[str, str]] = []
                        for item in items:
                            if isinstance(item, dict) and item.get("cmd"):
                                clean_items.append(
                                    {"cmd": str(item["cmd"]), "note": str(item.get("note", ""))}
                                )
                            elif isinstance(item, str) and item.strip():
                                c, n = self._parse_cmd_and_note(item)
                                clean_items.append({"cmd": c, "note": n})
                        self.favorite_sets[str(name)] = clean_items
                    active = str(data.get("active_set", "default"))
                    self.active_fav_set = active if active in self.favorite_sets else next(iter(self.favorite_sets))
                    return
            except (OSError, json.JSONDecodeError, TypeError):
                pass

        # Migrate legacy ~/.bottom_cli_favorites if present
        legacy_items: list[dict[str, str]] = []
        if os.path.exists(FAVORITES_FILE):
            try:
                with open(FAVORITES_FILE, "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        if line.strip():
                            c, n = self._parse_cmd_and_note(line.rstrip("\n"))
                            if c:
                                legacy_items.append({"cmd": c, "note": n})
            except OSError:
                pass
        self.favorite_sets = {"default": legacy_items}
        self.active_fav_set = "default"

    def _save_favorites(self) -> None:
        try:
            payload = {
                "active_set": self.active_fav_set,
                "sets": self.favorite_sets,
            }
            with open(FAVORITES_JSON, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
        except OSError:
            pass

    def _add_favorite(self, raw: str) -> None:
        cmd, note = self._parse_cmd_and_note(raw)
        if not cmd:
            self.status_notice = "Nothing to favorite"
            return
        for item in self.favorites:
            if item["cmd"] == cmd:
                if note and item["note"] != note:
                    item["note"] = note
                    self._save_favorites()
                    self.status_notice = f"Updated note on: {cmd[:24]}"
                else:
                    self.status_notice = f"Already in [{self.active_fav_set}]: {cmd[:20]}"
                return
        self.favorites.append({"cmd": cmd, "note": note})
        self._save_favorites()
        self.status_notice = f"★ Added to [{self.active_fav_set}]: {cmd[:20]}"

    def _delete_favorite(self, index: int) -> None:
        if 0 <= index < len(self.favorites):
            removed = self.favorites.pop(index)
            self._save_favorites()
            if self.picker_idx >= len(self.favorites) and self.picker_idx > 0:
                self.picker_idx -= 1
            self.status_notice = f"Removed: {removed['cmd'][:24]}"

    def _switch_fav_set(self, set_name: str, create: bool = True) -> bool:
        set_name = set_name.strip()
        if not set_name:
            return False
        if set_name not in self.favorite_sets:
            if not create:
                self.status_notice = f"Unknown set: {set_name}"
                return False
            self.favorite_sets[set_name] = []
        self.active_fav_set = set_name
        self.picker_idx = 0
        self._save_favorites()
        self.status_notice = f"★ Set: {set_name} ({len(self.favorites)})"
        return True

    def _cycle_fav_set(self, delta: int) -> None:
        names = list(self.favorite_sets.keys())
        if len(names) <= 1:
            return
        cur = names.index(self.active_fav_set) if self.active_fav_set in names else 0
        self.active_fav_set = names[(cur + delta) % len(names)]
        self.picker_idx = 0
        self._save_favorites()

    def _load_fav_set_from_file(self, set_name: str, filepath: str) -> None:
        path = os.path.expanduser(filepath.strip())
        if not os.path.isabs(path):
            path = os.path.join(self.cwd, path)
        if not os.path.exists(path):
            self.status_notice = f"File not found: {filepath}"
            return
        items: list[dict[str, str]] = []
        pending_notes: list[str] = []
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                for raw_line in f:
                    line = raw_line.strip()
                    if not line:
                        pending_notes.clear()
                        continue
                    if line.startswith("#"):
                        # Skip shebangs
                        if not line.startswith("#!"):
                            note_txt = line.lstrip("#").strip()
                            if note_txt:
                                pending_notes.append(note_txt)
                        continue
                    cmd, inline_note = self._parse_cmd_and_note(line)
                    if cmd:
                        combined_note = " | ".join(pending_notes + ([inline_note] if inline_note else []))
                        items.append({"cmd": cmd, "note": combined_note})
                    pending_notes.clear()
        except OSError as e:
            self.status_notice = f"Read error: {e}"
            return

        self.favorite_sets[set_name] = items
        self.active_fav_set = set_name
        self.picker_idx = 0
        self._save_favorites()
        self.status_notice = f"★ Loaded {len(items)} cmds into [{set_name}]"

    @property
    def scroll_bottom(self) -> int:
        return max(1, self.rows - 2)

    @property
    def show_history_panel(self) -> bool:
        return self.cols >= 60 and self.rows >= 6

    @property
    def panel_width(self) -> int:
        if not self.show_history_panel:
            return 0
        return max(24, min(36, self.cols // 3))

    @property
    def main_cols(self) -> int:
        if not self.show_history_panel:
            return self.cols
        # Reserve 1 column for vertical divider '│' + panel_width
        return max(20, self.cols - self.panel_width - 1)

    def _write_stdout(self, data: bytes | str) -> None:
        if isinstance(data, str):
            data = data.encode("utf-8", errors="replace")
        view = memoryview(data)
        while view:
            try:
                written = os.write(self.stdout_fd, view)
                view = view[written:]
            except OSError as e:
                if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR):
                    continue
                raise

    def _write_pty(self, data: bytes | str) -> None:
        if self.master_fd is None:
            return
        if isinstance(data, str):
            data = data.encode("utf-8", errors="replace")
        view = memoryview(data)
        while view:
            try:
                written = os.write(self.master_fd, view)
                view = view[written:]
            except OSError as e:
                if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR):
                    continue
                break

    def _setup_scroll_region(self, clear_screen: bool = False) -> None:
        if self.alt_screen or self.rows < 4:
            return
        seq = ""
        if clear_screen:
            seq += "\x1b[2J\x1b[H"
            self.scroll_row = 1
        seq += f"\x1b[1;{self.scroll_bottom}r"
        self._write_stdout(seq)

    def _format_cwd(self, max_len: int) -> str:
        home = os.path.expanduser("~")
        display_cwd = self.cwd
        if display_cwd == home:
            display_cwd = "~"
        elif display_cwd.startswith(home + os.sep):
            display_cwd = "~" + display_cwd[len(home):]
        if len(display_cwd) > max_len and max_len >= 4:
            display_cwd = "…" + display_cwd[-(max_len - 1):]
        return display_cwd

    def _build_history_panel_seq(self) -> str:
        """Build ANSI sequence to draw right-hand History (top) + Favorites (bottom) panels."""
        if not self.show_history_panel or self.alt_screen:
            return ""

        div_col = self.main_cols + 1
        p_width = self.panel_width
        inner_w = max(1, p_width - 1)
        total = self.scroll_bottom
        out: list[str] = []

        # Split vertical space: top ~50% History, bottom ~50% Favorites
        if total >= 10:
            fav_height = max(5, total // 2)
            hist_height = total - fav_height
        else:
            # Very short terminal: show Favorites with minimal History
            hist_height = max(3, total // 2)
            fav_height = max(0, total - hist_height)

        # --- Top-right: History ---
        hist_active = self.picker_active and self.picker_section == "history"
        hist_hdr = f" History ({len(self.history)})"
        if len(hist_hdr) > p_width:
            hist_hdr = hist_hdr[:p_width]
        hdr_style = "\x1b[1;33;7m" if hist_active else "\x1b[1;36m"
        out.append(
            f"\x1b[1;{div_col}H\x1b[K"
            f"\x1b[2m│\x1b[0m{hdr_style}{hist_hdr:<{p_width}}\x1b[0m"
        )
        if hist_height >= 2:
            out.append(
                f"\x1b[2;{div_col}H\x1b[K"
                f"\x1b[2m├{'─' * p_width}\x1b[0m"
            )

        hist_slots = max(0, hist_height - 2)
        recent_indices = list(range(len(self.history) - 1, -1, -1))[:hist_slots]
        for offset in range(hist_slots):
            row = 3 + offset
            if offset < len(recent_indices):
                hist_idx = recent_indices[offset]
                cmd_text = self.history[hist_idx].replace("\t", " ")
                if hist_active:
                    is_selected = offset == self.picker_idx
                else:
                    is_selected = hist_idx == self.history_idx
                prefix = "▸ " if is_selected else f"{hist_idx + 1:>2} "
                avail_cmd = max(1, inner_w - len(prefix))
                if len(cmd_text) > avail_cmd:
                    cmd_text = cmd_text[: max(1, avail_cmd - 1)] + "…"
                entry = f"{prefix}{cmd_text}"
                if is_selected:
                    styled = f"\x1b[1;36;7m {entry:<{inner_w}}\x1b[0m"
                else:
                    styled = f" \x1b[37m{entry:<{inner_w}}\x1b[0m"
                out.append(f"\x1b[{row};{div_col}H\x1b[K\x1b[2m│\x1b[0m{styled}")
            else:
                out.append(f"\x1b[{row};{div_col}H\x1b[K\x1b[2m│\x1b[0m")

        # --- Bottom-right: Favorites ---
        if fav_height >= 3:
            fav_start = hist_height + 1
            fav_active = self.picker_active and self.picker_section == "favorites"

            # Separator + Header
            out.append(
                f"\x1b[{fav_start};{div_col}H\x1b[K"
                f"\x1b[2m├{'─' * p_width}\x1b[0m"
            )
            set_label = self.active_fav_set
            fav_hdr = f" ★ {set_label} ({len(self.favorites)})"
            if len(fav_hdr) > p_width:
                fav_hdr = fav_hdr[:p_width]
            fhdr_style = "\x1b[1;33;7m" if fav_active else "\x1b[1;33m"
            out.append(
                f"\x1b[{fav_start + 1};{div_col}H\x1b[K"
                f"\x1b[2m│\x1b[0m{fhdr_style}{fav_hdr:<{p_width}}\x1b[0m"
            )

            # Reserve last row of Favorites section for concise key hint
            fav_slots = max(0, fav_height - 3)
            # Scroll window around picker_idx if favorites > fav_slots
            fav_scroll = 0
            if fav_active and self.picker_idx >= fav_slots and fav_slots > 0:
                fav_scroll = self.picker_idx - fav_slots + 1

            for offset in range(fav_slots):
                row = fav_start + 2 + offset
                f_idx = fav_scroll + offset
                if f_idx < len(self.favorites):
                    fav_item = self.favorites[f_idx]
                    cmd_text = fav_item["cmd"].replace("\t", " ")
                    note_text = fav_item.get("note", "").replace("\t", " ")
                    display_text = f"{cmd_text}  # {note_text}" if note_text else cmd_text
                    is_selected = fav_active and (f_idx == self.picker_idx)
                    prefix = "▸ " if is_selected else f"{f_idx + 1:>2} "
                    avail_cmd = max(1, inner_w - len(prefix))
                    if len(display_text) > avail_cmd:
                        display_text = display_text[: max(1, avail_cmd - 1)] + "…"
                    entry = f"{prefix}{display_text}"
                    if is_selected:
                        styled = f"\x1b[1;33;7m {entry:<{inner_w}}\x1b[0m"
                    else:
                        styled = f" \x1b[37m{entry:<{inner_w}}\x1b[0m"
                    out.append(f"\x1b[{row};{div_col}H\x1b[K\x1b[2m│\x1b[0m{styled}")
                elif offset == 0 and not self.favorites:
                    empty_msg = "(empty: ^F or /fav add)"
                    if len(empty_msg) > inner_w:
                        empty_msg = empty_msg[:inner_w]
                    out.append(
                        f"\x1b[{row};{div_col}H\x1b[K"
                        f"\x1b[2m│\x1b[0m \x1b[2m{empty_msg:<{inner_w}}\x1b[0m"
                    )
                else:
                    out.append(f"\x1b[{row};{div_col}H\x1b[K\x1b[2m│\x1b[0m")

            # Footer hint row inside Favorites panel
            hint_row = total
            if fav_active:
                hint_txt = " ←→ set · ↵ use · d del · Esc"
            else:
                hint_txt = " ^F add · ^P pick · /fav"
            if len(hint_txt) > p_width:
                hint_txt = hint_txt[:p_width]
            out.append(
                f"\x1b[{hint_row};{div_col}H\x1b[K"
                f"\x1b[2m│{hint_txt:<{p_width}}\x1b[0m"
            )

        return "".join(out)

    def _slash_hint(self) -> str:
        """Return live option hints when the user is typing a / command."""
        buf = self.buf
        if not buf.startswith("/"):
            return ""
        stripped = buf.lstrip()

        # Suggest existing set names for /fav use or /fav delset
        for prefix in ("/fav use ", "/fav switch ", "/fav delset "):
            if stripped.startswith(prefix):
                partial = stripped[len(prefix) :].strip()
                names = [n for n in self.favorite_sets if n.startswith(partial)]
                if names:
                    return f" Sets: {' · '.join(names)} "
                return f" New set: {partial} " if partial else " Enter set name "

        matches = [(cmd, desc) for cmd, desc in SLASH_COMMANDS if cmd.startswith(stripped.rstrip())]
        if not matches:
            # Might be a subcommand with args like '/fav add ...'
            for cmd, desc in SLASH_COMMANDS:
                if stripped.startswith(cmd + " "):
                    return f" {cmd} {desc} "
            return ""

        if len(matches) == 1:
            cmd, desc = matches[0]
            return f" {cmd}  {desc} "

        opts = " · ".join(cmd for cmd, _ in matches)
        return f" Options: {opts} "

    def _render_bottom_bars(self) -> None:
        """Render status divider (row H-1) and command input with date/time + pwd (row H)."""
        if self.alt_screen or self.rows < 4:
            return

        status_row = self.rows - 1
        input_row = self.rows

        if self.last_exit_code == 0:
            ec_badge = "\x1b[32m✓\x1b[0m"
            ec_plain_len = 1
        else:
            ec_text = f"✗ {self.last_exit_code}"
            ec_badge = f"\x1b[31m{ec_text}\x1b[0m"
            ec_plain_len = len(ec_text)

        mode_hint = "PICKER" if self.picker_active else ("RUNNING" if self.state == "running" else "READY")
        right_plain = f" {'✓' if self.last_exit_code == 0 else f'✗ {self.last_exit_code}'} │ {mode_hint} "
        if self.picker_active:
            if (
                self.picker_section == "favorites"
                and self.favorites
                and 0 <= self.picker_idx < len(self.favorites)
            ):
                sel = self.favorites[self.picker_idx]
                note = sel.get("note", "")
                if note:
                    hint_left = f" # {note}  (←→ set · ↵ use · d del · Esc) "
                else:
                    hint_left = f" {sel['cmd']}  (←→ set · ↵ use · d del · Esc) "
            else:
                hint_left = " PICKER: ↑↓ select · ←→ set · ↵ use · d del · Tab switch · Esc "
        elif self.status_notice:
            hint_left = f" {self.status_notice} "
        elif self.state == "idle" and self.buf.startswith("/"):
            slash_hint = self._slash_hint()
            hint_left = slash_hint if slash_hint else " ^F fav · ^P pick · Tab complete · ^D exit "
        else:
            hint_left = " ^F fav · ^P pick · Tab complete · ^D exit "
        max_hint = max(0, self.cols - len(right_plain) - 4)
        if len(hint_left) > max_hint:
            hint_left = (hint_left[: max(0, max_hint - 1)] + "…") if max_hint > 4 else ""

        fill_len = max(0, self.cols - len(hint_left) - ec_plain_len - len(f" │ {mode_hint} ") - 2)
        if self.show_history_panel:
            # Align junction with right panel divider if it fits
            div_pos = self.main_cols + 1
            left_fill = max(0, div_pos - 1 - len(hint_left))
            right_fill = max(0, fill_len - left_fill - 1)
            if left_fill + right_fill + 1 <= fill_len + 1:
                divider = ("─" * left_fill) + "┴" + ("─" * right_fill)
            else:
                divider = "─" * fill_len
        else:
            divider = "─" * fill_len

        status_line = (
            f"\x1b[{status_row};1H\x1b[2K"
            f"\x1b[2m{hint_left}{divider}\x1b[0m "
            f"{ec_badge} \x1b[2m│ {mode_hint}\x1b[0m"
        )

        # Command line prompt: [YYYY-MM-DD HH:MM:SS] <pwd> ❯ <input>
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        max_cwd_len = max(8, min(32, self.cols // 3))
        display_cwd = self._format_cwd(max_cwd_len)

        plain_prefix = f"[{now_str}] {display_cwd} ❯ "
        # Ensure at least 12 columns remain for typing
        if len(plain_prefix) > self.cols - 12:
            short_time = datetime.now().strftime("%H:%M:%S")
            display_cwd = self._format_cwd(max(6, self.cols - len(short_time) - 18))
            plain_prefix = f"[{short_time}] {display_cwd} ❯ "
            dt_part = f"\x1b[2m[{short_time}]\x1b[0m"
        else:
            dt_part = f"\x1b[2m[{now_str}]\x1b[0m"

        arrow = "\x1b[1;36m❯\x1b[0m" if self.state == "idle" else "\x1b[2m❯\x1b[0m"
        styled_prefix = f"{dt_part} \x1b[1;34m{display_cwd}\x1b[0m {arrow} "

        avail = max(1, self.cols - len(plain_prefix) - 1)
        scroll_offset = 0
        if self.cursor > avail:
            scroll_offset = self.cursor - avail
        visible_buf = self.buf[scroll_offset : scroll_offset + avail]
        cursor_col = len(plain_prefix) + (self.cursor - scroll_offset) + 1

        input_line = f"\x1b[{input_row};1H\x1b[2K{styled_prefix}{visible_buf}"
        panel_seq = self._build_history_panel_seq()

        if self.state == "idle":
            cursor_pos = f"\x1b[{input_row};{cursor_col}H"
        else:
            cursor_pos = f"\x1b[{self.scroll_row};1H"

        self._write_stdout(panel_seq + status_line + input_line + cursor_pos)

    def _on_sigwinch(self, _signum, _frame) -> None:
        self._winch_pending = True

    def _handle_resize(self) -> None:
        self._winch_pending = False
        self.rows, self.cols = get_winsize(self.stdin_fd)
        if self.scroll_row > self.scroll_bottom:
            self.scroll_row = self.scroll_bottom
        if self.master_fd is not None:
            pty_rows = self.rows if self.alt_screen else self.scroll_bottom
            pty_cols = self.cols if self.alt_screen else self.main_cols
            set_winsize(self.master_fd, pty_rows, pty_cols)
        if not self.alt_screen:
            self._setup_scroll_region(clear_screen=False)
            self._render_bottom_bars()

    def _process_pty_output(self, chunk: bytes) -> None:
        """Filter OSC ready sentinels, detect alt-screen, and write to scroll region."""
        data = self._pty_osc_buf + chunk
        self._pty_osc_buf = b""

        output_parts: list[bytes] = []
        i = 0
        n = len(data)
        became_idle = False

        while i < n:
            idx = data.find(OSC_PREFIX, i)
            if idx == -1:
                # Check if data ends with a partial prefix of OSC_PREFIX
                partial = 0
                for k in range(min(len(OSC_PREFIX) - 1, n - i), 0, -1):
                    if data.endswith(OSC_PREFIX[:k]):
                        partial = k
                        break
                if partial:
                    output_parts.append(data[i : n - partial])
                    self._pty_osc_buf = data[n - partial :]
                else:
                    output_parts.append(data[i:])
                break

            # Emit bytes before the OSC sequence
            if idx > i:
                output_parts.append(data[i:idx])

            bel = data.find(OSC_BEL, idx + len(OSC_PREFIX))
            if bel == -1:
                # Incomplete OSC sequence; buffer for next read
                self._pty_osc_buf = data[idx:]
                break

            payload = data[idx + len(OSC_PREFIX) : bel].decode("utf-8", errors="replace")
            parts = payload.split(";", 1)
            if len(parts) == 2:
                try:
                    self.last_exit_code = int(parts[0])
                except ValueError:
                    pass
                self.cwd = parts[1]
            became_idle = True
            i = bel + 1

        clean_out = b"".join(output_parts)

        # Detect alternate screen transitions
        entering_alt = any(seq in clean_out for seq in ALT_SCREEN_ENTER)
        exiting_alt = any(seq in clean_out for seq in ALT_SCREEN_EXIT)

        if entering_alt and not self.alt_screen:
            self.alt_screen = True
            if self.master_fd is not None:
                set_winsize(self.master_fd, self.rows, self.cols)
            self._write_stdout("\x1b[r")

        if clean_out:
            if not self.alt_screen and self.state == "idle":
                # Move cursor back into scroll region before printing async output
                self._write_stdout(f"\x1b[{self.scroll_row};1H")
            self._write_stdout(clean_out)
            if not self.alt_screen:
                # Approximate scroll_row advancement on newlines
                nl_count = clean_out.count(b"\n")
                if nl_count:
                    self.scroll_row = min(self.scroll_bottom, self.scroll_row + nl_count)
                # Keep right history panel intact if scrolling occurred
                if not became_idle and self.show_history_panel and nl_count:
                    panel_seq = self._build_history_panel_seq()
                    if panel_seq:
                        self._write_stdout(f"\x1b7{panel_seq}\x1b8")

        if exiting_alt and self.alt_screen:
            self.alt_screen = False
            if self.master_fd is not None:
                set_winsize(self.master_fd, self.scroll_bottom, self.main_cols)
            self.scroll_row = self.scroll_bottom
            self._setup_scroll_region(clear_screen=False)
            self._render_bottom_bars()

        if became_idle:
            self.state = "idle"
            if not self.alt_screen:
                self._render_bottom_bars()

    def _complete_input(self) -> None:
        """Tab-complete / commands, paths, or shell commands for the token under cursor."""
        before = self.buf[: self.cursor]

        # Slash-command completion
        if before.startswith("/"):
            parts = before.split(" ")
            if len(parts) == 1:
                top_cmds = ["/help", "/?", "/fav"]
                matches = [c for c in top_cmds if c.startswith(before)]
                if len(matches) == 1:
                    self.buf = matches[0] + " " + self.buf[self.cursor :]
                    self.cursor = len(matches[0]) + 1
                    self._render_bottom_bars()
                    return
                elif len(matches) > 1:
                    common = os.path.commonprefix(matches)
                    if len(common) > len(before):
                        self.buf = common + self.buf[self.cursor :]
                        self.cursor = len(common)
                    self._render_bottom_bars()
                    return
            elif parts[0] == "/fav" and len(parts) == 2:
                subs = ["add", "del", "sets", "use", "load", "delset", "help"]
                matches = [s for s in subs if s.startswith(parts[1])]
                word_start = len("/fav ")
                if len(matches) == 1:
                    self.buf = "/fav " + matches[0] + " " + self.buf[self.cursor :]
                    self.cursor = word_start + len(matches[0]) + 1
                    self._render_bottom_bars()
                    return
                elif len(matches) > 1:
                    common = os.path.commonprefix(matches)
                    if len(common) > len(parts[1]):
                        self.buf = "/fav " + common + self.buf[self.cursor :]
                        self.cursor = word_start + len(common)
                    self._render_bottom_bars()
                    return
            elif parts[0] == "/fav" and parts[1] in ("use", "switch", "delset") and len(parts) == 3:
                matches = [s for s in self.favorite_sets if s.startswith(parts[2])]
                prefix = f"/fav {parts[1]} "
                if len(matches) == 1:
                    self.buf = prefix + matches[0] + self.buf[self.cursor :]
                    self.cursor = len(prefix) + len(matches[0])
                    self._render_bottom_bars()
                    return
                elif len(matches) > 1:
                    common = os.path.commonprefix(matches)
                    if len(common) > len(parts[2]):
                        self.buf = prefix + common + self.buf[self.cursor :]
                        self.cursor = len(prefix) + len(common)
                    self._render_bottom_bars()
                    return

        # Find start of current word
        m = re.search(r"([^\s]+)$", before)
        token = m.group(1) if m else ""
        word_start = self.cursor - len(token)
        is_first_word = before[:word_start].strip() == ""

        matches: list[str] = []
        if "/" in token or token.startswith(".") or token.startswith("~") or not is_first_word:
            expanded = os.path.expanduser(token)
            if not os.path.isabs(expanded):
                search_pattern = os.path.join(self.cwd, expanded) + "*"
            else:
                search_pattern = expanded + "*"

            for path in sorted(glob.glob(search_pattern)):
                base = path
                if not os.path.isabs(expanded):
                    base = os.path.relpath(path, self.cwd)
                elif token.startswith("~"):
                    home = os.path.expanduser("~")
                    if path.startswith(home):
                        base = "~" + path[len(home):]
                if os.path.isdir(path) and not base.endswith("/"):
                    base += "/"
                matches.append(base)
        else:
            seen: set[str] = set()
            for pdir in os.environ.get("PATH", "").split(os.pathsep):
                if not pdir or not os.path.isdir(pdir):
                    continue
                try:
                    for entry in os.listdir(pdir):
                        if entry.startswith(token) and entry not in seen:
                            full = os.path.join(pdir, entry)
                            if os.access(full, os.X_OK) and not os.path.isdir(full):
                                seen.add(entry)
                                matches.append(entry)
                except OSError:
                    continue
            # Also include local files/dirs
            for path in sorted(glob.glob(os.path.join(self.cwd, token + "*"))):
                rel = os.path.relpath(path, self.cwd)
                if os.path.isdir(path):
                    rel += "/"
                if rel not in seen:
                    seen.add(rel)
                    matches.append(rel)
            matches.sort()

        if not matches:
            return

        if len(matches) == 1:
            completion = matches[0]
            self.buf = self.buf[:word_start] + completion + self.buf[self.cursor :]
            self.cursor = word_start + len(completion)
        else:
            common = os.path.commonprefix(matches)
            if len(common) > len(token):
                self.buf = self.buf[:word_start] + common + self.buf[self.cursor :]
                self.cursor = word_start + len(common)
            else:
                # Print candidate matches in the scroll region
                preview = "  ".join(matches[:40])
                if len(matches) > 40:
                    preview += f"  … (+{len(matches) - 40} more)"
                self._echo_in_scroll(f"\x1b[2m{preview}\x1b[0m")

        self._render_bottom_bars()

    def _echo_in_scroll(self, text: str) -> None:
        """Write text into the scroll region without disturbing bottom bars."""
        if self.alt_screen:
            return
        lines = text.splitlines() or [""]
        self._write_stdout(f"\x1b[{self.scroll_row};1H\r\n" + "\r\n".join(lines) + "\r\n")
        self.scroll_row = min(self.scroll_bottom, self.scroll_row + len(lines) + 1)

    def _show_help(self) -> None:
        """Print built-in help reference into the scroll region."""
        help_text = "\n".join([
            "\x1b[1;36mBottom-Pinned CLI Help\x1b[0m",
            "  \x1b[1mShortcuts:\x1b[0m",
            "    Ctrl+F          Add current input (or last command) to active Favorites set",
            "    Ctrl+P          Open Favorites/History picker (↑↓ select, ←→ set, ↵ use, d del, Tab switch, Esc back)",
            "    ↑ / ↓           Browse command history",
            "    Tab             Autocomplete commands and file paths",
            "    Ctrl+A / E / U / K / W   Line editing (start / end / kill left / kill right / kill word)",
            "    Ctrl+L          Clear output area",
            "    Ctrl+C          Clear prompt (when idle) or send SIGINT (when running)",
            "    Ctrl+D          Exit shell (when prompt is empty)",
            "  \x1b[1mFavorite Commands:\x1b[0m",
            "    /fav                    Open Favorites picker",
            "    /fav <#>                Load favorite # into prompt",
            "    /fav add <cmd> [# note] Add command with optional # note to active set",
            "    /fav del <#>            Delete favorite # from active set",
            "    /fav sets               List all named favorite sets",
            "    /fav use <set>          Switch to (or create) a named set",
            "    /fav delset <set>       Delete a named set",
            "    /fav load <set> <file>  Load a set from a file (uses # comments as notes)",
            "    /help                   Show this help",
        ])
        self._echo_in_scroll(help_text)
        self._render_bottom_bars()

    def _handle_fav_command(self, cmd: str) -> bool:
        """Handle /fav commands locally. Returns True if handled."""
        stripped = cmd.strip()
        if stripped != "/fav" and not stripped.startswith("/fav "):
            return False

        rest = stripped[4:].strip()
        if not rest:
            self.picker_active = True
            self.picker_section = "favorites"
            self.picker_idx = 0
            self.status_notice = ""
            self._render_bottom_bars()
            return True

        if rest == "help":
            self._show_help()
            return True

        if rest == "sets":
            summary = "  ".join(
                f"{'*' if k == self.active_fav_set else ''}{k}({len(v)})"
                for k, v in self.favorite_sets.items()
            )
            self._echo_in_scroll(f"\x1b[1;33m★ Favorite sets:\x1b[0m {summary}")
            self._render_bottom_bars()
            return True

        if rest.startswith("use ") or rest.startswith("switch "):
            set_name = rest.split(None, 1)[1].strip()
            self._switch_fav_set(set_name, create=True)
            self._render_bottom_bars()
            return True

        if rest.startswith("delset "):
            set_name = rest.split(None, 1)[1].strip()
            if set_name not in self.favorite_sets:
                self.status_notice = f"Unknown set: {set_name}"
            elif len(self.favorite_sets) <= 1:
                self.status_notice = "Cannot delete the only favorite set"
            else:
                del self.favorite_sets[set_name]
                if self.active_fav_set == set_name:
                    self.active_fav_set = next(iter(self.favorite_sets))
                self.picker_idx = 0
                self._save_favorites()
                self.status_notice = f"Deleted set: {set_name}"
            self._render_bottom_bars()
            return True

        if rest.startswith("load "):
            parts = rest[5:].strip().split(None, 1)
            if len(parts) != 2:
                self.status_notice = "Usage: /fav load <set_name> <file_path>"
            else:
                self._load_fav_set_from_file(parts[0], parts[1])
            self._render_bottom_bars()
            return True

        if rest.startswith("add "):
            self._add_favorite(rest[4:])
            self._render_bottom_bars()
            return True

        if rest.startswith("del ") or rest.startswith("rm "):
            arg = rest.split(None, 1)[1].strip()
            try:
                idx = int(arg) - 1
                if 0 <= idx < len(self.favorites):
                    self._delete_favorite(idx)
                else:
                    self.status_notice = f"Invalid favorite #: {arg}"
            except ValueError:
                self.status_notice = "Usage: /fav del <number>"
            self._render_bottom_bars()
            return True

        # /fav <number> -> load into command line
        try:
            idx = int(rest) - 1
            if 0 <= idx < len(self.favorites):
                item = self.favorites[idx]
                self.buf = item["cmd"]
                self.cursor = len(self.buf)
                self.status_notice = (
                    f"# {item['note']}" if item.get("note") else f"Loaded favorite #{idx + 1}"
                )
            else:
                self.status_notice = f"Invalid favorite #: {rest}"
        except ValueError:
            self.status_notice = "Usage: /fav | sets | use <set> | load <set> <file> | add <cmd> [# note] | del <#>"
        self._render_bottom_bars()
        return True

    def _submit_command(self) -> None:
        cmd = self.buf
        self.buf = ""
        self.cursor = 0
        self.status_notice = ""

        if not cmd.strip():
            self._render_bottom_bars()
            return

        if cmd.strip() in ("/help", "/?"):
            self._show_help()
            return

        if self._handle_fav_command(cmd):
            return

        self._save_history_entry(cmd)

        # Echo executed command in the scroll region
        self._write_stdout(
            f"\x1b[{self.scroll_row};1H\r\n\x1b[1;36m❯\x1b[0m {cmd}\r\n"
        )
        self.scroll_row = min(self.scroll_bottom, self.scroll_row + 2)

        self.state = "running"
        self._render_bottom_bars()
        self._write_pty(cmd + "\n")

    def _picker_items(self) -> list[str]:
        if self.picker_section == "favorites":
            return [item["cmd"] for item in self.favorites]
        return list(reversed(self.history))

    def _handle_picker_input(self, data: bytes) -> None:
        """Handle keystrokes when the right-panel Favorites/History picker is active."""
        buf = self._stdin_esc_buf + data
        self._stdin_esc_buf = b""
        i = 0
        n = len(buf)

        while i < n and self.picker_active:
            b = buf[i : i + 1]
            items = self._picker_items()

            if b == b"\x1b":
                if i + 1 >= n:
                    # Bare Escape exits picker
                    self.picker_active = False
                    i += 1
                    break
                nxt = buf[i + 1 : i + 2]
                if nxt == b"[":
                    if i + 2 >= n:
                        self._stdin_esc_buf = buf[i:]
                        break
                    code = buf[i + 2 : i + 3]
                    if code == b"A":  # Up
                        if items:
                            self.picker_idx = max(0, self.picker_idx - 1)
                        i += 3
                        continue
                    if code == b"B":  # Down
                        if items:
                            self.picker_idx = min(len(items) - 1, self.picker_idx + 1)
                        i += 3
                        continue
                    if code == b"D":  # Left -> previous favorite set
                        if self.picker_section == "favorites":
                            self._cycle_fav_set(-1)
                        i += 3
                        continue
                    if code == b"C":  # Right -> next favorite set
                        if self.picker_section == "favorites":
                            self._cycle_fav_set(1)
                        i += 3
                        continue
                    if code == b"3":
                        if i + 3 >= n:
                            self._stdin_esc_buf = buf[i:]
                            break
                        if buf[i + 3 : i + 4] == b"~":  # Delete
                            if self.picker_section == "favorites" and self.favorites:
                                self._delete_favorite(self.picker_idx)
                            i += 4
                            continue
                i += 2
                continue

            if b in (b"k",):
                if items:
                    self.picker_idx = max(0, self.picker_idx - 1)
                i += 1
                continue
            if b in (b"j",):
                if items:
                    self.picker_idx = min(len(items) - 1, self.picker_idx + 1)
                i += 1
                continue
            if b == b"[":  # Previous favorite set
                if self.picker_section == "favorites":
                    self._cycle_fav_set(-1)
                i += 1
                continue
            if b == b"]":  # Next favorite set
                if self.picker_section == "favorites":
                    self._cycle_fav_set(1)
                i += 1
                continue
            if b == b"\t":  # Switch between favorites and history
                self.picker_section = "history" if self.picker_section == "favorites" else "favorites"
                self.picker_idx = 0
                i += 1
                continue
            if b in (b"\r", b"\n"):  # Select item into command line
                if items and 0 <= self.picker_idx < len(items):
                    self.buf = items[self.picker_idx]
                    self.cursor = len(self.buf)
                self.picker_active = False
                self.status_notice = ""
                i += 1
                break
            if b in (b"d", b"\x7f", b"\x08"):  # Delete favorite
                if self.picker_section == "favorites" and self.favorites:
                    self._delete_favorite(self.picker_idx)
                i += 1
                continue
            if b in (b"\x10", b"q", b"\x03"):  # Ctrl+P, q, Ctrl+C exits picker
                self.picker_active = False
                self.status_notice = ""
                i += 1
                break
            i += 1

        self._render_bottom_bars()

    def _handle_idle_input(self, data: bytes) -> None:
        """Process keystrokes in the bottom-pinned line editor."""
        if self.picker_active:
            self._handle_picker_input(data)
            return

        buf = self._stdin_esc_buf + data
        self._stdin_esc_buf = b""
        self.status_notice = ""

        i = 0
        n = len(buf)
        while i < n:
            b = buf[i : i + 1]

            # Escape sequences (arrows, Home, End, Delete)
            if b == b"\x1b":
                if i + 1 >= n:
                    self._stdin_esc_buf = buf[i:]
                    break
                nxt = buf[i + 1 : i + 2]
                if nxt == b"[":
                    if i + 2 >= n:
                        self._stdin_esc_buf = buf[i:]
                        break
                    code = buf[i + 2 : i + 3]
                    if code == b"D":  # Left
                        if self.cursor > 0:
                            self.cursor -= 1
                        i += 3
                        continue
                    if code == b"C":  # Right
                        if self.cursor < len(self.buf):
                            self.cursor += 1
                        i += 3
                        continue
                    if code == b"A":  # Up (history prev)
                        if self.history and self.history_idx > 0:
                            if self.history_idx == len(self.history):
                                self.draft_buf = self.buf
                            self.history_idx -= 1
                            self.buf = self.history[self.history_idx]
                            self.cursor = len(self.buf)
                        i += 3
                        continue
                    if code == b"B":  # Down (history next)
                        if self.history_idx < len(self.history):
                            self.history_idx += 1
                            if self.history_idx == len(self.history):
                                self.buf = self.draft_buf
                            else:
                                self.buf = self.history[self.history_idx]
                            self.cursor = len(self.buf)
                        i += 3
                        continue
                    if code == b"H":  # Home
                        self.cursor = 0
                        i += 3
                        continue
                    if code == b"F":  # End
                        self.cursor = len(self.buf)
                        i += 3
                        continue
                    if code in (b"1", b"3", b"4"):
                        if i + 3 >= n:
                            self._stdin_esc_buf = buf[i:]
                            break
                        if buf[i + 3 : i + 4] == b"~":
                            if code == b"3" and self.cursor < len(self.buf):
                                self.buf = self.buf[: self.cursor] + self.buf[self.cursor + 1 :]
                            elif code == b"1":
                                self.cursor = 0
                            elif code == b"4":
                                self.cursor = len(self.buf)
                            i += 4
                            continue
                i += 2
                continue

            if b in (b"\r", b"\n"):
                self._submit_command()
                i += 1
                continue
            if b in (b"\x7f", b"\x08"):  # Backspace
                if self.cursor > 0:
                    self.buf = self.buf[: self.cursor - 1] + self.buf[self.cursor :]
                    self.cursor -= 1
                i += 1
                continue
            if b == b"\t":  # Tab completion
                self._complete_input()
                i += 1
                continue
            if b == b"\x01":  # Ctrl+A
                self.cursor = 0
                i += 1
                continue
            if b == b"\x05":  # Ctrl+E
                self.cursor = len(self.buf)
                i += 1
                continue
            if b == b"\x15":  # Ctrl+U
                self.buf = self.buf[self.cursor :]
                self.cursor = 0
                i += 1
                continue
            if b == b"\x0b":  # Ctrl+K
                self.buf = self.buf[: self.cursor]
                i += 1
                continue
            if b == b"\x17":  # Ctrl+W
                left = self.buf[: self.cursor].rstrip()
                idx = left.rfind(" ")
                new_pos = idx + 1 if idx != -1 else 0
                self.buf = self.buf[:new_pos] + self.buf[self.cursor :]
                self.cursor = new_pos
                i += 1
                continue
            if b == b"\x06":  # Ctrl+F -> Add current input (or last history cmd) to Favorites
                target = self.buf.strip()
                if not target and self.history:
                    target = self.history[-1]
                self._add_favorite(target)
                i += 1
                continue
            if b == b"\x10":  # Ctrl+P -> Open Favorites/History picker
                self.picker_active = True
                self.picker_section = "favorites"
                self.picker_idx = 0
                self._render_bottom_bars()
                return
            if b == b"\x0c":  # Ctrl+L
                self._setup_scroll_region(clear_screen=True)
                self._render_bottom_bars()
                i += 1
                continue
            if b == b"\x03":  # Ctrl+C
                self.buf = ""
                self.cursor = 0
                i += 1
                continue
            if b == b"\x04":  # Ctrl+D
                if not self.buf:
                    self._write_pty("exit\n")
                    self.running = False
                    return
                elif self.cursor < len(self.buf):
                    self.buf = self.buf[: self.cursor] + self.buf[self.cursor + 1 :]
                i += 1
                continue

            # Printable UTF-8 character
            if b[0] >= 0x20:
                # Determine UTF-8 byte length
                first = b[0]
                char_len = 1
                if first & 0xE0 == 0xC0:
                    char_len = 2
                elif first & 0xF0 == 0xE0:
                    char_len = 3
                elif first & 0xF8 == 0xF0:
                    char_len = 4

                if i + char_len > n:
                    self._stdin_esc_buf = buf[i:]
                    break

                ch = buf[i : i + char_len].decode("utf-8", errors="replace")
                self.buf = self.buf[: self.cursor] + ch + self.buf[self.cursor :]
                self.cursor += len(ch)
                i += char_len
                continue

            i += 1

        if self.state == "idle":
            self._render_bottom_bars()

    def run(self) -> int:
        if not os.isatty(self.stdin_fd):
            print("bottom_cli requires an interactive TTY.", file=sys.stderr)
            return 1

        self.rcfile = create_rcfile()
        self.orig_termios = termios.tcgetattr(self.stdin_fd)
        signal.signal(signal.SIGWINCH, self._on_sigwinch)

        pid, master_fd = pty.fork()
        if pid == 0:
            # Child process: launch bash with our rcfile
            os.execvp(self.shell, [self.shell, "--rcfile", self.rcfile, "-i"])
            os._exit(127)

        self.child_pid = pid
        self.master_fd = master_fd
        set_winsize(self.master_fd, self.scroll_bottom, self.main_cols)

        try:
            tty.setraw(self.stdin_fd)
            self._setup_scroll_region(clear_screen=True)
            self._render_bottom_bars()
            last_clock_sec = -1

            while self.running:
                if self._winch_pending:
                    self._handle_resize()

                try:
                    rlist, _, _ = select.select([self.stdin_fd, self.master_fd], [], [], 0.5)
                except select.error as e:
                    if e.args[0] == errno.EINTR:
                        continue
                    raise

                # Refresh clock on the command line once per second when idle
                if not rlist and self.state == "idle" and not self.alt_screen:
                    sec = datetime.now().second
                    if sec != last_clock_sec:
                        last_clock_sec = sec
                        self._render_bottom_bars()

                if self.master_fd in rlist:
                    try:
                        chunk = os.read(self.master_fd, 4096)
                    except OSError as e:
                        if e.errno == errno.EIO:
                            break
                        raise
                    if not chunk:
                        break
                    self._process_pty_output(chunk)

                if self.stdin_fd in rlist:
                    data = os.read(self.stdin_fd, 4096)
                    if not data:
                        break
                    if self.alt_screen or self.state == "running":
                        self._write_pty(data)
                    else:
                        self._handle_idle_input(data)
        finally:
            # Restore terminal state cleanly
            if self.orig_termios is not None:
                termios.tcsetattr(self.stdin_fd, termios.TCSADRAIN, self.orig_termios)
            self._write_stdout("\x1b[r\x1b[2J\x1b[H\x1b[?25h")
            if self.master_fd is not None:
                try:
                    os.close(self.master_fd)
                except OSError:
                    pass
            if self.child_pid is not None:
                try:
                    os.waitpid(self.child_pid, os.WNOHANG)
                except OSError:
                    pass
            if self.rcfile and os.path.exists(self.rcfile):
                try:
                    os.unlink(self.rcfile)
                except OSError:
                    pass

        return self.last_exit_code


def main() -> int:
    shell = os.environ.get("SHELL", "/bin/bash")
    if not shell.endswith("bash"):
        # Default to bash for PROMPT_COMMAND OSC hook compatibility
        shell = "/bin/bash"
    return BottomCLI(shell=shell).run()


if __name__ == "__main__":
    sys.exit(main())
