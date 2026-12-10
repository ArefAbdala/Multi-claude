---
name: automation
description: Create or change a Multi-Claude automation (a saved Claude task that runs on demand or on a schedule). Use when the user says "do this in automation", "make this an automation", "automate X", "run X every day/hour", or asks to change an existing automation.
---

# Creating a Multi-Claude automation

Do NOT perform the task itself. Define an automation that the Multi-Claude server runs later.

1. Read `automations/README.md` in this repo. It is the exact format and the permission rules.
2. List `automations/` to see existing ones. Edit one in place only if the user is clearly
   asking to change it.
3. Create `automations/<slug>/automation.json` and `automations/<slug>/prompt.md`.
   - `cwd`: the project the task is about, written with forward slashes (`C:/Users/...`). Sibling projects live next to this repo, in the
     parent folder. Read that project enough to make the prompt concrete.
   - `prompt.md`: standalone instructions for a headless Claude with no memory of this
     conversation (goal, steps, verification, final summary).
   - `high_impact` and `permission_mode` follow the README: unattended
     (`bypassPermissions`) by default, `high_impact: true` with a tighter mode for
     pushes, deploys, deletions, outbound messages, and spending.
   - `schedule`: only if the user asked for one; otherwise `null`.
4. Validate: `python -c "import json,sys; json.load(open(sys.argv[1]))" automations/<slug>/automation.json`
5. Tell the user the slug, what it does, the schedule, the permission mode, and any
   assumptions. It now appears in the **Automations** tab of Multi-Claude
   (http://localhost:8765), where it can be run, edited, or approved.
