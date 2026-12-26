// Extra features loaded after app.js (shares its globals: panels, activePanelId, setActivePanel ...):
// "panel finished" notifications, search across every panel, a shortcut cheat sheet and
// pasting an image from the clipboard button.

// ── Notifications: a background panel went quiet after working ───────────────

var NOTIFY_KEY = 'mcNotify';
var notifyOn = false;
try { notifyOn = localStorage.getItem(NOTIFY_KEY) === '1'; } catch (e) {}
var BASE_TITLE = document.title;
var QUIET_MS = 6000;      // no output for this long = finished or waiting for you
var MIN_WORK_MS = 4000;   // ignore blips shorter than this (cursor blinks, redraws)
var ECHO_MS = 1500;       // output right after your own keystroke is just the echo

function noteOutput(panel) {
  var now = Date.now();
  if (now - (panel._lastInput || 0) < ECHO_MS) return;
  if (!panel._busy) { panel._busy = true; panel._busySince = now; }
  panel._lastOut = now;
  refreshWorkingBadge(panel, now);
  syncGreenFlash(now);
}

// Header badge: green "ready" when Claude is idle, amber "working" while it is producing output
var WORKING_QUIET_MS = 3000;
function refreshWorkingBadge(panel, now) {
  var el = panel.element.querySelector('.status');
  if (!el || !(el.classList.contains('connected') || el.classList.contains('working'))) return;
  var working = panelIsWorking(panel, now);
  if (working === el.classList.contains('working')) return;
  el.className = 'status ' + (working ? 'working' : 'connected');
  el.textContent = working ? 'working' : 'ready';
}

function panelIsWorking(p, now) {
  return !!p._lastOut && now - p._lastOut < WORKING_QUIET_MS;
}

// Green flashes (the "ready" dot pulse, the finished-panel pulse) only run while no session is working
function syncGreenFlash(now) {
  var anyWorking = panels.some(function(p) { return panelIsWorking(p, now); });
  var host = document.getElementById('panels');
  if (host) host.classList.toggle('any-working', anyWorking);
  panels.forEach(function(p) {
    p.element.classList.toggle('attention', !!p.attention && !anyWorking);
    p.element.classList.toggle('needs-ack', !!p.attention);
  });
}

function userIsLooking(panel) {
  return !document.hidden && document.hasFocus() && panel.id === activePanelId;
}

function markAttention(panel) {
  panel.attention = true;
  syncGreenFlash(Date.now());
  updateAttentionTitle();
  if (notifyOn && 'Notification' in window && Notification.permission === 'granted' &&
      (document.hidden || !document.hasFocus())) {
    try {
      new Notification((panel.name || 'A panel') + ' is waiting', {
        body: 'Claude finished or needs your input.', tag: panel.id });
    } catch (e) {}
  }
}

function clearAttention(panel) {
  if (!panel || !panel.attention) return;
  panel.attention = false;
  syncGreenFlash(Date.now());
  updateAttentionTitle();
}

function updateAttentionTitle() {
  var n = panels.filter(function(p) { return p.attention; }).length;
  document.title = n ? '(' + n + ' ready) ' + BASE_TITLE : BASE_TITLE;
}

setInterval(function() {
  var now = Date.now();
  panels.forEach(function(p) {
    refreshWorkingBadge(p, now);
    if (!p._busy || now - p._lastOut < QUIET_MS) return;
    p._busy = false;
    if (p._lastOut - p._busySince >= MIN_WORK_MS && !userIsLooking(p)) markAttention(p);
  });
  syncGreenFlash(now);
}, 1000);

function clearActiveAttention() {
  var ap = panels.find(function(p) { return p.id === activePanelId; });
  if (ap && userIsLooking(ap)) clearAttention(ap);
}
window.addEventListener('focus', clearActiveAttention);
document.addEventListener('visibilitychange', clearActiveAttention);

var _setActivePanel = setActivePanel;
setActivePanel = function(panelId) {
  _setActivePanel(panelId);
  clearActiveAttention();
};

function refreshNotifyButton() {
  var btn = document.getElementById('notify-btn');
  if (!btn) return;
  btn.classList.toggle('active', notifyOn);
  btn.textContent = notifyOn ? '\u{1F514} Notify ON' : 'Notify';
}

function toggleNotify() {
  notifyOn = !notifyOn;
  try { localStorage.setItem(NOTIFY_KEY, notifyOn ? '1' : '0'); } catch (e) {}
  if (notifyOn && 'Notification' in window && Notification.permission === 'default') {
    Notification.requestPermission();
  }
  refreshNotifyButton();
}
refreshNotifyButton();

// ── Today's total: click to include cache reads ──────────────────────────────

document.getElementById('tk-today').addEventListener('click', function() {
  try { localStorage.setItem('mcTodayCache', localStorage.getItem('mcTodayCache') === '1' ? '0' : '1'); } catch (e) {}
  pollTokens();
});

// ── Search the scrollback of every panel ─────────────────────────────────────

function searchAllPanels(query) {
  var q = query.toLowerCase(), hits = [];
  if (!q) return hits;
  panels.forEach(function(p) {
    var buf = p.term.buffer.active;
    for (var i = 0; i < buf.length && hits.length < 300; i++) {
      var line = buf.getLine(i);
      if (!line) continue;
      var text = line.translateToString(true);
      if (text.toLowerCase().indexOf(q) >= 0) hits.push({ panel: p, line: i, text: text.trim() });
    }
  });
  return hits;
}

function openGlobalSearch() {
  if (document.getElementById('gs-overlay')) return;
  var overlay = document.createElement('div');
  overlay.className = 'modal-overlay';
  overlay.id = 'gs-overlay';
  overlay.innerHTML =
    '<div class="modal" style="width:min(760px,92vw)">' +
      '<h2>Search all panels</h2>' +
      '<input type="text" id="gs-input" placeholder="Text to find in any panel\u2019s scrollback" />' +
      '<div class="hint" id="gs-count">Type to search; click a result to jump to it.</div>' +
      '<div class="gs-list" id="gs-list"></div>' +
      '<div class="btn-row"><button onclick="closeModal()">Close</button></div>' +
    '</div>';
  document.body.appendChild(overlay);
  var input = document.getElementById('gs-input');
  var list = document.getElementById('gs-list');
  var count = document.getElementById('gs-count');
  var timer = null;
  function run() {
    var hits = searchAllPanels(input.value.trim());
    list.innerHTML = '';
    count.textContent = input.value.trim()
      ? (hits.length >= 300 ? '300+ matches (showing the first 300)' : hits.length + ' match' + (hits.length === 1 ? '' : 'es'))
      : 'Type to search; click a result to jump to it.';
    hits.forEach(function(h) {
      var row = document.createElement('div');
      row.className = 'gs-row';
      row.innerHTML = '<span class="gs-panel"></span><span class="gs-text"></span>';
      row.firstChild.textContent = h.panel.name || 'panel';
      row.lastChild.textContent = h.text.length > 200 ? h.text.slice(0, 200) + '\u2026' : h.text;
      row.addEventListener('click', function() {
        closeModal();
        setActivePanel(h.panel.id);
        h.panel.term.scrollToLine(Math.max(0, h.line - 3));
      });
      list.appendChild(row);
    });
  }
  input.addEventListener('input', function() { clearTimeout(timer); timer = setTimeout(run, 150); });
  overlay.addEventListener('keydown', function(e) { if (e.key === 'Escape') closeModal(); });
  overlay.addEventListener('click', function(e) { if (e.target === overlay) closeModal(); });
  setTimeout(function() { input.focus(); }, 30);
}

// ── Shortcut cheat sheet ─────────────────────────────────────────────────────

function openHelp() {
  if (document.getElementById('help-overlay')) return;
  var rows = [
    ['Ctrl+Shift+A', 'Add a panel'], ['Ctrl+Shift+P', 'Duplicate the active panel'],
    ['Ctrl+Shift+D', 'Remove the active panel'], ['Ctrl+Shift+S', 'Stop Claude in the active panel'],
    ['Ctrl+Shift+R', 'Restart the active panel (fresh conversation)'],
    ['Ctrl+Shift+\u2192 / \u2190', 'Next / previous panel'], ['Ctrl+F', 'Search the active panel'],
    ['Ctrl+Alt+\u2190\u2192\u2191\u2193', 'Add a session left / right / up / down of the active panel'], ['Right-click panel', 'Panel menu (add session, duplicate, stop...)'],
    ['Ctrl+Shift+G', 'Search every panel'], ['Ctrl+Shift+T', 'Cross-tab relay'],
    ['Ctrl+V', 'Paste text, or an image from the clipboard'],
    ['Drop image file', 'Add an image to the prompt'], ['F1', 'This help'],
  ];
  var overlay = document.createElement('div');
  overlay.className = 'modal-overlay';
  overlay.id = 'help-overlay';
  overlay.innerHTML = '<div class="modal"><h2>Keyboard shortcuts</h2><table class="help-table">' +
    rows.map(function(r) { return '<tr><td><kbd>' + r[0] + '</kbd></td><td>' + r[1] + '</td></tr>'; }).join('') +
    '</table><div class="hint">Panels you restart start a new conversation; panels that reconnect or reload resume theirs.</div>' +
    '<div class="btn-row"><button onclick="closeModal()">Close</button></div></div>';
  document.body.appendChild(overlay);
  overlay.addEventListener('keydown', function(e) { if (e.key === 'Escape') closeModal(); });
  overlay.addEventListener('click', function(e) { if (e.target === overlay) closeModal(); });
}

// Captured before xterm sees them, so F1 / Ctrl+Shift+G don't also reach the terminal.
document.addEventListener('keydown', function(e) {
  if (e.key === 'F1') { e.preventDefault(); e.stopPropagation(); openHelp(); }
  else if (e.ctrlKey && e.shiftKey && (e.key === 'G' || e.key === 'g') && currentView === 'terminals') {
    e.preventDefault(); e.stopPropagation(); openGlobalSearch();
  }
}, true);

// ── Paste an image from the clipboard (button; Ctrl+V also works) ────────────

function pasteClipboardImage(panelId) {
  if (!navigator.clipboard || !navigator.clipboard.read) {
    alert('This browser cannot read the clipboard from a button. Click in the panel and press Ctrl+V instead.');
    return;
  }
  navigator.clipboard.read().then(function(items) {
    for (var i = 0; i < items.length; i++) {
      var type = items[i].types.find(function(t) { return /^image\/(png|jpeg|gif|webp|bmp)$/.test(t); });
      if (type) {
        return items[i].getType(type).then(function(blob) {
          uploadPastedImage(panelId, new File([blob], 'clipboard', { type: blob.type }));
        });
      }
    }
    alert('There is no image on the clipboard.');
  }).catch(function(err) { alert('Could not read the clipboard: ' + err.message); });
}
