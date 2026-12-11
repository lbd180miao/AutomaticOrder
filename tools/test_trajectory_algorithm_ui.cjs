const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {execFileSync} = require('node:child_process');
process.chdir(path.resolve(__dirname, '..'));
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'D:/Scripts/FrciblyK12/.venv/Lib/site-packages/playwright/driver/package');
const html = execFileSync('.venv/Scripts/python.exe', ['-c', `
import os
os.environ.update(DJANGO_SETTINGS_MODULE='AutomaticOrder.settings',PLC_LISTENER_AUTO_START='false',RVC_CAMERA_AUTO_START='false')
import django; django.setup()
from django.template.loader import render_to_string
import sys
initial={'photo_shifts':{'1':'467','2':'467'},'rows_bottom_up':[['200','200',''],['700','700','233'],['1200','1200','733'],['1615','1700','1148'],['2230','2200','']]}
sys.stdout.buffer.write(render_to_string('devices/trajectory_recipe.html',{'initial':initial,'recipes_by_layers':{},'csrf_token':'test'}).encode())
`]);
(async () => {
  const browser = await chromium.launch({headless:true});
  try {
    const page = await browser.newPage({viewport:{width:1500,height:1100}});
    const errors = [], requests = [];
    page.on('pageerror', e => errors.push(e.message));
    await page.route('**/*', route => {
      const req = route.request(), url = new URL(req.url());
      if (req.method() === 'POST') {
        const data = req.postDataJSON(); requests.push(data);
        if (data.action === 'save') return route.fulfill({json:{saved:true}});
        if (data.action === 'rewrite_ng') return route.fulfill({json:{written:{values:[0,0,-85,115,0]}}});
        return route.fulfill({json:{result:{layer_count:4,calculation_algorithm:data.calculation_algorithm,
          calculated_heights:[200,700,1200,1615,2230],theoretical_heights:[200,700,1200,1700,2200],
          base_robot_deviation:[0,0,-85,115],robot_deviation:[0,0,-85,data.calculation_algorithm==='adjacent'?115:85]}}});
      }
      if (url.pathname === '/devices/robot-trajectory-recipe/') return route.fulfill({contentType:'text/html',body:html});
      if (url.pathname.startsWith('/static/') && fs.existsSync(url.pathname.slice(1))) return route.fulfill({path:url.pathname.slice(1)});
      return route.fulfill({body:''});
    });
    await page.goto('http://trajectory.test/devices/robot-trajectory-recipe/');
    assert.equal(await page.locator('#rack-algorithm').inputValue(),'formula');
    await page.locator('#rack-preview').click();
    await page.waitForFunction(() => document.querySelector('#rack-out-4').textContent.includes('85'));
    await page.locator('#rack-algorithm').selectOption('adjacent');
    assert.equal(await page.locator('#rack-out-4').textContent(),'');
    await page.locator('#rack-preview').click();
    await page.waitForFunction(() => document.querySelector('#rack-out-4').textContent.includes('115'));
    assert.match(await page.locator('#rack-calculation-details').innerText(),/算法2叠加计算/);
    await page.locator('[data-action="save"]').click();
    await page.waitForFunction(() => document.querySelector('#rack-status').textContent.includes('已保存'));
    assert.equal(requests.at(-1).calculation_algorithm,'adjacent');
    await page.locator('#rack-layers').selectOption('2');
    assert.equal(await page.locator('#rack-algorithm').inputValue(),'formula');
    await page.locator('#rack-layers').selectOption('4');
    assert.equal(await page.locator('#rack-algorithm').inputValue(),'adjacent');
    const form = page.locator('#rack-ng form').first();
    for (const [i,value] of ['1615','1200','700'].entries()) await form.locator('input').nth(i).fill(value);
    await form.locator('button').click();
    await page.waitForFunction(() => document.querySelector('#rack-ng').textContent.includes('校验成功'));
    assert.equal(requests.at(-1).action,'rewrite_ng');
    assert.equal(requests.at(-1).calculation_algorithm,'adjacent');
    assert.deepEqual(errors,[]);
    console.log('PASS: legacy default, both previews, save, independent layer switching, NG algorithm payload.');
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode=1; });
