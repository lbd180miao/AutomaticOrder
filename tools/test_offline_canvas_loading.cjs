// Run with node tools/test_offline_canvas_loading.cjs (no hardware or database).
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
class Element {
  constructor() {
    this.children = []; this.style = {}; this.dataset = {}; this.handlers = {};
    this.value = ''; this.textContent = ''; this.width = 20; this.height = 10;
    this.complete = false; this.naturalWidth = 0;
  }
  addEventListener(name, fn) { (this.handlers[name] ||= []).push(fn); }
  querySelector() { return new Element(); }
  querySelectorAll(selector) { return selector === 'button' ? this.children : []; }
  appendChild(node) { this.children.push(node); }
  replaceChildren() { this.children = []; }
  before() {} after() {} setAttribute() {}
  getBoundingClientRect() { return {left: 0, top: 0, width: 20, height: 10}; }
  setPointerCapture() {}
  getContext() { return new Proxy({}, {get: () => () => {}}); }
}
function setup({previewComplete = false, fail = false, decodeFail = false, rivetEvaluation = false, decodeGate} = {}) {
  const nodes = {}, get = id => nodes[id] ||= new Element();
  get('dp-rack-layers').value = '3'; get('recipe-select').value = '7';
  get('rack-workbench').dataset.mode = 'dual';
  get('dp-panel').dataset.prepareUrl = '/prepare';
  get('dp-panel').dataset.cloudMatchUrl = '/evaluate';
  get('rl-depth-image').complete = previewComplete;
  get('rl-depth-image').naturalWidth = previewComplete ? 20 : 0;
  let frame = {}, calls = 0;
  const requests = [];
  const bridge = {snapshot: () => frame, load: payload => { frame = payload; }};
  const window = {rackLocatorOfflineBridge: bridge, rackResultTables: {render() {}}, addEventListener() {}};
  vm.runInNewContext(fs.readFileSync('static/vision/js/rack_dual_point.js', 'utf8'), {
    document: {getElementById: get, createElement: () => new Element(), querySelector: get},
    window, MutationObserver: class { observe() {} },
    Image: class {
      constructor() { this.naturalWidth = 20; this.naturalHeight = 10; }
      async decode() { if (decodeFail) throw new Error('原图解码失败'); if (decodeGate) await decodeGate; }
    },
    fetch: async (url, options) => {
      calls++;
      assert.ok(options.body.length < 10000, 'must not post saved template points or historical results');
      const body = JSON.parse(options.body);
      requests.push(body);
      assert.ok(body.pointcloud_token);
      assert.equal(body.roi_config, undefined);
      assert.equal(body.result, undefined);
      if (rivetEvaluation && url === '/evaluate') {
        assert.notEqual(body.action, 'preview_rivet', 'saved template calculation must not scan a preliminary preview');
        const points = [1, 2, 3].map(i => ({name: `P${i}`, pixel: [i, 2], xyz: [i, 2, 1000], success: true}));
        const result = {success: true, points, pixels: points.map(p => p.pixel), registration: {quality_passed: true},
          detections: points.map(p => ({name: p.name, candidates: [{u: p.pixel[0], v: p.pixel[1], score: 90, radius_px: 8}],
            measurement: {xyz_mm: p.xyz, status: 'OK_ESTIMATE', valid_count: 20, sample_count: 25}}))};
        return {ok: true, json: async () => ({success: true, result, reference: {measurement: result},
          result_id: 1, plc_publish_allowed: true, is_success: true})};
      }
      return {ok: !fail, json: async () => fail ? {success: false, errorMessage: '缺少原图'} : {
        success: true, image_url: '/original', depth_preview_url: '/depth', width: 20, height: 10,
        reference: rivetEvaluation ? {measurement: {points: []}} : null,
        config: {imageSize: [20, 10], rack_layers: rivetEvaluation ? 4 : 3,
          rois: rivetEvaluation ? [1, 2, 3].map(i => ({target: `P${i}_rivet`, x: i, y: 1, width: 5, height: 5}))
            : [{target: 'P1_rivet', x: 1, y: 1, width: 5, height: 5}]},
        image_token: 'image', cloud_token: 'cloud', three_d_status: '就绪'
      }};
    },
    setTimeout,
  });
  return {bridge, get, requests, calls: () => calls, publishCapture: payload => { frame = payload; }};
}
function selectRecipe(app, id) {
  app.get('recipe-select').value = id;
  for (const handler of app.get('recipe-select').handlers.change) handler();
}
const settle = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  {
    // A real capture must await the editable canvas, independent of disabled
    // button mutations and of the hidden preview's load event.
    let release;
    const app = setup({decodeGate: new Promise(resolve => { release = resolve; })});
    app.bridge.startCapture();
    assert.equal(app.get('dp-evaluate').disabled, true);
    app.publishCapture({pointcloud_token: 'live-1', source: 'rvc_camera'});
    const loading = app.bridge.finishCapture();
    await settle();
    assert.throws(() => app.bridge.startCapture(), /当前操作尚未完成/);
    assert.equal(app.get('dp-canvas').hidden, true);
    release(); await loading;
    const canvas = app.get('dp-canvas');
    assert.equal(canvas.hidden, false);
    await app.get('dp-targets').children[0].handlers.click[0]();
    canvas.handlers.pointerdown[0]({button: 0, pointerId: 1, clientX: 10, clientY: 2});
    for (const handler of canvas.handlers.pointermove) handler({clientX: 18, clientY: 9});
    const roi = app.bridge.snapshot().roi_config.rivet_config.rois[0];
    assert.deepEqual(JSON.parse(JSON.stringify(roi)), {id: 'roi1', target: 'P1_rivet', x: 10, y: 2, width: 8, height: 7});
    assert.throws(() => app.bridge.startCapture(), /结束框选/);
  }
  for (const options of [{fail: true}, {decodeFail: true}]) {
    const app = setup(options);
    app.bridge.startCapture(); app.publishCapture({pointcloud_token: 'live-bad'});
    await assert.rejects(app.bridge.finishCapture(), /加载画布失败/);
    app.bridge.failCapture(new Error('加载画布失败'));
    assert.equal(app.get('dp-evaluate').disabled, false);
    assert.match(app.get('dp-frame-status').textContent, /加载画布失败/);
  }
  {
    const app = setup();
    for (const token of ['live-1', 'live-2']) {
      app.bridge.startCapture(); app.publishCapture({pointcloud_token: token});
      await app.bridge.finishCapture();
      assert.equal(app.get('dp-canvas').hidden, false);
      assert.equal(app.requests.at(-1).pointcloud_token, token);
    }
  }
  {
    const app = setup({rivetEvaluation: true});
    await app.bridge.load({pointcloud_token: 'three-rivet-frame'});
    const before = app.calls();
    await app.get('dp-evaluate').handlers.click[0]();
    assert.equal(app.calls() - before, 1, 'one calculation request for all three rivets');
    const rows = app.get('dp-single-rows').children;
    assert.equal(rows.length, 3, 'centers must display directly from evaluation');
    assert.deepEqual(rows.map(row => row.children[0].textContent), ['P1', 'P2', 'P3']);
    assert.equal(rows[0].children[8].textContent, '1000.000');
    assert.equal(app.get('dp-write-plc').disabled, true, 'four-layer mode does not publish PLC offsets');
  }
  for (const packageFirst of [true, false]) {
    const app = setup();
    app.get('recipe-select').value = '';
    if (packageFirst) await app.bridge.load({pointcloud_token: 'retained'});
    selectRecipe(app, '12');
    if (!packageFirst) await app.bridge.load({pointcloud_token: 'retained'});
    await settle();
    assert.equal(app.bridge.snapshot().pointcloud_token, 'retained');
    assert.equal(app.get('dp-canvas').hidden, false);
    assert.equal(app.requests.at(-1).recipe_id, '12');
    assert.equal(app.bridge.snapshot().roi_config.rivet_config.rois.length, 1);
    selectRecipe(app, '13');
    selectRecipe(app, '14');
    await settle();
    assert.equal(app.requests.at(-1).recipe_id, '14');
    assert.equal(app.requests.at(-1).pointcloud_token, 'retained');
    assert.equal(app.get('dp-canvas').hidden, false);
    assert.equal(app.bridge.snapshot().roi_config.rivet_config.rois.length, 1);
  }
  for (const previewComplete of [false, true]) {
    const app = setup({previewComplete});
    await app.bridge.load({pointcloud_token: 'frame1',
      roi_config: {cloud_center_reference: {points: 'x'.repeat(4 * 1024 * 1024)}},
      result: {diagnostics: 'x'.repeat(1024 * 1024)}});
    assert.equal(app.calls(), 1, 'prepare must run even if hidden preview never loads');
    assert.equal(app.get('dp-canvas').hidden, false);
    assert.match(app.get('dp-frame-status').textContent, /已载入画布/);
    assert.equal(app.bridge.snapshot().roi_config.rivet_config.rois.length, 1);
    await app.bridge.load({pointcloud_token: 'frame2'});
    assert.equal(app.calls(), 2);
    assert.equal(app.bridge.snapshot().pointcloud_token, 'frame2');
  }
  for (const options of [{fail: true}, {decodeFail: true}]) {
    const app = setup(options);
    await assert.rejects(app.bridge.load({pointcloud_token: 'bad'}), /加载画布失败/);
    assert.match(app.get('dp-frame-status').textContent, /加载画布失败/);
    assert.equal(app.get('dp-canvas').hidden, true);
  }
  const app = setup();
  const first = app.bridge.load({pointcloud_token: 'first'});
  await assert.rejects(app.bridge.load({pointcloud_token: 'second'}), /当前操作尚未完成/);
  await first;
  assert.equal(app.bridge.snapshot().pointcloud_token, 'first');
  console.log('PASS: single-request three-rivet calculation and center display; recipe/package orders, rapid recipe changes, previews, ROI restoration, repeated loads, errors and concurrent load guard');
})().catch(error => { console.error(error); process.exitCode = 1; });
