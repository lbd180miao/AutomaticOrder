(() => {
  const root = document.getElementById('video-history-player');
  if (!root) return;
  const image = document.getElementById('recording-image');
  const play = document.getElementById('recording-play');
  const seek = document.getElementById('recording-seek');
  const label = document.getElementById('recording-time');
  const error = document.getElementById('recording-error');
  let playing = false, duration = 0, position = 0, origin = 0, timer, controller;
  function stop() {
    playing = false;
    play.textContent = '播放';
    clearTimeout(timer);
  }
  async function frame(seconds) {
    controller?.abort();
    const current = new AbortController();
    controller = current;
    const timeout = setTimeout(() => current.abort(), 10000);
    try {
      const response = await fetch(`${root.dataset.url}?time=${seconds}`, {signal: current.signal, cache: 'no-store'});
      if (!response.ok) throw new Error(response.status === 404 ? '录像已清理或不存在' : '录像读取失败，请重试或下载原始视频');
      const data = await response.json();
      if (controller !== current) return;
      duration = data.duration;
      position = Math.min(seconds, duration);
      image.src = data.image;
      image.hidden = false;
      seek.max = duration;
      seek.value = position;
      seek.disabled = play.disabled = false;
      label.textContent = `${position.toFixed(1)} / ${duration.toFixed(1)} 秒`;
      error.textContent = '';
      if (playing && position < duration) timer = setTimeout(() => frame(Math.min((performance.now() - origin) / 1000, duration)), 100);
      else stop();
    } catch (err) {
      if (controller !== current) return;
      stop();
      error.textContent = err.name === 'AbortError' ? '录像读取超时，请重试' : err.message;
    } finally {
      clearTimeout(timeout);
    }
  }
  play.addEventListener('click', () => {
    if (playing) { stop(); return; }
    if (position >= duration) position = 0;
    playing = true;
    play.textContent = '暂停';
    origin = performance.now() - position * 1000;
    frame(position);
  });
  seek.addEventListener('input', () => { stop(); frame(Number(seek.value)); });
  window.addEventListener('pagehide', () => { stop(); controller?.abort(); });
  frame(0);
})();
