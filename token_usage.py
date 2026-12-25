"""Token counts for the token bar at the top of Multi-Claude.

Claude Code writes every conversation to a JSONL log under
``~/.claude/projects/<project>/<session-id>.jsonl`` (or ``$CLAUDE_CONFIG_DIR/projects``).
Each assistant reply in that log carries the API ``usage`` block, so the logs are
the one place that has real token counts for interactive panels *and* for
headless automation runs (``claude -p`` writes the same logs).

What counts as "tokens" here:
  tokens = input + cache writes + output
Cache reads (the earlier conversation re-read from the prompt cache on every
turn) are kept separately as ``cache_read`` and shown only in the tooltip:
they grow with every turn of a long session and would swamp the numbers.

Panels are tied to their log by starting ``claude`` with ``--session-id <uuid>``
(see ``session_flags``). A "message" is everything Claude did for one prompt you
sent: all API calls from that prompt until the next one, tool calls and
subagents included.

The daily total is every Claude Code log entry on this PC with a timestamp in
the local day, so it also counts automation runs and Claude Code used outside
Multi-Claude (other terminals, the VS Code/JetBrains extensions, the desktop app).
It reads every log folder it can find (see ``log_roots``): the main one, other
Claude config dirs, Claude Desktop's agent-mode sessions, and any folders you add
with ``MULTI_CLAUDE_EXTRA_LOG_DIRS`` or ``token_sources.json``. A reply that shows
up in two folders is counted once. Tools that do not write Claude Code logs
(claude.ai chats, other vendors) leave nothing on disk to read.

To stay light in an app that runs for days, the tracker lists the whole projects
folder only every ``rescan_seconds`` (30 s by default); between listings it re-reads
just the logs written today and the panels' own logs. A brand-new log that no panel
owns (an automation run, Claude Code used elsewhere) joins the daily total at the
next listing. Logs that no longer count toward today or any panel are dropped from
memory, and are read again from the start if they are needed later.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_RESUME_FLAGS = ("-r", "--resume", "-c", "--continue")
_FIELDS = ("input", "cache_write", "cache_read", "output")


def projects_dir() -> Path:
    """Where Claude Code keeps its session logs."""
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(base).expanduser() if base else Path.home() / ".claude") / "projects"


SOURCES_FILE = Path(__file__).resolve().parent / "token_sources.json"


def _desktop_agent_roots(max_depth: int = 6) -> list[Path]:
    """``.claude/projects`` folders under Claude Desktop's agent-mode session storage."""
    base = os.environ.get("APPDATA")
    if not base:
        return []
    start = Path(base) / "Claude" / "local-agent-mode-sessions"
    found: list[Path] = []
    if not start.is_dir():
        return found
    for dirpath, dirnames, _ in os.walk(start):
        depth = len(Path(dirpath).relative_to(start).parts)
        if Path(dirpath).name == "projects" and Path(dirpath).parent.name == ".claude":
            found.append(Path(dirpath))
            dirnames[:] = []
        elif depth >= max_depth:
            dirnames[:] = []
    return found


def log_roots() -> list[Path]:
    """Every folder of Claude Code session logs to count toward today's total."""
    candidates = [projects_dir(), Path.home() / ".claude" / "projects",
                  Path.home() / ".config" / "claude" / "projects"]
    candidates += _desktop_agent_roots()
    for raw in os.environ.get("MULTI_CLAUDE_EXTRA_LOG_DIRS", "").split(os.pathsep):
        if raw.strip():
            candidates.append(Path(raw.strip()).expanduser())
    try:
        extra = json.loads(SOURCES_FILE.read_text(encoding="utf-8")).get("dirs", [])
        candidates += [Path(str(d)).expanduser() for d in extra if d]
    except (OSError, ValueError, AttributeError):
        pass
    roots: list[Path] = []
    for c in candidates:
        try:
            if c.is_dir() and c.resolve() not in [r.resolve() for r in roots]:
                roots.append(c)
        except OSError:
            continue
    return roots


def find_session_log(session_id: str, roots: list[Path] | None = None) -> Path | None:
    """The log file of a Claude Code session, if it exists (used to resume it)."""
    if not _UUID_RE.match(session_id or ""):
        return None
    for root in roots if roots is not None else log_roots():
        found = sorted(root.glob(f"*/{session_id}.jsonl"))
        if found:
            return found[0]
    return None


def resume_flags(session_id: str | None) -> tuple[list[str], str | None]:
    """Flags to continue a panel's earlier conversation after a restart.

    Resumes when the session's log exists; otherwise starts a fresh session that
    reuses the same id, so the panel keeps one id either way.
    """
    if not session_id or not _UUID_RE.match(session_id):
        return [], None
    if find_session_log(session_id):
        return ["--resume", session_id], session_id
    return ["--session-id", session_id], session_id


def _flag_value(flags: list[str], names: tuple[str, ...]) -> tuple[bool, str | None]:
    """Is one of ``names`` in ``flags``, and the value after it (``--x v`` or ``--x=v``)."""
    for i, f in enumerate(flags):
        for n in names:
            if f == n:
                nxt = flags[i + 1] if i + 1 < len(flags) else None
                return True, (nxt if nxt and not nxt.startswith("-") else None)
            if f.startswith(n + "="):
                return True, f[len(n) + 1:]
    return False, None


def session_flags(extra_flags: list[str]) -> tuple[list[str], str | None]:
    """Flags to add so we know which log belongs to a panel.

    Returns (flags_to_add, session_id). session_id is None when the panel's
    session can't be known up front (e.g. ``--continue`` without ``--fork-session``).
    """
    has_sid, sid = _flag_value(extra_flags, ("--session-id",))
    if has_sid:
        return [], sid
    resuming, resume_val = _flag_value(extra_flags, _RESUME_FLAGS)
    if resuming and "--fork-session" not in extra_flags:
        # Resuming keeps writing to the resumed session's log
        return [], (resume_val if resume_val and _UUID_RE.match(resume_val) else None)
    new_id = str(uuid.uuid4())
    return ["--session-id", new_id], new_id


def _parse_ts(value) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _is_prompt(entry: dict) -> bool:
    """A message the person typed (not a tool result, subagent or meta entry)."""
    if entry.get("type") != "user" or entry.get("isMeta") or entry.get("isSidechain"):
        return False
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        kinds = {c.get("type") for c in content if isinstance(c, dict)}
        return "tool_result" not in kinds and bool(kinds & {"text", "image"})
    return False


def usage_from_entry(entry: dict) -> tuple[str, dict] | None:
    """(dedupe key, counts) for an assistant entry that carries usage, else None.

    Claude Code writes one log line per content block of a reply, each repeating
    the reply's usage, so lines are de-duplicated by the API message id.
    """
    if entry.get("type") != "assistant":
        return None
    msg = entry.get("message") or {}
    u = msg.get("usage")
    if not isinstance(u, dict):
        return None
    key = msg.get("id") or entry.get("requestId") or entry.get("uuid")
    if not key:
        return None

    def n(name):
        v = u.get(name)
        return int(v) if isinstance(v, (int, float)) else 0

    return key, {
        "input": n("input_tokens"),
        "cache_write": n("cache_creation_input_tokens"),
        "cache_read": n("cache_read_input_tokens"),
        "output": n("output_tokens"),
    }


def empty_totals() -> dict:
    return {**{f: 0 for f in _FIELDS}, "tokens": 0, "messages": 0}


def _add(total: dict, counts: dict) -> None:
    for f in _FIELDS:
        total[f] += counts[f]
    total["tokens"] += counts["input"] + counts["cache_write"] + counts["output"]
    total["messages"] += 1  # API calls


def _source_label(path: Path, roots: list[Path]) -> str:
    """Which log folder a file belongs to (the folder's own path as text)."""
    for r in roots:
        try:
            path.relative_to(r)
            return str(r)
        except ValueError:
            continue
    return str(path.parent)


class _LogFile:
    """Incrementally parsed log file: only new bytes are read on each refresh."""

    _MARK = 64  # bytes kept from the start and from just before the offset, to spot a rewrite

    def __init__(self, path: Path):
        self.path = path
        self.offset = 0
        self.partial = b""
        self.records: dict[str, dict] = {}   # message id -> {counts..., "ts"}
        self.last_prompt: datetime | None = None
        self.stamp: tuple | None = None      # (size, mtime_ns, inode) at the last read
        self.head = b""                      # first bytes of the file as read so far
        self.tail = b""                      # the bytes just before self.offset

    def _rewritten(self, fh, st) -> bool:
        """True when the file is no longer the one read so far plus new lines at the end."""
        if st.st_size < self.offset:
            return True
        if self.stamp and st.st_ino and self.stamp[2] and st.st_ino != self.stamp[2]:
            return True  # replaced by a new file (inode / NTFS file id changed)
        fh.seek(0)
        if fh.read(len(self.head)) != self.head:
            return True
        fh.seek(self.offset - len(self.tail))
        return fh.read(len(self.tail)) != self.tail

    def refresh(self) -> None:
        try:
            st = self.path.stat()
        except OSError:
            return
        stamp = (st.st_size, st.st_mtime_ns, st.st_ino)
        if stamp == self.stamp:
            return
        try:
            with open(self.path, "rb") as fh:
                if self.offset and self._rewritten(fh, st):  # same size or larger, but new content
                    self.__init__(self.path)
                fh.seek(self.offset)
                chunk = fh.read()
        except OSError:
            return
        self.stamp = stamp
        if not chunk:
            return
        if len(self.head) < self._MARK:
            self.head = (self.head + chunk)[:self._MARK]
        self.tail = (self.tail + chunk)[-self._MARK:]
        self.offset += len(chunk)
        data = self.partial + chunk
        lines = data.split(b"\n")
        self.partial = lines.pop()  # last piece may be a half-written line
        for line in lines:
            self._take(line)

    def _take(self, line: bytes) -> None:
        line = line.strip()
        if not line:
            return
        try:
            entry = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            return
        if not isinstance(entry, dict):
            return
        ts = _parse_ts(entry.get("timestamp"))
        if _is_prompt(entry):
            if ts and (self.last_prompt is None or ts >= self.last_prompt):
                self.last_prompt = ts
            return
        got = usage_from_entry(entry)
        if not got:
            return
        key, counts = got
        prev = self.records.get(key)
        if prev:  # same reply logged again: keep the largest count of each kind
            for f in _FIELDS:
                prev[f] = max(prev[f], counts[f])
        else:
            self.records[key] = {**counts, "ts": ts}


class TokenTracker:
    """Reads Claude Code logs and sums tokens per message, per session and per day."""

    def __init__(self, root: Path | None = None, cache_seconds: float = 2.0,
                 rescan_seconds: float = 30.0, roots: list[Path] | None = None):
        self.root = root          # a single fixed folder (tests); None = auto-detect
        self.roots = roots        # explicit list of folders; None = auto-detect
        self.cache_seconds = cache_seconds
        self.rescan_seconds = rescan_seconds
        self._files: dict[Path, _LogFile] = {}
        self._session_paths: dict[str, Path] = {}
        self._lock = threading.Lock()
        self._cached: tuple[float, tuple, dict] | None = None
        # Last full listing of the projects folder: (when, root, logs written since
        # that day's midnight). Between listings only these logs are re-read.
        self._listing: tuple[float, tuple, list[Path]] | None = None
        self._roots_checked: tuple[float, list[Path]] | None = None

    def _roots(self) -> list[Path]:
        if self.roots is not None:
            return list(self.roots)
        if self.root is not None:
            return [self.root]
        # Re-detect now and then (a new Desktop session folder can appear any time)
        mono = time.monotonic()
        if self._roots_checked is None or mono - self._roots_checked[0] >= self.rescan_seconds:
            self._roots_checked = (mono, log_roots() or [projects_dir()])
        return self._roots_checked[1]

    def _file(self, path: Path) -> _LogFile:
        lf = self._files.get(path)
        if lf is None:
            lf = self._files[path] = _LogFile(path)
        lf.refresh()
        return lf

    def _session_files(self, roots: list[Path], sid: str) -> list[Path]:
        """The session's own log plus any subagent logs kept beside it."""
        main = self._session_paths.get(sid)
        if main is None or not main.exists():
            found = find_session_log(sid, roots) if _UUID_RE.match(sid or "") else None
            if found is None:  # tolerate non-UUID ids (e.g. a custom --session-id)
                for r in roots:
                    hits = sorted(r.glob(f"*/{sid}.jsonl"))
                    if hits:
                        found = hits[0]
                        break
            if found is None:
                return []
            main = self._session_paths[sid] = found
        return [main] + sorted(main.with_suffix("").glob("**/*.jsonl"))

    def snapshot(self, panel_sessions: dict[str, str | None], now: datetime | None = None) -> dict:
        """Totals for today and for each panel's session.

        panel_sessions maps panel id -> Claude session id (or None if unknown).
        """
        key = tuple(sorted((k, v or "") for k, v in panel_sessions.items()))
        with self._lock:
            mono = time.monotonic()
            if (now is None and self._cached and self._cached[1] == key
                    and mono - self._cached[0] < self.cache_seconds):
                return self._cached[2]
            result = self._compute(panel_sessions, now)
            if now is None:
                self._cached = (mono, key, result)
            return result

    def _candidates(self, roots: list[Path]) -> list[Path]:
        """Logs that may hold entries from today.

        The whole folder is listed only every ``rescan_seconds``; in between, the
        logs that were already written today are enough.
        """
        mono = time.monotonic()
        lst = self._listing
        key = tuple(roots)
        if lst is None or lst[1] != key or mono - lst[0] >= self.rescan_seconds:
            paths = [p for r in roots if r.is_dir() for p in r.rglob("*.jsonl")]
            self._listing = (mono, key, paths)
            return paths
        return lst[2]

    def _compute(self, panel_sessions: dict, now: datetime | None) -> dict:
        roots = self._roots()
        local_now = (now or datetime.now(timezone.utc)).astimezone()
        today = local_now.date()
        midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

        panel_paths = {sid: self._session_files(roots, sid) if sid else []
                       for sid in set(panel_sessions.values())}
        candidates = dict.fromkeys(self._candidates(roots))
        for paths in panel_paths.values():
            candidates.update(dict.fromkeys(paths))  # a panel's new log counts today at once

        today_total = empty_totals()
        by_source: dict[str, dict] = {}
        seen: set[str] = set()
        written_today: list[Path] = []
        for path in candidates:
            try:
                if path.stat().st_mtime < midnight:
                    continue  # untouched since before today: nothing from today in it
            except OSError:
                continue
            written_today.append(path)
            label = _source_label(path, roots)
            for k, rec in self._file(path).records.items():
                if k in seen or rec["ts"] is None or rec["ts"].astimezone().date() != today:
                    continue
                seen.add(k)
                _add(today_total, rec)
                _add(by_source.setdefault(label, empty_totals()), rec)
        if self._listing is not None:
            # Keep only today's logs for the quick passes until the next full listing
            self._listing = (self._listing[0], tuple(roots), written_today)

        panels = {}
        for pid, sid in panel_sessions.items():
            session, last = empty_totals(), empty_totals()
            found = False
            if sid:
                files = [self._file(p) for p in panel_paths[sid]]
                found = bool(files)
                last_prompt = files[0].last_prompt if files else None
                seen_s: set[str] = set()
                for lf in files:
                    for k, rec in lf.records.items():
                        if k in seen_s:
                            continue
                        seen_s.add(k)
                        _add(session, rec)
                        if last_prompt and rec["ts"] and rec["ts"] >= last_prompt:
                            _add(last, rec)
            panels[pid] = {"session_id": sid, "found": found, "session": session, "last": last}

        # Forget logs that no longer count toward today or any open panel, so memory
        # doesn't grow with every log the app has ever read.
        keep = set(written_today).union(*panel_paths.values())
        self._files = {p: lf for p, lf in self._files.items() if p in keep}
        self._session_paths = {sid: p for sid, p in self._session_paths.items()
                               if sid in panel_paths}

        return {"date": today.isoformat(), "today": today_total, "panels": panels,
                "sources": [{"path": str(r), "tokens": by_source.get(str(r), {}).get("tokens", 0)}
                            for r in roots]}
