require('node:os').tmpdir=()=>require('node:path').resolve('tmp');const {execFileSync}=require('node:child_process');
const fs=require('node:fs');
const assert=require('node:assert/strict');
const {chromium}=require('D:/Scripts/FrciblyK12/.venv/Lib/site-packages/playwright/driver/package');
const html=execFileSync('.venv/Scripts/python.exe',['-c',`import os;os.environ.setdefault('DJANGO_SETTINGS_MODULE','AutomaticOrder.settings');import django;django.setup();from django.template.loader import render_to_string;import sys;sys.stdout.buffer.write(render_to_string('devices/inspection_status.html',{'show_process':True}).encode())`]).toString();
(async()=>{const browser=await chromium.launch({headless:true,executablePath:'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe'});try{
const page=await browser.newPage({viewport:{width:700,height:1500}});const errors=[];page.on('pageerror',e=>errors.push(e.message));
await page.setContent('<div class="inspection-page" style="width:460px">'+html+'</div>');
await page.addStyleTag({content:fs.readFileSync('static/devices/status.css','utf8')});
await page.addScriptTag({content:fs.readFileSync('static/devices/process_panel.js','utf8')});
const update=qty=>page.evaluate(qty=>document.dispatchEvent(new CustomEvent('inspection-process',{detail:{racks:[{slot:1,round:'a',rack_code:'RACK1',mes_hu_qty:qty,mes_hu_max_qty:28,products:[{code:'P1',bound:true}]},{slot:2,round:'b',mes_hu_qty:0,mes_hu_max_qty:30,products:[]}],unassigned_products:[]}})),qty);
await update(21);assert.equal(await page.locator('[data-process-quantity]').first().textContent(),'21 / 28');
await update(22);assert.equal(await page.locator('[data-process-quantity]').first().textContent(),'22 / 28');assert.equal(await page.locator('[data-process-quantity]').nth(1).textContent(),'0 / 30');
for(const slot of [1,2]){const card=page.locator(`[data-process-slot="${slot}"]`);assert.equal(await card.locator('[data-point]').count(),4);assert.equal(await card.locator('[data-process-products]').count(),1);}
const first=await page.locator('[data-process-slot="1"]').boundingBox(),second=await page.locator('[data-process-slot="2"]').boundingBox();assert(second.y>=first.y+first.height);
assert.deepEqual(errors,[]);await page.screenshot({path:'tmp/inspection-rack-capacity.png',fullPage:true});console.log('PASS: grouped signals and products, two independent MES counts, live updates');
}finally{await browser.close();}})().catch(e=>{console.error(e);process.exit(1)});


