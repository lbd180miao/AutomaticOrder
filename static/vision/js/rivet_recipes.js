(() => {
  'use strict';
  const $=id=>document.getElementById('rp-'+id), root=document.getElementById('rivet-recipes');
  const api='/vision/api/vision/3d/recipes/', defaults='/vision/api/recipes/plc-defaults/';
  const defaultHistory3d=root.dataset.defaultHistory3d||'3d_SDK/pic1';
  const defaultVideo2d=root.dataset.defaultVideo2d||'2d_SDK/pic';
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
    const response=await fetch(url,options),data=await response.json();
    if(!response.ok||!data.success)throw new Error(data.error||data.error_message||'请求失败');
    return {...data,...data.data};
  }
  function table(headers,rows){return `<div class="rp-table"><table><thead><tr>${headers.map(h=>`<th>${h}</th>`).join('')}</tr></thead><tbody>${rows.map(row=>`<tr>${row.map(v=>`<td>${esc(v)}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`;}
  function details(recipe){
    const summary=recipe.rivet_template||{},config=recipe.roi_config?.cloud_center_config||{},ref=recipe.roi_config?.cloud_center_reference||{};
    const names=Number(recipe.layer_count ?? config.rack_layers)===2?['P1']:Number(recipe.layer_count ?? config.rack_layers)===4?['P1','P2','P3']:['P1','P2'];
    const rows=names.map(name=>{
      const roi=summary.rois?.find(r=>r.target===name+'_rivet'),point=summary.points?.find(p=>p.name===name);
      const detection=ref.measurement?.detections?.find(d=>d.name===name),m=detection?.measurement;
      return [`铆钉 ${name.slice(1)} · ${names.length===3?['上','中','下'][names.indexOf(name)]:names.length===2?['上','下'][names.indexOf(name)]:''}横杆`,roi?`${roi.x} / ${roi.y} / ${roi.width??roi.w} / ${roi.height??roi.h}`:'未框选',xyz(point?.xyz),
        num(point?.score??detection?.candidates?.[0]?.score),`${point?.valid_count??m?.valid_count??'—'} / ${point?.sample_count??m?.sample_count??'—'}`,
        point?.status||m?.status||'未示教'];
    });
    const duration=Number(recipe.foam_duration_seconds)||5;
    const historyDir=recipe.history_3d_dir||globalHistory3d;
    const videoDir=recipe.video_2d_dir||globalVideo2d;
    const resolvedHistory=recipe.resolved_history_3d_dir&&recipe.resolved_history_3d_dir!==historyDir?` <span class="rp-note">（实际目录：${esc(recipe.resolved_history_3d_dir)}）</span>`:'';
    const resolvedVideo=recipe.resolved_video_2d_dir&&recipe.resolved_video_2d_dir!==videoDir?` <span class="rp-note">（实际目录：${esc(recipe.resolved_video_2d_dir)}）</span>`:'';
    return `<h3>系统参数（全局生效）</h3><dl class="rp-sys-params"><div><dt>3D 历史记录路径</dt><dd><code>${esc(historyDir)}</code>${resolvedHistory}</dd></div><div><dt>2D 视频保存路径</dt><dd><code>${esc(videoDir)}</code>${resolvedVideo}</dd></div></dl><h3>2D 泡棉倒伏检测</h3><p>算法：${recipe.foam_algorithm==='rack_4'?'四层料架（半倾倒正常）':'二/三层料架'} · 泡棉颜色：${recipe.foam_color==='white'?'白色':'灰色'} · 检测时间：${duration} 秒 · 触发录像检测</p><h3>3D 铆钉定位</h3><p class="${summary.ready?'rp-ready':'rp-missing'}">${summary.ready?'标准模板已就绪':esc((summary.issues||['待示教']).join('；'))}</p>
      <h3>铆钉标准模板 · 相机坐标系</h3>${table(['铆钉','ROI x / y / 宽 / 高（px）','标准 X / Y / Z（mm）','检测分（非概率）','有效点 / 采样点','状态'],rows)}
      <p class="rp-note">算法：${esc(summary.version||'待建立铆钉模板')} · 图像尺寸：${esc(summary.image_size?.join(' × ')||'—')} · 保存时间：${esc(summary.taught_at||'—')}<br>模板拍照姿态：${summary.robot_transform_context?'已保存':'未保存，发送 PLC 前需有效手眼标定与拍照姿态'}<br>补偿限值：X ±${num(recipe.max_offset_x)} / Y ±${num(recipe.max_offset_y)} / Z ±${num(recipe.max_offset_z)} mm</p>`;
  }
  function render(){
    const query=$('search').value.trim().toLowerCase(),open=new Set([...$('list').querySelectorAll('details[open]')].map(e=>e.dataset.id));
    const shown=recipes.filter(r=>`${r.recipe_name} ${r.rack_type}`.toLowerCase().includes(query));
    $('list').innerHTML=shown.map(r=>`<details class="rp-card ${r.enabled?'':'rp-disabled'}" data-id="${r.id}" ${open.has(String(r.id))?'open':''}>
      <summary><strong class="rp-name">${esc(r.recipe_name)}</strong><span class="rp-badge">拍照位姿：${Number(r.capture_pose_slot)===2?'料框2（右）':'料框1（左）'}</span><span class="rp-layer">${r.layer_count} 层料架配方</span><span class="rp-badge">算法：${r.foam_algorithm==='rack_4'?'四层':'二/三层'}</span>${Number(r.layer_count)===4&&r.foam_algorithm!=='rack_4'?'<span class="rp-badge rp-missing">⚠ 4层建议切为四层算法</span>':''}<span class="rp-badge">泡棉：${r.foam_color==='white'?'白色':'灰色'}</span><span class="rp-badge">检测时间：${Number(r.foam_duration_seconds)||5} 秒</span><span class="rp-badge">料架号：${esc(r.rack_type||'未设置')}</span>
      <span class="rp-status ${r.enabled?'enabled':''}">${r.enabled?'✔ 已启用':'✕ 已禁用'}</span><span class="rp-template ${r.rivet_template?.ready?'rp-ready':'rp-missing'}">${r.rivet_template?.ready?'模板就绪':'需示教'}</span>
      <div class="rp-actions rp-row-actions"><button type="button" data-action="edit" data-id="${r.id}">编辑配方 / 限值</button><button type="button" data-action="copy" data-id="${r.id}">增加（复制）</button><button type="button" data-action="export" data-id="${r.id}">导出 JSON</button><button type="button" data-action="delete" data-id="${r.id}">删除</button></div></summary>
      <div class="rp-body">${details(r)}<div class="rp-actions"><a class="btn btn-primary" href="${root.dataset.workbench}?recipe_id=${r.id}">进入 3D 工作台 · 示教 / 检测</a></div></div></details>`).join('')||'<div class="rp-empty">暂无匹配配方，请新增配方。</div>';

  }
  async function load(){
    const [data,selected]=await Promise.all([request(api),request(defaults)]);recipes=data.recipes||[];
    const storage=data.global_storage_paths||selected;
    if(storage?.history_3d_dir)globalHistory3d=storage.history_3d_dir;
    if(storage?.video_2d_dir)globalVideo2d=storage.video_2d_dir;
    for(const slot of [1,2]) {
      const select=$('default-'+slot);
      select.replaceChildren(new Option('未选择',''));
      recipes.filter(r=>r.enabled).forEach(r=>select.add(new Option(r.recipe_name,String(r.id))));
      const selectedId=slot===1?selected.rack_recipe_id:selected.rack_recipe_2_id;
      const disabled=recipes.find(r=>r.id===selectedId&&!r.enabled);
      if(disabled)select.add(new Option(disabled.recipe_name+'（已禁用，请重新选择）',String(disabled.id)));
      select.value=selectedId||'';
    }
    render();
  }
  function edit(recipe=null,copy=false){
    editId=copy?null:recipe?.id;copyId=copy?recipe.id:null;$('form').reset();
    const values={capture_pose_slot:1,foam_algorithm:'rack_2_3',foam_color:'gray',foam_duration_seconds:5,recipe_name:'',rack_type:'',layer_count:3,layer_no:1,position_no:1,enabled:true,max_offset_x:10,max_offset_y:10,max_offset_z:10,history_3d_dir:globalHistory3d,video_2d_dir:globalVideo2d,...recipe};
    if(!values.history_3d_dir)values.history_3d_dir=globalHistory3d;
    if(!values.video_2d_dir)values.video_2d_dir=globalVideo2d;
    if(copy)values.recipe_name+=' - 副本';
    for(const el of $('form').elements)if(el.name&&values[el.name]!==undefined)el.value=String(values[el.name]);
    $('title').textContent=copy?'复制视觉配方':recipe?'编辑视觉配方':'新增视觉配方';$('dialog').showModal();
  }
  $('create').onclick=()=>edit();$('cancel').onclick=()=>$('dialog').close();$('search').oninput=render;
  if($('form').elements.layer_count&&$('form').elements.foam_algorithm){
    $('form').elements.layer_count.onchange=()=>{
      if(!editId&&!copyId&&Number($('form').elements.layer_count.value)===4){
        $('form').elements.foam_algorithm.value='rack_4';
      }
    };
  }
  if($('reset-paths'))$('reset-paths').onclick=()=>{
    $('form').elements.history_3d_dir.value=defaultHistory3d;
    $('form').elements.video_2d_dir.value=defaultVideo2d;
  };
  $('form').onsubmit=async e=>{
    e.preventDefault();const body=Object.fromEntries(new FormData($('form')));
    for(const key of ['capture_pose_slot','foam_duration_seconds','layer_count','layer_no','position_no','max_offset_x','max_offset_y','max_offset_z'])body[key]=Number(body[key]);
    body.history_3d_dir=String(body.history_3d_dir||'').trim();
    body.video_2d_dir=String(body.video_2d_dir||'').trim();
    if(!body.history_3d_dir||!body.video_2d_dir){note('请填写 3D 历史记录路径和 2D 视频保存路径',true);return;}
    if(!Number.isInteger(body.foam_duration_seconds)||body.foam_duration_seconds<1||body.foam_duration_seconds>10){note('检测时间只能为 1 至 10 秒的整数',true);return;}
    if(body.layer_no>body.layer_count){note('检测层号不能超过料架层数',true);return;}
    body.enabled=body.enabled==='true';if(editId)body.id=editId;if(copyId)body.source_recipe_id=copyId;
    $('save').disabled=true;
    try{await request(api,body,editId?'PATCH':'POST');$('dialog').close();await load();note('配方已保存，系统保存路径已全局同步生效。修改 3D 料架层数后请重新示教 3D 标准模板。');
    }catch(error){note(error.message,true);}finally{$('save').disabled=false;}
  };
  for(const slot of [1,2]) $('default-'+slot).onchange=async()=>{
    const select=$('default-'+slot);
    for(const n of [1,2])$('default-'+n).disabled=true;
    try{await request(defaults,{kind:'rack',rack_slot:slot,recipe_id:select.value?Number(select.value):null},'POST');note(`料框${slot}默认配方已${select.value?'更新；PLC 工作信号切换时自动使用对应配方':'清空；该料框自动检测需先选择有效配方'}`);}
    catch(e){note(e.message,true);await load();}finally{for(const n of [1,2])$('default-'+n).disabled=false;}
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
