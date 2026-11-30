const assert=require('node:assert/strict');
const fs=require('node:fs');
const {execFileSync}=require('node:child_process');
const {chromium}=require('D:/Scripts/FrciblyK12/.venv/Lib/site-packages/playwright/driver/package');
const html=execFileSync('.venv/Scripts/python.exe',['-c',"import os; os.environ.setdefault('DJANGO_SETTINGS_MODULE','AutomaticOrder.settings'); import django; django.setup(); from django.template.loader import render_to_string; import sys; sys.stdout.buffer.write(render_to_string('vision/recipe_management.html', {'csrf_token':'test'}).encode('utf-8'))"]);
(async()=>{
 const browser=await chromium.launch({headless:true});
 try{
  const page=await browser.newPage({viewport:{width:1440,height:1000}});
  let recipes=[{id:1,recipe_name:'三层料架视觉配方',rack_type:'R1',layer_count:3,layer_no:1,position_no:1,enabled:true,foam_color:'gray',max_offset_x:10,max_offset_y:10,max_offset_z:10,rivet_template:{ready:false}}];
  let defaultId=1;const defaults=[];
  const errors=[];page.on('pageerror',e=>errors.push(e.message));
  await page.route('**/*',async route=>{
   const req=route.request(),u=new URL(req.url());
   if(u.pathname==='/vision/recipes/')return route.fulfill({contentType:'text/html',body:html});
   if(u.pathname.endsWith('/plc-defaults/')){if(req.method()==='POST'){defaultId=req.postDataJSON().recipe_id;defaults.push(defaultId);}return route.fulfill({json:{success:true,rack_recipe_id:defaultId}});}
   if(u.pathname.endsWith('/3d/recipes/')){
    if(req.method()==='PATCH'){const data=req.postDataJSON();assert.equal(data.foam_color,'white');Object.assign(recipes[0],data);}
    return route.fulfill({json:{success:true,data:{recipes}}});
   }
   if(u.pathname.startsWith('/static/')&&fs.existsSync(u.pathname.slice(1)))return route.fulfill({path:u.pathname.slice(1)});
   return route.fulfill({body:''});
  });
  await page.goto('http://visual.test/vision/recipes/');
  await page.waitForFunction(()=>document.getElementById('rp-default').value==='1');
  await page.locator('#rp-default').selectOption('');
  await page.waitForFunction(()=>document.getElementById('rp-message').textContent.includes('已清空'));
  assert.deepEqual(defaults,[null]);
  await page.locator('#rp-default').selectOption('1');
  await page.waitForFunction(()=>document.getElementById('rp-message').textContent.includes('已更新'));
  assert.deepEqual(defaults,[null,1]);
  await page.locator('[data-action="edit"]').click();
  assert.equal(await page.locator('[name="foam_color"]').inputValue(),'gray');
  await page.locator('[name="foam_color"]').selectOption('white');
  await page.screenshot({path:'tmp/visual-recipe-dialog.png',fullPage:true});
  await page.locator('#rp-save').click();
  await page.waitForFunction(()=>document.getElementById('rp-list').textContent.includes('泡棉：白色'));
  await page.locator('#rp-list summary').click();
  await page.screenshot({path:'tmp/visual-recipes.png',fullPage:true});
  await page.locator('[data-action="copy"]').click();
  assert.equal(await page.locator('[name="foam_color"]').inputValue(),'white');
  await page.locator('#rp-cancel').click();
  await page.locator('#rp-create').click();
  assert.equal(await page.locator('[name="foam_color"]').inputValue(),'gray');
  await page.setViewportSize({width:390,height:844});
  assert.equal(await page.locator('#rp-dialog').evaluate(e=>e.scrollWidth<=e.clientWidth),true);
  assert.deepEqual(errors,[]);
  console.log('PASS: edit/save/copy/new color, dialog width, no JavaScript errors');
 }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
