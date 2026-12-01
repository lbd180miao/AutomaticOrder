// Browser integration with mocked camera/PLC APIs; never contacts hardware.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const {execFileSync} = require('node:child_process');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'D:/Scripts/FrciblyK12/.venv/Lib/site-packages/playwright/driver/package');
const html = execFileSync('.venv/Scripts/python.exe', ['-c',
  "import os;os.environ.setdefault('DJANGO_SETTINGS_MODULE','AutomaticOrder.settings');import django;django.setup();from django.template.loader import render_to_string;import sys;sys.stdout.buffer.write(render_to_string('vision/rack_locator_panel.html',{'recipes':[{'id':19,'recipe_name':'ROI test','layer_no':1,'enabled':True}],'csrf_token':'test'}).encode())"]);
(async () => {
  const browser = await chromium.launch({headless: true});
  try {
    const page = await browser.newPage({viewport: {width: 1600, height: 1100}});
    const errors = []; page.on('pageerror', error => errors.push(error.message));
    let captures = 0, failPrepare = false, manualDebugState = false;
    const manualDebugCalls = [];
    await page.route('**/*', async route => {
      const p = new URL(route.request().url()).pathname;
      if (p === '/vision/rack-locator/') return route.fulfill({contentType: 'text/html', body: html});
      if (p.startsWith('/static/') && fs.existsSync(p.slice(1))) return route.fulfill({path: p.slice(1)});
      if (p.includes('manual-debug')) {
        if (route.request().method() === 'POST') {
          const body = String(route.request().postData() || '');
          manualDebugState = body.includes('true') && !body.includes('false');
          manualDebugCalls.push(manualDebugState);
        }
        return route.fulfill({json: {enabled: manualDebugState}});
      }
      if (p.endsWith('/3d/capture/')) return route.fulfill({json: {success: true, data: {
        source: 'rvc_camera', pointcloud_token: `live-${++captures}.npy`, raw_rgb_image_url: '/hidden-preview'
      }}});
      if (p.endsWith('/dual-point/prepare/')) {
        await new Promise(resolve => setTimeout(resolve, 150));
        return route.fulfill({status: failPrepare ? 400 : 200, json: failPrepare
          ? {success: false, errorMessage: '测试原图读取失败'}
          : {success: true, image_url: '/test-original.svg', depth_preview_url: '/test-original.svg',
            width: 1440, height: 1080, image_token: 'image', cloud_token: 'cloud',
            config: {algorithm: 'rivet', rack_layers: 3, imageSize: [1440, 1080], rois: []}}});
      }
      if (p === '/test-original.svg') return route.fulfill({contentType: 'image/svg+xml',
        body: '<svg xmlns="http://www.w3.org/2000/svg" width="1440" height="1080"><rect width="1440" height="1080" fill="gray"/></svg>'});
      if (p.endsWith('/dual-point/cloud-match/')) return route.fulfill({json: {success: true, result: {success: false, rivets: [], errorMessage: '测试无铆钉'}}});
      // In particular the hidden preview fails: it must not gate editing.
      return route.fulfill({status: 404, body: ''});
    });
    await page.goto('http://roi.test/vision/rack-locator/?recipe_id=19');
    async function capture() {
      await page.locator('#btn-capture').click();
      await page.locator('#capture-mode-yes').click();
    }
    await capture();
    await page.waitForFunction(() => document.querySelector('#dp-frame-status').textContent.includes('可以拖动框选'));
    const canvas = page.locator('#dp-canvas'); await canvas.scrollIntoViewIfNeeded();
    const b = await canvas.boundingBox();
    await page.mouse.move(b.x + 30, b.y + 30); await page.mouse.down();
    await page.mouse.move(b.x + 150, b.y + 120, {steps: 5}); await page.mouse.up();
    const rois = await page.evaluate(() => window.rackLocatorOfflineBridge.snapshot().roi_config.rivet_config.rois);
    assert.equal(rois.length, 1); assert.ok(rois[0].width > 100 && rois[0].height > 50);
    await page.waitForFunction(() => !document.querySelector('#dp-evaluate').disabled);
    failPrepare = true; await capture();
    await page.waitForFunction(() => document.querySelector('#dp-frame-status').textContent.includes('加载画布失败'));
    assert.equal(await page.locator('#dp-evaluate').isDisabled(), false);
    failPrepare = false; await capture();
    await page.waitForFunction(() => document.querySelector('#dp-frame-status').textContent.includes('可以拖动框选'));
    assert.equal(await page.locator('#btn-exit-manual-debug').isVisible(), true);
    await page.locator('#btn-exit-manual-debug').click();
    await page.waitForFunction(() => document.querySelector('#btn-exit-manual-debug')?.hidden === true);
    assert.equal(manualDebugState, false);
    // Re-enter manual debug and leave the page -> pagehide must auto-release PLC heartbeat.
    await capture();
    await page.waitForFunction(() => document.querySelector('#btn-exit-manual-debug')?.hidden === false);
    assert.equal(manualDebugState, true);
    await page.evaluate(() => window.dispatchEvent(new Event('pagehide')));
    await page.waitForTimeout(150);
    assert.equal(manualDebugState, false);
    assert.equal(captures, 4); assert.deepEqual(errors, []);
    console.log('PASS: capture confirmation -> delayed canvas load -> real pointer ROI; failed prepare visible; recapture recovers; hidden preview failure does not block');
  } finally { await browser.close(); }
})().catch(error => {console.error(error); process.exitCode = 1;});
