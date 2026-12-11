(() => {
  'use strict';
  const $=id=>document.getElementById('rp-'+id), root=document.getElementById('rivet-recipes');
  const api='/vision/api/vision/3d/recipes/';
  const defaultHistory3d=root.dataset.defaultHistory3d||'D:/上位机视觉记录/3D';
  const defaultVideo2d=root.dataset.defaultVideo2d||'D:/上位机视觉记录/2D';
  const defaultLog=root.dataset.defaultLog||'D:/上位机视觉记录/logs';
  let globalLog=root.dataset.globalLog||defaultLog;
  let globalHistory3d=root.dataset.globalHistory3d||defaultHistory3d;
  let globalVideo2d=root.dataset.globalVideo2d||defaultVideo2d;
  const csrf=document.querySelector('[name=csrfmiddlewaretoken]').value;
  let recipes=[],editId=null,copyId=null;
  const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const num=v=>Number.isFinite(v)?v.toFixed(3):'—';
  const xyz=v=>Array.isArray(v)&&v.length===3?v.map(num).join(' / '):'—';
  const note=(message,bad=false)=>{ $('message').textContent=message;$('message').className=bad?'rp-missing':'rp-ready';};
  async function request(url,body,method='GET') {
    const options={method,headers:{'X-CSRFToken':csrf},cache:'no-store'};
    if(body instanceof FormData)options.body=body;
    else if(body!==undefined){options.headers['Content-Type']='application/json';options.body=JSON.stringify(body);}
    const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),30000);
    options.signal=controller.signal;
    let response,data;
    try {
      response=await fetch(url,options);
      const text=await response.text();
      try { data=JSON.parse(text); } catch (_) { throw new Error(`后台返回异常（HTTP ${response.status}），请查看运行终端。`); }
    } catch(error) {
      if(error.name==='AbortError')throw new Error('后台超过30秒未响应，保存结果尚未确认。当前表单已保留，请检查服务后重新打开配方核对。');
      if(error instanceof TypeError)throw new Error(`无法连接后台 ${location.origin}。请检查服务是否运行或正在重启；当前表单已保留，保存结果尚未确认。`);
      throw error;
    } finally {clearTimeout(timer);}
    if(!response.ok||!data.success)throw new Error(data.error||data.error_message||'请求失败');
    return {...data,...data.data};
  }
  function table(headers,rows){return `<div class="rp-table"><table><thead><tr>${headers.map(h=>`<th>${h}</th>`).join('')}</tr></thead><tbody>${rows.map(row=>`<tr>${row.map(v=>`<td>${esc(v)}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`;}
  const foamAlgoShort=a=>a==='rack_5'?'五层':a==='rack_4'?'四层':'二/三层';
  const foamAlgoFull=a=>`${foamAlgoShort(a)}料架（仅检查左右有无泡棉）`;
  function details(recipe){
    const summary=recipe.rivet_template||{};
    const duration=Number(recipe.foam_duration_seconds)||5;
    const historyDir=recipe.history_3d_dir||globalHistory3d;
    const videoDir=recipe.video_2d_dir||globalVideo2d;
    const resolvedHistory=recipe.resolved_history_3d_dir&&recipe.resolved_history_3d_dir!==historyDir?` <span class="rp-note">（实际目录：${esc(recipe.resolved_history_3d_dir)}）</span>`:'';
    const resolvedVideo=recipe.resolved_video_2d_dir&&recipe.resolved_video_2d_dir!==videoDir?` <span class="rp-note">（实际目录：${esc(recipe.resolved_video_2d_dir)}）</span>`:'';
    return `<h3>系统参数（全局生效）</h3><dl class="rp-sys-params"><div><dt>3D 历史记录路径</dt><dd><code>${esc(historyDir)}</code>${resolvedHistory}</dd></div><div><dt>2D 视频保存路径</dt><dd><code>${esc(videoDir)}</code>${resolvedVideo}</dd></div><div><dt>日志保存路径</dt><dd><code>${esc(recipe.log_dir||globalLog)}</code></dd></div></dl><h3>2D 泡棉有无检测</h3><p>算法：${foamAlgoFull(recipe.foam_algorithm)} · 泡棉颜色：${recipe.foam_color==='white'?'白色':'灰色'} · 检测时间：${duration} 秒 · 触发录像检测</p><h3>3D 铆钉定位</h3><p class="${summary.ready?'rp-ready':'rp-missing'}">${summary.ready?'坐标计算配置就绪':esc((summary.issues||['请配置手眼标定与拍照位姿']).join('；'))}</p>
      <p>输出：本次机器人基坐标系 X / Y / Z，单位 mm；无需标准模板，不计算偏差，暂不写 PLC。</p>
      <p>左右料架共用 · ${recipe.divider_enabled?'分割线已启用：左线下／右线上':'分割线关闭：左下排／右上排'} · 铆钉 ${esc((summary.point_names||[]).join(' / '))}</p>
      <p class="rp-note">按触发编号使用手眼页面的有效标定及对应拍照姿态（触发1用姿态1，触发2用姿态2）；实际拍照位置须与该位姿一致。</p>`;
  }
  function render(){
    const query=$('search').value.trim().toLowerCase(),open=new Set([...$('list').querySelectorAll('details[open]')].map(e=>e.dataset.id));
    const shown=recipes.filter(r=>`${r.recipe_name}`.toLowerCase().includes(query));
    $('list').innerHTML=shown.map(r=>`<details class="rp-card ${r.enabled?'':'rp-disabled'}" data-id="${r.id}" ${open.has(String(r.id))?'open':''}>
      <summary><strong class="rp-name">${esc(r.recipe_name)}</strong><span class="rp-layer">${r.layer_count} 层料架配方</span><span class="rp-badge">算法：${foamAlgoShort(r.foam_algorithm)}</span>${Number(r.layer_count)===5&&r.foam_algorithm!=='rack_5'?'<span class="rp-badge rp-missing">⚠ 5层建议切为五层算法</span>':Number(r.layer_count)===4&&r.foam_algorithm!=='rack_4'?'<span class="rp-badge rp-missing">⚠ 4层建议切为四层算法</span>':''}<span class="rp-badge">泡棉：${r.foam_color==='white'?'白色':'灰色'}</span><span class="rp-badge">检测时间：${Number(r.foam_duration_seconds)||5} 秒</span>
      <span class="rp-status ${r.enabled?'enabled':''}">${r.enabled?'✔ 已启用':'✕ 已禁用'}</span><span class="rp-template ${r.rivet_template?.ready?'rp-ready':'rp-missing'}">${r.rivet_template?.ready?'配置就绪':'需配置'}</span>
      <div class="rp-actions rp-row-actions"><button type="button" data-action="edit" data-id="${r.id}">编辑配方</button><button type="button" data-action="copy" data-id="${r.id}">增加（复制）</button><button type="button" data-action="export" data-id="${r.id}">导出 JSON</button><button type="button" data-action="delete" data-id="${r.id}">删除</button></div></summary>
      <div class="rp-body">${details(r)}<div class="rp-actions"><a class="btn btn-primary" href="${root.dataset.workbench}?recipe_id=${r.id}">进入 3D 工作台 · 坐标检测</a></div></div></details>`).join('')||'<div class="rp-empty">暂无匹配配方，请新增配方。</div>';

  }
  async function load(){
    const data=await request(api);recipes=data.recipes||[];
    const storage=data.global_storage_paths;
    if(storage?.history_3d_dir)globalHistory3d=storage.history_3d_dir;
    if(storage?.log_dir)globalLog=storage.log_dir;
    if(storage?.video_2d_dir)globalVideo2d=storage.video_2d_dir;
    $('auto-selection').innerHTML=table(['料框类型','自动匹配配方'],[2,3,4,5].map(layers=>{
      const matches=recipes.filter(r=>r.enabled&&Number(r.layer_count)===layers);
      return [`${layers} 层`,matches.length===1?matches[0].recipe_name:matches.length?'存在多个启用配方，请只保留一个':'未配置启用配方'];
    }));
    render();
  }
  function edit(recipe=null,copy=false){
    $('form-error').textContent='';editId=copy?null:recipe?.id;copyId=copy?recipe.id:null;$('form').reset();
    const values={divider_enabled:false,foam_algorithm:'rack_2_3',foam_color:'gray',foam_duration_seconds:5,recipe_name:'',layer_count:3,enabled:true,max_offset_x:10,max_offset_y:10,max_offset_z:10,history_3d_dir:globalHistory3d,video_2d_dir:globalVideo2d,log_dir:globalLog,...recipe};
    if(!values.history_3d_dir)values.history_3d_dir=globalHistory3d;
    if(!values.video_2d_dir)values.video_2d_dir=globalVideo2d;
    if(!values.log_dir)values.log_dir=globalLog;
    values.divider_width=recipe?.divider_image_size?.[0] || 1440;
    values.divider_height=recipe?.divider_image_size?.[1] || 1080;
    for (const slot of [1,2]) ['u1','v1','u2','v2'].forEach((key,i)=>{
      const field=$('form').elements[`divider_${slot}_${key}`];
      const defaultPixels={1:[3.71,401.89,1427.33,376.08],2:[0,587.56,1409.12,558.72]};
      const raw=(recipe ? recipe.divider_pixels : defaultPixels)?.[slot]?.[i];
      values[`divider_${slot}_${key}`]=Number.isFinite(raw)?raw.toFixed(2):'';
      field.dataset.original=Number.isFinite(raw)?String(raw):'';
      field.dataset.display=values[`divider_${slot}_${key}`];
    });
    if(copy)values.recipe_name+=' - 副本';
    for(const el of $('form').elements)if(el.name&&values[el.name]!==undefined)el.value=String(values[el.name]);
    $('title').textContent=copy?'复制视觉配方':recipe?'编辑视觉配方':'新增视觉配方';$('dialog').showModal();
  }
  $('create').onclick=()=>edit();$('cancel').onclick=()=>$('dialog').close();$('search').oninput=render;
  if($('form').elements.layer_count&&$('form').elements.foam_algorithm){
    $('form').elements.layer_count.onchange=()=>{
      if(!editId&&!copyId){
        const layers=Number($('form').elements.layer_count.value);
        $('form').elements.foam_algorithm.value=layers===5?'rack_5':layers===4?'rack_4':'rack_2_3';
      }
    };
  }
  if($('reset-paths'))$('reset-paths').onclick=()=>{
    $('form').elements.history_3d_dir.value=defaultHistory3d;
    $('form').elements.video_2d_dir.value=defaultVideo2d;
    $('form').elements.log_dir.value=defaultLog;
  };
  $('form').onsubmit=async e=>{
    e.preventDefault();$('form-error').textContent='';const body=Object.fromEntries(new FormData($('form')));
    for(const key of ['foam_duration_seconds','layer_count'])body[key]=Number(body[key]);
    body.history_3d_dir=String(body.history_3d_dir||'').trim();
    body.video_2d_dir=String(body.video_2d_dir||'').trim();
    body.log_dir=String(body.log_dir||'').trim();
    if(!body.history_3d_dir||!body.video_2d_dir||!body.log_dir){note('请填写 3D、2D 和日志保存路径',true);return;}
    if(!Number.isInteger(body.foam_duration_seconds)||body.foam_duration_seconds<1||body.foam_duration_seconds>10){note('检测时间只能为 1 至 10 秒的整数',true);return;}
    const size=[Number(body.divider_width),Number(body.divider_height)];
    const pixels={};
    for (const slot of [1,2]) {
      const values=['u1','v1','u2','v2'].map(key=>String(body[`divider_${slot}_${key}`] || '').trim());
      if (values.some(v=>v!=='')) {
        if (values.some(v=>v==='')) { note(`请填写料架${slot}完整的两个端点`,true); return; }
        pixels[slot]=values.map((value,i)=>{
          const field=$('form').elements[`divider_${slot}_${['u1','v1','u2','v2'][i]}`];
          return value===field.dataset.display && field.dataset.original!=='' ? Number(field.dataset.original) : Number(value);
        });
        if (pixels[slot][0] >= pixels[slot][2]) { note(`料架${slot}左端点 X 必须小于右端点 X`,true); return; }
      }
    }
    if (Object.keys(pixels).length || size.some(v=>v>0)) {
      if (!size.every(v=>Number.isInteger(v)&&v>0)) { note('请填写原图宽度和高度',true); return; }
      body.divider_pixels=pixels;body.divider_image_size=size;
    }
    body.divider_enabled=body.divider_enabled==='true';body.enabled=body.enabled==='true';if(editId)body.id=editId;if(copyId)body.source_recipe_id=copyId;
    $('save').disabled=true;
    try{await request(api,body,editId?'PATCH':'POST');$('dialog').close();await load();note('配方已保存，系统保存路径已全局同步生效。3D 无需模板，按触发编号选择拍照姿态，使用下排铆钉输出机器人 XYZ。');
    }catch(error){note(error.message,true);$('form-error').textContent=error.message;}finally{$('save').disabled=false;}
  };
  $('list').onclick=async event=>{
    const button=event.target.closest('[data-action]');if(!button)return;
    event.preventDefault();
    const recipe=recipes.find(r=>r.id===Number(button.dataset.id));if(!recipe)return;
    const action=button.dataset.action;
    if(action==='edit'||action==='copy'){edit(recipe,action==='copy');return;}
    if(action==='delete'&&!confirm(`删除配方「${recipe.recipe_name}」？`))return;
    button.disabled=true;
    try{
      if(action==='delete'){await request(api,{id:recipe.id},'DELETE');await load();note('配方已删除');}
      else if(action==='export'){
        const response=await fetch(`/vision/api/recipes/transfer/rack3d/${recipe.id}/export/`);if(!response.ok)throw new Error('导出失败');
        const url=URL.createObjectURL(await response.blob()),link=document.createElement('a');link.href=url;link.download=`rivet-recipe-${recipe.id}.json`;link.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
      }
    }catch(e){note(e.message,true);}finally{button.disabled=false;}
  };
  $('import').onclick=()=>$('file').click();$('file').onchange=async()=>{
    const file=$('file').files[0];$('file').value='';if(!file)return;
    if(file.size>32*1024*1024){note('文件不得超过 32 MB',true);return;}
    const body=new FormData();body.append('file',file);$('import').disabled=true;
    try{const data=await request('/vision/api/recipes/transfer/rack3d/import/',body,'POST');await load();note(`已导入「${data.name}」\n${(data.warnings||[]).join('\n')}`);}catch(e){note(e.message,true);}finally{$('import').disabled=false;}
  };
  load().catch(e=>{note(e.message,true);$('list').textContent='配方读取失败';});
})();
