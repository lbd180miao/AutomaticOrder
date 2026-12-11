(() => {
  const panel = document.getElementById('inspection-status');
  if (!panel) return;
  const monitor = panel.querySelector('.plc-monitor');
  monitor?.querySelectorAll('[data-plc-direction]').forEach(details => {
    let timer;
    let busy = false;
    const list = details.querySelector('[data-plc-monitor-values]');
    const rackCells = details.dataset.plcDirection === 'OUT'
      ? [...panel.querySelectorAll('[data-rack-compensation]')] : [...panel.querySelectorAll('[data-plc-input]')];
    async function refresh() {
      if ((!details.open && !rackCells.length) || busy) return;
      busy = true;
      try {
        const response = await fetch(`${monitor.dataset.url}?direction=${details.dataset.plcDirection}`, {
          cache: 'no-store', signal: AbortSignal.timeout(10000)
        });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const data = await response.json();
        rackCells.forEach(cell => {
          const point = data.points.find(item => item.name === (cell.dataset.rackCompensation || cell.dataset.plcInput));
          const error = point?.error || (!point ? '点位数据不可用' : '');
          cell.textContent = error ? '● 读取不可用' : point.value == null ? '—'
            : typeof point.value === 'boolean' ? (point.value ? 'TRUE · 1' : 'FALSE · 0') : String(point.value);
          cell.title = error;
          cell.classList.toggle('plc-monitor-error', Boolean(error));
          cell.classList.toggle('is-working', point?.value === true && !error);
        });
        list?.replaceChildren(...data.points.filter(point => !point.shown_in_primary &&
          !rackCells.some(cell => (cell.dataset.rackCompensation || cell.dataset.plcInput) === point.name)).map(point => {
          const row = document.createElement('tr');
          const label = document.createElement('td');
          label.textContent = point.description;
          const value = document.createElement('td');
          value.dataset.plcValue = '';
          value.textContent = point.error ? '● 读取不可用' : point.value == null ? '—'
            : point.value === '' ? '空' : typeof point.value === 'boolean'
            ? (point.value ? 'TRUE · 1' : 'FALSE · 0') : String(point.value);
          value.title = point.error || '';
          value.classList.toggle('plc-monitor-error', Boolean(point.error));
          value.classList.toggle('is-working', point.value === true && !point.error);
          row.append(label, value);
          return row;
        }));
      } catch (error) {
        [...(list?.querySelectorAll('[data-plc-value]') || []), ...rackCells].forEach(cell => {
          cell.textContent = '● 读取不可用';
          cell.classList.add('plc-monitor-error');
          cell.classList.remove('is-working');
        });
      } finally {
        busy = false;
        if (details.open || rackCells.length) timer = setTimeout(refresh, 2000);
      }
    }
    details.addEventListener('toggle', () => {
      clearTimeout(timer);
      if (details.open || rackCells.length) refresh();
    });
    if (rackCells.length) refresh();
  });
  const labels = {online: '在线', offline: '离线', degraded: '离线', checking: '检测中', unknown: '状态未知', disabled: '已禁用', unconfigured: '未配置', simulated: '模拟模式'};
  function render(data) {
    const plcDevice = (data.devices || []).find(item => item.kind === 'plc');
    const externalDevice = (data.devices || []).find(item => item.kind === 'external');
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
      } else if (status === 'external_offline') {
        text = '未发送（外部离线）';
        stateAttr = 'external-offline';
        const reason = heartbeat.detail || externalDevice?.detail || '';
        tip += '；检测到外部电脑不在线，已停止发送 PLC 心跳' + (reason ? `：${reason}` : '');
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
      const value = inputs.values?.[cell.dataset.point];
      cell.title = inputs.warnings?.[cell.dataset.point] ||
        (!inputs.fresh ? 'PLC 数据未实时更新，保留最后一次成功读取值' : '');
      if (value == null) return;
      const isWorking = cell.dataset.point.startsWith('rack_working');
      const isTrigger = ['scan_complete', 'position_trigger', 'position_trigger_2', 'boxing_trigger', 'boxing_trigger_2'].includes(cell.dataset.point);
      const active = value === true || value === 1 || value === '1' || value === 'True' || value === 'true';
      const inactive = value === false || value === 0 || value === '0' || value === 'False' || value === 'false';
      const text = value === '' ? '—'
        : isTrigger ? (active ? 'TRUE · 高电平' : inactive ? 'FALSE · 等待上升沿' : '未知')
        : isWorking ? (active ? '是' : inactive ? '否' : '未知') : String(value);
      if (cell.textContent !== text) cell.textContent = text;
      cell.classList.toggle('is-working', (isWorking || isTrigger) && active);
    });
    if (data.process && inputs.fresh && !Object.keys(inputs.warnings || {}).length)
      document.dispatchEvent(new CustomEvent('inspection-process', {detail: data.process}));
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
