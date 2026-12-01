(() => {
  const scriptEl = document.getElementById('plc-sim-script');
  const apiUrl = scriptEl?.dataset.apiUrl || '/devices/api/plc-simulation/';
  const csrfToken = () => document.querySelector('[name=csrfmiddlewaretoken]')?.value || '';

  const statusBadge = document.getElementById('plc-sim-status-badge');
  const enableBtn = document.getElementById('plc-sim-enable-btn');
  const resetBtn = document.getElementById('plc-sim-reset-btn');
  const disableBtn = document.getElementById('plc-sim-disable-btn');
  const realAutoBtn = document.getElementById('plc-real-auto-btn');
  const inactiveBanner = document.getElementById('plc-sim-inactive-banner');
  const realBanner = document.getElementById('plc-sim-real-banner');
  const realBannerText = document.getElementById('plc-sim-real-banner-text');
  const realErrorEl = document.getElementById('plc-sim-real-error');
  const lockBanner = document.getElementById('plc-sim-lock-banner');
  const foamBanner = document.getElementById('plc-sim-foam-banner');
  const feedbackEl = document.getElementById('plc-sim-feedback');
  const inputRowsEl = document.getElementById('plc-sim-input-rows');
  const outputGridEl = document.getElementById('plc-sim-output-grid');
  const logListEl = document.getElementById('plc-sim-logs');
  const showReservedCheckbox = document.getElementById('plc-sim-show-reserved');

  const dbNumberInput = document.getElementById('plc-db-number-input');
  const dbModePill = document.getElementById('plc-db-mode-pill');
  const dbDirtyPill = document.getElementById('plc-db-dirty-pill');
  const dbSizeMeta = document.getElementById('plc-db-size-meta');
  const saveAddrBtn = document.getElementById('plc-db-save-addr-btn');
  const resetAddrBtn = document.getElementById('plc-db-reset-addr-btn');

  const dialog = document.getElementById('plc-sim-confirm-dialog');
  const confirmBtn = document.getElementById('plc-sim-confirm-btn');
  const cancelBtn = document.getElementById('plc-sim-cancel-btn');
  const dialogError = document.getElementById('plc-sim-dialog-error');

  const categoryNames = {
    '2d': '2D',
    '3d': '3D',
    mes: 'MES',
    rack: '料框码',
    plc: 'PLC',
    connection: '连接'
  };

  let state = JSON.parse(document.getElementById('plc-sim-initial')?.textContent || '{}');
  let pollTimer = null;
  let busyKeys = new Set();
  let modeBusy = false;
  let addrBusy = false;
  let userTriggeredDisable = false;

  function formatTime(value) {
    if (!value) return '—';
    const d = new Date(value);
    if (Number.isNaN(d.getTime())) return String(value);
    return d.toLocaleTimeString('zh-CN', {hour12: false});
  }

  function showFeedback(message, isError = false) {
    if (!feedbackEl) return;
    feedbackEl.textContent = message || '';
    feedbackEl.classList.toggle('is-error', Boolean(isError));
  }

  function areaPrefix(dataType, dbNum) {
    const db = dbNum || state.db_number || 2;
    if (dataType === 'BOOL' || dataType === 'Bool') return `DB${db}.DBX`;
    if (dataType === 'REAL') return `DB${db}.DBD`;
    if (dataType === 'INT') return `DB${db}.DBW`;
    return `DB${db}.DBB`;
  }

  function updatePrefixPreviews(dbNum) {
    const num = parseInt(dbNum, 10);
    if (!Number.isInteger(num) || num < 1 || num > 65535) return;
    inputRowsEl?.querySelectorAll('tr[data-key]').forEach(row => {
      const prefixEl = row.querySelector('[data-role="input-addr-prefix"]');
      if (prefixEl) prefixEl.textContent = areaPrefix(row.dataset.codec || row.dataset.type, num);
    });
    outputGridEl?.querySelectorAll('[data-output]').forEach(tile => {
      const prefixEl = tile.querySelector('[data-role="output-addr-prefix"]');
      if (prefixEl) prefixEl.textContent = areaPrefix(tile.dataset.type, num);
    });
  }

  function hasDirtyAddresses() {
    if (dbNumberInput && dbNumberInput.value.trim() !== String(state.db_number ?? 2)) return true;
    const dirtyInput = inputRowsEl?.querySelector('[data-role="input-addr"].is-dirty');
    if (dirtyInput) return true;
    const dirtyOutput = outputGridEl?.querySelector('[data-role="output-addr"].is-dirty');
    return Boolean(dirtyOutput);
  }

  function refreshAddressDirtyState() {
    const lockedByReal = Boolean(state.real_plc_auto);
    const dirty = !lockedByReal && hasDirtyAddresses();
    if (dbDirtyPill) dbDirtyPill.hidden = !dirty;
    if (dbNumberInput) dbNumberInput.disabled = lockedByReal || addrBusy || modeBusy;
    if (saveAddrBtn) {
      saveAddrBtn.disabled = lockedByReal || addrBusy || modeBusy;
      saveAddrBtn.classList.toggle('is-highlighted', dirty);
    }
    if (resetAddrBtn) resetAddrBtn.disabled = lockedByReal || addrBusy || modeBusy;
  }

  function clearAddressDirtyFlags() {
    if (dbNumberInput) dbNumberInput.dataset.dirty = 'false';
    document.querySelectorAll('[data-role="input-addr"], [data-role="output-addr"]').forEach(el => {
      el.dataset.dirty = 'false';
      el.classList.remove('is-dirty');
    });
  }

  function openConfirmDialog() {
    if (!dialog) return;
    dialogError.textContent = '';
    confirmBtn.disabled = false;
    cancelBtn.disabled = false;
    confirmBtn.textContent = '确认进入手动模拟';
    if (typeof dialog.showModal === 'function') {
      if (!dialog.open) dialog.showModal();
    } else {
      dialog.setAttribute('open', 'open');
    }
  }

  function closeConfirmDialog() {
    if (!dialog) return;
    if (typeof dialog.close === 'function') {
      if (dialog.open) dialog.close();
    } else {
      dialog.removeAttribute('open');
    }
  }

  function applyReservedVisibility() {
    const show = !showReservedCheckbox || showReservedCheckbox.checked;
    inputRowsEl?.querySelectorAll('tr[data-active-workflow="false"]').forEach(row => {
      row.hidden = !show;
    });
  }

  function renderSnapshot(snapshot, options = {}) {
    if (!snapshot || typeof snapshot !== 'object') return;
    const prevEnabled = Boolean(state.enabled);
    state = snapshot;
    const enabled = Boolean(snapshot.enabled);
    const realPlcAuto = Boolean(snapshot.real_plc_auto);
    const manualWriteAllowed = enabled && !realPlcAuto;
    const liveDb = snapshot.db_number ?? 2;
    const inputRange = snapshot.input_range || `DB${liveDb}`;
    const outerRange = snapshot.outer_db_range || 'DB2.DBB0～69';

    if (options.fromPoll && prevEnabled && !enabled && !userTriggeredDisable) {
      showFeedback(`检测到程序已重启或调试模式已退出，当前已自动恢复为外边正式 PLC 自动模式（${outerRange}）；如需继续调试请重新开启。`, true);
    }

    if (statusBadge) {
      statusBadge.dataset.active = String(enabled);
      statusBadge.dataset.mode = snapshot.mode || (realPlcAuto ? 'real_plc_auto' : (enabled ? 'manual_simulation' : 'auto'));
      if (realPlcAuto) {
        const connected = Boolean(snapshot.real_plc_status?.connected);
        statusBadge.textContent = connected
          ? `真实 PLC 自动读取运行中 · ${inputRange}`
          : `真实 PLC 自动读取（连接中/异常）· ${inputRange}`;
      } else if (enabled) {
        statusBadge.textContent = snapshot.listener_running ? '手动模拟模式运行中' : '手动模拟模式（监听未启动）';
      } else {
        statusBadge.textContent = '当前为自动模式（未启用）';
      }
    }

    if (enableBtn) enableBtn.hidden = enabled;
    if (resetBtn) {
      resetBtn.hidden = !manualWriteAllowed;
      resetBtn.disabled = !manualWriteAllowed || modeBusy;
    }
    if (disableBtn) {
      disableBtn.hidden = !enabled;
      disableBtn.disabled = !enabled || modeBusy;
    }
    if (realAutoBtn) {
      realAutoBtn.dataset.active = String(realPlcAuto);
      realAutoBtn.textContent = realPlcAuto ? '停止自动读取真实 PLC' : '自动读取真实 PLC';
      realAutoBtn.disabled = modeBusy || addrBusy;
    }
    if (inactiveBanner) inactiveBanner.hidden = enabled;
    if (realBanner) {
      realBanner.hidden = !realPlcAuto;
      if (realPlcAuto && realBannerText) {
        const plcIp = snapshot.real_plc_device?.address ? `（${snapshot.real_plc_device.address}）` : '';
        realBannerText.textContent =
          `正在自动读取真实 PLC${plcIp} 的本页 DB 输入点位 ${inputRange}（与外边自动模式 ${outerRange} 隔离），` +
          `业务流程与外边自动模式一致。取消步骤：先再次点击「停止自动读取真实 PLC」，再点击「停止手动模拟，恢复自动模式」。（注：本页调试模式仅本次运行有效，重启程序后将自动恢复外边正式自动模式。）`;
      }
      if (realErrorEl) {
        const err = snapshot.real_plc_status?.error || '';
        const warningsObj = snapshot.real_plc_status?.warnings || {};
        const warnList = Object.values(warningsObj).filter(Boolean);
        if (err) {
          realErrorEl.hidden = false;
          realErrorEl.textContent = `当前真实 PLC 读取状态：${err}`;
        } else if (warnList.length) {
          realErrorEl.hidden = false;
          realErrorEl.textContent = `单点条码格式异常（已忽略，PLC 连接保持在线，其他点位继续监听）：${warnList.join('；')}`;
        } else {
          realErrorEl.hidden = true;
          realErrorEl.textContent = '';
        }
      }
    }
    if (lockBanner) {
      const locked = Boolean(snapshot.debug_lock?.active);
      lockBanner.hidden = !locked;
      lockBanner.textContent = snapshot.debug_lock?.reason || '';
    }
    if (foamBanner) {
      foamBanner.hidden = !enabled || Boolean(snapshot.foam_runtime_running);
    }

    if (dbModePill) {
      dbModePill.dataset.custom = String(Boolean(snapshot.is_custom_mapping));
      dbModePill.textContent = snapshot.is_custom_mapping
        ? `已自定义 · ${inputRange}`
        : `默认调试区 · ${inputRange}`;
    }
    if (dbSizeMeta && snapshot.db_size) {
      dbSizeMeta.textContent = `本页输入区 ${inputRange}（禁止与外边自动区 ${outerRange} 相同或重叠）· 缓冲区 ${snapshot.db_size} 字节`;
    }
    if (dbNumberInput) {
      const editingDb = !realPlcAuto && (dbNumberInput === document.activeElement || dbNumberInput.dataset.dirty === 'true');
      if (!editingDb) {
        dbNumberInput.value = String(liveDb);
      }
    }

    const previewDb = !realPlcAuto && dbNumberInput && dbNumberInput.dataset.dirty === 'true'
      ? (parseInt(dbNumberInput.value, 10) || liveDb)
      : liveDb;

    (snapshot.inputs || []).forEach(item => {
      const row = inputRowsEl?.querySelector(`tr[data-key="${item.key}"]`);
      if (!row) return;

      const prefixEl = row.querySelector('[data-role="input-addr-prefix"]');
      const addrInput = row.querySelector('[data-role="input-addr"]');
      const fullAddrEl = row.querySelector('[data-role="input-full-addr"]');
      const customTag = row.querySelector('[data-role="input-custom-tag"]');
      if (prefixEl) prefixEl.textContent = areaPrefix(item.codec_type || item.data_type, previewDb);
      if (fullAddrEl) fullAddrEl.textContent = item.db2_address || '';
      if (customTag) customTag.hidden = !item.is_custom;
      if (addrInput) {
        addrInput.disabled = realPlcAuto || addrBusy || modeBusy;
        addrInput.dataset.saved = item.offset_text || '';
        const editingAddr = !realPlcAuto && (addrInput === document.activeElement || addrInput.dataset.dirty === 'true');
        if (!editingAddr) {
          addrInput.value = item.offset_text || '';
          addrInput.classList.remove('is-dirty');
        }
      }

      if (item.data_type === 'Bool') {
        const val = Boolean(item.value);
        row.classList.toggle('is-bool-true', val);
        const pill = row.querySelector('[data-role="bool-value"]');
        if (pill) {
          pill.dataset.value = String(val);
          pill.textContent = val ? 'true' : 'false';
        }
        const btn = row.querySelector('button[data-action="toggle"]');
        if (btn) {
          btn.dataset.current = String(val);
          btn.textContent = val ? '切换为 false' : '切换为 true';
          btn.disabled = !manualWriteAllowed || busyKeys.has(item.key) || modeBusy;
        }
        const pulseBtn = row.querySelector('button[data-action="pulse"]');
        if (pulseBtn) {
          pulseBtn.disabled = !manualWriteAllowed || busyKeys.has(item.key) || modeBusy;
        }
      } else {
        const input = row.querySelector('[data-role="string-input"]');
        const meta = row.querySelector('[data-role="string-meta"]');
        const saveBtn = row.querySelector('button[data-action="save-string"]');
        const clearBtn = row.querySelector('button[data-action="clear-string"]');
        const currentValue = item.value == null ? '' : String(item.value);
        if (input) {
          input.disabled = !manualWriteAllowed || modeBusy;
          const isEditing = manualWriteAllowed && (input === document.activeElement || input.dataset.dirty === 'true');
          if (!isEditing) {
            input.value = currentValue;
          }
          if (meta) {
            const dirty = manualWriteAllowed && input.dataset.dirty === 'true' && input.value !== currentValue;
            meta.classList.toggle('is-dirty', dirty);
            meta.textContent = realPlcAuto
              ? `真实 PLC 当前值：${currentValue || '空'}`
              : (dirty ? `未写入（模拟值：${currentValue || '空'}）` : `当前值：${currentValue || '空'}`);
          }
        }
        const lockedBtn = !manualWriteAllowed || busyKeys.has(item.key) || modeBusy;
        if (saveBtn) saveBtn.disabled = lockedBtn;
        if (clearBtn) clearBtn.disabled = lockedBtn;
      }
    });

    (snapshot.outputs || []).forEach(out => {
      const tile = outputGridEl?.querySelector(`[data-output="${out.name}"]`);
      if (!tile) return;
      const prefixEl = tile.querySelector('[data-role="output-addr-prefix"]');
      const addrInput = tile.querySelector('[data-role="output-addr"]');
      const customTag = tile.querySelector('[data-role="output-custom-tag"]');
      if (prefixEl) prefixEl.textContent = areaPrefix(out.data_type, previewDb);
      if (customTag) customTag.hidden = !out.is_custom;
      if (addrInput) {
        addrInput.disabled = realPlcAuto || addrBusy || modeBusy;
        addrInput.dataset.saved = out.offset_text || '';
        const editingAddr = !realPlcAuto && (addrInput === document.activeElement || addrInput.dataset.dirty === 'true');
        if (!editingAddr) {
          addrInput.value = out.offset_text || '';
          addrInput.classList.remove('is-dirty');
        }
      }
      const valEl = tile.querySelector('[data-role="output-val"]');
      if (!valEl) return;
      valEl.textContent = out.display_value;
      if (out.data_type === 'BOOL') {
        valEl.dataset.bool = String(Boolean(out.value));
      }
    });

    refreshAddressDirtyState();
    applyReservedVisibility();

    if (Array.isArray(snapshot.logs)) {
      renderLogs(snapshot.logs);
    }
  }

  function renderLogs(logs) {
    if (!logListEl) return;
    logListEl.replaceChildren();
    if (!logs.length) {
      const empty = document.createElement('li');
      empty.innerHTML = '<span class="plc-sim-log-time">—</span><span class="plc-sim-log-cat">记录</span><span class="plc-sim-log-msg">暂无联调触发记录</span>';
      logListEl.appendChild(empty);
      return;
    }
    logs.forEach(entry => {
      const li = document.createElement('li');
      if (entry.level) li.className = `level-${entry.level}`;
      const timeEl = document.createElement('span');
      timeEl.className = 'plc-sim-log-time';
      timeEl.textContent = formatTime(entry.created_at);
      const catEl = document.createElement('span');
      catEl.className = 'plc-sim-log-cat';
      catEl.textContent = categoryNames[entry.category] || entry.category || '日志';
      const msgEl = document.createElement('span');
      msgEl.className = 'plc-sim-log-msg';
      msgEl.textContent = entry.message || '';
      li.append(timeEl, catEl, msgEl);
      logListEl.appendChild(li);
    });
  }

  async function postAction(payload) {
    const response = await fetch(apiUrl, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': csrfToken()
      },
      body: JSON.stringify(payload)
    });
    const data = await response.json();
    if (!response.ok || !data.success) {
      throw new Error(data.error || `请求失败（HTTP ${response.status}）`);
    }
    return data;
  }

  async function submitString(key, value, inputEl) {
    if (busyKeys.has(key)) return;
    busyKeys.add(key);
    renderSnapshot(state);
    try {
      const data = await postAction({action: 'set', key, value});
      if (inputEl) {
        inputEl.dataset.dirty = 'false';
        inputEl.value = data.changed?.value ?? value;
      }
      renderSnapshot(data);
      showFeedback(data.message || '已写入', false);
    } catch (error) {
      showFeedback(error.message, true);
    } finally {
      busyKeys.delete(key);
      renderSnapshot(state);
    }
  }

  async function submitToggle(key) {
    if (busyKeys.has(key)) return;
    busyKeys.add(key);
    renderSnapshot(state);
    try {
      const data = await postAction({action: 'toggle', key});
      renderSnapshot(data);
      showFeedback(data.message || '已翻转布尔值', false);
    } catch (error) {
      showFeedback(error.message, true);
    } finally {
      busyKeys.delete(key);
      renderSnapshot(state);
    }
  }

  async function submitPulse(key) {
    if (busyKeys.has(key)) return;
    busyKeys.add(key);
    renderSnapshot(state);
    try {
      const data = await postAction({action: 'pulse', key, duration_ms: 350});
      renderSnapshot(data);
      showFeedback(data.message || '已发送上升沿脉冲', false);
    } catch (error) {
      showFeedback(error.message, true);
    } finally {
      busyKeys.delete(key);
      renderSnapshot(state);
    }
  }

  async function saveDbAddresses() {
    if (addrBusy || state.real_plc_auto) return;
    const dbNum = (dbNumberInput?.value || '').trim();
    const inputs = {};
    inputRowsEl?.querySelectorAll('[data-role="input-addr"]').forEach(el => {
      if (el.dataset.key) inputs[el.dataset.key] = el.value.trim();
    });
    const outputs = {};
    outputGridEl?.querySelectorAll('[data-role="output-addr"]').forEach(el => {
      if (el.dataset.name) outputs[el.dataset.name] = el.value.trim();
    });

    addrBusy = true;
    refreshAddressDirtyState();
    try {
      const data = await postAction({
        action: 'update_addresses',
        db_number: dbNum,
        inputs,
        outputs
      });
      clearAddressDirtyFlags();
      renderSnapshot(data);
      showFeedback(data.message || '本页 DB 地址配置已保存', false);
    } catch (error) {
      showFeedback(error.message, true);
    } finally {
      addrBusy = false;
      refreshAddressDirtyState();
    }
  }

  async function resetDbAddresses() {
    if (addrBusy || state.real_plc_auto) return;
    addrBusy = true;
    refreshAddressDirtyState();
    try {
      const data = await postAction({action: 'reset_addresses'});
      clearAddressDirtyFlags();
      renderSnapshot(data);
      showFeedback(data.message || '已恢复本页默认 DB2 地址', false);
    } catch (error) {
      showFeedback(error.message, true);
    } finally {
      addrBusy = false;
      refreshAddressDirtyState();
    }
  }

  async function toggleRealPlcAuto() {
    if (modeBusy || addrBusy) return;
    const turningOn = !Boolean(state.real_plc_auto);
    if (turningOn && hasDirtyAddresses()) {
      showFeedback('您有未保存的 DB 地址修改，请先点击「保存 DB 地址」后再开启「自动读取真实 PLC」。', true);
      return;
    }
    modeBusy = true;
    renderSnapshot(state);
    try {
      const data = await postAction({action: turningOn ? 'enable_real_plc' : 'disable_real_plc'});
      inputRowsEl?.querySelectorAll('[data-role="string-input"]').forEach(el => {
        el.dataset.dirty = 'false';
      });
      closeConfirmDialog();
      renderSnapshot(data);
      showFeedback(data.message || (turningOn ? '已开启自动读取真实 PLC' : '已停止自动读取真实 PLC'), false);
    } catch (error) {
      showFeedback(error.message, true);
    } finally {
      modeBusy = false;
      renderSnapshot(state);
    }
  }

  dbNumberInput?.addEventListener('input', () => {
    dbNumberInput.dataset.dirty = dbNumberInput.value.trim() !== String(state.db_number ?? 2) ? 'true' : 'false';
    updatePrefixPreviews(dbNumberInput.value);
    refreshAddressDirtyState();
  });

  dbNumberInput?.addEventListener('keydown', event => {
    if (event.key === 'Enter') {
      event.preventDefault();
      saveDbAddresses();
    }
  });

  function bindAddressInputEvents(container, role) {
    container?.addEventListener('input', event => {
      const el = event.target.closest(`[data-role="${role}"]`);
      if (!el) return;
      const dirty = el.value.trim() !== (el.dataset.saved || '');
      el.dataset.dirty = dirty ? 'true' : 'false';
      el.classList.toggle('is-dirty', dirty);
      refreshAddressDirtyState();
    });
    container?.addEventListener('keydown', event => {
      if (event.key !== 'Enter') return;
      const el = event.target.closest(`[data-role="${role}"]`);
      if (!el) return;
      event.preventDefault();
      saveDbAddresses();
    });
  }

  bindAddressInputEvents(inputRowsEl, 'input-addr');
  bindAddressInputEvents(outputGridEl, 'output-addr');

  saveAddrBtn?.addEventListener('click', saveDbAddresses);
  resetAddrBtn?.addEventListener('click', resetDbAddresses);
  realAutoBtn?.addEventListener('click', toggleRealPlcAuto);
  showReservedCheckbox?.addEventListener('change', applyReservedVisibility);

  inputRowsEl?.addEventListener('input', event => {
    const input = event.target.closest('[data-role="string-input"]');
    if (!input) return;
    input.dataset.dirty = 'true';
    const row = input.closest('tr[data-key]');
    const meta = row?.querySelector('[data-role="string-meta"]');
    const currentItem = (state.inputs || []).find(item => item.key === row?.dataset.key);
    const currentValue = currentItem?.value || '';
    if (meta) {
      const dirty = input.value !== currentValue;
      meta.classList.toggle('is-dirty', dirty);
      meta.textContent = dirty
        ? `未写入（模拟值：${currentValue || '空'}）`
        : `当前值：${currentValue || '空'}`;
    }
  });

  inputRowsEl?.addEventListener('keydown', event => {
    if (event.key !== 'Enter') return;
    const input = event.target.closest('[data-role="string-input"]');
    if (!input || input.disabled) return;
    event.preventDefault();
    const row = input.closest('tr[data-key]');
    if (row?.dataset.key) {
      submitString(row.dataset.key, input.value, input);
    }
  });

  inputRowsEl?.addEventListener('click', event => {
    const button = event.target.closest('button[data-action]');
    if (!button || button.disabled) return;
    const action = button.dataset.action;
    const key = button.dataset.key;
    if (!key) return;
    if (action === 'toggle') {
      submitToggle(key);
      return;
    }
    if (action === 'pulse') {
      submitPulse(key);
      return;
    }
    const row = button.closest('tr[data-key]');
    const input = row?.querySelector('[data-role="string-input"]');
    if (action === 'save-string') {
      submitString(key, input ? input.value : '', input);
    } else if (action === 'clear-string') {
      submitString(key, '', input);
    }
  });

  enableBtn?.addEventListener('click', openConfirmDialog);
  cancelBtn?.addEventListener('click', closeConfirmDialog);
  dialog?.addEventListener('click', event => {
    if (event.target === dialog) closeConfirmDialog();
  });

  confirmBtn?.addEventListener('click', async () => {
    dialogError.textContent = '';
    confirmBtn.disabled = true;
    cancelBtn.disabled = true;
    confirmBtn.textContent = '正在切换…';
    modeBusy = true;
    try {
      const data = await postAction({action: 'enable'});
      inputRowsEl?.querySelectorAll('[data-role="string-input"]').forEach(el => {
        el.dataset.dirty = 'false';
      });
      closeConfirmDialog();
      renderSnapshot(data);
      showFeedback(data.message || '已进入 PLC 手动模拟模式', false);
    } catch (error) {
      dialogError.textContent = error.message || '切换失败，请重试';
      confirmBtn.disabled = false;
      cancelBtn.disabled = false;
      confirmBtn.textContent = '确认进入手动模拟';
    } finally {
      modeBusy = false;
      renderSnapshot(state);
    }
  });

  resetBtn?.addEventListener('click', async () => {
    if (modeBusy) return;
    modeBusy = true;
    renderSnapshot(state);
    try {
      const data = await postAction({action: 'reset'});
      inputRowsEl?.querySelectorAll('[data-role="string-input"]').forEach(el => {
        el.dataset.dirty = 'false';
      });
      renderSnapshot(data);
      showFeedback(data.message || '已复位全部模拟点位', false);
    } catch (error) {
      showFeedback(error.message, true);
    } finally {
      modeBusy = false;
      renderSnapshot(state);
    }
  });

  disableBtn?.addEventListener('click', async () => {
    if (modeBusy) return;
    modeBusy = true;
    userTriggeredDisable = true;
    renderSnapshot(state);
    try {
      const data = await postAction({action: 'disable'});
      inputRowsEl?.querySelectorAll('[data-role="string-input"]').forEach(el => {
        el.dataset.dirty = 'false';
      });
      renderSnapshot(data);
      showFeedback(data.message || '已退出手动模拟，恢复 PLC 自动模式', false);
    } catch (error) {
      showFeedback(error.message, true);
    } finally {
      modeBusy = false;
      userTriggeredDisable = false;
      renderSnapshot(state);
    }
  });

  async function poll() {
    clearTimeout(pollTimer);
    try {
      const response = await fetch(apiUrl, {cache: 'no-store', signal: AbortSignal.timeout(3000)});
      if (response.ok) {
        const data = await response.json();
        if (data.success) renderSnapshot(data, {fromPoll: true});
      }
    } catch (_error) {
      // Keep current table intact during brief network hiccups.
    } finally {
      pollTimer = setTimeout(poll, 1000);
    }
  }

  renderSnapshot(state);
  if (!state.enabled) {
    openConfirmDialog();
  }
  poll();
})();
