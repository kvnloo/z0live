export function resolve(event, epoch, last, catalog) {
  if (!event || !['lanes.card_spoken', 'lanes.card_earlier_spoken'].includes(event.event) ||
      event.epoch !== epoch || !Number.isSafeInteger(event.seq) || event.seq <= last ||
      !Array.isArray(event.lanes) || event.lanes.length !== 1) return null;
  const card = catalog.get(event.lanes[0]);
  return card ? { seq: event.seq, card } : null;
}

if (typeof document !== 'undefined') {
  const select = id => document.getElementById(id);
  const catalog = new Map(['demo-1', 'demo-2', 'demo-3'].map(id => [id, select(id)]));
  let epoch = 0, last = 0, audio = null;
  function show(page) {
    for (const id of ['checks', 'reports']) select(id).hidden = id !== page;
  }
  function clear() {
    for (const card of catalog.values()) card.removeAttribute('aria-current');
  }
  function stop(message) {
    epoch++;
    audio?.pause();
    audio = null;
    clear();
    select('status').textContent = message;
  }
  function play(run, offset) {
    const fixture = [
      {event:'lanes.card_spoken', lanes:['demo-1'], file:'checks.wav'},
      {event:'lanes.card_earlier_spoken', lanes:['demo-3'], file:'reports.wav'},
    ][offset];
    if (run !== epoch) return;
    if (!fixture) return stop('Replay ended');
    const clip = audio = new Audio(fixture.file);
    clip.addEventListener('playing', () => {
      const next = resolve({...fixture, epoch:run, seq:offset + 1}, epoch, last, catalog);
      if (!next) return;
      last = next.seq;
      clear();
      show(next.card.closest('section').id);
      next.card.setAttribute('aria-current', 'true');
      next.card.scrollIntoView({block:'nearest'});
      select('status').textContent = 'Now speaking: ' + next.card.querySelector('h3').firstChild.textContent.trim();
    });
    clip.addEventListener('ended', () => {
      if (run !== epoch) return;
      clear();
      play(run, offset + 1);
    }, {once:true});
    const fail = () => { if (run === epoch) stop('Sample audio unavailable'); };
    clip.addEventListener('error', fail, {once:true});
    clip.play().catch(fail);
  }
  select('play').onclick = () => {
    stop('Starting replay…');
    last = 0;
    play(epoch, 0);
  };
  select('stop').onclick = () => stop('Stopped');
  for (const button of document.querySelectorAll('[data-view]')) button.onclick = () => {
    stop('Manual browsing · play again to resume follow');
    show(button.dataset.view);
  };
}
