"""Multi-Claude Chat — web-based terminal multiplexer for Claude Code.

Each panel is a real interactive terminal running `claude`.
Uses xterm.js in the browser and PTY on the backend.
Run this file and open http://localhost:8765 in your browser.
"""

from __future__ import annotations

import asyncio
import collections
import datetime
import json
import logging
import os
import re
import shlex
import shutil
import sys
import threading
import time
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from winpty import PtyProcess

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
log = logging.getLogger("multi_claude")

app = FastAPI()

CLAUDE_CLI = shutil.which("claude")
_server_start = time.time()

# Tracks currently-alive PTY sessions: panel_id → {start, dir}
_active_ptys: dict = {}
# Rolling output buffers for cross-session context: panel_id → deque of text lines
_panel_buffers: dict[str, collections.deque] = {}
# Circular log of notable events (session deaths, spawn errors)
_event_log: collections.deque = collections.deque(maxlen=100)
# Thread safety for shared state
_state_lock = threading.Lock()
MAX_PANELS = 16
# ANSI escape sequence stripper — used to store clean text in panel buffers
_ANSI_RE = re.compile(r'\x1b(?:\[[0-9;]*[A-Za-z]|\][^\x07]*[\x07\x1b\\]|[^@-_][@-_])')

# ── Usage stats ───────────────────────────────────────────────────────────────
_usage_cache: dict | None = None
_usage_cache_time: float = 0.0
_USAGE_CACHE_TTL = 15  # seconds — re-scan files at most once per 15 s


def _get_usage_stats() -> dict:
    """Scan ~/.claude/projects JSONL files and return session/weekly token totals."""
    global _usage_cache, _usage_cache_time
    now = time.time()
    if _usage_cache is not None and (now - _usage_cache_time) < _USAGE_CACHE_TTL:
        return _usage_cache

    # Session = 5-hour rolling window; Week = rolling 7 days
    local_now = datetime.datetime.now()
    session_ts = (local_now - datetime.timedelta(hours=5)).timestamp()
    week_ts = (local_now - datetime.timedelta(days=7)).timestamp()

    session = {"input_tokens": 0, "output_tokens": 0, "cache_creation_tokens": 0, "cache_read_tokens": 0}
    weekly = {"input_tokens": 0, "output_tokens": 0, "cache_creation_tokens": 0, "cache_read_tokens": 0}
    earliest_session_ts = None
    earliest_weekly_ts = None

    projects_dir = Path.home() / ".claude" / "projects"
    if projects_dir.exists():
        for jsonl_path in projects_dir.rglob("*.jsonl"):
            try:
                if jsonl_path.stat().st_mtime < week_ts:
                    continue
            except Exception:
                continue
            try:
                with jsonl_path.open("r", encoding="utf-8", errors="replace") as fh:
                    for raw_line in fh:
                        raw_line = raw_line.strip()
                        if not raw_line:
                            continue
                        try:
                            entry = json.loads(raw_line)
                        except json.JSONDecodeError:
                            continue
                        if entry.get("type") != "assistant":
                            continue
                        msg = entry.get("message", {})
                        if not isinstance(msg, dict):
                            continue
                        usage = msg.get("usage")
                        if not usage:
                            continue

                        # Parse UTC timestamp from entry
                        ts_str = entry.get("timestamp", "")
                        try:
                            entry_ts = datetime.datetime.fromisoformat(
                                ts_str.replace("Z", "+00:00")
                            ).timestamp()
                        except (ValueError, AttributeError):
                            entry_ts = jsonl_path.stat().st_mtime

                        if entry_ts < week_ts:
                            continue

                        inp = usage.get("input_tokens", 0)
                        out = usage.get("output_tokens", 0)
                        cache_write = usage.get("cache_creation_input_tokens", 0)
                        cache_read = usage.get("cache_read_input_tokens", 0)

                        weekly["input_tokens"] += inp
                        weekly["output_tokens"] += out
                        weekly["cache_creation_tokens"] += cache_write
                        weekly["cache_read_tokens"] += cache_read
                        if earliest_weekly_ts is None or entry_ts < earliest_weekly_ts:
                            earliest_weekly_ts = entry_ts

                        if entry_ts >= session_ts:
                            session["input_tokens"] += inp
                            session["output_tokens"] += out
                            session["cache_creation_tokens"] += cache_write
                            session["cache_read_tokens"] += cache_read
                            if earliest_session_ts is None or entry_ts < earliest_session_ts:
                                earliest_session_ts = entry_ts
            except Exception:
                pass

    # Compute effective tokens: cache reads cost ~10% of normal input tokens
    for bucket in (session, weekly):
        bucket["effective_tokens"] = (
            bucket["input_tokens"]
            + bucket["output_tokens"]
            + bucket["cache_creation_tokens"]
            + int(bucket["cache_read_tokens"] * 0.1)
        )

    # Resets = when the earliest entry exits its rolling window
    now_ts = local_now.timestamp()
    session_resets_at = (earliest_session_ts + 5 * 3600) if earliest_session_ts else (now_ts + 5 * 3600)
    week_resets_at = (earliest_weekly_ts + 7 * 86400) if earliest_weekly_ts else (now_ts + 7 * 86400)
    result = {
        "session": session,
        "weekly": weekly,
        "session_resets_at": session_resets_at,
        "week_resets_at": week_resets_at,
    }
    _usage_cache = result
    _usage_cache_time = now
    return result


def _log_event(kind: str, detail: str) -> None:
    _event_log.append({"t": time.time(), "kind": kind, "detail": detail})
    log.info("[%s] %s", kind, detail)


@app.get("/")
async def index():
    static = Path(__file__).parent / "static" / "index.html"
    if static.exists():
        return HTMLResponse(static.read_text(encoding="utf-8"))
    return HTMLResponse(HTML_PAGE)


@app.get("/api/cwd")
async def get_cwd():
    """Return the server's current working directory for modal default."""
    return {"cwd": str(Path.cwd())}


@app.get("/api/models")
async def get_models():
    """Return the list of available Claude models for the add-panel dropdown."""
    return {"models": [
        {"id": "claude-sonnet-4-6", "label": "Sonnet 4.6 (default)"},
        {"id": "claude-opus-4-6", "label": "Opus 4.6"},
        {"id": "claude-haiku-4-5", "label": "Haiku 4.5"},
        {"id": "sonnet", "label": "Sonnet (shorthand)"},
        {"id": "opus", "label": "Opus (shorthand)"},
        {"id": "haiku", "label": "Haiku (shorthand)"},
    ]}


@app.get("/health")
async def health_check():
    """Lightweight liveness probe for the client-side crash watchdog."""
    return {"ok": True, "uptime": round(time.time() - _server_start, 1)}


@app.get("/api/usage")
async def get_usage():
    """Return token usage stats aggregated from ~/.claude project conversations."""
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _get_usage_stats)


@app.get("/diagnostics")
async def diagnostics():
    """Full diagnostic snapshot: server state, active PTY sessions, event log."""
    with _state_lock:
        active_ptys_snap = dict(_active_ptys)
    return {
        "server": {
            "uptime": round(time.time() - _server_start, 1),
            "active_ptys": len(active_ptys_snap),
            "pid": os.getpid(),
        },
        "sessions": [
            {"panel_id": k, "dir": v["dir"], "age": round(time.time() - v["start"], 1)}
            for k, v in active_ptys_snap.items()
        ],
        "events": [
            {"t": round(e["t"], 3), "kind": e["kind"], "detail": e["detail"]}
            for e in list(_event_log)
        ],
    }


@app.get("/api/context")
async def get_context():
    """Return recent terminal output from all active panels for cross-session awareness."""
    with _state_lock:
        snap = dict(_active_ptys)
    panels_out = []
    for pid, info in snap.items():
        pty_proc = info.get("pty")
        if not pty_proc or not pty_proc.isalive():
            continue
        buf = list(_panel_buffers.get(pid, collections.deque()))
        recent = [l for l in buf if l.strip()][-20:]
        panels_out.append({
            "panel_id": pid,
            "name": info.get("name", "Unknown"),
            "dir": info.get("dir", ""),
            "age_seconds": round(time.time() - info.get("start", time.time()), 1),
            "recent_output": "\n".join(recent),
        })
    return {"panels": panels_out}


@app.post("/api/panels/{panel_id}/inject")
async def inject_text(panel_id: str, request: Request):
    """Write text directly into a panel's PTY stdin (types it as user input)."""
    body = await request.json()
    text = body.get("text", "")
    if not text:
        raise HTTPException(status_code=400, detail="text required")
    with _state_lock:
        info = _active_ptys.get(panel_id)
    if not info:
        raise HTTPException(status_code=404, detail="Panel not found")
    pty_proc = info.get("pty")
    if not pty_proc or not pty_proc.isalive():
        raise HTTPException(status_code=410, detail="PTY not alive")
    pty_proc.write(text)
    return {"ok": True}


@app.post("/restart")
async def restart_server():
    """Restart the entire application process."""
    async def _do_restart():
        await asyncio.sleep(0.5)
        argv = sys.argv[:]
        if "--no-browser" not in argv:
            argv.append("--no-browser")
        with _state_lock:
            ptys = [info.get("pty") for info in _active_ptys.values() if info.get("pty")]
        for pty in ptys:
            try:
                pty.terminate()
            except Exception:
                pass
        os.execv(sys.executable, [sys.executable] + argv)

    asyncio.ensure_future(_do_restart())
    return {"status": "restarting"}


@app.websocket("/ws/terminal/{panel_id}")
async def terminal_ws(websocket: WebSocket, panel_id: str):
    await websocket.accept()

    # Wait for init message
    try:
        raw = await websocket.receive_text()
        init = json.loads(raw)
        if init.get("type") != "init":
            await websocket.send_json({"type": "error", "text": "Expected init message"})
            await websocket.close()
            return
    except Exception:
        return

    project_dir = init.get("project_dir", ".")
    model = init.get("model", "claude-sonnet-4-6")
    cols = init.get("cols", 80)
    rows = init.get("rows", 24)
    flags_raw = init.get("flags", [])

    # Parse extra CLI flags
    if isinstance(flags_raw, list):
        extra_flags = [str(f) for f in flags_raw if f]
    elif isinstance(flags_raw, str) and flags_raw.strip():
        extra_flags = shlex.split(flags_raw)
    else:
        extra_flags = []

    # Validate directory
    p = Path(project_dir)
    if not p.exists() or not p.is_dir():
        await websocket.send_json({
            "type": "error",
            "text": f"Directory not found: {project_dir}",
        })
        await websocket.close()
        return

    resolved_dir = str(p.resolve())

    if not CLAUDE_CLI:
        await websocket.send_json({
            "type": "error",
            "text": "claude CLI not found. Is Claude Code installed?",
        })
        await websocket.close()
        return

    with _state_lock:
        if len(_active_ptys) >= MAX_PANELS:
            await websocket.send_json({"type": "error", "text": f"Panel limit ({MAX_PANELS}) reached."})
            await websocket.close()
            return

    env = os.environ.copy()
    env.pop("CLAUDECODE", None)

    cmd = [CLAUDE_CLI, "--model", model] + extra_flags

    try:
        pty = PtyProcess.spawn(
            cmd,
            cwd=resolved_dir,
            env=env,
            dimensions=(rows, cols),
        )
    except Exception as e:
        await websocket.send_json({
            "type": "error",
            "text": f"Failed to spawn claude: {e}",
        })
        await websocket.close()
        return

    with _state_lock:
        panel_name = init.get("name", "") or ("Claude \u2014 " + Path(resolved_dir).name)
        _panel_buffers[panel_id] = collections.deque(maxlen=500)
        _active_ptys[panel_id] = {
            "start": time.time(),
            "dir": resolved_dir,
            "pty": pty,
            "name": panel_name,
        }

    loop = asyncio.get_running_loop()
    closed = threading.Event()

    # Reader thread: PTY stdout -> WebSocket
    def reader():
        try:
            while not closed.is_set() and pty.isalive():
                try:
                    data = pty.read(4096)
                    if data:
                        asyncio.run_coroutine_threadsafe(
                            websocket.send_bytes(
                                data.encode("utf-8", errors="replace")
                                if isinstance(data, str) else data
                            ),
                            loop,
                        )
                        # Capture clean text into rolling buffer for /api/context
                        raw = data if isinstance(data, str) else data.decode("utf-8", errors="replace")
                        clean = _ANSI_RE.sub('', raw)
                        buf = _panel_buffers.get(panel_id)
                        if buf is not None:
                            for line in clean.splitlines():
                                if line.strip():
                                    buf.append(line)
                except EOFError:
                    break
                except Exception as exc:
                    log.warning("PTY read error on %s: %s", panel_id[:8], exc)
                    break
        finally:
            if not closed.is_set():
                # PTY died without the user asking for it — log for diagnostics
                _log_event("session_died", f"{panel_id[:8]} in {resolved_dir}")
                asyncio.run_coroutine_threadsafe(safe_close(websocket), loop)

    async def safe_close(ws):
        try:
            await ws.close()
        except Exception:
            pass

    read_thread = threading.Thread(target=reader, daemon=True)
    read_thread.start()

    # Main loop: WebSocket -> PTY stdin
    try:
        while True:
            msg = await websocket.receive()

            if msg["type"] == "websocket.disconnect":
                break

            if "text" in msg:
                text = msg["text"]
                try:
                    ctrl = json.loads(text)
                    if isinstance(ctrl, dict):
                        if ctrl.get("type") == "resize":
                            try:
                                pty.setwinsize(ctrl["rows"], ctrl["cols"])
                            except Exception:
                                pass
                            continue
                        if ctrl.get("type") == "set_name" and ctrl.get("name"):
                            with _state_lock:
                                if panel_id in _active_ptys:
                                    _active_ptys[panel_id]["name"] = ctrl["name"]
                            continue
                except (json.JSONDecodeError, KeyError):
                    pass
                pty.write(text)

            elif "bytes" in msg:
                pty.write(msg["bytes"].decode("utf-8", errors="replace"))

    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        closed.set()
        with _state_lock:
            _active_ptys.pop(panel_id, None)
            _panel_buffers.pop(panel_id, None)
        try:
            pty.terminate()
        except Exception:
            pass


# ── HTML/JS Frontend ──────────────────────────────────────────────────────────

HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Multi-Claude Terminal</title>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/@xterm/xterm@5.5.0/css/xterm.min.css" />
<script src="https://cdn.jsdelivr.net/npm/@xterm/xterm@5.5.0/lib/xterm.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/@xterm/addon-fit@0.10.0/lib/addon-fit.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/@xterm/addon-web-links@0.11.0/lib/addon-web-links.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/@xterm/addon-search@0.14.0/lib/addon-search.min.js"></script>
<style>
  :root {
    --bg: #1a1a2e;
    --surface: #16213e;
    --surface2: #0f3460;
    --accent: #e94560;
    --text: #eee;
    --text-dim: #888;
    --border: #333;
    --radius: 8px;
  }
  * { margin: 0; padding: 0; box-sizing: border-box; }
  body {
    font-family: 'Segoe UI', Consolas, monospace;
    background: var(--bg);
    color: var(--text);
    height: 100vh;
    display: flex;
    flex-direction: column;
    overflow: hidden;
  }

  #header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 6px 12px;
    background: var(--surface);
    border-bottom: 1px solid var(--border);
    flex-shrink: 0;
    flex-wrap: wrap;
    gap: 4px;
  }
  #header h1 { font-size: 15px; color: var(--accent); flex-shrink: 0; }
  #header .actions { display: flex; gap: 5px; align-items: center; flex-wrap: wrap; }
  .sep { border-left: 1px solid var(--border); height: 20px; align-self: center; }
  #header button, #header select {
    padding: 4px 10px;
    border: 1px solid var(--border);
    background: var(--surface2);
    color: var(--text);
    border-radius: var(--radius);
    cursor: pointer;
    font-size: 12px;
    white-space: nowrap;
  }
  #header button:hover { background: var(--accent); border-color: var(--accent); }
  #header label { color: var(--text-dim); font-size: 12px; }
  #broadcast-btn.active { background: var(--accent) !important; border-color: var(--accent); }

  #panels {
    display: grid;
    flex: 1;
    overflow: hidden;
    gap: 1px;
    background: var(--border);
  }
  #panels.has-maximized .panel:not(.maximized) { display: none; }

  .panel {
    display: flex;
    flex-direction: column;
    background: var(--bg);
    min-width: 0;
    min-height: 0;
    overflow: hidden;
  }
  .panel.maximized {
    position: fixed !important;
    top: 0; left: 0; right: 0; bottom: 0;
    z-index: 50;
  }
  .panel.active .panel-header { background: var(--accent); }
  .panel.dragging { opacity: 0.4; }
  .panel.drag-over { outline: 2px solid var(--accent); outline-offset: -2px; }

  .panel-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 4px 8px;
    background: var(--surface2);
    border-bottom: 1px solid var(--border);
    font-size: 12px;
    flex-shrink: 0;
    gap: 6px;
    transition: background 0.15s;
    cursor: grab;
    user-select: none;
  }
  .panel-header:active { cursor: grabbing; }
  .panel-header .title {
    font-weight: bold;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
    flex: 1;
  }
  .panel-header .status {
    font-size: 10px;
    padding: 1px 6px;
    border-radius: 8px;
    flex-shrink: 0;
  }
  .panel-header .status.connected { background: #2d6a3060; color: #53d769; }
  .panel-header .status.disconnected { background: #6a2d2d60; color: #e94560; }
  .panel-header .hdr-btn {
    background: transparent;
    border: none;
    color: rgba(255,255,255,0.5);
    cursor: pointer;
    font-size: 13px;
    padding: 0 2px;
    flex-shrink: 0;
    line-height: 1;
  }
  .panel-header .hdr-btn:hover { color: #fff; }

  .panel-body {
    flex: 1;
    position: relative;
    overflow: hidden;
  }
  .panel-body .xterm { height: 100%; }

  /* Search bar */
  .search-bar {
    position: absolute;
    top: 6px;
    right: 10px;
    z-index: 10;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    display: flex;
    gap: 4px;
    padding: 5px 8px;
    align-items: center;
    box-shadow: 0 4px 16px rgba(0,0,0,0.5);
  }
  .search-bar input {
    background: var(--surface2);
    border: 1px solid var(--border);
    border-radius: 4px;
    color: var(--text);
    padding: 3px 8px;
    font-size: 12px;
    outline: none;
    width: 180px;
  }
  .search-bar input:focus { border-color: var(--accent); }
  .search-bar button {
    background: var(--surface2);
    border: 1px solid var(--border);
    color: var(--text);
    border-radius: 4px;
    cursor: pointer;
    padding: 2px 7px;
    font-size: 11px;
  }
  .search-bar button:hover { background: var(--accent); border-color: var(--accent); }

  /* Modal */
  .modal-overlay {
    position: fixed;
    top: 0; left: 0; right: 0; bottom: 0;
    background: rgba(0,0,0,0.6);
    display: flex;
    align-items: center;
    justify-content: center;
    z-index: 100;
  }
  .modal {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 24px;
    min-width: 500px;
    max-width: 620px;
    width: 90vw;
  }
  .modal h2 { margin-bottom: 16px; font-size: 16px; color: var(--accent); }
  .modal label { display: block; font-size: 13px; margin-bottom: 6px; color: var(--text-dim); }
  .modal input, .modal select {
    width: 100%;
    padding: 10px 14px;
    background: var(--surface2);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    color: var(--text);
    font-size: 14px;
    font-family: inherit;
    outline: none;
    margin-bottom: 12px;
  }
  .modal input:focus { border-color: var(--accent); }
  .modal .hint { font-size: 12px; color: var(--text-dim); margin-top: -8px; margin-bottom: 12px; }
  .modal .btn-row { display: flex; gap: 8px; justify-content: flex-end; margin-top: 4px; }
  .modal button {
    padding: 8px 18px;
    border: 1px solid var(--border);
    background: var(--surface2);
    color: var(--text);
    border-radius: var(--radius);
    cursor: pointer;
    font-size: 13px;
  }
  .modal button.primary { background: var(--accent); border-color: var(--accent); }
  .modal button:hover { opacity: 0.85; }
  .ctx-pick-list { display: flex; flex-direction: column; gap: 6px; }
  .ctx-pick-row { display: flex; align-items: baseline; gap: 8px; padding: 7px 10px; border-radius: var(--radius); background: var(--surface2); cursor: pointer; }
  .ctx-pick-row:hover { border-color: var(--accent); outline: 1px solid var(--accent); }
  .ctx-pick-name { font-size: 13px; font-weight: 600; color: var(--text); white-space: nowrap; }
  .ctx-pick-hint { font-size: 11px; color: var(--text-dim); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

  #shortcuts {
    padding: 3px 12px;
    background: var(--surface);
    border-top: 1px solid var(--border);
    font-size: 11px;
    color: var(--text-dim);
    flex-shrink: 0;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  #shortcuts kbd {
    background: var(--surface2);
    padding: 1px 5px;
    border-radius: 3px;
    border: 1px solid var(--border);
  }

  #crash-banner {
    display: none;
    align-items: center;
    justify-content: space-between;
    padding: 7px 14px;
    background: #5c1a00;
    border-bottom: 2px solid #e94560;
    color: #ffb3a0;
    font-size: 13px;
    flex-shrink: 0;
    gap: 10px;
    z-index: 100;
    animation: banner-pulse 2s ease-in-out infinite;
  }
  #crash-banner.visible { display: flex; }
  #crash-banner .crash-msg { flex: 1; }
  #crash-banner .crash-actions { display: flex; gap: 8px; }
  #crash-banner button {
    padding: 3px 10px;
    border: 1px solid #e94560;
    background: transparent;
    color: #ffb3a0;
    border-radius: var(--radius);
    cursor: pointer;
    font-size: 12px;
  }
  #crash-banner button:hover { background: #e9456040; }
  @keyframes banner-pulse {
    0%, 100% { border-bottom-color: #e94560; }
    50% { border-bottom-color: #ff7055; }
  }

  .diag-section-hdr {
    font-size: 10px; letter-spacing: 0.08em; color: var(--text-dim);
    padding: 10px 0 4px; border-bottom: 1px solid var(--border);
    margin-bottom: 4px; text-transform: uppercase;
  }
  .diag-row {
    display: flex; align-items: center; gap: 8px;
    padding: 5px 0; font-size: 13px;
    border-bottom: 1px solid #ffffff08;
  }
  .diag-dot {
    width: 8px; height: 8px; border-radius: 50%; flex-shrink: 0;
  }
  .diag-dot.ok  { background: #53d769; }
  .diag-dot.warn { background: #f0a500; }
  .diag-dot.err { background: #e94560; }
  .diag-label { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .diag-meta  { color: var(--text-dim); font-size: 11px; flex-shrink: 0; }
  .diag-fix-btn {
    padding: 2px 8px; border: 1px solid var(--accent);
    background: transparent; color: var(--accent);
    border-radius: var(--radius); cursor: pointer; font-size: 11px; flex-shrink: 0;
  }
  .diag-fix-btn:hover { background: var(--accent); color: white; }

  #usage-bar {
    display: flex;
    align-items: center;
    padding: 3px 14px;
    background: var(--surface);
    border-bottom: 1px solid var(--border);
    font-size: 11px;
    color: var(--text-dim);
    flex-shrink: 0;
    gap: 8px;
  }
  .usage-lbl { font-weight: 600; color: var(--text-dim); white-space: nowrap; }
  .usage-track { flex: 1; height: 6px; background: rgba(255,255,255,0.08); border-radius: 3px; overflow: hidden; min-width: 60px; max-width: 200px; }
  .usage-fill { height: 100%; background: #7eb6ff; border-radius: 3px; transition: width 0.4s ease, background 0.4s ease; width: 0%; }
  .usage-count { font-size: 11px; color: var(--text); white-space: nowrap; font-variant-numeric: tabular-nums; }
  .usage-pct { font-size: 11px; font-weight: 600; color: var(--text); min-width: 32px; }
  .usage-vsep { border-left: 1px solid var(--border); height: 10px; align-self: center; }
  .usage-reset { font-size: 10px; color: var(--text-dim); white-space: nowrap; opacity: 0.75; }

  .diag-event-log {
    font-family: monospace; font-size: 11px; color: var(--text-dim);
    max-height: 110px; overflow-y: auto;
    background: #0005; border-radius: 4px; padding: 6px 8px; margin-top: 4px;
  }
  .diag-event-log div { padding: 1px 0; }
  .diag-summary {
    padding: 8px 10px; border-radius: 6px; font-size: 12px; margin-top: 10px;
    background: #5c1a0040; border: 1px solid #e9456040; color: #ffb3a0;
  }
</style>
</head>
<body>

<div id="crash-banner">
  <span class="crash-msg">&#x26A0; Server offline &mdash; <span id="crash-elapsed">waiting&hellip;</span></span>
  <span class="crash-actions">
    <button onclick="runDiagnostics()" title="Open diagnostics panel to check server health and fix issues">Diagnose &amp; Fix</button>
    <button onclick="location.reload()" title="Reload the page and reconnect to the server">Reload page</button>
  </span>
</div>

<div id="header">
  <h1>Multi-Claude Terminal</h1>
  <div class="actions">
    <label title="Choose how many panels are arranged in the grid">Layout:</label>
    <select id="layout-select" onchange="updateLayout()" title="Choose how many panels are arranged in the grid">
      <option value="1x1">1 panel</option>
      <option value="2x1">2 cols</option>
      <option value="1x2">2 rows</option>
      <option value="2x2" selected>2x2 grid</option>
      <option value="3x2">3x2 grid</option>
      <option value="3x3">3x3 grid</option>
    </select>
    <button onclick="promptAddPanel()" title="Add a new Claude terminal panel (Ctrl+Shift+A)">+ Add</button>
    <button onclick="duplicateActivePanel()" title="Duplicate active panel (same dir/model) (Ctrl+Shift+P)">Dup</button>
    <button onclick="removeActivePanel()" title="Remove the currently focused panel (Ctrl+Shift+D)">&#x2212; Remove</button>
    <button onclick="stopActivePanel()" title="Kill the Claude process in the active panel (Ctrl+Shift+S)">Stop</button>
    <button onclick="restartActivePanel()" title="Stop and restart Claude in the active panel (Ctrl+Shift+R)">Restart</button>
    <span class="sep"></span>
    <button id="broadcast-btn" onclick="toggleBroadcast()" title="Send keystrokes to ALL panels simultaneously">Broadcast</button>
    <button id="crosstab-btn" onclick="toggleCrossTab()" title="Relay keystrokes to panels in ALL browser tabs (Ctrl+Shift+T)">Cross-tab</button>
<button onclick="changeFontSize(-1)" title="Decrease font size (all panels)">A&#x2212;</button>
    <button onclick="changeFontSize(1)" title="Increase font size (all panels)">A+</button>
    <span class="sep"></span>
    <button onclick="promptSaveLayout()" title="Save the current panel arrangement as a named layout">Save Layout</button>
    <select id="saved-layouts" onchange="loadNamedLayout()" style="max-width:140px" title="Load a previously saved panel layout">
      <option value="">Load Layout...</option>
    </select>
    <button onclick="deleteNamedLayout()" title="Delete the currently selected saved layout">Del</button>
    <span class="sep"></span>
    <button onclick="resetLayout()" title="Remove all panels and reset to the default empty state">Reset All</button>
    <button onclick="restartApp()" title="Restart the Python server process (all sessions will restart)">Restart App</button>
  </div>
</div>

<div id="usage-bar" title="Claude API token usage estimated from ~/.claude/projects JSONL logs (cache reads weighted at 10%)">
  <span class="usage-lbl" title="Effective tokens used in the current 5-hour rolling session">Current session</span>
  <span class="usage-count" id="u-today-count">—</span>
  <div class="usage-track" title="Session usage as a fraction of the session limit"><div class="usage-fill" id="u-today-fill"></div></div>
  <span class="usage-pct" id="u-today-pct">—</span>
  <span class="usage-reset" id="u-today-reset"></span>
  <span class="usage-vsep"></span>
  <span class="usage-lbl" title="Effective tokens used in the rolling 7-day window">This week</span>
  <span class="usage-count" id="u-week-count">—</span>
  <div class="usage-track" title="Weekly usage as a fraction of the weekly limit"><div class="usage-fill" id="u-week-fill"></div></div>
  <span class="usage-pct" id="u-week-pct">—</span>
  <span class="usage-reset" id="u-week-reset"></span>
</div>

<div id="panels"></div>

<div id="shortcuts" title="Keyboard shortcuts — click any panel first to give it focus">
  <kbd title="Open the Add Panel dialog">Ctrl+Shift+A</kbd> add &nbsp;
  <kbd>Ctrl+Shift+P</kbd> dup &nbsp;
  <kbd>Ctrl+Shift+D</kbd> remove &nbsp;
  <kbd>Ctrl+Shift+S</kbd> stop &nbsp;
  <kbd>Ctrl+Shift+R</kbd> restart &nbsp;
  <kbd>Ctrl+Shift+&rarr;/&larr;</kbd> next/prev &nbsp;
  <kbd>Ctrl+F</kbd> search &nbsp;
  <kbd>Ctrl+Shift+T</kbd> cross-tab &nbsp;
  Dbl-click title to rename &bull; Drag header to reorder
</div>

<script>
// ── State ─────────────────────────────────────────────────────────────────────
let panels = [];
let activePanelId = null;
let dragSrcIdx = -1;
let broadcastMode = false;
let crossTabMode = false;
let currentFontSize = (function(){ try{ var s=parseInt(localStorage.getItem('mcFontSize'),10); return s>=8&&s<=24?s:13; }catch(e){return 13;} })();

// ── Utilities ─────────────────────────────────────────────────────────────────

function genId() {
  return Date.now().toString(36) + Math.random().toString(36).slice(2, 6);
}


function esc(text) {
  return String(text)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function updatePanelStatus(panel, text, cls) {
  const el = panel.element.querySelector('.status');
  if (el) { el.textContent = text; el.className = 'status ' + cls; }
}

// ── Cross-Tab Communication (BroadcastChannel) ────────────────────────────────
//
// All browser tabs pointing at the same localhost:8765 share the same origin,
// so BroadcastChannel works as a zero-server-change message bus between them.
//
// Protocol messages (all carry { from: TAB_ID }):
//   keystroke     – cross-tab broadcast: { data: string }

const TAB_ID = (function() {
  let id = sessionStorage.getItem('mcTabId');
  if (!id) { id = genId(); sessionStorage.setItem('mcTabId', id); }
  return id;
})();

const bc = (function() {
  try { return new BroadcastChannel('multi-claude'); } catch(e) { return null; }
})();

if (bc) {
  bc.onmessage = function(e) {
    const msg = e.data;
    if (!msg || msg.from === TAB_ID) return;

    switch (msg.type) {
      case 'keystroke':
        if (crossTabMode) {
          panels.forEach(function(p) {
            if (p.ws && p.ws.readyState === WebSocket.OPEN) p.ws.send(msg.data);
          });
        }
        break;
    }
  };
}

function toggleCrossTab() {
  crossTabMode = !crossTabMode;
  const btn = document.getElementById('crosstab-btn');
  btn.classList.toggle('active', crossTabMode);
  btn.textContent = crossTabMode ? '\u{1F310} Cross-tab ON' : 'Cross-tab';
}

// ── WebSocket (extracted helper — fixes duplicate-handler bug) ────────────────
//
// connectWebSocket(panel, retryCount)
//   - Creates a new WebSocket for the panel
//   - Registers onData/onResize handlers and disposes them on close
//   - Auto-reconnects with exponential backoff unless panel.manualClose is true
//   - Sets panel.ws and panel.closeWs (call to manually close without reconnect)

function connectWebSocket(panel, retryCount) {
  if (retryCount === undefined) retryCount = 0;
  const wsUrl = 'ws://' + location.host + '/ws/terminal/' + panel.id;
  const ws = new WebSocket(wsUrl);
  ws.binaryType = 'arraybuffer';
  let alreadyClosed = false;

  // Register input/resize handlers — disposed on WS close to prevent duplicates
  const dataDispose = panel.term.onData(function(data) {
    if (broadcastMode) {
      panels.forEach(function(p) {
        if (p.ws && p.ws.readyState === WebSocket.OPEN) p.ws.send(data);
      });
    } else if (ws.readyState === WebSocket.OPEN) {
      ws.send(data);
    }
    // Relay to panels in all other browser tabs when cross-tab mode is on
    if (crossTabMode && bc) {
      bc.postMessage({ type: 'keystroke', from: TAB_ID, data: data });
    }
  });

  const resizeDispose = panel.term.onResize(function(size) {
    if (ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: 'resize', cols: size.cols, rows: size.rows }));
    }
  });

  ws.onopen = function() {
    ws.send(JSON.stringify({
      type: 'init',
      project_dir: panel.projectDir,
      model: panel.model,
      name: panel.name,
      flags: panel.flags || [],
      cols: panel.term.cols,
      rows: panel.term.rows,
    }));
    updatePanelStatus(panel, 'live', 'connected');
  };

  ws.onmessage = function(event) {
    if (typeof event.data === 'string') {
      try {
        const msg = JSON.parse(event.data);
        if (msg.type === 'error') {
          panel.term.write('\r\n\x1b[31mError: ' + msg.text + '\x1b[0m\r\n');
        }
      } catch(e) { panel.term.write(event.data); }
    } else {
      panel.term.write(new Uint8Array(event.data));
    }
  };

  ws.onclose = function() {
    if (alreadyClosed) return;
    alreadyClosed = true;
    dataDispose.dispose();
    resizeDispose.dispose();
    if (panel.manualClose) {
      updatePanelStatus(panel, 'closed', 'disconnected');
      return;
    }
    // Auto-reconnect with exponential backoff (1s, 2s, 4s … capped at 30s)
    const delay = Math.min(30000, 1000 * Math.pow(2, retryCount));
    const secs = Math.round(delay / 1000);
    updatePanelStatus(panel, secs > 1 ? 'retry ' + secs + 's' : 'reconnecting\u2026', 'disconnected');
    panel._reconnectTimer = setTimeout(function() {
      panel._reconnectTimer = null;
      if (!panel.manualClose) connectWebSocket(panel, retryCount + 1);
    }, delay);
  };

  panel.ws = ws;

  // Caller can invoke panel.closeWs() to teardown cleanly (no auto-reconnect)
  panel.closeWs = function() {
    alreadyClosed = true;
    dataDispose.dispose();
    resizeDispose.dispose();
    if (panel._reconnectTimer) { clearTimeout(panel._reconnectTimer); panel._reconnectTimer = null; }
    ws.close();
  };
}

// ── Panel Management ──────────────────────────────────────────────────────────

function createPanel(panelId, projectDir, model, name, flags) {
  const container = document.getElementById('panels');
  const el = document.createElement('div');
  el.className = 'panel';
  el.setAttribute('data-id', panelId);

  const dirLeaf = projectDir.replace(/\\/g, '/').split('/').filter(Boolean).pop() || projectDir;
  const displayName = name || ('Claude \u2014 ' + dirLeaf);

  el.innerHTML =
    '<div class="panel-header" draggable="true" title="Project: ' + esc(projectDir) + ' — drag to reorder, click to focus">' +
      '<span class="title" ondblclick="renamePanel(\'' + panelId + '\', event)" title="Double-click to rename this panel">' + esc(displayName) + '</span>' +
      '<span class="status disconnected" title="WebSocket connection status to the terminal process">connecting</span>' +
      '<button class="hdr-btn" onclick="syncContext(\'' + panelId + '\'); event.stopPropagation();" title="Sync context from other sessions">\u21C4</button>' +
      '<button class="hdr-btn" onclick="toggleMaximize(\'' + panelId + '\'); event.stopPropagation();" title="Maximize / restore">&#x26F6;</button>' +
    '</div>' +
    '<div class="panel-body" id="term-' + panelId + '"></div>';

  // Click header to focus
  el.querySelector('.panel-header').addEventListener('click', function() {
    setActivePanel(panelId);
  });

  // Drag-to-reorder (dragstart bubbles from .panel-header to .panel)
  el.addEventListener('dragstart', function(e) {
    dragSrcIdx = panels.findIndex(function(p) { return p.id === panelId; });
    el.classList.add('dragging');
    e.dataTransfer.effectAllowed = 'move';
  });
  el.addEventListener('dragend', function() {
    el.classList.remove('dragging');
    document.querySelectorAll('.panel.drag-over').forEach(function(p) {
      p.classList.remove('drag-over');
    });
  });
  el.addEventListener('dragover', function(e) {
    e.preventDefault();
    e.dataTransfer.dropEffect = 'move';
    el.classList.add('drag-over');
  });
  el.addEventListener('dragleave', function(e) {
    // Only remove highlight when cursor leaves the panel entirely
    if (!el.contains(e.relatedTarget)) el.classList.remove('drag-over');
  });
  el.addEventListener('drop', function(e) {
    e.preventDefault();
    el.classList.remove('drag-over');
    const targetIdx = panels.findIndex(function(p) { return p.id === panelId; });
    if (dragSrcIdx < 0 || dragSrcIdx === targetIdx) return;
    const moved = panels.splice(dragSrcIdx, 1)[0];
    panels.splice(targetIdx, 0, moved);
    const c = document.getElementById('panels');
    panels.forEach(function(p) { c.appendChild(p.element); });
    saveLayout();
    setTimeout(function() { panels.forEach(function(p) { if (p.fitAddon) p.fitAddon.fit(); }); }, 50);
    dragSrcIdx = -1;
  });

  container.appendChild(el);

  // Terminal
  const term = new Terminal({
    cursorBlink: true,
    fontSize: currentFontSize,
    fontFamily: "'Cascadia Code', 'Consolas', 'Courier New', monospace",
    theme: {
      background: '#1a1a2e', foreground: '#eeeeee', cursor: '#e94560',
      selectionBackground: '#e9456040',
      black: '#1a1a2e', red: '#e94560', green: '#53d769',
      yellow: '#f5a623', blue: '#7eb6ff', magenta: '#c678dd',
      cyan: '#56b6c2', white: '#eeeeee', brightBlack: '#888888',
      brightRed: '#e94560', brightGreen: '#53d769', brightYellow: '#f5a623',
      brightBlue: '#7eb6ff', brightMagenta: '#c678dd', brightCyan: '#56b6c2',
      brightWhite: '#ffffff',
    },
    allowTransparency: true,
    scrollback: 5000,
  });

  const fitAddon = new FitAddon.FitAddon();
  term.loadAddon(fitAddon);
  term.loadAddon(new WebLinksAddon.WebLinksAddon());

  // Search addon (graceful degradation if CDN fails to load)
  let searchAddon = null;
  if (typeof SearchAddon !== 'undefined') {
    searchAddon = new SearchAddon.SearchAddon();
    term.loadAddon(searchAddon);
  }

  term.open(el.querySelector('.panel-body'));
  setTimeout(function() { fitAddon.fit(); }, 100);

  const panel = {
    id: panelId,
    element: el,
    term: term,
    fitAddon: fitAddon,
    searchAddon: searchAddon,
    ws: null,
    closeWs: null,
    projectDir: projectDir,
    model: model,
    flags: flags || [],
    name: displayName,
    manualClose: false,
  };

  panels.push(panel);
  connectWebSocket(panel, 0);
  setActivePanel(panelId);
  updateLayout();
  saveLayout();
}

function setActivePanel(panelId) {
  activePanelId = panelId;
  panels.forEach(function(p) {
    p.element.classList.toggle('active', p.id === activePanelId);
  });
  var ap = panels.find(function(p) { return p.id === activePanelId; });
  if (ap) ap.term.focus();
}

function removeActivePanel() {
  var panel = activePanelId ? panels.find(function(p) { return p.id === activePanelId; }) : null;
  if (!panel) return;
  if (!confirm('Close "' + panel.name + '"? The Claude session will be terminated.')) return;
  panel.manualClose = true;
  if (panel.closeWs) panel.closeWs();
  panel.term.dispose();
  panel.element.remove();
  var idx = panels.indexOf(panel);
  panels.splice(idx, 1);
  if (panels.length > 0) {
    var newIdx = Math.min(idx, panels.length - 1);
    setActivePanel(panels[newIdx].id);
  } else {
    activePanelId = null;
  }
  updateLayout();
  panels.length === 0 ? clearLayout() : saveLayout();
}

function stopActivePanel() {
  var panel = activePanelId ? panels.find(function(p) { return p.id === activePanelId; }) : null;
  if (!panel) return;
  panel.manualClose = true;
  if (panel.closeWs) panel.closeWs();
}

function restartActivePanel() {
  var panel = activePanelId ? panels.find(function(p) { return p.id === activePanelId; }) : null;
  if (!panel) return;
  panel.manualClose = false;
  if (panel.ws && panel.ws.readyState !== WebSocket.CLOSED) {
    if (panel.closeWs) panel.closeWs();
  } else if (panel._reconnectTimer) {
    clearTimeout(panel._reconnectTimer); panel._reconnectTimer = null;
  }
  panel.term.clear();
  updatePanelStatus(panel, 'restarting\u2026', 'disconnected');
  connectWebSocket(panel, 0);
}

function duplicateActivePanel() {
  var panel = activePanelId ? panels.find(function(p) { return p.id === activePanelId; }) : null;
  if (!panel) return;
  createPanel(genId(), panel.projectDir, panel.model, null, panel.flags.slice());
}

function renamePanel(panelId, event) {
  event.stopPropagation();
  const panel = panels.find(function(p) { return p.id === panelId; });
  if (!panel) return;
  const newName = prompt('Rename panel:', panel.name);
  if (newName !== null && newName.trim() !== '') {
    panel.name = newName.trim();
    panel.element.querySelector('.title').textContent = panel.name;
    saveLayout();
    if (panel.ws && panel.ws.readyState === WebSocket.OPEN) {
      panel.ws.send(JSON.stringify({ type: 'set_name', name: panel.name }));
    }
  }
}

function toggleMaximize(panelId) {
  const panel = panels.find(function(p) { return p.id === panelId; });
  if (!panel) return;
  const isMax = panel.element.classList.toggle('maximized');
  document.getElementById('panels').classList.toggle('has-maximized', isMax);
  setTimeout(function() {
    panels.forEach(function(p) { if (p.fitAddon) p.fitAddon.fit(); });
  }, 50);
}

function syncContext(panelId) {
  fetch('/api/context')
    .then(function(r) { return r.json(); })
    .then(function(data) {
      var activePanelIds = new Set(
        panels
          .filter(function(p) { return p.ws && p.ws.readyState === WebSocket.OPEN; })
          .map(function(p) { return p.id; })
      );
      var others = data.panels.filter(function(p) {
        return p.panel_id !== panelId && p.recent_output && activePanelIds.has(p.panel_id);
      });
      if (!others.length) {
        fetch('/api/panels/' + panelId + '/inject', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ text: '(No context available from other sessions yet.)\r' }),
        });
        return;
      }

      // Show picker modal
      var overlay = document.createElement('div');
      overlay.className = 'modal-overlay';
      var rows = others.map(function(p, i) {
        var snippet = p.recent_output.split('\n').filter(Boolean).slice(-2).join(' | ').substring(0, 120);
        return '<label class="ctx-pick-row">' +
          '<input type="checkbox" class="ctx-pick-cb" value="' + i + '" checked> ' +
          '<span class="ctx-pick-name">' + esc(p.name) + '</span>' +
          '<span class="ctx-pick-hint">' + esc(snippet) + '</span>' +
          '</label>';
      }).join('');
      overlay.innerHTML =
        '<div class="modal">' +
          '<h2>Sync Context From\u2026</h2>' +
          '<div class="ctx-pick-list">' + rows + '</div>' +
          '<div class="btn-row" style="margin-top:16px">' +
            '<button onclick="closeModal()">Cancel</button>' +
            '<button class="primary" id="ctx-pick-ok">Inject</button>' +
          '</div>' +
        '</div>';
      document.body.appendChild(overlay);
      overlay.addEventListener('click', function(e) { if (e.target === overlay) closeModal(); });
      overlay.addEventListener('keydown', function(e) { if (e.key === 'Escape') closeModal(); });

      document.getElementById('ctx-pick-ok').addEventListener('click', function() {
        var selected = [];
        overlay.querySelectorAll('.ctx-pick-cb:checked').forEach(function(cb) {
          selected.push(others[parseInt(cb.value)]);
        });
        closeModal();
        if (!selected.length) return;
        var parts = selected.map(function(p) {
          var snippet = p.recent_output.split('\n').filter(Boolean).slice(-3).join(' | ').substring(0, 200);
          return '\u2022 "' + p.name + '" [' + p.dir + ']: ' + snippet;
        });
        var msg = '(Context from other sessions \u2014 ' + parts.join(' | ') + ')\r';
        fetch('/api/panels/' + panelId + '/inject', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ text: msg }),
        });
      });
    })
    .catch(function(err) { console.warn('syncContext failed:', err); });
}

// ── Broadcast ─────────────────────────────────────────────────────────────────

function toggleBroadcast() {
  broadcastMode = !broadcastMode;
  const btn = document.getElementById('broadcast-btn');
  btn.classList.toggle('active', broadcastMode);
  btn.textContent = broadcastMode ? '\u26A1 Broadcast ON' : 'Broadcast';
}

// ── Font Size ─────────────────────────────────────────────────────────────────

function changeFontSize(delta) {
  currentFontSize = Math.max(8, Math.min(24, currentFontSize + delta));
  panels.forEach(function(p) {
    p.term.options.fontSize = currentFontSize;
    if (p.fitAddon) p.fitAddon.fit();
  });
  try{localStorage.setItem('mcFontSize', currentFontSize);}catch(e){}
}

// ── Search ────────────────────────────────────────────────────────────────────

function toggleSearchBar(panel) {
  if (!panel || !panel.searchAddon) return;
  const existing = panel.element.querySelector('.search-bar');
  if (existing) { existing.remove(); panel.term.focus(); return; }

  const bar = document.createElement('div');
  bar.className = 'search-bar';
  bar.innerHTML =
    '<input type="text" id="si-' + panel.id + '" placeholder="Search\u2026" title="Type to search terminal output" />' +
    '<button onclick="doSearch(\'' + panel.id + '\', false)" title="Previous (\u21e7Enter)">\u25b2</button>' +
    '<button onclick="doSearch(\'' + panel.id + '\', true)" title="Next (Enter)">\u25bc</button>' +
    '<button onclick="closeSearch(\'' + panel.id + '\')" title="Close (Esc)">\u00d7</button>';
  panel.element.querySelector('.panel-body').appendChild(bar);

  const input = bar.querySelector('input');
  input.focus();
  input.addEventListener('input', function() {
    if (input.value && panel.searchAddon)
      panel.searchAddon.findNext(input.value, { incremental: true });
  });
  input.addEventListener('keydown', function(e) {
    if (e.key === 'Enter') { e.preventDefault(); doSearch(panel.id, !e.shiftKey); }
    if (e.key === 'Escape') { closeSearch(panel.id); }
  });
}

function doSearch(panelId, forward) {
  const panel = panels.find(function(p) { return p.id === panelId; });
  if (!panel || !panel.searchAddon) return;
  const input = document.getElementById('si-' + panelId);
  if (!input || !input.value) return;
  if (forward) panel.searchAddon.findNext(input.value);
  else panel.searchAddon.findPrevious(input.value);
}

function closeSearch(panelId) {
  const panel = panels.find(function(p) { return p.id === panelId; });
  if (!panel) return;
  const bar = panel.element.querySelector('.search-bar');
  if (bar) bar.remove();
  panel.term.focus();
}

// ── Layout ────────────────────────────────────────────────────────────────────

function updateLayout() {
  const sel = document.getElementById('layout-select').value;
  const container = document.getElementById('panels');
  const parts = sel.split('x');
  const cols = parseInt(parts[0]);
  const rows = parseInt(parts[1]);
  container.style.gridTemplateColumns = 'repeat(' + cols + ', 1fr)';
  container.style.gridTemplateRows = 'repeat(' + rows + ', 1fr)';
  setTimeout(function() {
    panels.forEach(function(p) { if (p.fitAddon) p.fitAddon.fit(); });
  }, 50);
  saveLayout();
}

// ── Modal ─────────────────────────────────────────────────────────────────────

function promptAddPanel(defaults) {
  if (!defaults) defaults = {};
  // Fetch server CWD and model list in parallel
  Promise.all([
    fetch('/api/cwd').then(function(r) { return r.json(); }).catch(function() { return { cwd: '' }; }),
    fetch('/api/models').then(function(r) { return r.json(); }).catch(function() { return { models: [] }; }),
  ]).then(function(results) {
    const data = results[0];
    const modelsData = results[1];
    const defaultDir = defaults.projectDir || data.cwd || '';
    const defaultModel = defaults.model || 'claude-sonnet-4-6';
    const defaultFlags = (defaults.flags || []).join(' ');

    const modelsList = modelsData.models && modelsData.models.length > 0 ? modelsData.models : [
      {id: 'claude-sonnet-4-6', label: 'Sonnet 4.6 (default)'},
      {id: 'claude-opus-4-6', label: 'Opus 4.6'},
      {id: 'claude-haiku-4-5', label: 'Haiku 4.5'},
      {id: 'sonnet', label: 'Sonnet (shorthand)'},
      {id: 'opus', label: 'Opus (shorthand)'},
      {id: 'haiku', label: 'Haiku (shorthand)'},
    ];
    const modelOptions = modelsList.map(function(m) {
      return '<option value="' + esc(m.id) + '"' + (m.id === defaultModel ? ' selected' : '') + '>' + esc(m.label) + '</option>';
    }).join('');

    const overlay = document.createElement('div');
    overlay.className = 'modal-overlay';
    overlay.innerHTML =
      '<div class="modal">' +
        '<h2>New Claude Terminal</h2>' +
        '<label title="A short name shown in the panel header">Tab Name</label>' +
        '<input type="text" id="name-input" placeholder="e.g. Frontend, Backend, Tests" title="Optional label for this panel — defaults to the project directory name" />' +
        '<div class="hint">Optional \u2014 defaults to directory name</div>' +
        '<label title="The folder Claude will use as its working directory">Project Directory</label>' +
        '<input type="text" id="dir-input" value="' + esc(defaultDir) + '" placeholder="e.g. C:\\Users\\you\\myproject" title="Absolute path to the project folder for this Claude session" />' +
        '<div class="hint">Working directory for this Claude instance</div>' +
        '<label title="Which Claude model this session will use">Model</label>' +
        '<select id="model-input" title="Choose the Claude model for this session">' + modelOptions + '</select>' +
        '<label title="Additional CLI flags passed to the claude command">Extra Flags <span style="font-weight:normal;font-size:11px">(optional)</span></label>' +
        '<input type="text" id="flags-input" value="' + esc(defaultFlags) + '" placeholder="e.g. --dangerously-skip-permissions --verbose" title="Space-separated flags passed directly to the claude CLI" />' +
        '<div class="hint">Space-separated flags passed directly to <code style="font-size:11px">claude</code></div>' +
        '<div class="btn-row">' +
          '<button onclick="closeModal()" title="Dismiss without creating a panel">Cancel</button>' +
          '<button class="primary" onclick="submitAddPanel()" title="Create and start the new Claude terminal panel">Create</button>' +
        '</div>' +
      '</div>';
    document.body.appendChild(overlay);

    const dirInput = document.getElementById('dir-input');
    const nameInput = document.getElementById('name-input');
    // Focus the name field if dir is pre-filled, otherwise focus dir
    setTimeout(function() { (defaultDir ? nameInput : dirInput).focus(); }, 50);

    overlay.addEventListener('keydown', function(e) {
      if (e.key === 'Escape') closeModal();
    });
    nameInput.addEventListener('keydown', function(e) {
      if (e.key === 'Enter') { e.preventDefault(); submitAddPanel(); }
    });
    dirInput.addEventListener('keydown', function(e) {
      if (e.key === 'Enter') { e.preventDefault(); submitAddPanel(); }
    });
    overlay.addEventListener('click', function(e) {
      if (e.target === overlay) closeModal();
    });
  });
}

function submitAddPanel() {
  const name = (document.getElementById('name-input').value || '').trim();
  const path = (document.getElementById('dir-input').value || '').trim();
  const model = document.getElementById('model-input').value;
  const flagsStr = (document.getElementById('flags-input').value || '').trim();
  const flags = flagsStr ? flagsStr.split(/\s+/).filter(Boolean) : [];
  if (!path) { document.getElementById('dir-input').focus(); return; }
  closeModal();
  createPanel(genId(), path, model, name || null, flags);
}

function closeModal() {
  const overlay = document.querySelector('.modal-overlay');
  if (overlay) document.body.removeChild(overlay);
}

// ── Keyboard Shortcuts ────────────────────────────────────────────────────────

document.addEventListener('keydown', function(e) {
  if (e.ctrlKey && e.shiftKey) {
    switch(e.key) {
      case 'A': e.preventDefault(); promptAddPanel(); break;
      case 'P': e.preventDefault(); duplicateActivePanel(); break;
      case 'D': e.preventDefault(); removeActivePanel(); break;
      case 'S': e.preventDefault(); stopActivePanel(); break;
      case 'R': e.preventDefault(); restartActivePanel(); break;
      case 'T': e.preventDefault(); toggleCrossTab(); break;
      case 'ArrowRight':
        e.preventDefault();
        if (panels.length > 1) {
          var ci = panels.findIndex(function(p) { return p.id === activePanelId; });
          setActivePanel(panels[(ci + 1) % panels.length].id);
        }
        break;
      case 'ArrowLeft':
        e.preventDefault();
        if (panels.length > 1) {
          var ci = panels.findIndex(function(p) { return p.id === activePanelId; });
          setActivePanel(panels[(ci - 1 + panels.length) % panels.length].id);
        }
        break;
    }
  }
  // Ctrl+F opens search in active panel (not Ctrl+Shift+F — that's for browser search)
  if (e.ctrlKey && !e.shiftKey && e.key === 'f') {
    var ap = activePanelId ? panels.find(function(p) { return p.id === activePanelId; }) : null;
    if (ap) {
      e.preventDefault();
      toggleSearchBar(ap);
    }
  }
});

// ── Resize handling ───────────────────────────────────────────────────────────

let resizeTimer;
window.addEventListener('resize', function() {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(function() {
    panels.forEach(function(p) { if (p.fitAddon) p.fitAddon.fit(); });
  }, 100);
});

// ── Layout Persistence ────────────────────────────────────────────────────────

const STORAGE_KEY = 'multiClaudeLayout';
const SAVED_LAYOUTS_KEY = 'multiClaudeSavedLayouts';

function getCurrentLayoutData() {
  var activeIdx = panels.findIndex(function(p) { return p.id === activePanelId; });
  return {
    layout: document.getElementById('layout-select').value,
    panels: panels.map(function(p) {
      return { projectDir: p.projectDir, model: p.model, name: p.name, flags: p.flags || [] };
    }),
    activeIdx: activeIdx,
  };
}

function saveLayout() {
  if (panels.length === 0) return;
  try { localStorage.setItem(STORAGE_KEY, JSON.stringify(getCurrentLayoutData())); } catch(e) {}
}

function loadLayout() {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    return raw ? JSON.parse(raw) : null;
  } catch(e) { return null; }
}

function clearLayout() {
  try { localStorage.removeItem(STORAGE_KEY); } catch(e) {}
}

function resetLayout() {
  if (!confirm('Reset all panels? All running Claude sessions will be closed.')) return;
  while (panels.length > 0) {
    const p = panels.pop();
    p.manualClose = true;
    if (p.closeWs) p.closeWs();
    p.term.dispose();
    p.element.remove();
  }
  activePanelId = null;
  clearLayout();
  document.getElementById('panels').classList.remove('has-maximized');
  document.getElementById('layout-select').value = '2x2';
  updateLayout();
  promptAddPanel();
}

// ── Named Layout Presets ──────────────────────────────────────────────────────

function getSavedLayouts() {
  try {
    const raw = localStorage.getItem(SAVED_LAYOUTS_KEY);
    return raw ? JSON.parse(raw) : {};
  } catch(e) { return {}; }
}

function setSavedLayouts(obj) {
  try { localStorage.setItem(SAVED_LAYOUTS_KEY, JSON.stringify(obj)); } catch(e) {}
}

function refreshLayoutDropdown() {
  const sel = document.getElementById('saved-layouts');
  const layouts = getSavedLayouts();
  const names = Object.keys(layouts).sort();
  sel.innerHTML = '<option value="">Load Layout...</option>';
  names.forEach(function(name) {
    const opt = document.createElement('option');
    opt.value = name;
    opt.textContent = name;
    sel.appendChild(opt);
  });
}

function promptSaveLayout() {
  if (panels.length === 0) { alert('No panels to save.'); return; }
  const overlay = document.createElement('div');
  overlay.className = 'modal-overlay';
  overlay.innerHTML =
    '<div class="modal">' +
      '<h2>Save Layout</h2>' +
      '<label title="A name used to identify and restore this layout later">Layout Name</label>' +
      '<input type="text" id="layout-name-input" placeholder="My workspace" title="Enter a name for this saved layout" />' +
      '<div class="hint">Give this panel configuration a name to restore it later</div>' +
      '<div class="btn-row">' +
        '<button onclick="closeModal()" title="Dismiss without saving">Cancel</button>' +
        '<button class="primary" onclick="submitSaveLayout()" title="Save the current panel arrangement under this name">Save</button>' +
      '</div>' +
    '</div>';
  document.body.appendChild(overlay);
  const input = document.getElementById('layout-name-input');
  setTimeout(function() { input.focus(); }, 50);
  input.addEventListener('keydown', function(e) {
    if (e.key === 'Enter') { e.preventDefault(); submitSaveLayout(); }
    if (e.key === 'Escape') closeModal();
  });
  overlay.addEventListener('click', function(e) { if (e.target === overlay) closeModal(); });
}

function submitSaveLayout() {
  const name = (document.getElementById('layout-name-input').value || '').trim();
  if (!name) return;
  const layouts = getSavedLayouts();
  layouts[name] = getCurrentLayoutData();
  setSavedLayouts(layouts);
  refreshLayoutDropdown();
  closeModal();
}

function loadNamedLayout() {
  const sel = document.getElementById('saved-layouts');
  const name = sel.value;
  if (!name) return;
  const layouts = getSavedLayouts();
  const data = layouts[name];
  if (!data || !data.panels || data.panels.length === 0) return;

  while (panels.length > 0) {
    const p = panels.pop();
    p.manualClose = true;
    if (p.closeWs) p.closeWs();
    p.term.dispose();
    p.element.remove();
  }
  activePanelId = null;
  document.getElementById('panels').classList.remove('has-maximized');

  document.getElementById('layout-select').value = data.layout || '2x2';
  updateLayout();
  data.panels.forEach(function(cfg) {
    createPanel(genId(), cfg.projectDir, cfg.model, cfg.name || null, cfg.flags || []);
  });
  if (typeof data.activeIdx === 'number' && data.activeIdx >= 0 && data.activeIdx < panels.length) {
    setActivePanel(panels[data.activeIdx].id);
  }
  sel.value = '';
}

function deleteNamedLayout() {
  const sel = document.getElementById('saved-layouts');
  const name = sel.value;
  if (!name) { alert('Select a saved layout to delete.'); return; }
  const layouts = getSavedLayouts();
  delete layouts[name];
  setSavedLayouts(layouts);
  refreshLayoutDropdown();
}

// ── Restart App ───────────────────────────────────────────────────────────────

function restartApp() {
  if (!confirm('Restart the server? All running sessions will be terminated.')) return;
  fetch('/restart', { method: 'POST' }).then(function() {
    document.body.innerHTML =
      '<div style="display:flex;align-items:center;justify-content:center;height:100vh;' +
      'color:#e94560;font-size:18px;">Restarting server\u2026 please wait.</div>';
    let attempts = 0;
    const poll = setInterval(function() {
      attempts++;
      fetch('/').then(function(r) {
        if (r.ok) { clearInterval(poll); location.reload(); }
      }).catch(function() {});
      if (attempts > 30) { clearInterval(poll); location.reload(); }
    }, 1000);
  }).catch(function() { alert('Failed to contact server.'); });
}

// ── Usage Bar ─────────────────────────────────────────────────────────────────

var USAGE_MAX_SESSION = 36000000;  // 5-hour session effective token budget (cache reads weighted at 10%)
var USAGE_MAX_WEEK  = 56000000;  // weekly effective token budget
var _sessionResetsAt = 0;
var _weekResetsAt = 0;

function _fmtTok(n) {
  if (n >= 1e6) return (n / 1e6).toFixed(1) + 'M';
  if (n >= 1e3) return (n / 1e3).toFixed(1) + 'K';
  return String(n || 0);
}

function _barColor(pct) {
  if (pct >= 80) return '#ff5b5b';
  if (pct >= 50) return '#f5a623';
  return '#7eb6ff';
}

function _fmtCountdown(epochSec) {
  var ms = epochSec * 1000 - Date.now();
  if (ms <= 0) return 'resets soon';
  var d = Math.floor(ms / 86400000);
  var h = Math.floor((ms % 86400000) / 3600000);
  var m = Math.floor((ms % 3600000) / 60000);
  if (d > 0) return 'resets in ' + d + 'd ' + h + 'h';
  if (h > 0) return 'resets in ' + h + 'h ' + m + 'm';
  return 'resets in ' + m + 'm';
}

function fetchUsage() {
  fetch('/api/usage', { cache: 'no-store' })
    .then(function(r) { return r.ok ? r.json() : null; })
    .then(function(data) {
      if (!data) return;
      var s = data.session, w = data.weekly;
      _sessionResetsAt = data.session_resets_at || 0;
      _weekResetsAt = data.week_resets_at || 0;
      var sEff = s.effective_tokens || 0;
      var wEff = w.effective_tokens || 0;
      var sPct = Math.min(100, (sEff / USAGE_MAX_SESSION) * 100);
      var wPct = Math.min(100, (wEff / USAGE_MAX_WEEK)  * 100);

      var todayFill  = document.getElementById('u-today-fill');
      var weekFill   = document.getElementById('u-week-fill');
      var todayPct   = document.getElementById('u-today-pct');
      var weekPct    = document.getElementById('u-week-pct');
      var todayCount = document.getElementById('u-today-count');
      var weekCount  = document.getElementById('u-week-count');
      var todayReset = document.getElementById('u-today-reset');
      var weekReset  = document.getElementById('u-week-reset');

      var todayTip = _fmtTok(sEff) + ' effective of ' + _fmtTok(USAGE_MAX_SESSION) + ' limit\n'
        + 'Input: ' + _fmtTok(s.input_tokens) + '  Output: ' + _fmtTok(s.output_tokens) + '\n'
        + 'Cache write: ' + _fmtTok(s.cache_creation_tokens) + '  Cache read: ' + _fmtTok(s.cache_read_tokens);
      var weekTip = _fmtTok(wEff) + ' effective of ' + _fmtTok(USAGE_MAX_WEEK) + ' limit\n'
        + 'Input: ' + _fmtTok(w.input_tokens) + '  Output: ' + _fmtTok(w.output_tokens) + '\n'
        + 'Cache write: ' + _fmtTok(w.cache_creation_tokens) + '  Cache read: ' + _fmtTok(w.cache_read_tokens);

      if (todayFill) {
        todayFill.style.width = sPct.toFixed(1) + '%';
        todayFill.style.background = _barColor(sPct);
      }
      if (todayCount) { todayCount.textContent = _fmtTok(sEff); todayCount.title = todayTip; }
      if (todayPct) { todayPct.textContent = sPct.toFixed(0) + '%'; todayPct.title = todayTip; }
      if (todayReset) todayReset.textContent = _fmtCountdown(_sessionResetsAt);

      if (weekFill) {
        weekFill.style.width = wPct.toFixed(1) + '%';
        weekFill.style.background = _barColor(wPct);
      }
      if (weekCount) { weekCount.textContent = _fmtTok(wEff); weekCount.title = weekTip; }
      if (weekPct) { weekPct.textContent = wPct.toFixed(0) + '%'; weekPct.title = weekTip; }
      if (weekReset) weekReset.textContent = _fmtCountdown(_weekResetsAt);
    })
    .catch(function() {});
}

// ── Boot ──────────────────────────────────────────────────────────────────────

refreshLayoutDropdown();
const saved = loadLayout();
if (saved && saved.panels && saved.panels.length > 0) {
  document.getElementById('layout-select').value = saved.layout || '2x2';
  updateLayout();
  saved.panels.forEach(function(cfg) {
    createPanel(genId(), cfg.projectDir, cfg.model, cfg.name || null, cfg.flags || []);
  });
  if (typeof saved.activeIdx === 'number' && saved.activeIdx >= 0 && saved.activeIdx < panels.length) {
    setActivePanel(panels[saved.activeIdx].id);
  }
} else {
  updateLayout();
  promptAddPanel();
}

fetchUsage();
setInterval(fetchUsage, 15000);

// Keep reset countdowns accurate without waiting for the next API fetch
setInterval(function() {
  var todayReset = document.getElementById('u-today-reset');
  var weekReset  = document.getElementById('u-week-reset');
  if (todayReset && _sessionResetsAt) todayReset.textContent = _fmtCountdown(_sessionResetsAt);
  if (weekReset && _weekResetsAt) weekReset.textContent = _fmtCountdown(_weekResetsAt);
}, 30000);

// ── Server crash watchdog ─────────────────────────────────────────────────────
//
// Polls /health every 5 s. Two consecutive failures → show crash banner.
// When the server responds again → hide banner and immediately reconnect all
// panels (bypasses exponential-backoff timers).

(function() {
  var POLL_INTERVAL = 5000;
  var FAIL_THRESHOLD = 2;
  var _misses = 0;
  var _crashed = false;
  var _crashTime = 0;
  var _elapsedTimer = null;

  function _fmtElapsed(ms) {
    var s = Math.floor(ms / 1000);
    if (s < 60) return s + 's ago';
    return Math.floor(s / 60) + 'm ' + (s % 60) + 's ago';
  }

  function _showCrashBanner() {
    _crashTime = Date.now();
    var el = document.getElementById('crash-banner');
    if (el) el.classList.add('visible');
    _crashed = true;
    if (_elapsedTimer) clearInterval(_elapsedTimer);
    _elapsedTimer = setInterval(function() {
      var span = document.getElementById('crash-elapsed');
      if (span) span.textContent = _fmtElapsed(Date.now() - _crashTime);
    }, 1000);
  }

  function _hideCrashBanner() {
    var el = document.getElementById('crash-banner');
    if (el) el.classList.remove('visible');
    _crashed = false;
    if (_elapsedTimer) { clearInterval(_elapsedTimer); _elapsedTimer = null; }
    var span = document.getElementById('crash-elapsed');
    if (span) span.textContent = 'waiting\u2026';
  }

  function _reconnectAll() {
    panels.forEach(function(p) {
      if (p.manualClose) return;
      if (p.closeWs) p.closeWs();
      p.manualClose = false;
      connectWebSocket(p, 0);
    });
  }

  function _poll() {
    fetch('/health', { cache: 'no-store' })
      .then(function(r) { return r.ok ? r.json() : Promise.reject(new Error('non-ok')); })
      .then(function() {
        if (_misses >= FAIL_THRESHOLD) {
          _hideCrashBanner();
          _reconnectAll();
        }
        _misses = 0;
      })
      .catch(function() {
        _misses++;
        if (_misses >= FAIL_THRESHOLD && !_crashed) _showCrashBanner();
      });
  }

  setInterval(_poll, POLL_INTERVAL);
})();

// ── Diagnostic protocol ───────────────────────────────────────────────────────
//
// runDiagnostics() opens a modal that:
//   1. Fetches /diagnostics from the server
//   2. Cross-references server PTY sessions with client panel states
//   3. Labels each panel: healthy / disconnected / stopped / pty-dead
//   4. Shows the server event log (unexpected session deaths, spawn errors)
//   5. Provides per-panel [Restart] buttons and a [Fix All Issues] button

function runDiagnostics() {
  var existing = document.getElementById('diag-overlay');
  if (existing) { existing.remove(); return; }

  var overlay = document.createElement('div');
  overlay.className = 'modal-overlay';
  overlay.id = 'diag-overlay';
  overlay.innerHTML =
    '<div class="modal" style="max-width:510px;width:92%;">' +
      '<h2>Diagnostics</h2>' +
      '<div id="diag-content" style="color:var(--text-dim);padding:20px 0;text-align:center;">' +
        'Running diagnostics\u2026' +
      '</div>' +
      '<div class="btn-row">' +
        '<button onclick="document.getElementById(\'diag-overlay\').remove()" title="Close the diagnostics panel">Close</button>' +
        '<button id="diag-refresh-btn" onclick="_diagRefresh()" style="margin-right:auto;" title="Re-fetch diagnostics from the server">Refresh</button>' +
        '<button class="primary" id="diag-fix-all-btn" style="display:none" onclick="_diagFixAll()" title="Restart all panels with dead or disconnected PTY processes">Fix All Issues</button>' +
      '</div>' +
    '</div>';
  document.body.appendChild(overlay);
  overlay.addEventListener('click', function(e) { if (e.target === overlay) overlay.remove(); });
  overlay.addEventListener('keydown', function(e) { if (e.key === 'Escape') overlay.remove(); });

  _diagRefresh();
}

function _diagRefresh() {
  var content = document.getElementById('diag-content');
  if (!content) return;
  content.innerHTML = '<div style="color:var(--text-dim);padding:16px 0;text-align:center;">Fetching\u2026</div>';
  var fixBtn = document.getElementById('diag-fix-all-btn');
  if (fixBtn) fixBtn.style.display = 'none';

  fetch('/diagnostics', { cache: 'no-store' })
    .then(function(r) { return r.ok ? r.json() : Promise.reject(new Error('offline')); })
    .then(_diagRender)
    .catch(_diagRenderOffline);
}

function _diagFmtUptime(s) {
  if (s < 60) return Math.round(s) + 's';
  if (s < 3600) return Math.floor(s / 60) + 'm ' + Math.round(s % 60) + 's';
  return Math.floor(s / 3600) + 'h ' + Math.floor((s % 3600) / 60) + 'm';
}

function _diagRender(data) {
  var content = document.getElementById('diag-content');
  if (!content) return;

  var serverSessionMap = {};
  (data.sessions || []).forEach(function(s) { serverSessionMap[s.panel_id] = s; });

  var deadPanels = panels.filter(function(p) {
    return !p.manualClose && (!p.ws || p.ws.readyState !== WebSocket.OPEN);
  });

  var html = '';

  // ── Server ──
  html += '<div class="diag-section-hdr">Server</div>';
  html += '<div class="diag-row">' +
    '<span class="diag-dot ok"></span>' +
    '<span class="diag-label">Online &mdash; uptime ' + esc(_diagFmtUptime(data.server.uptime)) + '</span>' +
    '<span class="diag-meta">PID ' + data.server.pid + ' &nbsp; ' +
      data.server.active_ptys + ' active PTY' + (data.server.active_ptys === 1 ? '' : 's') +
    '</span>' +
  '</div>';

  // ── Panels ──
  var panelSummary = deadPanels.length
    ? deadPanels.length + ' need' + (deadPanels.length === 1 ? 's' : '') + ' attention'
    : 'all healthy';
  html += '<div class="diag-section-hdr">Panels (' + panels.length + ' total &mdash; ' + panelSummary + ')</div>';

  if (panels.length === 0) {
    html += '<div class="diag-row"><span class="diag-meta">No panels open.</span></div>';
  }

  panels.forEach(function(p) {
    var wsOpen = p.ws && p.ws.readyState === WebSocket.OPEN;
    var hasPty = !!serverSessionMap[p.id];
    var dotCls, statusText, showFix;

    if (p.manualClose) {
      dotCls = 'warn'; statusText = 'stopped'; showFix = false;
    } else if (wsOpen && hasPty) {
      dotCls = 'ok';  statusText = 'connected'; showFix = false;
    } else if (wsOpen && !hasPty) {
      dotCls = 'warn'; statusText = 'ws open, pty dead'; showFix = true;
    } else {
      dotCls = 'err';  statusText = 'disconnected'; showFix = true;
    }

    var ptyInfo = hasPty ? (' &nbsp; <span style="color:var(--text-dim);font-size:10px;">PTY ' +
      esc(_diagFmtUptime(serverSessionMap[p.id].age)) + ' old</span>') : '';

    html += '<div class="diag-row">' +
      '<span class="diag-dot ' + dotCls + '" title="Status: ' + statusText + '"></span>' +
      '<span class="diag-label" title="Project directory: ' + esc(p.projectDir) + '">' + esc(p.name) + ptyInfo + '</span>' +
      '<span class="diag-meta" title="Current connection state">' + statusText + '</span>';
    if (showFix) {
      html += '<button class="diag-fix-btn" onclick="_diagRestartPanel(\'' + p.id + '\')" title="Restart the Claude process for this panel">Restart</button>';
    }
    html += '</div>';
  });

  // ── Event log ──
  var events = data.events || [];
  html += '<div class="diag-section-hdr">Event Log (' + events.length + ' recorded)</div>';
  if (events.length === 0) {
    html += '<div class="diag-row"><span class="diag-meta">No events recorded since server start.</span></div>';
  } else {
    html += '<div class="diag-event-log">';
    events.slice().reverse().forEach(function(ev) {
      var d = new Date(ev.t * 1000);
      var ts = d.toLocaleTimeString();
      html += '<div><span style="color:#888">' + esc(ts) + '</span>' +
        ' &nbsp;<b style="color:var(--accent)">' + esc(ev.kind) + '</b>' +
        ' &nbsp;' + esc(ev.detail) + '</div>';
    });
    html += '</div>';
  }

  // ── Diagnosis summary ──
  if (deadPanels.length > 0) {
    var noun = deadPanels.length === 1 ? 'panel is' : 'panels are';
    html += '<div class="diag-summary">' +
      '<b>Diagnosis:</b> ' + deadPanels.length + ' ' + noun + ' disconnected. ' +
      'Click <b>Fix All Issues</b> to restart them, or use the per-panel ' +
      '<b>Restart</b> buttons above.' +
    '</div>';
    var fixBtn = document.getElementById('diag-fix-all-btn');
    if (fixBtn) fixBtn.style.display = '';
  }

  content.innerHTML = html;
}

function _diagRenderOffline() {
  var content = document.getElementById('diag-content');
  if (!content) return;

  var html = '';
  html += '<div class="diag-section-hdr">Server</div>';
  html += '<div class="diag-row">' +
    '<span class="diag-dot err"></span>' +
    '<span class="diag-label">Offline &mdash; not responding</span>' +
  '</div>';

  html += '<div class="diag-section-hdr">Panels (' + panels.length + ' total)</div>';
  panels.forEach(function(p) {
    var wsOpen = p.ws && p.ws.readyState === WebSocket.OPEN;
    html += '<div class="diag-row">' +
      '<span class="diag-dot ' + (wsOpen ? 'warn' : 'err') + '"></span>' +
      '<span class="diag-label">' + esc(p.name) + '</span>' +
      '<span class="diag-meta">' + (wsOpen ? 'ws open' : 'disconnected') + '</span>' +
    '</div>';
  });

  html += '<div class="diag-summary">' +
    '<b>Diagnosis:</b> The server process is not responding. ' +
    'Restart <code>multi_claude.py</code>, then the page will auto-reconnect ' +
    '(or click <b>Reload page</b> in the banner above).' +
  '</div>';

  content.innerHTML = html;
}

function _diagRestartPanel(panelId) {
  var panel = panels.find(function(p) { return p.id === panelId; });
  if (!panel) return;
  panel.manualClose = false;
  if (panel.closeWs) panel.closeWs();
  panel.term.clear();
  updatePanelStatus(panel, 'restarting\u2026', 'disconnected');
  connectWebSocket(panel, 0);
  setTimeout(_diagRefresh, 1800);
}

function _diagFixAll() {
  var fixed = 0;
  panels.forEach(function(p) {
    if (!p.manualClose && (!p.ws || p.ws.readyState !== WebSocket.OPEN)) {
      p.manualClose = false;
      if (p.closeWs) p.closeWs();
      p.term.clear();
      updatePanelStatus(p, 'restarting\u2026', 'disconnected');
      connectWebSocket(p, 0);
      fixed++;
    }
  });
  var overlay = document.getElementById('diag-overlay');
  if (overlay) overlay.remove();
}
</script>
</body>
</html>"""


if __name__ == "__main__":
    import webbrowser

    if not CLAUDE_CLI:
        print("ERROR: claude CLI not found. Is Claude Code installed?")
        sys.exit(1)

    print("Starting Multi-Claude Terminal at http://localhost:8765")
    print("Each panel is a full interactive Claude terminal.")
    print()
    if "--no-browser" not in sys.argv:
        webbrowser.open("http://localhost:8765")
    uvicorn.run(app, host="127.0.0.1", port=8765, log_level="warning")
