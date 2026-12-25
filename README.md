# Multi-Claude Terminal

A local web app that runs several Claude Code sessions side by side. Each panel in the
browser is a real interactive `claude` terminal (xterm.js in the page, a PTY on the
backend). It also runs **automations**: saved Claude tasks that run on demand or on a
schedule.

A token bar under the header shows the tokens for the active panel's last message, its
session so far, and today's total for all Claude Code use on the PC. A new log that no
panel owns, like an automation run, joins today's total within about 30 seconds. Only
the app's own localhost page can open a terminal or call the API, so other websites open
in your browser can't reach it.

It is built for **Windows** (`pywinpty`). On macOS and Linux it falls back to `ptyprocess`; that path is untested.

## Requirements

- Windows with Python 3.10 or newer on `PATH`
- Claude Code installed, so `claude` is on `PATH`
- The Python packages in `requirements.txt`:

```
pip install -r requirements.txt
```

## Running

Double-click `multi-claude.bat`, or run it from a terminal. It checks for Python and the
`claude` CLI, installs any missing packages, and starts the app.

Or start it directly:

```
python multi_claude.py
```

It serves on http://localhost:8765 (local only) and opens your browser. Options:

- `--port 8766` to use another port, for example when 8765 is already in use
- `--no-browser` to skip opening the browser

## Features worth knowing

- **Images:** press Ctrl+V with an image on the clipboard, click the picture button in a panel header, or drop an image file on a panel. It is saved under `%TEMP%\multi-claude-pastes` (files older than a week are deleted at startup) and its path is typed into the prompt.
- **Resume:** a panel that reconnects, or a page that reloads or restarts with the app, picks its conversation back up (`claude --resume`). **Restart** (Ctrl+Shift+R) starts a fresh one.
- **Notify:** turn on **Notify** to get a tab-title count, a pulsing border and a desktop notification when a background panel finishes working or waits for you.
- **Search all** (Ctrl+Shift+G) searches the scrollback of every panel. **F1** lists the shortcuts.
- **Today** in the token bar counts every Claude Code log on the PC. It reads `~/.claude`, `$CLAUDE_CONFIG_DIR`, `~/.config/claude` and Claude Desktop's agent sessions. To add more folders (a WSL home, another profile) set `MULTI_CLAUDE_EXTRA_LOG_DIRS` (separate with `;`) or create `token_sources.json` next to `multi_claude.py`: `{"dirs": ["\\\\wsl$\\Ubuntu\\home\\me\\.claude\\projects"]}`. Hover the number to see each folder's share; click it to include cache reads. Only tools that write Claude Code logs can be counted; claude.ai chats and other vendors' tools leave nothing to read.
- Commits made in panels need a git identity: `git config --global user.name "..."` and `user.email`. The server warns at startup if they are missing.

## Automations

Each automation is a folder under `automations/<slug>/` with an `automation.json` and a
`prompt.md`. Sibling repos next to this one can hold their own `automations/` folders too.
Manage them in the **Automations** tab of the app. The format, permission modes and
scheduling are described in [`automations/README.md`](automations/README.md).

To run automations without the app open, use the standalone runner:

```
python run_automation.py --list              # show automations and schedule status
python run_automation.py <slug>              # run one now
python run_automation.py --sync-schedules    # register schedules with Windows Task Scheduler
python run_automation.py --remove-schedules  # remove them again
```

## Project layout

- `multi_claude.py`: the web server (terminals, API)
- `static/`: the browser UI (`index.html`, `app.css`, `app.js`, `extras.js`, `grid.js`) and a local copy of xterm.js in `vendor/`, so the app works offline
- `origin_guard.py`: lets only the app's own localhost page use the API and terminals
  (every POST, PUT and DELETE also needs the page's per-run token, so other programs on the PC can't drive the app)
- `token_usage.py`: reads Claude Code's session logs to count tokens for the token bar
- `automation_engine.py`: automation runner, scheduler, approvals and the `/api/automations/*` endpoints
- `run_automation.py`: standalone runner used by Windows Task Scheduler
- `automations/`: automation definitions
- `tests/`: unit tests (`tests/js/` holds the JavaScript ones, run with Node's built-in test runner)
- `.github/workflows/tests.yml`: runs the tests on Windows on every push

## Tests

From the repo root, install the app's packages plus pytest once, then run the suite:

```
pip install -r requirements-dev.txt
python -m pytest tests
python -m ruff check .
node --test tests/js/grid.test.js
```

The JavaScript tests need only Node (no npm packages). GitHub Actions runs the same suite on Windows on every push (the **Tests** workflow).

## Logs

The server logs to the console at INFO level. Errors that are expected and harmless,
such as a failed resize or closing a socket the browser already closed, are logged at
DEBUG level and stay hidden unless you raise the log level.
