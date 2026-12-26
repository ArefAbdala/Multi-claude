"""Automation engine for Multi-Claude Terminal.

Automations live in ./automations/<slug>/ :
    automation.json   config (name, schedule, model, permissions, target, ...)
    prompt.md         the task Claude performs on each run
    runs/             per-run logs + metadata          (git-ignored)
    .state.json       scheduler bookkeeping            (git-ignored)

See automations/README.md for the full format.

Runs are headless `claude -p` jobs (stream-json output, parsed into a readable
log), or — when `target` names a panel — prompts queued into a live terminal
panel. A background scheduler fires `every_minutes` / `daily_at` schedules;
automations flagged `high_impact` wait for approval in the UI instead of
running unattended.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Optional

from fastapi import APIRouter, Depends, HTTPException, Request

log = logging.getLogger("multi_claude.automation")

ROOT = Path(__file__).resolve().parent
AUTOMATIONS_DIR = ROOT / "automations"
README_PATH = AUTOMATIONS_DIR / "README.md"
BUILDER_SLUG = "_builder"
GENERATED_DIR = AUTOMATIONS_DIR / ".generated"
PANEL_INSTRUCTIONS_PATH = GENERATED_DIR / "panel_instructions.md"

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
SLUG_SEP = "--"   # separates repo-prefix from slug in compound slugs (e.g. asme-b31--check-standards)
PERMISSION_MODES = ["bypassPermissions", "auto", "acceptEdits", "dontAsk", "plan"]
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
SCHEDULER_TICK_SECONDS = 15
MAX_RUNS_KEPT = 50

DEFAULTS = {
    "name": "",
    "description": "",
    "enabled": True,
    "cwd": ".",
    "model": "sonnet",
    "permission_mode": "bypassPermissions",
    "high_impact": False,
    "schedule": None,
    "target": "headless",
    "timeout_minutes": 30,
}

router = APIRouter()
_lock = threading.RLock()
_running: dict[str, dict] = {}       # run_id -> {"slug", "proc", "stop_reason"}
_events: list[dict] = []             # recent scheduler events (for the UI)
_claude_cli: Optional[str] = None
# Callback provided by multi_claude.py: (panel_name, text, source) -> panel_id | None
_panel_sender: Optional[Callable[[str, str, str], Optional[str]]] = None
# Callback provided by multi_claude.py: raises 403 unless the request carries this run's API token
_token_check: Optional[Callable[[Request], None]] = None


def configure(claude_cli: Optional[str], panel_sender, token_check=None) -> None:
    global _claude_cli, _panel_sender, _token_check
    _claude_cli = claude_cli
    _panel_sender = panel_sender
    _token_check = token_check
    AUTOMATIONS_DIR.mkdir(exist_ok=True)
    _write_panel_instructions()


def _event(kind: str, slug: str, detail: str = "") -> None:
    with _lock:
        _events.append({"t": time.time(), "kind": kind, "slug": slug, "detail": detail})
        del _events[:-100]
    log.info("[automation:%s] %s %s", kind, slug, detail)


def require_token(request: Request) -> None:
    """Routes that write files or start Claude need the page's API token (X-MC-Token).

    Fails closed: with no checker configured, every such request is refused.
    """
    if _token_check is None:
        raise HTTPException(status_code=403, detail="Missing or wrong API token")
    _token_check(request)


TOKEN = [Depends(require_token)]


# ── Config / state files ──────────────────────────────────────────────────────

def _repo_prefix(repo_name: str) -> str:
    """Convert a repo folder name to a valid slug prefix (e.g. 'ASME-B31' → 'asme-b31')."""
    return re.sub(r"[^a-z0-9]+", "-", repo_name.lower()).strip("-")[:30] or "ext"


def _external_repo_dirs() -> list[Path]:
    """Find sibling repo directories (next to Multi-Claude) that contain an automations/ folder."""
    parent = ROOT.parent
    if not parent.exists():
        return []
    return sorted(
        d for d in parent.iterdir()
        if d.is_dir() and d != ROOT and (d / "automations").is_dir()
    )


def _slug_dir(slug: str) -> Path:
    if slug == BUILDER_SLUG:
        return AUTOMATIONS_DIR / slug
    if not SLUG_RE.match(slug):
        raise HTTPException(status_code=400, detail="Invalid automation id")
    if SLUG_SEP in slug:
        prefix, _, inner = slug.partition(SLUG_SEP)
        if not SLUG_RE.match(inner):
            raise HTTPException(status_code=400, detail="Invalid automation id")
        for repo_dir in _external_repo_dirs():
            if _repo_prefix(repo_dir.name) == prefix:
                return repo_dir / "automations" / inner
        raise HTTPException(status_code=404, detail=f"External repo '{prefix}' not found")
    return AUTOMATIONS_DIR / slug


def _slug_base(slug: str) -> Path:
    """Return the repo root for a slug — used to resolve relative cwd paths."""
    if SLUG_SEP in slug:
        prefix = slug.split(SLUG_SEP)[0]
        for repo_dir in _external_repo_dirs():
            if _repo_prefix(repo_dir.name) == prefix:
                return repo_dir
    return ROOT


def _slug_repo_display(slug: str) -> Optional[str]:
    """Return a human-readable repo name for external slugs, None for home slugs."""
    if SLUG_SEP not in slug:
        return None
    prefix = slug.split(SLUG_SEP)[0]
    for repo_dir in _external_repo_dirs():
        if _repo_prefix(repo_dir.name) == prefix:
            return repo_dir.name
    return prefix


def slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60] or "automation"
    base, n = s, 2
    while (AUTOMATIONS_DIR / s).exists():
        s = f"{base}-{n}"
        n += 1
    return s


def list_slugs() -> list[str]:
    slugs = []
    if AUTOMATIONS_DIR.exists():
        slugs += sorted(
            d.name for d in AUTOMATIONS_DIR.iterdir()
            if d.is_dir() and SLUG_RE.match(d.name) and (d / "automation.json").exists()
        )
    for repo_dir in _external_repo_dirs():
        prefix = _repo_prefix(repo_dir.name)
        ext_dir = repo_dir / "automations"
        for d in sorted(ext_dir.iterdir()):
            if d.is_dir() and SLUG_RE.match(d.name) and (d / "automation.json").exists():
                compound = f"{prefix}{SLUG_SEP}{d.name}"
                if SLUG_RE.match(compound):
                    slugs.append(compound)
    return slugs


def _resolve_cwd(cwd: str, base: Optional[Path] = None) -> Path:
    p = Path(os.path.expandvars(os.path.expanduser(cwd or ".")))
    if not p.is_absolute():
        p = (base or ROOT) / p
    return p.resolve()


def _is_int(v) -> bool:
    """An integer, not a bool: Python counts True/False as the ints 1/0."""
    return isinstance(v, int) and not isinstance(v, bool)


def _is_positive_number(v) -> bool:
    """A finite number above zero, not a bool (JSON true/false, NaN and Infinity are rejected)."""
    return (isinstance(v, (int, float)) and not isinstance(v, bool)
            and math.isfinite(v) and v > 0)


def _validate(cfg: dict) -> list[str]:
    errs = []
    if not str(cfg.get("prompt", "")).strip():
        errs.append("prompt is empty (write it in prompt.md)")
    if cfg.get("permission_mode") not in PERMISSION_MODES:
        errs.append(f"permission_mode must be one of {PERMISSION_MODES}")
    sched = cfg.get("schedule")
    if sched is not None:
        if not isinstance(sched, dict):
            errs.append("schedule must be null or an object")
        elif "every_minutes" in sched:
            v = sched["every_minutes"]
            if not _is_int(v) or v < 1:
                errs.append("schedule.every_minutes must be an integer >= 1")
        elif "daily_at" in sched:
            if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", str(sched["daily_at"])):
                errs.append("schedule.daily_at must be HH:MM (24h)")
            days = sched.get("days")
            if days is not None and (not isinstance(days, list) or any(d not in DAYS for d in days)):
                errs.append(f"schedule.days must be a list drawn from {DAYS}")
        else:
            errs.append("schedule needs every_minutes or daily_at")
    tgt = cfg.get("target")
    if tgt != "headless":
        if not (isinstance(tgt, dict) and isinstance(tgt.get("panel"), str) and tgt["panel"].strip()):
            errs.append('target must be "headless" or {"panel": "<panel name>"}')
    elif not _resolve_cwd(cfg.get("cwd", "."), cfg.get("_base")).is_dir():
        errs.append(f"cwd does not exist: {cfg.get('cwd')}")
    to = cfg.get("timeout_minutes")
    if not _is_positive_number(to):
        errs.append("timeout_minutes must be a positive number")
    return errs


def _loads_lenient(text: str):
    """json.loads, but tolerate unescaped Windows backslashes in paths, a common hand/LLM mistake."""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # Double any backslash that does not start a valid JSON escape (\\ \" \/ \b \f \n \r \t \u)
        return json.loads(re.sub(r'\\(?![\\"/bfnrtu])', r'\\\\', text))


def read_config(slug: str) -> dict:
    d = _slug_dir(slug)
    f = d / "automation.json"
    if not f.exists():
        raise HTTPException(status_code=404, detail="Automation not found")
    cfg = dict(DEFAULTS)
    cfg["name"] = slug
    cfg["_base"] = _slug_base(slug)   # used by _validate/_resolve_cwd; stripped before writing
    errors = []
    try:
        raw = _loads_lenient(f.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("automation.json must contain an object")
        cfg.update(raw)
        cfg["_base"] = _slug_base(slug)   # restore after update() might have clobbered it
    except Exception as e:
        errors.append(f"automation.json: {e}")
    pf = d / "prompt.md"
    if pf.exists():
        cfg["prompt"] = pf.read_text(encoding="utf-8")
    cfg.setdefault("prompt", "")
    cfg["slug"] = slug
    cfg["errors"] = errors + _validate(cfg)
    return cfg


def atomic_write_text(path: Path, text: str) -> None:
    """Write a file so a crash never leaves it half-written: temp file in the same folder, then os.replace."""
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def write_config(slug: str, cfg: dict) -> None:
    d = _slug_dir(slug)
    d.mkdir(parents=True, exist_ok=True)
    prompt = cfg.get("prompt", "")
    data = {k: cfg[k] for k in DEFAULTS if k in cfg}
    for k, v in cfg.items():           # keep unknown keys the user/Claude added
        if k not in data and k not in ("prompt", "slug", "errors", "_base"):
            data[k] = v
    atomic_write_text(d / "automation.json", json.dumps(data, indent=2) + "\n")
    atomic_write_text(d / "prompt.md", prompt if prompt.endswith("\n") or not prompt else prompt + "\n")


def _read_state(slug: str) -> dict:
    try:
        return json.loads((_slug_dir(slug) / ".state.json").read_text(encoding="utf-8"))
    except Exception:
        return {}


def _write_state(slug: str, state: dict) -> None:
    atomic_write_text(_slug_dir(slug) / ".state.json", json.dumps(state, indent=2))


# ── Runs ──────────────────────────────────────────────────────────────────────

def _runs_dir(slug: str) -> Path:
    return _slug_dir(slug) / "runs"


def _new_run_id() -> str:
    return dt.datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]


def _write_meta(slug: str, meta: dict) -> None:
    rd = _runs_dir(slug)
    rd.mkdir(parents=True, exist_ok=True)
    atomic_write_text(rd / f"{meta['id']}.json", json.dumps(meta, indent=2))


def read_meta(slug: str, run_id: str) -> dict:
    if not re.match(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{4}$", run_id):
        raise HTTPException(status_code=400, detail="Invalid run id")
    f = _runs_dir(slug) / f"{run_id}.json"
    if not f.exists():
        raise HTTPException(status_code=404, detail="Run not found")
    meta = json.loads(f.read_text(encoding="utf-8"))
    with _lock:
        if meta.get("status") == "running" and run_id not in _running:
            meta["status"] = "interrupted"     # server restarted mid-run
    return meta


def list_runs(slug: str, limit: int = 30) -> list[dict]:
    rd = _runs_dir(slug)
    if not rd.exists():
        return []
    out = []
    for f in sorted(rd.glob("*.json"), reverse=True)[:limit]:
        try:
            out.append(read_meta(slug, f.stem))
        except Exception:
            pass
    return out


def _prune_runs(slug: str) -> None:
    rd = _runs_dir(slug)
    metas = sorted(rd.glob("*.json"), reverse=True)
    for f in metas[MAX_RUNS_KEPT:]:
        for p in (f, f.with_suffix(".log")):
            try:
                p.unlink()
            except Exception:
                pass


def _lock_path(slug: str) -> Path:
    """Shared lock file used by both the server and run_automation.py."""
    try:
        return _slug_dir(slug) / ".running.lock"
    except HTTPException:
        return AUTOMATIONS_DIR / slug / ".running.lock"


def _pid_alive(pid) -> bool:
    """True when a process with this id is running.

    Not os.kill(pid, 0): on Windows signal 0 is CTRL_C_EVENT, so that call sends Ctrl+C
    instead of checking, and its error made a live run look stale. Windows asks the
    process for its exit code instead; other systems use the usual signal-0 probe.
    """
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED: it exists, we may not look
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True   # exists, owned by another user
    except OSError:
        return False
    return True


def acquire_lock(lock: Path, run_id: str) -> bool:
    """Take a run's lock file. False when a live process already holds it.

    The file is created with O_EXCL, so of two runs starting together only one wins.
    A lock left by a dead process is removed only by whoever holds the short-lived
    "<lock>.takeover" file, and only after reading it again as stale, so two runs
    can't both clear it and both start.
    """
    payload = json.dumps({"pid": os.getpid(), "run_id": run_id, "started": time.time()})
    for _ in range(5):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
            return True
        state = _lock_state(lock)
        if state == "live":
            return False
        if state == "missing":
            continue                                     # released meanwhile: try again
        takeover = lock.with_name(lock.name + ".takeover")
        started = _mtime(takeover)
        if started and time.time() - started > 30:      # left behind by a crash
            takeover.unlink(missing_ok=True)
        try:
            os.close(os.open(takeover, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
        except FileExistsError:
            return False                                 # another run is taking it over
        try:
            # Only a takeover holder removes a lock, so a lock read as stale now stays that file
            # until we remove it; a missing or live one is left alone.
            state = _lock_state(lock)
            if state == "live":
                return False
            if state == "stale":
                lock.unlink(missing_ok=True)
        finally:
            takeover.unlink(missing_ok=True)
    return False


def _lock_state(lock: Path) -> str:
    """"live" while its process runs (or for a few seconds while it is being written), else "stale" or "missing"."""
    try:
        held = json.loads(lock.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return "missing"
    except Exception:  # half-written by a run that is starting, or corrupt
        return "live" if time.time() - _mtime(lock) < 5 else "stale"
    return "live" if isinstance(held, dict) and _pid_alive(held.get("pid")) else "stale"


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def is_running(slug: str) -> bool:
    with _lock:
        if any(r["slug"] == slug for r in _running.values()):
            return True
    # Also check the lock file written by run_automation.py (standalone runner).
    lp = _lock_path(slug)
    if lp.exists():
        try:
            data = json.loads(lp.read_text(encoding="utf-8"))
            if _pid_alive(data.get("pid", 0)):
                return True
            lp.unlink(missing_ok=True)   # stale lock
        except Exception:
            pass
    return False


def _kill_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                       capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
    else:
        proc.kill()


def _summarize_tool_input(inp: dict) -> str:
    for key in ("command", "file_path", "path", "pattern", "url", "query", "description", "prompt"):
        if key in inp and inp[key]:
            s = str(inp[key]).replace("\r", " ").replace("\n", " ")
            return s[:200] + ("…" if len(s) > 200 else "")
    return ""


def _format_event(ev: dict, meta: dict) -> list[str]:
    """Turn one stream-json event into readable log lines; update meta in place."""
    t = ev.get("type")
    if t == "system" and ev.get("subtype") == "init":
        meta["session_id"] = ev.get("session_id")
        return [f"Session started · model {ev.get('model', meta.get('model'))} · cwd {ev.get('cwd', '')}"]
    if t == "assistant":
        lines = []
        for block in (ev.get("message") or {}).get("content") or []:
            if block.get("type") == "text" and block.get("text", "").strip():
                lines.extend(block["text"].rstrip().splitlines())
            elif block.get("type") == "tool_use":
                lines.append(f"→ {block.get('name')}: {_summarize_tool_input(block.get('input') or {})}")
        return lines
    if t == "user":
        lines = []
        content = (ev.get("message") or {}).get("content")
        if isinstance(content, list):
            for block in content:
                if block.get("type") == "tool_result" and block.get("is_error"):
                    c = block.get("content")
                    if isinstance(c, list):
                        c = " ".join(x.get("text", "") for x in c if isinstance(x, dict))
                    s = str(c).replace("\n", " ")
                    lines.append(f"  ✗ {s[:300]}")
        return lines
    if t == "result" or ("total_cost_usd" in ev and "result" in ev):
        meta["cost_usd"] = ev.get("total_cost_usd")
        meta["num_turns"] = ev.get("num_turns")
        meta["result"] = (ev.get("result") or "")[:4000]
        meta["is_error"] = bool(ev.get("is_error")) or ev.get("subtype") not in (None, "success")
        denials = ev.get("permission_denials") or []
        if denials:
            meta["permission_denials"] = [d.get("tool_name") for d in denials][:20]
        cost = ev.get("total_cost_usd")
        lines = [f"── Finished ({ev.get('subtype', 'done')}) · {ev.get('num_turns', '?')} turns"
                 + (f" · ${cost:.4f}" if isinstance(cost, (int, float)) else "")]
        if denials:
            lines.append(f"⚠ {len(denials)} tool call(s) were blocked by permission mode "
                         f"'{meta.get('permission_mode')}': {', '.join(meta['permission_denials'])}")
        return lines
    return []


def _run_headless(slug: str, run_id: str, meta: dict, prompt: str, cmd: list[str], cwd: Path,
                  timeout_s: float, on_done: Optional[Callable[[dict], None]] = None) -> None:
    log_path = _runs_dir(slug) / f"{run_id}.log"
    env = os.environ.copy()
    env.pop("CLAUDECODE", None)
    env["MULTI_CLAUDE_AUTOMATION"] = slug
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    with open(log_path, "a", encoding="utf-8") as lf:
        def w(line: str) -> None:
            lf.write(f"[{time.strftime('%H:%M:%S')}] {line}\n")
            lf.flush()

        try:
            proc = subprocess.Popen(cmd, cwd=str(cwd), env=env, stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    creationflags=flags)
        except Exception as e:
            w(f"✗ Failed to start claude: {e}")
            meta.update(status="failed", error=str(e), finished=time.time())
            with _lock:
                _running.pop(run_id, None)
            _write_meta(slug, meta)
            return

        with _lock:
            entry = _running.setdefault(run_id, {"slug": slug, "stop_reason": None})
            entry["proc"] = proc
            stopped_early = entry.get("stop_reason") == "stopped"
        # Write lock file so run_automation.py (standalone) can detect this run.
        try:
            lp = _lock_path(slug)
            lp.write_text(json.dumps({"pid": os.getpid(), "run_id": run_id, "started": time.time()}),
                          encoding="utf-8")
        except Exception:
            pass
        if stopped_early:
            _kill_tree(proc)

        def on_timeout():
            with _lock:
                if run_id in _running:
                    _running[run_id]["stop_reason"] = "timeout"
            _kill_tree(proc)

        timer = threading.Timer(timeout_s, on_timeout)
        timer.daemon = True
        timer.start()
        try:
            proc.stdin.write(prompt.encode("utf-8"))
            proc.stdin.close()
            for raw in proc.stdout:
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if not line.strip():
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    w(line)
                    continue
                for out in _format_event(ev, meta):
                    w(out)
            proc.wait()
        except Exception as e:
            w(f"✗ Runner error: {e}")
            _kill_tree(proc)
        finally:
            timer.cancel()
            with _lock:
                stop_reason = (_running.pop(run_id, None) or {}).get("stop_reason")

        meta["exit_code"] = proc.returncode
        meta["finished"] = time.time()
        if stop_reason == "timeout":
            meta["status"] = "timeout"
            w(f"✗ Timed out after {timeout_s / 60:.0f} min — process killed")
        elif stop_reason == "stopped":
            meta["status"] = "stopped"
            w("■ Stopped by user")
        elif proc.returncode == 0 and not meta.get("is_error"):
            meta["status"] = "ok"
        else:
            meta["status"] = "failed"
            if "result" not in meta:
                w(f"✗ claude exited with code {proc.returncode}")
        if on_done:
            try:
                on_done(meta)
            except Exception as e:
                log.warning("on_done hook failed: %s", e)
        _write_meta(slug, meta)
        _prune_runs(slug)
        _event("run_finished", slug, f"{run_id} {meta['status']}")
        try:
            _lock_path(slug).unlink(missing_ok=True)
        except Exception:
            pass


def _launch(slug: str, run_id: str, *args) -> None:
    """Mark the run active *before* its thread starts, so status reads never race."""
    with _lock:
        _running[run_id] = {"slug": slug, "proc": None, "stop_reason": None}
    threading.Thread(target=_run_headless, args=(slug, run_id) + args, daemon=True).start()


def _claude_cmd(model: str, permission_mode: str, extra: Optional[list[str]] = None) -> list[str]:
    if not _claude_cli:
        raise HTTPException(status_code=500, detail="claude CLI not found")
    cmd = [_claude_cli, "-p", "--output-format", "stream-json", "--verbose", "--model", model]
    if permission_mode == "bypassPermissions":
        cmd.append("--dangerously-skip-permissions")
    else:
        cmd += ["--permission-mode", permission_mode]
    return cmd + (extra or [])


def start_run(slug: str, trigger: str) -> dict:
    cfg = read_config(slug)
    if cfg["errors"]:
        raise HTTPException(status_code=400, detail="Fix config errors first: " + "; ".join(cfg["errors"]))
    run_id = _new_run_id()
    meta = {
        "id": run_id, "slug": slug, "trigger": trigger, "status": "running",
        "started": time.time(), "finished": None, "model": cfg["model"],
        "permission_mode": cfg["permission_mode"], "target": cfg["target"],
    }
    _runs_dir(slug).mkdir(parents=True, exist_ok=True)

    if isinstance(cfg["target"], dict):            # send into a live panel
        panel_name = cfg["target"]["panel"]
        pid = _panel_sender(panel_name, cfg["prompt"].strip(), slug) if _panel_sender else None
        meta["finished"] = time.time()
        msg = (f"Queued prompt into panel '{panel_name}' — it is typed in when that session is idle."
               if pid else f"No open panel named '{panel_name}'. Open one with that name and retry.")
        meta["status"] = "sent" if pid else "failed"
        meta["result"] = msg
        (_runs_dir(slug) / f"{run_id}.log").write_text(
            f"[{time.strftime('%H:%M:%S')}] {msg}\n", encoding="utf-8")
        _write_meta(slug, meta)
        _event("run_sent" if pid else "run_failed", slug, msg)
        return meta

    if is_running(slug):
        raise HTTPException(status_code=409, detail="This automation is already running")
    cwd = _resolve_cwd(cfg["cwd"], cfg.get("_base"))
    meta["cwd"] = str(cwd)
    cmd = _claude_cmd(cfg["model"], cfg["permission_mode"])
    (_runs_dir(slug) / f"{run_id}.log").write_text(
        f"[{time.strftime('%H:%M:%S')}] ▶ {cfg['name']} — trigger: {trigger}, "
        f"permissions: {cfg['permission_mode']}\n", encoding="utf-8")
    _write_meta(slug, meta)
    _event("run_started", slug, f"{run_id} ({trigger})")
    _launch(slug, run_id, meta, cfg["prompt"], cmd, cwd, float(cfg["timeout_minutes"]) * 60)
    return meta


def stop_run(run_id: str) -> bool:
    with _lock:
        r = _running.get(run_id)
        if not r:
            return False
        r["stop_reason"] = "stopped"
        proc = r.get("proc")
    if proc is not None:
        _kill_tree(proc)
    return True


# ── Scheduler ─────────────────────────────────────────────────────────────────

def _last_daily_occurrence(sched: dict, now: dt.datetime) -> Optional[float]:
    hh, mm = map(int, sched["daily_at"].split(":"))
    days = sched.get("days") or DAYS
    for back in range(0, 8):
        d = (now - dt.timedelta(days=back)).replace(hour=hh, minute=mm, second=0, microsecond=0)
        if d <= now and DAYS[d.weekday()] in days:
            return d.timestamp()
    return None


def next_run_time(cfg: dict, state: dict, now: Optional[float] = None) -> Optional[float]:
    sched = cfg.get("schedule")
    if not cfg.get("enabled") or not sched or cfg.get("errors"):
        return None
    now = now or time.time()
    if "every_minutes" in sched:
        return (state.get("last_fire") or now) + sched["every_minutes"] * 60
    hh, mm = map(int, sched["daily_at"].split(":"))
    days = sched.get("days") or DAYS
    base = dt.datetime.fromtimestamp(now)
    for fwd in range(0, 8):
        d = (base + dt.timedelta(days=fwd)).replace(hour=hh, minute=mm, second=0, microsecond=0)
        if d.timestamp() > now and DAYS[d.weekday()] in days:
            return d.timestamp()
    return None


def _scheduler_tick() -> None:
    now = time.time()
    for slug in list_slugs():
        try:
            cfg = read_config(slug)
        except Exception:
            continue
        sched = cfg.get("schedule")
        if not cfg.get("enabled") or not sched or cfg["errors"]:
            continue
        state = _read_state(slug)
        if "last_fire" not in state:
            state["last_fire"] = now        # first sighting: start the clock, don't fire
            _write_state(slug, state)
            continue
        if "every_minutes" in sched:
            due = now >= state["last_fire"] + sched["every_minutes"] * 60
        else:
            occ = _last_daily_occurrence(sched, dt.datetime.fromtimestamp(now))
            due = occ is not None and occ > state["last_fire"]
        if not due:
            continue
        state["last_fire"] = now
        if cfg.get("high_impact"):
            if not state.get("pending"):
                state["pending"] = {"since": now, "trigger": "schedule"}
                _event("awaiting_approval", slug, "high-impact run is waiting for approval")
            _write_state(slug, state)
            continue
        _write_state(slug, state)
        if is_running(slug):
            _event("skipped", slug, "previous run still in progress")
            continue
        try:
            start_run(slug, "schedule")
        except HTTPException as e:
            _event("run_failed", slug, str(e.detail))


async def scheduler_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(_scheduler_tick)
        except Exception as e:
            log.exception("scheduler tick failed: %s", e)
        await asyncio.sleep(SCHEDULER_TICK_SECONDS)


# ── Builder: "ask Claude to automate X" ───────────────────────────────────────

def _builder_prompt(request: str) -> str:
    existing = ", ".join(list_slugs()) or "(none yet)"
    ext_repos = ", ".join(d.name for d in _external_repo_dirs()) or "(none yet)"
    return f"""You are the automation builder for Multi-Claude Terminal.

The user wants this set up as an automation:
<request>
{request}
</request>

Your job is to DEFINE the automation, not to perform the task now.

1. Read {README_PATH} — it is the exact file format and rules.
2. Existing automations: {existing}.
   If the request clearly refers to changing one of those, edit it in place. Otherwise create a new one.
3. Decide WHERE the automation lives:
   - If the task clearly belongs to a specific project repo, create it in that repo's automations/ folder:
     {ROOT.parent}\\<repo-name>\\automations\\<slug>\\automation.json + prompt.md
     The app auto-discovers any repo under {ROOT.parent} that has an automations/ subfolder.
     Repos already discovered: {ext_repos}
   - Otherwise create it in the central folder: {AUTOMATIONS_DIR}\\<slug>\\
   Either location uses the exact same format (see README).
4. Write the files:
   - Find the right working directory. Read what you need in the target project (README, package files,
     scripts) so the prompt is concrete.
   - prompt.md is read by a future headless Claude with no memory of this conversation: state the goal,
     the steps, how to verify success, and what to report at the end in a short summary.
   - Pick high_impact per the README (true for anything that pushes, deploys, deletes, sends messages,
     spends money, or touches things outside its working directory).
   - Only set a schedule if the request implies one; otherwise leave it null.
5. Do not run the task.
6. Finish with a short summary: the slug, where the files live, what it will do, its schedule, its
   permission mode, and any assumptions you made that the user should check.
"""


@router.post("/api/automations/build", dependencies=TOKEN)
async def build_automation(request: Request):
    body = await request.json()
    text = str(body.get("request", "")).strip()
    if not text:
        raise HTTPException(status_code=400, detail="request required")
    model = str(body.get("model") or "sonnet")
    run_id = _new_run_id()
    before = {s: _slug_dir(s).joinpath("automation.json").stat().st_mtime for s in list_slugs()}
    meta = {"id": run_id, "slug": BUILDER_SLUG, "trigger": "builder", "status": "running",
            "started": time.time(), "finished": None, "model": model, "request": text,
            "permission_mode": "acceptEdits"}
    _runs_dir(BUILDER_SLUG).mkdir(parents=True, exist_ok=True)
    (_runs_dir(BUILDER_SLUG) / f"{run_id}.log").write_text(
        f"[{time.strftime('%H:%M:%S')}] ▶ Building automation: {text}\n", encoding="utf-8")
    _write_meta(BUILDER_SLUG, meta)
    cmd = _claude_cmd(model, "acceptEdits", [
        "--allowedTools", "Read,Glob,Grep,Write,Edit,Bash(ls:*),Bash(dir:*),Bash(git log:*),Bash(git status:*)",
        "--add-dir", str(ROOT.parent),
    ])

    def on_done(m: dict) -> None:
        changed = [s for s in list_slugs()
                   if s not in before
                   or _slug_dir(s).joinpath("automation.json").stat().st_mtime != before[s]]
        m["created"] = changed

    _launch(BUILDER_SLUG, run_id, meta, _builder_prompt(text), cmd, ROOT, 15 * 60, on_done)
    return meta


@router.get("/api/automations/builds")
async def list_builds():
    return {"runs": list_runs(BUILDER_SLUG, 10)}


# ── REST API ──────────────────────────────────────────────────────────────────

def _summary(slug: str) -> dict:
    cfg = read_config(slug)
    state = _read_state(slug)
    runs = list_runs(slug, 1)
    return {
        "slug": slug,
        "name": cfg.get("name") or slug,
        "description": cfg.get("description", ""),
        "enabled": bool(cfg.get("enabled")),
        "schedule": cfg.get("schedule"),
        "target": cfg.get("target"),
        "high_impact": bool(cfg.get("high_impact")),
        "permission_mode": cfg.get("permission_mode"),
        "errors": cfg["errors"],
        "running": is_running(slug),
        "pending_approval": state.get("pending"),
        "next_run": next_run_time(cfg, state),
        "last_run": runs[0] if runs else None,
        "repo": _slug_repo_display(slug),
    }


@router.get("/api/automations")
async def get_automations():
    items = []
    for slug in list_slugs():
        try:
            items.append(_summary(slug))
        except Exception as e:
            items.append({"slug": slug, "name": slug, "errors": [str(e)]})
    with _lock:
        events = list(_events[-30:])
    return {
        "automations": items,
        "dir": str(AUTOMATIONS_DIR),
        "permission_modes": PERMISSION_MODES,
        "events": events,
        "building": is_running(BUILDER_SLUG),
    }


@router.post("/api/automations", dependencies=TOKEN)
async def create_automation(request: Request):
    body = await request.json()
    name = str(body.get("name", "")).strip() or "New automation"
    slug = slugify(name)
    cfg = dict(DEFAULTS, name=name, enabled=False, prompt="")
    write_config(slug, cfg)
    return {"slug": slug}


@router.post("/api/automations/sync-schedules", dependencies=TOKEN)
async def _sync_schedules_route():
    """Register all enabled scheduled automations with Windows Task Scheduler."""
    if sys.platform != "win32":
        return {"ok": False, "detail": "Windows Task Scheduler is only available on Windows."}
    runner = Path(__file__).resolve().parent / "run_automation.py"
    if not runner.exists():
        raise HTTPException(status_code=500, detail="run_automation.py not found")
    r = subprocess.run(
        [sys.executable, str(runner), "--sync-schedules"],
        capture_output=True, text=True,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        timeout=30,
    )
    return {
        "ok": r.returncode == 0,
        "output": (r.stdout + r.stderr).strip(),
    }


@router.get("/api/automations/{slug}")
async def get_automation(slug: str):
    cfg = read_config(slug)
    out = _summary(slug)
    out["config"] = {k: cfg.get(k) for k in list(DEFAULTS) + ["prompt"]}
    out["resolved_cwd"] = str(_resolve_cwd(cfg.get("cwd", "."), cfg.get("_base")))
    out["runs"] = list_runs(slug, 30)
    out["path"] = str(_slug_dir(slug))
    return out


@router.put("/api/automations/{slug}", dependencies=TOKEN)
async def save_automation(slug: str, request: Request):
    read_config(slug)  # 404 if missing
    body = await request.json()
    try:
        current = _loads_lenient((_slug_dir(slug) / "automation.json").read_text(encoding="utf-8"))
        if not isinstance(current, dict):
            current = {}
    except Exception:
        current = {}
    for k in list(DEFAULTS) + ["prompt"]:
        if k in body:
            current[k] = body[k]
    write_config(slug, current)
    return _summary(slug)


@router.delete("/api/automations/{slug}", dependencies=TOKEN)
async def delete_automation(slug: str):
    d = _slug_dir(slug)
    if slug == BUILDER_SLUG or not (d / "automation.json").exists():
        raise HTTPException(status_code=404, detail="Automation not found")
    if is_running(slug):
        raise HTTPException(status_code=409, detail="Stop the running job first")
    shutil.rmtree(d)
    return {"ok": True}


@router.post("/api/automations/{slug}/run", dependencies=TOKEN)
async def run_automation(slug: str):
    meta = start_run(slug, "manual")
    state = _read_state(slug)
    if state.pop("pending", None):        # a manual run counts as approving the pending one
        _write_state(slug, state)
    return meta


@router.post("/api/automations/{slug}/approve", dependencies=TOKEN)
async def approve_automation(slug: str):
    state = _read_state(slug)
    if not state.get("pending"):
        raise HTTPException(status_code=400, detail="Nothing awaiting approval")
    meta = start_run(slug, "approved")
    state.pop("pending", None)
    _write_state(slug, state)
    return meta


@router.post("/api/automations/{slug}/skip", dependencies=TOKEN)
async def skip_automation(slug: str):
    state = _read_state(slug)
    state.pop("pending", None)
    _write_state(slug, state)
    _event("skipped", slug, "pending run skipped by user")
    return {"ok": True}


@router.get("/api/automations/{slug}/runs/{run_id}")
async def get_run(slug: str, run_id: str, offset: int = 0):
    meta = read_meta(slug, run_id)
    log_path = _runs_dir(slug) / f"{run_id}.log"
    text, size = "", 0
    if log_path.exists():
        with open(log_path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, min(offset, size)))
            text = f.read().decode("utf-8", errors="replace")
    return {"meta": meta, "log": text, "offset": size}


@router.post("/api/automations/{slug}/runs/{run_id}/stop", dependencies=TOKEN)
async def stop_automation_run(slug: str, run_id: str):
    read_meta(slug, run_id)
    if not stop_run(run_id):
        raise HTTPException(status_code=400, detail="Run is not active")
    return {"ok": True}


# ── Instructions for interactive panels ("do this in automation") ─────────────

def _write_panel_instructions() -> None:
    GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    ext_repos = ", ".join(d.name for d in _external_repo_dirs()) or "(none yet)"
    PANEL_INSTRUCTIONS_PATH.write_text(f"""# Multi-Claude automations

This session runs inside Multi-Claude Terminal, which has an automation system
(Automations tab in the UI). When the user asks you to do something "in automation",
"as an automation", to "automate" a task, or to run something on a schedule or recurring
basis, do NOT perform the task now. Define an automation instead:

1. Read {README_PATH} for the exact format and rules.
2. Decide where the automation lives:
   - If the task clearly belongs to a specific project, create it in THAT repo's automations/ folder:
     {ROOT.parent}\\<repo-name>\\automations\\<slug>\\  (the app auto-discovers it)
     Project repos currently discovered: {ext_repos}
   - Otherwise use the central folder: {AUTOMATIONS_DIR}\\<slug>\\
   Both use the same automation.json + prompt.md format.
3. Write prompt.md as complete standalone instructions for a future headless Claude
   with no memory of this conversation. Use this session's working directory as `cwd`
   unless the user says otherwise. Write paths with forward slashes (C:/Users/...) so the
   JSON stays valid, and validate it after writing:
   python -c "import json,sys; json.load(open(sys.argv[1]))" <path to automation.json>
4. Tell the user the automation's name, schedule, permission mode, and where the files live,
   and that it now appears in the Automations tab where they can run, edit, or approve it.

The server picks up new automations automatically from both locations.
""", encoding="utf-8")


def panel_spawn_flags() -> list[str]:
    """Extra CLI flags for interactive panels so they know how to create automations."""
    if not PANEL_INSTRUCTIONS_PATH.exists():
        return []
    return ["--append-system-prompt-file", str(PANEL_INSTRUCTIONS_PATH), "--add-dir", str(AUTOMATIONS_DIR)]
