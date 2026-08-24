/*
 * Debris view.
 *
 * Four questions, in the order people actually ask them:
 *
 *   1. How much is up there, and how much of it can this station see?
 *   2. Which breakups produced it?
 *   3. Where is it, by altitude?
 *   4. What is coming down, and what is going to pass close to my object?
 *
 * The first is deliberately split into "catalogued" and "tracked". They are
 * different populations -- see catalog/debris.py -- and showing only one of
 * them would either understate the problem or claim a coverage this station
 * does not have.
 *
 * Nothing here propagates anything. The summary is served pre-aggregated, and
 * conjunction screening runs on the station because it needs the full
 * catalogue and a proper filter chain, not because the browser could not do
 * the arithmetic.
 */

const CLASS_COLOURS = { debris: 'deb', 'rocket-body': 'rb', payload: 'pay' };

export class DebrisPanel {
  /**
   * @param {object} deps
   * @param {HTMLElement} deps.panel      the overlay element
   * @param {HTMLElement} deps.body       where sections are rendered
   * @param {HTMLElement} deps.subtitle   the header line
   * @param {function} deps.onSelect      called with a NORAD id to select it
   * @param {function} deps.getSelection  () => ({ norad, name }) or null
   * @param {function} deps.toast
   */
  constructor({ panel, body, subtitle, onSelect, getSelection, toast }) {
    this.panel = panel;
    this.body = body;
    this.subtitle = subtitle;
    this.onSelect = onSelect;
    this.getSelection = getSelection;
    this.toast = toast;
    this.summary = null;
    this.open = false;
  }

  async show() {
    this.panel.classList.remove('hidden');
    this.open = true;
    // Refetch on every open: the catalogue refreshes every eight hours and a
    // tab left open overnight would otherwise show yesterday's population.
    try {
      this.summary = await fetch('/api/debris/summary').then((r) => r.json());
    } catch (e) {
      this.body.innerHTML = section('Debris',
        '<div class="warnbox">Could not reach the station.</div>');
      return;
    }
    this.render();
  }

  hide() {
    this.panel.classList.add('hidden');
    this.open = false;
  }

  render() {
    const d = this.summary;
    const cat = d.catalogued;
    const tracked = d.tracked;

    this.subtitle.textContent =
      `${num(cat.debris.in_orbit)} catalogued in orbit · `
      + `${num(tracked.debris)} tracked here`;

    const parts = [];

    // --- population ------------------------------------------------------
    parts.push(section('Population', `
      <div class="dgrid">
        ${stat('Debris in orbit', num(cat.debris.in_orbit), 'SATCAT, not decayed')}
        ${stat('Debris reentered', num(cat.debris.decayed), 'no longer in orbit')}
        ${stat('Rocket bodies', num(byType(cat, 'ROCKET BODY').in_orbit), 'in orbit')}
        ${stat('Payloads', num(byType(cat, 'PAYLOAD').in_orbit), 'in orbit')}
        ${stat('Tracked here', num(tracked.total), 'current elements held')}
        ${stat('Of which debris', num(tracked.debris),
    tracked.total ? pct(tracked.debris, tracked.total) : '—')}
      </div>
      <div class="note">${escapeHtml(d.coverage_note)}</div>
      ${d.include_debris_groups ? '' :
    '<div class="warnbox" style="margin-top:8px">Debris groups are not being '
    + 'fetched. Set <span class="mono">APOGEE_INCLUDE_DEBRIS=1</span> and '
    + 'restart to track the four catalogued breakup clouds. It roughly '
    + 'triples propagation cost.</div>'}`));

    // --- breakup events --------------------------------------------------
    const eventRows = d.events.map((e) => `
      <tr data-event="${escapeHtml(e.key)}">
        <td>${escapeHtml(e.name)}</td>
        <td class="mono">${escapeHtml(e.date)}</td>
        <td>${escapeHtml(e.cause)}</td>
        <td class="num mono">${e.altitude_km} km</td>
        <td class="num mono">${num(e.fragments_catalogued)}</td>
        <td class="num mono">${num(e.tracked)}</td>
        <td class="num mono">${e.perigee_km_median == null ? '—'
    : e.perigee_km_median + ' km'}</td>
      </tr>`).join('');
    parts.push(section('Breakup events', `
      <table style="width:100%"><thead><tr>
        <th>Object</th><th>Date</th><th>Cause</th>
        <th class="num">Altitude</th><th class="num">Fragments</th>
        <th class="num">Tracked</th><th class="num">Median perigee</th>
      </tr></thead><tbody>${eventRows}</tbody></table>
      <div class="note">“Fragments” is the historical catalogued count for the
        event and is context, not a measurement. “Tracked” is how many of them
        this station currently holds elements for; the gap is fragments that
        have since decayed plus groups not being fetched.</div>`));

    // --- altitude shells -------------------------------------------------
    const sh = d.shells;
    parts.push(section('Altitude shells',
      shellChart(sh.bins)
      + `<div class="legend">
           <span><i class="deb" style="background:var(--decaying)"></i>debris</span>
           <span><i class="rb" style="background:var(--leo)"></i>rocket bodies</span>
           <span><i class="pay" style="background:var(--meo)"></i>payloads</span>
         </div>
         <div class="note">Binned on <em>perigee</em> in ${sh.shell_km} km
           shells, not on mean altitude: a fragment does its decaying, and its
           damage, at perigee. ${num(sh.excluded_above_ceiling)} objects reach
           above ${num(sh.ceiling_km)} km and are excluded — a transfer orbit
           passing through 300 km is not a resident of that shell.</div>`));

    // --- reentry watch ---------------------------------------------------
    const watch = d.reentry_watch || [];
    parts.push(section('Reentry watch', watch.length ? `
      <table style="width:100%"><thead><tr>
        <th>Object</th><th class="num">Perigee</th><th class="num">Apogee</th>
        <th class="num">Est. reentry</th><th>Verdict</th><th>Basis</th>
      </tr></thead><tbody>${watch.map((o) => `
        <tr data-norad="${o.norad_id}">
          <td>${escapeHtml(o.name || o.norad_id)}</td>
          <td class="num mono">${fmt(o.perigee_km, 0)} km</td>
          <td class="num mono">${fmt(o.apogee_km, 0)} km</td>
          <td class="num mono">${o.decay.days_to_reentry == null ? '—'
    : o.decay.days_to_reentry.toFixed(0) + ' d'}</td>
          <td class="verdict ${o.decay.verdict}">${o.decay.verdict}</td>
          <td class="note" style="margin:0">${escapeHtml(o.decay.basis || '—')}</td>
        </tr>`).join('')}</tbody></table>
      <div class="note">Extrapolated linearly from the measured change in mean
        motion between the last two element sets. Drag accelerates as the orbit
        drops, so every figure here is an upper bound.</div>`
      : '<div class="note">Nothing tracked is below the reentry perigee '
        + 'threshold right now.</div>'));

    // --- conjunction screening -------------------------------------------
    const sel = this.getSelection();
    parts.push(section('Close-approach screening', `
      <div class="footbar" style="padding-left:0;border:0">
        <span class="label">Target</span>
        <span class="mono" id="cjTarget">${sel
    ? escapeHtml(sel.name) + ' (' + sel.norad + ')'
    : 'select a satellite first'}</span>
        <label class="label">Window
          <select id="cjHours">
            <option value="6">6 h</option>
            <option value="24" selected>24 h</option>
            <option value="48">48 h</option>
          </select></label>
        <label class="label">Within
          <select id="cjKm">
            <option value="5">5 km</option>
            <option value="10" selected>10 km</option>
            <option value="25">25 km</option>
            <option value="50">50 km</option>
          </select></label>
        <label class="label">Against
          <select id="cjPop">
            <option value="all" selected>everything tracked</option>
            <option value="debris">debris only</option>
          </select></label>
        <button id="cjRun" ${sel ? '' : 'disabled'}>Screen</button>
      </div>
      <div class="warnbox">This is geometry over TLEs, not a conjunction
        assessment. SGP4 position error is kilometres and TLEs carry no
        covariance, so a 2 km miss here is consistent with anything from a
        direct hit to a comfortable clearance. Operators screen against the
        owner/operator catalogue with covariance and get a probability of
        collision; this cannot.</div>
      <div id="cjResult"></div>`));

    this.body.innerHTML = parts.join('');
    this.wire();
  }

  wire() {
    for (const tr of this.body.querySelectorAll('tr[data-norad]')) {
      tr.style.cursor = 'pointer';
      tr.addEventListener('click', () => {
        this.onSelect(Number(tr.dataset.norad));
        this.hide();
      });
    }
    const run = this.body.querySelector('#cjRun');
    if (run) run.addEventListener('click', () => this.screen());
  }

  async screen() {
    const sel = this.getSelection();
    if (!sel) return;
    const out = this.body.querySelector('#cjResult');
    const hours = this.body.querySelector('#cjHours').value;
    const km = this.body.querySelector('#cjKm').value;
    const pop = this.body.querySelector('#cjPop').value;
    out.innerHTML = '<div class="note">Screening… the station is propagating '
      + 'every shell-overlapping object over the window.</div>';

    let data;
    try {
      data = await fetch(`/api/debris/conjunctions?norad_id=${sel.norad}`
        + `&hours=${hours}&threshold_km=${km}&population=${pop}&limit=50`)
        .then((r) => r.json());
    } catch (e) {
      out.innerHTML = '<div class="warnbox">Screening failed — station '
        + 'unreachable.</div>';
      return;
    }
    if (data.detail) {
      out.innerHTML = `<div class="warnbox">${escapeHtml(data.detail)}</div>`;
      return;
    }

    const r = data.report;
    const f = r.filter || {};
    const head = `<div class="note">
      ${num(f.considered)} objects considered · ${num(f.overlapping)} share the
      target's shell · ${num(r.candidates_propagated)} propagated ·
      ${r.elapsed_s} s${f.dropped ? ` · <span class="verdict weeks">${num(f.dropped)}
      dropped at the candidate ceiling, so the neighbourhood is understated</span>`
    : ''}${r.co_orbital ? ` · ${num(r.co_orbital)} co-orbital` : ''}.
      Target TLE is ${fmt(data.target.tle_age_days, 1)} days old.</div>`;

    if (!data.approaches.length) {
      out.innerHTML = head + '<div class="note">No approach within '
        + `${r.threshold_km} km in the next ${hours} hours.</div>`;
      return;
    }
    out.innerHTML = head + `
      <table style="width:100%"><thead><tr>
        <th>Object</th><th>TCA UTC</th><th class="num">Miss</th>
        <th class="num">Rel. speed</th><th class="num">Altitude</th>
        <th>Kind</th><th class="num">TLE epoch</th>
      </tr></thead><tbody>${data.approaches.map((a) => `
        <tr data-norad="${a.norad_id}">
          <td>${escapeHtml(a.name || a.norad_id)}</td>
          <td class="mono">${a.tca_utc.slice(5, 19).replace('T', ' ')}</td>
          <td class="num mono ${a.miss_distance_km < 5 && !a.co_orbital
    ? 'verdict imminent' : ''}">${a.miss_distance_km.toFixed(2)} km</td>
          <td class="num mono">${a.relative_speed_kms.toFixed(2)} km/s</td>
          <td class="num mono">${fmt(a.altitude_km, 0)} km</td>
          <td>${a.co_orbital
    ? '<span class="badge est" title="Within the threshold for essentially '
      + 'the whole window — flying in formation, not approaching">co-orbital</span>'
    : 'transit'}</td>
          <td class="num mono">${escapeHtml((a.epoch_utc || '').slice(0, 10))}</td>
        </tr>`).join('')}</tbody></table>
      <div class="note">“Co-orbital” means the pair stayed inside the threshold
        for essentially the whole window — a docked module or a shared
        deployment, not an approach.</div>`;
    this.wire();
  }
}

// ------------------------------------------------------------------ render

function shellChart(shells) {
  if (!shells || !shells.length) {
    return '<div class="note">No objects with a usable perigee.</div>';
  }
  const max = Math.max(...shells.map((s) => s.total)) || 1;
  const rows = shells.map((s) => {
    // Stacked proportions within the bar, widest class first so the segments
    // read left to right without gaps.
    let left = 0;
    const segments = ['debris', 'rocket-body', 'payload'].map((cls) => {
      const n = s[cls] || 0;
      if (!n) return '';
      const w = (n / max) * 100;
      const seg = `<span class="${CLASS_COLOURS[cls]}" style="left:${left}%;`
        + `width:${w}%" title="${n} ${cls} at ${s.altitude_km}-`
        + `${s.altitude_km + s.width_km} km"></span>`;
      left += w;
      return seg;
    }).join('');
    return `<span class="alt">${s.altitude_km}</span>
            <span class="bar">${segments}</span>
            <span class="n">${num(s.total)}</span>`;
  }).join('');
  return `<div class="shells">
    <span class="label">km</span><span class="label">objects by class</span>
    <span class="label" style="text-align:right">n</span>${rows}</div>`;
}

function section(title, html) {
  return `<div class="section"><div class="label">${title}</div>${html}</div>`;
}

function stat(key, value, sub) {
  return `<div class="stat"><div class="k">${escapeHtml(key)}</div>
    <div class="v">${value}</div>
    <div class="k" style="letter-spacing:0.04em">${escapeHtml(sub)}</div></div>`;
}

function byType(census, name) {
  return census.by_type[name] || { in_orbit: 0, decayed: 0, total: 0 };
}

function num(v) { return v == null ? '—' : Number(v).toLocaleString(); }
function fmt(v, dp) { return v == null ? '—' : Number(v).toFixed(dp); }
function pct(a, b) { return `${((a / b) * 100).toFixed(1)}% of tracked`; }

function escapeHtml(s) {
  return String(s == null ? '' : s).replace(/[&<>"]/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
}
