// Dashboard shell. Widgets are plain modules in widgets/<id>.js listed in layout.json:
//   export default { init(el, cfg), render(el, data), tick(el) }   (all optional; init may be async)
// init runs once, render runs whenever new data arrives (every 15 s), tick runs every second.
// layout.json places a widget with "col" and "row" (CSS grid-column / grid-row values, e.g.
// "7 / span 6" and "2"), or just "span": N for the old flow layout.
const token = location.hash.slice(1);
// /board is the remote, read-only copy (a browser on the tailnet, or BatBelt): the token is optional there,
// since the server can tell your devices by their Tailscale login, and the map can be pinched and dragged.
const BOARD = location.pathname.replace(/\/+$/, '') === '/board';
if (BOARD) document.documentElement.classList.add('board');
const DATA_URL = BOARD ? '/board/data' : '/display/data';
// Phone held upright: one column. Sideways (or any wide screen): the TV layout.
const STACKED = '(max-width: 900px) and (orientation: portrait)';
const grid = document.getElementById('grid');
const banner = document.getElementById('banner');
const widgets = [];

function say(text) { banner.textContent = text || ''; banner.hidden = !text; }

// The sky follows the clock: four palettes, switched by hour.
const SKIES = {
  night: ['#0d1220', '#1d2745'],
  dawn:  ['#2b3558', '#a35a55'],
  day:   ['#173f66', '#2f6c98'],
  dusk:  ['#3a2a5c', '#b5503f'],
};
function paintSky() {
  const h = new Date().getHours();
  const phase = h >= 5 && h < 7 ? 'dawn' : h >= 7 && h < 17 ? 'day' : h >= 17 && h < 20 ? 'dusk' : 'night';
  const [top, bottom] = SKIES[phase];
  document.documentElement.style.setProperty('--sky-top', top);
  document.documentElement.style.setProperty('--sky-bottom', bottom);
}

function broke(el, cfg, e) {
  el.classList.add('broken');
  el.textContent = 'Widget "' + cfg.id + '" failed: ' + e.message;
}

async function start() {
  let layout;
  try {
    layout = await (await fetch('/display/static/layout.json', { cache: 'no-store' })).json();
  } catch (e) { say('Could not load the layout'); return; }
  for (const cfg of layout.widgets) {
    const el = document.createElement('section');
    el.className = 'widget widget-' + cfg.id;
    el.style.gridColumn = cfg.col || 'span ' + (cfg.span || 4);
    if (cfg.row) el.style.gridRow = cfg.row;
    grid.appendChild(el);
    try {
      const mod = (await import('/display/static/widgets/' + cfg.id + '.js')).default;
      widgets.push({ mod, el });
      if (mod.init) Promise.resolve(mod.init(el, cfg)).catch(e => broke(el, cfg, e));   // does not hold up the others
    } catch (e) { broke(el, cfg, e); }
  }
  if (BOARD) addBack();
  paintSky(); poll();
  setInterval(poll, 15000);
  setInterval(() => { widgets.forEach(w => w.mod.tick && safe(() => w.mod.tick(w.el))); }, 1000);
  setInterval(paintSky, 60000);
}

function safe(fn) { try { fn(); } catch (e) { console.error(e); } }

// Safety net for the right column: everything is sized in rem, so if the content (a tall weather
// block, a reminder, a long place name) ever runs past the bottom of the screen, shrink the root
// font a little until the clock and TV lines fit again. Runs after every render, before paint, so
// nothing flickers; it never goes below 80% and does nothing in the stacked phone layout.
function fitToScreen() {
  const root = document.documentElement;
  root.style.fontSize = '';
  if (window.matchMedia(STACKED).matches) return;
  const limit = () => innerHeight - parseFloat(getComputedStyle(grid).paddingBottom);
  const bottom = () => Math.max(0, ...[...grid.querySelectorAll('.widget:not(.widget-map)')]
    .map(w => w.getBoundingClientRect().bottom));
  let scale = 1;
  while (bottom() > limit() && scale > 0.8) {
    scale = Math.round((scale - 0.02) * 100) / 100;
    root.style.fontSize = 'calc(100vw / 80 * ' + scale + ')';
  }
}
window.addEventListener('resize', () => safe(fitToScreen));

async function poll() {
  let data = null;
  try {
    const r = await fetch(DATA_URL, { headers: token ? { Authorization: 'Bearer ' + token } : {}, cache: 'no-store' });
    if (BOARD && (r.status === 401 || r.status === 403)) {
      say('Not allowed here. Open the board from BatBelt, or from a device signed in to your Tailscale.'); return;
    }
    if (r.status === 401) { say('This display session has ended. Press Show dashboard again.'); return; }
    if (!r.ok) throw new Error(r.status);
    data = await r.json();
    say('');
  } catch (e) { say('Lost contact with the TV box. Retrying...'); }
  if (data) widgets.forEach(w => w.mod.render && safe(() => w.mod.render(w.el, data)));
  safe(fitToScreen);
}

// Opened from the phone menu (/guest): a way back to it.
function addBack() {
  if (new URLSearchParams(location.search).get('from') !== 'guest') return;
  const b = document.createElement('button');
  b.id = 'board-back'; b.textContent = '\u2039 RV TV';
  // Straight to the menu, never history.back(): after the board was reloaded (pull-to-refresh, or iOS dropping the
  // page in the background) going back could do nothing at all. replace() keeps the board out of the history.
  b.onclick = () => location.replace('/guest' + location.hash);
  document.body.appendChild(b);
}

start();
