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

