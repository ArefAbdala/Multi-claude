# Automations

Each automation is one folder here, picked up automatically by Multi-Claude Terminal
(the **Automations** tab). Nothing needs registering. Drop a folder in, and it shows up.

```
automations/
  <slug>/                 lowercase-with-dashes, e.g. nightly-test-run
    automation.json       settings (below)
    prompt.md             what Claude should do on every run
    runs/                 run logs + metadata        (git-ignored, written by the server)
    .state.json           scheduler bookkeeping      (git-ignored, written by the server)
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
| `cwd` | Working directory for the run. Absolute, or relative to this project. Default `"."`. Use forward slashes (`C:/Users/...`) so the JSON stays valid. |
| `model` | `sonnet` (default), `opus`, `haiku`, or a full model id. |
| `permission_mode` | `bypassPermissions` (fully unattended, the default), `auto`, `acceptEdits`, `dontAsk`, or `plan`. |
| `high_impact` | `true` means scheduled runs wait for **Approve** in the UI instead of running on their own. |
| `schedule` | `null` (run on demand), `{"every_minutes": N}`, or `{"daily_at": "HH:MM", "days": [...]}`. `days` is optional (default: every day) and uses `mon`…`sun`. Times are local. |
| `target` | `"headless"` (default) runs `claude -p` in the background. `{"panel": "<panel name>"}` instead types the prompt into the open terminal panel with that name, queued until it is idle. |
| `timeout_minutes` | The run is killed after this long. Default 30. |

## prompt.md

The full instructions for a headless Claude that has **no memory** of the conversation that
created it. Include:

- **Goal**: what should be true when the run finishes.
- **Steps**: concrete commands, files and URLs to use.
- **Verification**: how to check the work succeeded.
- **Report**: end with a short summary (what changed, what failed, anything needing a human).

## Choosing permissions

Most automations run **unattended**: `"permission_mode": "bypassPermissions"`, `"high_impact": false`.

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
