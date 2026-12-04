(() => {
  // Keep the log header/filter form mounted permanently; update only the log list
  // and pager so the panel never flickers or resets user filter selections.
  const logCard = document.querySelector('[data-inspection="log"]');
  if (logCard) {
    const form = logCard.querySelector('[data-log-form]');
    const list = logCard.querySelector('[data-log-list]');
    const pager = logCard.querySelector('[data-log-pager]');
    const pauseBtn = logCard.querySelector('[data-log-pause]');
    const newBanner = logCard.querySelector('[data-log-new]');
    const resetLink = logCard.querySelector('[data-log-reset]');
    let logPaused = false;
    let logSeq = 0;
    let logAbort = null;
    let logTimer = null;
    let pendingUpdate = null;
    const initialSearch = new URLSearchParams(location.search);
    let logPage = Math.max(1, parseInt(initialSearch.get('log_page') || '1', 10) || 1);
    let logTrace = initialSearch.get('log_trace') || '';

    function isLiveView() {
      const today = form.dataset.today || '';
      const dateVal = form.elements.log_date?.value || '';
      return !logTrace && logPage === 1 && (!dateVal || !today || dateVal === today);
    }

    function syncControls() {
      const live = isLiveView();
      form.dataset.live = live ? '1' : '0';
      if (!pauseBtn) return;
      if (!live) {
        pauseBtn.disabled = true;
        pauseBtn.setAttribute('aria-pressed', 'true');
        pauseBtn.textContent = '历史记录（已停刷新）';
      } else {
        pauseBtn.disabled = false;
        pauseBtn.setAttribute('aria-pressed', logPaused ? 'true' : 'false');
        pauseBtn.textContent = logPaused ? '恢复实时' : '暂停刷新';
      }
    }

    function buildQueryParams() {
      const params = new URLSearchParams();
      const dateVal = form.elements.log_date?.value || '';
      const categoryVal = form.elements.log_category?.value || '';
      const levelVal = form.elements.log_level?.value || '';
      const queryVal = (form.elements.log_q?.value || '').trim();
      const today = form.dataset.today || '';
      if (dateVal && dateVal !== today) params.set('log_date', dateVal);
      if (categoryVal) params.set('log_category', categoryVal);
      if (levelVal) params.set('log_level', levelVal);
      if (queryVal) params.set('log_q', queryVal);
      if (logPage > 1) params.set('log_page', String(logPage));
      if (logTrace) params.set('log_trace', logTrace);
      return params;
    }

    function syncUrl(params) {
      const qs = params.toString();
      const nextUrl = location.pathname + (qs ? '?' + qs : '');
      if (nextUrl !== location.pathname + location.search) {
        window.history.replaceState(null, '', nextUrl);
      }
    }

    function hasSelectionIn(el) {
      const sel = window.getSelection?.();
      if (!sel || sel.isCollapsed) return false;
      for (let i = 0; i < sel.rangeCount; i++) {
        const range = sel.getRangeAt(i);
        if (el.contains(range.commonAncestorContainer) || range.intersectsNode?.(el)) return true;
      }
      return false;
    }

    function reconcileList(nextList, resetScroll) {
      if (nextList.innerHTML === list.innerHTML) {
        if (resetScroll) list.scrollTop = 0;
        return false;
      }
      const nextItems = Array.from(nextList.children);
      if (!resetScroll && list.children.length > 0 && nextItems.length > 0) {
        const firstExisting = list.firstElementChild.outerHTML;
        const limit = Math.min(nextItems.length, 40);
        let insertCount = -1;
        for (let i = 1; i < limit; i++) {
          if (nextItems[i].outerHTML === firstExisting) {
            insertCount = i;
            break;
          }
        }
        let canPrepend = insertCount > 0 && insertCount < nextItems.length;
        for (let i = insertCount; canPrepend && i < nextItems.length; i++) {
          const existing = list.children[i - insertCount];
          if (!existing || existing.outerHTML !== nextItems[i].outerHTML) canPrepend = false;
        }
        if (canPrepend) {
          list.prepend(...nextItems.slice(0, insertCount));
          while (list.children.length > nextItems.length) list.lastElementChild.remove();
          return true;
        }
      }
      list.replaceChildren(...nextItems);
      if (resetScroll) list.scrollTop = 0;
      return true;
    }

    function applyFragment(nextList, nextPager, resetScroll) {
      reconcileList(nextList, resetScroll);
      if (pager && nextPager && pager.innerHTML !== nextPager.innerHTML) {
        pager.innerHTML = nextPager.innerHTML;
      }
      pendingUpdate = null;
      if (newBanner) newBanner.hidden = true;
    }

    function scheduleLogPoll() {
      window.clearTimeout(logTimer);
      logTimer = null;
      if (!isLiveView() || logPaused) return;
      logTimer = window.setTimeout(async () => {
        if (!document.hidden && isLiveView() && !logPaused) {
          await fetchLogs({manual: false});
        }
        scheduleLogPoll();
      }, 1500);
    }

    async function fetchLogs({manual = false} = {}) {
      const seq = ++logSeq;
      if (manual && logAbort) logAbort.abort();
      const controller = new AbortController();
      logAbort = controller;
      const timeoutId = window.setTimeout(() => controller.abort(), 8000);
      try {
        const prevToday = form.dataset.today || '';
        const params = buildQueryParams();
        if (manual) syncUrl(params);
        const fetchParams = new URLSearchParams(params);
        fetchParams.set('section', 'log');
        const response = await fetch('?' + fetchParams, {cache: 'no-store', signal: controller.signal});
        if (!response.ok) throw new Error('HTTP ' + response.status);
        const html = await response.text();
        if (seq !== logSeq) return;
        const fragment = document.createElement('template');
        fragment.innerHTML = html;
        const nextList = fragment.content.querySelector('[data-log-list]');
        const nextPager = fragment.content.querySelector('[data-log-pager]');
        const nextForm = fragment.content.querySelector('[data-log-form]');
        if (!nextList) return;
        if (nextForm?.dataset.today) {
          if (form.elements.log_date && (!form.elements.log_date.value || form.elements.log_date.value === prevToday)) {
            form.elements.log_date.value = nextForm.dataset.today;
          }
          form.dataset.today = nextForm.dataset.today;
        }
        syncControls();
        if (!manual && nextList.innerHTML === list.innerHTML) {
          if (pager && nextPager && pager.innerHTML !== nextPager.innerHTML) pager.innerHTML = nextPager.innerHTML;
          return;
        }
        if (!manual && (list.scrollTop > 8 || hasSelectionIn(list))) {
          pendingUpdate = {listHtml: nextList.innerHTML, pagerHtml: nextPager ? nextPager.innerHTML : ''};
          if (newBanner) newBanner.hidden = false;
          return;
        }
        applyFragment(nextList, nextPager, manual);
      } catch (error) {
        if (error.name !== 'AbortError') console.warn('检测日志刷新失败', error);
      } finally {
        window.clearTimeout(timeoutId);
      }
    }

    function applyFilterChange() {
      logPage = 1;
      logTrace = '';
      pendingUpdate = null;
      if (newBanner) newBanner.hidden = true;
      syncControls();
      fetchLogs({manual: true}).then(scheduleLogPoll);
    }

    form.addEventListener('submit', event => {
      event.preventDefault();
      applyFilterChange();
    });
    ['log_date', 'log_category', 'log_level'].forEach(name => {
      form.elements[name]?.addEventListener('change', applyFilterChange);
    });
    resetLink?.addEventListener('click', event => {
      event.preventDefault();
      if (form.elements.log_date) form.elements.log_date.value = form.dataset.today || '';
      if (form.elements.log_category) form.elements.log_category.value = '';
      if (form.elements.log_level) form.elements.log_level.value = '';
      if (form.elements.log_q) form.elements.log_q.value = '';
      logPage = 1;
      logTrace = '';
      logPaused = false;
      pendingUpdate = null;
      if (newBanner) newBanner.hidden = true;
      syncControls();
      fetchLogs({manual: true}).then(scheduleLogPoll);
    });
    pager?.addEventListener('click', event => {
      const link = event.target.closest('a[data-log-page-link]');
      if (!link) return;
      event.preventDefault();
      const targetParams = new URLSearchParams(new URL(link.href, location.href).search);
      logPage = Math.max(1, parseInt(targetParams.get('log_page') || '1', 10) || 1);
      logTrace = targetParams.get('log_trace') || '';
      pendingUpdate = null;
      if (newBanner) newBanner.hidden = true;
      syncControls();
      fetchLogs({manual: true}).then(scheduleLogPoll);
    });
    pauseBtn?.addEventListener('click', () => {
      if (!isLiveView()) return;
      logPaused = !logPaused;
      syncControls();
      if (!logPaused) {
        pendingUpdate = null;
        if (newBanner) newBanner.hidden = true;
        fetchLogs({manual: false}).then(scheduleLogPoll);
      } else {
        window.clearTimeout(logTimer);
        logTimer = null;
      }
    });
    newBanner?.addEventListener('click', () => {
      list.scrollTop = 0;
      if (pendingUpdate) {
        const tmpList = document.createElement('ol');
        tmpList.innerHTML = pendingUpdate.listHtml;
        const tmpPager = document.createElement('span');
        tmpPager.innerHTML = pendingUpdate.pagerHtml;
        applyFragment(tmpList, tmpPager, true);
      }
      if (logPaused && isLiveView()) {
        logPaused = false;
        syncControls();
        fetchLogs({manual: false}).then(scheduleLogPoll);
      }
    });
    list.addEventListener('scroll', () => {
      if (pendingUpdate && list.scrollTop <= 4 && !hasSelectionIn(list) && !logPaused) {
        const tmpList = document.createElement('ol');
        tmpList.innerHTML = pendingUpdate.listHtml;
        const tmpPager = document.createElement('span');
        tmpPager.innerHTML = pendingUpdate.pagerHtml;
        applyFragment(tmpList, tmpPager, false);
      }
    });
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden && isLiveView() && !logPaused) {
        fetchLogs({manual: false}).then(scheduleLogPoll);
      }
    });

    syncControls();
    scheduleLogPoll();
  }
})();
