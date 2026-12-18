# Project Rules

## Testing Requirements

Every time code is changed, you MUST complete ALL of these steps in order before considering the task done:

1. Run `python -m ruff check .` and `python -c "import py_compile; py_compile.compile('multi_claude.py', doraise=True); py_compile.compile('automation_engine.py', doraise=True)"` to verify Python syntax
2. Run the test suite with `python -m pytest tests` and make sure every test passes (first time only: `pip install -r requirements-dev.txt`)
3. Start the server and verify the UI loads at http://localhost:8765 (if 8765 is already in use by a live session, test on another port: `python multi_claude.py --no-browser --port 8766`)
4. Test any modified or new functionality in the browser before considering the task done
5. Commit all verified changes with a descriptive commit message

## Layout

- `multi_claude.py` is the server only. The UI lives in `static/` (`index.html`, `app.css`, `app.js`, `extras.js`); edit those, not Python strings.
- Calls that write to a terminal or to disk need the `X-MC-Token` header (`API_TOKEN`); `app.js` adds it to `POST /api/panels/*`.

## Automations

- `automation_engine.py`: runner, scheduler, approvals and the builder endpoint (`/api/automations/*`).
- `automations/<slug>/`: one folder per automation (`automation.json` + `prompt.md`). The format is in `automations/README.md`.
- When the user says "do this in automation", "automate X" or similar, use the `automation` skill: define an automation, don't do the task.
