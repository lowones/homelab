const APPS = {
  'com.webos.app.hdmi1': 'HDMI 1', 'com.webos.app.hdmi2': 'HDMI 2', 'com.webos.app.hdmi3': 'HDMI 3',
  'netflix': 'Netflix', 'amazon': 'Prime Video', 'youtube.leanback.v4': 'YouTube',
};

function item(parent, text, dot) {
  const s = document.createElement('span');
  if (dot !== undefined) {
    const d = document.createElement('span');
    d.className = 'dot' + (dot ? ' on' : '');
    s.appendChild(d);
  }
  s.appendChild(document.createTextNode(text));
  parent.appendChild(s);
}

export default {
  render(el, data) {
    const tv = data.tv;
    el.replaceChildren();
    // Away mode (Tools > Away): a red badge first, so whoever is home sees it is still on
    if (tv.away) {
      const b = document.createElement('span');
      b.className = 'away-badge';
      b.textContent = 'Away mode on' + (tv.away_mode === 'auto' ? ' (auto)' : '') + ' - turn off in Tools';
      el.appendChild(b);
    }
    if (tv.power !== 'on') item(el, 'TV is off', false);
    else {
      item(el, 'TV on', true);
      if (tv.volume != null) item(el, tv.muted ? 'Muted' : 'Volume ' + tv.volume);
      if (tv.app) item(el, 'Showing ' + (APPS[tv.app] || tv.app));
    }
    // the light relays (RV_LIGHTS): a lit dot when on, no dot when the relay did not answer
    for (const l of tv.lights || []) item(el, l.label + (l.on == null ? ' ?' : ''), l.on == null ? undefined : l.on);
    // the Starlink UPS (TV_UPS_HOST): a lit dot on park power; amber "on battery", red when low
    const u = data.ups;
    if (u) {
      if (u.stale) item(el, 'Starlink UPS ?');
      else if (u.on_battery) {
        const b = document.createElement('span');
        b.className = 'ups-badge' + (u.low ? ' low' : '');
        b.textContent = 'Starlink on battery ' + u.charge + '% · ' + u.runtime_min + ' min';
        el.appendChild(b);
      } else {
        item(el, 'Starlink UPS ' + u.charge + '%' + (u.input_v ? ' · park ' + u.input_v + ' V' : ''), true);
        if (u.volt_bad) el.lastChild.classList.add('ups-warn');
      }
    }
  },
};
