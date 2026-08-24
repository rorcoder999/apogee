/*
 * APOGEE front end.
 *
 * Owns application state, the clock discipline, and the four coordinated
 * views. One selection is shared by every view -- click a satellite anywhere
 * and the globe, map, sky dome, schedule and detail panel all follow.
 *
 * Propagation happens in the worker. Nothing in this file computes an orbit.
 */

import { Globe } from './globe.js';
import { WorldMap, SkyDome, PassTimeline, PALETTE, RED_PALETTE } from './views2d.js';
import { DebrisPanel } from './debris.js';

const F_OK = 1, F_SUNLIT = 2, F_ABOVE = 4, F_DECAY = 8;
const ROW_H = 26;

const state = {
  meta: null,            // the catalogue bundle
  frame: null,           // latest propagation frame from the worker
  mask: null,            // Uint8Array filter mask, or null for "all"
  filtered: [],          // catalogue indices currently listed
  selectionIndex: -1,
  selectionNorad: null,
  track: null,
  passArc: null,
  passes: [],
  observer: null,
  clockOffsetMs: 0,
  clockRttMs: null,
  redMode: false,
  view: 'globe',
  sortKey: 'aos_utc',
  sortDir: 1,
  facets: new Set(),
  search: '',
  visibleOnly: false,
  selectionOnly: false,
  maxMagnitude: null,
  passHours: 24,
  passMinEl: 10,
  workerCostMs: 0,
};

const el = (id) => document.getElementById(id);
const dom = {};
for (const id of ['clock', 'offset', 'nextAos', 'nextLabel', 'aboveCount', 'catCount',
  'search', 'facets', 'listScroll', 'listInner', 'globe', 'map', 'sky',
  'timeline', 'globeOverlay', 'detailTitle', 'detailSub', 'detailBody',
  'passBody', 'passCount', 'passHours', 'passMinEl', 'passMaxMag',
  'btnRed', 'btnRotate', 'btnObserver', 'btnVisible', 'btnSelOnly',
  'tabGlobe', 'tabMap', 'toast', 'csvLink', 'icsLink',
  'btnDebris', 'debrisPanel', 'debrisBody', 'debrisSub', 'debrisClose',
]) dom[id] = el(id);

// ---------------------------------------------------------------- helpers

function toast(message, ms = 2600) {
  dom.toast.textContent = message;
  dom.toast.classList.add('show');
  clearTimeout(toast._t);
  toast._t = setTimeout(() => dom.toast.classList.remove('show'), ms);
}

/** Server-corrected wall clock. The browser's own clock is never trusted. */
function nowMs() { return Date.now() + state.clockOffsetMs; }

function fmtClock(ms) { return new Date(ms).toISOString().slice(11, 19); }

function fmtDuration(seconds) {
  if (seconds == null || !isFinite(seconds)) return '—';
  const s = Math.max(0, Math.round(seconds));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  return h > 0 ? `${h}h${String(m).padStart(2, '0')}m`
    : `${m}:${String(sec).padStart(2, '0')}`;
}

function tleAgeClass(days) {
  if (days == null) return '';
  if (days >= 7) return 'bad';
  if (days >= 3) return 'warn';
  return '';
}

function ageDays(epochIso) {
  const t = Date.parse(epochIso);
  return isFinite(t) ? (nowMs() - t) / 86400000 : null;
}

// ---------------------------------------------------------------- loading

async function boot() {
  const [bundle, coastline] = await Promise.all([
    fetch('/api/catalog/bundle').then((r) => r.json()),
    fetch('/static/vendor/coastline.json').then((r) => r.json()),
  ]);
  state.meta = bundle;
  dom.catCount.textContent = bundle.count.toLocaleString();

  globe.setCatalogue(bundle);
  globe.setCoastline(coastline);
  map.setCoastline(coastline);

  worker.postMessage({ type: 'init', bundle });

  const observers = await fetch('/api/observers').then((r) => r.json());
  const active = observers.observers.find((o) => o.id === observers.default)
    || observers.observers[0];
  setObserver(active);

  buildFacets();
  applyFilter();
  await refreshPasses();
  startClockSync();
}

function setObserver(observer) {
  state.observer = observer;
  worker.postMessage({
    type: 'observer', lat: observer.lat_deg, lon: observer.lon_deg,
    altM: observer.alt_m || 0,
  });
  globe.setObserver(observer.lat_deg, observer.lon_deg, observer.alt_m || 0);
  dom.csvLink.href = `/api/passes/export.csv?observer=${encodeURIComponent(observer.id)}&hours=48`;
  dom.icsLink.href = `/api/passes/export.ics?observer=${encodeURIComponent(observer.id)}&hours=48`;
}

// ------------------------------------------------------------ clock sync

/**
 * NTP-style offset measurement.
 *
 * A 3 second client clock error puts a LEO satellite about 22 km off, so the
 * offset is measured rather than assumed, and the measurement is shown in the
 * header instead of being hidden. The lowest round trip wins, because that
 * sample has the least asymmetry.
 */
let ws = null;
let bestSample = null;

function startClockSync() {
  connectWs();
  syncViaHttp();
  setInterval(syncViaHttp, 60000);
}

async function syncViaHttp() {
  const t0 = Date.now();
  try {
    const data = await fetch(`/api/time?t0=${t0}`).then((r) => r.json());
    applySample(t0, Date.now(), data.server_unix_ms);
  } catch (e) { /* offline: keep the last known offset */ }
}

function applySample(t0, t1, serverMs) {
  const rtt = t1 - t0;
  const offset = serverMs - (t0 + rtt / 2);
  if (!bestSample || rtt <= bestSample.rtt || Date.now() - bestSample.at > 300000) {
    bestSample = { rtt, offset, at: Date.now() };
    state.clockOffsetMs = offset;
    state.clockRttMs = rtt;
    worker.postMessage({ type: 'clock', offsetMs: offset });
    const sign = offset >= 0 ? '+' : '−';
    dom.offset.textContent = `${sign}${Math.abs(offset).toFixed(0)} ms`;
    dom.offset.title = `Browser clock is ${Math.abs(offset).toFixed(0)} ms `
      + `${offset >= 0 ? 'behind' : 'ahead of'} the station. `
      + `Round trip ${rtt} ms. All propagation is corrected by this offset.`;
  }
}

function connectWs() {
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  try { ws = new WebSocket(`${proto}//${location.host}/ws`); } catch (e) { return; }

  ws.onopen = () => {
    setInterval(() => {
      if (ws && ws.readyState === 1) {
        ws.send(JSON.stringify({ type: 'time_sync', client_t0: Date.now() }));
      }
    }, 20000);
    ws.send(JSON.stringify({ type: 'time_sync', client_t0: Date.now() }));
  };
  ws.onmessage = (ev) => {
    let msg; try { msg = JSON.parse(ev.data); } catch (e) { return; }
    if (msg.type === 'time_sync' && msg.client_t0) {
      applySample(msg.client_t0, Date.now(), msg.server_unix_ms);
    } else if (msg.type === 'catalog_refreshed') {
      toast('Catalogue refreshed — reload for new elements');
    } else if (msg.type === 'passes_progress' && msg.status?.state === 'complete') {
      refreshPasses();
    }
  };
  // Reconnect with a delay rather than a tight loop: a browser tab left open
  // overnight against a rebooting board must not spin.
  ws.onclose = () => setTimeout(connectWs, 8000);
  ws.onerror = () => { try { ws.close(); } catch (e) {} };
}

// ---------------------------------------------------------------- worker

// Resolved against this module's own URL, not the document's. The page is
// served from "/" while the scripts live under "/static", so a bare relative
// path would look for the worker in the wrong place.
const worker = new Worker(new URL('./worker.js', import.meta.url));
let pendingFrame = null;

// A worker that dies silently looks exactly like a sky with nothing in it,
// which is the most confusing possible failure. Say so, loudly.
worker.onerror = (e) => {
  console.error('propagation worker failed', e);
  toast(`Propagation worker error: ${e.message || 'unknown'}`, 10000);
};

// Diagnostic hook. Cheap, and it is the difference between "the sky is empty"
// and knowing why, on a machine you cannot attach a debugger to.
window.__apogee = state;

worker.onmessage = (ev) => {
  const msg = ev.data;
  if (msg.type === 'frame') {
    // Hand the previous frame's buffers back so the worker can reuse them.
    if (state.frame) {
      worker.postMessage({
        type: 'recycle',
        buffers: {
          ecef: state.frame.ecef, lla: state.frame.lla,
          look: state.frame.look, flags: state.frame.flags,
        },
      }, [state.frame.ecef.buffer, state.frame.lla.buffer,
          state.frame.look.buffer, state.frame.flags.buffer]);
    }
    state.frame = msg;
    state.workerCostMs = msg.smoothedCostMs;
    pendingFrame = msg;
    dom.aboveCount.textContent = msg.visible.toLocaleString();
  } else if (msg.type === 'ready') {
    if (msg.rejected) {
      toast(`${msg.rejected} objects rejected by SGP4 — see the catalogue stats`);
    }
  } else if (msg.type === 'track') {
    if (msg.norad === state.selectionNorad) {
      state.track = { lla: msg.lla, ecef: msg.ecef, eci: msg.eci };
      globe.setTrack(state.track);
    }
  } else if (msg.type === 'passArc') {
    if (msg.norad === state.selectionNorad) state.passArc = msg.arc;
  }
};

// ----------------------------------------------------------------- views

const globe = new Globe(dom.globe);
const map = new WorldMap(dom.map);
const sky = new SkyDome(dom.sky);
const timeline = new PassTimeline(dom.timeline);

globe.onPick = (index) => select(index);
map.onPick = (index) => select(index);
sky.onPick = (index) => select(index);
timeline.onPick = (pass) => selectByNorad(pass.norad_id);

function resizeAll() {
  globe.resize();
}
window.addEventListener('resize', resizeAll);

let lastRender = performance.now();
function renderLoop(t) {
  const dt = (t - lastRender) / 1000;
  lastRender = t;

  if (pendingFrame) {
    globe.updateFrame(pendingFrame);
    pendingFrame = null;
  }

  if (state.view === 'globe') globe.render(dt);
  else map.draw(state);

  sky.draw({ ...state, selectionName: selectionName() });
  timeline.draw(nowMs());
  updateHeader();
  requestAnimationFrame(renderLoop);
}

function selectionName() {
  return state.selectionIndex >= 0 ? state.meta.names[state.selectionIndex] : '';
}

function updateHeader() {
  dom.clock.textContent = fmtClock(nowMs());

  // Countdown to the next AOS, from the schedule the station computed.
  const next = state.passes.find((p) => Date.parse(p.aos_utc) > nowMs());
  if (next) {
    const secs = (Date.parse(next.aos_utc) - nowMs()) / 1000;
    dom.nextLabel.textContent = `Next AOS · ${next.name.slice(0, 16)}`;
    dom.nextAos.textContent = fmtDuration(secs);
  } else {
    dom.nextLabel.textContent = 'Next AOS';
    dom.nextAos.textContent = '—';
  }

  if (state.frame) {
    const hz = state.workerCostMs > 0 ? (1000 / Math.max(state.workerCostMs, 1)) : 0;
    dom.globeOverlay.innerHTML =
      `${state.meta.count.toLocaleString()} objects<br>` +
      `${state.frame.visible.toLocaleString()} above horizon<br>` +
      `${state.workerCostMs.toFixed(1)} ms/frame · ${hz.toFixed(0)} Hz ceiling`;
  }
}

// -------------------------------------------------------------- filtering

function buildFacets() {
  const counts = new Map();
  for (const c of state.meta.cats) counts.set(c, (counts.get(c) || 0) + 1);

  const items = [];
  state.meta.categories.forEach((name, i) => {
    items.push({ key: `cat:${i}`, label: name, n: counts.get(i) || 0 });
  });
  const regimeCounts = new Map();
  for (const r of state.meta.regime) regimeCounts.set(r, (regimeCounts.get(r) || 0) + 1);
  state.meta.regimes.forEach((name, i) => {
    if (!regimeCounts.get(i)) return;
    items.push({ key: `reg:${i}`, label: name, n: regimeCounts.get(i) });
  });
  // Computed facets: these answer the questions people actually have.
  items.push({ key: 'now', label: 'above now', n: null });
  items.push({ key: 'lit', label: 'sunlit now', n: null });
  items.push({ key: 'tonight', label: 'passes tonight', n: null });
  items.push({ key: 'bright', label: 'brighter than 3', n: null });
  items.push({ key: 'stale', label: 'TLE > 7 days', n: null });

  dom.facets.innerHTML = '';
  for (const item of items) {
    const b = document.createElement('button');
    b.className = 'facet';
    b.setAttribute('aria-pressed', 'false');
    b.dataset.key = item.key;
    b.innerHTML = item.n != null
      ? `${item.label}<span class="n">${item.n}</span>` : item.label;
    b.addEventListener('click', () => {
      if (state.facets.has(item.key)) state.facets.delete(item.key);
      else state.facets.add(item.key);
      b.setAttribute('aria-pressed', String(state.facets.has(item.key)));
      applyFilter();
    });
    dom.facets.appendChild(b);
  }
}

function applyFilter() {
  const meta = state.meta;
  if (!meta) return;
  const term = state.search.trim().toUpperCase();
  const cats = new Set(), regs = new Set();
  let wantNow = false, wantLit = false, wantTonight = false,
    wantBright = false, wantStale = false;

  for (const key of state.facets) {
    if (key.startsWith('cat:')) cats.add(+key.slice(4));
    else if (key.startsWith('reg:')) regs.add(+key.slice(4));
    else if (key === 'now') wantNow = true;
    else if (key === 'lit') wantLit = true;
    else if (key === 'tonight') wantTonight = true;
    else if (key === 'bright') wantBright = true;
    else if (key === 'stale') wantStale = true;
  }

  const tonight = new Set();
  const bright = new Set();
  if (wantTonight || wantBright) {
    for (const p of state.passes) {
      if (wantTonight) tonight.add(p.norad_id);
      if (wantBright && p.magnitude != null && p.magnitude <= 3) bright.add(p.norad_id);
    }
  }

  const flags = state.frame?.flags;
  const out = [];
  const mask = new Uint8Array(meta.count);

  for (let i = 0; i < meta.count; i++) {
    if (cats.size && !cats.has(meta.cats[i])) continue;
    if (regs.size && !regs.has(meta.regime[i])) continue;
    if (wantNow && !(flags && (flags[i] & F_ABOVE))) continue;
    if (wantLit && !(flags && (flags[i] & F_SUNLIT))) continue;
    if (wantTonight && !tonight.has(meta.ids[i])) continue;
    if (wantBright && !bright.has(meta.ids[i])) continue;
    if (wantStale) {
      const a = ageDays(meta.epochs[i]);
      if (!(a != null && a > 7)) continue;
    }
    if (term) {
      const name = meta.names[i].toUpperCase();
      if (!name.includes(term)
        && !String(meta.ids[i]).includes(term)) continue;
    }
    out.push(i);
    mask[i] = 1;
  }

  state.filtered = out;
  // A filter that matches everything is expressed as "no mask", which lets
  // the renderers skip the per-object test entirely.
  state.mask = out.length === meta.count ? null : mask;
  globe.setFilterMask(state.mask);
  dom.catCount.textContent = out.length === meta.count
    ? out.length.toLocaleString()
    : `${out.length.toLocaleString()} / ${meta.count.toLocaleString()}`;
  renderList();
}

// ------------------------------------------------------- virtualised list

function renderList() {
  const total = state.filtered.length;
  dom.listInner.style.height = `${total * ROW_H}px`;
  const scrollTop = dom.listScroll.scrollTop;
  const viewH = dom.listScroll.clientHeight;
  const first = Math.max(0, Math.floor(scrollTop / ROW_H) - 4);
  const last = Math.min(total, Math.ceil((scrollTop + viewH) / ROW_H) + 4);

  const frag = document.createDocumentFragment();
  const flags = state.frame?.flags;
  const look = state.frame?.look;
  const regimeVar = ['--leo', '--meo', '--geo', '--heo', '--muted'];

  for (let r = first; r < last; r++) {
    const i = state.filtered[r];
    const row = document.createElement('div');
    row.className = 'row';
    row.style.top = `${r * ROW_H}px`;
    row.setAttribute('role', 'option');
    row.setAttribute('aria-selected', String(i === state.selectionIndex));
    row.tabIndex = -1;

    const up = flags && (flags[i] & F_ABOVE);
    const lit = flags && (flags[i] & F_SUNLIT);
    const colour = `var(${regimeVar[state.meta.regime[i]] || '--muted'})`;
    const age = ageDays(state.meta.epochs[i]);

    row.innerHTML =
      `<span class="nm"><span class="dot" style="background:${colour};` +
      `opacity:${lit ? 1 : 0.35}"></span>${escapeHtml(state.meta.names[i])}</span>` +
      `<span class="el">${up ? look[i * 3 + 1].toFixed(0) + '°' : ''}</span>` +
      `<span class="age ${tleAgeClass(age)}" title="TLE age">` +
      `${age == null ? '' : age.toFixed(0) + 'd'}</span>`;
    row.addEventListener('click', () => select(i));
    frag.appendChild(row);
  }
  dom.listInner.replaceChildren(frag);
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"]/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
}

dom.listScroll.addEventListener('scroll', renderList, { passive: true });
dom.search.addEventListener('input', () => {
  state.search = dom.search.value;
  applyFilter();
});

// Keyboard navigation through the list.
dom.listScroll.addEventListener('keydown', (e) => {
  const pos = state.filtered.indexOf(state.selectionIndex);
  if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
    e.preventDefault();
    const next = Math.max(0, Math.min(state.filtered.length - 1,
      pos + (e.key === 'ArrowDown' ? 1 : -1)));
    select(state.filtered[next]);
    dom.listScroll.scrollTop = Math.max(0, next * ROW_H - dom.listScroll.clientHeight / 2);
  }
});

// ------------------------------------------------------------- selection

function selectByNorad(norad) {
  const i = state.meta.ids.indexOf(norad);
  if (i >= 0) select(i);
}

async function select(index) {
  state.selectionIndex = index;
  state.selectionNorad = state.meta.ids[index];
  state.track = null;
  state.passArc = null;
  globe.setSelection(index);
  renderList();

  // Ground track and orbit: about one and a half revolutions either side.
  const periodMin = estimatePeriodMinutes(index);
  worker.postMessage({
    type: 'track', index, norad: state.selectionNorad,
    spanMinutes: Math.min(periodMin * 1.6, 1440), steps: 300,
  });

  await loadDetail(state.selectionNorad);
  if (state.selectionOnly) renderPassTable();
}

function estimatePeriodMinutes(index) {
  // Mean motion lives in columns 53-63 of TLE line 2.
  const mm = parseFloat(state.meta.l2[index].slice(52, 63));
  return isFinite(mm) && mm > 0 ? 1440 / mm : 95;
}

async function loadDetail(norad) {
  dom.detailTitle.textContent = state.meta.names[state.meta.ids.indexOf(norad)] || norad;
  dom.detailSub.textContent = 'Loading…';
  let data;
  try {
    data = await fetch(`/api/satellite/${norad}?observer=${state.observer.id}`)
      .then((r) => r.json());
  } catch (e) {
    dom.detailSub.textContent = 'Station unreachable.';
    return;
  }
  if (norad !== state.selectionNorad) return;   // selection moved on
  renderDetail(data);

  // Draw the arc of the next pass on the sky dome.
  const next = (data.next_passes || [])[0];
  if (next) {
    worker.postMessage({
      type: 'passArc', index: state.selectionIndex, norad,
      startMs: Date.parse(next.aos_utc), endMs: Date.parse(next.los_utc), steps: 96,
    });
  }
}

function renderDetail(d) {
  const acc = d.accuracy || {};
  dom.detailTitle.textContent = d.name;
  dom.detailSub.innerHTML =
    `<span class="mono">NORAD ${d.norad_id}</span> · ` +
    `${escapeHtml(d.intl_designator || '—')} · ${escapeHtml(d.category || '—')}` +
    (d.decay_date ? ` · <span class="badge decay">decayed ${d.decay_date}</span>` : '');

  const live = d.live;
  const tx = (d.transmitters || []).filter((t) => t.downlink_hz);
  const parts = [];

  // --- live look angles
  parts.push(section('Live', `
    <dl class="kv">
      <dt>Azimuth</dt><dd>${live ? live.az_deg.toFixed(2) + '°' : '—'}</dd>
      <dt>Elevation</dt><dd>${live ? live.el_deg.toFixed(2) + '°' : 'below horizon'}</dd>
      <dt>Range</dt><dd>${live ? live.range_km.toFixed(0) + ' km' : '—'}</dd>
      <dt>Range rate</dt><dd>${live ? live.range_rate_kms.toFixed(3) + ' km/s' : '—'}</dd>
      <dt>Illumination</dt><dd>${live ? (live.sunlit ? 'sunlit' : 'eclipsed') : '—'}</dd>
    </dl>`));

  // --- accuracy honesty
  parts.push(section('Element set', `
    <dl class="kv">
      <dt>Epoch</dt><dd>${escapeHtml(d.epoch_utc || '—')}</dd>
      <dt>TLE age</dt><dd>${d.tle_age_days ?? '—'} d
        <span class="badge ${acc.level || 'est'}">${acc.level || '—'}</span></dd>
      <dt>Est. error</dt><dd>${acc.estimated_error_km
        ? acc.estimated_error_km[0] + '–' + acc.estimated_error_km[1] + ' km' : '—'}</dd>
    </dl>
    <div class="note">${escapeHtml(acc.note || '')}</div>
    ${d.manoeuvre_suspected
      ? '<div class="note"><span class="badge stale">manoeuvre</span> Mean motion '
        + 'changed more than drag can explain since the previous element set.</div>'
      : ''}`));

  // --- orbital elements
  const e = d.elements || {}, dv = d.derived || {};
  parts.push(section('Elements', `
    <dl class="kv">
      <dt>Inclination <i>i</i></dt><dd>${fmt(e.inclination_deg, 4)}°</dd>
      <dt>Eccentricity <i>e</i></dt><dd>${fmt(e.eccentricity, 7)}</dd>
      <dt>RAAN Ω</dt><dd>${fmt(e.raan_deg, 4)}°</dd>
      <dt>Arg. perigee ω</dt><dd>${fmt(e.arg_perigee_deg, 4)}°</dd>
      <dt>Mean anomaly M</dt><dd>${fmt(e.mean_anomaly_deg, 4)}°</dd>
      <dt>Mean motion <i>n</i></dt><dd>${fmt(e.mean_motion_rev_day, 6)}</dd>
      <dt>B*</dt><dd>${e.bstar != null ? e.bstar.toExponential(4) : '—'}</dd>
    </dl>`));

  parts.push(section('Derived', `
    <dl class="kv">
      <dt>Period</dt><dd>${fmt(dv.period_min, 2)} min</dd>
      <dt>Perigee</dt><dd>${fmt(dv.perigee_km, 1)} km</dd>
      <dt>Apogee</dt><dd>${fmt(dv.apogee_km, 1)} km</dd>
      <dt>Revs / day</dt><dd>${fmt(dv.revs_per_day, 4)}</dd>
      <dt>Regime</dt><dd>${escapeHtml(dv.orbit_class || '—')}</dd>
      <dt>Footprint radius</dt><dd>${footprintKm(d)}</dd>
    </dl>`));

  if (d.launch_date || d.country || d.rcs_m2) {
    parts.push(section('Catalogue', `
      <dl class="kv">
        <dt>Launched</dt><dd>${escapeHtml(d.launch_date || '—')}</dd>
        <dt>Owner</dt><dd>${escapeHtml(d.country || '—')}</dd>
        <dt>Radar cross-section</dt><dd>${d.rcs_m2 != null ? d.rcs_m2 + ' m²' : '—'}</dd>
        <dt>Type</dt><dd>${escapeHtml(d.object_type || '—')}</dd>
      </dl>`));
  }

  if (tx.length) {
    const rows = tx.slice(0, 6).map((t) => `
      <dl class="kv" style="margin-bottom:6px">
        <dt>${escapeHtml((t.mode || '—') + ' · ' + (t.description || '').slice(0, 24))}</dt>
        <dd>${(t.downlink_hz / 1e6).toFixed(4)} MHz</dd>
        ${t.downlink_observed_hz ? `<dt>Doppler now</dt><dd>${
          (t.downlink_observed_hz / 1e6).toFixed(4)} MHz
          (${t.downlink_shift_hz >= 0 ? '+' : ''}${t.downlink_shift_hz.toFixed(0)} Hz)</dd>` : ''}
      </dl>`).join('');
    parts.push(section('Radio', rows +
      '<div class="note">Frequencies from the SatNOGS database. Doppler is ' +
      'first-order and only meaningful while the object is above the horizon.</div>'));
  }

  const passes = d.next_passes || [];
  if (passes.length) {
    const rows = passes.slice(0, 6).map((p) => `
      <tr><td class="mono">${p.aos_utc.slice(5, 16).replace('T', ' ')}</td>
      <td class="num">${p.max_elevation_deg.toFixed(0)}°</td>
      <td class="num">${p.magnitude == null ? '—' : p.magnitude.toFixed(1)}</td>
      <td class="${visibility(p).cls}">${visibility(p).text}</td></tr>`).join('');
    parts.push(section('Next passes',
      `<table style="width:100%"><tbody>${rows}</tbody></table>`));
  }

  // --- debris classification and measured decay
  const deb = d.debris;
  if (deb) {
    const dc = deb.decay || {};
    parts.push(section('Decay', `
      <dl class="kv">
        <dt>Object class</dt><dd>${escapeHtml(deb.object_class)}</dd>
        ${deb.event ? `<dt>Breakup</dt><dd>${escapeHtml(deb.event)}</dd>` : ''}
        <dt>B*</dt><dd>${deb.bstar == null ? '—' : deb.bstar.toExponential(3)}</dd>
        <dt>Mean motion rate</dt><dd>${dc.mean_motion_rate_rev_day2 == null ? '—'
        : dc.mean_motion_rate_rev_day2.toExponential(2) + ' rev/d²'}</dd>
        <dt>Est. reentry</dt><dd>${dc.days_to_reentry == null ? '—'
        : dc.days_to_reentry.toFixed(0) + ' d'}
          <span class="badge ${dc.verdict === 'imminent' || dc.verdict === 'weeks'
        ? 'unreliable' : 'est'}">${escapeHtml(dc.verdict || '—')}</span></dd>
      </dl>
      <div class="note">${escapeHtml(dc.basis || 'No decay rate measured.')}</div>`));
  }

  parts.push(`<div class="section">
    <button id="btnScreen" style="width:100%;margin-bottom:6px">Screen for close approaches</button>
    <button id="btnTrack" style="width:100%">Arm LED matrix on this object</button>
    <div class="note">Points the 8×13 matrix at this satellite's azimuth and
      lights the RGB indicators through the pass.</div></div>`);

  dom.detailBody.innerHTML = parts.join('');
  el('btnScreen')?.addEventListener('click', () => debrisPanel.show());
  el('btnTrack')?.addEventListener('click', async () => {
    try {
      const r = await fetch(`/api/track/${d.norad_id}?observer=${state.observer.id}`,
        { method: 'POST' }).then((x) => x.json());
      toast(r.armed ? `Matrix armed on ${d.name}`
        : `Matrix unavailable: ${r.reason || 'no hardware'}`);
    } catch (e) { toast('Could not reach the station'); }
  });
}

function section(title, html) {
  return `<div class="section"><div class="label">${title}</div>${html}</div>`;
}
function fmt(v, dp) { return v == null ? '—' : Number(v).toFixed(dp); }
/**
 * Radius of the circle on the ground from which this satellite is above the
 * horizon. A property of the orbit alone -- it does not depend on where the
 * observer is, or on the satellite currently being visible from here.
 */
function footprintKm(d) {
  const alt = d.derived?.perigee_km;
  if (alt == null) return '—';
  const R = 6378.137;
  return (Math.acos(R / (R + alt)) * R).toFixed(0) + ' km';
}

/**
 * Honest visibility verdict.
 *
 * "Illuminated" only means the satellite is sunlit while the observer's sky
 * is dark. That is necessary for a naked-eye sighting but nowhere near
 * sufficient: most of what it selects are navigation satellites at magnitude
 * 10-12, which no unaided eye will ever see. Saying "observable" for those
 * would be teaching people something false, so brightness is stated
 * separately from geometry.
 */
const NAKED_EYE_LIMIT = 6.0;
function visibility(p) {
  if (!p.illuminated) return { cls: 'novis', text: '—',
    title: 'Not sunlit while your sky is dark.' };
  if (p.magnitude == null) return { cls: 'novis', text: 'lit',
    title: 'Sunlit in a dark sky, but no magnitude estimate exists for this object.' };
  if (p.magnitude <= NAKED_EYE_LIMIT) return { cls: 'vis', text: 'naked eye',
    title: `Sunlit in a dark sky at magnitude ${p.magnitude.toFixed(1)}` +
           (p.magnitude_est ? ' (estimated).' : '.') };
  return { cls: 'novis', text: 'optics',
    title: `Sunlit in a dark sky, but magnitude ${p.magnitude.toFixed(1)} ` +
           'needs binoculars or a telescope.' };
}

// -------------------------------------------------------------- passes

async function refreshPasses() {
  if (!state.observer) return;
  const params = new URLSearchParams({
    observer: state.observer.id,
    hours: String(state.passHours),
    min_el: String(state.passMinEl),
    limit: '600',
  });
  if (state.visibleOnly) params.set('visible_only', 'true');
  if (state.maxMagnitude != null) params.set('max_magnitude', String(state.maxMagnitude));
  try {
    const data = await fetch(`/api/passes?${params}`).then((r) => r.json());
    state.passes = data.passes || [];
    dom.passCount.textContent = data.computing
      ? `${state.passes.length} (computing ${data.progress?.done ?? 0}/${data.progress?.total ?? 0})`
      : `${state.passes.length} passes`;
    if (data.computing) setTimeout(refreshPasses, 5000);
    renderPassTable();
  } catch (e) {
    dom.passCount.textContent = 'station unreachable';
  }
}

function renderPassTable() {
  let rows = state.passes;
  if (state.selectionOnly && state.selectionNorad != null) {
    rows = rows.filter((p) => p.norad_id === state.selectionNorad);
  }
  rows = rows.slice().sort((a, b) => {
    const k = state.sortKey;
    let av = a[k], bv = b[k];
    if (k === 'duration') {
      av = Date.parse(a.los_utc) - Date.parse(a.aos_utc);
      bv = Date.parse(b.los_utc) - Date.parse(b.aos_utc);
    }
    if (av == null) return 1;
    if (bv == null) return -1;
    return (av > bv ? 1 : av < bv ? -1 : 0) * state.sortDir;
  });

  timeline.setPasses(rows, state.passHours);

  const frag = document.createDocumentFragment();
  for (const p of rows.slice(0, 400)) {
    const tr = document.createElement('tr');
    const dur = (Date.parse(p.los_utc) - Date.parse(p.aos_utc)) / 1000;
    const age = p.tle_age_days;
    const vis = visibility(p);
    tr.innerHTML =
      `<td>${escapeHtml(p.name)}</td>` +
      `<td class="mono">${p.aos_utc.slice(5, 19).replace('T', ' ')}</td>` +
      `<td class="num">${p.max_elevation_deg.toFixed(1)}°</td>` +
      `<td class="mono">${fmtDuration(dur)}</td>` +
      `<td class="num mono">${Math.round(p.aos_az)}→${Math.round(p.los_az)}</td>` +
      `<td class="num">${p.magnitude == null ? '—' : p.magnitude.toFixed(1)}` +
      `${p.magnitude != null && p.magnitude_est ? ' <span class="badge est">est</span>' : ''}</td>` +
      `<td class="${vis.cls}" title="${vis.title}">${vis.text}</td>` +
      `<td class="num ${tleAgeClass(age)}">${age == null ? '—' : age.toFixed(1) + 'd'}</td>`;
    tr.addEventListener('click', () => selectByNorad(p.norad_id));
    frag.appendChild(tr);
  }
  dom.passBody.replaceChildren(frag);
}

document.querySelectorAll('#passTable th[data-sort]').forEach((th) => {
  th.addEventListener('click', () => {
    const key = th.dataset.sort;
    state.sortDir = state.sortKey === key ? -state.sortDir : 1;
    state.sortKey = key;
    renderPassTable();
  });
});

// --------------------------------------------------------------- controls

dom.passHours.addEventListener('change', () => {
  state.passHours = +dom.passHours.value; refreshPasses();
});
dom.passMinEl.addEventListener('change', () => {
  state.passMinEl = +dom.passMinEl.value; refreshPasses();
});
dom.passMaxMag.addEventListener('change', () => {
  state.maxMagnitude = dom.passMaxMag.value === '' ? null : +dom.passMaxMag.value;
  refreshPasses();
});
dom.btnVisible.addEventListener('click', () => {
  state.visibleOnly = !state.visibleOnly;
  dom.btnVisible.setAttribute('aria-pressed', String(state.visibleOnly));
  refreshPasses();
});
dom.btnSelOnly.addEventListener('click', () => {
  state.selectionOnly = !state.selectionOnly;
  dom.btnSelOnly.setAttribute('aria-pressed', String(state.selectionOnly));
  renderPassTable();
});

dom.btnRed.addEventListener('click', () => {
  state.redMode = !state.redMode;
  document.documentElement.dataset.red = state.redMode ? '1' : '0';
  dom.btnRed.setAttribute('aria-pressed', String(state.redMode));
  const p = state.redMode ? RED_PALETTE : PALETTE;
  map.setPalette(p); sky.setPalette(p); timeline.setPalette(p);
  globe.setRedMode(state.redMode);
  localStorage.setItem('apogee.red', state.redMode ? '1' : '0');
});

/*
 * Export the sky dome as a PNG.
 *
 * The caption is part of the image on purpose. A sky plot with no timestamp,
 * no site and no idea how old the elements were is an attractive picture that
 * cannot be checked against anything later.
 */
el('btnPng').addEventListener('click', () => {
  const src = dom.sky;
  const pad = 16, header = 58;
  const out = document.createElement('canvas');
  out.width = src.width + pad * 2;
  out.height = src.height + header + pad;
  const ctx = out.getContext('2d');
  const P = state.redMode ? RED_PALETTE : PALETTE;

  ctx.fillStyle = P.void;
  ctx.fillRect(0, 0, out.width, out.height);
  ctx.drawImage(src, pad, header);

  const o = state.observer;
  ctx.fillStyle = P.text;
  ctx.font = '600 15px ui-monospace, monospace';
  ctx.fillText('APOGEE — sky dome', pad, 24);
  ctx.fillStyle = P.muted;
  ctx.font = '11px ui-monospace, monospace';
  ctx.fillText(
    `${new Date(nowMs()).toISOString().replace('T', ' ').slice(0, 19)} UTC   `
    + `${o.lat_deg.toFixed(4)}°, ${o.lon_deg.toFixed(4)}°, ${o.alt_m} m   `
    + `${state.frame ? state.frame.visible : 0} objects above horizon`, pad, 42);
  ctx.fillText('Positions from SGP4; accuracy degrades with TLE age.',
    pad, out.height - 4);

  out.toBlob((blob) => {
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `apogee-sky-${new Date(nowMs()).toISOString().slice(0, 19)
      .replace(/[:T]/g, '')}.png`;
    a.click();
    URL.revokeObjectURL(url);
    toast('Sky view saved');
  }, 'image/png');
});

dom.btnRotate.addEventListener('click', () => {
  globe.autoRotate = !globe.autoRotate;
  dom.btnRotate.setAttribute('aria-pressed', String(globe.autoRotate));
});

// ---------------------------------------------------------------- debris

const debrisPanel = new DebrisPanel({
  panel: dom.debrisPanel,
  body: dom.debrisBody,
  subtitle: dom.debrisSub,
  onSelect: (norad) => selectByNorad(norad),
  getSelection: () => (state.selectionNorad == null ? null
    : { norad: state.selectionNorad, name: selectionName() }),
  toast,
});

dom.btnDebris.addEventListener('click', () => debrisPanel.show());
dom.debrisClose.addEventListener('click', () => debrisPanel.hide());
// Click the backdrop, not the sheet, to dismiss.
dom.debrisPanel.addEventListener('click', (e) => {
  if (e.target === dom.debrisPanel) debrisPanel.hide();
});
window.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && debrisPanel.open) debrisPanel.hide();
});

dom.tabGlobe.addEventListener('click', () => setView('globe'));
dom.tabMap.addEventListener('click', () => setView('map'));

function setView(v) {
  state.view = v;
  dom.globe.classList.toggle('hidden', v !== 'globe');
  dom.map.classList.toggle('hidden', v !== 'map');
  dom.tabGlobe.setAttribute('aria-pressed', String(v === 'globe'));
  dom.tabMap.setAttribute('aria-pressed', String(v === 'map'));
  if (v === 'globe') globe.resize();
}

dom.btnObserver.addEventListener('click', async () => {
  const o = state.observer;
  const lat = prompt('Observer latitude (degrees, north positive):', o.lat_deg);
  if (lat === null) return;
  const lon = prompt('Observer longitude (degrees, east positive):', o.lon_deg);
  if (lon === null) return;
  const alt = prompt('Altitude above sea level (metres):', o.alt_m ?? 0);
  if (alt === null) return;
  try {
    const saved = await fetch('/api/observers', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        id: o.id, name: o.name, lat_deg: +lat, lon_deg: +lon, alt_m: +alt,
      }),
    }).then((r) => { if (!r.ok) throw new Error('rejected'); return r.json(); });
    setObserver(saved);
    toast('Observer moved — recomputing passes');
    setTimeout(refreshPasses, 1500);
  } catch (e) {
    toast('Could not save that position — check the values');
  }
});

// Restore the dark-adapted preference before first paint of the canvases.
if (localStorage.getItem('apogee.red') === '1') dom.btnRed.click();

// Recompute computed facets and list elevations as frames arrive, but not on
// every frame -- the list only needs to feel live, not be frame-accurate.
setInterval(() => {
  if (state.frame) renderList();
  if ([...state.facets].some((k) => k === 'now' || k === 'lit')) applyFilter();
}, 2000);
setInterval(refreshPasses, 120000);

resizeAll();
requestAnimationFrame(renderLoop);
boot().catch((e) => {
  console.error(e);
  toast('Failed to load the catalogue — is the station running?');
});
