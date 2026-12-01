// Unit test for the inline refresh script in templates/devices/status.html.
// Covers: 3D card polling preserves <details> state; log polling only in live
// view; filters/page are kept in log requests; historical view does not poll.
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const source = fs.readFileSync('templates/devices/status.html', 'utf8').split('<script>')[1].split('</script>')[0];

function setup(search, dateValue, today) {
  const replaced = [], pending = [], timers = [];
  const listeners = {};
  const on = key => (type, fn) => { listeners[key + ':' + type] = fn; };
  function rackCard(html) {
    const details = {open: false};
    return {dataset: {inspection: 'rack'}, outerHTML: html, querySelector: s => s === '.inspection-details' ? details : null,
      querySelectorAll: () => [], replaceWith(next) { cards.rack = next; replaced.push(next.outerHTML); }};
  }
  const list = {innerHTML: '<li>a</li>', children: [], scrollTop: 0, addEventListener: on('list'),
    replaceChildren(...items) { this.innerHTML = items.map(i => i.outerHTML).join(''); this.children = items; }};
  const pager = {innerHTML: 'p1', addEventListener: on('pager')};
  const form = {dataset: {today}, addEventListener: on('form'), elements: {
    log_date: {value: dateValue, addEventListener: on('date')}, log_category: {value: '3d', addEventListener: on('cat')},
    log_level: {value: '', addEventListener: on('level')}, log_q: {value: '123'}}};
  const pause = {disabled: false, textContent: '', setAttribute() {}, addEventListener: on('pause')};
  const logCard = {dataset: {inspection: 'log'}, outerHTML: 'log', querySelectorAll: () => [], querySelector: s => ({
    '[data-log-form]': form, '[data-log-list]': list, '[data-log-pager]': pager, '[data-log-pause]': pause})[s] || null};
  const cards = {rack: rackCard('rack-initial'), log: logCard};
  const grid = {addEventListener() {}, querySelector: s => s.includes('"rack"') ? cards.rack : s.includes('"log"') ? cards.log : null,
    querySelectorAll: s => s === '[data-inspection]' ? Object.values(cards) : []};
  let timerId = 0;
  const context = {console: {warn() {}}, URL, URLSearchParams, AbortController, AbortSignal: {timeout: () => undefined},
    HTMLImageElement: class {}, location: {search, pathname: '/devices/status/', href: 'http://x/devices/status/' + search},
    document: {hidden: false, addEventListener() {}, getElementById: id => id === 'latest-inspections' ? grid : null,
      createElement: () => ({set innerHTML(text) { const html = text; this.content = {querySelector: s =>
        s.includes('rack') ? rackCard(html) : s === '[data-log-list]' ? {innerHTML: html, children: [{outerHTML: html}]} : null}; }})},
    window: {setTimeout: (fn, ms) => { timers.push({fn, ms, id: ++timerId}); return timerId; }, clearTimeout(id) {
      const i = timers.findIndex(t => t.id === id); if (i >= 0) timers.splice(i, 1); }, history: {replaceState() {}}, getSelection: () => null},
    fetch: url => new Promise(resolve => pending.push({url, resolve}))};
  vm.runInNewContext(source, context);
  return {cards, replaced, pending, timers, list, form};
}
const tick = () => new Promise(r => setImmediate(r));
const reply = (p, body) => p.resolve({ok: true, text: async () => body});

(async () => {
  // Live view (today): rack polled immediately; log poll scheduled at 1.5 s.
  const live = setup('?log_category=3d&log_q=123', '2026-12-01', '2026-12-01');
  assert.deepEqual(live.pending.map(p => p.url), ['?section=rack']);
  live.cards.rack.querySelector('.inspection-details').open = true;
  reply(live.pending[0], 'rack-new'); await tick(); await tick();
  assert.deepEqual(live.replaced, ['rack-new']);
  assert.equal(live.cards.rack.querySelector('.inspection-details').open, true, 'details state preserved');
  const logTimer = live.timers.find(t => t.ms === 1500);
  assert(logTimer, 'live log poll scheduled');
  logTimer.fn(); await tick();
  const logReq = live.pending.find(p => p.url.includes('section=log'));
  assert.equal(logReq.url, '?log_category=3d&log_q=123&section=log', 'filters kept, today omitted');
  reply(logReq, '<li>b</li>'); await tick(); await tick();
  assert.equal(live.list.innerHTML, '<li>b</li>');

  // Historical view (date/page): no automatic log polling.
  const hist = setup('?log_date=2026-11-20&log_page=2', '2026-11-20', '2026-12-01');
  assert(!hist.timers.some(t => t.ms === 1500), 'history view must not auto-poll logs');
  assert.deepEqual(hist.pending.map(p => p.url), ['?section=rack']);
  console.log('PASS: 3D refresh keeps details; live logs poll with filters; historical date/page does not auto-poll');
})().catch(error => { console.error(error); process.exitCode = 1; });
