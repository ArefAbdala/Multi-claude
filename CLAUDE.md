# Project Rules

## Testing Requirements

Every time code is changed, you MUST complete ALL of these steps in order before considering the task done:

1. Run `python -m ruff check .` and `python -c "import glob, py_compile; [py_compile.compile(f, doraise=True) for f in sorted(glob.glob('*.py'))]"` to verify Python syntax
2. Run the test suite with `python -m pytest tests` and `node --test tests/js/grid.test.js`, and make sure every test passes (first time only: `pip install -r requirements-dev.txt`)
3. Start the server and verify the UI loads at http://localhost:8765 (if 8765 is already in use by a live session, test on another port: `python multi_claude.py --no-browser --port 8766`)
4. Test any modified or new functionality in the browser before considering the task done
5. Commit all verified changes with a descriptive commit message

## Layout

- `multi_claude.py` is the server only. The UI lives in `static/` (`index.html`, `app.css`, `app.js`, `extras.js`, and `grid.js` for the extend/undo grid maths, which has no DOM code so Node can test it); edit those, not Python strings.
- Every route that writes to a terminal or disk, starts a run or restarts the app (any POST, PUT or DELETE) needs the `X-MC-Token` header (`API_TOKEN`); `app.js` adds it to every non-GET call. New write routes must call `_require_token` (or use `dependencies=TOKEN` in `automation_engine.py`), and `tests/test_server.py` should check they refuse a request with no token.

## Automations

- `automation_engine.py`: runner, scheduler, approvals and the builder endpoint (`/api/automations/*`).
- `automations/<slug>/`: one folder per automation (`automation.json` + `prompt.md`). The format is in `automations/README.md`.
- When the user says "do this in automation", "automate X" or similar, use the `automation` skill: define an automation, don't do the task.

## Privacy

- Never commit the user's personal information (name, email address, phone, home paths like `C:/Users/<name>/...`, tokens, keys, `.env` files, or contents of `~/.claude.json`) in code, tests, docs, automations or commit messages. Use placeholders such as `you@example.com` and `Your Name`.
- Before every commit, check `git diff --cached` for such data and remove it first.
- The git author identity set in git config is the one allowed exception; never copy it into files.
