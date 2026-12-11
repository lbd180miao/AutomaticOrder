(() => {
  'use strict';
  const isNg = state => state !== 'NORMAL';
  const $ = id => document.getElementById(`fs-${id}`);
  const api = document.getElementById('foam-stream').dataset.api;
  const csrf = document.querySelector('[name=csrfmiddlewaretoken]').value;
  let mode='video', token=null, metadata=null, playing=false, busy=false, generation=0, timer=null, liveTimer=null;
  let config={}, events={}, previousFrameAt=0, lastImageSrc='';
  let opening=false, liveBusy=false, lastLiveResponse=0, manual=false, recipeBusy=false;
  let modeKnown=false, modePendingSince=0;
  let selectedRecipe='';
  const setText=(id,value)=>{const el=$(id);if(el&&el.textContent!==value)el.textContent=value;};
  const recipeId=()=>selectedRecipe?Number(selectedRecipe):null;
  const durationLabel=r=>r?.foam_duration_seconds?` · ${r.foam_duration_seconds}秒`:'';
  const algoLabel=a=>a==='rack_5'?'五层':a==='rack_4'?'四层':'二/三层';
  const recipeLabel=r=>`${r.recipe_name} · ${algoLabel(r.foam_algorithm)} · ${r.foam_color==='white'?'白色':'灰色'}泡棉${durationLabel(r)}`;
  function updateRecipeHint(){
    $('recipe').disabled=recipeBusy||opening;
    $('recipe-hint').textContent=mode==='live'&&!manual
      ? '当前为自动触发模式（DB2.DBX210.4），检测使用当前工作料框自动匹配的配方。选择调试配方后，点击“进入手动连续调试”使其生效。'
      : '此处选择仅用于调试；退出相机调试后，自动恢复使用默认视觉配方。';
  }
  const waitForFrame=async()=>{while(busy)await new Promise(resolve=>setTimeout(resolve,20));};
  const labels={NORMAL:'有泡棉 OK',FALLEN:'泡棉 NG',UNKNOWN:'未识别 NG',NG:'泡棉 NG'};
  const clock=t=>`${String(Math.floor(t/60)).padStart(2,'0')}:${String(Math.floor(t%60)).padStart(2,'0')}`;
  function error(message='') { setText('error',message); $('error').hidden=!message; }
  async function request(path, body, method='POST') {
    const options={method,credentials:'same-origin',cache:'no-store',signal:AbortSignal.timeout(8000),headers:{'X-CSRFToken':csrf}};
    if(body instanceof FormData) options.body=body;
    else if(method!=='GET') {options.headers['Content-Type']='application/json';options.body=JSON.stringify(body||{});}
    const response=await fetch(api+path,options);
    let data;
    try {data=await response.json();} catch {throw new Error(`服务返回异常（HTTP ${response.status}），请检查后台服务`);}
    if(!response.ok||!data.success) throw new Error(data.error||`请求失败：${response.status}`);
    return data;
  }
  function pause() {playing=false;clearTimeout(timer);$('play').textContent='播放并检测';$('overlay').hidden=!token;$('overlay').textContent='已暂停';}
  function resetDisplay() {
    events={}; previousFrameAt=0; lastImageSrc='';
    $('events').replaceChildren();$('events').textContent='本次尚未确认泡棉异常。';setText('event-count','0 次');
    $('verdict').className='fs-verdict unknown';setText('verdict-text','待检测');setText('verdict-reason','等待有效画面');
    for(const side of ['left','right']) {setText(side,'未确认');setText(`${side}-detail`,'等待有效画面');}
    setText('view','—');setText('latency','—');setText('fps','—');
  }
  function render(data) {
    const r=data.result;
    const selection=data.selection||r;
    if(selection?.foam_color){
      setText('profile-name',`${selection.recipe_name} · ${algoLabel(selection.foam_algorithm)} · ${selection.foam_color==='white'?'白色':'灰色'}泡棉${durationLabel(selection)}`);
      const key=`${selection.recipe_id}:${selection.foam_algorithm}:${selection.foam_color}:${selection.foam_duration_seconds||''}`;
      if(config.selectionKey&&config.selectionKey!==key)resetDisplay();
      config.selectionKey=key;
    }
    if(data.image){
      if(data.image!==lastImageSrc){$('image').src=data.image;lastImageSrc=data.image;}
      if($('image').hidden)$('image').hidden=false;
      if(!$('empty').hidden)$('empty').hidden=true;
    }
    if(!r)return;
    const verdictClass=`fs-verdict ${isNg(r.state)?'fallen':'normal'}`;
    if($('verdict').className!==verdictClass)$('verdict').className=verdictClass;
    const missing=Object.values(r.sides||{}).some(s=>s.defect_type==='MISSING');
    setText('verdict-text',isNg(r.state)?(missing?'NG · 检出缺棉':'NG · 泡棉异常'):'OK');
    const isEarlySingle=['earliest_stable_frame','first_frame_only'].includes(r.window?.policy);
    const selectedFrameNo=(r.window?.selected_frame_id ?? r.frame_id ?? 0)+1;
    const skippedCount=Array.isArray(r.window?.skipped_frames)?r.window.skipped_frames.length:0;
    const normalReason=isEarlySingle
      ? (skippedCount>0
        ? `已跳过 ${skippedCount} 帧异常首帧，采用第 ${selectedFrameNo} 帧判定，左右均检测到泡棉。`
        : `最早稳态帧判定（第 ${selectedFrameNo} 帧），左右均检测到泡棉。`)
      : '左右泡棉均通过多帧确认。';
    setText('verdict-reason',r.state==='NORMAL'?normalReason:r.state==='UNKNOWN'?'未确认左右两边均有泡棉，判为 NG。':r.detection_mode==='presence_only'?'至少一侧未检测到泡棉，判为 NG。':'检测到缺棉或完全倒伏，判为 NG。');
    for(const side of ['left','right']) {
      const s=r.sides[side];if(!s)continue;
      const visual=s.state;
      setText(side,isNg(visual)&&s.defect_type==='MISSING'?'缺棉 NG':(r.foam_algorithm==='rack_4'||r.foam_algorithm==='rack_5')?`${{NORMAL:'OK',FALLEN:'NG',UNKNOWN:'未识别 NG',NG:'泡棉 NG'}[visual]}`:labels[s.state]||'未识别 NG');
      setText(`${side}-detail`,s.state==='UNKNOWN'&&s.observation!=='UNKNOWN'?`${labels[s.observation]}，确认 ${s.votes}/3 帧`:s.reason||'等待确认');
    }
    setText('view',r.registration.status==='NOT_REQUIRED'?'左右泡棉有无检测 · 无需料架定位':r.registration.status==='REGISTERED'?`${r.registration.view==='far'?'远端':r.registration.view==='near'?'近端':r.registration.view} · 已定位`:'定位不足');
    setText('latency',`${r.elapsed_ms.toFixed(1)} ms`);
    const now=performance.now();if(previousFrameAt&&playing)setText('fps',`${(1000/(now-previousFrameAt)).toFixed(1)} fps`);previousFrameAt=now;
    if(mode==='video'&&metadata){setText('time',`${clock(r.timestamp)} / ${clock(metadata.duration)}`);$('seek').value=r.frame_id;setText('frame',`第 ${r.frame_id+1} 帧`);}
    for(const [side,t] of Object.entries(r.first_ng||{})) if(!(side in events)){
      if(!Object.keys(events).length)$('events').replaceChildren();events[side]=t;
      const row=document.createElement('div');row.className='fs-event';const stamp=document.createElement('time');stamp.textContent=`${t.toFixed(2)}s`;
      const text=document.createElement('span');text.textContent=`${side==='left'?'左侧':side==='right'?'右侧':side}泡棉 · 确认泡棉异常`;
      row.append(stamp,text);$('events').append(row);setText('event-count',`${Object.keys(events).length} 次`);
    }
  }
  async function closeCurrent(){if(token){const old=token;token=null;try{await request(`video/${old}/close/`);}catch{}}}
  async function openVideo(body){
    if(opening)return;opening=true;updateRecipeHint();
    body.set('recipe_id', selectedRecipe);
    pause();generation++;const gen=generation;error();$('import').disabled=true;
    try{await waitForFrame();await closeCurrent();const data=await request('video/',body);if(gen!==generation){await request(`video/${data.session}/close/`);return;}
      token=data.session;metadata=data;resetDisplay();$('source').textContent=data.filename;$('connection').textContent=`${data.fps.toFixed(2)} fps · 视频调试`;
      $('seek').max=data.frames-1;$('seek').disabled=false;for(const b of ['play','step','restart'])$(b).disabled=false;
      playing=true;$('play').textContent='暂停';$('overlay').hidden=true;await nextFrame();
    }catch(e){error(e.message);}finally{$('import').disabled=false;opening=false;updateRecipeHint();}
  }
  async function nextFrame(seek){
    if(!token||busy)return;
    busy=true;const gen=generation,start=performance.now();
    try{const data=await request(`video/${token}/frame/`,{recipe_id:recipeId(),...(seek===undefined?{}:{seek})});
      if(gen!==generation)return;
      if(data.ended){pause();$('overlay').textContent='播放结束';$('connection').textContent='回放完成';return;}
      $('connection').textContent=playing?`${metadata.fps.toFixed(2)} fps · 视频调试`:'已暂停 · 视频调试';
      render(data);error();
    }catch(e){if(gen===generation){pause();error(e.message);}}
    finally{busy=false;if(playing&&gen===generation)timer=setTimeout(()=>nextFrame(),Math.max(0,1000/(metadata.fps*Number($('speed').value))-(performance.now()-start)));}
  }
  async function setMode(next){
    if(next===mode)return;
    pause();clearTimeout(liveTimer);generation++;mode=next;lastLiveResponse=0;modeKnown=false;modePendingSince=0;updateRecipeHint();
    for(const name of ['video','live']){$(`${name}-tab`).classList.toggle('active',name===next);$(`${name}-tab`).setAttribute('aria-selected',String(name===next));$(`${name}-controls`).hidden=name!==next;}
    setText('mode-label',next==='video'?'调试模式 · 不回写 PLC':'海康相机 · 2D 触发检测 / 手动调试');
    setText('plc',next==='video'?'视频调试，不回写 PLC':'DB2.DBX210.4 触发 → DB2.DBX96.1');
    setText('empty-title',next==='live'?'等待 2D 触发或手动调试画面':'导入视频，边播放边检测');
    setText('empty-help',next==='live'?'自动模式等待 DB2.DBX210.4 上升沿按配方时间录制检测；点击“进入手动连续调试”可实时观察相机':'支持 AVI、MP4、MOV、MKV · 最大 256 MB');
    resetDisplay();$('image').hidden=true;$('empty').hidden=false;$('overlay').hidden=true;
    if(next==='live') {await waitForFrame();await closeCurrent();pollLive();}else{setText('source','等待导入视频');setText('connection','未连接');for(const b of ['play','step','restart','seek'])$(b).disabled=true;}
  }
  function invalidateLive(message) {
    if($('verdict').className!=='fs-verdict unknown')$('verdict').className='fs-verdict unknown';
    setText('verdict-text','未确认');setText('verdict-reason',message);
    for(const side of ['left','right']) {setText(side,'未确认');setText(`${side}-detail`,'等待有效画面');}
    setText('view','—');setText('fps','—');setText('latency','—');
  }
  function renderLive(data) {
    const modePending=data.mode_pending===true;
    const nowMs=Date.now();
    if(!modePending){
      manual=Boolean(data.manual);
      modeKnown=true;
      modePendingSince=0;
    }else if(!modePendingSince){
      modePendingSince=nowMs;
    }
    const showPendingUi=modePending&&(!modeKnown||nowMs-modePendingSince>=1000);
    const effectiveManual=modePending?manual:Boolean(data.manual);
    updateRecipeHint();
    const activeDuration=Number(data.recording_duration||data.selection?.foam_duration_seconds||data.configured_duration)||null;
    const recordingSeconds=activeDuration?`${activeDuration} 秒`:'配方时长';
    const phase={
      waiting:'等待 2D 触发（210.4）',
      recording:`${data.manual_recording?'手动录制':'2D 触发已收到'} · 正在录制 ${recordingSeconds}`,
      analyzing:`正在分析本次 ${recordingSeconds}录像`,
      complete:'本次录像检测完成 · 等待下一次触发',
      failed:'本次检测失败 · 等待重新触发',
    }[data.trigger_phase];
    const errorLabel=effectiveManual?'相机异常 / 正在重连':(data.trigger_phase==='failed'?'本次检测失败 · 等待重新触发':'2D 触发检测异常');
    const connectionText=data.error?errorLabel:!data.running?'等待服务启动':effectiveManual?'手动持续采集中':(phase||'等待 2D 触发（210.4）');
    setText('source','海康 2D 相机');
    setText('connection',connectionText);
    if($('connection').title!==connectionText)$('connection').title=connectionText;
    setText('mode-label',showPendingUi?'PLC 操作中 · 模式状态待刷新':effectiveManual?'手动连续调试 · 自动工序已暂停':'自动触发 · 等待 DB2.DBX210.4 上升沿');
    setText('plc',showPendingUi?'模式状态读取中':(effectiveManual||data.manual_recording)?'手动调试，不自动回写 PLC':'DB2.DBX210.4 触发 → DB2.DBX96.1（合格=1，其余=0）');
    $('start-live').disabled=liveBusy||showPendingUi||effectiveManual;
    $('stop-live').disabled=liveBusy||showPendingUi||!effectiveManual;
    $('record-live').disabled=liveBusy||showPendingUi||effectiveManual||['recording','analyzing'].includes(data.trigger_phase);
    if(data.generation!==config.liveGeneration){resetDisplay();config.liveGeneration=data.generation;}
    const useResultImage=!effectiveManual&&Boolean(data.result_image);
    const displayImage=useResultImage?data.result_image:($('annotated').checked?data.result_image:data.image);
    const previewStale=useResultImage?false:Boolean(data.preview_stale);
    const showImage=Boolean(displayImage)&&!previewStale&&!(!useResultImage&&$('annotated').checked&&data.stale);
    render({...data,image:showImage?displayImage:null});
    if(data.stale){
      const reason=!effectiveManual&&data.running&&!data.error&&!data.processing_error
        ?(phase||'等待 DB2.DBX210.4 上升沿按配方时间录制检测')
        :'暂无有效检测结果，请检查相机连接、配方及算法状态';
      invalidateLive(reason);
    }else{
      const f0Ms=data.result?.timing?.trigger_to_frame0_ms;
      const frameNo=(data.result?.window?.selected_frame_id ?? data.result?.frame_id ?? 0)+1;
      const triggerSummary=f0Ms!=null?`首帧 ${f0Ms} ms · 第 ${frameNo} 帧`:'最早稳态帧分析';
      setText('fps',effectiveManual?`${data.processing_fps.toFixed(1)} fps`:triggerSummary);
    }
    if(!showImage) {
      if(!$('image').hidden)$('image').hidden=true;
      if($('empty').hidden)$('empty').hidden=false;
    }
    error(data.error||data.processing_error||data.plc_error||'');
  }
  async function pollLive(){
    if(mode!=='live')return;
    const gen=generation;
    try{
      if(!document.hidden){
        const data=await request('live/',null,'GET');if(mode!=='live'||gen!==generation)return;
        lastLiveResponse=Date.now();renderLive(data);
      }
    }catch(e){if(mode==='live'&&gen===generation){$('record-live').disabled=true;invalidateLive('连续检测服务连接中断');$('image').hidden=true;$('empty').hidden=false;error(e.message);}}
    finally{if(mode==='live'&&gen===generation)liveTimer=setTimeout(pollLive,150);}
  }
  setInterval(()=>{if(mode==='live'&&!document.hidden&&lastLiveResponse&&Date.now()-lastLiveResponse>2500){
    $('record-live').disabled=true;invalidateLive('相机状态已过期，等待重新连接');$('image').hidden=true;$('empty').hidden=false;
  }},500);
  document.addEventListener('visibilitychange',()=>{
    if(!document.hidden&&mode==='live'){
      lastLiveResponse=Date.now();
      clearTimeout(liveTimer);
      pollLive();
    }
  });
  $('import').onclick=()=>$('file').click();
  $('file').onchange=()=>{const file=$('file').files[0];if(!file)return;if(file.size>256*1024*1024){error('视频文件不能超过 256 MB');return;}const form=new FormData();form.append('video',file);openVideo(form);$('file').value='';};
  $('play').onclick=()=>{if(playing)pause();else{playing=true;$('play').textContent='暂停';$('overlay').hidden=true;nextFrame();}};
  $('step').onclick=()=>{pause();nextFrame();};
  $('restart').onclick=async()=>{pause();await waitForFrame();resetDisplay();playing=true;$('play').textContent='暂停';$('overlay').hidden=true;nextFrame(0);};
  $('seek').onchange=async()=>{const target=Number($('seek').value);pause();await waitForFrame();resetDisplay();nextFrame(target);};
  $('video-tab').onclick=()=>setMode('video');$('live-tab').onclick=()=>setMode('live');
  for(const [id,action] of [['start-live','enter_manual'],['stop-live','resume_auto'],['reset-live','reset'],['record-live','manual_record']])$(id).onclick=async()=>{
    if(liveBusy||recipeBusy)return;liveBusy=true;for(const key of ['start-live','stop-live','reset-live','record-live'])$(key).disabled=true;
    try{const data=await request('live/control/',{action,...(action==='enter_manual'?{recipe_id:recipeId()}: {})});if(mode==='live')renderLive(data);else error();}
    catch(e){error(e.message);}finally{liveBusy=false;$('reset-live').disabled=false;}
  };
  window.addEventListener('pagehide',()=>{pause();if(token){const body=new FormData();body.append('csrfmiddlewaretoken',csrf);navigator.sendBeacon(api+`video/${token}/close/`,body);}});
  $('recipe').onchange=async()=>{
    if(recipeBusy)return;
    const previous=selectedRecipe;
    selectedRecipe=$('recipe').value;recipeBusy=true;updateRecipeHint();error();
    try{
      if(mode==='video'){
        pause();generation++;await waitForFrame();resetDisplay();
        $('image').hidden=true;$('empty').hidden=false;
        const chosen=(config.recipes||[]).find(r=>String(r.id)===selectedRecipe);
        $('profile-name').textContent=chosen?recipeLabel(chosen):config.profile_name||'跟随自动匹配配方';
        if(token)await nextFrame();
      }else if(manual){
        const data=await request('live/control/',{action:'select_recipe',recipe_id:recipeId()});
        resetDisplay();renderLive(data);
      }
    }catch(e){selectedRecipe=previous;$('recipe').value=previous;error(e.message);}
    finally{recipeBusy=false;updateRecipeHint();}
  };
  async function loadRecipes(initial=false){
    const data=await request('config/',null,'GET');
    Object.assign(config,data);
    $('recipe').replaceChildren(new Option('跟随自动匹配配方',''));
    for(const r of data.recipes||[])$('recipe').add(new Option(recipeLabel(r),String(r.id)));
    if(initial&&data.recipe_id)selectedRecipe=String(data.recipe_id);
    // Keep an invalid prior choice visible; never silently substitute a recipe.
    if(selectedRecipe&&!(data.recipes||[]).some(r=>String(r.id)===selectedRecipe)){
      $('recipe').add(new Option('原调试配方已禁用或删除，请重新选择',selectedRecipe));
    }
    $('recipe').value=selectedRecipe;
    $('default-recipe').textContent=`自动匹配配方：${data.default_error||data.profile_name||'尚未自动匹配有效配方'}${data.foam_color?' · '+(data.foam_color==='white'?'白色':'灰色')+'泡棉':''}${durationLabel(data)}`;
    if(initial)$('profile-name').textContent=data.profile_name||'尚未自动匹配有效配方';
    $('profile-scope').textContent=data.scope;
    updateRecipeHint();
    if(!data.ready)error('检测配置未就绪，请检查服务配置。');
  }
  window.addEventListener('focus',()=>loadRecipes().catch(e=>error(e.message)));
  loadRecipes(true).catch(e=>error(e.message));
})();
