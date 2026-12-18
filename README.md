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

It runs on **Windows**: the terminal backend uses `pywinpty`.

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

- `multi_claude.py`: the web server and the browser UI
- `origin_guard.py`: lets only the app's own localhost page use the API and terminals
- `token_usage.py`: reads Claude Code's session logs to count tokens for the token bar
- `automation_engine.py`: automation runner, scheduler, approvals and the `/api/automations/*` endpoints
- `run_automation.py`: standalone runner used by Windows Task Scheduler
- `automations/`: automation definitions
- `tests/`: unit tests
- `.github/workflows/tests.yml`: runs the tests on Windows on every push

## Tests

From the repo root, install the app's packages plus pytest once, then run the suite:

```
pip install -r requirements-dev.txt
python -m pytest tests
```

GitHub Actions runs the same suite on Windows on every push (the **Tests** workflow).

## Logs

The server logs to the console at INFO level. Errors that are expected and harmless,
such as a failed resize or closing a socket the browser already closed, are logged at
DEBUG level and stay hidden unless you raise the log level.
