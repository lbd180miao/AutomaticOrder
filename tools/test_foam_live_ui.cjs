const assert=require('node:assert/strict');
const fs=require('node:fs');
const {execFileSync}=require('node:child_process');
const path=require('node:path');
process.chdir(path.resolve(__dirname,'..'));
// Render current templates without starting a server or touching hardware.
const html=execFileSync(process.env.PYTHON || '.venv/Scripts/python.exe',['-c',
 "import os; os.environ.setdefault('DJANGO_SETTINGS_MODULE','AutomaticOrder.settings'); import django; django.setup(); from django.template.loader import render_to_string; import sys; sys.stdout.buffer.write(render_to_string('vision/foam_stream_workbench.html', {'csrf_token':'test'}).encode('utf-8'))"]);
const {chromium}=require(process.env.PLAYWRIGHT_MODULE || 'D:/Scripts/FrciblyK12/.venv/Lib/site-packages/playwright/driver/package');
(async()=>{
 const browser=await chromium.launch({headless:true});
 try {
  const page=await browser.newPage({viewport:{width:1440,height:1000}});
  let manual=false,stale=false,debugRecipe=1,triggerPhase="waiting",manualRecording=false,modePending=false;const actions=[],errors=[],frames=[];
  const recipes=[{id:1,recipe_name:'自动灰色配方',foam_color:'gray'},{id:2,recipe_name:'调试白色配方',foam_color:'white'}];
  const selected=()=>({recipe_id:manual?debugRecipe:1,...recipes[(manual?debugRecipe:1)-1]});
  page.on('pageerror',e=>errors.push(e.message));
  const state=()=>({success:true,running:true,manual:modePending?null:manual,mode_pending:modePending,trigger_phase:triggerPhase,manual_recording:manualRecording,selection:selected(),stale,preview_stale:stale,generation:1,processing_fps:12,error:'',image:stale?null:'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7',result_image:stale?null:'data:image/gif;base64,R0lGODlhAQABAIAAAAUEBAAAACwAAAAAAQABAAACAkQBADs=',result:stale?null:{state:'NORMAL',sides:{left:{state:'NORMAL'},right:{state:'NORMAL'}},registration:{status:'REGISTERED',view:'near'},elapsed_ms:20,first_ng:{}}});
  await page.route('**/*',async route=>{
   const u=new URL(route.request().url());
   if(u.pathname==='/vision/foam-inspector/')return route.fulfill({contentType:'text/html',body:html});
   if(u.pathname.endsWith('/config/'))return route.fulfill({json:{success:true,ready:true,profile_name:'自动灰色配方',recipe_id:1,foam_color:'gray',recipes}});
   if(u.pathname.endsWith('/live/control/')){const body=route.request().postDataJSON(),a=body.action;actions.push(a);if(a==='enter_manual'){manual=true;debugRecipe=body.recipe_id;}if(a==='select_recipe'){assert.equal(manual,true);debugRecipe=body.recipe_id;}if(a==='resume_auto')manual=false;if(a==='manual_record'){assert.equal(body.recipe_id,undefined);triggerPhase='recording';manualRecording=true;}return route.fulfill({json:state()});}
   if(u.pathname.endsWith('/video/')){assert.match(route.request().postData(),/name="recipe_id"\r\n\r\n2/);return route.fulfill({json:{success:true,session:'test',fps:10,frames:50,duration:5,filename:'clip.avi'}});}
   if(u.pathname.endsWith('/frame/')){const b=route.request().postDataJSON();frames.push(b);return route.fulfill({json:{success:true,image:state().image,result:{...state().result,...recipes[b.recipe_id-1],recipe_id:b.recipe_id,timestamp:0,frame_id:0}}});}
   if(u.pathname.endsWith('/close/'))return route.fulfill({json:{success:true}});
   if(u.pathname.endsWith('/live/'))return route.fulfill({json:state()});
   if(u.pathname.startsWith('/static/')){const p=u.pathname.slice(1);if(fs.existsSync(p))return route.fulfill({path:p});}
   return route.fulfill({body:''});
  });
  await page.goto('http://foam.test/vision/foam-inspector/');
  await page.waitForFunction(()=>document.getElementById('fs-recipe').options.length===3);
  assert.equal(await page.locator('#fs-recipe').inputValue(),'1');
  await page.locator('#fs-recipe').selectOption('2');
  await page.locator('#fs-live-tab').click();
  await page.waitForFunction(()=>document.getElementById('fs-mode-label').textContent.includes('自动触发'));
  assert.equal(await page.locator('#fs-empty-title').textContent(),'等待 2D 触发或手动调试画面');
  assert.deepEqual(actions,[]);
  await page.locator('#fs-start-live').click();
  await page.waitForFunction(()=>document.getElementById('fs-mode-label').textContent.includes('自动工序已暂停'));
  assert.equal(debugRecipe,2);
  assert.equal(await page.locator('#fs-record-live').isDisabled(),true);
  // Transient mode_pending (PLC lock contention) must NOT jump image, text, or sidebar height.
  const beforePendingY=(await page.locator('#fs-events').boundingBox()).y;
  const beforePendingSrc=await page.locator('#fs-image').getAttribute('src');
  modePending=true;
  await page.waitForTimeout(350);
  assert.equal(await page.locator('#fs-connection').textContent(),'手动持续采集中');
  assert.equal(await page.locator('#fs-image').getAttribute('src'),beforePendingSrc);
  assert.equal(Math.abs((await page.locator('#fs-events').boundingBox()).y-beforePendingY)<2,true);
  modePending=false;
  await page.locator('#fs-recipe').selectOption('1');
  await page.waitForFunction(()=>document.getElementById('fs-profile-name').textContent.includes('自动灰色'));
  await page.locator('#fs-recipe').selectOption('2');
  await page.waitForFunction(()=>document.getElementById('fs-profile-name').textContent.includes('调试白色'));
  await page.locator('#fs-stop-live').click();
  await page.waitForFunction(()=>document.getElementById('fs-mode-label').textContent.includes('自动触发'));
  assert.deepEqual(actions,['enter_manual','select_recipe','select_recipe','resume_auto']);
  await page.waitForFunction(()=>document.getElementById('fs-profile-name').textContent.includes('自动灰色'));
  assert.match(await page.locator('#fs-default-recipe').textContent(),/自动灰色配方/);
  await page.locator('#fs-record-live').click();
  await page.waitForFunction(()=>document.getElementById('fs-connection').textContent.includes('正在录制'));
  assert.equal(await page.locator('#fs-record-live').isDisabled(),true);
  assert.match(await page.locator('#fs-plc').textContent(),/不自动回写 PLC/);
  assert.equal(actions.filter(a=>a==='manual_record').length,1);
  triggerPhase='analyzing';
  await page.waitForFunction(()=>document.getElementById('fs-connection').textContent.includes('正在分析'));
  assert.equal(await page.locator('#fs-record-live').isDisabled(),true);
  triggerPhase='complete';
  await page.waitForFunction(()=>!document.getElementById('fs-record-live').disabled);
  stale=true;
  await page.waitForFunction(()=>document.getElementById('fs-left').textContent==='未确认');
  assert.equal(await page.locator('#fs-image').isVisible(),false);
  stale=false;
  await page.locator('#fs-video-tab').click();
  await page.locator('#fs-file').setInputFiles({name:'clip.avi',mimeType:'video/x-msvideo',buffer:Buffer.from('test')});
  await page.waitForFunction(()=>document.getElementById('fs-profile-name').textContent.includes('调试白色'));
  await page.locator('#fs-play').click();
  assert.equal(frames[0].recipe_id,2);
  await page.locator('#fs-recipe').selectOption('1');
  await page.waitForFunction(()=>document.getElementById('fs-profile-name').textContent.includes('自动灰色'));
  assert.equal(frames.at(-1).recipe_id,1);
  assert.deepEqual(errors,[]);
  await page.screenshot({path:'tmp/foam-live-review.png',fullPage:true});
  console.log('PASS: debug selector, manual switching, automatic default restored, video recipe forwarding and stale clearing');
 }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});

