// Grid logic for "extend a panel over its neighbours", kept free of the DOM so
// tests/js/grid.test.js can run it under Node (node --test tests/js/grid.test.js).
//
// panel.ext = {left, right, up, down}: extra grid cells the panel covers. Panels
// flow row by row, so panel i sits at row floor(i / cols), column i % cols.
// Panels whose cell falls inside an extended panel are hidden (their sessions keep running).

function noExt() { return { left: 0, right: 0, up: 0, down: 0 }; }

function extRect(ext, i, cols, rows) {
  const e = ext || noExt(), r = Math.floor(i / cols), c = i % cols;
  const r0 = Math.max(0, r - e.up), r1 = Math.min(rows - 1, r + e.down);
  const c0 = Math.max(0, c - e.left), c1 = Math.min(cols - 1, c + e.right);
  return { r0: r0, r1: r1, c0: c0, c1: c1 };
}

function rectsOverlap(a, b) {
  return a.r0 <= b.r1 && b.r0 <= a.r1 && a.c0 <= b.c1 && b.c0 <= a.c1;
}

function extIsSet(ext) {
  return !!ext && !!(ext.left || ext.right || ext.up || ext.down);
}

// How many more cells the panel at index i can cover in each direction.
function extRoom(ext, i, cols, rows) {
  const e = ext || noExt(), r = Math.floor(i / cols), c = i % cols;
  return { left: c - e.left, right: cols - 1 - c - e.right, up: r - e.up, down: rows - 1 - r - e.down };
}

// Lay out every panel. exts[i] is panel i's ext (or undefined). Returns one entry per panel:
// {rc, extended, hidden, dropped, room}. dropped = its extent collided with an earlier
// panel's and must be cleared (extents stay disjoint).
function layoutExtents(exts, cols, rows) {
  const out = exts.map(function(ext, i) {
    const r = Math.floor(i / cols), c = i % cols;
    return { rc: { r0: r, r1: r, c0: c, c1: c }, extended: false, hidden: false, dropped: false, ext: ext };
  });
  out.forEach(function(o, i) {
    if (!extIsSet(o.ext)) return;
    const rc = extRect(o.ext, i, cols, rows);
    const clash = out.some(function(p, j) { return j < i && p.extended && rectsOverlap(p.rc, rc); });
    if (clash) { o.dropped = true; o.ext = noExt(); return; }
    o.rc = rc;
    o.extended = true;
  });
  out.forEach(function(o, i) {
    const r = Math.floor(i / cols), c = i % cols;
    o.hidden = out.some(function(p, j) {
      return j !== i && p.extended && r >= p.rc.r0 && r <= p.rc.r1 && c >= p.rc.c0 && c <= p.rc.c1;
    });
    o.room = extRoom(o.ext, i, cols, rows);
    delete o.ext;
  });
  return out;
}

// One press of an extend button. Returns the new {ext, hist}, or null when nothing changes
// (an arrow at the grid edge, or undo with no history). dir: left/right/up/down/undo/reset.
function stepExtent(ext, hist, dir, i, cols, rows) {
  const e = Object.assign(noExt(), ext || {});
  const h = (hist || []).slice();
  if (dir === 'reset') return { ext: noExt(), hist: [] };
  if (dir === 'undo') {
    const last = h.pop();
    if (!last) return null;
    if (e[last] > 0) e[last]--;
    return { ext: e, hist: h };
  }
  if (!(dir in e)) return null;
  if (extRoom(e, i, cols, rows)[dir] <= 0) return null;
  e[dir]++;
  h.push(dir);
  return { ext: e, hist: h };
}

if (typeof module !== 'undefined') {
  module.exports = { noExt: noExt, extRect: extRect, rectsOverlap: rectsOverlap, extIsSet: extIsSet,
                     extRoom: extRoom, layoutExtents: layoutExtents, stepExtent: stepExtent };
}
