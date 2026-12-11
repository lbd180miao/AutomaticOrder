(() => {
  const $ = id => document.getElementById(id);
  const initial = JSON.parse($('rack-initial').textContent);
  let cache = initial.rows_bottom_up, count = cache.length - 1, revision = 0;
  const recipes = JSON.parse($('rack-recipes').textContent);
  let current = initial;
  const labels = ['直尺高度', '标准位置', '拍照实际坐标'];
  for (let layers = 2; layers <= 5; layers++) {
    const option = document.createElement('option');
    option.value = layers; option.textContent = `${layers} 层`;
    $('rack-layers').append(option);
  }
  function readShifts() { return {'1': $('rack-shift-1').value, '2': $('rack-shift-2').value}; }
  function loadShifts(recipe) {
    for (const slot of [1, 2]) $('rack-shift-' + slot).value = recipe.photo_shifts?.[slot] ?? recipe.photo_shift ?? '';
  }
  function loadAlgorithm(recipe) {
    $('rack-algorithm').value = recipe.calculation_algorithm || 'formula';
    algorithmHint();
  }
  function algorithmHint() {
    $('rack-algorithm-hint').textContent = $('rack-algorithm').value === 'adjacent'
      ? '算法2：所有层均按相邻杆偏差相减。末层 =（顶部实际高度 − 顶部标准高度）−（P1实际高度 − P1标准高度）。'
      : '算法1：末层 = P1标准高度 − P1实际高度；其余层按相邻杆偏差相减。';
  }
  loadShifts(initial);
  loadAlgorithm(initial);
  function status(text, error = false) { $('rack-status').textContent = text; $('rack-status').classList.toggle('error', error); }
  function invalidate() {
    revision++;
    document.querySelectorAll('#rack-rows output').forEach(el => el.textContent = '');
    $('rack-preview-status').textContent = '';
    $('rack-calculation-details').replaceChildren();
  }
  function sync() {
    for (const i of [0, count]) { cache[i][2] = ''; }
    const photo = cache.slice(1, count).some(row => row[2].trim());
    document.querySelectorAll('#rack-rows input').forEach(el => {
      const i = +el.dataset.row, c = +el.dataset.col;
      el.value = cache[i][c];
      el.readOnly = ((i === 0 || i === count) && c === 2) || (photo && i > 0 && i < count && c === 0);
    });
  }
  function render() {
    $('rack-layers').value = count;
    for (const slot of [1, 2]) $('rack-shift-label-' + slot).textContent = `${count} 层料架${slot}换算差值`;
    while (cache.length <= count) cache.push(['', '', '']);
    $('rack-rows').replaceChildren();
    for (let i = count; i >= 0; i--) {
      const tr = document.createElement('tr'), title = document.createElement('td');
      title.textContent = `${i} 号杆` + (i === count ? '（顶部）' : i === 0 ? '（底部基准）' : `（铆钉${count-i}_Z坐标）`); tr.append(title);
      for (let c = 0; c < 3; c++) {
        const td = document.createElement('td'), hint = document.createElement('small'), input = document.createElement('input');
        const endpoint = (i === 0 || i === count) && c === 2;
        hint.textContent = c === 1 ? '必填：标准位置' : endpoint ? '无需填写' : c === 0 ? ((i === 0 || i === count) ? '必填：独立实际高度，可修改' : '无拍照坐标时必填；拍照时自动换算') : `铆钉${count-i}（P${count-i}）机器人 Z（mm）` ;
        if (endpoint) td.className = 'endpoint';
        input.readOnly = endpoint; input.dataset.row = i; input.dataset.col = c; input.inputMode = 'decimal'; input.setAttribute('aria-label', `${i}号杆${labels[c]}`);
        td.append(hint, input); tr.append(td);
      }
      const td = document.createElement('td'), z = document.createElement('span'), out = document.createElement('output');
      z.className = 'z-label'; z.textContent = i ? `Z${i-1}` : ''; out.id = `rack-out-${i}`; td.append(z, out); tr.append(td); $('rack-rows').append(tr);
    }
    renderNG();
    sync(); invalidate();
  }
  function renderNG() {
    $('rack-ng').replaceChildren();
    for (const slot of [1, 2]) {
      const form = document.createElement('form');
      const title = document.createElement('h3');
      title.textContent = `料架${slot} 重写PLC`; form.append(title);
      const inputs = [];
      for (let i = count-1; i >= 1; i--) {
        const label = document.createElement('label'), input = document.createElement('input');
        label.style.display = 'block';
        label.textContent = `${i}号杆直尺高度（mm，必填） `;
        input.type = 'number'; input.step = 'any'; input.required = true;
        label.append(input); form.append(label); inputs.push({i, input});
      }
      const button = document.createElement('button'), feedback = document.createElement('p');
      button.type = 'submit'; button.textContent = '计算重写PLC';
      feedback.setAttribute('role', 'status'); form.append(button, feedback);
      form.onsubmit = async event => {
        event.preventDefault();
        if (saving || !form.reportValidity()) return;
        const rows = cache.slice(0, count+1).map((row, i) => [(i === 0 || i === count) ? row[0] : '', row[1], '']);
        for (const {i, input} of inputs) rows[i][0] = input.value;
        const data = {...current, action: 'rewrite_ng', rack_slot: slot, rows_bottom_up: rows, calculation_algorithm: $('rack-algorithm').value};
        saving = true;
        const buttons = document.querySelectorAll('#rack-ng button, [data-action="save"]');
        buttons.forEach(el => el.disabled = true);
        const fields = document.querySelectorAll('#rack-layers, #rack-algorithm, #rack-shift-1, #rack-shift-2, #rack-rows input, #rack-ng input');
        fields.forEach(el => el.disabled = true);
        feedback.textContent = `正在计算并重写料架${slot} PLC…`;
        try {
          const response = await fetch(location.pathname, {method:'POST', headers:{'Content-Type':'application/json', 'X-CSRFToken':document.querySelector('[name=csrfmiddlewaretoken]').value}, body:JSON.stringify(data)});
          const payload = await response.json();
          if (!response.ok) throw new Error(payload.error || '重写失败');
          feedback.textContent = `料架${slot}写入并回读校验成功：` + payload.written.values.map((v,i) => `Z_${slot}[${i}]=${v}`).join('，');
        } catch (error) { feedback.textContent = error.message; }
        finally { saving = false; buttons.forEach(el => el.disabled = false); fields.forEach(el => el.disabled = false); }
      };
      $('rack-ng').append(form);
    }
  }
  function apply() {
    const n = Number($('rack-layers').value);
    if (!Number.isInteger(n) || n < 2 || n > 5) return status('层数须为 2～5 的整数。', true);
    if (n !== count) {
      recipes[count] = {...current, rows_bottom_up: cache, photo_shifts: readShifts(), calculation_algorithm: $('rack-algorithm').value};
      count = n;
      current = recipes[n] || {...initial, rows_bottom_up: Array.from({length:n+1}, () => ['', '', '']), photo_shifts: {'1': '', '2': ''}, photo_shift: '', calculation_algorithm: 'formula'};
      cache = current.rows_bottom_up.map(row => [...row]);
      loadShifts(current);
      loadAlgorithm(current);
      render(); status(`当前为 ${n} 层配方，修改后请保存。`);
    }
  }
  $('rack-layers').onchange = apply;
  $('rack-algorithm').onchange = () => { algorithmHint(); invalidate(); status('计算算法已修改，请保存当前层数配方。'); };
  $('rack-rows').oninput = event => {
    const el = event.target; if (!el.matches('input')) return;
    cache[+el.dataset.row][+el.dataset.col] = el.value; sync(); invalidate(); status('配方已修改，请保存。');
  };
  for (const slot of [1, 2]) $('rack-shift-' + slot).oninput = () => { invalidate(); status(`料架${slot}换算差值已修改，请保存配方。`); };
  $('rack-rows').onpaste = event => {
    const el = event.target; if (!el.matches('input') || el.readOnly) return;
    const text = event.clipboardData.getData('text'); if (!/[\t\n]/.test(text.trim())) return;
    event.preventDefault(); const block = text.replace(/[\r\n]+$/, '').split(/\r?\n/).map(line => line.split('\t'));
    const row = +el.dataset.row, col = +el.dataset.col;
    if (block.length > row+1 || block.some(values => values.length+col > 3)) return status('粘贴失败：数据超出三列输入范围。', true);
    block.forEach((values, dr) => values.forEach((value, dc) => { const i = row-dr, c = col+dc; if (!document.querySelector(`#rack-rows input[data-row="${i}"][data-col="${c}"]`).readOnly) cache[i][c] = value.trim(); }));
    sync(); invalidate(); status('已粘贴，请保存配方。');
  };
  let saving = false;
  $('rack-preview-slot').onchange = invalidate;
  $('rack-preview').onclick = async () => {
    const button = $('rack-preview'), feedback = $('rack-preview-status');
    invalidate();
    const version = revision, slot = Number($('rack-preview-slot').value);
    button.disabled = true;
    feedback.textContent = '正在验证计算…';
    try {
      const response = await fetch(location.pathname, {
        method: 'POST',
        headers: {'Content-Type': 'application/json', 'X-CSRFToken': document.querySelector('[name=csrfmiddlewaretoken]').value},
        body: JSON.stringify({...current, action: 'calculate', rack_slot: slot,
          rows_bottom_up: cache.slice(0, count+1), photo_shifts: readShifts(), calculation_algorithm: $('rack-algorithm').value})
      });
      const payload = await response.json();
      if (version !== revision) return;
      if (!response.ok) throw new Error(payload.error || '计算失败');
      const result = payload.result;
      const fmt = value => String(Number(value.toFixed(6)));
      const details = $('rack-calculation-details');
      const caption = document.createElement('p');
      const formulaTop = result.calculation_algorithm !== 'adjacent';
      caption.textContent = formulaTop ? `Z${result.layer_count-1} = ${result.layer_count-1}号杆（铆钉1）标准位置 − 同杆直尺高度；拍照模式下直尺高度由拍照坐标加换算差值得到。其他层使用原始偏差。` : `算法2叠加计算：包括末层Z${result.layer_count-1}在内，全部使用实际层间距减标准层间距。`;
      const table = document.createElement('table');
      table.className = 'rack-detail-table';
      const header = document.createElement('tr');
      for (const text of ['输出', '实际层间距', '标准层间距', '原始偏差', '顶部最终计算规则', '最终偏差 / PLC值']) {
        const th = document.createElement('th'); th.textContent = text; header.append(th);
      }
      table.append(header);
      for (let i = result.layer_count; i > 0; i--) {
        const x = result.calculated_heights, y = result.theoretical_heights;
        const actual = x[i] - x[i-1], standard = y[i] - y[i-1];
        const row = document.createElement('tr');
        for (const text of [(i === result.layer_count && formulaTop ? `Z${i-1}（${i-1}号杆标准 − 直尺）` : `Z${i-1}（${i}号杆 − ${i-1}号杆）`),
          `${fmt(x[i])} − ${fmt(x[i-1])} = ${fmt(actual)}`,
          `${fmt(y[i])} − ${fmt(y[i-1])} = ${fmt(standard)}`,
          `${fmt(actual)} − ${fmt(standard)} = ${fmt((result.base_robot_deviation || result.robot_deviation)[i-1])}`,
          i === result.layer_count && formulaTop ? `${i-1}号杆：${fmt(y[i-1])} − ${fmt(x[i-1])} = ${fmt(result.robot_deviation[i-1])} mm` : '使用原始偏差',
          `${fmt(result.robot_deviation[i-1])} mm / ${Math.trunc(result.robot_deviation[i-1])}`]) {
          const td = document.createElement('td'); td.textContent = text; row.append(td);
        }
        table.append(row);
      }
      details.replaceChildren(caption, table);
      result.calculated_heights.forEach((value, i) => { cache[i][0] = String(value); });
      sync();
      result.robot_deviation.forEach((value, i) => {
        $('rack-out-' + (i+1)).textContent = `${Number(value.toFixed(6))} mm`;
      });
      const integers = Array.from({length: 5}, (_, i) => Math.trunc(result.robot_deviation[i] || 0));
      feedback.textContent = `料架${slot}验证完成。换算高度（从下到上）：${result.calculated_heights.map(v => Number(v.toFixed(6))).join('，')} mm；按PLC规则截去小数后的预览：` +
        integers.map((v, i) => `Z_${slot}[${i}]=${v}`).join('，') + '。仅验证，未写入。';
    } catch (error) {
      if (version === revision) feedback.textContent = error.message;
    } finally { button.disabled = false; }
  };
  async function save() {
    if (saving) return;
    const button = document.querySelector('[data-action="save"]');
    saving = true; button.disabled = true;
    const version = revision, savedLayers = count;
    // Preserve saved routing settings when editing the recipe parameters.
    const data = {...current, action: 'save', rows_bottom_up: cache.slice(0, count+1), photo_shifts: readShifts(), calculation_algorithm: $('rack-algorithm').value};
    status('正在保存配方…');
    try {
      const response = await fetch(location.pathname, {method:'POST', headers:{'Content-Type':'application/json', 'X-CSRFToken':document.querySelector('[name=csrfmiddlewaretoken]').value}, body:JSON.stringify(data)});
      const payload = await response.json();
      if (!response.ok) throw new Error(payload.error || '保存失败');
      status(version === revision ? `${savedLayers} 层配方已保存。` : `${savedLayers} 层配方已保存，后续修改请再次保存。`);
    } catch (error) { status(error.message, true); }
    finally { saving = false; button.disabled = false; }
  }
  document.querySelector('[data-action="save"]').onclick = save;
  render();
})();
