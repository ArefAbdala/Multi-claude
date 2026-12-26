// Tests for static/grid.js, the extend/undo grid logic. Run: node --test tests/js/grid.test.js
// Uses only Node's built-in test runner, so there is nothing to install.
const test = require('node:test');
const assert = require('node:assert/strict');
const g = require('../../static/grid.js');

const ext = (o) => Object.assign(g.noExt(), o);

// Press buttons in order on panel i of a cols x rows grid, the way the header buttons do.
function press(dirs, i, cols, rows, start) {
  let s = start || { ext: g.noExt(), hist: [] };
  for (const d of dirs) s = g.stepExtent(s.ext, s.hist, d, i, cols, rows) || s;
  return s;
}

test('extending grows one cell per press and records the order', () => {
  const s = press(['right', 'down'], 0, 2, 2);
  assert.deepEqual(s.ext, ext({ right: 1, down: 1 }));
  assert.deepEqual(s.hist, ['right', 'down']);
  assert.deepEqual(g.extRect(s.ext, 0, 2, 2), { r0: 0, r1: 1, c0: 0, c1: 1 });
});

test('an arrow at the grid edge does nothing', () => {
  assert.equal(g.stepExtent(g.noExt(), [], 'left', 0, 2, 2), null);
  assert.equal(g.stepExtent(g.noExt(), [], 'up', 0, 2, 2), null);
  assert.equal(g.stepExtent(ext({ right: 1 }), ['right'], 'right', 0, 2, 2), null);
  assert.equal(g.stepExtent(g.noExt(), [], 'sideways', 0, 2, 2), null);
});

test('undo takes back the last press only, and stops when there is nothing left', () => {
  let s = press(['right', 'down', 'right'], 0, 3, 2);
  assert.deepEqual(s.ext, ext({ right: 2, down: 1 }));
  s = g.stepExtent(s.ext, s.hist, 'undo', 0, 3, 2);
  assert.deepEqual(s.ext, ext({ right: 1, down: 1 }));
  s = g.stepExtent(s.ext, s.hist, 'undo', 0, 3, 2);
  assert.deepEqual(s.ext, ext({ right: 1 }));
  s = g.stepExtent(s.ext, s.hist, 'undo', 0, 3, 2);
  assert.deepEqual(s.ext, g.noExt());
  assert.equal(g.stepExtent(s.ext, s.hist, 'undo', 0, 3, 2), null);
});

test('undo after a reset has nothing to undo', () => {
  const s = press(['right', 'down', 'reset'], 0, 2, 2);
  assert.deepEqual(s, { ext: g.noExt(), hist: [] });
  assert.equal(g.stepExtent(s.ext, s.hist, 'undo', 0, 2, 2), null);
});

test('stepExtent never changes what it was given', () => {
  const e = ext({ right: 1 }), h = ['right'];
  g.stepExtent(e, h, 'down', 0, 2, 2);
  g.stepExtent(e, h, 'undo', 0, 2, 2);
  assert.deepEqual(e, ext({ right: 1 }));
  assert.deepEqual(h, ['right']);
});

test('room shrinks as the panel grows, so the arrows grey out at the edge', () => {
  assert.deepEqual(g.extRoom(g.noExt(), 4, 3, 3), { left: 1, right: 1, up: 1, down: 1 });  // middle cell
  assert.deepEqual(g.extRoom(ext({ left: 1, down: 1 }), 4, 3, 3), { left: 0, right: 1, up: 1, down: 0 });
});

test('cells under an extended panel are hidden, the rest stay', () => {
  // 2x2 grid: A B / C D. A covers its right and lower neighbours.
  const lay = g.layoutExtents([ext({ right: 1, down: 1 }), undefined, undefined, undefined], 2, 2);
  assert.deepEqual(lay.map((o) => o.hidden), [false, true, true, true]);
  assert.deepEqual(lay[0].rc, { r0: 0, r1: 1, c0: 0, c1: 1 });
  assert.equal(lay[0].extended, true);
  assert.deepEqual(lay[1].rc, { r0: 0, r1: 0, c0: 1, c1: 1 });
});

test('extending left or up over an earlier panel is kept', () => {
  // On main this extent was dropped at once, because it was checked against every earlier cell.
  const lay = g.layoutExtents([undefined, ext({ left: 1 })], 2, 1);
  assert.equal(lay[1].dropped, false);
  assert.deepEqual(lay[1].rc, { r0: 0, r1: 0, c0: 0, c1: 1 });
  assert.equal(lay[0].hidden, true);
  const up = g.layoutExtents([undefined, undefined, ext({ up: 1 }), undefined], 2, 2);
  assert.equal(up[2].extended, true);
  assert.equal(up[0].hidden, true);
});

test('two extents that collide: the later panel loses its extent', () => {
  // 3x1: A B C. A covers B, C reaches left over B too.
  const lay = g.layoutExtents([ext({ right: 1 }), undefined, ext({ left: 1 })], 3, 1);
  assert.equal(lay[0].extended, true);
  assert.equal(lay[2].dropped, true);
  assert.equal(lay[2].extended, false);
  assert.deepEqual(lay[2].rc, { r0: 0, r1: 0, c0: 2, c1: 2 });
  assert.deepEqual(lay[2].room, { left: 2, right: 0, up: 0, down: 0 });
  assert.deepEqual(lay.map((o) => o.hidden), [false, true, false]);
});

test('an extent is clipped to the grid when the layout shrinks', () => {
  assert.deepEqual(g.extRect(ext({ right: 3, down: 3 }), 0, 2, 2), { r0: 0, r1: 1, c0: 0, c1: 1 });
});
