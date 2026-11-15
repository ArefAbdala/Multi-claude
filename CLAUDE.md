# Project Rules

## Testing Requirements

All changes to this project must be syntax-checked and tested before being marked as complete:

1. Run `python -c "import py_compile; py_compile.compile('multi_claude.py', doraise=True)"` to verify Python syntax
2. Start the server and verify the UI loads at http://localhost:8765
3. Test any modified or new functionality in the browser before considering the task done
