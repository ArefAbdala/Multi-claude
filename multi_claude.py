"""Multi-Claude Chat — web-based terminal multiplexer for Claude Code.

Each panel is a real interactive terminal running `claude`.
Uses xterm.js in the browser and PTY on the backend.
Run this file and open http://localhost:8765 in your browser.
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import sys
import threading
from pathlib import Path

import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from winpty import PtyProcess

app = FastAPI()

CLAUDE_CLI = shutil.which("claude")


@app.get("/")
async def index():
    return HTMLResponse(HTML_PAGE)


@app.get("/api/cwd")
async def get_cwd():
    """Return the server's current working directory for modal default."""
    return {"cwd": str(Path.cwd())}


@app.post("/restart")
async def restart_server():
    """Restart the entire application process."""
    async def _do_restart():
        await asyncio.sleep(0.5)
        argv = sys.argv[:]
        if "--no-browser" not in argv:
            argv.append("--no-browser")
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
                except EOFError:
                    break
                except Exception:
                    break
        finally:
            if not closed.is_set():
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
                    if ctrl.get("type") == "resize":
                        try:
                            pty.setwinsize(ctrl["rows"], ctrl["cols"])
                        except Exception:
                            pass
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
</style>
</head>
<body>

<div id="header">
  <h1>Multi-Claude Terminal</h1>
  <div class="actions">
    <label>Layout:</label>
    <select id="layout-select" onchange="updateLayout()">
      <option value="1x1">1 panel</option>
      <option value="2x1">2 cols</option>
      <option value="1x2">2 rows</option>
      <option value="2x2" selected>2x2 grid</option>
      <option value="3x2">3x2 grid</option>
      <option value="3x3">3x3 grid</option>
    </select>
    <button onclick="promptAddPanel()">+ Add</button>
    <button onclick="duplicateActivePanel()" title="Duplicate active panel (same dir/model)">Dup</button>
    <button onclick="removeActivePanel()">&#x2212; Remove</button>
    <button onclick="stopActivePanel()">Stop</button>
    <button onclick="restartActivePanel()">Restart</button>
    <span class="sep"></span>
    <button id="broadcast-btn" onclick="toggleBroadcast()" title="Send keystrokes to ALL panels simultaneously">Broadcast</button>
    <button onclick="changeFontSize(-1)" title="Decrease font size (all panels)">A&#x2212;</button>
    <button onclick="changeFontSize(1)" title="Increase font size (all panels)">A+</button>
    <span class="sep"></span>
    <button onclick="promptSaveLayout()">Save Layout</button>
    <select id="saved-layouts" onchange="loadNamedLayout()" style="max-width:140px">
      <option value="">Load Layout...</option>
    </select>
    <button onclick="deleteNamedLayout()">Del</button>
    <span class="sep"></span>
    <button onclick="resetLayout()">Reset All</button>
    <button onclick="restartApp()">Restart App</button>
  </div>
</div>

<div id="panels"></div>

<div id="shortcuts">
  <kbd>Ctrl+Shift+A</kbd> add &nbsp;
  <kbd>Ctrl+Shift+P</kbd> dup &nbsp;
  <kbd>Ctrl+Shift+D</kbd> remove &nbsp;
  <kbd>Ctrl+Shift+S</kbd> stop &nbsp;
  <kbd>Ctrl+Shift+R</kbd> restart &nbsp;
  <kbd>Ctrl+Shift+&rarr;/&larr;</kbd> next/prev &nbsp;
  <kbd>Ctrl+F</kbd> search &nbsp;
  Dbl-click title to rename &bull; Drag header to reorder
</div>

<script>
// ── State ─────────────────────────────────────────────────────────────────────
let panels = [];
let activePanelIdx = -1;
let dragSrcIdx = -1;
let broadcastMode = false;
let currentFontSize = 13;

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
    setTimeout(function() {
      if (!panel.manualClose) connectWebSocket(panel, retryCount + 1);
    }, delay);
  };

  panel.ws = ws;

  // Caller can invoke panel.closeWs() to teardown cleanly (no auto-reconnect)
  panel.closeWs = function() {
    alreadyClosed = true;
    dataDispose.dispose();
    resizeDispose.dispose();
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
    '<div class="panel-header" draggable="true" title="' + esc(projectDir) + '">' +
      '<span class="title" ondblclick="renamePanel(\'' + panelId + '\', event)">' + esc(displayName) + '</span>' +
      '<span class="status disconnected">connecting</span>' +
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
    activePanelIdx = panels.findIndex(function(p) { return p.element.classList.contains('active'); });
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
  activePanelIdx = panels.findIndex(function(p) { return p.id === panelId; });
  panels.forEach(function(p, i) {
    p.element.classList.toggle('active', i === activePanelIdx);
  });
  if (activePanelIdx >= 0) panels[activePanelIdx].term.focus();
}

function removeActivePanel() {
  // Guard: nothing to remove, or bad index
  if (panels.length === 0 || activePanelIdx < 0 || activePanelIdx >= panels.length) return;
  const panel = panels[activePanelIdx];
  panel.manualClose = true;
  if (panel.closeWs) panel.closeWs();
  panel.term.dispose();
  panel.element.remove();
  panels.splice(activePanelIdx, 1);
  if (activePanelIdx >= panels.length) activePanelIdx = panels.length - 1;
  if (panels.length > 0) {
    setActivePanel(panels[activePanelIdx].id);
  } else {
    activePanelIdx = -1;
  }
  updateLayout();
  panels.length === 0 ? clearLayout() : saveLayout();
}

function stopActivePanel() {
  if (activePanelIdx < 0 || activePanelIdx >= panels.length) return;
  const panel = panels[activePanelIdx];
  panel.manualClose = true;
  if (panel.closeWs) panel.closeWs();
}

function restartActivePanel() {
  if (activePanelIdx < 0 || activePanelIdx >= panels.length) return;
  const panel = panels[activePanelIdx];
  panel.manualClose = false;
  if (panel.closeWs) panel.closeWs();
  panel.term.clear();
  updatePanelStatus(panel, 'restarting\u2026', 'disconnected');
  connectWebSocket(panel, 0);
}

function duplicateActivePanel() {
  if (activePanelIdx < 0 || activePanelIdx >= panels.length) return;
  const p = panels[activePanelIdx];
  createPanel(genId(), p.projectDir, p.model, null, p.flags.slice());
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
}

// ── Search ────────────────────────────────────────────────────────────────────

function toggleSearchBar(panel) {
  if (!panel || !panel.searchAddon) return;
  const existing = panel.element.querySelector('.search-bar');
  if (existing) { existing.remove(); panel.term.focus(); return; }

  const bar = document.createElement('div');
  bar.className = 'search-bar';
  bar.innerHTML =
    '<input type="text" id="si-' + panel.id + '" placeholder="Search\u2026" />' +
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
  // Fetch server CWD to pre-populate directory field
  fetch('/api/cwd')
    .then(function(r) { return r.json(); })
    .catch(function() { return { cwd: '' }; })
    .then(function(data) {
      const defaultDir = defaults.projectDir || data.cwd || '';
      const defaultModel = defaults.model || 'claude-sonnet-4-6';
      const defaultFlags = (defaults.flags || []).join(' ');

      const overlay = document.createElement('div');
      overlay.className = 'modal-overlay';
      overlay.innerHTML =
        '<div class="modal">' +
          '<h2>New Claude Terminal</h2>' +
          '<label>Tab Name</label>' +
          '<input type="text" id="name-input" placeholder="e.g. Frontend, Backend, Tests" />' +
          '<div class="hint">Optional \u2014 defaults to directory name</div>' +
          '<label>Project Directory</label>' +
          '<input type="text" id="dir-input" value="' + esc(defaultDir) + '" placeholder="e.g. C:\\Users\\you\\myproject" />' +
          '<div class="hint">Working directory for this Claude instance</div>' +
          '<label>Model</label>' +
          '<select id="model-input">' +
            '<option value="claude-sonnet-4-6"' + (defaultModel === 'claude-sonnet-4-6' ? ' selected' : '') + '>Sonnet 4.6 (default)</option>' +
            '<option value="claude-opus-4-6"' + (defaultModel === 'claude-opus-4-6' ? ' selected' : '') + '>Opus 4.6</option>' +
            '<option value="claude-haiku-4-5"' + (defaultModel === 'claude-haiku-4-5' ? ' selected' : '') + '>Haiku 4.5</option>' +
            '<option value="sonnet"' + (defaultModel === 'sonnet' ? ' selected' : '') + '>Sonnet (shorthand)</option>' +
            '<option value="opus"' + (defaultModel === 'opus' ? ' selected' : '') + '>Opus (shorthand)</option>' +
            '<option value="haiku"' + (defaultModel === 'haiku' ? ' selected' : '') + '>Haiku (shorthand)</option>' +
          '</select>' +
          '<label>Extra Flags <span style="font-weight:normal;font-size:11px">(optional)</span></label>' +
          '<input type="text" id="flags-input" value="' + esc(defaultFlags) + '" placeholder="e.g. --dangerously-skip-permissions --verbose" />' +
          '<div class="hint">Space-separated flags passed directly to <code style="font-size:11px">claude</code></div>' +
          '<div class="btn-row">' +
            '<button onclick="closeModal()">Cancel</button>' +
            '<button class="primary" onclick="submitAddPanel()">Create</button>' +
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
      case 'ArrowRight':
        e.preventDefault();
        if (panels.length > 1) setActivePanel(panels[(activePanelIdx + 1) % panels.length].id);
        break;
      case 'ArrowLeft':
        e.preventDefault();
        if (panels.length > 1)
          setActivePanel(panels[(activePanelIdx - 1 + panels.length) % panels.length].id);
        break;
    }
  }
  // Ctrl+F opens search in active panel (not Ctrl+Shift+F — that's for browser search)
  if (e.ctrlKey && !e.shiftKey && e.key === 'f') {
    if (activePanelIdx >= 0 && activePanelIdx < panels.length) {
      e.preventDefault();
      toggleSearchBar(panels[activePanelIdx]);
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
  return {
    layout: document.getElementById('layout-select').value,
    panels: panels.map(function(p) {
      return { projectDir: p.projectDir, model: p.model, name: p.name, flags: p.flags || [] };
    }),
    activeIdx: activePanelIdx,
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
  activePanelIdx = -1;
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
      '<label>Layout Name</label>' +
      '<input type="text" id="layout-name-input" placeholder="My workspace" />' +
      '<div class="hint">Give this panel configuration a name to restore it later</div>' +
      '<div class="btn-row">' +
        '<button onclick="closeModal()">Cancel</button>' +
        '<button class="primary" onclick="submitSaveLayout()">Save</button>' +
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
  activePanelIdx = -1;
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
