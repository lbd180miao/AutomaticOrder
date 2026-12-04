// Verify image annotations for every supported rack size without hardware.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('static/vision/js/rack_dual_point.js', 'utf8');
const draw = source.slice(source.indexOf('  function draw() {'), source.indexOf('  // Pixel coordinates'));
for (const count of [0, 1, 2, 3]) {
  for (const selected_row of ['top', 'bottom']) {
    const arcs = [], labels = [], lines = [];
    const ctx = new Proxy({
      arc: (...args) => arcs.push(args),
      fillText: text => labels.push(text),
      lineTo: (...args) => lines.push(args),
      measureText: text => ({width: text.length * 6}),
    }, {get: (target, key) => target[key] || (() => {})});
    const rows = Object.fromEntries(['top', 'bottom'].map((row, r) => [row,
      Array.from({length: count}, (_, i) => ({u: 100 + i * 100, v: 100 + r * 200, radius_px: 10}))]));
    vm.runInNewContext(draw + '\ndraw();', {
      ctx, drawDepth() {}, canvas: {width: 640, height: 480, getBoundingClientRect: () => ({width: 640})},
      state: {image: {}, result: {two_d_detection: {rows}, selected_row}},
    });
    assert.equal(arcs.length, count * 2, `${count} rivets per row must all be circled`);
    assert.equal(labels.length, count * 2);
    assert.equal(labels.filter(label => label.includes(' / P')).length, count);
    assert.equal(lines.length, count * 4 + (count > 1 ? 2 : 0));
    if (count) assert.ok(labels.some(label => label.startsWith(`${selected_row === 'top' ? 'A' : 'B'}${count} / P${count}`)));
  }
}
console.log('PASS: empty rows and 2/3/4-layer rack circles, crosses, labels and row connections');
