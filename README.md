# docksh

A lightweight, zero-dependency Python PTY shell wrapper that docks your command line at the bottom of the terminal—inspired by modern AI CLI interfaces—while keeping full Linux/bash terminal functionality intact.

## Screenshots

![docksh main view](assets/docksh-main.png)

![docksh interactive Favorites picker](assets/docksh-picker.png)

## Layout

```text
┌───────────────────────────────────────┬──────────────────────────┐
│                                       │  History (12)            │
│  $ git status -sb                     │──────────────────────────│
│   M docksh.py                         │  12 git status -sb       │
│                                       │  11 pytest -q            │
│  (scrollable output region)           ├──────────────────────────┤
│                                       │  ★ tests (4)             │
│                                       │   1 python3 tests/…      │
│                                       │   2 pytest -q # fast     │
│                                       │  ^F add · ^P pick · /fav │
├───────────────────────────────────────┴──────────────────────────┤
│  ^F fav · ^P pick · Tab complete · ^D exit ────────── ✓ │ READY  │
│  [2026-12-13 11:16:00] ~/projects/docksh ❯ _                     │
└──────────────────────────────────────────────────────────────────┘
```

## Features

* **Bottom-Pinned Command Line**: Anchors the prompt at the bottom row with live date/time (`[YYYY-MM-DD HH:MM:SS]`), current working directory (`pwd`), and status indicator (`✓` / `✗ <code>` + `READY`/`RUNNING`).
* **Real PTY & Full Terminal Compatibility**:
  * Loads your `~/.bashrc` (aliases, `PATH`, functions).
  * Forwards `Ctrl+C`, `Ctrl+D`, job control, and interactive stdin directly to running commands.
  * Automatically switches to full-screen passthrough for alternate-screen TUI apps (`vim`, `less`, `htop`, etc.) and restores the docked layout on exit.
  * Clears the screen cleanly on exit (`Ctrl+D` / `exit`).
* **Right-Hand History & Named Favorite Sets** (shown when terminal width `>= 60` and height `>= 6`):
  * **Top-Right (`History`)**: Live command history, highlighting the active entry when browsing with `↑`/`↓`.
  * **Bottom-Right (`★ <set_name>`)**: Named sets of frequently used commands with `#` comment notes, persisted to `~/.bottom_cli_favorites.json`.
* **Live `/` Command Hints & `Tab` Completion**:
  * Typing `/` shows live command options in the status bar; `Tab` completes `/help`, `/fav` subcommands, set names, file paths, and `$PATH` executables.

## Quick Start

```bash
python3 docksh.py
# or
./docksh.py
```

## Keyboard Shortcuts

| Shortcut | Action |
| :--- | :--- |
| `Ctrl+F` | Add current input (or last command) to the active Favorites set |
| `Ctrl+P` | Open Favorites/History picker (`↑↓` select, `←→` switch set, `↵` use, `d` delete, `Tab` switch pane, `Esc` back) |
| `↑` / `↓` | Browse command history |
| `Tab` | Autocomplete `/` commands, sets, paths, and executables |
| `Ctrl+A` / `Ctrl+E` | Jump to start / end of line |
| `Ctrl+U` / `Ctrl+K` / `Ctrl+W` | Kill to start / kill to end / kill previous word |
| `Ctrl+L` | Clear output pane |
| `Ctrl+C` | Clear prompt (when idle) or send `SIGINT` (when running) |
| `Ctrl+D` | Exit `docksh` cleanly (when prompt is empty) |

## Built-in `/` Commands

* `/help` (or `/?`, `/fav help`) — Show shortcuts and command reference
* `/fav` — Open the interactive Favorites/History picker
* `/fav add <cmd> [# note]` — Add a command with an optional `#` note to the active set
* `/fav del <#>` — Delete favorite `#` from the active set
* `/fav <#>` — Load favorite `#` into the prompt
* `/fav sets` — List all named favorite sets
* `/fav use <set>` — Switch to (or create) a named set
* `/fav delset <set>` — Delete a named set
* `/fav load <set> <file>` — Load a named set from a script/text file (uses `#` comments as notes)

## Sample Favorite Sets

Ready-to-use sample sets are included in [samples/](samples/):

```text
/fav load tests samples/tests.sh
/fav load loads samples/loads.sh
/fav load reset samples/reset.sh
```

## Running Tests

```bash
python3 tests/test_docksh.py
```

## Requirements

* Linux / POSIX terminal with Python 3.10+ (uses standard library only: `pty`, `termios`, `tty`, `select`, `fcntl`).
