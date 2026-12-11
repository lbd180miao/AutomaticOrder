(() => {
  const panel = document.getElementById('inspection-process');
  if (!panel) return;
  let previous = '';
  document.addEventListener('inspection-process', event => {
      const data = event.detail;
      const signature = JSON.stringify([data.racks, data.unassigned_products]);
      if (signature === previous) return;
      const unassigned = panel.querySelector('[data-process-unassigned]');
      const pending = data.unassigned_products || [];
      unassigned.hidden = !pending.length;
      unassigned.replaceChildren(...pending.map(product => {
        const row = document.createElement('div');
        row.className = 'process-unbound';
        const code = document.createElement('span');
        code.textContent = product.code;
        const state = document.createElement('small');
        state.textContent = `未绑定成功：${product.reason || '尚未确定所属料框'}`;
        row.append(code, state);
        return row;
      }));
      for (const rack of data.racks || []) {
        const card = panel.querySelector(`[data-process-slot="${rack.slot}"]`);
        if (!card) continue;
        const rackType = card.querySelector('[data-process-rack-type]');
        rackType.textContent = rack.rack_type_label || '—';
        rackType.title = rack.mes_pkg_type_code || '';
        card.querySelector('[data-process-quantity]').textContent = `${rack.mes_hu_qty ?? '—'} / ${rack.mes_hu_max_qty ?? '—'}`;
        card.querySelector('[data-process-state]').textContent = rack.seal_status === 'OK' ? '封箱成功' : rack.seal_status === 'NG' ? '封箱失败' : rack.working == null ? '状态未知' : rack.working ? '工作中' : '等待';
        const products = rack.products || [];
        const list = card.querySelector('[data-process-products]');
        const scroll = card.dataset.round === rack.round ? list.scrollTop : 0;
        list.replaceChildren(...(products.length ? products : [{code: '暂无产品条码', empty: true}]).map(product => {
          const li = document.createElement('li');
          const code = document.createElement('span');
          code.textContent = product.code;
          li.append(code);
          if (!product.empty) {
            const state = document.createElement('small');
            li.classList.toggle('process-unbound', !product.bound);
            state.textContent = product.bound ? '已绑定' : '未绑定成功';
            if (!product.bound) {
              const reason = (rack.product_errors || {})[product.code] ||
                (rack.error && rack.error.includes(product.code) ? rack.error : '') ||
                (rack.rack_code ? '尚未收到 MES 绑定成功确认' : '等待 PLC 料框码，当前工作轮次内到码后自动绑定');
              state.textContent += `：${reason}`;
            }
            li.append(state);
          }
          return li;
        }));
        list.scrollTop = scroll;
        card.dataset.round = rack.round;
        const error = card.querySelector('[data-process-error]');
        // Quantity validation still blocks sealing, but is not a barcode's
        // binding failure. Show binding results on the individual rows above.
        const message = rack.error || '';
        error.textContent = message.includes('绑定数量不足') ? '' : message;
        error.hidden = !error.textContent;
      }
      previous = signature;
  });
})();
