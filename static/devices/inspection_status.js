(() => {
  const panel = document.getElementById('inspection-status');
  if (!panel) return;
  const labels = {online: '在线', offline: '离线', degraded: '离线', checking: '检测中', unknown: '状态未知', disabled: '已禁用', unconfigured: '未配置', simulated: '模拟模式'};
  function render(data) {
    const plcDevice = (data.devices || []).find(item => item.kind === 'plc');
    const heartbeat = data.heartbeat || {};
    const heartbeatCell = panel.querySelector('[data-heartbeat]');
    if (heartbeatCell) {
      const address = panel.querySelector('[data-heartbeat-address]');
      const shortAddr = heartbeat.short_address || '';
      const fullAddr = heartbeat.address || 'DB2.DBX70.0';
      if (address && shortAddr) address.textContent = `（${shortAddr}）`;
      const row = panel.querySelector('[data-heartbeat-row]') || heartbeatCell.closest('div');
      const status = heartbeat.status || (heartbeat.fresh ? 'active' : (plcDevice?.state === 'offline' ? 'offline' : 'stale'));
      let text = '未更新';
      let stateAttr = 'stale';
      let tip = `上位机发送给 PLC 的心跳信号（${fullAddr} · Bool），每 ${heartbeat.interval || 0.5} 秒翻转写入`;
      if (status === 'active') {
        text = heartbeat.value ? 'TRUE · 高电平' : 'FALSE · 低电平';
        stateAttr = heartbeat.value ? 'high' : 'low';
        const stamp = heartbeat.written_at_iso ? `；最近写入 ${heartbeat.written_at_iso}` : '';
        const count = heartbeat.toggle_count ? `（已翻转 ${heartbeat.toggle_count} 次）` : '';
        tip += `${stamp}${count}`;
      } else if (status === 'paused') {
        text = '已暂停（手动调试）';
        stateAttr = 'paused';
        tip += '；当前处于手动调试模式，心跳已暂停并清零';
      } else if (status === 'offline') {
        text = '未发送（PLC 离线）';
        stateAttr = 'offline';
        const err = heartbeat.error || plcDevice?.detail || '';
        if (err) tip += `；PLC 未连接：${err}`;
      } else if (status === 'stopped') {
        text = '监听未启动';
        stateAttr = 'stopped';
        tip += '；后台 PLC 监听服务未运行';
      } else {
        text = heartbeat.age != null ? `未更新（${heartbeat.age}s）` : '未更新';
        stateAttr = 'stale';
        tip += '；PLC 在线但超过阈值未写入心跳，请检查监听线程';
      }
      heartbeatCell.textContent = text;
      heartbeatCell.dataset.heartbeatState = stateAttr;
      heartbeatCell.classList.toggle('is-working', stateAttr === 'high');
      if (row) row.title = tip;
      const resumeRow = panel.querySelector('[data-heartbeat-resume-row]');
      if (resumeRow) resumeRow.hidden = status !== 'paused';
    }
    panel.querySelectorAll('[data-device]').forEach(row => {
      const device = (data.devices || []).find(item => item.kind === row.dataset.device);
      const badge = row.querySelector('.connection-state');
      const state = ['checking', 'unknown'].includes(device?.state) ? 'offline' : (device?.state || 'offline');
      badge.dataset.state = state;
      badge.textContent = labels[state] || labels.unknown;
      row.title = device?.detail || '';
    });
    const inputs = data.inputs || {};
    panel.querySelectorAll('[data-point]').forEach(cell => {
      const isBarcode = ['product_barcode', 'rack_barcode', 'rack_barcode_2'].includes(cell.dataset.point);
      if (isBarcode && !data.inputs) return;
      const value = isBarcode && data.process
        ? data.process.barcodes?.[cell.dataset.point]
        : inputs.fresh ? inputs.values?.[cell.dataset.point] : null;
      cell.title = isBarcode && !inputs.fresh ? '最近一次条码记录；PLC 数据未实时更新' : '';
      const isWorking = cell.dataset.point.startsWith('rack_working');
      const isTrigger = ['scan_complete', 'position_trigger', 'position_trigger_2', 'boxing_trigger', 'boxing_trigger_2'].includes(cell.dataset.point);
      const active = value === true || value === 1 || value === '1' || value === 'True' || value === 'true';
      const inactive = value === false || value === 0 || value === '0' || value === 'False' || value === 'false';
      cell.textContent = value == null || value === '' ? '—'
        : isTrigger ? (active ? 'TRUE · 高电平' : inactive ? 'FALSE · 等待上升沿' : '未知')
        : isWorking ? (active ? '是' : inactive ? '否' : '未知') : String(value);
      cell.classList.toggle('is-working', (isWorking || isTrigger) && active);
    });
    if (data.process) document.dispatchEvent(new CustomEvent('inspection-process', {detail: data.process}));
  }
  async function poll() {
    try {
      {
        const response = await fetch(panel.dataset.url, {cache: 'no-store', signal: AbortSignal.timeout(3000)});
        if (!response.ok) throw new Error('HTTP ' + response.status);
        render(await response.json());
      }
    } catch (error) {
      render({});
      const freshness = document.querySelector('[data-process-freshness]');
      if (freshness) freshness.hidden = false;
    } finally {
      window.setTimeout(poll, 250);
    }
  }
  const resumeButton = panel.querySelector('[data-heartbeat-resume]');
  if (resumeButton) {
    resumeButton.addEventListener('click', async () => {
      const url = resumeButton.dataset.url;
      if (!url || resumeButton.disabled) return;
      resumeButton.disabled = true;
      resumeButton.textContent = '恢复中…';
      try {
        const csrfToken = document.querySelector('[name=csrfmiddlewaretoken]')?.value || '';
        const response = await fetch(url, {
          method: 'POST',
          credentials: 'same-origin',
          headers: csrfToken ? {'X-CSRFToken': csrfToken} : {},
          body: new URLSearchParams({enabled: 'false'})
        });
        if (!response.ok) throw new Error('HTTP ' + response.status);
        const resumeRow = panel.querySelector('[data-heartbeat-resume-row]');
        if (resumeRow) resumeRow.hidden = true;
      } catch (error) {
        resumeButton.title = error.message;
      } finally {
        resumeButton.disabled = false;
        resumeButton.textContent = '恢复 PLC 心跳';
      }
    });
  }
  poll();
})();
