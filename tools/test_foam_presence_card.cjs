const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'D:/Scripts/FrciblyK12/.venv/Lib/site-packages/playwright/driver/package');
process.chdir(path.resolve(__dirname, '..'));
(async () => {
  const browser = await chromium.launch({headless:true});
  try {
    const page = await browser.newPage({viewport:{width:1200,height:900}});
    const state = JSON.parse(fs.readFileSync('tmp/foam_presence_card/state.json','utf8'));
    const errors = [];
    page.on('pageerror',e=>errors.push(e.message));
    await page.route('**/*', route => {
      const url = new URL(route.request().url());
      if(url.pathname==='/') return route.fulfill({contentType:'text/html',body:fs.readFileSync('tmp/foam_presence_card/card.html')});
      if(url.pathname.startsWith('/static/')) return route.fulfill({path:url.pathname.slice(1)});
      if(url.pathname.endsWith('/live/')) return route.fulfill({json:state});
      return route.fulfill({body:''});
    });
    await page.goto('http://foam.test/');
    const img = page.locator('[data-foam="image"]');
    await page.waitForFunction(()=>document.querySelector('[data-foam="verdict"]').textContent==='OK');
    assert.equal(await img.getAttribute('src'),state.result_image);
    assert.equal(await img.evaluate(el=>getComputedStyle(el).objectFit),'contain');
    await page.waitForFunction(()=>document.querySelector('[data-foam="image"]').naturalWidth>0);
    await page.screenshot({path:'tmp/foam_presence_card/desktop.png',fullPage:true});
    await page.setViewportSize({width:640,height:800});
    assert.equal(await img.evaluate(el=>getComputedStyle(el).objectFit),'contain');
    await page.screenshot({path:'tmp/foam_presence_card/narrow.png',fullPage:true});
    state.stale = true; state.result = null; state.result_image = null; state.trigger_phase = 'recording';
    await page.waitForFunction(()=>document.querySelector('[data-foam="verdict"]').hidden);
    assert.equal(await img.getAttribute('src'),state.image);
    assert.deepEqual(errors,[]);
    console.log('PASS: annotated frame preferred, complete boxes contained at both sizes, old result cleared on next recording');
  } finally {await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
