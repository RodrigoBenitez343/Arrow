/**
 * exec_overlay_cursor_harness.js - drives exec_overlay.js's virtual cursor under node.
 *
 * The in-page execution overlay owns the pointer during a web replay: it must
 * WALK a cursor to each action's target (so a web sequence reads like a desktop
 * one) and report that walk's duration, so the action waits behind the cursor
 * instead of firing before it arrives.  Nothing here may touch an OS pointer.
 *
 * Minimal DOM/canvas/RAF stub so the overlay runs headless, then:
 *   1. a mark returns a duration inside the glide bounds (180..550 ms);
 *   2. stepping the frames walks the cursor onto the target's CENTER;
 *   3. the walked path drops trail points (the line follows the cursor);
 *   4. with the overlay gate OFF, a mark parks the cursor (no walk, duration 0).
 *
 * Exits 0 with a JSON summary on success, non-zero on failure.
 */
'use strict';
const fs = require('fs');
const path = require('path');

let clock = 1000;
const listeners = {};
const rafQueue = [];

function addL(type, fn) {
  (listeners[type] = listeners[type] || []).push(fn);
}

// ---- canvas 2d stub: keeps every coordinate it was asked to draw -------------
// The arrow is drawn in LOCAL space around its tip (translate + rotate), so the
// walked position is the translate() argument, not a moveTo().
const ops = [];
function ctxStub() {
  const rec = (name) => (...args) => ops.push([name].concat(args));
  return {
    setTransform: () => {},
    clearRect: () => {},
    beginPath: () => {},
    closePath: () => {},
    moveTo: rec('moveTo'),
    lineTo: rec('lineTo'),
    arc: rec('arc'),
    stroke: () => ops.push(['stroke']),
    fill: () => ops.push(['fill']),
    fillRect: rec('fillRect'),
    fillText: rec('fillText'),
    strokeRect: rec('strokeRect'),
    createLinearGradient: (x0, y0, x1, y1) => {
      ops.push(['createLinearGradient', x0, y0, x1, y1]);
      return { addColorStop() {} };
    },
    measureText: () => ({ width: 10 }),
    save: () => ops.push(['save']),
    restore: () => ops.push(['restore']),
    translate: rec('translate'),
    rotate: rec('rotate'),
  };
}

function lastTip() {
  const at = ops.filter((o) => o[0] === 'translate').slice(-1)[0];
  return at ? [at[1], at[2]] : [null, null];
}

const documentStub = {
  documentElement: {
    nodeType: 1,
    tagName: 'HTML',
    isConnected: true,
    appendChild(child) { child.isConnected = true; child.parentNode = this; },
  },
  readyState: 'complete',
  addEventListener: addL,
  createElement(tag) {
    if (tag === 'canvas') {
      return {
        tagName: 'CANVAS',
        isConnected: false,
        parentNode: null,
        width: 0,
        height: 0,
        style: {},
        setAttribute() {},
        getContext: () => ctxStub(),
      };
    }
    return { isConnected: false, parentNode: null, style: {}, setAttribute() {},
             textContent: '' };
  },
};

const store = {};
const windowStub = {
  innerWidth: 1000,
  innerHeight: 600,
  devicePixelRatio: 1,
  addEventListener: addL,
  requestAnimationFrame(fn) { rafQueue.push(fn); return rafQueue.length; },
  cancelAnimationFrame() { rafQueue.length = 0; },
  sessionStorage: {
    getItem: (k) => (k in store ? store[k] : null),
    setItem: (k, v) => { store[k] = String(v); },
  },
};
windowStub.window = windowStub;

global.window = windowStub;
global.document = documentStub;
global.sessionStorage = windowStub.sessionStorage;
global.MutationObserver = function () { this.observe = () => {}; };
global.requestAnimationFrame = windowStub.requestAnimationFrame;
global.cancelAnimationFrame = windowStub.cancelAnimationFrame;
Date.now = () => clock;

const src = fs.readFileSync(
  path.join(__dirname, '..', '..', 'player', 'web', 'inject', 'exec_overlay.js'),
  'utf8'
);
require('vm').runInThisContext(src, { filename: 'exec_overlay.js' });

function step(ms) {
  clock += ms;
  const pending = rafQueue.splice(0);
  pending.forEach((fn) => fn());
}

function fail(msg) {
  console.error('FAIL: ' + msg);
  process.exit(1);
}

// With the gate OFF: a mark must NOT walk (nothing is drawn to pace behind).
const offDur = windowStub.__wvpExecMark({ x: 10, y: 10, w: 20, h: 20 }, 'off', '0: click');
if (offDur !== 0) fail('a gated-off mark reported a walk of ' + offDur);
if (rafQueue.length) fail('a gated-off mark started an animation');

windowStub.__wvpExecOn();
if (!rafQueue.length) fail('the overlay did not start drawing when enabled');

// First mark: walk from the viewport centre to the target's centre.
ops.length = 0;
const dur = windowStub.__wvpExecMark({ x: 100, y: 100, w: 40, h: 20 }, 'go', '1: click');
if (!(dur >= 180 && dur <= 550)) fail('walk duration out of bounds: ' + dur);

step(16);
const firstMoves = ops.filter((o) => o[0] === 'moveTo');
if (!firstMoves.length) fail('no cursor was drawn');

// Let the whole walk play out, then look at the LAST drawn cursor position.
for (let t = 16; t <= dur + 64; t += 16) step(16);
const [cx, cy] = lastTip();
if (Math.abs(cx - 120) > 1 || Math.abs(cy - 110) > 1) {
  fail('the cursor stopped at (' + cx + ', ' + cy + '), expected the target centre (120, 110)');
}

// The walked path must have left a trail (stroke calls), not one straight hop.
const strokes = ops.filter((o) => o[0] === 'stroke').length;
if (strokes < 3) fail('the walked path left no trail (strokes=' + strokes + ')');

// A second mark keeps walking from where the cursor rests, and never resets to
// the viewport centre.
ops.length = 0;
const dur2 = windowStub.__wvpExecMark({ x: 480, y: 300, w: 40, h: 20 }, 'next', '2: click');
for (let t = 16; t <= dur2 + 32; t += 16) step(16);
const [ex, ey] = lastTip();
if (Math.abs(ex - 500) > 1 || Math.abs(ey - 310) > 1) {
  fail('the second walk ended at (' + ex + ', ' + ey + '), expected (500, 310)');
}

// The REAL pointer is the cursor (what a visible run uses): the page must draw
// the box, and the trail must be the POINTER'S OWN line - no second arrow, and
// no phantom trail from a private page cursor starting at the viewport centre.
ops.length = 0;
windowStub.__wvpExecOs(true);
const osDur = windowStub.__wvpExecMark({ x: 700, y: 400, w: 40, h: 20 }, 'os', '3: click');
if (osDur !== 0) fail('a page cursor walk was reported with the real pointer in charge');
for (let t = 16; t <= 600; t += 16) step(16);
if (!ops.filter((o) => o[0] === 'strokeRect').length) fail('the element box vanished');
if (ops.filter((o) => o[0] === 'lineTo').length) {
  fail('a trail appeared with no pointer movement (phantom page cursor)');
}

// Now the engine glides the real pointer: the page sees its mousemove events and
// the trail must follow THOSE coordinates.
ops.length = 0;
const pointerPath = [[300, 200], [360, 214], [430, 236], [510, 266], [600, 300], [680, 330], [720, 348]];
let trailTail = null;
for (const [mx, my] of pointerPath) {
  (listeners['mousemove'] || []).forEach((fn) => fn({ clientX: mx, clientY: my }));
  step(16);
  const lines = ops.filter((o) => o[0] === 'lineTo');
  if (lines.length) trailTail = [lines[lines.length - 1][1], lines[lines.length - 1][2]];
}
if (!trailTail) fail('the pointer moved but the trail never drew');
if (Math.abs(trailTail[0] - 720) > 1 || Math.abs(trailTail[1] - 348) > 1) {
  fail('the trail ended at (' + trailTail + '), not on the pointer (720, 348)');
}
const arrowFrames = ops.filter((o) => o[0] === 'translate').length;
if (arrowFrames) fail('a second cursor was drawn over the real pointer');

// And the choice survives a navigation (same-origin sessionStorage).
windowStub.__wvpExecOs(false);
if (store['looper.web.execOsCursor'] !== 'off') fail('the cursor owner is not persisted');

console.log(JSON.stringify({
  first_walk_ms: dur, second_walk_ms: dur2, trail_strokes: strokes,
  parked: [ex, ey],
  os_cursor_arrow_frames: arrowFrames,
  os_trail_tail: trailTail,
}));
process.exit(0);
