# Project Rules

## Testing Requirements

Every time code is changed, you MUST complete ALL of these steps in order before considering the task done:

1. Run `python -c "import py_compile; py_compile.compile('multi_claude.py', doraise=True)"` to verify Python syntax
2. Start the server and verify the UI loads at http://localhost:8765
3. Test any modified or new functionality in the browser before considering the task done
4. Commit all verified changes with a descriptive commit message
