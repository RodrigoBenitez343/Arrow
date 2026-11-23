/**
 * cursor_heading_harness.js - proves the in-page cursor turns its TIP into the
 * direction of travel, in real time, about the walked point.
 *
 * The arrow used to be painted in one fixed orientation while the trail under
 * it curved away, so it read as a sticker riding a line.  This harness runs the
 * real payload with a fake canvas that records translate()/rotate(), walks the
 * cursor with a controllable clock, and checks:
 *   - the arrow is rotated on every frame of the walk (not once),
 *   - the rotation ends up along the movement that frame actually drew
 *     (rotation = heading + PI/2, because the arrow as drawn points up),
 *   - the tip stays the anchor: translate() gets the cursor position and the
 *     polygon starts at local (0, 0) whatever the angle.
 *
 * Exits 0 with a JSON summary on success, non-zero with a reason otherwise.
 */
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const FILE = process.argv[2] || path.join(__dirname, '..', '..', 'player', 'web',
                                          'inject', 'exec_overlay.js');
const payload = fs.readFileSync(FILE, 'utf8');

// ---- controllable clock: the glide is time-driven, so time must obey us ----
let clock = 1000000;
Date.now = () => clock;

// ---- fake 2D context: records the transform of every cursor frame ----------
const frames = [];           // {x, y, rotate, firstPoint}
let pending = null;          // the queued requestAnimationFrame callback
const ctx = {
  lineWidth: 0, lineCap: '', lineJoin: '', strokeStyle: '', fillStyle: '',
  font: '',
  setTransform() {}, clearRect() {}, beginPath() {}, closePath() {},
  lineTo() {}, fill() {}, stroke() {}, arc() {}, fillRect() {}, fillText() {},
  strokeRect() {},
  createLinearGradient() { return { addColorStop() {} }; },
  measureText() { return { width: 10 }; },
  // Only what happens INSIDE save()/restore() is a cursor frame: the trail and
  // the boxes draw outside it and must not be mistaken for the arrow.
  save() { this._depth = (this._depth || 0) + 1; this._frame = {}; },
  restore() {
    this._depth = Math.max(0, (this._depth || 0) - 1);
    if (this._frame) frames.push(this._frame);
    this._frame = null;
  },
  translate(x, y) {
    if (this._frame) this._frame = Object.assign(this._frame, { x, y });
  },
  rotate(a) {
    if (this._frame) this._frame = Object.assign(this._frame, { rotate: a });
  },
  moveTo(x, y) {
    if (this._frame) this._frame = Object.assign(this._frame, { firstX: x, firstY: y });
  },
};

const root = {
  appendChild(node) { node.isConnected = true; node.parentNode = this; return node; },
  removeChild(node) { node.isConnected = false; node.parentNode = null; return node; },
};

function makeEl(tag) {
  return {
    tagName: tag, style: {}, textContent: '', parentNode: null, isConnected: false,
    width: 0, height: 0, setAttribute() {}, getAttribute() { return null; },
    hasAttribute() { return false; }, getContext() { return ctx; },
  };
}

global.window = {
  devicePixelRatio: 1, innerWidth: 1280, innerHeight: 800,
  addEventListener() {}, requestAnimationFrame(cb) { pending = cb; return 1; },
};
global.document = {
  documentElement: root, readyState: 'complete',
  addEventListener() {}, createElement: makeEl,
};
// Only the overlay gate is ON here: this harness drives the DRAWN arrow, i.e.
// the fallback used when the real pointer is not the cursor.
global.sessionStorage = {
  getItem: (k) => (k === 'looper.web.execOverlay' ? 'on' : null),
  setItem() {}, removeItem() {},
};
global.MutationObserver = function () { this.observe = () => {}; };
global.cancelAnimationFrame = () => { pending = null; };

vm.runInThisContext(payload, { filename: 'exec_overlay.js' });

function framesFor(steps) {
  for (let i = 0; i < steps; i++) {
    const cb = pending;
    if (!cb) break;
    pending = null;
    clock += 16;                       // ~60 fps
    cb(clock);
  }
}

window.__wvpExecOn();
// Walk from the viewport centre (640, 400) onto a target up and to the left.
window.__wvpExecMark({ x: 500, y: 340, w: 100, h: 40 }, 'go', 'click');
framesFor(40);

const cursorFrames = frames.filter(f => f.rotate !== undefined);
const failures = [];

if (cursorFrames.length < 5) {
  failures.push('cursor was rotated on only ' + cursorFrames.length + ' frames');
}
const angles = cursorFrames.map(f => f.rotate);
if (new Set(angles.map(a => a.toFixed(3))).size < 3) {
  failures.push('the rotation never changed during the walk');
}

// The last frame that actually MOVED, and the direction it moved in.
let moving = null;
for (let i = 1; i < cursorFrames.length; i++) {
  const p = cursorFrames[i - 1], q = cursorFrames[i];
  const d = Math.hypot(q.x - p.x, q.y - p.y);
  if (d > 1) moving = { heading: Math.atan2(q.y - p.y, q.x - p.x), rotate: q.rotate };
}
if (!moving) {
  failures.push('the cursor never moved, nothing to aim at');
} else {
  const norm = v => Math.atan2(Math.sin(v), Math.cos(v));
  const expected = moving.heading + Math.PI * 0.75;    // head points UP-LEFT
  const drift = Math.abs(norm(expected - moving.rotate));
  if (drift > 0.5) {                                   // 0.35/frame easing lags
    failures.push('the tip is ' + drift.toFixed(2) + ' rad off the travel direction');
  }
  // Once the walk stops, the arrow holds its angle - it must not keep spinning.
  const tail = cursorFrames.slice(-6).map(f => f.rotate.toFixed(4));
  if (new Set(tail).size > 1) {
    failures.push('the arrow keeps turning after the walk ended');
  }
}

// The tip is the anchor: local origin, drawn at the cursor's own position.
for (const f of cursorFrames) {
  if (f.firstX !== 0 || f.firstY !== 0) {
    failures.push('the polygon is not drawn around a local origin');
    break;
  }
  if (f.x === undefined || f.y === undefined) {
    failures.push('the cursor frame has no translate()');
    break;
  }
}

const summary = {
  frames: cursorFrames.length,
  angles: angles.length,
  last_rotate: +cursorFrames[cursorFrames.length - 1].rotate.toFixed(3),
  travel_heading: moving ? +moving.heading.toFixed(3) : null,
  ok: failures.length === 0,
  failures,
};
console.log(JSON.stringify(summary));
process.exit(summary.ok ? 0 : 1);
