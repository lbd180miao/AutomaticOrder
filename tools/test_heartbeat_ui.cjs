// Playwright test for host -> PLC heartbeat display on /devices/status/.
// Verifies single-line layout (no wrapping of (70.0)) and all semantic states.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {execFileSync} = require('node:child_process');
process.chdir(path.resolve(__dirname, '..'));

const html = execFileSync('.venv/Scripts/python.exe', [
  '-c',
  "import os;os.environ.setdefault('DJANGO_SETTINGS_MODULE','AutomaticOrder.settings');"
  + "import django;django.setup();from django.template.loader import render_to_string;"
  + "import sys;sys.stdout.buffer.write(("
  + "'<!doctype html><html><head><link rel=\"stylesheet\" href=\"/static/css/app.css\">"
  + "<link rel=\"stylesheet\" href=\"/static/devices/status.css\"></head>"
  + "<body style=\"margin:0;padding:16px\"><div style=\"width:320px\">'"
  + "+render_to_string('devices/inspection_status.html',{})"
  + "+'</div><script src=\"/static/devices/inspection_status.js\"></script></body></html>'"
  + ").encode())",
]);
const {chromium} = require(
  process.env.PLAYWRIGHT_MODULE
  || 'D:/Scripts/FrciblyK12/.venv/Lib/site-packages/playwright/driver/package'
);

(async () => {
  const browser = await chromium.launch({headless: true});
  try {
    const page = await browser.newPage({viewport: {width: 1280, height: 900}});
    const errors = [];
    page.on('pageerror', e => errors.push(e.message));
    const states = [
      {
        devices: [{kind: 'plc', state: 'offline', detail: 'Connection closed by peer'}],
        heartbeat: {status: 'offline', fresh: false, address: 'DB2.DBX70.0', short_address: '70.0', error: 'Connection closed by peer'},
        expectText: '未发送（PLC 离线）',
        expectAttr: 'offline',
      },
      {
        devices: [{kind: 'plc', state: 'online', detail: 'ok'}],
        heartbeat: {status: 'active', fresh: true, value: true, address: 'DB2.DBX70.0', short_address: '70.0', written_at_iso: '13:30:01', toggle_count: 5, interval: 0.5},
        expectText: 'TRUE · 高电平',
        expectAttr: 'high',
      },
      {
        devices: [{kind: 'plc', state: 'online', detail: 'ok'}],
        heartbeat: {status: 'active', fresh: true, value: false, address: 'DB2.DBX70.0', short_address: '70.0', written_at_iso: '13:30:02', toggle_count: 6, interval: 0.5},
        expectText: 'FALSE · 低电平',
        expectAttr: 'low',
      },
      {
        devices: [{kind: 'plc', state: 'online', detail: 'ok'}],
        heartbeat: {status: 'paused', fresh: false, address: 'DB2.DBX70.0', short_address: '70.0'},
        expectText: '已暂停（手动调试）',
        expectAttr: 'paused',
      },
      {
        devices: [{kind: 'plc', state: 'online', detail: 'ok'}],
        heartbeat: {status: 'stopped', fresh: false, address: 'DB2.DBX70.0', short_address: '70.0'},
        expectText: '监听未启动',
        expectAttr: 'stopped',
      },
      {
        devices: [{kind: 'plc', state: 'online', detail: 'ok'}, {kind: 'external', state: 'offline', detail: 'Connection refused'}],
        heartbeat: {status: 'external_offline', fresh: false, value: false, address: 'DB2.DBX70.0', short_address: '70.0', detail: 'Connection refused'},
        expectText: '未发送（外部离线）',
        expectAttr: 'external-offline',
      },
      {
        devices: [{kind: 'plc', state: 'online', detail: 'ok'}],
        heartbeat: {status: 'stale', fresh: false, age: 3.2, address: 'DB2.DBX70.0', short_address: '70.0'},
        expectText: '未更新（3.2s）',
        expectAttr: 'stale',
      },
    ];
    let index = 0;
    const manualDebugPosts = [];
    await page.route('**/*', route => {
      const u = new URL(route.request().url());
      if (u.pathname === '/test-heartbeat') return route.fulfill({contentType: 'text/html; charset=utf-8', body: html});
      if (u.pathname.includes('/api/manual-debug/')) {
        manualDebugPosts.push(route.request().postData());
        return route.fulfill({json: {enabled: false}});
      }
      if (u.pathname.includes('/api/health/')) {
        const cur = states[Math.min(index, states.length - 1)];
        return route.fulfill({json: {devices: cur.devices, heartbeat: cur.heartbeat, inputs: {fresh: false, values: {}}}});
      }
      if (u.pathname.startsWith('/static/') && fs.existsSync(u.pathname.slice(1))) {
        return route.fulfill({path: u.pathname.slice(1)});
      }
      return route.fulfill({body: ''});
    });

    await page.goto('http://hb.test/test-heartbeat');
    const dt = page.locator('[data-heartbeat-row] dt');
    const addr = page.locator('[data-heartbeat-address]');
    const dd = page.locator('[data-heartbeat]');
    const resumeRow = page.locator('[data-heartbeat-resume-row]');
    const resumeBtn = page.locator('[data-heartbeat-resume]');
    for (let i = 0; i < states.length; i++) {
      index = i;
      const item = states[i];
      await page.waitForFunction(
        expected => document.querySelector('[data-heartbeat]')?.textContent === expected,
        item.expectText,
        {timeout: 3000}
      );
      assert.equal(await dd.getAttribute('data-heartbeat-state'), item.expectAttr);
      assert.equal(await addr.textContent(), '（70.0）');
      assert.equal(await resumeRow.isVisible(), item.expectAttr === 'paused');
      if (item.expectAttr === 'paused') {
        await resumeBtn.click();
        await page.waitForFunction(() => document.querySelector('[data-heartbeat-resume-row]')?.hidden === true);
        assert.ok(manualDebugPosts.some(body => String(body || '').includes('enabled=false')));
      }
      // Assert <dt> label + (70.0) stays on a single line (no <small> block wrap).
      const box = await dt.boundingBox();
      assert(box && box.height < 32, `dt wrapped onto multiple lines: height=${box?.height}`);
      const ddBox = await dd.boundingBox();
      assert(ddBox && ddBox.height < 32, `dd wrapped onto multiple lines: height=${ddBox?.height}`);
    }
    assert.deepEqual(errors, []);
    console.log('PASS: heartbeat row renders single-line and distinguishes active high/low, paused, offline, stopped, and stale states');
  } finally {
    await browser.close();
  }
})().catch(e => {
  console.error(e);
  process.exitCode = 1;
});
