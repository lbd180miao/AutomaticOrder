(() => {
  'use strict';
  const isNg = state => state !== 'NORMAL';
  const root=document.getElementById('device-foam-live');if(!root)return;
  const field=name=>root.querySelector(`[data-foam="${name}"]`);
  const labels={NORMAL:'有泡棉 OK',FALLEN:'泡棉 NG',UNKNOWN:'未识别 NG',NG:'泡棉 NG'};
  let lastFrame='',lastResponse=0;
  function unavailable(message,keepPreview=false){
    field('verdict').hidden=true;field('sides').hidden=true;field('no-data').hidden=false;
    field('connection').textContent=message;
    field('left').textContent=field('right').textContent='未确认';
    if(!keepPreview){field('image').hidden=true;field('empty').hidden=false;field('empty').textContent='暂无相机画面';lastFrame='';}
    field('empty').title=message;
    field('metrics').textContent='暂无新鲜有效检测结果';
  }
  function render(data){
    const result=data.result;
    // The result image contains the detected polygons on the exact analyzed
    // frame. Use it in manual mode too; raw preview frames have no boxes.
    if(!data.stale && result && data.result_image){data.image=data.result_image;data.preview_stale=false;}
    const activeDuration=Number(data.recording_duration||data.selection?.foam_duration_seconds||data.configured_duration)||null;
    const configuredDuration=Number(data.configured_duration||data.selection?.foam_duration_seconds)||null;
    const recordingSeconds=activeDuration?`${activeDuration} 秒`:'配方时长';
    const waitingSeconds=configuredDuration?`${configuredDuration} 秒`:'配方设定时长';
    const phase={waiting:'等待 2D 触发（210.4）',recording:`2D 触发已收到 · 正在录制 ${recordingSeconds}`,analyzing:`正在分析本次 ${recordingSeconds}录像`,complete:'本次录像检测完成 · 等待下一次触发',failed:'本次检测失败 · 等待重新触发'}[data.trigger_phase];
    const hasPreview=Boolean(data.running&&!data.error&&!data.preview_stale&&data.image);
    if(hasPreview){
      if(data.image!==lastFrame){field('image').src=data.image;lastFrame=data.image;}
      field('image').hidden=false;field('empty').hidden=true;
    }else{
      field('image').hidden=true;field('empty').hidden=false;field('empty').textContent='暂无相机画面';lastFrame='';
    }
    const errorMessage=data.error||data.processing_error||data.plc_error||'';
    const errorLabel=data.manual?'相机断流 / 正在重连':(data.trigger_phase==='failed'?'本次检测失败 · 等待重新触发':'2D 触发检测异常');
    field('error').textContent=errorMessage;field('error').hidden=!errorMessage;
    if(!data.running||data.stale||data.error||!result){
      unavailable(data.error?errorLabel:data.stopping?'相机正在停止':(!data.manual&&data.running&&phase)?phase:hasPreview?'相机实时采集 · 等待有效检测结果':data.running?(phase||'等待有效画面'):'检测服务未运行',hasPreview);
      const videoDir=data.selection?.video_2d_dir||data.configured_video_dir||'2d_SDK/pic';
      field('detail').textContent=isNg(result?.state)?'当前画面不可用，已保存的 NG 日志仍保留。':`210.4 上升沿触发录制 ${waitingSeconds}；录像保存在 ${videoDir}，自动清理两天前的记录。`;
      return;
    }
    field('connection').textContent=data.manual?'● 手动连续观察':phase;
    field('verdict').hidden=false;field('sides').hidden=false;field('no-data').hidden=true;
    field('verdict').textContent=isNg(result.state)?'NG':'OK';
    field('verdict').className='inspection-verdict '+(isNg(result.state)?'fail':'pass');
    for(const side of ['left','right']){const item=result.sides?.[side];field(side).textContent=isNg(item?.state)&&item.defect_type==='MISSING'?'缺棉 NG':labels[item?.state]||'未识别 NG';}
    const isEarlySingle=['earliest_stable_frame','first_frame_only'].includes(result.window?.policy);
    const frameNo=(result.window?.selected_frame_id ?? result.frame_id ?? 0)+1;
    const skippedCount=Array.isArray(result.window?.skipped_frames)?result.window.skipped_frames.length:0;
    const normalDetail=isEarlySingle
      ? (skippedCount>0
        ? `已跳过 ${skippedCount} 帧异常首帧，采用第 ${frameNo} 帧判定，左右均检测到泡棉。`
        : `最早稳态帧判定（第 ${frameNo} 帧），左右均检测到泡棉。`)
      : '左右均检测到泡棉，已通过多帧确认。';
    field('detail').textContent=isNg(result.state)?'当前检出泡棉异常 NG，已记录日志，本次检测判为 NG。':result.state==='NORMAL'?normalDetail:'未确认左右两边均有泡棉，判为 NG。';
    const f0Text=result.timing?.trigger_to_frame0_ms!=null?` · 首帧 ${result.timing.trigger_to_frame0_ms} ms`:'';
    field('metrics').textContent=`帧 ${result.frame_id}${f0Text} · 算法 ${result.elapsed_ms.toFixed(1)} ms · 结果距今 ${Math.round(data.age_seconds*1000)} ms`;
  }
  field('image').addEventListener('error',()=>unavailable('相机画面解码失败'));
  async function poll(){
    try{
      if(!document.hidden){
        const response=await fetch(root.dataset.url,{cache:'no-store',signal:AbortSignal.timeout(3000)});
        if(!response.ok)throw new Error(`HTTP ${response.status}`);
        const data=await response.json();if(!data.success)throw new Error(data.error||'状态读取失败');
        lastResponse=Date.now();render(data);
      }
    }catch(error){unavailable('2D 检测服务连接中断');field('error').textContent=error.message;field('error').hidden=false;}
    finally{setTimeout(poll,250);}
  }
  // Invalidate an old OK even while a status request is waiting for timeout.
  setInterval(()=>{if(lastResponse&&Date.now()-lastResponse>2500)unavailable('相机状态已过期，等待重新连接');},500);
  field('reset').onclick=async()=>{
    field('reset').disabled=true;
    try{
      const response=await fetch(root.dataset.control,{method:'POST',headers:{'Content-Type':'application/json','X-CSRFToken':document.querySelector('[name=csrfmiddlewaretoken]').value},body:JSON.stringify({action:'reset'}),signal:AbortSignal.timeout(4000)});
      const data=await response.json();if(!response.ok||!data.success)throw new Error(data.error||'重置失败');render(data);
    }catch(error){field('error').textContent=error.message;field('error').hidden=false;}
    finally{field('reset').disabled=false;}
  };
  poll();
})();
