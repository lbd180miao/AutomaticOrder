/* Automatic two-row rivet display. Reuses the workbench frame snapshot. */
(function () {
  'use strict';
  const $ = id => document.getElementById(id);
  const panel = $('dp-panel');
  if (!panel) return;
  const canvas = $('dp-canvas'), ctx = canvas.getContext('2d');
  const depthCanvas = $('dp-depth-canvas'), depthCtx = depthCanvas.getContext('2d');
  const algorithm = () => 'rivet';
  const regionLabel = index => `铆钉 ${index + 1}`;
  const centerLabel = index => {
    if (state.result?.rivets) return `${state.result.rivets[index]?.name || (index + 1) + ' 号'}铆钉中心`;
    const stage = state.result?.registration ? (state.result.success ? '铆钉中心' : '候选中心') : '基准中心';
    return `${state.result?.points?.[index]?.name || pointNames()[index]} ${stage}`;
  };
  const colors = ['#facc15', '#38bdf8', '#4ade80', '#e879f9'];
  const state = {config: null, image: null, depthImage: null, prepared: null, selected: 0, result: null, drag: null, busy: false, revision: 0,
    centerPreview: null, evaluation: null, teachToken: null, reference: null, forensicFrame: null, capturing: false, dirty: false, redraw: false};
  const clone = value => JSON.parse(JSON.stringify(value));
  let savedConfig = null;
  let calculating = false;
  let saveFeedback = '';
  let recipeReloadPending = false;
  const recipeId = () => String($('recipe-select')?.value || $('recipe-id')?.value || '');
  const single = () => false;
  const pointNames = () => state.result?.points?.map(p => p.name) || Array.from({length: (state.config?.rack_layers || 3)-1}, (_, i) => `P${i+1}`);
  const status = text => { $('dp-status').textContent = text; };
  const currentFrame = () => window.rackLocatorOfflineBridge?.snapshot();
  // Frame snapshots also contain saved template points and old results. Those
  // can exceed Django's request limit; the server already owns that data.
  const frameRequest = (snapshot = currentFrame()) => ({
    pointcloud_token: snapshot?.pointcloud_token,
    source: snapshot?.source,
    package_library: snapshot?.package_library,
    package_recipe_id: snapshot?.package_recipe_id,
    raw_rgb_image_url: snapshot?.raw_rgb_image_url,
    recipe_id: snapshot?.recipe_id,
    layer_no: snapshot?.layer_no,
    rack_slot: Number($('dp-debug-rack-slot').value),
  });
  const fmt = (value, digits = 3) => {
    if (!Number.isFinite(value)) return '—';
    const rounded = value.toFixed(digits);
    return Number(rounded) === 0 ? (0).toFixed(digits) : rounded;
  };
  // Show native camera XYZ in the same axis order and signs as the measurement.
  const xyz = values => Array.isArray(values) ? values.map(v => fmt(v)).join(' / ') : '—';
  function cell(row, text, header = false) {
    const item = document.createElement(header ? 'th' : 'td'); item.textContent = text; row.appendChild(item); return item;
  }
  function renderResults() {
    $('dp-template-results').hidden = single();
    window.rackResultTables.render(panel, state.evaluation, state.reference?.measurement, pointNames());
  }
  function checkFrame() {
    if (!state.prepared || state.prepared.recipe_id !== recipeId() ||
        state.prepared.frame !== currentFrame()?.pointcloud_token) {
      throw new Error('当前配方或采集帧已变化，请点击「载入当前原图」后再操作。');
    }
  }
  async function request(url, body) {
    const response = await fetch(url, {method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-CSRFToken': document.querySelector('[name=csrfmiddlewaretoken]')?.value || ''},
      body: JSON.stringify(body)});
    let data;
    try { data = await response.json(); } catch (_) {
      throw new Error(`接口未返回有效 JSON（HTTP ${response.status}）：${url}。请检查服务端错误日志。`);
    }
    if (!response.ok || !data.success) {
      const error = new Error([data.errorCode, data.errorMessage || data.error].filter(Boolean).join('：'));
      error.stage = data.stage; error.code = data.errorCode;
      throw error;
    }
    return data;
  }
  function refresh() {
    for (const id of ['dp-save-recipe', 'dp-draft-status']) $(id).hidden = single();
    panel.querySelectorAll('#dp-camera-results thead tr th:first-child').forEach(th => {th.textContent = '铆钉';});
    $('dp-empty').querySelector('small').textContent = '自动识别铆钉并输出本次机器人 XYZ，无需模板';
    $('dp-debug-rack-slot').disabled = state.busy || state.capturing || state.dirty;
    $('dp-mode-help').textContent = '全图识别并显示所有达到 HALCON 阈值的铆钉，不限制层数或排数。3D 触发1／左侧料架取下排，3D 触发2／右侧料架取上排；所选排从左到右：两层配方取前1个、三层取前2个、四层取前3个，编号 P1、P2…。';
    $('dp-save-recipe').disabled = state.busy || state.capturing;
    $('dp-save-recipe').textContent = saveFeedback === '正在保存…' ? '正在保存…' : '保存配方';
    $('dp-draft-status').textContent = saveFeedback || (state.dirty ? '配方修改未保存' : state.config ? `料架${state.config.rack_slot} · 全图识别 · ${state.config.selected_row === 'top' ? '取上排' : '取下排'}` : '请先载入图像');
    $('dp-evaluate').disabled = state.busy || state.capturing;

  }

  function edited() {
    saveFeedback = '';
    state.dirty = true;
    state.revision++;

    status('识别配方已修改，请保存配方。');
    refresh(); draw(); renderResults();
  }
  function drawDepth() {
    depthCtx.clearRect(0, 0, depthCanvas.width, depthCanvas.height);
    depthCanvas.hidden = !state.depthImage;
    if (!state.depthImage) return;
    depthCtx.drawImage(state.depthImage, 0, 0);
    const unit = depthCanvas.width / (depthCanvas.getBoundingClientRect().width || depthCanvas.width);
    depthCtx.font = `${16*unit}px sans-serif`;
    state.result?.pixels?.forEach((pixel, index) => {
      if (!pixel?.every(Number.isFinite)) return;
      const [x, y] = pixel;
      depthCtx.strokeStyle = '#fff'; depthCtx.fillStyle = '#fff'; depthCtx.lineWidth = 2*unit;
      depthCtx.beginPath(); depthCtx.arc(x, y, 6*unit, 0, Math.PI*2);
      depthCtx.moveTo(x-12*unit, y); depthCtx.lineTo(x+12*unit, y);
      depthCtx.moveTo(x, y-12*unit); depthCtx.lineTo(x, y+12*unit); depthCtx.stroke();
      depthCtx.fillText(centerLabel(index), x+14*unit, y-10*unit);
    });
  }
  async function loadDepth(data, prepared) {
    state.depthImage = null; drawDepth();
    $('dp-depth-source').textContent = '正在生成对应点云伪彩图…';
    try {
      const img = new Image(); img.src = data.depth_preview_url; await img.decode();
      if (state.prepared !== prepared) return;
      if (img.naturalWidth !== canvas.width || img.naturalHeight !== canvas.height) throw new Error('原图与点云尺寸不一致');
      depthCanvas.width = canvas.width; depthCanvas.height = canvas.height;
      state.depthImage = img;
      $('dp-depth-source').textContent = data.pointcloud_name;
      drawDepth();
    } catch (error) {
      if (state.prepared !== prepared) return;
      state.depthImage = null; drawDepth();
      $('dp-depth-source').textContent = `点云预览未完成：${error.message}`;
    }
  }
  function draw() {
    drawDepth();
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    if (!state.image) return;
    ctx.drawImage(state.image, 0, 0);
    const unit = canvas.width / (canvas.getBoundingClientRect().width || canvas.width);
    const detection = state.result?.two_d_detection;
    const matches = detection?.matches || Object.values(detection?.rows || {}).flat();
    matches.forEach((p, index) => {
      if (p.row_accepted === false) return;
      const output = state.result?.points?.find(point => point.pixel && Math.hypot(point.pixel[0]-p.u, point.pixel[1]-p.v) < .01);
      const color = output ? '#facc15' : '#4ade80';
      ctx.strokeStyle = color; ctx.lineWidth = 2*unit;
      ctx.beginPath(); ctx.arc(p.u, p.v, p.radius_px + 3*unit, 0, Math.PI*2); ctx.stroke();
      ctx.strokeStyle = '#ff3030'; ctx.beginPath();
      ctx.moveTo(p.u-6*unit,p.v); ctx.lineTo(p.u+6*unit,p.v);
      ctx.moveTo(p.u,p.v-6*unit); ctx.lineTo(p.u,p.v+6*unit); ctx.stroke();
      const label = `${p.name || 'R'+(index+1)}${output ? ' / '+output.name : ''} (${p.u.toFixed(1)}, ${p.v.toFixed(1)})`;
      ctx.font = `${12*unit}px sans-serif`;
      const x = Math.max(4*unit, Math.min(p.u-60*unit, canvas.width-ctx.measureText(label).width-4*unit));
      const y = Math.max(16*unit, p.v-p.radius_px-10*unit);
      ctx.lineWidth = 3*unit; ctx.strokeStyle = '#000'; ctx.strokeText(label,x,y);
      ctx.fillStyle = color; ctx.fillText(label,x,y);
    });
  }

  // Pixel coordinates are diagnostic hover text, separate from camera XYZ (mm).
  [canvas, depthCanvas].forEach(surface => {
    surface.addEventListener('pointermove', event => {
      if (state.drag) { surface.title = ''; return; }
      const rect = surface.getBoundingClientRect();
      const x = (event.clientX - rect.left) * surface.width / rect.width;
      const y = (event.clientY - rect.top) * surface.height / rect.height;
      const radius = 16 * surface.width / rect.width;
      const index = state.result?.pixels?.findIndex(pixel => pixel?.every(Number.isFinite)
        && Math.hypot(pixel[0] - x, pixel[1] - y) <= radius) ?? -1;
      const pixel = state.result?.pixels?.[index];
      surface.title = index < 0 ? '' : `${centerLabel(index)} · 图像像素坐标 (${pixel[0].toFixed(2)}, ${pixel[1].toFixed(2)}) px`;
    });
    surface.addEventListener('pointerleave', () => { surface.title = ''; });
  });
  async function action(fn) {
    if (state.busy || state.capturing) return;
    state.busy = true; refresh();
    try {await fn(); return true;} catch (error) {
      state.result = {success: false, stage: error.stage, errorCode: error.code, errorMessage: error.message};
      state.evaluation = {result: state.result}; state.teachToken = null;
      draw(); status(error.message);
      return false;
    }
    finally {
      state.busy = false; refresh(); renderResults();
      if (recipeReloadPending && !state.capturing) {
        recipeReloadPending = false;
        if (currentFrame()?.pointcloud_token) await action(loadFrame);
      }
    }
  }
  async function loadFrame() {
    saveFeedback = '';
    const snapshot = currentFrame(), selectedRecipe = recipeId();
    if (!snapshot?.pointcloud_token) throw new Error('请先点击「采集点云」。');
    status('正在读取相机原图和自动识别配方…');
    const data = await request(panel.dataset.prepareUrl, {...frameRequest(snapshot), recipe_id: selectedRecipe, algorithm: algorithm()});
    const img = new Image(); img.src = data.image_url; await img.decode();
    if (selectedRecipe !== recipeId() || snapshot.pointcloud_token !== currentFrame()?.pointcloud_token) throw new Error('加载期间配方或采集帧变化，请重新载入。');
    state.dirty = false; state.redraw = false;
    state.image = img; state.config = data.config; savedConfig = clone(data.config);
    state.config.rack_layers = data.config.rack_layers;
    state.centerPreview = null;
    state.selected = 0; state.result = null; state.evaluation = null; state.teachToken = null; state.reference = data.reference;
    state.prepared = {image_token: data.image_token, cloud_token: data.cloud_token, recipe_id: selectedRecipe, frame: snapshot.pointcloud_token};
    canvas.width = data.width; canvas.height = data.height; canvas.hidden = false; canvas.style.display = 'block';
    $('dp-empty').hidden = true;
    status(`原图 ${data.width} × ${data.height}，配方 #${selectedRecipe}。${data.three_d_status}`);
    state.revision++; refresh(); draw();
    void loadDepth(data, state.prepared);
  }
  $('dp-save-recipe').addEventListener('click', () => action(async () => {
    try {
      if (!recipeId()) throw new Error('请先选择配方。');
      if (!state.prepared || !state.config) throw new Error('请先采集或加载点云。');
      checkFrame();
      const selectedRecipe = recipeId(), revision = state.revision;
      saveFeedback = '正在保存…'; refresh();
      const saved = await request(panel.dataset.saveUrl, {...state.prepared, recipe_id: selectedRecipe, rack_slot: Number($('dp-debug-rack-slot').value), config: state.config});
      checkFrame();
      if (revision !== state.revision) throw new Error('保存期间草稿发生变化，请重新保存。');
      state.config = saved.config || state.config;
      savedConfig = clone(state.config);
      state.teachToken = null; state.result = null; state.centerPreview = null; state.evaluation = null;
      draw(); renderResults();
      state.dirty = false; state.redraw = false;
      const name = $('recipe-select')?.selectedOptions?.[0]?.textContent.trim() || selectedRecipe;
      saveFeedback = '已保存到配方';
      status(`自动识别配置已保存到配方「${name}」。可直接计算本次铆钉机器人 XYZ。`);
    } catch (error) {
      saveFeedback = `保存失败：${error.message}`;
      status(saveFeedback);
    }
  }));
  $('dp-evaluate').addEventListener('click', () => action(async () => {
    if (!state.prepared || state.prepared.recipe_id !== recipeId() || state.prepared.frame !== currentFrame()?.pointcloud_token) await loadFrame();
    if (state.dirty) throw new Error('配方修改尚未保存，请先点击「保存配方」。');
    checkFrame(); state.result = null; state.centerPreview = null; state.evaluation = null; state.teachToken = null;
    const prepared = state.prepared;
    calculating = true; refresh();
    status('正在使用已保存配方识别铆钉中心…');
    let data;
    try {
      data = await request(panel.dataset.cloudMatchUrl, {...frameRequest(), ...prepared,
        config: clone(savedConfig), use_saved_config: true, coordinate_system: 'camera'});
      checkFrame();
      if (state.prepared !== prepared) return;
    } finally { calculating = false; }
    state.centerPreview = null;
    state.result = data.result; state.evaluation = data; state.teachToken = data.teach_token; state.reference = data.reference;
    draw();
    const count = data.result?.two_d_detection?.matches?.length || 0;
    status(`全图识别 ${count} 个铆钉。` + (data.is_success
      ? (data.fallback_used ? `铆钉识别 NG，已使用料架${data.fallback_source.rack_slot}备用 Z 计算偏差：${data.z_compensations.join('，')}；未写入 PLC。` : '本次铆钉机器人 XYZ 已计算并保存；未写入 PLC。')
      : '计算未通过：' + (data.error_message || data.result?.errorMessage || '请查看检测详情')));
  }));
  function invalidateFrame() {
    state.centerPreview = null;
    saveFeedback = '';
    state.dirty = false; state.redraw = false;
    state.revision++; state.result = null; state.evaluation = null; state.teachToken = null; state.reference = null; state.drag = null;
    savedConfig = null; state.prepared = null; state.image = null; state.config = null; state.depthImage = null;
    $('dp-depth-source').textContent = '采集或导入后显示对应点云';
    canvas.hidden = true; canvas.style.display = 'none'; $('dp-empty').hidden = false;

    status('采集点云后点击「开始计算」，自动载入原图与识别配方。'); refresh(); draw(); renderResults();
  }
  $('dp-debug-rack-slot').addEventListener('change', () => {
    invalidateFrame();
    recipeReloadPending = !!currentFrame()?.pointcloud_token;
    status('调试料架已切换，请确认当前图像来自该料架，再开始计算。');
  });
  $('recipe-select')?.addEventListener('change', () => {
    invalidateFrame();
    // The source frame is independent of the recipe. Reload its canvas with
    // the newly selected recipe's automatic selection/reference instead of discarding the view.
    recipeReloadPending = !!currentFrame()?.pointcloud_token;
    if (recipeReloadPending && !state.busy && !state.capturing) {
      recipeReloadPending = false;
      void action(loadFrame);
    }
  });
  $('rl-depth-image')?.addEventListener('load', () => {
    if (state.prepared && state.prepared.frame !== currentFrame()?.pointcloud_token) invalidateFrame();
    else if (state.forensicFrame && state.forensicFrame !== currentFrame()?.pointcloud_token) invalidateFrame();
  });
  const bridge = window.rackLocatorOfflineBridge;
  if (bridge) {
    // Capture owns the entire transition through image decoding. DOM mutations
    // and hidden preview image events are not completion signals.
    bridge.startCapture = () => {
      if (state.busy || state.capturing || state.drag) throw new Error('当前操作尚未完成，请等待处理完成后再采集。');
      invalidateFrame();
      state.capturing = true; refresh();
      $('dp-frame-status').textContent = '正在采集相机数据…';
    };
    bridge.finishCapture = async () => {
      state.capturing = false;
      recipeReloadPending = false;
      $('dp-frame-status').textContent = '采集完成，正在载入原图与识别配方…';
      if (!await action(loadFrame)) throw new Error(`加载画布失败：${$('dp-status').textContent}`);
      $('dp-frame-status').textContent = '相机原图与识别配方 已载入，可以开始自动识别。';
    };
    bridge.failCapture = error => {
      state.capturing = false; refresh();
      $('dp-frame-status').textContent = error.message;
      status(error.message);
    };
    const originalSnapshot = bridge.snapshot.bind(bridge), originalLoad = bridge.load.bind(bridge);
    bridge.snapshot = () => {
      const snapshot = originalSnapshot();
      if ($('rack-workbench').dataset.mode !== 'dual') return snapshot;
      const current = state.prepared?.frame === snapshot.pointcloud_token && state.prepared?.recipe_id === recipeId();
      return {...snapshot, result: current ? state.evaluation?.result || null : null,
        roi_config: {...snapshot.roi_config, ...(current && state.config ? {[algorithm() + '_config']:state.config} : {})}};
    };
    bridge.load = async payload => {
      if (state.busy || state.capturing) throw new Error('当前操作尚未完成，请稍后重新加载数据包。');
      originalLoad(payload); invalidateFrame();
      $('dp-frame-status').textContent = '数据包已加载，正在自动载入原图与识别配方…';
      // The prepare endpoint reads the original frame directly. A hidden preview
      // may fail or never emit load, and must not gate the actual canvas.
      if (!await action(loadFrame)) {
        const message = `加载画布失败：${$('dp-status').textContent}`;
        $('dp-frame-status').textContent = message;
        throw new Error(message);
      }
      $('dp-frame-status').textContent = '数据包原图与识别配方 已载入画布。';
    };
  }
  window.addEventListener('rack-cloud-result', event => {
    if (!state.prepared) return;
    const data = event.detail;
    state.result = data.result; state.evaluation = data; state.reference = data.reference;
    draw(); renderResults();
  });
  window.addEventListener('resize', draw);
  refresh(); renderResults();
})();
