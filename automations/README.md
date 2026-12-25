# Automations

Automations live in **two places** — both are picked up automatically by Multi-Claude Terminal
(the **Automations** tab). Nothing needs registering.

**Central (this repo):**
```
Multi-Claude/automations/
  <slug>/
    automation.json
    prompt.md
```

**Per-project (any sibling repo):**
```
../SomeOtherRepo/automations/
  <slug>/
    automation.json
    prompt.md
```
The app scans every sibling directory (next to Multi-Claude) that contains an `automations/`
subfolder. Automations from other repos appear with their repo name as a blue tag in the UI.
Their slugs are prefixed automatically (`reponame--slug`).

Each automation folder contains:
```
  automation.json       settings (below)
  prompt.md             what Claude should do on every run
  runs/                 run logs + metadata        (git-ignored, written by the server)
  .state.json           scheduler bookkeeping      (git-ignored, written by the server)
```

**Add to your .gitignore** in any project repo that gets an `automations/` folder:
```
automations/*/runs/
automations/*/.state.json
automations/_builder/
automations/.generated/
```

## automation.json

```json
{
  "name": "Nightly test run",
  "description": "Runs the test suite in Plan-My-Trip and summarizes failures.",
  "enabled": true,
  "cwd": "C:/Users/me/Documents/GitHub/Plan-My-Trip",
  "model": "sonnet",
  "permission_mode": "bypassPermissions",
  "high_impact": false,
  "schedule": { "daily_at": "02:00", "days": ["mon", "tue", "wed", "thu", "fri"] },
  "target": "headless",
  "timeout_minutes": 30
}
```

| field | meaning |
|---|---|
| `name` | Display name. |
| `description` | One or two sentences: what it does and any assumptions. |
| `enabled` | `false` pauses the schedule (manual **Run now** still works). |
| `cwd` | Working directory for the run. Absolute path, or relative to the repo the automation lives in. Default `"."`. Use forward slashes (`C:/Users/...`) so the JSON stays valid. |
| `model` | `sonnet` (default), `opus`, `haiku`, or a full model id. |
| `permission_mode` | `bypassPermissions` (fully unattended, the default), `auto`, `acceptEdits`, `dontAsk`, or `plan`. |
| `high_impact` | `true` means scheduled runs wait for **Approve** in the UI instead of running on their own. |
| `schedule` | `null` (run on demand), `{"every_minutes": N}` (N a whole number, 1 or more), or `{"daily_at": "HH:MM", "days": [...]}`. `days` is optional (default: every day) and uses `mon`…`sun`. Times are local. |
| `target` | `"headless"` (default) runs `claude -p` in the background. `{"panel": "<panel name>"}` instead types the prompt into the open terminal panel with that name, queued until it is idle. |
| `timeout_minutes` | The run is killed after this long. A number above 0 (`true`/`false` are not numbers here). Default 30. |

## prompt.md

The full instructions for a headless Claude that has **no memory** of the conversation that
created it. Include:

- **Goal**: what should be true when the run finishes.
- **Steps**: concrete commands, files and URLs to use.
- **Verification**: how to check the work succeeded.
- **Report**: end with a short summary (what changed, what failed, anything needing a human).

## Choosing permissions

Most automations run **unattended**: `"permission_mode": "bypassPermissions"`, `"high_impact": false`.

For **read-only** automations (reports, summaries, status checks), use `"permission_mode": "dontAsk"`
instead. File reads and Claude Code's built-in read-only shell commands (`ls`, `cat`, `grep`,
read-only `git status`/`git diff`/`git log`, and so on) still run inside `cwd`, and anything that
would need approval, such as an edit or a write command, is denied rather than run. The run log
lists any blocked calls. `automations/weekday-repo-summary` is an example.

Set `"high_impact": true` when the task can do real damage or reaches outside its own
working directory, for example:

- pushing to git remotes, merging, force-pushing, or opening PRs
- deploying, publishing, or releasing
- deleting files or data, dropping tables, or rewriting history
- sending emails, messages, or posts, or calling external APIs that change things
- spending money, or changing system or global configuration

For high-impact automations, choose a tighter `permission_mode` (usually `auto` or
`acceptEdits`). Their scheduled runs then wait for approval. Clicking **Run now** counts
as approval.

## How runs happen

- **Run now** in the UI, the schedule, or **Approve** for a pending high-impact run.
- Headless runs execute `claude -p --output-format stream-json` in `cwd`, with the prompt
  from `prompt.md`. A readable log streams into `runs/<run-id>.log`.
- The same automation never runs twice at once. A schedule tick that finds it still
  running is skipped.

## Running without the Multi-Claude server

`run_automation.py` is a standalone runner. It fires automations directly — no browser,
no FastAPI server, no localhost required:

```bat
# Run one automation now
python run_automation.py my-slug

# List all automations and show which are registered in Windows Task Scheduler
python run_automation.py --list

# Register all enabled schedules with Windows Task Scheduler (runs at boot, any time)
python run_automation.py --sync-schedules

# Remove all MultiClaude-* entries from Task Scheduler
python run_automation.py --remove-schedules
```

Or click **Sync** in the Automations tab of the UI — it calls `--sync-schedules` for you.

Task Scheduler fires `run_automation.py <slug> --trigger schedule` on each automation's
configured schedule. Logs land in the same `runs/` folders, so they appear in the
Multi-Claude UI when it is open later.

A shared `.running.lock` file prevents both paths from firing the same automation at once.
The runner creates it atomically, so two runs that start together can't both get it, and a
lock left by a process that has exited is taken over. If a run breaks off partway, the runner
stops Claude and still records the exit code.

## Tests

- `tests/test_resolve_cwd.py` checks how a run's working folder is chosen: relative `cwd`
  values resolve against the repo the automation lives in, for this repo and for sibling
  repos.
- `tests/test_validate_config.py` checks the automation.json check: schedule times, days,
  `every_minutes`, `timeout_minutes` and the other fields. A file that fails it shows its
  errors in the Automations tab and is never scheduled.
- `tests/test_origin_guard.py` checks that only the app's own localhost page can open a
  terminal or call the API (see `origin_guard.py`).
- `tests/test_server.py` checks that every automation route that writes, runs or deletes
  refuses a request without the page's token.
- `tests/test_run_automation.py` checks the standalone runner: reading automation.json and
  prompt.md, the lock file, the runs it skips (disabled, empty prompt, high impact, panel
  target), the Task Scheduler commands, the log lines, its refusal of slugs like `../x` that
  would reach outside `automations/`, and that a run that breaks off partway stops Claude,
  records the exit code and releases the lock.
- `tests/test_engine_files.py` checks the lock file (one winner when runs start together,
  stale locks taken over), the Windows-safe process check, and that config and state files
  are written whole or not at all.

Run them from the repo root (the cwd and config tests need the packages in
`requirements.txt`, which install on any OS):

```
python -m unittest discover tests
```
