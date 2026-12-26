#!/usr/bin/env python3
"""
Standalone automation runner for Multi-Claude Terminal.

Runs automations directly — no server required. Windows Task Scheduler
can call this script on any cron schedule, independent of whether
multi_claude.py is running.

Usage:
    python run_automation.py <slug>              Run an automation now
    python run_automation.py --list              Show all automations + schedule status
    python run_automation.py --sync-schedules    Register all enabled schedules with Windows Task Scheduler
    python run_automation.py --remove-schedules  Remove all MultiClaude-* entries from Task Scheduler
"""

import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

# One shared copy: the server and this runner must pick the same working folder,
# check a run's lock the same way and write their files the same way.
from automation_engine import _resolve_cwd, acquire_lock, atomic_write_text

# ── Paths (mirror automation_engine.py) ───────────────────────────────────────

ROOT = Path(__file__).resolve().parent
AUTOMATIONS_DIR = ROOT / "automations"
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
SLUG_SEP = "--"
TASK_PREFIX = "MultiClaude-"
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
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

# ── Repo discovery (mirrors automation_engine.py) ─────────────────────────────

def _repo_prefix(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:30] or "ext"


def _external_repo_dirs() -> list[Path]:
    parent = ROOT.parent
    if not parent.exists():
        return []
    return sorted(d for d in parent.iterdir()
                  if d.is_dir() and d != ROOT and (d / "automations").is_dir())


def _slug_dir(slug: str) -> Path:
    # Same rule as the server: a name like "../x" must never reach outside automations/
    if not SLUG_RE.match(slug):
        sys.exit(f"Invalid automation id: {slug!r}")
    if SLUG_SEP in slug:
        prefix, _, inner = slug.partition(SLUG_SEP)
        if not SLUG_RE.match(inner):
            sys.exit(f"Invalid automation id: {slug!r}")
        for repo_dir in _external_repo_dirs():
            if _repo_prefix(repo_dir.name) == prefix:
                return repo_dir / "automations" / inner
        sys.exit(f"External repo '{prefix}' not found for slug: {slug}")
    return AUTOMATIONS_DIR / slug


def _slug_base(slug: str) -> Path:
    if SLUG_SEP in slug:
        prefix = slug.split(SLUG_SEP)[0]
        for repo_dir in _external_repo_dirs():
            if _repo_prefix(repo_dir.name) == prefix:
                return repo_dir
    return ROOT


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


def _loads_lenient(text: str):
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return json.loads(re.sub(r'\\(?![\\"/bfnrtu])', r'\\\\', text))


def read_config(slug: str) -> dict:
    d = _slug_dir(slug)
    f = d / "automation.json"
    if not f.exists():
        sys.exit(f"Automation not found: {slug}")
    cfg = dict(DEFAULTS)
    cfg["name"] = slug
    cfg["_base"] = _slug_base(slug)
    raw = _loads_lenient(f.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        cfg.update(raw)
        cfg["_base"] = _slug_base(slug)
    pf = d / "prompt.md"
    if pf.exists():
        cfg["prompt"] = pf.read_text(encoding="utf-8")
    cfg.setdefault("prompt", "")
    cfg["slug"] = slug
    return cfg


# ── Lock file — shared with automation_engine.py ──────────────────────────────
# Both the Multi-Claude server and this standalone runner use the same lock file
# at automations/<slug>/.running.lock so they never double-fire the same automation.

def _lock_path(slug: str) -> Path:
    return _slug_dir(slug) / ".running.lock"


def _acquire_lock(slug: str, run_id: str) -> bool:
    """Take the lock file. Returns False if another live process already holds it."""
    return acquire_lock(_lock_path(slug), run_id)


def _release_lock(slug: str) -> None:
    try:
        _lock_path(slug).unlink(missing_ok=True)
    except Exception:
        pass


# ── Run ───────────────────────────────────────────────────────────────────────

def _new_run_id() -> str:
    return dt.datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]


def _summarize_tool_input(inp: dict) -> str:
    for key in ("command", "file_path", "path", "pattern", "url", "query", "description", "prompt"):
        if key in inp and inp[key]:
            s = str(inp[key]).replace("\r", " ").replace("\n", " ")
            return s[:200] + ("…" if len(s) > 200 else "")
    return ""


def _format_event(ev: dict, meta: dict) -> list[str]:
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
                    lines.append(f"  ✗ {str(c).replace(chr(10), ' ')[:300]}")
        return lines
    if t == "result" or ("total_cost_usd" in ev and "result" in ev):
        meta["cost_usd"] = ev.get("total_cost_usd")
        meta["num_turns"] = ev.get("num_turns")
        meta["result"] = (ev.get("result") or "")[:4000]
        meta["is_error"] = bool(ev.get("is_error")) or ev.get("subtype") not in (None, "success")
        cost = ev.get("total_cost_usd")
        return [f"── Finished ({ev.get('subtype', 'done')}) · {ev.get('num_turns', '?')} turns"
                + (f" · ${cost:.4f}" if isinstance(cost, (int, float)) else "")]
    return []


def _claude_cmd(model: str, permission_mode: str) -> list[str]:
    claude = shutil.which("claude")
    if not claude:
        sys.exit("claude CLI not found. Is Claude Code installed and on PATH?")
    cmd = [claude, "-p", "--output-format", "stream-json", "--verbose", "--model", model]
    if permission_mode == "bypassPermissions":
        cmd.append("--dangerously-skip-permissions")
    else:
        cmd += ["--permission-mode", permission_mode]
    return cmd


def run_automation(slug: str, trigger: str = "manual") -> int:
    """Run one automation. Returns 0 on success, 1 on failure."""
    cfg = read_config(slug)

    if not cfg.get("prompt", "").strip():
        print(f"ERROR: prompt.md is empty for '{slug}'", file=sys.stderr)
        return 1

    if not cfg.get("enabled", True):
        print(f"SKIP: '{slug}' is disabled", file=sys.stderr)
        return 0

    if cfg.get("high_impact") and trigger == "schedule":
        print(f"SKIP: '{slug}' is marked high_impact — approve it in the Multi-Claude UI first",
              file=sys.stderr)
        return 0

    if cfg.get("target") != "headless":
        print(f"SKIP: '{slug}' targets a live panel — requires Multi-Claude to be running",
              file=sys.stderr)
        return 0

    run_id = _new_run_id()
    if not _acquire_lock(slug, run_id):
        print(f"SKIP: '{slug}' is already running (lock file held by another process)",
              file=sys.stderr)
        return 0

    try:
        return _run_locked(slug, run_id, cfg, trigger)
    finally:
        _release_lock(slug)   # whatever happened, never leave the lock behind


def _kill_tree(proc: subprocess.Popen) -> None:
    """Stop claude and anything it started."""
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                       capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
    else:
        proc.kill()


def _run_locked(slug: str, run_id: str, cfg: dict, trigger: str) -> int:
    """The run itself, called while this process holds the lock."""
    runs_dir = _slug_dir(slug) / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    log_path = runs_dir / f"{run_id}.log"
    meta_path = runs_dir / f"{run_id}.json"

    cwd = _resolve_cwd(cfg.get("cwd", "."), cfg.get("_base"))
    if not cwd.is_dir():
        print(f"ERROR: working directory does not exist: {cwd}", file=sys.stderr)
        return 1

    cmd = _claude_cmd(cfg["model"], cfg["permission_mode"])
    meta = {
        "id": run_id, "slug": slug, "trigger": trigger, "status": "running",
        "started": time.time(), "finished": None, "model": cfg["model"],
        "permission_mode": cfg["permission_mode"], "target": cfg["target"],
        "cwd": str(cwd),
    }

    def save_meta() -> None:
        atomic_write_text(meta_path, json.dumps(meta, indent=2))

    save_meta()
    env = os.environ.copy()
    env.pop("CLAUDECODE", None)
    env["MULTI_CLAUDE_AUTOMATION"] = slug
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    error: BaseException | None = None

    with open(log_path, "w", encoding="utf-8") as lf:
        def w(line: str) -> None:
            lf.write(f"[{time.strftime('%H:%M:%S')}] {line}\n")
            lf.flush()
            print(f"[{time.strftime('%H:%M:%S')}] {line}")

        w(f"▶ {cfg.get('name') or slug} — trigger: {trigger}, permissions: {cfg['permission_mode']}")

        try:
            proc = subprocess.Popen(
                cmd, cwd=str(cwd), env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                creationflags=flags,
            )
        except Exception as e:
            w(f"✗ Failed to start claude: {e}")
            meta.update(status="failed", error=str(e), finished=time.time())
            save_meta()
            return 1

        timed_out = False

        def _on_timeout():
            nonlocal timed_out
            timed_out = True
            _kill_tree(proc)

        timer = threading.Timer(float(cfg["timeout_minutes"]) * 60, _on_timeout)
        timer.daemon = True
        timer.start()

        try:
            proc.stdin.write(cfg["prompt"].encode("utf-8"))
            proc.stdin.close()
            for raw in proc.stdout:
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if not line.strip():
                    continue
                try:
                    for out in _format_event(json.loads(line), meta):
                        w(out)
                except json.JSONDecodeError:
                    w(line)
            proc.wait()
        except BaseException as e:   # includes Ctrl+C: the run must still be stopped and recorded
            error = e
            w(f"✗ Runner error: {e or type(e).__name__}")
        finally:
            timer.cancel()
            # A run that broke off partway must not leave claude running on its own.
            _kill_tree(proc)
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                w("✗ claude did not exit after being stopped")

        meta["exit_code"] = proc.returncode
        meta["finished"] = time.time()
        if timed_out:
            meta["status"] = "timeout"
            w(f"✗ Timed out after {cfg['timeout_minutes']} min")
        elif error is not None:
            meta["status"] = "failed"
            meta["error"] = str(error) or type(error).__name__
        elif proc.returncode == 0 and not meta.get("is_error"):
            meta["status"] = "ok"
        else:
            meta["status"] = "failed"
        save_meta()

    if isinstance(error, KeyboardInterrupt):
        raise error

    # Prune old runs (keep last 50)
    for f in sorted(runs_dir.glob("*.json"), reverse=True)[50:]:
        for p in (f, f.with_suffix(".log")):
            try:
                p.unlink()
            except Exception:
                pass

    print(f"[{time.strftime('%H:%M:%S')}] ■ Done — {meta['status']}")
    return 0 if meta["status"] == "ok" else 1


# ── Windows Task Scheduler sync ───────────────────────────────────────────────

_SCHTASKS_DAY = {
    "mon": "MON", "tue": "TUE", "wed": "WED", "thu": "THU",
    "fri": "FRI", "sat": "SAT", "sun": "SUN",
}


def _build_register_cmd(slug: str, sched: dict) -> list[str] | None:
    python = sys.executable
    script = str(Path(__file__).resolve())
    task_name = f"{TASK_PREFIX}{slug}"
    tr = f'"{python}" "{script}" {slug} --trigger schedule'
    base = ["schtasks", "/Create", "/F", "/TN", task_name, "/TR", tr]

    if "every_minutes" in sched:
        return base + ["/SC", "MINUTE", "/MO", str(int(sched["every_minutes"]))]
    if "daily_at" in sched:
        st = sched["daily_at"]   # HH:MM local time — schtasks also uses local time
        days = sched.get("days") or DAYS
        if len(days) == 7:
            return base + ["/SC", "DAILY", "/ST", st]
        day_str = ",".join(_SCHTASKS_DAY[d] for d in days if d in _SCHTASKS_DAY)
        return base + ["/SC", "WEEKLY", "/D", day_str, "/ST", st]
    return None


def _remove_task(slug: str) -> bool:
    r = subprocess.run(
        ["schtasks", "/Delete", "/TN", f"{TASK_PREFIX}{slug}", "/F"],
        capture_output=True, text=True,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )
    return r.returncode == 0


def sync_schedules(remove: bool = False) -> None:
    if sys.platform != "win32":
        print("Windows Task Scheduler sync is only available on Windows.", file=sys.stderr)
        return

    registered = removed = skipped = 0
    for slug in list_slugs():
        try:
            cfg = read_config(slug)
        except SystemExit:
            continue

        if cfg.get("target") != "headless":
            continue   # panel-target automations can't run standalone

        sched = cfg.get("schedule")
        enabled = cfg.get("enabled", True)

        if remove or not enabled or not sched:
            if _remove_task(slug):
                print(f"  Removed : {TASK_PREFIX}{slug}")
                removed += 1
            continue

        cmd = _build_register_cmd(slug, sched)
        if not cmd:
            print(f"  Skipped : {slug} (unrecognised schedule format)")
            skipped += 1
            continue

        r = subprocess.run(cmd, capture_output=True, text=True,
                           creationflags=subprocess.CREATE_NO_WINDOW)
        if r.returncode == 0:
            print(f"  Registered: {TASK_PREFIX}{slug}")
            registered += 1
        else:
            err = (r.stderr or r.stdout or "").strip()
            print(f"  ERROR : {slug} — {err}")
            skipped += 1

    print(f"\n{registered} registered · {removed} removed · {skipped} skipped")
    if registered:
        print("View in Windows Task Scheduler → Task Scheduler Library → MultiClaude-*")


def _list_wts_tasks() -> set[str]:
    """Return slugs that have a MultiClaude-* entry in Windows Task Scheduler."""
    if sys.platform != "win32":
        return set()
    try:
        r = subprocess.run(
            ["schtasks", "/Query", "/FO", "CSV", "/NH"],
            capture_output=True, text=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        result = set()
        for line in r.stdout.splitlines():
            cell = line.split(",")[0].strip('"')
            if cell.startswith(TASK_PREFIX):
                result.add(cell[len(TASK_PREFIX):])
        return result
    except Exception:
        return set()


# ── List ──────────────────────────────────────────────────────────────────────

def list_automations() -> None:
    slugs = list_slugs()
    if not slugs:
        print("No automations found.")
        return

    wts = _list_wts_tasks()
    print(f"\n{'SLUG':<42} {'SCHEDULE':<26} {'EN':<4} {'WTS'}")
    print("-" * 82)
    for slug in slugs:
        try:
            cfg = read_config(slug)
        except SystemExit:
            print(f"  {slug:<40} (error reading config)")
            continue
        sched = cfg.get("schedule")
        if not sched:
            sched_str = "Manual only"
        elif "every_minutes" in sched:
            m = sched["every_minutes"]
            sched_str = f"Every {m} min" if m < 60 else f"Every {m // 60}h"
        else:
            days = sched.get("days") or DAYS
            label = ("Daily" if len(days) == 7
                     else "Weekdays" if days == ["mon", "tue", "wed", "thu", "fri"]
                     else ",".join(d.capitalize() for d in days))
            sched_str = f"{label} at {sched['daily_at']}"
        en = "yes" if cfg.get("enabled") else "no"
        in_wts = "✓" if slug in wts else "-"
        print(f"  {slug:<42} {sched_str:<26} {en:<4} {in_wts}")
    print()
    if wts:
        print("WTS ✓ = registered in Windows Task Scheduler (runs without Multi-Claude)")
    else:
        print("Run --sync-schedules to register with Windows Task Scheduler")


# ── Entry point ───────────────────────────────────────────────────────────────

def main() -> None:
    p = argparse.ArgumentParser(
        description="Standalone automation runner for Multi-Claude Terminal",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("slug", nargs="?", help="Automation slug to run")
    p.add_argument("--trigger", default="manual",
                   help="Trigger label in run metadata (default: manual)")
    p.add_argument("--list", action="store_true",
                   help="List automations and their Task Scheduler status")
    p.add_argument("--sync-schedules", action="store_true",
                   help="Register all enabled scheduled automations with Windows Task Scheduler")
    p.add_argument("--remove-schedules", action="store_true",
                   help="Remove all MultiClaude-* entries from Windows Task Scheduler")
    args = p.parse_args()

    if args.list:
        list_automations()
        return
    if args.sync_schedules:
        print("Syncing with Windows Task Scheduler…")
        sync_schedules(remove=False)
        return
    if args.remove_schedules:
        print("Removing all MultiClaude-* scheduled tasks…")
        sync_schedules(remove=True)
        return
    if not args.slug:
        p.print_help()
        sys.exit(1)

    sys.exit(run_automation(args.slug, trigger=args.trigger))


if __name__ == "__main__":
    main()
