const assert=require('node:assert/strict');
const {chromium}=require('C:/Users/11410/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
(async()=>{const browser=await chromium.launch({executablePath:'C:/Users/11410/AppData/Local/ms-playwright/chromium-1228/chrome-win64/chrome.exe',headless:true});try{
const page=await browser.newPage({viewport:{width:1440,height:1000}});const errors=[],saves=[];page.on('pageerror',e=>errors.push(e.message));
await page.route('**/api/hand-eye/calibrations/*/update/',async route=>{saves.push(route.request().postDataJSON());await route.fulfill({json:{success:true,data:{}}});});
await page.goto('http://127.0.0.1:8093/vision/hand-eye/');
const read=()=>page.locator('#robotPoseMatrix .he-matrix-cell').allTextContents();
assert.equal(Number((await read())[3]),854.532);
await page.locator('#robotPoseSlot').selectOption('2');assert.equal(Number((await read())[3]),-1101.045);
await page.locator('#editRobotPoseButton').click();assert.equal(await page.locator('#robotPoseSlot').isDisabled(),true);
await page.locator('#saveRobotPoseButton').click();await page.waitForFunction(()=>document.querySelector('#robotPoseBadge').textContent==='已保存');
assert.ok(saves[0].T_base_flange_2);assert.equal(saves[0].T_base_flange,undefined);
await page.locator('#robotPoseSlot').selectOption('1');assert.equal(Number((await read())[3]),854.532);
await page.screenshot({path:'tmp/dual-rack-hand-eye.png'});
await page.goto('http://127.0.0.1:8093/vision/recipes/');await page.locator('#rp-create').click();await page.locator('[name=capture_pose_slot]').selectOption('2');assert.equal(await page.locator('[name=capture_pose_slot]').inputValue(),'2');await page.screenshot({path:'tmp/dual-rack-recipe.png'});assert.deepEqual(errors,[]);console.log('PASS: left/right stored matrices, isolated save payload, edit lock, recipe selector, no JS errors; database writes intercepted.');
}finally{await browser.close();}})().catch(e=>{console.error(e);process.exitCode=1;});
