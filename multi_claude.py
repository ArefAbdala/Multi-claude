"""Multi-Claude Chat — web-based terminal multiplexer for Claude Code.

Each panel is a real interactive terminal running `claude`.
Uses xterm.js in the browser and PTY on the backend.
Run this file and open http://localhost:8765 in your browser.
"""

from __future__ import annotations

import asyncio
import json
import os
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

# ── HTML/JS Frontend ─────────────────────────────────────────────────────────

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
    padding: 8px 16px;
    background: var(--surface);
    border-bottom: 1px solid var(--border);
    flex-shrink: 0;
  }
  #header h1 { font-size: 16px; color: var(--accent); }
  #header .actions { display: flex; gap: 8px; align-items: center; }
  #header button, #header select {
    padding: 5px 12px;
    border: 1px solid var(--border);
    background: var(--surface2);
    color: var(--text);
    border-radius: var(--radius);
    cursor: pointer;
    font-size: 12px;
  }
  #header button:hover { background: var(--accent); }

  #panels {
    display: grid;
    flex: 1;
    overflow: hidden;
    gap: 1px;
    background: var(--border);
  }

  .panel {
    display: flex;
    flex-direction: column;
    background: var(--bg);
    min-width: 0;
    min-height: 0;
    overflow: hidden;
  }
  .panel.active .panel-header { background: var(--accent); }

  .panel-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 4px 10px;
    background: var(--surface2);
    border-bottom: 1px solid var(--border);
    font-size: 12px;
    flex-shrink: 0;
    gap: 8px;
    transition: background 0.15s;
  }
  .panel-header[draggable="true"] { cursor: grab; }
  .panel-header[draggable="true"]:active { cursor: grabbing; }
  .panel.dragging { opacity: 0.4; }
  .panel.drag-over { outline: 2px solid var(--accent); outline-offset: -2px; }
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

  .panel-body {
    flex: 1;
    position: relative;
    overflow: hidden;
  }
  .panel-body .xterm { height: 100%; }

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
  .modal .hint { font-size: 12px; color: var(--text-dim); margin-top: -4px; margin-bottom: 12px; }
  .modal .btn-row { display: flex; gap: 8px; justify-content: flex-end; }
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
    padding: 3px 16px;
    background: var(--surface);
    border-top: 1px solid var(--border);
    font-size: 11px;
    color: var(--text-dim);
    flex-shrink: 0;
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
    <label style="color:var(--text-dim);font-size:12px;margin:0">Layout:</label>
    <select id="layout-select" onchange="updateLayout()">
      <option value="1x1">1 panel</option>
      <option value="2x1">2 cols</option>
      <option value="1x2">2 rows</option>
      <option value="2x2" selected>2x2 grid</option>
      <option value="3x2">3x2 grid</option>
      <option value="3x3">3x3 grid</option>
    </select>
    <button onclick="promptAddPanel()">+ Add</button>
    <button onclick="removeActivePanel()">&#x2212; Remove</button>
    <button onclick="stopActivePanel()">Stop</button>
    <button onclick="restartActivePanel()">Restart</button>
    <span style="border-left:1px solid var(--border);height:20px"></span>
    <button onclick="promptSaveLayout()">Save Layout</button>
    <select id="saved-layouts" onchange="loadNamedLayout()" style="max-width:140px">
      <option value="">Load Layout...</option>
    </select>
    <button onclick="deleteNamedLayout()">Del</button>
    <span style="border-left:1px solid var(--border);height:20px"></span>
    <button onclick="resetLayout()">Reset All</button>
    <button onclick="restartApp()">Restart App</button>
  </div>
</div>

<div id="panels"></div>

<div id="shortcuts">
  <kbd>Ctrl+Shift+A</kbd> add &nbsp;
  <kbd>Ctrl+Shift+D</kbd> remove &nbsp;
  <kbd>Ctrl+Shift+S</kbd> stop &nbsp;
  <kbd>Ctrl+Shift+R</kbd> restart &nbsp;
  <kbd>Ctrl+Shift+&rarr;</kbd> next &nbsp;
  <kbd>Ctrl+Shift+&larr;</kbd> prev &nbsp;
  Click header to focus. Layout auto-saves.
</div>

<script>
var panels = [];
var activePanelIdx = -1;
var panelCounter = 0;
var dragSrcIdx = -1;

// ── Layout ───────────────────────────────────────────────────────────────

function updateLayout() {
  var sel = document.getElementById('layout-select').value;
  var container = document.getElementById('panels');
  var parts = sel.split('x');
  var cols = parseInt(parts[0]), rows = parseInt(parts[1]);
  container.style.gridTemplateColumns = 'repeat(' + cols + ', 1fr)';
  container.style.gridTemplateRows = 'repeat(' + rows + ', 1fr)';
  // Refit all terminals
  setTimeout(function() {
    panels.forEach(function(p) { if (p.fitAddon) p.fitAddon.fit(); });
  }, 50);
  saveLayout();
}

// ── Panel Management ─────────────────────────────────────────────────────

function createPanel(panelId, projectDir, model, name) {
  var container = document.getElementById('panels');
  var el = document.createElement('div');
  el.className = 'panel';
  el.setAttribute('data-id', panelId);

  var dn = projectDir.replace(/\\/g, '/').split('/').filter(Boolean).pop() || projectDir;
  var displayName = name || ('Claude ' + panelId + ' \u2014 ' + dn);

  el.innerHTML =
    '<div class="panel-header" draggable="true" onclick="setActivePanel(\'' + panelId + '\')">' +
      '<span class="title" ondblclick="renamePanel(\'' + panelId + '\', event)">' + esc(displayName) + '</span>' +
      '<span class="status disconnected">connecting</span>' +
    '</div>' +
    '<div class="panel-body" id="term-' + panelId + '"></div>';

  // Drag-to-reorder handlers
  el.addEventListener('dragstart', function(e) {
    dragSrcIdx = panels.findIndex(function(p) { return p.id === panelId; });
    el.classList.add('dragging');
    e.dataTransfer.effectAllowed = 'move';
  });
  el.addEventListener('dragend', function() {
    el.classList.remove('dragging');
    // Clean up any lingering drag-over highlights
    document.querySelectorAll('.panel.drag-over').forEach(function(p) {
      p.classList.remove('drag-over');
    });
  });
  el.addEventListener('dragover', function(e) {
    e.preventDefault();
    e.dataTransfer.dropEffect = 'move';
    el.classList.add('drag-over');
  });
  el.addEventListener('dragleave', function() {
    el.classList.remove('drag-over');
  });
  el.addEventListener('drop', function(e) {
    e.preventDefault();
    el.classList.remove('drag-over');
    var targetIdx = panels.findIndex(function(p) { return p.id === panelId; });
    if (dragSrcIdx < 0 || dragSrcIdx === targetIdx) return;
    // Reorder the panels array
    var moved = panels.splice(dragSrcIdx, 1)[0];
    panels.splice(targetIdx, 0, moved);
    // Reorder DOM to match
    var container = document.getElementById('panels');
    panels.forEach(function(p) { container.appendChild(p.element); });
    // Update active index
    activePanelIdx = panels.findIndex(function(p) { return p.element.classList.contains('active'); });
    saveLayout();
    // Refit terminals after reorder
    setTimeout(function() {
      panels.forEach(function(p) { if (p.fitAddon) p.fitAddon.fit(); });
    }, 50);
    dragSrcIdx = -1;
  });

  container.appendChild(el);

  // Create xterm.js terminal
  var term = new Terminal({
    cursorBlink: true,
    fontSize: 13,
    fontFamily: "'Cascadia Code', 'Consolas', 'Courier New', monospace",
    theme: {
      background: '#1a1a2e',
      foreground: '#eeeeee',
      cursor: '#e94560',
      selectionBackground: '#e9456040',
      black: '#1a1a2e',
      red: '#e94560',
      green: '#53d769',
      yellow: '#f5a623',
      blue: '#7eb6ff',
      magenta: '#c678dd',
      cyan: '#56b6c2',
      white: '#eeeeee',
      brightBlack: '#888888',
      brightRed: '#e94560',
      brightGreen: '#53d769',
      brightYellow: '#f5a623',
      brightBlue: '#7eb6ff',
      brightMagenta: '#c678dd',
      brightCyan: '#56b6c2',
      brightWhite: '#ffffff',
    },
    allowTransparency: true,
    scrollback: 5000,
  });

  var fitAddon = new FitAddon.FitAddon();
  term.loadAddon(fitAddon);

  var webLinksAddon = new WebLinksAddon.WebLinksAddon();
  term.loadAddon(webLinksAddon);

  var termContainer = el.querySelector('.panel-body');
  term.open(termContainer);

  // Fit after a brief delay to let the DOM settle
  setTimeout(function() { fitAddon.fit(); }, 100);

  // Connect WebSocket for this panel's PTY
  var wsUrl = 'ws://' + location.host + '/ws/terminal/' + panelId;
  var ws = new WebSocket(wsUrl);

  ws.binaryType = 'arraybuffer';

  ws.onopen = function() {
    // Send initial config
    ws.send(JSON.stringify({
      type: 'init',
      project_dir: projectDir,
      model: model,

      cols: term.cols,
      rows: term.rows,
    }));
    el.querySelector('.status').className = 'status connected';
    el.querySelector('.status').textContent = 'live';
  };

  ws.onmessage = function(event) {
    if (typeof event.data === 'string') {
      // Control message
      try {
        var msg = JSON.parse(event.data);
        if (msg.type === 'error') {
          term.write('\r\n\x1b[31mError: ' + msg.text + '\x1b[0m\r\n');
        }
      } catch(e) {
        term.write(event.data);
      }
    } else {
      // Binary PTY output
      var bytes = new Uint8Array(event.data);
      term.write(bytes);
    }
  };

  ws.onclose = function() {
    el.querySelector('.status').className = 'status disconnected';
    el.querySelector('.status').textContent = 'closed';
  };

  // Send user input to PTY
  term.onData(function(data) {
    if (ws.readyState === WebSocket.OPEN) {
      ws.send(data);
    }
  });

  // Handle terminal resize
  term.onResize(function(size) {
    if (ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: 'resize', cols: size.cols, rows: size.rows }));
    }
  });

  var panel = {
    id: panelId,
    element: el,
    term: term,
    fitAddon: fitAddon,
    ws: ws,
    projectDir: projectDir,
    model: model,
    name: displayName,
  };
  panels.push(panel);
  setActivePanel(panelId);
  updateLayout();
  saveLayout();
}

function setActivePanel(panelId) {
  activePanelIdx = panels.findIndex(function(p) { return p.id === panelId; });
  panels.forEach(function(p, i) {
    p.element.classList.toggle('active', i === activePanelIdx);
  });
  if (activePanelIdx >= 0) {
    panels[activePanelIdx].term.focus();
  }
}

function removeActivePanel() {
  if (panels.length <= 0) return;
  var panel = panels[activePanelIdx];
  if (panel.ws.readyState === WebSocket.OPEN) {
    panel.ws.close();
  }
  panel.term.dispose();
  panel.element.remove();
  panels.splice(activePanelIdx, 1);
  if (activePanelIdx >= panels.length) activePanelIdx = panels.length - 1;
  if (panels.length > 0) {
    setActivePanel(panels[activePanelIdx].id);
  }
  updateLayout();
  if (panels.length === 0) { clearLayout(); } else { saveLayout(); }
}

function stopActivePanel() {
  if (panels.length <= 0 || activePanelIdx < 0) return;
  var panel = panels[activePanelIdx];
  if (panel.ws.readyState === WebSocket.OPEN) {
    panel.ws.close();
  }
}

function renamePanel(panelId, event) {
  event.stopPropagation();
  var panel = panels.find(function(p) { return p.id === panelId; });
  if (!panel) return;
  var titleEl = panel.element.querySelector('.title');
  var newName = prompt('Rename panel:', panel.name);
  if (newName !== null && newName.trim() !== '') {
    panel.name = newName.trim();
    titleEl.textContent = panel.name;
    saveLayout();
  }
}

function restartActivePanel() {
  if (panels.length <= 0 || activePanelIdx < 0) return;
  var panel = panels[activePanelIdx];
  var projectDir = panel.projectDir;
  var model = panel.model;
  var panelId = panel.id;

  // Kill existing session
  if (panel.ws.readyState === WebSocket.OPEN) {
    panel.ws.close();
  }

  // Clear terminal and reconnect
  var el = panel.element;
  panel.term.clear();
  el.querySelector('.status').className = 'status disconnected';
  el.querySelector('.status').textContent = 'restarting';
  var wsUrl = 'ws://' + location.host + '/ws/terminal/' + panelId;
  var ws = new WebSocket(wsUrl);
  ws.binaryType = 'arraybuffer';

  ws.onopen = function() {
    ws.send(JSON.stringify({
      type: 'init',
      project_dir: projectDir,
      model: model,

      cols: panel.term.cols,
      rows: panel.term.rows,
    }));
    el.querySelector('.status').className = 'status connected';
    el.querySelector('.status').textContent = 'live';
  };

  ws.onmessage = function(event) {
    if (typeof event.data === 'string') {
      try {
        var msg = JSON.parse(event.data);
        if (msg.type === 'error') {
          panel.term.write('\r\n\x1b[31mError: ' + msg.text + '\x1b[0m\r\n');
        }
      } catch(e) {
        panel.term.write(event.data);
      }
    } else {
      panel.term.write(new Uint8Array(event.data));
    }
  };

  ws.onclose = function() {
    el.querySelector('.status').className = 'status disconnected';
    el.querySelector('.status').textContent = 'closed';
  };

  panel.term.onData(function(data) {
    if (ws.readyState === WebSocket.OPEN) {
      ws.send(data);
    }
  });

  panel.term.onResize(function(size) {
    if (ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: 'resize', cols: size.cols, rows: size.rows }));
    }
  });

  panel.ws = ws;
}

function esc(text) {
  return text.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
}

// ── Modal ────────────────────────────────────────────────────────────────

function promptAddPanel() {
  var overlay = document.createElement('div');
  overlay.className = 'modal-overlay';
  overlay.innerHTML =
    '<div class="modal">' +
      '<h2>New Claude Terminal</h2>' +
      '<label>Tab Name</label>' +
      '<input type="text" id="name-input" placeholder="e.g. Frontend, Backend, Tests" />' +
      '<div class="hint">Optional — defaults to directory name</div>' +
      '<label>Project Directory</label>' +
      '<input type="text" id="dir-input" placeholder="C:\\Users\\arefa\\myproject" />' +
      '<div class="hint">The working directory for this Claude instance</div>' +
      '<label>Model</label>' +
      '<select id="model-input">' +
        '<option value="sonnet" selected>Sonnet</option>' +
        '<option value="opus">Opus</option>' +
        '<option value="haiku">Haiku</option>' +
      '</select>' +
      '<div class="btn-row">' +
        '<button onclick="closeModal()">Cancel</button>' +
        '<button class="primary" onclick="submitAddPanel()">Create</button>' +
      '</div>' +
    '</div>';
  document.body.appendChild(overlay);

  var nameInput = document.getElementById('name-input');
  var input = document.getElementById('dir-input');
  setTimeout(function() { nameInput.focus(); }, 50);

  nameInput.addEventListener('keydown', function(e) {
    if (e.key === 'Escape') { closeModal(); }
  });
  input.addEventListener('keydown', function(e) {
    if (e.key === 'Enter') { e.preventDefault(); submitAddPanel(); }
    if (e.key === 'Escape') { closeModal(); }
  });

  overlay.addEventListener('click', function(e) {
    if (e.target === overlay) closeModal();
  });
}

function submitAddPanel() {
  var nameInput = document.getElementById('name-input');
  var input = document.getElementById('dir-input');
  var modelSel = document.getElementById('model-input');
  var path = input.value.trim();
  if (!path) return;
  var model = modelSel.value;
  var name = nameInput.value.trim() || null;
  panelCounter++;
  closeModal();
  createPanel(String(panelCounter), path, model, name);
}

function closeModal() {
  var overlay = document.querySelector('.modal-overlay');
  if (overlay) document.body.removeChild(overlay);
}

// ── Keyboard Shortcuts ───────────────────────────────────────────────────

document.addEventListener('keydown', function(e) {
  if (e.ctrlKey && e.shiftKey && e.key === 'A') {
    e.preventDefault();
    promptAddPanel();
  }
  if (e.ctrlKey && e.shiftKey && e.key === 'D') {
    e.preventDefault();
    removeActivePanel();
  }
  if (e.ctrlKey && e.shiftKey && e.key === 'S') {
    e.preventDefault();
    stopActivePanel();
  }
  if (e.ctrlKey && e.shiftKey && e.key === 'R') {
    e.preventDefault();
    restartActivePanel();
  }
  if (e.ctrlKey && e.shiftKey && e.key === 'ArrowRight') {
    e.preventDefault();
    if (panels.length > 1) {
      var next = (activePanelIdx + 1) % panels.length;
      setActivePanel(panels[next].id);
    }
  }
  if (e.ctrlKey && e.shiftKey && e.key === 'ArrowLeft') {
    e.preventDefault();
    if (panels.length > 1) {
      var prev = (activePanelIdx - 1 + panels.length) % panels.length;
      setActivePanel(panels[prev].id);
    }
  }
});

// ── Resize handling ──────────────────────────────────────────────────────

var resizeTimer;
window.addEventListener('resize', function() {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(function() {
    panels.forEach(function(p) { if (p.fitAddon) p.fitAddon.fit(); });
  }, 100);
});

// ── Layout Persistence ───────────────────────────────────────────────────

var STORAGE_KEY = 'multiClaudeLayout';
var SAVED_LAYOUTS_KEY = 'multiClaudeSavedLayouts';

function getCurrentLayoutData() {
  return {
    layout: document.getElementById('layout-select').value,
    panels: panels.map(function(p) {
      return { projectDir: p.projectDir, model: p.model, name: p.name };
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
    var raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return null;
    return JSON.parse(raw);
  } catch(e) { return null; }
}

function clearLayout() {
  try { localStorage.removeItem(STORAGE_KEY); } catch(e) {}
}

function resetLayout() {
  // Tear down all panels in-place
  while (panels.length > 0) {
    var p = panels.pop();
    if (p.ws.readyState === WebSocket.OPEN) p.ws.close();
    p.term.dispose();
    p.element.remove();
  }
  activePanelIdx = -1;
  panelCounter = 0;
  clearLayout();
  document.getElementById('layout-select').value = '2x2';
  updateLayout();
  promptAddPanel();
}

// ── Named Layout Presets ─────────────────────────────────────────────────

function getSavedLayouts() {
  try {
    var raw = localStorage.getItem(SAVED_LAYOUTS_KEY);
    return raw ? JSON.parse(raw) : {};
  } catch(e) { return {}; }
}

function setSavedLayouts(obj) {
  try { localStorage.setItem(SAVED_LAYOUTS_KEY, JSON.stringify(obj)); } catch(e) {}
}

function refreshLayoutDropdown() {
  var sel = document.getElementById('saved-layouts');
  var layouts = getSavedLayouts();
  var names = Object.keys(layouts).sort();
  sel.innerHTML = '<option value="">Load Layout...</option>';
  names.forEach(function(name) {
    var opt = document.createElement('option');
    opt.value = name;
    opt.textContent = name;
    sel.appendChild(opt);
  });
}

function promptSaveLayout() {
  if (panels.length === 0) { alert('No panels to save.'); return; }
  var overlay = document.createElement('div');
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
  var input = document.getElementById('layout-name-input');
  setTimeout(function() { input.focus(); }, 50);
  input.addEventListener('keydown', function(e) {
    if (e.key === 'Enter') { e.preventDefault(); submitSaveLayout(); }
    if (e.key === 'Escape') { closeModal(); }
  });
  overlay.addEventListener('click', function(e) {
    if (e.target === overlay) closeModal();
  });
}

function submitSaveLayout() {
  var input = document.getElementById('layout-name-input');
  var name = input.value.trim();
  if (!name) return;
  var layouts = getSavedLayouts();
  layouts[name] = getCurrentLayoutData();
  setSavedLayouts(layouts);
  refreshLayoutDropdown();
  closeModal();
}

function loadNamedLayout() {
  var sel = document.getElementById('saved-layouts');
  var name = sel.value;
  if (!name) return;
  var layouts = getSavedLayouts();
  var data = layouts[name];
  if (!data || !data.panels || data.panels.length === 0) return;

  // Tear down existing panels
  while (panels.length > 0) {
    var p = panels.pop();
    if (p.ws.readyState === WebSocket.OPEN) p.ws.close();
    p.term.dispose();
    p.element.remove();
  }
  activePanelIdx = -1;

  // Restore
  document.getElementById('layout-select').value = data.layout || '2x2';
  updateLayout();
  data.panels.forEach(function(cfg) {
    panelCounter++;
    createPanel(String(panelCounter), cfg.projectDir, cfg.model, cfg.name || null);
  });
  if (typeof data.activeIdx === 'number' && data.activeIdx >= 0 && data.activeIdx < panels.length) {
    setActivePanel(panels[data.activeIdx].id);
  }
  sel.value = '';
}

function deleteNamedLayout() {
  var sel = document.getElementById('saved-layouts');
  var name = sel.value;
  if (!name) { alert('Select a saved layout to delete.'); return; }
  var layouts = getSavedLayouts();
  delete layouts[name];
  setSavedLayouts(layouts);
  refreshLayoutDropdown();
}

// ── Restart App ──────────────────────────────────────────────────────────

function restartApp() {
  if (!confirm('Restart the server? All running sessions will be terminated.')) return;
  fetch('/restart', { method: 'POST' }).then(function() {
    document.body.innerHTML = '<div style="display:flex;align-items:center;justify-content:center;height:100vh;color:#e94560;font-size:18px;">Restarting server... reconnecting in a few seconds.</div>';
    // Poll until server is back
    var attempts = 0;
    var poll = setInterval(function() {
      attempts++;
      fetch('/').then(function(r) {
        if (r.ok) { clearInterval(poll); location.reload(); }
      }).catch(function() {});
      if (attempts > 30) { clearInterval(poll); location.reload(); }
    }, 1000);
  }).catch(function() {
    alert('Failed to contact server.');
  });
}

// ── Boot ─────────────────────────────────────────────────────────────────

refreshLayoutDropdown();
var saved = loadLayout();
if (saved && saved.panels && saved.panels.length > 0) {
  document.getElementById('layout-select').value = saved.layout || '2x2';
  updateLayout();
  saved.panels.forEach(function(cfg) {
    panelCounter++;
    createPanel(String(panelCounter), cfg.projectDir, cfg.model, cfg.name || null);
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


# ── Backend: per-panel PTY WebSocket ─────────────────────────────────────────


@app.get("/")
async def index():
    return HTMLResponse(HTML_PAGE)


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

    # Wait for init message with project_dir and model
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
    model = init.get("model", "sonnet")
    cols = init.get("cols", 80)
    rows = init.get("rows", 24)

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

    # Build env
    env = os.environ.copy()
    env.pop("CLAUDECODE", None)

    # Build command args
    cmd = [CLAUDE_CLI, "--model", model]

    # Spawn PTY with claude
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

    loop = asyncio.get_event_loop()
    closed = threading.Event()

    # Reader thread: PTY stdout -> WebSocket
    def reader():
        try:
            while not closed.is_set() and pty.isalive():
                try:
                    data = pty.read(4096)
                    if data:
                        asyncio.run_coroutine_threadsafe(
                            websocket.send_bytes(data.encode("utf-8", errors="replace")
                                                 if isinstance(data, str) else data),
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
                # Check if it's a JSON control message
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
                # Regular text input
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
