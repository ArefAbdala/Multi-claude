"""Multi-Claude Chat — web-based terminal multiplexer for Claude Code.

Each panel is a real interactive terminal running `claude`.
Uses xterm.js in the browser and PTY on the backend.
Run this file and open http://localhost:8765 in your browser.

The token bar under the header shows tokens for the active panel's last message
and session, and today's total for all Claude Code use on this PC. Counts come
from Claude Code's own session logs; see token_usage.py for how they're counted.
"""

from __future__ import annotations

import asyncio
import collections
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

import contextlib

import uvicorn
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from winpty import PtyProcess

import token_usage
import automation_engine
from origin_guard import OriginGuard

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
log = logging.getLogger("multi_claude")


@contextlib.asynccontextmanager
async def _lifespan(_app):
    tasks = [asyncio.create_task(automation_engine.scheduler_loop()),
             asyncio.create_task(_queue_pump())]
    try:
        yield
    finally:
        for t in tasks:
            t.cancel()


app = FastAPI(lifespan=_lifespan)
# Only this app's own localhost page may use the API or open a terminal (see origin_guard.py).
app.add_middleware(OriginGuard)
app.include_router(automation_engine.router)

CLAUDE_CLI = shutil.which("claude")
_server_start = time.time()

# Tracks currently-alive PTY sessions: panel_id → {start, dir}
_active_ptys: dict = {}
# Rolling output buffers for cross-session context: panel_id → deque of text lines
_panel_buffers: dict[str, collections.deque] = {}
# Token counts for the token bar, read from Claude Code's own session logs
_token_tracker = token_usage.TokenTracker()
# Circular log of notable events (session deaths, spawn errors)
_event_log: collections.deque = collections.deque(maxlen=100)
# Thread safety for shared state
_state_lock = threading.Lock()
MAX_PANELS = 16
# ANSI escape sequence stripper — used to store clean text in panel buffers
_ANSI_RE = re.compile(r'\x1b(?:\[[0-9;]*[A-Za-z]|\][^\x07]*[\x07\x1b\\]|[^@-_][@-_])')

def _log_event(kind: str, detail: str) -> None:
    _event_log.append({"t": time.time(), "kind": kind, "detail": detail})
    log.info("[%s] %s", kind, detail)


# ── Prompt queues for live panels ─────────────────────────────────────────────
#
# Each panel can hold a queue of prompts. The pump types the next one into the
# PTY once the session has been quiet for QUEUE_IDLE_SECONDS (Claude's TUI
# redraws constantly while it works), and pauses while a permission prompt is
# on screen so queued text is never typed into an approval dialog.

QUEUE_IDLE_SECONDS = 6.0
_panel_last_output: dict[str, float] = {}
_panel_queues: dict[str, collections.deque] = {}
_panel_last_sent: dict[str, float] = {}
_PERMISSION_HINTS = ("Do you want to", "❯ 1. Yes", "Allow this", "(y/n)")


def _queue_state(panel_id: str) -> str:
    q = _panel_queues.get(panel_id)
    if not q:
        return "empty"
    buf = list(_panel_buffers.get(panel_id, ()))[-12:]
    if any(h in line for line in buf for h in _PERMISSION_HINTS):
        return "waiting_permission"
    now = time.time()
    if now - _panel_last_output.get(panel_id, 0) < QUEUE_IDLE_SECONDS:
        return "busy"
    if now - _panel_last_sent.get(panel_id, 0) < QUEUE_IDLE_SECONDS + 2:
        return "busy"
    return "ready"


def _type_into_pty(pty_proc, text: str) -> None:
    """Submit a prompt: bracketed paste keeps multi-line text as one message."""
    pty_proc.write("\x1b[200~" + text.replace("\r\n", "\n") + "\x1b[201~")
    time.sleep(0.4)
    pty_proc.write("\r")


async def _queue_pump() -> None:
    while True:
        await asyncio.sleep(1.0)
        try:
            with _state_lock:
                ids = [pid for pid, q in _panel_queues.items() if q]
            for pid in ids:
                if _queue_state(pid) != "ready":
                    continue
                with _state_lock:
                    info = _active_ptys.get(pid)
                    q = _panel_queues.get(pid)
                    item = q.popleft() if (info and q) else None
                if not item:
                    continue
                pty_proc = info.get("pty")
                if not pty_proc or not pty_proc.isalive():
                    continue
                _panel_last_sent[pid] = time.time()
                await asyncio.to_thread(_type_into_pty, pty_proc, item["text"])
                _log_event("queue_sent", f"{info.get('name')}: {item['text'][:60]!r} ({item['source']})")
        except Exception as exc:
            log.warning("queue pump error: %s", exc)


def _enqueue(panel_id: str, text: str, source: str) -> dict:
    item = {"id": os.urandom(4).hex(), "text": text, "source": source, "added": time.time()}
    with _state_lock:
        _panel_queues.setdefault(panel_id, collections.deque()).append(item)
    return item


def enqueue_for_panel_name(name: str, text: str, source: str):
    """Used by automations with target {"panel": name}. Returns panel id or None."""
    with _state_lock:
        for pid, info in _active_ptys.items():
            if info.get("name", "").strip().lower() == name.strip().lower():
                pty_proc = info.get("pty")
                if pty_proc and pty_proc.isalive():
                    break
        else:
            return None
    _enqueue(pid, text, "automation:" + source)
    return pid


automation_engine.configure(CLAUDE_CLI, enqueue_for_panel_name)


@app.get("/api/queues")
async def get_queues():
    with _state_lock:
        ids = list(_active_ptys)
        out = {pid: {"items": list(_panel_queues.get(pid, ())), "state": _queue_state(pid)} for pid in ids}
    return {"queues": out}


@app.post("/api/panels/{panel_id}/queue")
async def queue_add(panel_id: str, request: Request):
    body = await request.json()
    texts = body.get("texts") or ([body["text"]] if body.get("text") else [])
    texts = [str(t).strip() for t in texts if str(t).strip()]
    if not texts:
        raise HTTPException(status_code=400, detail="text required")
    with _state_lock:
        if panel_id not in _active_ptys:
            raise HTTPException(status_code=404, detail="Panel not found")
    items = [_enqueue(panel_id, t, "user") for t in texts]
    return {"items": items}


@app.delete("/api/panels/{panel_id}/queue")
async def queue_clear(panel_id: str, item_id: str = ""):
    with _state_lock:
        q = _panel_queues.get(panel_id)
        if q is not None:
            if item_id:
                _panel_queues[panel_id] = collections.deque(i for i in q if i["id"] != item_id)
            else:
                q.clear()
    return {"ok": True}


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


@app.get("/api/browse")
async def browse_directory(path: str = ""):
    """List subdirectories at the given path for the folder browser UI."""
    p = Path(path).resolve() if path else Path.cwd()
    if not p.exists() or not p.is_dir():
        return {"error": "Not a directory", "path": str(p), "dirs": [], "parent": None}
    try:
        dirs = sorted(
            [{"name": d.name, "path": str(d)} for d in p.iterdir() if d.is_dir()],
            key=lambda x: x["name"].lower()
        )
    except PermissionError:
        dirs = []
    parent = str(p.parent) if p.parent != p else None
    return {"path": str(p), "parent": parent, "dirs": dirs}


@app.get("/api/models")
async def get_models():
    """Return the list of available Claude models for the add-panel dropdown."""
    return {"models": [
        {"id": "claude-sonnet-5-5", "label": "Sonnet 5.5 (default)"},
        {"id": "claude-opus-5-5", "label": "Opus 5.5"},
        {"id": "claude-haiku-5-5", "label": "Haiku 5.5"},
        {"id": "claude-fable-5-2", "label": "Fable 5.2"},
        {"id": "sonnet", "label": "Sonnet (shorthand)"},
        {"id": "opus", "label": "Opus (shorthand)"},
        {"id": "haiku", "label": "Haiku (shorthand)"},
        {"id": "claude-sonnet-4-6", "label": "Sonnet 4.6"},
        {"id": "claude-opus-4-6", "label": "Opus 4.6"},
        {"id": "claude-haiku-4-5", "label": "Haiku 4.5"},
    ]}


@app.get("/health")
async def health_check():
    """Lightweight liveness probe for the client-side crash watchdog."""
    return {"ok": True, "uptime": round(time.time() - _server_start, 1)}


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
            {"panel_id": k, "name": v.get("name", ""), "dir": v["dir"], "age": round(time.time() - v["start"], 1)}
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


@app.get("/api/tokens")
async def get_tokens():
    """Token counts for the bar at the top: today's total and each panel's last message and session."""
    with _state_lock:
        sessions = {pid: info.get("session_id") for pid, info in _active_ptys.items()}
    return await asyncio.to_thread(_token_tracker.snapshot, sessions)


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
    """Pull from git then restart the entire application process."""
    async def _do_restart():
        await asyncio.sleep(0.5)
        repo_dir = str(Path(__file__).parent)
        try:
            proc = await asyncio.create_subprocess_exec(
                "git", "-C", repo_dir, "pull",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(proc.wait(), timeout=30)
        except Exception:
            pass
        _git_sync_cache["ts"] = 0  # invalidate cache after pull
        argv = sys.argv[:]
        if "--no-browser" not in argv:
            argv.append("--no-browser")
        with _state_lock:
            ptys = [info.get("pty") for info in _active_ptys.values() if info.get("pty")]
        for pty in ptys:
            try:
                pty.terminate()
            except Exception as exc:
                log.warning("Could not stop a terminal before restart: %s", exc)
        os.execv(sys.executable, [sys.executable] + argv)

    asyncio.ensure_future(_do_restart())
    return {"status": "restarting"}


_git_sync_cache: dict = {"ts": 0.0, "data": None}
_GIT_SYNC_TTL = 120  # seconds


@app.get("/git-status")
async def git_sync_status(force: bool = False):
    """Return how many commits local is ahead/behind the remote tracking branch."""
    now = time.time()
    if not force and now - _git_sync_cache["ts"] < _GIT_SYNC_TTL and _git_sync_cache["data"]:
        return _git_sync_cache["data"]

    repo_dir = str(Path(__file__).parent)

    async def _run(*cmd):
        p = await asyncio.create_subprocess_exec(
            *cmd, cwd=repo_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(p.communicate(), timeout=15)
        return out.decode().strip(), err.decode().strip(), p.returncode

    try:
        fetch_proc = await asyncio.create_subprocess_exec(
            "git", "-C", repo_dir, "fetch", "--quiet",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(fetch_proc.wait(), timeout=15)

        behind_out, _, _ = await _run("git", "-C", repo_dir, "rev-list", "HEAD..@{u}", "--count")
        ahead_out, _, _ = await _run("git", "-C", repo_dir, "rev-list", "@{u}..HEAD", "--count")

        behind = int(behind_out) if behind_out.isdigit() else 0
        ahead = int(ahead_out) if ahead_out.isdigit() else 0
        result = {"behind": behind, "ahead": ahead, "synced": behind == 0 and ahead == 0, "error": None}
    except Exception as exc:
        result = {"behind": 0, "ahead": 0, "synced": None, "error": str(exc)}

    _git_sync_cache["ts"] = time.time()
    _git_sync_cache["data"] = result
    return result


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
    model = init.get("model", "claude-sonnet-5-5")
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

    # Start with a known session id so the token bar can find this panel's log
    sid_flags, session_id = token_usage.session_flags(extra_flags)
    cmd = [CLAUDE_CLI, "--model", model] + extra_flags + sid_flags
    # Teach the session how to create automations ("do this in automation")
    if "--append-system-prompt-file" not in extra_flags and "--append-system-prompt" not in extra_flags:
        cmd += automation_engine.panel_spawn_flags()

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
            "session_id": session_id,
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
                        _panel_last_output[panel_id] = time.time()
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
        except Exception as exc:
            # Usually the browser already closed the socket; harmless.
            log.debug("WebSocket close on %s failed: %s", panel_id[:8], exc)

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
                            except Exception as exc:
                                # Resizes fire often while dragging; keep this quiet.
                                log.debug("Resize failed on %s: %s", panel_id[:8], exc)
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
    except Exception as exc:
        log.warning("Terminal session %s ended on an error: %s", panel_id[:8], exc, exc_info=True)
    finally:
        closed.set()
        with _state_lock:
            _active_ptys.pop(panel_id, None)
            _panel_buffers.pop(panel_id, None)
            _panel_queues.pop(panel_id, None)
            _panel_last_output.pop(panel_id, None)
            _panel_last_sent.pop(panel_id, None)
        try:
            pty.terminate()
        except Exception as exc:
            log.warning("Could not stop the terminal for %s: %s", panel_id[:8], exc)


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
    --bg: #0c0c0f;
    --surface: #141418;
    --surface2: #1b1b21;
    --surface3: #24242c;
    --accent: #d97757;
    --accent-2: #f0a37f;
    --accent-soft: rgba(217,119,87,0.14);
    --text: #ececf1;
    --text-dim: #8b8b98;
    --border: #26262e;
    --border-strong: #34343e;
    --ok: #4ade80;
    --warn: #fbbf24;
    --err: #f87171;
    --radius: 8px;
    --shadow: 0 10px 40px rgba(0,0,0,0.55), 0 2px 8px rgba(0,0,0,0.4);
    --ease: cubic-bezier(.2,.8,.2,1);
  }
  * { margin: 0; padding: 0; box-sizing: border-box; }
  body {
    font-family: 'Segoe UI Variable', 'Segoe UI', system-ui, -apple-system, sans-serif;
    background: var(--bg);
    color: var(--text);
    height: 100vh;
    display: flex;
    flex-direction: column;
    overflow: hidden;
    -webkit-font-smoothing: antialiased;
  }
  ::-webkit-scrollbar { width: 10px; height: 10px; }
  ::-webkit-scrollbar-track { background: transparent; }
  ::-webkit-scrollbar-thumb { background: var(--surface3); border-radius: 10px; border: 2px solid transparent; background-clip: padding-box; }
  ::-webkit-scrollbar-thumb:hover { background: var(--border-strong); background-clip: padding-box; border: 2px solid transparent; }

  /* ── Header / toolbar ─────────────────────────────────────── */
  #header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 8px 14px;
    background: linear-gradient(180deg, #17171c 0%, var(--surface) 100%);
    border-bottom: 1px solid var(--border);
    flex-shrink: 0;
    flex-wrap: wrap;
    gap: 8px;
    position: relative;
  }
  #header::after {
    content: ''; position: absolute; left: 0; right: 0; bottom: -1px; height: 1px;
    background: linear-gradient(90deg, transparent, rgba(217,119,87,0.45), transparent);
    pointer-events: none;
  }
  #header h1 {
    font-size: 14px; font-weight: 600; letter-spacing: 0.01em;
    color: var(--text); flex-shrink: 0;
    display: flex; align-items: center; gap: 9px;
  }
  #header h1 .logo {
    width: 24px; height: 24px; border-radius: 7px;
    display: inline-flex; align-items: center; justify-content: center;
    background: linear-gradient(135deg, var(--accent-2), var(--accent) 60%, #b4553a);
    color: #1a0f0a; font-size: 14px; font-weight: 700;
    box-shadow: 0 0 0 1px rgba(255,255,255,0.08) inset, 0 4px 14px rgba(217,119,87,0.35);
  }
  #header h1 .sub { color: var(--text-dim); font-weight: 400; }
  #header .actions { display: flex; gap: 4px; align-items: center; flex-wrap: wrap; }
  .sep { width: 1px; height: 18px; background: var(--border-strong); align-self: center; margin: 0 6px; }
  #header button, #header select {
    height: 28px;
    padding: 0 11px;
    border: 1px solid transparent;
    background: var(--surface2);
    color: var(--text);
    border-radius: 7px;
    cursor: pointer;
    font-size: 12px;
    font-family: inherit;
    white-space: nowrap;
    transition: background .15s var(--ease), border-color .15s var(--ease), color .15s, box-shadow .15s, transform .08s;
  }
  #header select { padding-right: 6px; outline: none; }
  #header select option { background: var(--surface2); }
  #header button:hover, #header select:hover { background: var(--surface3); border-color: var(--border-strong); }
  #header button:active { transform: translateY(1px); }
  #header button:focus-visible, #header select:focus-visible { outline: 2px solid var(--accent); outline-offset: 1px; }
  #header button.primary {
    background: linear-gradient(180deg, #e08664, var(--accent));
    color: #1d0f09; font-weight: 600;
    box-shadow: 0 2px 10px rgba(217,119,87,0.3);
  }
  #header button.primary:hover { background: linear-gradient(180deg, #eb946f, #e08664); border-color: transparent; }
  #header button.danger:hover { background: rgba(248,113,113,0.14); border-color: rgba(248,113,113,0.4); color: #fca5a5; }
  #header label { color: var(--text-dim); font-size: 11px; text-transform: uppercase; letter-spacing: 0.06em; margin-right: 2px; }
  #git-sync {
    display: inline-flex; align-items: center; gap: 5px;
    padding: 0 9px; height: 28px;
    border-radius: 999px; border: 1px solid transparent;
    font-size: 10px; font-weight: 600; letter-spacing: 0.04em; text-transform: uppercase;
    cursor: pointer; white-space: nowrap; transition: filter .15s;
    text-decoration: none;
  }
  #git-sync::before { content: ''; width: 6px; height: 6px; border-radius: 50%; background: currentColor; flex-shrink: 0; }
  #git-sync:hover { filter: brightness(1.25); }
  #git-sync.synced  { background: rgba(74,222,128,0.1);  border-color: rgba(74,222,128,0.25);  color: var(--ok); }
  #git-sync.synced::before { box-shadow: 0 0 6px var(--ok); }
  #git-sync.behind  { background: rgba(251,191,36,0.12); border-color: rgba(251,191,36,0.3);   color: var(--warn); }
  #git-sync.ahead   { background: rgba(96,165,250,0.1);  border-color: rgba(96,165,250,0.25);  color: #60a5fa; }
  #git-sync.diverged{ background: rgba(248,113,113,0.1); border-color: rgba(248,113,113,0.25); color: var(--err); }
  #git-sync.checking{ background: var(--surface2); border-color: var(--border); color: var(--text-dim); }
  #git-sync.checking::before { animation: pulse 1.2s ease-in-out infinite; }

  #broadcast-btn.active, #crosstab-btn.active {
    background: var(--accent-soft) !important;
    border-color: var(--accent) !important;
    color: var(--accent-2);
    animation: glow 1.8s ease-in-out infinite;
  }
  @keyframes glow {
    0%, 100% { box-shadow: 0 0 0 0 rgba(217,119,87,0.0); }
    50% { box-shadow: 0 0 14px 1px rgba(217,119,87,0.45); }
  }

  /* ── Panel grid ───────────────────────────────────────────── */
  /* ── Token bar ────────────────────────────────────────────── */
  #token-bar {
    display: flex; align-items: center; gap: 18px; flex-wrap: wrap;
    padding: 5px 14px; font-size: 12px; color: var(--text-dim);
    background: var(--surface); border-bottom: 1px solid var(--border); flex-shrink: 0;
  }
  #token-bar .tk-label { font-size: 10px; font-weight: 600; letter-spacing: 0.06em; text-transform: uppercase; }
  #token-bar .tk-item { display: inline-flex; align-items: baseline; gap: 6px; cursor: help; }
  #token-bar .tk-val { color: var(--text); font-weight: 600; font-variant-numeric: tabular-nums; }
  #token-bar .tk-panel { margin-left: auto; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 40%; }
  .panel-header .tok {
    font-size: 11px; color: var(--text-dim); flex-shrink: 0; cursor: help;
    font-variant-numeric: tabular-nums;
  }

  #panels {
    display: grid;
    flex: 1;
    overflow: hidden;
    gap: 8px;
    padding: 8px;
    background:
      radial-gradient(1200px 600px at 10% -10%, rgba(217,119,87,0.06), transparent 60%),
      radial-gradient(900px 500px at 110% 110%, rgba(120,120,255,0.04), transparent 60%),
      var(--bg);
    position: relative;
  }
  #panels:empty::before {
    content: 'No sessions yet';
    position: absolute; top: 50%; left: 50%; transform: translate(-50%, -60%);
    font-size: 18px; font-weight: 600; color: var(--text);
  }
  #panels:empty::after {
    content: 'Press  Ctrl+Shift+A  or click  + Add  to start a Claude session';
    position: absolute; top: 50%; left: 50%; transform: translate(-50%, 40%);
    font-size: 13px; color: var(--text-dim); white-space: pre;
  }
  #panels.has-maximized .panel:not(.maximized) { display: none; }

  .panel {
    display: flex;
    flex-direction: column;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 10px;
    min-width: 0;
    min-height: 0;
    overflow: hidden;
    box-shadow: 0 2px 10px rgba(0,0,0,0.3);
    transition: border-color .2s var(--ease), box-shadow .2s var(--ease), opacity .2s;
    animation: panel-in .25s var(--ease);
  }
  @keyframes panel-in { from { opacity: 0; transform: scale(.985); } to { opacity: 1; transform: none; } }
  .panel.maximized {
    position: fixed !important;
    top: 0; left: 0; right: 0; bottom: 0;
    z-index: 50;
    border-radius: 0;
  }
  .panel.active {
    border-color: rgba(217,119,87,0.55);
    box-shadow: 0 0 0 1px rgba(217,119,87,0.25), 0 6px 28px rgba(217,119,87,0.12), 0 2px 10px rgba(0,0,0,0.35);
  }
  .panel.active .panel-header {
    background: linear-gradient(90deg, rgba(217,119,87,0.18), rgba(217,119,87,0.04) 60%, transparent), var(--surface2);
  }
  .panel.active .panel-header .title { color: #fff; }
  .panel.active .panel-header::before { opacity: 1; }
  .panel.dragging { opacity: 0.35; }
  .panel.drag-over { border-color: var(--accent); box-shadow: 0 0 0 2px var(--accent) inset; }

  .panel-header {
    position: relative;
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 0 8px 0 12px;
    height: 32px;
    background: var(--surface2);
    border-bottom: 1px solid var(--border);
    font-size: 12px;
    flex-shrink: 0;
    gap: 8px;
    transition: background 0.2s;
    cursor: grab;
    user-select: none;
  }
  .panel-header::before {
    content: ''; position: absolute; left: 0; top: 7px; bottom: 7px; width: 3px;
    border-radius: 0 3px 3px 0; background: var(--accent); opacity: 0; transition: opacity .2s;
  }
  .panel-header:active { cursor: grabbing; }
  .panel-header .title {
    font-weight: 600;
    color: #cfcfd8;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
    flex: 1;
  }
  .panel-header .status {
    font-size: 10px;
    font-weight: 600;
    letter-spacing: 0.04em;
    text-transform: uppercase;
    padding: 2px 8px 2px 7px;
    border-radius: 999px;
    flex-shrink: 0;
    display: inline-flex; align-items: center; gap: 5px;
    border: 1px solid transparent;
  }
  .panel-header .status::before {
    content: ''; width: 6px; height: 6px; border-radius: 50%; background: currentColor;
  }
  .panel-header .status.connected { background: rgba(74,222,128,0.1); border-color: rgba(74,222,128,0.25); color: var(--ok); }
  .panel-header .status.connected::before { box-shadow: 0 0 6px var(--ok); animation: pulse 2.4s ease-in-out infinite; }
  .panel-header .status.disconnected { background: rgba(248,113,113,0.1); border-color: rgba(248,113,113,0.25); color: var(--err); }
  @keyframes pulse { 0%,100% { opacity: 1; } 50% { opacity: .45; } }
  .panel-header .hdr-btn {
    background: transparent;
    border: none;
    color: var(--text-dim);
    cursor: pointer;
    font-size: 13px;
    width: 24px; height: 22px;
    border-radius: 5px;
    flex-shrink: 0;
    line-height: 1;
    transition: background .15s, color .15s;
  }
  .panel-header .hdr-btn:hover { color: #fff; background: rgba(255,255,255,0.08); }

  .panel-body {
    flex: 1;
    position: relative;
    overflow: hidden;
    background: var(--surface);
  }
  .panel-body .xterm { height: 100%; padding: 6px 4px 2px 10px; }
  .panel-body .xterm-viewport { background: transparent !important; }

  /* ── Search bar ───────────────────────────────────────────── */
  .search-bar {
    position: absolute;
    top: 8px;
    right: 14px;
    z-index: 10;
    background: rgba(27,27,33,0.92);
    backdrop-filter: blur(10px);
    border: 1px solid var(--border-strong);
    border-radius: 10px;
    display: flex;
    gap: 4px;
    padding: 5px;
    align-items: center;
    box-shadow: var(--shadow);
    animation: pop .15s var(--ease);
  }
  .search-bar input {
    background: var(--bg);
    border: 1px solid var(--border);
    border-radius: 6px;
    color: var(--text);
    padding: 5px 9px;
    font-size: 12px;
    font-family: inherit;
    outline: none;
    width: 190px;
    transition: border-color .15s, box-shadow .15s;
  }
  .search-bar input:focus { border-color: var(--accent); box-shadow: 0 0 0 3px var(--accent-soft); }
  .search-bar button {
    background: transparent;
    border: 1px solid transparent;
    color: var(--text-dim);
    border-radius: 6px;
    cursor: pointer;
    padding: 4px 8px;
    font-size: 11px;
  }
  .search-bar button:hover { background: var(--surface3); color: var(--text); }

  /* ── Modal ────────────────────────────────────────────────── */
  .modal-overlay {
    position: fixed;
    top: 0; left: 0; right: 0; bottom: 0;
    background: rgba(5,5,8,0.62);
    backdrop-filter: blur(6px);
    display: flex;
    align-items: center;
    justify-content: center;
    z-index: 100;
    animation: fade .18s ease;
  }
  @keyframes fade { from { opacity: 0; } to { opacity: 1; } }
  @keyframes pop { from { opacity: 0; transform: translateY(6px) scale(.98); } to { opacity: 1; transform: none; } }
  .modal {
    background: linear-gradient(180deg, #1a1a20, var(--surface));
    border: 1px solid var(--border-strong);
    border-radius: 14px;
    padding: 24px 26px 22px;
    min-width: 500px;
    max-width: 620px;
    width: 90vw;
    box-shadow: var(--shadow), 0 0 0 1px rgba(255,255,255,0.02) inset;
    animation: pop .22s var(--ease);
  }
  .modal h2 { margin-bottom: 18px; font-size: 17px; font-weight: 600; color: var(--text); display: flex; align-items: center; gap: 10px; }
  .modal h2::before { content: ''; width: 4px; height: 18px; border-radius: 2px; background: linear-gradient(180deg, var(--accent-2), var(--accent)); }
  .modal label { display: block; font-size: 12px; font-weight: 500; margin-bottom: 6px; color: #b4b4c0; }
  .modal input, .modal select {
    width: 100%;
    padding: 10px 13px;
    background: var(--bg);
    border: 1px solid var(--border-strong);
    border-radius: var(--radius);
    color: var(--text);
    font-size: 13px;
    font-family: inherit;
    outline: none;
    margin-bottom: 12px;
    transition: border-color .15s, box-shadow .15s;
  }
  .modal input[type="checkbox"] { width: auto; margin: 0; accent-color: var(--accent); }
  .modal input:focus, .modal select:focus { border-color: var(--accent); box-shadow: 0 0 0 3px var(--accent-soft); }
  .modal .hint { font-size: 11.5px; color: var(--text-dim); margin-top: -6px; margin-bottom: 14px; }
  .modal .hint code { background: var(--surface3); padding: 1px 5px; border-radius: 4px; }
  .modal .btn-row { display: flex; gap: 8px; justify-content: flex-end; margin-top: 8px; }
  .modal button {
    padding: 8px 18px;
    border: 1px solid var(--border-strong);
    background: var(--surface2);
    color: var(--text);
    border-radius: var(--radius);
    cursor: pointer;
    font-size: 13px;
    font-family: inherit;
    transition: background .15s, border-color .15s, transform .08s;
  }
  .modal button:hover { background: var(--surface3); }
  .modal button:active { transform: translateY(1px); }
  .modal button.primary {
    background: linear-gradient(180deg, #e08664, var(--accent));
    border-color: transparent; color: #1d0f09; font-weight: 600;
    box-shadow: 0 2px 12px rgba(217,119,87,0.3);
  }
  .modal button.primary:hover { background: linear-gradient(180deg, #eb946f, #e08664); }
  .modal button:disabled { opacity: .4; cursor: default; }
  .dir-input-row { display: flex; gap: 6px; margin-bottom: 12px; }
  .dir-input-row input { flex: 1; margin-bottom: 0; }
  .dir-input-row .browse-btn { padding: 10px 14px; white-space: nowrap; flex-shrink: 0; }
  .dir-browser { background: var(--bg); border: 1px solid var(--border-strong); border-radius: 10px; margin-bottom: 12px; overflow: hidden; animation: pop .18s var(--ease); }
  .dir-browser-nav { display: flex; align-items: center; gap: 8px; padding: 7px 10px; border-bottom: 1px solid var(--border); background: var(--surface2); }
  .dir-browser-path { flex: 1; font-size: 11px; font-family: 'Cascadia Code', Consolas, monospace; color: var(--text-dim); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; direction: rtl; text-align: left; }
  .dir-browser-up { padding: 3px 9px !important; font-size: 12px !important; }
  .dir-browser-list { max-height: 200px; overflow-y: auto; padding: 4px; }
  .dir-browser-item { display: flex; align-items: center; gap: 9px; padding: 7px 10px; cursor: pointer; font-size: 13px; border-radius: 6px; transition: background .12s; }
  .dir-browser-item:hover { background: var(--accent-soft); }
  .dir-browser-icon { font-size: 14px; }
  .dir-browser-empty { padding: 16px 10px; font-size: 13px; color: var(--text-dim); text-align: center; }
  .dir-browser-footer { display: flex; gap: 6px; padding: 8px 10px; border-top: 1px solid var(--border); background: var(--surface2); justify-content: flex-end; }
  .dir-browser-footer button { padding: 6px 14px; font-size: 12px; }
  .ctx-pick-list { display: flex; flex-direction: column; gap: 6px; }
  .ctx-pick-row { display: flex; align-items: center; gap: 10px; padding: 9px 12px; border-radius: var(--radius); background: var(--bg); border: 1px solid var(--border); cursor: pointer; margin: 0 !important; transition: border-color .15s, background .15s; }
  .ctx-pick-row:hover { border-color: var(--accent); background: var(--accent-soft); }
  .ctx-pick-name { font-size: 13px; font-weight: 600; color: var(--text); white-space: nowrap; }
  .ctx-pick-hint { font-size: 11px; color: var(--text-dim); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

  /* ── Footer shortcuts ─────────────────────────────────────── */
  #shortcuts {
    padding: 5px 14px;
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
    font-family: 'Cascadia Code', Consolas, monospace;
    font-size: 10px;
    color: #c4c4cf;
    background: var(--surface2);
    padding: 1px 6px;
    border-radius: 4px;
    border: 1px solid var(--border-strong);
    border-bottom-width: 2px;
    margin-right: 2px;
  }

  /* ── Crash banner ─────────────────────────────────────────── */
  #crash-banner {
    display: none;
    align-items: center;
    justify-content: space-between;
    padding: 8px 14px;
    background: linear-gradient(90deg, rgba(248,113,113,0.18), rgba(248,113,113,0.06));
    border-bottom: 1px solid rgba(248,113,113,0.5);
    color: #fecaca;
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
    padding: 4px 12px;
    border: 1px solid rgba(248,113,113,0.6);
    background: transparent;
    color: #fecaca;
    border-radius: 7px;
    cursor: pointer;
    font-size: 12px;
    font-family: inherit;
  }
  #crash-banner button:hover { background: rgba(248,113,113,0.2); }
  @keyframes banner-pulse {
    0%, 100% { border-bottom-color: rgba(248,113,113,0.5); }
    50% { border-bottom-color: rgba(248,113,113,0.95); }
  }

  /* ── Diagnostics ──────────────────────────────────────────── */
  .diag-section-hdr {
    font-size: 10px; font-weight: 600; letter-spacing: 0.08em; color: var(--text-dim);
    padding: 12px 0 5px; border-bottom: 1px solid var(--border);
    margin-bottom: 4px; text-transform: uppercase;
  }
  .diag-row {
    display: flex; align-items: center; gap: 9px;
    padding: 6px 0; font-size: 13px;
    border-bottom: 1px solid #ffffff08;
  }
  .diag-dot { width: 8px; height: 8px; border-radius: 50%; flex-shrink: 0; }
  .diag-dot.ok  { background: var(--ok); box-shadow: 0 0 6px var(--ok); }
  .diag-dot.warn { background: var(--warn); box-shadow: 0 0 6px var(--warn); }
  .diag-dot.err { background: var(--err); box-shadow: 0 0 6px var(--err); }
  .diag-label { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .diag-meta  { color: var(--text-dim); font-size: 11px; flex-shrink: 0; }
  .diag-fix-btn {
    padding: 3px 10px !important; border: 1px solid var(--accent) !important;
    background: transparent !important; color: var(--accent) !important;
    border-radius: 6px; cursor: pointer; font-size: 11px !important; flex-shrink: 0;
  }
  .diag-fix-btn:hover { background: var(--accent) !important; color: #1d0f09 !important; }
  .diag-event-log {
    font-family: 'Cascadia Code', Consolas, monospace; font-size: 11px; color: var(--text-dim);
    max-height: 120px; overflow-y: auto;
    background: var(--bg); border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px; margin-top: 6px;
  }
  .diag-event-log div { padding: 1px 0; }
  .diag-summary {
    padding: 9px 12px; border-radius: 8px; font-size: 12px; margin-top: 12px;
    background: rgba(248,113,113,0.08); border: 1px solid rgba(248,113,113,0.3); color: #fecaca;
  }

  /* ── View tabs ────────────────────────────────────────────── */
  .view-tabs { display: flex; gap: 2px; background: var(--bg); border: 1px solid var(--border); border-radius: 9px; padding: 2px; margin-left: 14px; }
  .view-tabs .vtab {
    height: 24px !important; padding: 0 12px !important; border-radius: 7px !important;
    background: transparent !important; border: 1px solid transparent !important; color: var(--text-dim) !important;
    display: inline-flex; align-items: center; gap: 6px;
  }
  .view-tabs .vtab:hover { color: var(--text) !important; background: var(--surface2) !important; }
  .view-tabs .vtab.active { background: var(--surface3) !important; color: var(--text) !important; border-color: var(--border-strong) !important; }
  .vbadge { display: none; min-width: 16px; height: 16px; padding: 0 5px; border-radius: 999px; font-size: 10px; font-weight: 700; line-height: 16px; text-align: center; }
  .vbadge.show { display: inline-block; }
  .vbadge.warn { background: var(--warn); color: #1d1405; }
  .vbadge.run { background: var(--accent); color: #1d0f09; }
  #header .title-wrap { display: flex; align-items: center; }

  /* ── Panel queue ──────────────────────────────────────────── */
  .q-btn { position: relative; }
  .q-count { position: absolute; top: -3px; right: -4px; min-width: 14px; height: 14px; padding: 0 3px; border-radius: 999px; background: var(--accent); color: #1d0f09; font-size: 9px; font-weight: 700; line-height: 14px; display: none; }
  .q-count.show { display: block; }
  .q-state { font-size: 12px; color: var(--text-dim); margin-bottom: 12px; display: flex; align-items: center; gap: 8px; }
  .q-list { display: flex; flex-direction: column; gap: 6px; margin-bottom: 14px; max-height: 240px; overflow-y: auto; }
  .q-item { display: flex; gap: 10px; align-items: flex-start; padding: 8px 10px; background: var(--bg); border: 1px solid var(--border); border-radius: 8px; font-size: 12.5px; }
  .q-item .q-num { color: var(--text-dim); font-variant-numeric: tabular-nums; flex-shrink: 0; }
  .q-item .q-text { flex: 1; white-space: pre-wrap; word-break: break-word; max-height: 72px; overflow: hidden; }
  .q-item .q-src { font-size: 10.5px; color: var(--accent-2); flex-shrink: 0; }
  .q-item button { padding: 0 6px !important; border: none !important; background: transparent !important; color: var(--text-dim) !important; font-size: 15px !important; line-height: 1; }
  .q-item button:hover { color: var(--err) !important; }
  .q-empty { font-size: 12.5px; color: var(--text-dim); padding: 10px 0; }
  .modal textarea, #automations-view textarea {
    width: 100%; padding: 10px 13px; background: var(--bg); border: 1px solid var(--border-strong);
    border-radius: var(--radius); color: var(--text); font-size: 13px; font-family: inherit; outline: none; resize: vertical;
    transition: border-color .15s, box-shadow .15s;
  }
  .modal textarea:focus, #automations-view textarea:focus { border-color: var(--accent); box-shadow: 0 0 0 3px var(--accent-soft); }
  .check-row { display: flex !important; align-items: center; gap: 8px; font-size: 12.5px !important; color: var(--text-dim) !important; margin: 8px 0 0 !important; cursor: pointer; }

  /* ── Automations view ─────────────────────────────────────── */
  #automations-view {
    display: none; flex: 1; min-height: 0; flex-direction: column; gap: 10px; padding: 12px; overflow: hidden;
    background: radial-gradient(1200px 600px at 10% -10%, rgba(217,119,87,0.06), transparent 60%), var(--bg);
  }
  .auto-card { background: var(--surface); border: 1px solid var(--border); border-radius: 12px; }
  .auto-builder { padding: 14px 16px; flex-shrink: 0; }
  .auto-builder-title { font-size: 14px; font-weight: 600; margin-bottom: 8px; display: flex; align-items: center; gap: 8px; }
  .auto-builder-title .spark { color: var(--accent); }
  .auto-builder textarea { min-height: 54px; max-height: 160px; }
  .auto-builder-row { display: flex; align-items: center; gap: 12px; margin-top: 8px; }
  .auto-builder-row .hint { flex: 1; font-size: 11.5px; color: var(--text-dim); }
  .auto-builder-row .hint code, .auto-detail code { background: var(--surface3); padding: 1px 5px; border-radius: 4px; font-size: 11px; }
  .abtn {
    height: 30px; padding: 0 14px; border: 1px solid var(--border-strong); background: var(--surface2); color: var(--text);
    border-radius: 7px; cursor: pointer; font-size: 12.5px; font-family: inherit; white-space: nowrap;
    transition: background .15s, border-color .15s, transform .08s;
  }
  .abtn:hover { background: var(--surface3); }
  .abtn:active { transform: translateY(1px); }
  .abtn:disabled { opacity: .45; cursor: default; }
  .abtn.primary { background: linear-gradient(180deg, #e08664, var(--accent)); border-color: transparent; color: #1d0f09; font-weight: 600; }
  .abtn.primary:hover { background: linear-gradient(180deg, #eb946f, #e08664); }
  .abtn.danger:hover { background: rgba(248,113,113,0.14); border-color: rgba(248,113,113,0.4); color: #fca5a5; }
  .abtn.small { height: 24px; padding: 0 9px; font-size: 11.5px; }
  .abtn:focus-visible { outline: 2px solid var(--accent); outline-offset: 1px; }

  .build-box { margin-top: 10px; border: 1px solid var(--border); border-radius: 10px; background: var(--bg); overflow: hidden; }
  .build-box-hdr { display: flex; align-items: center; gap: 10px; padding: 8px 12px; font-size: 12.5px; border-bottom: 1px solid var(--border); }
  .build-box-hdr .req { flex: 1; color: var(--text-dim); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .build-result { padding: 10px 12px; font-size: 12.5px; white-space: pre-wrap; line-height: 1.5; max-height: 96px; overflow-y: auto; border-top: 1px solid var(--border); }
  .build-created { display: flex; gap: 6px; flex-wrap: wrap; padding: 0 12px 10px; }

  .auto-main { flex: 1; min-height: 0; display: grid; grid-template-columns: minmax(250px, 320px) 1fr; gap: 10px; }
  .auto-list-col { display: flex; flex-direction: column; min-height: 0; overflow: hidden; }
  .auto-col-hdr { display: flex; align-items: center; justify-content: space-between; padding: 10px 12px 8px; font-size: 11px; font-weight: 600; letter-spacing: .07em; text-transform: uppercase; color: var(--text-dim); }
  #auto-list { flex: 1; overflow-y: auto; padding: 0 8px 8px; display: flex; flex-direction: column; gap: 6px; }
  .auto-item { padding: 10px 12px; border-radius: 9px; border: 1px solid var(--border); background: var(--surface2); cursor: pointer; transition: border-color .15s, background .15s; }
  .auto-item:hover { border-color: var(--border-strong); background: var(--surface3); }
  .auto-item.selected { border-color: rgba(217,119,87,0.6); background: linear-gradient(90deg, rgba(217,119,87,0.12), transparent), var(--surface2); }
  .auto-item .ai-top { display: flex; align-items: center; gap: 8px; }
  .auto-item .ai-name { flex: 1; font-size: 13px; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .auto-item .ai-sub { font-size: 11.5px; color: var(--text-dim); margin-top: 4px; display: flex; gap: 6px; flex-wrap: wrap; }
  .auto-empty { padding: 18px 14px; font-size: 12.5px; color: var(--text-dim); line-height: 1.6; }
  .auto-dir { padding: 8px 12px; font-size: 10.5px; color: var(--text-dim); border-top: 1px solid var(--border); font-family: 'Cascadia Code', Consolas, monospace; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; direction: rtl; text-align: left; }

  .pill { display: inline-flex; align-items: center; gap: 5px; font-size: 10px; font-weight: 600; letter-spacing: .04em; text-transform: uppercase; padding: 2px 8px 2px 7px; border-radius: 999px; border: 1px solid transparent; flex-shrink: 0; white-space: nowrap; }
  .pill::before { content: ''; width: 6px; height: 6px; border-radius: 50%; background: currentColor; }
  .pill.ok { background: rgba(74,222,128,0.1); border-color: rgba(74,222,128,0.25); color: var(--ok); }
  .pill.err { background: rgba(248,113,113,0.1); border-color: rgba(248,113,113,0.3); color: var(--err); }
  .pill.warn { background: rgba(251,191,36,0.1); border-color: rgba(251,191,36,0.3); color: var(--warn); }
  .pill.run { background: var(--accent-soft); border-color: rgba(217,119,87,0.4); color: var(--accent-2); }
  .pill.run::before { animation: pulse 1.2s ease-in-out infinite; }
  .pill.off { background: var(--surface3); border-color: var(--border-strong); color: var(--text-dim); }
  .tag { font-size: 10.5px; padding: 1px 7px; border-radius: 5px; background: var(--surface3); color: var(--text-dim); }
  .tag.hi { background: rgba(251,191,36,0.12); color: var(--warn); }
  .tag.repo { background: rgba(122,162,247,0.12); color: #7aa2f7; }

  .auto-detail-col { min-height: 0; overflow-y: auto; padding: 16px 18px 20px; }
  .auto-detail-empty { height: 100%; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 8px; color: var(--text-dim); font-size: 13px; text-align: center; padding: 30px; }
  .auto-detail-empty b { color: var(--text); font-size: 15px; }
  .ad-head { display: flex; align-items: center; gap: 10px; margin-bottom: 12px; }
  .ad-head input { flex: 1; font-size: 17px; font-weight: 600; background: transparent; border: 1px solid transparent; border-radius: 7px; color: var(--text); padding: 4px 8px; margin-left: -8px; outline: none; font-family: inherit; }
  .ad-head input:hover { border-color: var(--border); }
  .ad-head input:focus { border-color: var(--accent); background: var(--bg); }
  .ad-banner { display: flex; align-items: center; gap: 10px; padding: 10px 12px; border-radius: 9px; font-size: 12.5px; margin-bottom: 12px; }
  .ad-banner .msg { flex: 1; }
  .ad-banner.warn { background: rgba(251,191,36,0.08); border: 1px solid rgba(251,191,36,0.35); color: #fde68a; }
  .ad-banner.err { background: rgba(248,113,113,0.08); border: 1px solid rgba(248,113,113,0.35); color: #fecaca; display: block; }
  .ad-banner.err ul { margin: 4px 0 0 18px; }
  .ad-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 12px 14px; margin-bottom: 14px; }
  .ad-field label, .ad-section-lbl { display: block; font-size: 11px; font-weight: 600; color: #b4b4c0; margin-bottom: 5px; letter-spacing: .02em; }
  .ad-field input[type=text], .ad-field input[type=number], .ad-field input[type=time], .ad-field select {
    width: 100%; height: 32px; padding: 0 10px; background: var(--bg); border: 1px solid var(--border-strong);
    border-radius: 7px; color: var(--text); font-size: 12.5px; font-family: inherit; outline: none;
  }
  .ad-field input:focus, .ad-field select:focus { border-color: var(--accent); box-shadow: 0 0 0 3px var(--accent-soft); }
  .ad-field .sub { font-size: 11px; color: var(--text-dim); margin-top: 4px; line-height: 1.45; }
  .ad-field.wide { grid-column: 1 / -1; }
  .ad-inline { display: flex; gap: 6px; align-items: center; }
  .ad-days { display: flex; gap: 3px; margin-top: 6px; }
  .ad-days label { margin: 0; display: inline-flex; }
  .ad-days input { display: none; }
  .ad-days span { font-size: 10.5px; padding: 3px 6px; border-radius: 5px; border: 1px solid var(--border-strong); color: var(--text-dim); cursor: pointer; user-select: none; }
  .ad-days input:checked + span { background: var(--accent-soft); border-color: var(--accent); color: var(--accent-2); }
  .ad-toggle { display: flex !important; align-items: center; gap: 8px; height: 32px; cursor: pointer; font-size: 12.5px !important; font-weight: 400 !important; color: var(--text) !important; }
  .ad-toggle input { accent-color: var(--accent); width: 15px; height: 15px; }
  #af-prompt { min-height: 200px; font-family: 'Cascadia Code', Consolas, monospace; font-size: 12.5px; line-height: 1.5; }
  .ad-actions { display: flex; gap: 8px; align-items: center; margin: 12px 0 20px; }
  .ad-actions .grow { flex: 1; }
  .ad-actions .dirty { font-size: 11.5px; color: var(--warn); }

  .runs-table { width: 100%; border-collapse: collapse; font-size: 12px; margin-bottom: 10px; }
  .runs-table th { text-align: left; font-size: 10.5px; font-weight: 600; color: var(--text-dim); text-transform: uppercase; letter-spacing: .05em; padding: 6px 8px; border-bottom: 1px solid var(--border); }
  .runs-table td { padding: 7px 8px; border-bottom: 1px solid #ffffff08; font-variant-numeric: tabular-nums; }
  .runs-table tr.run-row { cursor: pointer; }
  .runs-table tr.run-row:hover td { background: var(--surface2); }
  .runs-table tr.run-row.sel td { background: var(--accent-soft); }
  .run-view { border: 1px solid var(--border); border-radius: 10px; background: var(--bg); overflow: hidden; }
  .run-view-hdr { display: flex; align-items: center; gap: 8px; padding: 8px 12px; border-bottom: 1px solid var(--border); font-size: 12px; }
  .run-view-hdr .grow { flex: 1; color: var(--text-dim); }
  .log-pre { margin: 0; padding: 10px 12px; font-family: 'Cascadia Code', Consolas, monospace; font-size: 11.5px; line-height: 1.55; color: #d4d4dc; white-space: pre-wrap; word-break: break-word; max-height: 360px; overflow-y: auto; }
  .run-result { padding: 10px 12px; border-top: 1px solid var(--border); font-size: 12.5px; white-space: pre-wrap; line-height: 1.5; background: var(--surface); }
  .auto-events { border-top: 1px solid var(--border); padding: 8px 12px; max-height: 120px; overflow-y: auto; font-size: 11px; color: var(--text-dim); }
  .auto-events div { padding: 2px 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .auto-events b { color: var(--accent-2); font-weight: 600; }
  @media (max-width: 860px) { .auto-main { grid-template-columns: 1fr; } }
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
  <div class="title-wrap">
    <h1><span class="logo">&#x2733;</span>Multi-Claude <span class="sub">Terminal</span></h1>
    <div class="view-tabs">
      <button id="tab-terminals" class="vtab active" onclick="showView('terminals')" title="Interactive Claude terminal panels">Terminals</button>
      <button id="tab-automations" class="vtab" onclick="showView('automations')" title="Saved Claude tasks: run on demand, on a schedule, or queued into panels">Automations <span id="auto-badge" class="vbadge"></span></button>
    </div>
  </div>
  <div class="actions" id="term-actions">
    <label title="Choose how many panels are arranged in the grid">Layout:</label>
    <select id="layout-select" onchange="updateLayout()" title="Choose how many panels are arranged in the grid">
      <option value="1x1">1 panel</option>
      <option value="2x1">2 cols</option>
      <option value="1x2">2 rows</option>
      <option value="2x2" selected>2x2 grid</option>
      <option value="3x2">3x2 grid</option>
      <option value="3x3">3x3 grid</option>
    </select>
    <button class="primary" onclick="promptAddPanel()" title="Add a new Claude terminal panel (Ctrl+Shift+A)">+ Add</button>
    <button onclick="duplicateActivePanel()" title="Duplicate active panel (same dir/model) (Ctrl+Shift+P)">Dup</button>
    <button class="danger" onclick="removeActivePanel()" title="Remove the currently focused panel (Ctrl+Shift+D)">&#x2212; Remove</button>
    <button class="danger" onclick="stopActivePanel()" title="Kill the Claude process in the active panel (Ctrl+Shift+S)">Stop</button>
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
    <button class="danger" onclick="resetLayout()" title="Remove all panels and reset to the default empty state">Reset All</button>
    <span id="git-sync" class="checking" onclick="refreshGitSync()" title="GitHub sync status — click to refresh">checking…</span>
    <button onclick="restartApp()" title="Pull latest from GitHub and restart all sessions">Restart App</button>
  </div>
</div>

<div id="token-bar">
  <span class="tk-label">Tokens</span>
  <span class="tk-item" id="tk-last" title="Tokens for the last message you sent in the active panel">Last message <span class="tk-val">&mdash;</span></span>
  <span class="tk-item" id="tk-session" title="Tokens for the active panel's session so far">This session <span class="tk-val">&mdash;</span></span>
  <span class="tk-item" id="tk-today" title="All Claude Code use on this PC since midnight, automation runs included">Today <span class="tk-val">&mdash;</span></span>
  <span class="tk-panel" id="tk-panel"></span>
</div>

<div id="panels"></div>

<div id="automations-view">
  <div class="auto-card auto-builder">
    <div class="auto-builder-title"><span class="spark">&#x2733;</span> Ask Claude to automate something</div>
    <textarea id="auto-request" rows="2" placeholder="e.g. Every weekday at 8am, pull the latest Plan-My-Trip, run its tests, and summarize anything that broke"></textarea>
    <div class="auto-builder-row">
      <span class="hint">Claude writes the automation into <code>automations/&lt;name&gt;/</code>. Nothing runs until you or its schedule starts it. <kbd style="font-size:10px">Ctrl+Enter</kbd> to send.</span>
      <button class="abtn primary" id="auto-build-btn" onclick="submitAutomationRequest()">Create automation</button>
    </div>
    <div id="auto-build-status"></div>
  </div>
  <div class="auto-main">
    <div class="auto-card auto-list-col">
      <div class="auto-col-hdr"><span>Automations</span><button class="abtn small" onclick="autoNewBlank()" title="Create an empty automation and fill it in by hand">+ Blank</button><button class="abtn small" onclick="syncSchedules()" title="Register all enabled schedules with Windows Task Scheduler so they run without Multi-Claude open" id="auto-sync-btn">&#x1F5D3; Sync</button></div>
      <div id="auto-list"></div>
      <div class="auto-col-hdr" style="border-top:1px solid var(--border)"><span>Activity</span></div>
      <div class="auto-events" id="auto-events" style="border-top:none;padding-top:0"></div>
      <div class="auto-dir" id="auto-dir"></div>
    </div>
    <div class="auto-card auto-detail-col" id="auto-detail"></div>
  </div>
</div>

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
      '<span class="tok" title="Tokens used in this session">&mdash;</span>' +
      '<span class="status disconnected" title="WebSocket connection status to the terminal process">connecting</span>' +
      '<button class="hdr-btn q-btn" onclick="openQueue(\'' + panelId + '\'); event.stopPropagation();" title="Prompt queue: line up prompts that are sent one by one when this session is idle">\u2630<span class="q-count"></span></button>' +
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
      background: '#141418', foreground: '#e6e6ec', cursor: '#d97757',
      cursorAccent: '#141418', selectionBackground: '#d9775744',
      black: '#1b1b21', red: '#f87171', green: '#4ade80',
      yellow: '#fbbf24', blue: '#7aa2f7', magenta: '#c084fc',
      cyan: '#5eead4', white: '#e6e6ec', brightBlack: '#6b6b78',
      brightRed: '#fca5a5', brightGreen: '#86efac', brightYellow: '#fde68a',
      brightBlue: '#a5b4fc', brightMagenta: '#d8b4fe', brightCyan: '#99f6e4',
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
    const defaultModel = defaults.model || 'claude-sonnet-5-5';
    const defaultFlags = (defaults.flags || []).join(' ');

    const modelsList = modelsData.models && modelsData.models.length > 0 ? modelsData.models : [
      {id: 'claude-sonnet-5-5', label: 'Sonnet 5.5 (default)'},
      {id: 'claude-opus-5-5', label: 'Opus 5.5'},
      {id: 'claude-haiku-5-5', label: 'Haiku 5.5'},
      {id: 'claude-fable-5-2', label: 'Fable 5.2'},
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
        '<div class="dir-input-row">' +
          '<input type="text" id="dir-input" value="' + esc(defaultDir) + '" placeholder="e.g. C:\\Users\\you\\myproject" title="Absolute path to the project folder for this Claude session" />' +
          '<button class="browse-btn" onclick="toggleDirBrowser()" title="Browse for a folder">Browse\u2026</button>' +
        '</div>' +
        '<div id="dir-browser" style="display:none"></div>' +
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
  _dirBrowserOpen = false;
}

// ── Directory Browser ──────────────────────────────────────────────────────────

var _dirBrowserOpen = false;
var _dirBrowserCurrentPath = '';

function toggleDirBrowser() {
  const browser = document.getElementById('dir-browser');
  if (!browser) return;
  if (_dirBrowserOpen) {
    closeDirBrowser();
  } else {
    _dirBrowserOpen = true;
    const path = (document.getElementById('dir-input').value || '').trim();
    loadDirBrowser(path || null);
  }
}

function loadDirBrowser(path) {
  const browser = document.getElementById('dir-browser');
  if (!browser) return;
  browser.style.display = 'block';
  browser.innerHTML = '<div class="dir-browser"><div class="dir-browser-nav"><span class="dir-browser-path">Loading\u2026</span></div><div class="dir-browser-list"></div></div>';
  const url = '/api/browse' + (path ? '?path=' + encodeURIComponent(path) : '');
  fetch(url).then(function(r) { return r.json(); }).then(function(data) {
    renderDirBrowser(data);
  }).catch(function() {
    browser.innerHTML = '<div class="dir-browser"><div class="dir-browser-empty">Could not load directory.</div></div>';
  });
}

function renderDirBrowser(data) {
  const browser = document.getElementById('dir-browser');
  if (!browser) return;
  _dirBrowserCurrentPath = data.path;
  var upBtn = data.parent
    ? '<button class="dir-browser-up" data-path="' + esc(data.parent) + '" title="Go up one level">\u2191 Up</button>'
    : '<button class="dir-browser-up" disabled title="Already at root">\u2191 Up</button>';
  var nav = '<div class="dir-browser-nav">' + upBtn + '<span class="dir-browser-path" title="' + esc(data.path) + '">' + esc(data.path) + '</span></div>';
  var items = '';
  if (data.dirs && data.dirs.length > 0) {
    items = data.dirs.map(function(d) {
      return '<div class="dir-browser-item" data-path="' + esc(d.path) + '">' +
        '<span class="dir-browser-icon">\uD83D\uDCC1</span>' +
        '<span>' + esc(d.name) + '</span>' +
        '</div>';
    }).join('');
  } else {
    items = '<div class="dir-browser-empty">No subdirectories</div>';
  }
  var footer = '<div class="dir-browser-footer">' +
    '<button onclick="closeDirBrowser()">Cancel</button>' +
    '<button class="primary" onclick="selectDirBrowserCurrent()">Use This Folder</button>' +
    '</div>';
  browser.innerHTML = '<div class="dir-browser">' + nav + '<div class="dir-browser-list">' + items + '</div>' + footer + '</div>';
  // Attach click handlers via data-path attributes (safe with backslashes)
  browser.querySelectorAll('.dir-browser-up[data-path]').forEach(function(el) {
    el.addEventListener('click', function() { loadDirBrowser(el.getAttribute('data-path')); });
  });
  browser.querySelectorAll('.dir-browser-item[data-path]').forEach(function(el) {
    el.addEventListener('click', function() { loadDirBrowser(el.getAttribute('data-path')); });
  });
}

function closeDirBrowser() {
  var browser = document.getElementById('dir-browser');
  if (browser) browser.style.display = 'none';
  _dirBrowserOpen = false;
}

function selectDirBrowserCurrent() {
  document.getElementById('dir-input').value = _dirBrowserCurrentPath;
  closeDirBrowser();
}

// ── Keyboard Shortcuts ────────────────────────────────────────────────────────

document.addEventListener('keydown', function(e) {
  if (currentView !== 'terminals') return;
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
  if (!confirm('Restart the server? This will pull the latest code from GitHub and restart all sessions.')) return;
  fetch('/restart', { method: 'POST' }).then(function() {
    document.body.innerHTML =
      '<div style="display:flex;align-items:center;justify-content:center;height:100vh;' +
      'color:#e94560;font-size:18px;">Pulling & restarting server\u2026 please wait.</div>';
    let attempts = 0;
    const poll = setInterval(function() {
      attempts++;
      fetch('/').then(function(r) {
        if (r.ok) { clearInterval(poll); location.reload(); }
      }).catch(function() {});
      if (attempts > 60) { clearInterval(poll); location.reload(); }
    }, 1000);
  }).catch(function() { alert('Failed to contact server.'); });
}

// \u2500\u2500 Git Sync Indicator \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500

function _applyGitSync(d) {
  var el = document.getElementById('git-sync');
  if (!el) return;
  if (d.error) {
    el.className = 'checking';
    el.textContent = 'no remote';
    el.title = d.error + '\nClick to refresh.';
    return;
  }
  var behind = d.behind || 0, ahead = d.ahead || 0;
  if (behind > 0 && ahead > 0) {
    el.className = 'diverged';
    el.textContent = '\u2191' + ahead + ' \u2193' + behind;
    el.title = ahead + ' commit(s) ahead, ' + behind + ' commit(s) behind remote.\nClick to refresh.';
  } else if (behind > 0) {
    el.className = 'behind';
    el.textContent = behind + ' behind';
    el.title = behind + ' update(s) available \u2014 Restart App to pull.\nClick to refresh.';
  } else if (ahead > 0) {
    el.className = 'ahead';
    el.textContent = ahead + ' ahead';
    el.title = ahead + ' local commit(s) not yet pushed.\nClick to refresh.';
  } else {
    el.className = 'synced';
    el.textContent = 'synced';
    el.title = 'Up to date with remote.\nClick to refresh.';
  }
}

function refreshGitSync() {
  var el = document.getElementById('git-sync');
  if (!el) return;
  el.className = 'checking';
  el.textContent = 'checking\u2026';
  fetch('/git-status?force=true').then(function(r) { return r.json(); }).then(_applyGitSync)
    .catch(function() {
      el.className = 'checking'; el.textContent = 'unknown';
      el.title = 'Could not reach server. Click to retry.';
    });
}

refreshGitSync();
setInterval(refreshGitSync, 120000);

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

// ── Shared fetch helper ───────────────────────────────────────────────────────

function apiJson(method, url, body) {
  var opts = { method: method, headers: {} };
  if (body !== undefined) { opts.headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(body); }
  return fetch(url, opts).then(function(r) {
    return r.json().catch(function() { return {}; }).then(function(j) {
      if (!r.ok) throw new Error(j.detail || ('HTTP ' + r.status));
      return j;
    });
  });
}

// ── Views: Terminals / Automations ────────────────────────────────────────────

var currentView = 'terminals';

function showView(v) {
  currentView = v;
  var isTerm = v === 'terminals';
  document.getElementById('tab-terminals').classList.toggle('active', isTerm);
  document.getElementById('tab-automations').classList.toggle('active', !isTerm);
  document.getElementById('panels').style.display = isTerm ? '' : 'none';
  document.getElementById('shortcuts').style.display = isTerm ? '' : 'none';
  document.getElementById('term-actions').style.display = isTerm ? '' : 'none';
  document.getElementById('automations-view').style.display = isTerm ? 'none' : 'flex';
  try { localStorage.setItem('mcView', v); } catch(e) {}
  if (isTerm) {
    setTimeout(function() {
      panels.forEach(function(p) { if (p.fitAddon) p.fitAddon.fit(); });
      var ap = panels.find(function(p) { return p.id === activePanelId; });
      if (ap) ap.term.focus();
    }, 50);
  } else {
    autoRefreshList();
    autoLoadLatestBuild();
  }
}

// ── Panel prompt queues ───────────────────────────────────────────────────────

var panelQueues = {};
var _queueModalPanel = null;

var QUEUE_STATE_TEXT = {
  empty: 'Queue is empty. Prompts are typed in one at a time, each once Claude has been idle for a few seconds.',
  busy: 'Claude is working. The next prompt is sent when it goes idle.',
  ready: 'Sending the next prompt…',
  waiting_permission: 'Paused: a permission prompt is on screen. Answer it in the terminal and the queue resumes.',
};

function pollQueues() {
  apiJson('GET', '/api/queues').then(function(d) {
    panelQueues = d.queues || {};
    panels.forEach(function(p) {
      var q = panelQueues[p.id];
      var n = q ? q.items.length : 0;
      var badge = p.element.querySelector('.q-count');
      if (badge) { badge.textContent = n; badge.classList.toggle('show', n > 0); }
    });
    if (_queueModalPanel) renderQueueModal();
  }).catch(function() {});
}
setInterval(pollQueues, 3000);

// ── Token bar ─────────────────────────────────────────────────────────────────
// Tokens = input + cache writes + output. Cache reads (the conversation re-read
// from the prompt cache every turn) are shown in the tooltip only.

function fmtTokens(n) {
  if (typeof n !== 'number') return '\u2014';
  if (n < 1000) return String(n);
  if (n < 1e6) return (n / 1000).toFixed(n < 10000 ? 1 : 0) + 'k';
  return (n / 1e6).toFixed(2) + 'M';
}

function tokenTip(label, t) {
  if (!t) return label;
  return label + '\n' +
    'Input: ' + t.input.toLocaleString() + '\n' +
    'Cache writes: ' + t.cache_write.toLocaleString() + '\n' +
    'Output: ' + t.output.toLocaleString() + '\n' +
    'Cache reads (not counted): ' + t.cache_read.toLocaleString() + '\n' +
    'API calls: ' + t.messages.toLocaleString();
}

function setTokenItem(id, label, t, unknownText) {
  var el = document.getElementById(id);
  if (!el) return;
  el.querySelector('.tk-val').textContent = t ? fmtTokens(t.tokens) : '\u2014';
  el.title = t ? tokenTip(label, t) : (unknownText || label);
}

var UNKNOWN_SESSION = "This panel was started with --continue or --resume, so its session log can't be matched.";

function pollTokens() {
  apiJson('GET', '/api/tokens').then(function(d) {
    var byPanel = d.panels || {};
    panels.forEach(function(p) {
      var chip = p.element.querySelector('.tok');
      if (!chip) return;
      var info = byPanel[p.id];
      if (info && info.session_id) {
        chip.textContent = fmtTokens(info.session.tokens);
        chip.title = tokenTip('Tokens in this session', info.session) +
          '\n\nLast message: ' + fmtTokens(info.last.tokens);
      } else {
        chip.textContent = '\u2014';
        chip.title = info ? UNKNOWN_SESSION : 'No running Claude session';
      }
    });
    var shown = panels.find(function(p) { return p.id === activePanelId; }) || panels[0];
    var info = shown ? byPanel[shown.id] : null;
    var known = info && info.session_id;
    setTokenItem('tk-last', 'Last message in ' + (shown ? shown.name || 'this panel' : 'the active panel'),
      known ? info.last : null, info ? UNKNOWN_SESSION : null);
    setTokenItem('tk-session', 'This session (' + (shown ? shown.name || 'this panel' : 'active panel') + ')',
      known ? info.session : null, info ? UNKNOWN_SESSION : null);
    setTokenItem('tk-today', 'Today (' + d.date + '): all Claude Code use on this PC, automation runs included', d.today);
    document.getElementById('tk-panel').textContent = shown ? (shown.name || '') : '';
  }).catch(function() {});
}
setInterval(pollTokens, 3000);
pollTokens();

function openQueue(panelId) {
  var panel = panels.find(function(p) { return p.id === panelId; });
  if (!panel) return;
  _queueModalPanel = panelId;
  var overlay = document.createElement('div');
  overlay.className = 'modal-overlay';
  overlay.innerHTML =
    '<div class="modal">' +
      '<h2>Prompt queue — ' + esc(panel.name) + '</h2>' +
      '<div class="q-state" id="q-state"></div>' +
      '<div class="q-list" id="q-list"></div>' +
      '<label>Add to queue</label>' +
      '<textarea id="q-input" rows="4" placeholder="e.g. Run the tests and fix any failures"></textarea>' +
      '<label class="check-row"><input type="checkbox" id="q-split"> Each line is a separate prompt</label>' +
      '<div class="btn-row" style="margin-top:14px">' +
        '<button onclick="clearQueue()" style="margin-right:auto" title="Remove every queued prompt">Clear all</button>' +
        '<button onclick="closeQueueModal()">Close</button>' +
        '<button class="primary" onclick="addToQueue()" title="Ctrl+Enter">Add</button>' +
      '</div>' +
    '</div>';
  document.body.appendChild(overlay);
  overlay.addEventListener('click', function(e) { if (e.target === overlay) closeQueueModal(); });
  overlay.addEventListener('keydown', function(e) {
    if (e.key === 'Escape') closeQueueModal();
    if (e.key === 'Enter' && e.ctrlKey) { e.preventDefault(); addToQueue(); }
  });
  setTimeout(function() { document.getElementById('q-input').focus(); }, 50);
  renderQueueModal();
  pollQueues();
}

function closeQueueModal() { _queueModalPanel = null; closeModal(); }

function renderQueueModal() {
  var list = document.getElementById('q-list');
  if (!list || !_queueModalPanel) return;
  var q = panelQueues[_queueModalPanel] || { items: [], state: 'empty' };
  document.getElementById('q-state').innerHTML =
    '<span class="pill ' + ({empty:'off', busy:'run', ready:'ok', waiting_permission:'warn'}[q.state] || 'off') + '">' +
    esc(q.state.replace('_', ' ')) + '</span><span>' + esc(QUEUE_STATE_TEXT[q.state] || '') + '</span>';
  if (!q.items.length) { list.innerHTML = '<div class="q-empty">Nothing queued.</div>'; return; }
  list.innerHTML = q.items.map(function(it, i) {
    return '<div class="q-item"><span class="q-num">' + (i + 1) + '.</span>' +
      '<span class="q-text">' + esc(it.text) + '</span>' +
      (it.source !== 'user' ? '<span class="q-src">' + esc(it.source) + '</span>' : '') +
      '<button onclick="removeQueued(\'' + it.id + '\')" title="Remove from queue">×</button></div>';
  }).join('');
}

function addToQueue() {
  var input = document.getElementById('q-input');
  var text = (input.value || '').trim();
  if (!text || !_queueModalPanel) return;
  var texts = document.getElementById('q-split').checked
    ? text.split('\n').map(function(s) { return s.trim(); }).filter(Boolean) : [text];
  apiJson('POST', '/api/panels/' + _queueModalPanel + '/queue', { texts: texts })
    .then(function() { input.value = ''; input.focus(); pollQueues(); })
    .catch(function(e) { alert('Could not queue: ' + e.message); });
}

function removeQueued(itemId) {
  apiJson('DELETE', '/api/panels/' + _queueModalPanel + '/queue?item_id=' + encodeURIComponent(itemId)).then(pollQueues);
}

function clearQueue() {
  if (!_queueModalPanel) return;
  apiJson('DELETE', '/api/panels/' + _queueModalPanel + '/queue').then(pollQueues);
}

// ── Automations ───────────────────────────────────────────────────────────────

var autoState = {
  list: [], modes: [], selected: null, detail: null, dirty: false,
  run: null,          // { slug, id } of the run shown in the log viewer
  tails: {},          // key -> timer
  buildId: null,
};
var DAY_KEYS = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'];

function _cap(s) { return s.charAt(0).toUpperCase() + s.slice(1); }

function autoSchedText(s) {
  if (!s) return 'Manual';
  if (s.every_minutes) {
    var m = s.every_minutes;
    if (m % 60 === 0) return m === 60 ? 'Every hour' : 'Every ' + (m / 60) + ' hours';
    return 'Every ' + m + ' min';
  }
  if (s.daily_at) {
    var d = s.days;
    var label = (!d || d.length === 7) ? 'Daily'
      : (d.join(',') === 'mon,tue,wed,thu,fri' ? 'Weekdays' : d.map(_cap).join(' '));
    return label + ' at ' + s.daily_at;
  }
  return '?';
}

function fmtWhen(ts) {
  if (!ts) return '—';
  var d = new Date(ts * 1000), now = new Date();
  var diff = (ts * 1000 - now.getTime()) / 1000;
  var abs = Math.abs(diff);
  var rel = abs < 60 ? Math.round(abs) + 's' : abs < 3600 ? Math.round(abs / 60) + 'm'
    : abs < 86400 ? Math.round(abs / 3600) + 'h' : Math.round(abs / 86400) + 'd';
  return diff > 0 ? 'in ' + rel : rel + ' ago';
}

function fmtStamp(ts) {
  if (!ts) return '—';
  var d = new Date(ts * 1000);
  return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' }) + ' ' +
    d.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' });
}

function fmtDur(meta) {
  if (!meta.started) return '—';
  var s = Math.round((meta.finished || Date.now() / 1000) - meta.started);
  return s < 60 ? s + 's' : Math.floor(s / 60) + 'm ' + (s % 60) + 's';
}

var RUN_PILL = { ok: ['ok', 'OK'], sent: ['ok', 'Sent'], running: ['run', 'Running'], failed: ['err', 'Failed'],
  timeout: ['err', 'Timeout'], stopped: ['off', 'Stopped'], interrupted: ['warn', 'Interrupted'] };

function runPill(status) {
  var p = RUN_PILL[status] || ['off', status || '?'];
  return '<span class="pill ' + p[0] + '">' + esc(p[1]) + '</span>';
}

function autoPill(a) {
  if (a.errors && a.errors.length) return '<span class="pill err">Needs fix</span>';
  if (a.pending_approval) return '<span class="pill warn">Approve?</span>';
  if (a.running) return '<span class="pill run">Running</span>';
  if (a.last_run) return runPill(a.last_run.status);
  return '<span class="pill off">Never run</span>';
}

function autoRefreshList() {
  return apiJson('GET', '/api/automations').then(function(d) {
    autoState.list = d.automations || [];
    autoState.modes = d.permission_modes || [];
    renderAutoBadge(autoState.list);
    if (currentView !== 'automations') return;
    document.getElementById('auto-dir').textContent = d.dir;
    document.getElementById('auto-dir').title = d.dir;
    renderAutoList();
    renderAutoEvents(d.events || []);
    if (autoState.selected) autoRefreshDetail(false);
  }).catch(function() {});
}

function renderAutoBadge(list) {
  var pending = list.filter(function(a) { return a.pending_approval; }).length;
  var running = list.filter(function(a) { return a.running; }).length;
  var b = document.getElementById('auto-badge');
  if (pending) { b.textContent = pending; b.className = 'vbadge show warn'; b.title = pending + ' awaiting approval'; }
  else if (running) { b.textContent = running; b.className = 'vbadge show run'; b.title = running + ' running'; }
  else { b.className = 'vbadge'; }
}

function renderAutoList() {
  var el = document.getElementById('auto-list');
  if (!autoState.list.length) {
    el.innerHTML = '<div class="auto-empty">No automations yet.<br>Describe one in the box above and Claude will set it up, ' +
      'or tell Claude in any terminal panel to <i>“do this in automation”</i>.</div>';
    return;
  }
  el.innerHTML = autoState.list.map(function(a) {
    var sub = ['<span>' + esc(autoSchedText(a.schedule)) + (a.schedule && !a.enabled ? ' (paused)' : '') + '</span>'];
    if (a.next_run) sub.push('<span>· next ' + esc(fmtWhen(a.next_run)) + '</span>');
    if (a.target && a.target.panel) sub.push('<span class="tag">→ ' + esc(a.target.panel) + '</span>');
    if (a.high_impact) sub.push('<span class="tag hi">high impact</span>');
    if (a.repo) sub.push('<span class="tag repo">' + esc(a.repo) + '</span>');
    return '<div class="auto-item' + (a.slug === autoState.selected ? ' selected' : '') + '" data-slug="' + esc(a.slug) + '">' +
      '<div class="ai-top"><span class="ai-name">' + esc(a.name) + '</span>' + autoPill(a) + '</div>' +
      '<div class="ai-sub">' + sub.join('') + '</div></div>';
  }).join('');
  el.querySelectorAll('.auto-item').forEach(function(item) {
    item.addEventListener('click', function() { autoSelect(item.getAttribute('data-slug')); });
  });
}

function renderAutoEvents(events) {
  var el = document.getElementById('auto-events');
  if (!events.length) { el.innerHTML = '<div>No activity since the server started.</div>'; return; }
  el.innerHTML = events.slice().reverse().slice(0, 15).map(function(ev) {
    return '<div title="' + esc(ev.detail) + '">' + esc(new Date(ev.t * 1000).toLocaleTimeString()) +
      ' <b>' + esc(ev.kind.replace(/_/g, ' ')) + '</b> ' + esc(ev.slug) + '</div>';
  }).join('');
}

function autoSelect(slug) {
  if (autoState.dirty && autoState.selected !== slug && !confirm('Discard unsaved changes?')) return;
  autoState.selected = slug;
  autoState.dirty = false;
  autoState.run = null;
  renderAutoList();
  autoRefreshDetail(true);
}

function autoRefreshDetail(full) {
  var slug = autoState.selected;
  if (!slug) return;
  apiJson('GET', '/api/automations/' + encodeURIComponent(slug)).then(function(d) {
    if (autoState.selected !== slug) return;
    autoState.detail = d;
    if (full) renderAutoDetailForm(d);
    renderAutoDetailStatus(d);
    if (full && !autoState.run && d.runs.length) autoShowRun(slug, d.runs[0].id);
  }).catch(function(e) {
    if (full) document.getElementById('auto-detail').innerHTML =
      '<div class="auto-detail-empty">Could not load automation: ' + esc(e.message) + '</div>';
    autoState.selected = null;
  });
}

function _opt(value, label, cur) {
  return '<option value="' + esc(value) + '"' + (value === cur ? ' selected' : '') + '>' + esc(label) + '</option>';
}

var PERM_LABELS = {
  bypassPermissions: 'Unattended (bypass permissions)',
  auto: 'Auto (classifier approves safe actions)',
  acceptEdits: 'Accept edits only',
  dontAsk: "Don't ask (deny anything not pre-approved)",
  plan: 'Plan only (read-only)',
};

function renderAutoDetailForm(d) {
  var c = d.config;
  var s = c.schedule || null;
  var schedType = !s ? 'manual' : (s.every_minutes ? 'every' : 'daily');
  var days = (s && s.days) || DAY_KEYS;
  var isPanel = c.target && typeof c.target === 'object';
  var panelNames = panels.map(function(p) { return p.name; });
  var models = ['claude-sonnet-5-5', 'claude-opus-5-5', 'claude-haiku-5-5', 'claude-fable-5-2', 'sonnet', 'opus', 'haiku'];

  var html =
    '<div class="ad-head">' +
      '<input id="af-name" value="' + esc(c.name || d.slug) + '" title="Automation name">' +
      '<span id="ad-pill"></span>' +
    '</div>' +
    '<div id="ad-banners"></div>' +
    '<div class="ad-grid">' +
      '<div class="ad-field wide"><label>Description</label>' +
        '<input type="text" id="af-description" value="' + esc(c.description || '') + '" placeholder="What it does, in a sentence"></div>' +
      '<div class="ad-field"><label>Schedule</label>' +
        '<select id="af-sched-type">' + _opt('manual', 'Manual only', schedType) + _opt('every', 'Every N minutes', schedType) +
        _opt('daily', 'At a time of day', schedType) + '</select>' +
        '<div id="af-sched-every" class="ad-inline" style="margin-top:6px"><input type="number" id="af-every" min="1" value="' +
          esc((s && s.every_minutes) || 60) + '"><span class="sub">minutes</span></div>' +
        '<div id="af-sched-daily" style="margin-top:6px"><input type="time" id="af-daily" value="' + esc((s && s.daily_at) || '09:00') + '">' +
          '<div class="ad-days">' + DAY_KEYS.map(function(k) {
            return '<label><input type="checkbox" class="af-day" value="' + k + '"' + (days.indexOf(k) >= 0 ? ' checked' : '') +
              '><span>' + _cap(k) + '</span></label>';
          }).join('') + '</div></div>' +
        '<label class="ad-toggle" style="margin-top:4px"><input type="checkbox" id="af-enabled"' + (c.enabled ? ' checked' : '') +
          '> Schedule enabled</label>' +
      '</div>' +
      '<div class="ad-field"><label>Runs in</label>' +
        '<select id="af-target-type">' + _opt('headless', 'Background (headless claude -p)', isPanel ? 'panel' : 'headless') +
          _opt('panel', 'An open terminal panel', isPanel ? 'panel' : 'headless') + '</select>' +
        '<div id="af-target-panel" style="margin-top:6px"><input type="text" id="af-panel" list="af-panel-names" placeholder="Panel name" value="' +
          esc(isPanel ? c.target.panel : '') + '"><datalist id="af-panel-names">' +
          panelNames.map(function(n) { return '<option value="' + esc(n) + '">'; }).join('') + '</datalist>' +
          '<div class="sub">Queued into that panel and typed in when it is idle.</div></div>' +
      '</div>' +
      '<div class="ad-field"><label>Permissions</label>' +
        '<select id="af-permission_mode">' + (autoState.modes.length ? autoState.modes : Object.keys(PERM_LABELS)).map(function(m) {
          return _opt(m, PERM_LABELS[m] || m, c.permission_mode); }).join('') + '</select>' +
        '<label class="ad-toggle" style="margin-top:4px" title="Scheduled runs wait for your approval instead of running on their own">' +
          '<input type="checkbox" id="af-high_impact"' + (c.high_impact ? ' checked' : '') + '> High impact: approve each scheduled run</label>' +
      '</div>' +
      '<div class="ad-field wide"><label>Working directory</label>' +
        '<input type="text" id="af-cwd" value="' + esc(c.cwd || '.') + '">' +
        '<div class="sub" id="af-cwd-resolved">' + esc(d.resolved_cwd) + '</div></div>' +
      '<div class="ad-field"><label>Model</label>' +
        '<input type="text" id="af-model" list="af-models" value="' + esc(c.model || 'sonnet') + '"><datalist id="af-models">' +
        models.map(function(m) { return '<option value="' + m + '">'; }).join('') + '</datalist></div>' +
      '<div class="ad-field"><label>Timeout (minutes)</label>' +
        '<input type="number" id="af-timeout_minutes" min="1" value="' + esc(c.timeout_minutes || 30) + '"></div>' +
    '</div>' +
    '<div class="ad-field"><label>Prompt <span style="font-weight:400;color:var(--text-dim)">— prompt.md, what Claude does on every run</span></label>' +
      '<textarea id="af-prompt" spellcheck="false">' + esc(c.prompt || '') + '</textarea></div>' +
    '<div class="ad-actions">' +
      '<button class="abtn primary" id="ad-run-btn" onclick="autoRunNow()">▶ Run now</button>' +
      '<button class="abtn" id="ad-save-btn" onclick="autoSave()">Save</button>' +
      '<span class="dirty" id="ad-dirty"></span>' +
      '<span class="grow"></span>' +
      '<button class="abtn danger" onclick="autoDelete()">Delete</button>' +
    '</div>' +
    '<div class="ad-section-lbl">Runs</div>' +
    '<div id="ad-runs"></div>' +
    '<div id="ad-run-view"></div>' +
    '<div class="sub" style="margin-top:10px;font-size:11px;color:var(--text-dim)">Files: <code>' + esc(d.path) + '</code></div>';

  var el = document.getElementById('auto-detail');
  el.innerHTML = html;
  el.querySelectorAll('input, select, textarea').forEach(function(inp) {
    inp.addEventListener('input', autoMarkDirty);
    inp.addEventListener('change', autoMarkDirty);
  });
  document.getElementById('af-sched-type').addEventListener('change', autoSyncFormVisibility);
  document.getElementById('af-target-type').addEventListener('change', autoSyncFormVisibility);
  autoSyncFormVisibility();
  autoState.dirty = false;
  autoUpdateDirty();
}

function autoSyncFormVisibility() {
  var st = document.getElementById('af-sched-type').value;
  document.getElementById('af-sched-every').style.display = st === 'every' ? 'flex' : 'none';
  document.getElementById('af-sched-daily').style.display = st === 'daily' ? 'block' : 'none';
  var tt = document.getElementById('af-target-type').value;
  document.getElementById('af-target-panel').style.display = tt === 'panel' ? 'block' : 'none';
  document.getElementById('af-cwd').disabled = tt === 'panel';
}

function autoMarkDirty() { autoState.dirty = true; autoUpdateDirty(); }

function autoUpdateDirty() {
  var el = document.getElementById('ad-dirty');
  if (el) el.textContent = autoState.dirty ? 'Unsaved changes' : '';
  var sb = document.getElementById('ad-save-btn');
  if (sb) sb.classList.toggle('primary', autoState.dirty);
}

function renderAutoDetailStatus(d) {
  var pill = document.getElementById('ad-pill');
  if (!pill) return;
  pill.innerHTML = autoPill(d);
  var banners = '';
  if (d.pending_approval) {
    banners += '<div class="ad-banner warn"><span class="msg">⚠ A scheduled run is waiting for approval (since ' +
      esc(fmtStamp(d.pending_approval.since)) + '). This automation is marked high impact.</span>' +
      '<button class="abtn small" onclick="autoSkip()">Skip</button>' +
      '<button class="abtn small primary" onclick="autoApprove()">Approve &amp; run</button></div>';
  }
  if (d.errors && d.errors.length) {
    banners += '<div class="ad-banner err"><b>Fix before it can run:</b><ul>' +
      d.errors.map(function(e) { return '<li>' + esc(e) + '</li>'; }).join('') + '</ul></div>';
  }
  document.getElementById('ad-banners').innerHTML = banners;
  var runBtn = document.getElementById('ad-run-btn');
  if (runBtn) runBtn.disabled = !!d.running;

  var runs = d.runs || [];
  var rEl = document.getElementById('ad-runs');
  if (!runs.length) {
    rEl.innerHTML = '<div class="q-empty">No runs yet' + (d.next_run ? ' — next scheduled ' + esc(fmtWhen(d.next_run)) : '') + '.</div>';
  } else {
    var sel = autoState.run && autoState.run.slug === d.slug ? autoState.run.id : null;
    rEl.innerHTML = '<table class="runs-table"><thead><tr><th>Status</th><th>Started</th><th>Trigger</th><th>Duration</th><th>Cost</th></tr></thead><tbody>' +
      runs.slice(0, 12).map(function(r) {
        return '<tr class="run-row' + (r.id === sel ? ' sel' : '') + '" data-run="' + esc(r.id) + '">' +
          '<td>' + runPill(r.status) + '</td><td>' + esc(fmtStamp(r.started)) + '</td><td>' + esc(r.trigger) + '</td>' +
          '<td>' + esc(fmtDur(r)) + '</td><td>' + (typeof r.cost_usd === 'number' ? '$' + r.cost_usd.toFixed(3) : '—') + '</td></tr>';
      }).join('') + '</tbody></table>' +
      (d.next_run ? '<div class="sub" style="font-size:11px;color:var(--text-dim);margin:-4px 0 10px">Next scheduled run ' +
        esc(fmtStamp(d.next_run)) + ' (' + esc(fmtWhen(d.next_run)) + ')</div>' : '');
    rEl.querySelectorAll('.run-row').forEach(function(tr) {
      tr.addEventListener('click', function() { autoShowRun(d.slug, tr.getAttribute('data-run')); });
    });
  }
}

function autoCollectForm() {
  function v(id) { var el = document.getElementById(id); return el ? el.value : ''; }
  var st = v('af-sched-type'), schedule = null;
  if (st === 'every') schedule = { every_minutes: Math.max(1, parseInt(v('af-every'), 10) || 60) };
  if (st === 'daily') {
    var days = [];
    document.querySelectorAll('.af-day:checked').forEach(function(cb) { days.push(cb.value); });
    schedule = { daily_at: v('af-daily') || '09:00' };
    if (days.length && days.length < 7) schedule.days = days;
  }
  return {
    name: v('af-name').trim(),
    description: v('af-description').trim(),
    enabled: document.getElementById('af-enabled').checked,
    schedule: schedule,
    target: v('af-target-type') === 'panel' ? { panel: v('af-panel').trim() } : 'headless',
    cwd: v('af-cwd').trim() || '.',
    model: v('af-model').trim() || 'sonnet',
    permission_mode: v('af-permission_mode'),
    high_impact: document.getElementById('af-high_impact').checked,
    timeout_minutes: Math.max(1, parseFloat(v('af-timeout_minutes')) || 30),
    prompt: document.getElementById('af-prompt').value,
  };
}

function autoSave() {
  var slug = autoState.selected;
  if (!slug) return Promise.resolve();
  return apiJson('PUT', '/api/automations/' + encodeURIComponent(slug), autoCollectForm()).then(function() {
    autoState.dirty = false;
    autoUpdateDirty();
    return autoRefreshList().then(function() { autoRefreshDetail(true); });
  }).catch(function(e) { alert('Save failed: ' + e.message); throw e; });
}

function autoRunNow() {
  var slug = autoState.selected;
  if (!slug) return;
  var go = function() {
    return apiJson('POST', '/api/automations/' + encodeURIComponent(slug) + '/run').then(function(meta) {
      autoShowRun(slug, meta.id);
      autoRefreshList();
    }).catch(function(e) { alert('Could not start: ' + e.message); });
  };
  (autoState.dirty ? autoSave() : Promise.resolve()).then(go, function() {});
}

function autoApprove() {
  var slug = autoState.selected;
  apiJson('POST', '/api/automations/' + encodeURIComponent(slug) + '/approve').then(function(meta) {
    autoShowRun(slug, meta.id); autoRefreshList();
  }).catch(function(e) { alert(e.message); });
}

function autoSkip() {
  apiJson('POST', '/api/automations/' + encodeURIComponent(autoState.selected) + '/skip').then(autoRefreshList);
}

function autoDelete() {
  var slug = autoState.selected;
  if (!slug || !confirm('Delete automation "' + slug + '" and all of its run logs? This removes automations/' + slug + '/.')) return;
  apiJson('DELETE', '/api/automations/' + encodeURIComponent(slug)).then(function() {
    autoState.selected = null; autoState.dirty = false; autoState.run = null;
    document.getElementById('auto-detail').innerHTML = autoEmptyDetail();
    autoRefreshList();
  }).catch(function(e) { alert(e.message); });
}

function autoNewBlank() {
  var name = prompt('Name for the new automation:');
  if (!name || !name.trim()) return;
  apiJson('POST', '/api/automations', { name: name.trim() }).then(function(d) {
    return autoRefreshList().then(function() { autoSelect(d.slug); });
  }).catch(function(e) { alert(e.message); });
}

function autoEmptyDetail() {
  return '<div class="auto-detail-empty"><b>Pick an automation</b>' +
    '<span>Its settings, prompt, and run history show up here.</span></div>';
}

function syncSchedules() {
  var btn = document.getElementById('auto-sync-btn');
  btn.disabled = true;
  btn.textContent = 'Syncing…';
  apiJson('POST', '/api/automations/sync-schedules').then(function(d) {
    btn.disabled = false;
    btn.innerHTML = '&#x1F5D3; Sync';
    if (d.ok) {
      alert('Schedules synced!\n\n' + (d.output || 'Done.'));
    } else {
      alert('Sync result:\n\n' + (d.output || d.detail || 'Unknown error'));
    }
  }).catch(function(e) {
    btn.disabled = false;
    btn.innerHTML = '&#x1F5D3; Sync';
    alert('Sync failed: ' + e.message);
  });
}

// ── Live log tailing (used for runs and builder) ──────────────────────────────

function startTail(key, slug, runId, preEl, onMeta) {
  stopTail(key);
  var offset = 0;
  var tick = function() {
    apiJson('GET', '/api/automations/' + encodeURIComponent(slug) + '/runs/' + runId + '?offset=' + offset).then(function(d) {
      if (!preEl.isConnected) return;
      if (d.log) {
        var atBottom = preEl.scrollTop + preEl.clientHeight >= preEl.scrollHeight - 20;
        preEl.textContent += d.log;
        if (atBottom) preEl.scrollTop = preEl.scrollHeight;
      }
      offset = d.offset;
      if (onMeta) onMeta(d.meta);
      if (d.meta.status === 'running') autoState.tails[key] = setTimeout(tick, 1500);
      else delete autoState.tails[key];
    }).catch(function() { autoState.tails[key] = setTimeout(tick, 4000); });
  };
  tick();
}

function stopTail(key) {
  if (autoState.tails[key]) { clearTimeout(autoState.tails[key]); delete autoState.tails[key]; }
}

function autoShowRun(slug, runId) {
  autoState.run = { slug: slug, id: runId };
  document.querySelectorAll('#ad-runs .run-row').forEach(function(tr) {
    tr.classList.toggle('sel', tr.getAttribute('data-run') === runId);
  });
  var box = document.getElementById('ad-run-view');
  if (!box) return;
  box.innerHTML = '<div class="run-view"><div class="run-view-hdr"><span id="rv-pill"></span><span class="grow" id="rv-info"></span>' +
    '<span id="rv-actions"></span></div><pre class="log-pre" id="rv-log"></pre><div id="rv-result"></div></div>';
  var wasRunning = false;
  startTail('run', slug, runId, document.getElementById('rv-log'), function(m) {
    var pill = document.getElementById('rv-pill');
    if (!pill) return;
    pill.innerHTML = runPill(m.status);
    document.getElementById('rv-info').textContent = fmtStamp(m.started) + ' · ' + m.trigger + ' · ' +
      (m.permission_mode || '') + ' · ' + fmtDur(m) + (typeof m.cost_usd === 'number' ? ' · $' + m.cost_usd.toFixed(3) : '');
    document.getElementById('rv-actions').innerHTML = m.status === 'running'
      ? '<button class="abtn small danger" onclick="autoStopRun(\'' + esc(slug) + '\',\'' + esc(runId) + '\')">■ Stop</button>' : '';
    document.getElementById('rv-result').innerHTML = m.result
      ? '<div class="run-result"><b>Result</b>\n' + esc(m.result) + '</div>' : '';
    if (m.status === 'running') wasRunning = true;
    else if (wasRunning) { wasRunning = false; autoRefreshList(); }
  });
}

function autoStopRun(slug, runId) {
  apiJson('POST', '/api/automations/' + encodeURIComponent(slug) + '/runs/' + runId + '/stop').catch(function(e) { alert(e.message); });
}

// ── Builder: "ask Claude to automate X" ───────────────────────────────────────

function submitAutomationRequest() {
  var input = document.getElementById('auto-request');
  var text = (input.value || '').trim();
  if (!text) { input.focus(); return; }
  var btn = document.getElementById('auto-build-btn');
  btn.disabled = true;
  apiJson('POST', '/api/automations/build', { request: text }).then(function(meta) {
    input.value = '';
    showBuild(meta);
  }).catch(function(e) { alert('Could not start: ' + e.message); })
    .finally(function() { btn.disabled = false; });
}

function autoLoadLatestBuild() {
  if (autoState.buildId) return;
  apiJson('GET', '/api/automations/builds').then(function(d) {
    var last = (d.runs || [])[0];
    if (last && (last.status === 'running' || (Date.now() / 1000 - (last.finished || 0)) < 1800)) showBuild(last);
  }).catch(function() {});
}

function showBuild(meta) {
  autoState.buildId = meta.id;
  var box = document.getElementById('auto-build-status');
  box.innerHTML = '<div class="build-box">' +
    '<div class="build-box-hdr"><span id="bb-pill"></span><span class="req" title="' + esc(meta.request || '') + '">' + esc(meta.request || '') + '</span>' +
    '<button class="abtn small" id="bb-toggle" onclick="toggleBuildLog()">Show log</button>' +
    '<button class="abtn small" onclick="dismissBuild()" title="Hide">×</button></div>' +
    '<pre class="log-pre" id="bb-log" style="display:none;max-height:200px"></pre>' +
    '<div id="bb-result"></div><div class="build-created" id="bb-created"></div></div>';
  var wasRunning = false;
  startTail('build', '_builder', meta.id, document.getElementById('bb-log'), function(m) {
    var pill = document.getElementById('bb-pill');
    if (!pill) return;
    pill.innerHTML = m.status === 'running' ? '<span class="pill run">Claude is building…</span>' : runPill(m.status);
    document.getElementById('bb-result').innerHTML = m.result ? '<div class="build-result">' + esc(m.result) + '</div>' : '';
    document.getElementById('bb-created').innerHTML = (m.created || []).map(function(s) {
      return '<button class="abtn small primary" onclick="autoSelect(\'' + esc(s) + '\')">Open ' + esc(s) + ' →</button>';
    }).join('');
    if (m.status === 'running') wasRunning = true;
    else if (wasRunning) {
      wasRunning = false;
      autoRefreshList().then(function() {
        if (m.created && m.created.length === 1) autoSelect(m.created[0]);
      });
    }
  });
}

function toggleBuildLog() {
  var pre = document.getElementById('bb-log');
  var show = pre.style.display === 'none';
  pre.style.display = show ? 'block' : 'none';
  document.getElementById('bb-toggle').textContent = show ? 'Hide log' : 'Show log';
  if (show) pre.scrollTop = pre.scrollHeight;
}

function dismissBuild() {
  stopTail('build');
  document.getElementById('auto-build-status').innerHTML = '';
}

document.getElementById('auto-request').addEventListener('keydown', function(e) {
  if (e.key === 'Enter' && e.ctrlKey) { e.preventDefault(); submitAutomationRequest(); }
});
document.getElementById('auto-detail').innerHTML = autoEmptyDetail();

// Poll: fast while the Automations view is open, slowly in the background for the tab badge
setInterval(function() { if (currentView === 'automations') autoRefreshList(); }, 4000);
setInterval(function() { if (currentView !== 'automations') autoRefreshList(); }, 15000);
autoRefreshList();
try { if (localStorage.getItem('mcView') === 'automations') showView('automations'); } catch(e) {}
</script>
</body>
</html>"""


if __name__ == "__main__":
    import webbrowser

    if not CLAUDE_CLI:
        print("ERROR: claude CLI not found. Is Claude Code installed?")
        sys.exit(1)

    port = 8765
    if "--port" in sys.argv:
        port = int(sys.argv[sys.argv.index("--port") + 1])

    print(f"Starting Multi-Claude Terminal at http://localhost:{port}")
    print("Each panel is a full interactive Claude terminal.")
    print()
    if "--no-browser" not in sys.argv:
        webbrowser.open(f"http://localhost:{port}")
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
