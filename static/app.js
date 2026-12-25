// Every call to this server that is not a GET carries this run's secret (see API_TOKEN in multi_claude.py).
const MC_TOKEN = (document.querySelector('meta[name="mc-token"]') || {}).content || '';
const _nativeFetch = window.fetch.bind(window);
window.fetch = function(url, opts) {
  opts = opts || {};
  var method = (opts.method || 'GET').toUpperCase();
  if (typeof url === 'string' && url.charAt(0) === '/' && url.charAt(1) !== '/' && method !== 'GET' && method !== 'HEAD') {
    opts.headers = Object.assign({}, opts.headers, { 'X-MC-Token': MC_TOKEN });
  }
  return _nativeFetch(url, opts);
};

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
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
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
    panel._lastInput = Date.now();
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
      resume_session: panel.sessionId || null,
      cols: panel.term.cols,
      rows: panel.term.rows,
    }));
    updatePanelStatus(panel, 'ready', 'connected');
  };

  ws.onmessage = function(event) {
    if (typeof event.data === 'string') {
      try {
        const msg = JSON.parse(event.data);
        if (msg.type === 'error') {
          panel.term.write('\r\n\x1b[31mError: ' + msg.text + '\x1b[0m\r\n');
        } else if (msg.type === 'session') {
          panel.sessionId = msg.session_id;  // remembered so a reload or reconnect resumes it
          saveLayout();
        }
      } catch(e) { panel.term.write(event.data); }
    } else {
      panel.term.write(new Uint8Array(event.data));
      if (window.noteOutput) noteOutput(panel);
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

function createPanel(panelId, projectDir, model, name, flags, sessionId, insertAt) {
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
      '<button class="hdr-btn" onclick="pasteClipboardImage(\'' + panelId + '\'); event.stopPropagation();" title="Paste the image on your clipboard into this session (or press Ctrl+V, or drop an image file here)">\u{1F5BC}</button>' +
      '<button class="hdr-btn" onclick="syncContext(\'' + panelId + '\'); event.stopPropagation();" title="Sync context from other sessions">\u21C4</button>' +
      '<span class="ext-btns">' +
        '<button class="hdr-btn ext-btn" onclick="extendPanel(\'' + panelId + '\', \'left\'); event.stopPropagation();" data-dir="left" title="Extend this session to the left (hides what is there)">\u2190</button>' +
        '<button class="hdr-btn ext-btn" onclick="extendPanel(\'' + panelId + '\', \'up\'); event.stopPropagation();" data-dir="up" title="Extend this session up (hides what is there)">\u2191</button>' +
        '<button class="hdr-btn ext-btn" onclick="extendPanel(\'' + panelId + '\', \'down\'); event.stopPropagation();" data-dir="down" title="Extend this session down (hides what is there)">\u2193</button>' +
        '<button class="hdr-btn ext-btn" onclick="extendPanel(\'' + panelId + '\', \'right\'); event.stopPropagation();" data-dir="right" title="Extend this session to the right (hides what is there)">\u2192</button>' +
        '<button class="hdr-btn ext-btn ext-undo" onclick="extendPanel(\'' + panelId + '\', \'undo\'); event.stopPropagation();" title="Undo the last extend (brings back one hidden cell)">\u21B6</button>' +
        '<button class="hdr-btn ext-btn ext-reset" onclick="extendPanel(\'' + panelId + '\', \'reset\'); event.stopPropagation();" title="Shrink back to one cell and show the hidden sessions">\u2921</button>' +
      '</span>' +
      '<button class="hdr-btn" onclick="openPanelMenu(\'' + panelId + '\', event); event.stopPropagation();" title="Add a session next to this one (left / right / up / down). Also: right-click the panel">\u229E</button>' +
      '<button class="hdr-btn" onclick="toggleMaximize(\'' + panelId + '\'); event.stopPropagation();" title="Maximize / restore">&#x26F6;</button>' +
    '</div>' +
    '<div class="panel-body" id="term-' + panelId + '"></div>';

  // Right-click anywhere on the panel: session menu (Shift+right-click keeps the browser menu)
  el.addEventListener('contextmenu', function(e) {
    if (e.shiftKey) return;
    e.preventDefault();
    openPanelMenu(panelId, e);
  }, true);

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
    const hasFiles = e.dataTransfer.types && Array.prototype.indexOf.call(e.dataTransfer.types, 'Files') >= 0;
    e.dataTransfer.dropEffect = hasFiles ? 'copy' : 'move';
    el.classList.add('drag-over');
  });
  el.addEventListener('dragleave', function(e) {
    // Only remove highlight when cursor leaves the panel entirely
    if (!el.contains(e.relatedTarget)) el.classList.remove('drag-over');
  });
  // Paste images (Ctrl+V) into the terminal; text paste is left to xterm.
  el.addEventListener('paste', function(e) {
    const files = imageFilesFrom(e.clipboardData);
    if (!files.length) return;
    e.preventDefault();
    e.stopPropagation();
    files.forEach(function(f) { uploadPastedImage(panelId, f); });
  }, true);

  el.addEventListener('drop', function(e) {
    e.preventDefault();
    el.classList.remove('drag-over');
    // Image files dropped from the desktop are pasted; panel reordering carries no files.
    const dropped = imageFilesFrom(e.dataTransfer);
    if (dropped.length) {
      dropped.forEach(function(f) { uploadPastedImage(panelId, f); });
      return;
    }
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

  const refEl = (typeof insertAt === 'number' && insertAt >= 0 && insertAt < panels.length) ? panels[insertAt].element : null;
  container.insertBefore(el, refEl);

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
    sessionId: sessionId || null,
  };

  if (refEl) panels.splice(insertAt, 0, panel); else panels.push(panel);
  connectWebSocket(panel, 0);
  setActivePanel(panelId);
  updateLayout();
  saveLayout();
}

// A small thumbnail in the panel corner confirms what was pasted; it fades after a few seconds.
function showPasteChip(panel, file) {
  const url = URL.createObjectURL(file);
  const chip = document.createElement('div');
  chip.className = 'paste-chip';
  chip.innerHTML = '<img alt="" src="' + url + '"><span>Image added to prompt</span>';
  panel.element.appendChild(chip);
  setTimeout(function() { chip.remove(); URL.revokeObjectURL(url); }, 5000);
}

function imageFilesFrom(dt) {
  if (!dt || !dt.files) return [];
  return Array.prototype.filter.call(dt.files, function(f) {
    return /^image\/(png|jpeg|gif|webp|bmp)$/.test(f.type);
  });
}

function uploadPastedImage(panelId, file) {
  const panel = panels.find(function(p) { return p.id === panelId; });
  fetch('/api/panels/' + encodeURIComponent(panelId) + '/paste-image', {
    method: 'POST',
    headers: { 'Content-Type': file.type },
    body: file,
  }).then(function(r) {
    if (!r.ok) throw new Error('HTTP ' + r.status);
    if (panel) { showPasteChip(panel, file); panel.term.focus(); }
  }).catch(function(err) {
    alert('Image paste failed: ' + err.message);
  });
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
  panel.sessionId = null;  // an explicit restart starts a fresh conversation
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
  const rows = Math.max(parseInt(parts[1]), Math.ceil(panels.length / cols));
  container.style.gridTemplateColumns = 'repeat(' + cols + ', 1fr)';
  container.style.gridTemplateRows = 'repeat(' + rows + ', 1fr)';
  applyExtents(cols, rows);
  setTimeout(function() {
    panels.forEach(function(p) { if (p.fitAddon) p.fitAddon.fit(); });
  }, 50);
  saveLayout();
}

// ── Extend a panel over its neighbours ───────────────────────────────────────
// panel.ext = {left, right, up, down}: extra grid cells the panel covers. Panels
// whose cell falls inside an extended panel are hidden (their sessions keep running).

function extRect(p, i, cols, rows) {
  const e = p.ext, r = Math.floor(i / cols), c = i % cols;
  const r0 = Math.max(0, r - e.up), r1 = Math.min(rows - 1, r + e.down);
  const c0 = Math.max(0, c - e.left), c1 = Math.min(cols - 1, c + e.right);
  return { r0: r0, r1: r1, c0: c0, c1: c1 };
}

function rectsOverlap(a, b) {
  return a.r0 <= b.r1 && b.r0 <= a.r1 && a.c0 <= b.c1 && b.c0 <= a.c1;
}

function extIsSet(p) {
  const e = p.ext;
  return !!e && (e.left || e.right || e.up || e.down);
}

function applyExtents(cols, rows) {
  const rects = [];
  panels.forEach(function(p, i) {
    const r = Math.floor(i / cols), c = i % cols;
    let rc = { r0: r, r1: r, c0: c, c1: c };
    if (extIsSet(p)) {
      rc = extRect(p, i, cols, rows);
      // Keep extents disjoint: an older one that now collides is dropped
      const clash = rects.some(function(o) { return o.panel !== p && rectsOverlap(o.rc, rc); });
      if (clash) { p.ext = { left: 0, right: 0, up: 0, down: 0 }; p.extHist = []; rc = { r0: r, r1: r, c0: c, c1: c }; }
    }
    rects.push({ panel: p, rc: rc, extended: extIsSet(p) });
  });
  panels.forEach(function(p, i) {
    const rc = rects[i].rc;
    const hidden = rects.some(function(o, j) {
      if (j === i || !o.extended) return false;
      const r = Math.floor(i / cols), c = i % cols;
      return r >= o.rc.r0 && r <= o.rc.r1 && c >= o.rc.c0 && c <= o.rc.c1;
    });
    p.element.classList.toggle('ext-hidden', hidden);
    p.element.classList.toggle('extended', rects[i].extended);
    // Grey out arrows that point at the edge of the grid (nothing left to cover)
    const r = Math.floor(i / cols), c = i % cols, e = p.ext || { left: 0, right: 0, up: 0, down: 0 };
    const room = { left: c - e.left, right: cols - 1 - c - e.right, up: r - e.up, down: rows - 1 - r - e.down };
    p.element.querySelectorAll('.ext-btn[data-dir]').forEach(function(b) {
      const none = room[b.getAttribute('data-dir')] <= 0;
      b.disabled = none;
      b.style.opacity = none ? '0.25' : '';
      b.style.cursor = none ? 'default' : '';
    });
    p.element.style.gridRow = (rc.r0 + 1) + ' / ' + (rc.r1 + 2);
    p.element.style.gridColumn = (rc.c0 + 1) + ' / ' + (rc.c1 + 2);
  });
}

function extendPanel(panelId, dir) {
  const idx = panels.findIndex(function(p) { return p.id === panelId; });
  if (idx < 0) return;
  const p = panels[idx];
  const cols = layoutCols();
  const rows = Math.max(parseInt(document.getElementById('layout-select').value.split('x')[1]) || 1, Math.ceil(panels.length / cols));
  const r = Math.floor(idx / cols), c = idx % cols;
  if (!p.ext) p.ext = { left: 0, right: 0, up: 0, down: 0 };
  if (!p.extHist) p.extHist = [];
  if (dir === 'reset') { p.ext = { left: 0, right: 0, up: 0, down: 0 }; p.extHist = []; }
  else if (dir === 'undo') {
    const last = p.extHist.pop();
    if (!last) return;
    if (p.ext[last] > 0) p.ext[last]--;
  } else {
    // Grow the grid if the panel is already at its edge in a horizontal direction
    const limit = { left: c, right: cols - 1 - c, up: r, down: rows - 1 - r }[dir];
    if (p.ext[dir] >= limit) return;
    p.ext[dir]++;
    p.extHist.push(dir);
  }
  setActivePanel(panelId);
  updateLayout();
}

// ── Add session next to a panel + panel context menu ─────────────────────────

function layoutCols() {
  return parseInt(document.getElementById('layout-select').value.split('x')[0]) || 1;
}

// Panels flow row by row, so a neighbour is an index offset: left/right = +-1, up/down = +-cols.
function addSessionNextTo(panelId, dir) {
  const idx = panels.findIndex(function(p) { return p.id === panelId; });
  if (idx < 0) return;
  const src = panels[idx];
  if ((dir === 'left' || dir === 'right') && layoutCols() === 1) {
    document.getElementById('layout-select').value = '2x1';
    updateLayout();
  }
  const cols = layoutCols();
  let at;
  if (dir === 'left') at = idx;
  else if (dir === 'right') at = idx + 1;
  else if (dir === 'up') at = idx >= cols ? idx - cols : idx;   // top row: push this panel down
  else at = Math.min(idx + cols, panels.length);
  promptAddPanel({ projectDir: src.projectDir, model: src.model, flags: src.flags, insertAt: at });
}

function closePanelMenu() {
  const m = document.getElementById('panel-menu');
  if (m) m.remove();
}

function openPanelMenu(panelId, e) {
  closePanelMenu();
  const panel = panels.find(function(p) { return p.id === panelId; });
  if (!panel) return;
  setActivePanel(panelId);
  const items = [
    ['\u2190 Add session left', function() { addSessionNextTo(panelId, 'left'); }],
    ['\u2192 Add session right', function() { addSessionNextTo(panelId, 'right'); }],
    ['\u2191 Add session up', function() { addSessionNextTo(panelId, 'up'); }],
    ['\u2193 Add session down', function() { addSessionNextTo(panelId, 'down'); }],
    null,
    ['Duplicate', duplicateActivePanel],
    ['Maximize / restore', function() { toggleMaximize(panelId); }],
    ['Restart', restartActivePanel],
    ['Stop', stopActivePanel],
    ['Remove', removeActivePanel],
  ];
  const menu = document.createElement('div');
  menu.id = 'panel-menu';
  items.forEach(function(it) {
    if (!it) { const sep = document.createElement('div'); sep.className = 'pm-sep'; menu.appendChild(sep); return; }
    const b = document.createElement('button');
    b.textContent = it[0];
    b.addEventListener('click', function(ev) { ev.stopPropagation(); closePanelMenu(); it[1](); });
    menu.appendChild(b);
  });
  document.body.appendChild(menu);
  const r = e.currentTarget && e.currentTarget.getBoundingClientRect && e.type === 'click'
    ? e.currentTarget.getBoundingClientRect() : null;
  let x = r ? r.left : e.clientX, y = r ? r.bottom : e.clientY;
  x = Math.min(x, window.innerWidth - menu.offsetWidth - 4);
  y = Math.min(y, window.innerHeight - menu.offsetHeight - 4);
  menu.style.left = Math.max(0, x) + 'px';
  menu.style.top = Math.max(0, y) + 'px';
  setTimeout(function() {
    document.addEventListener('mousedown', function off(ev) {
      if (menu.contains(ev.target)) return;
      closePanelMenu();
      document.removeEventListener('mousedown', off, true);
    }, true);
  }, 0);
}

document.addEventListener('keydown', function(e) {
  if (e.key === 'Escape') closePanelMenu();
  if (currentView !== 'terminals' || !e.ctrlKey || !e.altKey || e.shiftKey || !activePanelId) return;
  const dirs = { ArrowLeft: 'left', ArrowRight: 'right', ArrowUp: 'up', ArrowDown: 'down' };
  if (dirs[e.key]) { e.preventDefault(); addSessionNextTo(activePanelId, dirs[e.key]); }
});

// ── Modal ─────────────────────────────────────────────────────────────────────

var _pendingInsertAt = null;

function promptAddPanel(defaults) {
  if (!defaults) defaults = {};
  _pendingInsertAt = (typeof defaults.insertAt === 'number') ? defaults.insertAt : null;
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
  const insertAt = _pendingInsertAt;
  closeModal();
  createPanel(genId(), path, model, name || null, flags, undefined, insertAt);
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

function getCurrentLayoutData(withSessions) {
  var activeIdx = panels.findIndex(function(p) { return p.id === activePanelId; });
  return {
    layout: document.getElementById('layout-select').value,
    panels: panels.map(function(p) {
      var cfg = { projectDir: p.projectDir, model: p.model, name: p.name, flags: p.flags || [] };
      if (withSessions && p.sessionId) cfg.sessionId = p.sessionId;
      return cfg;
    }),
    activeIdx: activeIdx,
  };
}

function saveLayout() {
  if (panels.length === 0) return;
  try { localStorage.setItem(STORAGE_KEY, JSON.stringify(getCurrentLayoutData(true))); } catch(e) {}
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
  // Uptime before the restart: the new server is the one whose uptime is smaller. Without this the
  // page reloads as soon as the OLD server answers (it keeps running during git pull) and then dies.
  fetch('/health').then(function(r) { return r.json(); }).catch(function() { return {}; }).then(function(h) {
    const upBefore = typeof h.uptime === 'number' ? h.uptime : Infinity;
    return fetch('/restart', { method: 'POST' }).then(function(r) {
      if (!r.ok) throw new Error('HTTP ' + r.status);
      document.body.innerHTML =
        '<div style="display:flex;align-items:center;justify-content:center;height:100vh;' +
        'color:#e94560;font-size:18px;">Pulling & restarting server\u2026 please wait.</div>';
      let attempts = 0;
      const poll = setInterval(function() {
        attempts++;
        fetch('/health').then(function(r) { return r.json(); }).then(function(d) {
          if (typeof d.uptime === 'number' && d.uptime < upBefore) { clearInterval(poll); location.reload(); }
        }).catch(function() {});
        if (attempts > 60) {
          clearInterval(poll);
          document.body.innerHTML = '<div style="padding:40px;color:#e94560;font-size:16px;">The server did not come back within 60 s. ' +
            'Start it again with <code>python multi_claude.py</code>, then <a href="/" style="color:#fff">reload</a>.</div>';
        }
      }, 1000);
    });
  }).catch(function(e) { alert('Restart failed: ' + e.message); });
}

// \u2500\u2500 Git Sync Indicator \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500

function _applyGitSync(d) {
  var el = document.getElementById('git-sync');
  if (!el) return;
  if (d.error) {
    el.className = 'checking';
    el.textContent = /upstream/i.test(d.error) ? 'no upstream' : 'git error';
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

// Why the badge could not get a status, in words the user can act on.
function _gitSyncProblem(err) {
  if (err && err.http) {
    if (err.http === 403) return ['blocked', 'The server refused this page (HTTP 403). Open the app at http://localhost:8765 or http://127.0.0.1:8765 exactly, not through another address.'];
    if (err.http >= 500) return ['server error', 'The server hit an error reading git status (HTTP ' + err.http + '). Check its terminal window for the traceback.'];
    return ['HTTP ' + err.http, 'Unexpected answer from /git-status (HTTP ' + err.http + ').'];
  }
  if (err && err.badBody) return ['bad reply', 'The server answered, but not with git status. It may be an older version \u2014 restart the app.'];
  return ['server offline', 'The browser could not reach the server (stopped, restarting, or the PC just woke from sleep).'];
}

var _gitSyncRetry = null, _gitSyncFails = 0;

function refreshGitSync() {
  var el = document.getElementById('git-sync');
  if (!el) return;
  clearTimeout(_gitSyncRetry);
  el.className = 'checking';
  el.textContent = 'checking\u2026';
  fetch('/git-status?force=true')
    .then(function(r) {
      if (!r.ok) throw { http: r.status };
      return r.json().catch(function() { throw { badBody: true }; });
    })
    .then(function(d) { _gitSyncFails = 0; _applyGitSync(d); })
    .catch(function(err) {
      var info = _gitSyncProblem(err);
      _gitSyncFails++;
      // Retry soon (5 s, 10 s, ... up to 60 s) so a restart or wake-from-sleep heals itself
      var wait = Math.min(60000, 5000 * _gitSyncFails);
      el.className = 'checking';
      el.textContent = info[0];
      el.title = info[1] + '\nRetrying in ' + Math.round(wait / 1000) + ' s. Click to retry now.';
      console.warn('git sync badge:', info[0], err);
      _gitSyncRetry = setTimeout(refreshGitSync, wait);
    });
}

refreshGitSync();
setInterval(refreshGitSync, 120000);
// Coming back to the tab or regaining network: check now instead of showing a stale badge
document.addEventListener('visibilitychange', function() { if (!document.hidden) refreshGitSync(); });
window.addEventListener('online', refreshGitSync);

// ── Boot ──────────────────────────────────────────────────────────────────────

refreshLayoutDropdown();
const saved = loadLayout();
if (saved && saved.panels && saved.panels.length > 0) {
  document.getElementById('layout-select').value = saved.layout || '2x2';
  updateLayout();
  saved.panels.forEach(function(cfg) {
    createPanel(genId(), cfg.projectDir, cfg.model, cfg.name || null, cfg.flags || [], cfg.sessionId);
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
    var withCache = false;
    try { withCache = localStorage.getItem('mcTodayCache') === '1'; } catch(e) {}
    var today = Object.assign({}, d.today);
    if (withCache) today.tokens += today.cache_read;
    setTokenItem('tk-today', 'Today (' + d.date + '): all Claude Code use on this PC, any tool or folder', today);
    var tdEl = document.getElementById('tk-today');
    var srcLines = (d.sources || []).map(function(x) { return '  ' + x.path + ': ' + fmtTokens(x.tokens); }).join('\n');
    if (withCache) tdEl.title = tdEl.title.replace('Cache reads (not counted)', 'Cache reads (counted)');
    tdEl.title += '\n\nLog folders read:\n' + (srcLines || '  (none found)') +
      '\n\nClick to ' + (withCache ? 'leave out' : 'include') + ' cache reads (' + fmtTokens(d.today.cache_read) + ') in this number.';
    tdEl.querySelector('.tk-name').textContent = withCache ? 'Today (+cache)' : 'Today';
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
      ? '<button class="abtn small danger" data-slug="' + esc(slug) + '" data-run="' + esc(runId) +
        '" onclick="autoStopRun(this.dataset.slug, this.dataset.run)">■ Stop</button>' : '';
    document.getElementById('rv-result').innerHTML = m.result
      ? '<div class="run-result"><b>Result</b>\n' + esc(m.result) + '</div>' : '';
    if (m.status === 'running') wasRunning = true;
    else if (wasRunning) { wasRunning = false; autoRefreshList(); }
  });
}

function autoStopRun(slug, runId) {
  apiJson('POST', '/api/automations/' + encodeURIComponent(slug) + '/runs/' + encodeURIComponent(runId) + '/stop').catch(function(e) { alert(e.message); });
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
      // The name travels in a data attribute, not inside the onclick string, so a quote can't break it.
      return '<button class="abtn small primary" data-slug="' + esc(s) +
        '" onclick="autoSelect(this.dataset.slug)">Open ' + esc(s) + ' →</button>';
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
