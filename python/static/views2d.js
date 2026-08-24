/*
 * APOGEE canvas views: world map, sky dome, pass timeline.
 *
 * All three are plain canvas 2D. There is no DOM element per satellite
 * anywhere -- at 13,000 objects that approach dies long before it draws.
 */

const DEG = Math.PI / 180;
const EARTH_RADIUS_KM = 6378.137;

export const PALETTE = {
  void: '#000000', panel: '#07090C', raised: '#12161B', line: '#1E252C',
  text: '#DDE4EA', muted: '#68737D',
  leo: '#FFA23A', meo: '#4FD1E0', geo: '#B98BFF', heo: '#FF5FA2',
  decaying: '#FF3B30', sunlit: '#FFF3D6', eclipsed: '#2B3138',
  // The daylit hemisphere needs a base tone to sit on. Shading night with a
  // near-black wash over a black page is invisible -- the terminator has to
  // be a contrast between two tones, not a darkening of nothing.
  dayFill: '#0A1017', nightFill: 'rgba(0,0,0,0.82)',
};

export const RED_PALETTE = {
  void: '#000000', panel: '#060202', raised: '#150606', line: '#3A0F0C',
  text: '#FF6A5E', muted: '#7A231C',
  leo: '#FF4438', meo: '#C4332B', geo: '#E0483C', heo: '#FF5A4C',
  decaying: '#FF3B30', sunlit: '#FF8577', eclipsed: '#2A0A08',
  dayFill: '#180605', nightFill: 'rgba(0,0,0,0.82)',
};

const REGIME_KEYS = ['leo', 'meo', 'geo', 'heo', 'muted'];
const F_OK = 1, F_SUNLIT = 2, F_ABOVE = 4;

/** Size a canvas to its CSS box at device pixel ratio. Returns the 2D context. */
function fit(canvas) {
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  const w = Math.max(1, canvas.clientWidth);
  const h = Math.max(1, canvas.clientHeight);
  if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
  }
  const ctx = canvas.getContext('2d');
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  return { ctx, w, h };
}

// ===========================================================================
//  World map -- equirectangular
// ===========================================================================

export class WorldMap {
  constructor(canvas) {
    this.canvas = canvas;
    this.coastline = null;
    this.palette = PALETTE;
    this.showAll = true;
    this.onPick = null;
    canvas.addEventListener('click', (e) => this._handleClick(e));
  }

  setCoastline(polylines) { this.coastline = polylines; }
  setPalette(p) { this.palette = p; }

  _project(lat, lon, w, h) {
    return [(lon + 180) / 360 * w, (90 - lat) / 180 * h];
  }

  _handleClick(e) {
    // Read the frame live rather than from a snapshot taken during draw().
    // Worker frames arrive on transferred buffers that are handed back for
    // reuse, so a frame captured one render ago may already be detached --
    // which would make picking silently stop working.
    const frame = this.state?.frame;
    if (!this.onPick || !frame || !frame.flags.length) return;
    const rect = this.canvas.getBoundingClientRect();
    const w = rect.width, h = rect.height;
    const lon = ((e.clientX - rect.left) / w) * 360 - 180;
    const lat = 90 - ((e.clientY - rect.top) / h) * 180;
    // Nearest drawn object within a few degrees.
    const { lla, flags } = frame;
    let best = -1, bestD = 36;
    for (let i = 0; i < flags.length; i++) {
      if (!(flags[i] & F_OK)) continue;
      if (this.state.mask && !this.state.mask[i]) continue;
      const dLat = lla[i * 3] - lat;
      let dLon = lla[i * 3 + 1] - lon;
      if (dLon > 180) dLon -= 360; else if (dLon < -180) dLon += 360;
      const d = dLat * dLat + dLon * dLon;
      if (d < bestD) { bestD = d; best = i; }
    }
    if (best >= 0) this.onPick(best);
  }

  draw(state) {
    const { ctx, w, h } = fit(this.canvas);
    const P = this.palette;
    this.state = state;

    // Fill with the daylit tone first; the night polygon is then drawn as a
    // genuine darkening on top of it.
    ctx.fillStyle = state.frame ? P.dayFill : P.void;
    ctx.fillRect(0, 0, w, h);

    if (state.frame) this._drawNight(ctx, w, h, state.frame.sunEcef, state.frame.gmst);
    this._drawGraticule(ctx, w, h);
    this._drawCoastline(ctx, w, h);

    if (state.frame) {
      if (state.selectionIndex >= 0 && state.track) {
        this._drawFootprint(ctx, w, h, state);
        this._drawGroundTrack(ctx, w, h, state.track);
      }
      this._drawSatellites(ctx, w, h, state);
    }
    if (state.observer) this._drawObserver(ctx, w, h, state.observer);
  }

  /**
   * Night shading.
   *
   * The terminator is a great circle 90 degrees from the subsolar point, so
   * it is drawn analytically as one polygon rather than by testing every
   * pixel. Closing the polygon at whichever pole is in darkness is what makes
   * the polar day and polar night regions come out right.
   */
  _drawNight(ctx, w, h, sunEcef, gmst) {
    const [sx, sy, sz] = sunEcef;
    const r = Math.hypot(sx, sy, sz);
    const subLat = Math.asin(sz / r) / DEG;
    const subLon = Math.atan2(sy, sx) / DEG;

    ctx.save();
    ctx.beginPath();
    const tanLatS = Math.sin(subLat * DEG);
    const cosLatS = Math.cos(subLat * DEG);
    let started = false;
    for (let lon = -180; lon <= 180; lon += 2) {
      const lat = Math.atan2(-cosLatS * Math.cos((lon - subLon) * DEG), tanLatS) / DEG;
      const [x, y] = this._project(lat, lon, w, h);
      if (!started) { ctx.moveTo(x, y); started = true; } else ctx.lineTo(x, y);
    }
    // Close towards the dark pole: opposite hemisphere to the subsolar point.
    const darkPole = subLat >= 0 ? -90 : 90;
    const [xEnd] = this._project(0, 180, w, h);
    const [, yPole] = this._project(darkPole, 0, w, h);
    ctx.lineTo(xEnd, yPole);
    const [xStart] = this._project(0, -180, w, h);
    ctx.lineTo(xStart, yPole);
    ctx.closePath();
    ctx.fillStyle = this.palette.nightFill;
    ctx.fill();

    // Twilight band: a second, slightly offset terminator at -6 degrees.
    ctx.strokeStyle = this.palette === RED_PALETTE
      ? 'rgba(255,90,76,0.30)' : 'rgba(255,243,214,0.22)';
    ctx.lineWidth = 1;
    ctx.beginPath();
    started = false;
    for (let lon = -180; lon <= 180; lon += 2) {
      const lat = Math.atan2(-cosLatS * Math.cos((lon - subLon) * DEG), tanLatS) / DEG;
      const [x, y] = this._project(lat, lon, w, h);
      if (!started) { ctx.moveTo(x, y); started = true; } else ctx.lineTo(x, y);
    }
    ctx.stroke();

    // The subsolar point itself.
    const [sxp, syp] = this._project(subLat, subLon, w, h);
    ctx.fillStyle = this.palette.sunlit;
    ctx.globalAlpha = 0.8;
    ctx.beginPath(); ctx.arc(sxp, syp, 3, 0, Math.PI * 2); ctx.fill();
    ctx.globalAlpha = 1;
    ctx.restore();
  }

  _drawGraticule(ctx, w, h) {
    ctx.strokeStyle = this.palette.line;
    ctx.lineWidth = 0.5;
    ctx.beginPath();
    for (let lon = -180; lon <= 180; lon += 30) {
      const [x] = this._project(0, lon, w, h);
      ctx.moveTo(x, 0); ctx.lineTo(x, h);
    }
    for (let lat = -60; lat <= 60; lat += 30) {
      const [, y] = this._project(lat, 0, w, h);
      ctx.moveTo(0, y); ctx.lineTo(w, y);
    }
    ctx.stroke();
    // The equator gets its own weight.
    ctx.strokeStyle = this.palette.line;
    ctx.lineWidth = 1;
    ctx.beginPath();
    const [, yEq] = this._project(0, 0, w, h);
    ctx.moveTo(0, yEq); ctx.lineTo(w, yEq);
    ctx.stroke();
  }

  _drawCoastline(ctx, w, h) {
    if (!this.coastline) return;
    ctx.strokeStyle = this.palette === RED_PALETTE ? '#7A231C' : '#3C4A57';
    ctx.lineWidth = 0.7;
    ctx.beginPath();
    for (const flat of this.coastline) {
      let prevX = null;
      for (let i = 0; i < flat.length; i += 2) {
        const [x, y] = this._project(flat[i + 1], flat[i], w, h);
        // Break the stroke rather than slashing a horizontal line across the
        // map when a landmass crosses the antimeridian.
        if (prevX !== null && Math.abs(x - prevX) > w / 2) ctx.moveTo(x, y);
        else if (prevX === null) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
        prevX = x;
      }
    }
    ctx.stroke();
  }

  _drawSatellites(ctx, w, h, state) {
    const { lla, flags } = state.frame;
    const regimes = state.meta.regime;
    const P = this.palette;
    const n = flags.length;

    for (let i = 0; i < n; i++) {
      if (!(flags[i] & F_OK)) continue;
      if (state.mask && !state.mask[i]) continue;
      const [x, y] = this._project(lla[i * 3], lla[i * 3 + 1], w, h);
      const sunlit = (flags[i] & F_SUNLIT) !== 0;
      const above = (flags[i] & F_ABOVE) !== 0;
      ctx.fillStyle = sunlit ? P[REGIME_KEYS[regimes[i]]] : P.eclipsed;
      ctx.globalAlpha = sunlit ? (above ? 1 : 0.75) : 0.55;
      const r = above ? 1.8 : 1.1;
      ctx.fillRect(x - r / 2, y - r / 2, r, r);
    }
    ctx.globalAlpha = 1;

    if (state.selectionIndex >= 0 && (flags[state.selectionIndex] & F_OK)) {
      const i = state.selectionIndex;
      const [x, y] = this._project(lla[i * 3], lla[i * 3 + 1], w, h);
      ctx.strokeStyle = P.text;
      ctx.lineWidth = 1.2;
      ctx.beginPath(); ctx.arc(x, y, 5, 0, Math.PI * 2); ctx.stroke();
      ctx.beginPath();
      ctx.moveTo(x - 9, y); ctx.lineTo(x - 5, y);
      ctx.moveTo(x + 5, y); ctx.lineTo(x + 9, y);
      ctx.moveTo(x, y - 9); ctx.lineTo(x, y - 5);
      ctx.moveTo(x, y + 5); ctx.lineTo(x, y + 9);
      ctx.stroke();
    }
  }

  /**
   * Ground track, split at the antimeridian.
   *
   * The classic bug this avoids is a horizontal line slashing straight across
   * the map every time the track wraps from +180 to -180.
   */
  _drawGroundTrack(ctx, w, h, track) {
    const { lla } = track;
    const n = lla.length / 3;
    ctx.strokeStyle = this.palette.sunlit;
    ctx.globalAlpha = 0.6;
    ctx.lineWidth = 1.2;
    ctx.beginPath();
    let prevLon = null;
    for (let i = 0; i < n; i++) {
      const lat = lla[i * 3], lon = lla[i * 3 + 1];
      const [x, y] = this._project(lat, lon, w, h);
      if (prevLon === null || Math.abs(lon - prevLon) > 180) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
      prevLon = lon;
    }
    ctx.stroke();
    ctx.globalAlpha = 1;
  }

  /** Circle of ground visibility for the selected satellite. */
  _drawFootprint(ctx, w, h, state) {
    const i = state.selectionIndex;
    const { lla } = state.frame;
    const lat0 = lla[i * 3] * DEG, lon0 = lla[i * 3 + 1] * DEG;
    const alt = lla[i * 3 + 2];
    if (!(alt > 0)) return;
    const central = Math.acos(EARTH_RADIUS_KM / (EARTH_RADIUS_KM + alt));

    ctx.strokeStyle = this.palette.meo;
    ctx.globalAlpha = 0.45;
    ctx.lineWidth = 1;
    ctx.beginPath();
    let prevLon = null;
    for (let b = 0; b <= 360; b += 3) {
      const brg = b * DEG;
      const lat = Math.asin(Math.sin(lat0) * Math.cos(central)
        + Math.cos(lat0) * Math.sin(central) * Math.cos(brg));
      const lon = lon0 + Math.atan2(
        Math.sin(brg) * Math.sin(central) * Math.cos(lat0),
        Math.cos(central) - Math.sin(lat0) * Math.sin(lat));
      let lonDeg = ((lon / DEG + 540) % 360) - 180;
      const [x, y] = this._project(lat / DEG, lonDeg, w, h);
      if (prevLon === null || Math.abs(lonDeg - prevLon) > 180) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
      prevLon = lonDeg;
    }
    ctx.stroke();
    ctx.globalAlpha = 1;
  }

  _drawObserver(ctx, w, h, obs) {
    const [x, y] = this._project(obs.lat, obs.lon, w, h);
    ctx.strokeStyle = this.palette.meo;
    ctx.lineWidth = 1.4;
    ctx.beginPath();
    ctx.moveTo(x - 5, y); ctx.lineTo(x + 5, y);
    ctx.moveTo(x, y - 5); ctx.lineTo(x, y + 5);
    ctx.stroke();
  }
}

// ===========================================================================
//  Sky dome -- polar az/el plot
// ===========================================================================

export class SkyDome {
  constructor(canvas) {
    this.canvas = canvas;
    this.palette = PALETTE;
    this.onPick = null;
    canvas.addEventListener('click', (e) => this._handleClick(e));
  }

  setPalette(p) { this.palette = p; }

  _geometry(w, h) {
    const cx = w / 2, cy = h / 2;
    const radius = Math.min(w, h) / 2 - 22;
    return { cx, cy, radius };
  }

  /** Az/el to screen. North up, east right, zenith at the centre. */
  _project(az, el, g) {
    const r = g.radius * (1 - Math.max(0, Math.min(90, el)) / 90);
    const a = az * DEG;
    return [g.cx + r * Math.sin(a), g.cy - r * Math.cos(a)];
  }

  _handleClick(e) {
    // Live frame, not a snapshot -- see the note in WorldMap._handleClick.
    const frame = this.state?.frame;
    if (!this.onPick || !frame || !frame.flags.length) return;
    const rect = this.canvas.getBoundingClientRect();
    const g = this._geometry(rect.width, rect.height);
    const px = e.clientX - rect.left, py = e.clientY - rect.top;
    const { look, flags } = frame;
    let best = -1, bestD = 196;
    for (let i = 0; i < flags.length; i++) {
      if (!(flags[i] & F_ABOVE)) continue;
      if (this.state.mask && !this.state.mask[i]) continue;
      const [x, y] = this._project(look[i * 3], look[i * 3 + 1], g);
      const d = (x - px) ** 2 + (y - py) ** 2;
      if (d < bestD) { bestD = d; best = i; }
    }
    if (best >= 0) this.onPick(best);
  }

  draw(state) {
    const { ctx, w, h } = fit(this.canvas);
    const P = this.palette;
    const g = this._geometry(w, h);
    this.state = state;

    ctx.fillStyle = P.void;
    ctx.fillRect(0, 0, w, h);

    // Elevation rings at 30 and 60 degrees, plus the horizon.
    ctx.strokeStyle = P.line;
    ctx.lineWidth = 1;
    for (const el of [0, 30, 60]) {
      ctx.beginPath();
      ctx.arc(g.cx, g.cy, g.radius * (1 - el / 90), 0, Math.PI * 2);
      ctx.stroke();
    }
    // Cardinal spokes.
    ctx.beginPath();
    for (let az = 0; az < 360; az += 45) {
      const [x, y] = this._project(az, 0, g);
      ctx.moveTo(g.cx, g.cy); ctx.lineTo(x, y);
    }
    ctx.stroke();

    ctx.fillStyle = P.muted;
    ctx.font = '600 10px ui-monospace, "JetBrains Mono", monospace';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    for (const [az, label] of [[0, 'N'], [90, 'E'], [180, 'S'], [270, 'W']]) {
      const [x, y] = this._project(az, -7, g);
      ctx.fillText(label, x, y);
    }
    ctx.fillStyle = P.muted;
    ctx.font = '9px ui-monospace, "JetBrains Mono", monospace';
    ctx.fillText('60', g.cx, g.cy - g.radius * (1 - 60 / 90) - 6);
    ctx.fillText('30', g.cx, g.cy - g.radius * (1 - 30 / 90) - 6);

    if (!state.frame) return;

    // The pass arc for the selection, with a direction-of-motion arrow.
    if (state.passArc) this._drawArc(ctx, g, state.passArc);

    const { look, flags } = state.frame;
    const regimes = state.meta.regime;
    for (let i = 0; i < flags.length; i++) {
      if (!(flags[i] & F_ABOVE)) continue;
      if (state.mask && !state.mask[i]) continue;
      const [x, y] = this._project(look[i * 3], look[i * 3 + 1], g);
      const sunlit = (flags[i] & F_SUNLIT) !== 0;
      ctx.fillStyle = sunlit ? P[REGIME_KEYS[regimes[i]]] : P.eclipsed;
      ctx.globalAlpha = sunlit ? 1 : 0.6;
      ctx.beginPath();
      ctx.arc(x, y, sunlit ? 2.6 : 1.8, 0, Math.PI * 2);
      ctx.fill();
    }
    ctx.globalAlpha = 1;

    if (state.selectionIndex >= 0 && (flags[state.selectionIndex] & F_ABOVE)) {
      const i = state.selectionIndex;
      const [x, y] = this._project(look[i * 3], look[i * 3 + 1], g);
      ctx.strokeStyle = P.text;
      ctx.lineWidth = 1.4;
      ctx.beginPath(); ctx.arc(x, y, 7, 0, Math.PI * 2); ctx.stroke();
      ctx.fillStyle = P.text;
      ctx.font = '10px ui-monospace, "JetBrains Mono", monospace';
      ctx.textAlign = 'left';
      ctx.fillText(state.selectionName || '', x + 10, y);
    }
  }

  _drawArc(ctx, g, arc) {
    const n = arc.length / 2;
    ctx.strokeStyle = this.palette.sunlit;
    ctx.globalAlpha = 0.55;
    ctx.lineWidth = 1.4;
    ctx.beginPath();
    let started = false;
    for (let i = 0; i < n; i++) {
      const el = arc[i * 2 + 1];
      if (el < 0) { started = false; continue; }
      const [x, y] = this._project(arc[i * 2], el, g);
      if (!started) { ctx.moveTo(x, y); started = true; } else ctx.lineTo(x, y);
    }
    ctx.stroke();

    // Direction of motion: an arrowhead two thirds of the way along.
    const i0 = Math.floor(n * 0.62), i1 = Math.min(n - 1, i0 + 2);
    if (arc[i0 * 2 + 1] > 0 && arc[i1 * 2 + 1] > 0) {
      const [x0, y0] = this._project(arc[i0 * 2], arc[i0 * 2 + 1], g);
      const [x1, y1] = this._project(arc[i1 * 2], arc[i1 * 2 + 1], g);
      const a = Math.atan2(y1 - y0, x1 - x0);
      ctx.globalAlpha = 0.9;
      ctx.fillStyle = this.palette.sunlit;
      ctx.beginPath();
      ctx.moveTo(x1, y1);
      ctx.lineTo(x1 - 7 * Math.cos(a - 0.4), y1 - 7 * Math.sin(a - 0.4));
      ctx.lineTo(x1 - 7 * Math.cos(a + 0.4), y1 - 7 * Math.sin(a + 0.4));
      ctx.closePath(); ctx.fill();
    }
    ctx.globalAlpha = 1;
  }
}

// ===========================================================================
//  Pass timeline -- Gantt
// ===========================================================================

export class PassTimeline {
  constructor(canvas) {
    this.canvas = canvas;
    this.palette = PALETTE;
    this.passes = [];
    this.hours = 24;
    this.onPick = null;
    canvas.addEventListener('click', (e) => this._handleClick(e));
  }

  setPalette(p) { this.palette = p; }
  setPasses(passes, hours) { this.passes = passes || []; this.hours = hours || 24; }

  _handleClick(e) {
    if (!this.onPick || !this._rows) return;
    const rect = this.canvas.getBoundingClientRect();
    const y = e.clientY - rect.top;
    const row = Math.floor((y - 18) / 13);
    if (row >= 0 && row < this._rows.length) this.onPick(this._rows[row]);
  }

  draw(nowMs) {
    const { ctx, w, h } = fit(this.canvas);
    const P = this.palette;
    ctx.fillStyle = P.void;
    ctx.fillRect(0, 0, w, h);

    const t0 = nowMs;
    const t1 = nowMs + this.hours * 3600000;
    const left = 96;
    const plotW = w - left - 8;
    const xOf = (ms) => left + ((ms - t0) / (t1 - t0)) * plotW;

    // Hour grid.
    ctx.strokeStyle = P.line;
    ctx.lineWidth = 0.5;
    ctx.fillStyle = P.muted;
    ctx.font = '9px ui-monospace, "JetBrains Mono", monospace';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';
    const stepH = this.hours <= 12 ? 2 : this.hours <= 30 ? 4 : 12;
    const first = new Date(t0);
    first.setUTCMinutes(0, 0, 0);
    for (let t = first.getTime(); t <= t1; t += stepH * 3600000) {
      if (t < t0) continue;
      const x = xOf(t);
      ctx.beginPath(); ctx.moveTo(x, 14); ctx.lineTo(x, h); ctx.stroke();
      ctx.fillText(new Date(t).toISOString().slice(11, 16), x, 2);
    }

    const rows = this.passes.slice(0, Math.floor((h - 20) / 13));
    this._rows = rows;
    ctx.textBaseline = 'middle';

    rows.forEach((p, i) => {
      const y = 18 + i * 13 + 6;
      const aos = Date.parse(p.aos_utc);
      const los = Date.parse(p.los_utc);
      const x0 = Math.max(left, xOf(aos));
      const x1 = Math.min(left + plotW, xOf(los));

      ctx.fillStyle = P.muted;
      ctx.textAlign = 'left';
      ctx.font = '10px ui-monospace, "JetBrains Mono", monospace';
      const name = (p.name || '').slice(0, 14);
      ctx.fillText(name, 4, y);

      if (x1 <= left || x0 >= left + plotW) return;
      // Bar height encodes maximum elevation; colour encodes observability.
      const barH = 3 + (p.max_elevation_deg / 90) * 6;
      ctx.fillStyle = p.illuminated ? P.sunlit : P.eclipsed;
      ctx.globalAlpha = p.illuminated ? 0.95 : 0.7;
      ctx.fillRect(x0, y - barH / 2, Math.max(2, x1 - x0), barH);
      ctx.globalAlpha = 1;
    });

    // "Now" marker.
    ctx.strokeStyle = P.decaying;
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(xOf(nowMs), 14); ctx.lineTo(xOf(nowMs), h);
    ctx.stroke();
  }
}
