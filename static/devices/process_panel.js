(() => {
  const panel = document.getElementById('inspection-process');
  if (!panel) return;
  let previous = '';
  document.addEventListener('inspection-process', event => {
      const data = event.detail;
      const signature = JSON.stringify(data.racks);
      if (signature === previous) return;
      for (const rack of data.racks || []) {
        const card = panel.querySelector(`[data-process-slot="${rack.slot}"]`);
        if (!card) continue;
        card.querySelector('[data-process-code]').textContent = rack.rack_code || '未扫料框码';
        card.querySelector('[data-process-state]').textContent = rack.seal_status === 'OK' ? '封箱成功' : rack.seal_status === 'NG' ? '封箱失败' : rack.working == null ? '状态未知' : rack.working ? '工作中' : '等待';
        const products = rack.products || [];
        card.querySelector('[data-process-count]').textContent = `产品条码 · ${products.length} 件 / 已绑定 ${products.filter(p => p.bound).length} 件`;
        const list = card.querySelector('[data-process-products]');
        const scroll = card.dataset.round === rack.round ? list.scrollTop : 0;
        list.replaceChildren(...(products.length ? products : [{code: '暂无产品条码', empty: true}]).map(product => {
          const li = document.createElement('li');
          const code = document.createElement('span');
          code.textContent = product.code;
          li.append(code);
          if (!product.empty) {
            const state = document.createElement('small');
            state.textContent = product.bound ? '已绑定' : '待绑定';
            li.append(state);
          }
          return li;
        }));
        list.scrollTop = scroll;
        card.dataset.round = rack.round;
        const error = card.querySelector('[data-process-error]');
        error.textContent = rack.error || '';
        error.hidden = !rack.error;
      }
      previous = signature;
  });
})();
