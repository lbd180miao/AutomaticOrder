document.querySelectorAll('.mes-api-form').forEach(form => {
  form.addEventListener('submit', async event => {
    event.preventDefault();
    const button = form.querySelector('button');
    const card = form.closest('.mes-api-card');
    const summary = card.querySelector('.mes-result-summary');
    const raw = card.querySelector('.mes-raw-response');
    const output = card.querySelector('.mes-card-result');
    const payload = {rack_code: form.elements.rack_code.value.trim()};
    if (form.elements.product_code) payload.product_code = form.elements.product_code.value.trim();
    if (!payload.rack_code || (form.elements.product_code && !payload.product_code)) {
      summary.textContent = '请填写完整的请求参数。'; summary.dataset.state = 'error'; return;
    }
    const label = button.textContent;
    button.disabled = true; button.textContent = '调用中…';
    summary.textContent = '正在等待 MES 返回…'; summary.dataset.state = 'loading'; raw.hidden = true;
    try {
      const response = await fetch(form.dataset.url, {method: 'POST', headers: {'Content-Type':'application/json', 'X-CSRFToken':form.elements.csrfmiddlewaretoken.value}, body:JSON.stringify({action:form.dataset.action,payload})});
      const data = await response.json();
      output.textContent = JSON.stringify(data, null, 2); raw.hidden = false;
      const success = response.ok && data.success;
      summary.dataset.state = success ? 'success' : 'error';
      summary.textContent = success ? '调用成功' : ('调用失败：' + (data.error || data.message || '请查看原始响应'));
      if (form.dataset.action === 'UPLOAD_BOXING_RESULT' && success) {
        summary.textContent = '上传成功 · 区位号：' + (data.bin_code || 'MES 未返回区位号');
      }
      if (form.dataset.action === 'GET_RACK_RECIPE') raw.open = true;
    } catch (error) { summary.dataset.state = 'error'; summary.textContent = '请求异常：' + error.message; }
    finally { button.disabled = false; button.textContent = label; }
  });
});

const editor = document.getElementById('binding-dialog');
const bindingForm = document.getElementById('binding-form');
const boundSection = document.getElementById('binding-bound-section');
const boundList = document.getElementById('binding-bound-list');
const productsLabel = document.getElementById('binding-products-label');
const productsInput = document.getElementById('binding-products-input');
const productsHint = document.getElementById('products-hint');
const deletion = document.getElementById('binding-delete-dialog');
const deleteForm = document.getElementById('binding-delete-form');
const sealDialog = document.getElementById('binding-seal-dialog');
const sealForm = document.getElementById('binding-seal-form');
let activeCellEditor = null;

function readRowCodes(row) {
  const rows = Array.from(row.querySelectorAll('.binding-products .binding-code-row'));
  const all = [];
  const bound = [];
  const pending = [];
  const queued = [];
  const failed = [];
  rows.forEach(item => {
    const code = (item.dataset.code || item.querySelector('.binding-code-text')?.textContent || '').trim();
    if (!code) return;
    all.push(code);
    if (item.dataset.queued === '1') queued.push(code);
    if (item.dataset.bound === '1') bound.push(code);
    else if (item.dataset.queued === '1') pending.push(code);
    else failed.push(code);
  });
  return {all, bound, pending, queued, failed};
}

document.querySelectorAll('.binding-rack, .binding-products, .binding-bin').forEach(cell => {
  if (cell.classList.contains('is-locked')) return;
  cell.tabIndex = 0;
  cell.title = '双击编辑，回车保存，Esc 取消';
  const begin = () => {
    if (activeCellEditor) { activeCellEditor.focus(); return; }
    const row = cell.closest('tr');
    if (row.dataset.sealStatus === 'OK') return;
    const editButton = row.querySelector('[data-edit]');
    if (!editButton) return;
    const codes = readRowCodes(row);
    const field = cell.classList.contains('binding-rack') ? 'rack_code' : cell.classList.contains('binding-bin') ? 'bin_code' : 'product_codes';
    if (codes.bound.length > 0 && field === 'rack_code') return;
    if (codes.bound.length > 0 && field === 'product_codes') {
      openEditor(editButton);
      return;
    }
    const values = {rack_code: editButton.dataset.rack, bin_code: editButton.dataset.bin, product_codes: codes.all.join('\n')};
    const original = Array.from(cell.childNodes);
    const input = document.createElement(field === 'product_codes' ? 'textarea' : 'input');
    input.className = 'mes-inline-input';
    input.value = values[field];
    input.setAttribute('aria-label', {rack_code:'料框码', bin_code:'区位号', product_codes:'全部产品条码'}[field]);
    if (field === 'product_codes') input.rows = Math.max(3, Math.min(10, codes.all.length + 1));
    else input.maxLength = field === 'rack_code' ? 64 : 128;
    const hint = document.createElement('small');
    hint.textContent = field === 'product_codes' ? '每行一个；Shift+回车换行，回车保存，Esc 取消' : '回车保存，Esc 取消';
    const status = document.createElement('p');
    status.className = 'mes-form-error';
    status.setAttribute('role', 'status');
    cell.replaceChildren(input, hint, status);
    activeCellEditor = input;
    const restore = () => { cell.replaceChildren(...original); activeCellEditor = null; cell.focus(); };
    input.addEventListener('keydown', async event => {
      if (event.isComposing || event.keyCode === 229) return;
      if (event.key === 'Escape' && !input.disabled) { event.preventDefault(); restore(); return; }
      if (event.key !== 'Enter' || event.shiftKey || input.disabled) return;
      event.preventDefault();
      values[field] = input.value;
      if (input.value === (field === 'product_codes' ? codes.all.join('\n') : field === 'rack_code' ? editButton.dataset.rack : editButton.dataset.bin)) { restore(); return; }
      const body = new FormData();
      body.set('csrfmiddlewaretoken', bindingForm.elements.csrfmiddlewaretoken.value);
      body.set('operation', 'save'); body.set('id', editButton.dataset.edit);
      Object.entries(values).forEach(([key, value]) => body.set(key, value));
      input.disabled = true; status.textContent = '保存中…';
      try {
        const response = await fetch(bindingForm.action, {method:'POST', headers:{Accept:'application/json'}, body});
        if (response.status === 404) throw new Error('该记录已不存在，请刷新列表后重试。');
        const result = await response.json();
        if (!response.ok || !result.success) throw new Error(result.error || '保存失败，请重试。');
        window.location.reload();
      } catch (error) { status.textContent = error.message; input.disabled = false; input.focus(); }
    });
    input.focus(); input.select();
  };
  cell.addEventListener('dblclick', begin);
  cell.addEventListener('keydown', event => {
    if (event.target === cell && (event.key === 'Enter' || event.key === 'F2')) { event.preventDefault(); begin(); }
  });
});

function openEditor(button) {
  if (activeCellEditor) { activeCellEditor.focus(); return; }
  bindingForm.reset();
  bindingForm.querySelector('.mes-form-error').textContent = '';
  bindingForm.elements.id.value = button ? button.dataset.edit : '';
  document.getElementById('binding-dialog-title').textContent = button ? '编辑绑定' : '新增绑定';
  bindingForm.elements.rack_code.readOnly = false;
  bindingForm.elements.rack_code.required = !(button && !button.dataset.rack);
  bindingForm.elements.rack_code.title = '';
  boundSection.hidden = true;
  boundList.replaceChildren();
  productsInput.name = 'product_codes';
  productsLabel.textContent = '全部产品条码';
  productsHint.textContent = '每行一个产品条码，可留空；重复条码自动合并。';

  if (button) {
    const row = button.closest('tr');
    const codes = readRowCodes(row);
    bindingForm.elements.rack_code.value = button.dataset.rack;
    bindingForm.elements.bin_code.value = button.dataset.bin;
    const expected = Number(button.dataset.expected || 0);
    bindingForm.elements.expected_quantity.value = expected > 0 ? String(expected) : '';
    if (codes.bound.length > 0) {
      bindingForm.elements.rack_code.readOnly = true;
      bindingForm.elements.rack_code.title = '已有产品条码成功绑定 MES，不可修改料框码';
      boundSection.hidden = false;
      codes.bound.forEach(code => {
        const chip = document.createElement('span');
        chip.className = 'binding-bound-chip';
        chip.textContent = code;
        boundList.appendChild(chip);
      });
      productsInput.name = 'pending_product_codes';
      productsLabel.textContent = '新增 / 待绑产品条码';
      productsInput.value = codes.pending.join('\n');
      productsHint.textContent = '每行一个；此处仅维护新增或尚未绑定 MES 的条码，保存后再点击「手动封箱」依次绑定并封箱。';
    } else {
      productsInput.value = codes.pending.join('\n');
    }
    if (codes.failed.length) {
      boundSection.hidden = false;
      codes.failed.forEach(code => {
        const chip = document.createElement('span');
        chip.className = Array.from(row.querySelectorAll('.binding-code-row'))
          .find(item => item.dataset.code === code)?.className || 'binding-code-row is-failed';
        chip.textContent = code + '（异常保留，人工处理）';
        boundList.appendChild(chip);
      });
    }
    productsInput.name = 'pending_product_codes';
    productsLabel.textContent = '新增 / 待绑产品条码';
    productsHint.textContent = '每行一个；异常条码保留供人工处理，不重复提交。新增条码保存后显示黄色，点击手动封箱提交 MES。';
  }
  editor.showModal();
  if (bindingForm.elements.rack_code.readOnly) productsInput.focus();
  else bindingForm.elements.rack_code.focus();
}

document.getElementById('binding-add').addEventListener('click', () => openEditor(null));
document.querySelectorAll('[data-edit]').forEach(button => button.addEventListener('click', () => openEditor(button)));
document.querySelectorAll('[data-delete]').forEach(button => button.addEventListener('click', () => {
  deleteForm.elements.id.value = button.dataset.delete;
  deleteForm.querySelector('.mes-form-error').textContent = '';
  document.getElementById('binding-delete-rack').textContent = button.dataset.rack || button.dataset.rackLabel || '未扫料框码';
  deletion.showModal(); deletion.querySelector('[data-close]').focus();
}));
document.querySelectorAll('[data-close]').forEach(button => button.addEventListener('click', () => button.closest('dialog').close()));

[bindingForm, deleteForm].forEach(form => form.addEventListener('submit', async event => {
  event.preventDefault();
  const button = form.querySelector('[type=submit]');
  const error = form.querySelector('.mes-form-error');
  error.textContent = ''; button.disabled = true;
  try {
    const response = await fetch(form.action, {method:'POST',headers:{Accept:'application/json'},body:new FormData(form)});
    if (response.status === 404) throw new Error('该记录已不存在，请刷新列表后重试。');
    const result = await response.json();
    if (!response.ok || !result.success) throw new Error(result.error || '保存失败，请重试。');
    window.location.reload();
  } catch (err) { error.textContent = err.message; button.disabled = false; }
}));

if (sealDialog && sealForm) {
  const rackEl = document.getElementById('seal-rack-code');
  const statusEl = document.getElementById('seal-current-status');
  const qtyEl = document.getElementById('seal-qty-overview');
  const pendingEl = document.getElementById('seal-pending-codes');
  const forceBox = document.getElementById('seal-force-partial-box');
  const forceCheck = document.getElementById('seal-force-partial-check');
  const partialReason = document.getElementById('seal-partial-reason');
  const resultBox = document.getElementById('seal-result-box');
  const submitBtn = document.getElementById('seal-submit-btn');
  const closeBtn = document.getElementById('seal-close-btn');
  let activeSealUrl = '';
  let sealTouchedServer = false;
  let reloadTimer = null;

  const closeSealDialog = () => {
    if (reloadTimer) { clearTimeout(reloadTimer); reloadTimer = null; }
    sealDialog.close();
    if (sealTouchedServer) window.location.reload();
  };
  closeBtn.addEventListener('click', closeSealDialog);
  sealDialog.addEventListener('cancel', event => {
    if (submitBtn.disabled && !sealTouchedServer) { event.preventDefault(); return; }
    if (sealTouchedServer) { event.preventDefault(); closeSealDialog(); }
  });

  document.querySelectorAll('[data-seal]').forEach(button => button.addEventListener('click', () => {
    if (activeCellEditor) { activeCellEditor.focus(); return; }
    const row = button.closest('tr');
    const codes = readRowCodes(row);
    const expected = Number(button.dataset.expected || 0);
    const boundCount = Number(button.dataset.boundCount || codes.bound.length);
    activeSealUrl = button.dataset.url;
    sealTouchedServer = false;
    rackEl.textContent = button.dataset.rack || button.dataset.rackLabel || '未扫料框码';
    statusEl.textContent = button.dataset.statusLabel || button.dataset.status;
    const qtyParts = [expected > 0 ? `已绑 ${boundCount} / 期望 ${expected}` : `已绑 ${boundCount} 件（期望容量由 MES 返回）`];
    if (codes.queued.length > 0) qtyParts.push(`本次待绑 ${codes.queued.length} 件`);
    qtyEl.textContent = qtyParts.join(' · ');
    pendingEl.textContent = codes.queued.length > 0 ? codes.queued.join('、') : '无新增待绑条码（将直接校验数量并尝试封箱）';
    forceBox.hidden = true;
    forceCheck.checked = false;
    partialReason.value = '';
    resultBox.hidden = true;
    resultBox.textContent = '';
    resultBox.dataset.state = '';
    submitBtn.disabled = false;
    submitBtn.textContent = '确认执行手动封箱';
    sealDialog.showModal();
    submitBtn.focus();
  }));

  sealForm.addEventListener('submit', async event => {
    event.preventDefault();
    if (!activeSealUrl) return;
    const forcePartial = !forceBox.hidden && forceCheck.checked;
    const reason = partialReason.value.trim();
    if (forcePartial && reason.length < 2) {
      resultBox.hidden = false;
      resultBox.dataset.state = 'error';
      resultBox.textContent = '尾数强制封箱请填写原因（至少 2 个字）。';
      partialReason.focus();
      return;
    }
    submitBtn.disabled = true;
    submitBtn.textContent = '执行中…';
    resultBox.hidden = false;
    resultBox.dataset.state = 'loading';
    resultBox.textContent = '正在执行：预检料架 → 依次绑定新增条码 → 数量校验 → 自动封箱…';
    try {
      const response = await fetch(activeSealUrl, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'Accept': 'application/json',
          'X-CSRFToken': sealForm.elements.csrfmiddlewaretoken.value,
        },
        body: JSON.stringify({force_partial: forcePartial, partial_reason: reason}),
      });
      const data = await response.json();
      sealTouchedServer = true;
      if (data.seal_status_label) statusEl.textContent = data.seal_status_label;
      if (typeof data.bound_count === 'number') {
        qtyEl.textContent = data.expected_quantity > 0
          ? `已绑 ${data.bound_count} / 期望 ${data.expected_quantity}`
          : `已绑 ${data.bound_count} 件`;
      }
      if (response.ok && data.success && data.seal_status === 'OK') {
        resultBox.dataset.state = 'success';
        resultBox.textContent = data.message || `手动封箱成功（OK）· 区位号：${data.bin_code || '—'}`;
        forceBox.hidden = true;
        submitBtn.textContent = '封箱成功（OK）';
        reloadTimer = setTimeout(() => window.location.reload(), 900);
        return;
      }
      resultBox.dataset.state = 'error';
      const parts = [`封箱状态：${data.seal_status_label || 'NG'}`];
      if (Array.isArray(data.newly_bound) && data.newly_bound.length > 0) {
        parts.push(`本次已成功绑定 ${data.newly_bound.length} 件（${data.newly_bound.join('、')}）`);
      }
      parts.push(data.error || '封箱校验或调用失败');
      resultBox.textContent = parts.join(' · ');
      if (data.can_force_partial) forceBox.hidden = false;
      submitBtn.disabled = false;
      submitBtn.textContent = '重新尝试手动封箱';
    } catch (error) {
      resultBox.dataset.state = 'error';
      resultBox.textContent = '请求异常：' + error.message;
      submitBtn.disabled = false;
      submitBtn.textContent = '重新尝试手动封箱';
    }
  });
}

// Refresh MES values without replacing editable rows or interrupting an open dialog.
async function refreshMesParameters() {
  try {
    if (document.hidden) return;
    const rows = Array.from(document.querySelectorAll('.mes-binding-table tr[data-row-id]'));
    if (!rows.length) return;
    const url = new URL(window.location.href);
    url.searchParams.set('mes_parameters', '1');
    url.searchParams.set('ids', rows.map(row => row.dataset.rowId).join(','));
    const response = await fetch(url, {headers: {Accept: 'application/json'}, cache: 'no-store'});
    if (!response.ok) return;
    const data = await response.json();
    for (const item of data.rows) {
      const row = rows.find(row => row.dataset.rowId === String(item.id));
      if (!row) continue;
      row.querySelectorAll('[data-mes-field]').forEach(cell => {
        const value = item[cell.dataset.mesField];
        cell.textContent = value === null || value === undefined || value === '' ? '—' : String(value);
      });
    }
  } catch (error) {
    // Preserve the last displayed MES values during temporary network failures.
  } finally { window.setTimeout(refreshMesParameters, 2000); }
}
window.setTimeout(refreshMesParameters, 2000);
