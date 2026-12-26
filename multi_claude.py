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
import secrets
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
from fastapi.staticfiles import StaticFiles
try:
    from winpty import PtyProcess  # Windows (pywinpty)
except ImportError:  # macOS / Linux: same calls through ptyprocess
    import ptyprocess

    class PtyProcess:  # noqa: D101 - adapter, see below
        """Gives ptyprocess the small str-based API the app uses from pywinpty."""

        def __init__(self, proc):
            self._p = proc

        @classmethod
        def spawn(cls, argv, cwd=None, env=None, dimensions=(24, 80)):
            return cls(ptyprocess.PtyProcess.spawn(argv, cwd=cwd, env=env, dimensions=dimensions))

        def read(self, size=4096):
            return self._p.read(size)  # bytes; raises EOFError at the end

        def write(self, data):
            self._p.write(data.encode("utf-8") if isinstance(data, str) else data)

        def setwinsize(self, rows, cols):
            self._p.setwinsize(rows, cols)

        def isalive(self):
            return self._p.isalive()

        def terminate(self):
            self._p.terminate(force=True)

import token_usage
import automation_engine
from origin_guard import OriginGuard

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
log = logging.getLogger("multi_claude")


@contextlib.asynccontextmanager
async def _lifespan(_app):
    _prune_pastes()
    _warn_git_identity()
    tasks = [asyncio.create_task(automation_engine.scheduler_loop()),
             asyncio.create_task(_queue_pump())]
    try:
        yield
    finally:
        for t in tasks:
            t.cancel()


app = FastAPI(lifespan=_lifespan)
STATIC_DIR = Path(__file__).resolve().parent / "static"
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
# Only this app's own localhost page may use the API or open a terminal (see origin_guard.py).
app.add_middleware(OriginGuard)
app.include_router(automation_engine.router)

CLAUDE_CLI = shutil.which("claude")
# Per-run secret the page sends with calls that write into a terminal or to disk, so a
# stray local program can't use them without first loading the page (see origin_guard.py).
API_TOKEN = secrets.token_urlsafe(24)


def _require_token(request: Request) -> None:
    if not secrets.compare_digest(request.headers.get("x-mc-token", ""), API_TOKEN):
        raise HTTPException(status_code=403, detail="Missing or wrong API token")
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
        for pid, info in _active_ptys.items():  # noqa: B007 (pid is used after the loop)
            if info.get("name", "").strip().lower() == name.strip().lower():
                pty_proc = info.get("pty")
                if pty_proc and pty_proc.isalive():
                    break
        else:
            return None
    _enqueue(pid, text, "automation:" + source)
    return pid


automation_engine.configure(CLAUDE_CLI, enqueue_for_panel_name, _require_token)


@app.get("/api/queues")
async def get_queues():
    with _state_lock:
        ids = list(_active_ptys)
        out = {pid: {"items": list(_panel_queues.get(pid, ())), "state": _queue_state(pid)} for pid in ids}
    return {"queues": out}


@app.post("/api/panels/{panel_id}/queue")
async def queue_add(panel_id: str, request: Request):
    _require_token(request)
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
async def queue_clear(panel_id: str, request: Request, item_id: str = ""):
    _require_token(request)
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
    page = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    return HTMLResponse(page.replace("__MC_TOKEN__", API_TOKEN),
                        headers={"Cache-Control": "no-store"})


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


INJECT_MAX_CHARS = 100_000


@app.post("/api/panels/{panel_id}/inject")
async def inject_text(panel_id: str, request: Request):
    """Write text directly into a panel's PTY stdin (types it as user input)."""
    _require_token(request)
    body = await request.json()
    text = body.get("text", "")
    if not text:
        raise HTTPException(status_code=400, detail="text required")
    if len(text) > INJECT_MAX_CHARS:
        raise HTTPException(status_code=413, detail="text too large")
    with _state_lock:
        info = _active_ptys.get(panel_id)
    if not info:
        raise HTTPException(status_code=404, detail="Panel not found")
    pty_proc = info.get("pty")
    if not pty_proc or not pty_proc.isalive():
        raise HTTPException(status_code=410, detail="PTY not alive")
    pty_proc.write(text)
    return {"ok": True}


_trust_lock = threading.Lock()


def trust_folder(folder: str) -> None:
    """Mark a folder as trusted in ~/.claude.json so Claude skips the trust prompt.

    Claude Code writes this file too. So the new version goes to a temp file first, and
    just before swapping it in the file is read again: if Claude changed it meanwhile,
    the edit starts over from Claude's version instead of overwriting it.
    """
    cfg_path = Path.home() / ".claude.json"
    tmp = cfg_path.with_name(cfg_path.name + ".mc-tmp")
    # Claude keys projects by path with forward slashes on Windows
    key = folder.replace("\\", "/")
    try:
        with _trust_lock:
            try:
                for attempt in range(5):
                    if attempt:
                        time.sleep(0.1)
                    before = cfg_path.read_bytes() if cfg_path.exists() else None
                    try:
                        cfg = json.loads(before) if before is not None else {}
                    except ValueError:
                        continue  # empty or half-written: Claude may be writing it right now
                    if not isinstance(cfg, dict):
                        raise ValueError("~/.claude.json does not hold an object")
                    projects = cfg.setdefault("projects", {})
                    entry = projects.get(key)
                    if entry is None:
                        entry = projects.get(folder)
                    if entry is None:
                        entry = projects[key] = {}
                    if entry.get("hasTrustDialogAccepted") is True:
                        return
                    entry["hasTrustDialogAccepted"] = True
                    tmp.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
                    now = cfg_path.read_bytes() if cfg_path.exists() else None
                    if now != before:
                        continue  # changed since we read it: redo from the new version
                    os.replace(tmp, cfg_path)
                    return
                log.warning("could not pre-trust %s: ~/.claude.json kept changing or could not be read", folder)
            finally:
                with contextlib.suppress(OSError):
                    tmp.unlink(missing_ok=True)
    except Exception as e:  # never block a session over this
        log.warning("could not pre-trust %s: %s", folder, e)


PASTE_DIR = Path(os.environ.get("TEMP") or "/tmp") / "multi-claude-pastes"
PASTE_MAX_BYTES = 25 * 1024 * 1024
_IMAGE_EXTS = {
    "image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif",
    "image/webp": ".webp", "image/bmp": ".bmp",
}


def _prune_pastes(max_age_days: int = 7) -> None:
    """Delete pasted images older than a week so the temp folder doesn't fill up."""
    cutoff = time.time() - max_age_days * 86400
    try:
        for f in PASTE_DIR.glob("paste-*"):
            if f.stat().st_mtime < cutoff:
                f.unlink()
    except OSError:
        pass


@app.post("/api/panels/{panel_id}/paste-image")
async def paste_image(panel_id: str, request: Request):
    """Save a pasted/dropped image and type its file path into the panel's PTY.

    Claude Code reads images referenced by path, and the browser terminal cannot
    forward clipboard images itself. The path goes in as a bracketed paste with
    no Enter, so the user can add text before sending.
    """
    _require_token(request)
    ctype = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    ext = _IMAGE_EXTS.get(ctype)
    if not ext:
        raise HTTPException(status_code=415, detail="Unsupported image type")
    data = await request.body()
    if not data:
        raise HTTPException(status_code=400, detail="empty image")
    if len(data) > PASTE_MAX_BYTES:
        raise HTTPException(status_code=413, detail="image too large")
    with _state_lock:
        info = _active_ptys.get(panel_id)
    if not info:
        raise HTTPException(status_code=404, detail="Panel not found")
    pty_proc = info.get("pty")
    if not pty_proc or not pty_proc.isalive():
        raise HTTPException(status_code=410, detail="PTY not alive")
    PASTE_DIR.mkdir(parents=True, exist_ok=True)
    dest = PASTE_DIR / f"paste-{time.strftime('%Y%m%d-%H%M%S')}-{os.urandom(3).hex()}{ext}"
    dest.write_bytes(data)
    pty_proc.write("\x1b[200~" + str(dest) + " \x1b[201~")
    return {"ok": True, "path": str(dest)}


@app.post("/restart")
async def restart_server(request: Request):
    """Pull from git then restart the entire application process."""
    _require_token(request)
    async def _do_restart():
        await asyncio.sleep(0.5)
        repo_dir = str(Path(__file__).parent)
        try:
            proc = await asyncio.create_subprocess_exec(
                "git", "-C", repo_dir, "pull", "--ff-only",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
            if proc.returncode != 0:  # restart anyway, but say why the pull did not happen
                log.warning("git pull before restart failed: %s", out.decode(errors="replace").strip())
        except Exception as exc:
            log.warning("git pull before restart failed: %s", exc)
        _git_sync_cache["ts"] = 0  # invalidate cache after pull
        argv = sys.argv[:]
        argv[0] = str(Path(__file__).resolve())  # absolute: a relative path breaks if the cwd changed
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


def _warn_git_identity() -> None:
    """Commits fail without a git name and email; say so up front instead of mid-task."""
    try:
        import subprocess
        missing = [k for k in ("user.name", "user.email")
                   if not subprocess.run(["git", "config", k], capture_output=True, text=True,
                                         timeout=5).stdout.strip()]
    except Exception:
        return
    if missing:
        log.warning("git has no %s set, so commits made in panels will fail. Fix: "
                    'git config --global user.name "Your Name"; '
                    'git config --global user.email "you@example.com"', " or ".join(missing))


_git_sync_cache: dict = {"ts": 0.0, "data": None}
GIT_REPO_DIR = Path(__file__).parent
_GIT_SYNC_TTL = 120  # seconds


@app.get("/git-status")
async def git_sync_status(force: bool = False):
    """Return how many commits local is ahead/behind the remote tracking branch."""
    now = time.time()
    if not force and now - _git_sync_cache["ts"] < _GIT_SYNC_TTL and _git_sync_cache["data"]:
        return _git_sync_cache["data"]

    repo_dir = str(GIT_REPO_DIR)

    async def _run(*cmd):
        p = await asyncio.create_subprocess_exec(
            *cmd, cwd=repo_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(p.communicate(), timeout=15)
        return out.decode(errors="replace").strip(), err.decode(errors="replace").strip(), p.returncode

    def _fail(msg):
        return {"behind": 0, "ahead": 0, "synced": None, "error": msg}

    try:
        # No upstream branch means there is nothing to compare with: never report "synced"
        _, _, rc = await _run("git", "-C", repo_dir, "rev-parse", "--abbrev-ref", "@{u}")
        if rc != 0:
            result = _fail("No upstream branch is set for this branch (git branch -u origin/<branch>).")
        else:
            _, ferr, frc = await _run("git", "-C", repo_dir, "fetch", "--quiet")
            if frc != 0:
                result = _fail("git fetch failed: " + (ferr or "unknown error"))
            else:
                behind_out, berr, brc = await _run("git", "-C", repo_dir, "rev-list", "HEAD..@{u}", "--count")
                ahead_out, aerr, arc = await _run("git", "-C", repo_dir, "rev-list", "@{u}..HEAD", "--count")
                if brc != 0 or arc != 0 or not behind_out.isdigit() or not ahead_out.isdigit():
                    result = _fail("Could not compare with the remote: " + (berr or aerr or "unexpected git output"))
                else:
                    behind, ahead = int(behind_out), int(ahead_out)
                    result = {"behind": behind, "ahead": ahead, "synced": behind == 0 and ahead == 0, "error": None}
    except Exception as exc:
        result = _fail(str(exc) or type(exc).__name__)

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
    # A panel that reconnects (or the page reloading) picks its conversation back up.
    resume_sid = init.get("resume_session")
    own_session_flags = ("--resume", "-r", "--continue", "-c", "--session-id")
    if (isinstance(resume_sid, str) and resume_sid
            and not any(f.split("=")[0] in own_session_flags for f in extra_flags)):
        extra_flags = extra_flags + token_usage.resume_flags(resume_sid)[0]
    sid_flags, session_id = token_usage.session_flags(extra_flags)
    cmd = [CLAUDE_CLI, "--model", model] + extra_flags + sid_flags
    # Teach the session how to create automations ("do this in automation")
    if "--append-system-prompt-file" not in extra_flags and "--append-system-prompt" not in extra_flags:
        cmd += automation_engine.panel_spawn_flags()

    await asyncio.to_thread(trust_folder, resolved_dir)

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
    if session_id:
        await websocket.send_json({"type": "session", "session_id": session_id})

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
