/* Automatic two-row rivet display. Reuses the workbench frame snapshot. */
(function () {
  'use strict';
  const $ = id => document.getElementById(id);
  const panel = $('dp-panel');
  if (!panel) return;
  const canvas = $('dp-canvas'), ctx = canvas.getContext('2d');
  const depthCanvas = $('dp-depth-canvas'), depthCtx = depthCanvas.getContext('2d');
  const targets = ['P1_rivet', 'P2_rivet', 'P3_rivet'];
  const labels = ['1 号 · 上横杆铆钉', '2 号 · 下横杆铆钉', '3 号 · 下横杆铆钉'];
  const targetLabel = index => index === 1 && $('dp-rack-layers').value === '4' ? '2 号 · 中横杆铆钉' : labels[index];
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
  const twoLayer = () => $('dp-rack-layers').value === '2';
  const pointNames = () => single() ? ['P1'] : twoLayer() ? ['P1'] : $('dp-rack-layers').value === '4' ? ['P1', 'P2', 'P3'] : ['P1', 'P2'];
  const activeTargets = () => pointNames().map(name => name + "_rivet");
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
    $('dp-write-plc').disabled = single() || $('dp-rack-layers').value === '4' || state.busy || state.capturing || !state.evaluation?.result_id || state.evaluation?.plc_publish_allowed !== true;
    $('dp-template-results').hidden = single();
    $('dp-single-results').hidden = false;
    {
      const rows = state.centerPreview?.rivets || state.result?.rivets || (state.result?.detections || []).filter(d => d.measurement && d.candidates?.length).map(d => ({
        name: d.name, pixel: [d.candidates[0].u, d.candidates[0].v], score: d.candidates[0].score,
        radius_px: d.candidates[0].radius_px, measurement: d.measurement
      }));
      const body = $('dp-single-rows');
      body.replaceChildren();
      $('dp-single-coordinate').textContent = rows.length ? '' : state.centerPreview?.errorMessage || state.result?.errorMessage || '请点击开始计算，自动识别铆钉。';
      $('dp-single-coordinate').hidden = !!rows.length;
      rows.forEach(({name, pixel, score, radius_px, measurement: m}, index) => {
        const reason = m.quality_reasons?.join('，') || m.status;
        const coords = m.xyz_mm || m.candidate_xyz_mm;
        const estimated = !m.xyz_mm && !!coords;
        const row = document.createElement('tr');
        [single() ? index + 1 : name, fmt(score, 1), fmt(radius_px, 1), (m.valid_count ?? '—') + '/' + (m.sample_count ?? '—'),
          fmt(pixel[0], 2), fmt(pixel[1], 2), ...[0, 1, 2].map(i => fmt(coords?.[i]))]
          .forEach(value => cell(row, value));
        const statusCell = cell(row, m.xyz_mm
          ? (m.status === 'DIRECT_LOOKUP' ? '二维直取坐标'
            : m.status === 'ESTIMATED' ? '邻域估算坐标'
            : m.status === 'SPARSE_ESTIMATE' ? '扩大范围估算' : '坐标可用')
          : estimated ? '估算值 · 仅供参考' : '无法估算');
        statusCell.className = 'dp-coordinate-status';
        if (!coords || (!estimated && m.quality_reasons?.length)) {
          const detail = document.createElement('small');
          detail.textContent = reason;
          statusCell.appendChild(detail);
        }
        if (estimated) row.className = 'dp-estimated-row';
        body.appendChild(row);
      });
      if (single()) return;
    }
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
    for (const id of ['dp-save-standard', 'dp-save-recipe', 'dp-draft-status']) $(id).hidden = single();
    $('dp-save-standard').disabled = single() || state.busy || state.capturing || (!state.prepared || !recipeId() || !state.teachToken || !!state.drag);
    $('dp-save-standard').textContent = '保存当前帧为铆钉标准模板';
    panel.querySelectorAll('#dp-camera-results thead tr th:first-child').forEach(th => {th.textContent = '铆钉';});
    $('dp-empty').querySelector('small').textContent = '自动识别铆钉，确认标准位置后保存模板';
    $('dp-rack-layers').disabled = state.busy || state.capturing || !!state.drag;
    $('dp-mode-help').textContent = '按料架层数自动识别上下两排：4层每排3个，3层每排2个，2层每排1个。料架1／3D触发1取下排，料架2／3D触发2取上排；所选排从左到右对应 P1 起的编号。';
    $('dp-save-recipe').disabled = state.busy || state.capturing;
    $('dp-save-recipe').textContent = saveFeedback === '正在保存…' ? '正在保存…' : '保存配方';
    $('dp-draft-status').textContent = saveFeedback || (state.dirty ? '配方修改未保存' : state.config ? `料架${state.config.rack_slot} · 取${state.config.selected_row === 'top' ? '上' : '下'}排铆钉` : '请先载入图像');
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
    const rows = state.result?.two_d_detection?.rows || {};
    [['top', 'A', '#facc15'], ['bottom', 'B', '#4ade80']].forEach(([row, prefix, color]) => {
      const points = rows[row] || [];
      if (points.length !== 3) return;
      ctx.strokeStyle = color; ctx.lineWidth = unit;
      ctx.beginPath(); ctx.moveTo(points[0].u, points[0].v); ctx.lineTo(points[2].u, points[2].v); ctx.stroke();
      points.forEach((p, index) => {
        ctx.strokeStyle = color; ctx.lineWidth = 2*unit;
        ctx.beginPath(); ctx.arc(p.u, p.v, p.radius_px + 3*unit, 0, Math.PI*2); ctx.stroke();
        ctx.strokeStyle = '#ff3030'; ctx.beginPath();
        ctx.moveTo(p.u-6*unit,p.v); ctx.lineTo(p.u+6*unit,p.v);
        ctx.moveTo(p.u,p.v-6*unit); ctx.lineTo(p.u,p.v+6*unit); ctx.stroke();
        const selected = state.result.selected_row === row;
        const label = `${prefix}${index+1}${selected ? ' / P'+(index+1) : ''} (${p.u.toFixed(1)}, ${p.v.toFixed(1)})`;
        ctx.font = `${12*unit}px sans-serif`;
        const x = Math.max(4*unit, Math.min(p.u-60*unit, canvas.width-ctx.measureText(label).width-4*unit));
        const y = Math.max(16*unit, p.v-p.radius_px-10*unit);
        ctx.lineWidth = 3*unit; ctx.strokeStyle = '#000'; ctx.strokeText(label,x,y);
        ctx.fillStyle = color; ctx.fillText(label,x,y);
      });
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
    $('dp-rack-layers').value = String(state.config.rack_layers);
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
      const saved = await request(panel.dataset.saveUrl, {...state.prepared, recipe_id: selectedRecipe, config: state.config});
      checkFrame();
      if (revision !== state.revision) throw new Error('保存期间草稿发生变化，请重新保存。');
      state.config = saved.config || state.config;
      savedConfig = clone(state.config);
      state.teachToken = null; state.result = null; state.centerPreview = null; state.evaluation = null;
      draw(); renderResults();
      state.dirty = false; state.redraw = false;
      const name = $('recipe-select')?.selectedOptions?.[0]?.textContent.trim() || selectedRecipe;
      saveFeedback = '已保存到配方';
      status(state.reference
        ? `自动识别配置已保存到配方「${name}」。点击「开始计算」即可按自动识别结果 计算当前铆钉坐标与标准模板的差值。`
        : `自动识别配置已保存到配方「${name}」。请点击「开始计算」，确认标准位置中心点后保存标准模板。`);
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
    if (data.teaching_only || !data.reference) {
      status([data.teaching_reason, '已计算铆钉中心。请确认当前图像为料架标准位置，点击右侧「保存当前帧为铆钉标准模板」，然后再次开始计算偏差。'].filter(Boolean).join('；'));
      return;
    }
    status(data.is_success === false ? [data.failure_reason, ...(data.result.registration?.failure_reasons || [])].filter(Boolean).join("；") : data.result.registration
      ? data.result.success ? (data.plc_partial_groups ? '上中下横杆检测通过，三组偏差见右侧；前两组（A/B）可写入 PLC，第三组（C）仅本机保留。' : data.detection_only ? '上中下横杆检测通过，三组偏差见右侧；暂不发送 PLC。' : '所选铆钉检测通过，坐标偏差与 A/B 补偿见右侧。')
        : `检测未通过：${(data.result.registration.failure_reasons || ['请查看铆钉检测详情']).join('；')}。当前仅显示候选位置。`
      : data.result.success ? ['相机坐标已计算，右侧显示与标准模板的差值。', ...(data.result.warnings || [])].join('\n') : `${data.result.errorCode}：${data.result.errorMessage}`);

  }));
  $('dp-write-plc').addEventListener('click', () => action(async () => {
    checkFrame();
    const evaluation = state.evaluation;
    if (!evaluation?.result_id || evaluation.plc_publish_allowed !== true) throw new Error('请先完成当前配方的有效检测。');
    const data = await request('/vision/api/vision/3d/write-plc/', {result_id:evaluation.result_id});
    const response = data.plc_response || data.data?.plc_response;
    if (!response?.success) throw new Error(response?.error || 'PLC 回写未成功');
    evaluation.plc_publish_allowed = false;
    status('机器人坐标系差值已发送到 PLC，两组 XYZ 均已更新。');
  }));
  $('dp-save-standard').addEventListener('click', () => action(async () => {
    checkFrame();
    if (!state.teachToken) throw new Error('请先点击开始计算并检查中心点，再保存示教模板。');
    const selectedRecipe = recipeId(), prepared = state.prepared;
    const data = await request(panel.dataset.cloudMatchUrl, {...frameRequest(), ...prepared,
      recipe_id: selectedRecipe, config: clone(savedConfig), action: 'save_template',
      use_saved_config: true, teach_token: state.teachToken});
    checkFrame();
    if (state.prepared !== prepared || selectedRecipe !== recipeId()) return;
    state.centerPreview = null; state.result = data.result; state.evaluation = data;
    state.reference = data.reference; state.teachToken = null;
    draw();
    const name = $('recipe-select')?.selectedOptions?.[0]?.textContent.trim() || selectedRecipe;
    status(`铆钉标准模板已保存到配方「${name}」。请加载待测帧后开始计算。`);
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
  $('dp-rack-layers').addEventListener('change', () => {
    state.selected = 0; state.redraw = false;
    if (state.config) {
      state.config.rack_layers = (twoLayer() ? 2 : Number($('dp-rack-layers').value));
      // Preserve legacy two-layer layout metadata until the user changes layers.
      if (!twoLayer()) delete state.config.rack_layout;
      state.config.rois = state.config.rois.filter(r => activeTargets().includes(r.target));
      edited();
      status('料架层数已修改，请保存配方并重新保存铆钉标准模板。');
    } else { refresh(); renderResults(); }
  });
  $('recipe-select')?.addEventListener('change', () => {
    $('dp-rack-layers').value = '3';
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
