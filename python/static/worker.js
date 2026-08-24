/*
 * APOGEE propagation worker.
 *
 * Owns SGP4 for the entire catalogue. The main thread never propagates
 * anything, so rendering stays at 60 fps regardless of how many objects are
 * loaded.
 *
 * Measured throughput: ~0.75 us per satellite once V8 has warmed up, so
 * 13,000 objects cost about 10 ms per tick. At the default 10 Hz that is a
 * 10% duty cycle, leaving plenty of headroom on a phone.
 *
 * Three deliberate choices:
 *
 *   1. `satellite.sgp4(satrec, minutesSinceEpoch)` is called directly rather
 *      than `propagate(satrec, date)`, because the latter allocates a Date per
 *      satellite per tick -- 13,000 short-lived objects at 10 Hz is pure GC
 *      pressure for no benefit.
 *   2. Every coordinate transform is reimplemented here rather than borrowed
 *      from satellite.js, using the same constants and the same IAU-1982 GMST
 *      expression as the Python side. Client and server therefore agree
 *      exactly, and any disagreement is a real bug rather than two libraries
 *      rounding differently.
 *   3. Output buffers are recycled between the worker and the main thread.
 *      A tab left open overnight would otherwise churn ~500 KB of typed
 *      arrays ten times a second.
 */

/* global importScripts, satellite */

importScripts('./vendor/satellite.min.js');

// --- constants, matched to python/astro/propagate.py -----------------------
const WGS84_A = 6378.137;
const WGS84_F = 1.0 / 298.257223563;
const WGS84_B = WGS84_A * (1.0 - WGS84_F);
const WGS84_E2 = WGS84_F * (2.0 - WGS84_F);
const EARTH_ROTATION_RATE = 7.292115146706979e-5;
const AU_KM = 149597870.7;
const SUN_RADIUS_KM = 696000.0;
const DEG = 180.0 / Math.PI;
const RAD = Math.PI / 180.0;

// Flag bits packed into the per-satellite status byte.
const F_OK = 1;        // propagation succeeded
const F_SUNLIT = 2;    // outside Earth's umbra
const F_ABOVE = 4;     // above the observer's horizon
const F_DECAY = 8;     // SGP4 reports the object is re-entering

let satrecs = [];
let count = 0;
let meta = null;

let observer = null;      // {lat, lon, altM, ecef:[x,y,z]}
let timeOffsetMs = 0;     // server clock minus this machine's clock
let rateHz = 10;
let timer = null;

// Recycled transfer buffers, handed back by the main thread after each frame.
const pool = [];

// Rolling cost measurement, reported to the UI so the achieved rate is
// visible rather than assumed.
let lastCostMs = 0;
let smoothedCostMs = 0;

// --- time ------------------------------------------------------------------

function serverNowMs() {
  return Date.now() + timeOffsetMs;
}

/**
 * Minutes from a satellite's own epoch to a given Julian date.
 *
 * satellite.js 5.x stores the whole epoch in `jdsatepoch` and has no
 * `jdsatepochF`; the Python sgp4 module splits it across two fields. Reading
 * the split field unconditionally yields `undefined`, and `jd - x - undefined`
 * is NaN -- which does not throw. It propagates into every position, and
 * because every NaN comparison is false it surfaces as "nothing is above the
 * horizon and everything is sunlit" rather than as an error. Support both
 * shapes so a library upgrade cannot reintroduce that silent failure.
 */
function minutesSinceEpoch(rec, jd) {
  return (jd - rec.jdsatepoch - (rec.jdsatepochF || 0)) * 1440.0;
}

function julianDate(unixMs) {
  return unixMs / 86400000.0 + 2440587.5;
}

/** Greenwich Mean Sidereal Time in radians, IAU-1982 -- the frame TEME uses. */
function gmstFromJd(jd) {
  const t = (jd - 2451545.0) / 36525.0;
  let seconds = 67310.54841
    + (876600.0 * 3600.0 + 8640184.812866) * t
    + 0.093104 * t * t
    - 6.2e-6 * t * t * t;
  let degrees = (seconds / 240.0) % 360.0;
  if (degrees < 0) degrees += 360.0;
  return degrees * RAD;
}

// --- solar geometry --------------------------------------------------------

/** Geocentric sun vector in km, mean equinox of date (TEME-compatible). */
function sunVectorTeme(jd) {
  const n = jd - 2451545.0;
  const meanLong = (280.460 + 0.9856474 * n) * RAD;
  const meanAnom = (357.528 + 0.9856003 * n) * RAD;
  const lambda = meanLong + 1.915 * RAD * Math.sin(meanAnom)
    + 0.020 * RAD * Math.sin(2 * meanAnom);
  const eps = (23.439 - 4.0e-7 * n) * RAD;
  const dist = (1.00014 - 0.01671 * Math.cos(meanAnom)
    - 0.00014 * Math.cos(2 * meanAnom)) * AU_KM;
  return [
    dist * Math.cos(lambda),
    dist * Math.cos(eps) * Math.sin(lambda),
    dist * Math.sin(eps) * Math.sin(lambda),
  ];
}

/**
 * Conical Earth shadow, matching astro/illumination.py.
 *
 * The cylindrical approximation is not used: it misclassifies satellites near
 * the terminator, which is exactly where every worthwhile pass happens.
 * Returns true when the satellite is outside the umbra.
 */
function isSunlit(x, y, z, sunX, sunY, sunZ, sunDist) {
  const ux = sunX / sunDist, uy = sunY / sunDist, uz = sunZ / sunDist;
  const alongAntisun = -(x * ux + y * uy + z * uz);
  if (alongAntisun <= 0) return true;            // sunward hemisphere
  const rSq = x * x + y * y + z * z;
  const perp = Math.sqrt(Math.max(rSq - alongAntisun * alongAntisun, 0));
  const alphaUmb = Math.asin((SUN_RADIUS_KM - WGS84_A) / sunDist);
  const xUmb = WGS84_A / Math.sin(alphaUmb);
  const umbRadius = Math.tan(alphaUmb) * (xUmb - alongAntisun);
  return !(umbRadius > 0 && perp <= umbRadius);
}

// --- geometry --------------------------------------------------------------

function observerEcef(latDeg, lonDeg, altM) {
  const lat = latDeg * RAD, lon = lonDeg * RAD, alt = altM / 1000.0;
  const n = WGS84_A / Math.sqrt(1.0 - WGS84_E2 * Math.sin(lat) ** 2);
  return [
    (n + alt) * Math.cos(lat) * Math.cos(lon),
    (n + alt) * Math.cos(lat) * Math.sin(lon),
    (n * (1.0 - WGS84_E2) + alt) * Math.sin(lat),
  ];
}

/** Bowring's method -- identical to the Python implementation. */
function itrfToGeodetic(x, y, z, out) {
  const lon = Math.atan2(y, x);
  const p = Math.hypot(x, y);
  const ep2 = (WGS84_A * WGS84_A - WGS84_B * WGS84_B) / (WGS84_B * WGS84_B);
  const theta = Math.atan2(z * WGS84_A, p * WGS84_B);
  const lat = Math.atan2(
    z + ep2 * WGS84_B * Math.sin(theta) ** 3,
    p - WGS84_E2 * WGS84_A * Math.cos(theta) ** 3);
  const sinLat = Math.sin(lat);
  const n = WGS84_A / Math.sqrt(1.0 - WGS84_E2 * sinLat * sinLat);
  const cosLat = Math.cos(lat);
  const alt = Math.abs(cosLat) < 1e-9
    ? Math.abs(z) - WGS84_B
    : p / cosLat - n;
  out[0] = lat * DEG;
  out[1] = lon * DEG;
  out[2] = alt;
}

// --- catalogue -------------------------------------------------------------

function buildSatrecs(bundle) {
  const t0 = performance.now();
  satrecs = new Array(bundle.count);
  const bad = [];
  for (let i = 0; i < bundle.count; i++) {
    let rec = null;
    try {
      rec = satellite.twoline2satrec(bundle.l1[i], bundle.l2[i]);
      if (rec.error) { bad.push(bundle.ids[i]); rec = null; }
    } catch (e) {
      bad.push(bundle.ids[i]);
      rec = null;
    }
    satrecs[i] = rec;
  }
  count = bundle.count;
  meta = bundle;
  return { ms: performance.now() - t0, rejected: bad.length };
}

// --- output buffers --------------------------------------------------------

function takeBuffers(n) {
  const reused = pool.pop();
  if (reused && reused.ecef.length === n * 3) return reused;
  return {
    ecef: new Float32Array(n * 3),   // km, Earth-fixed
    lla: new Float32Array(n * 3),    // lat deg, lon deg, alt km
    look: new Float32Array(n * 3),   // az deg, el deg, range km
    flags: new Uint8Array(n),
  };
}

// --- the tick --------------------------------------------------------------

function tick() {
  if (!count) return;
  const t0 = performance.now();

  const nowMs = serverNowMs();
  const jd = julianDate(nowMs);
  const gmst = gmstFromJd(jd);
  const cosG = Math.cos(gmst), sinG = Math.sin(gmst);

  const sun = sunVectorTeme(jd);
  // Sun in Earth-fixed coordinates, for the terminator and the shadow test.
  const sunEcefX = cosG * sun[0] + sinG * sun[1];
  const sunEcefY = -sinG * sun[0] + cosG * sun[1];
  const sunEcefZ = sun[2];
  const sunDist = Math.hypot(sunEcefX, sunEcefY, sunEcefZ);

  const buf = takeBuffers(count);
  const { ecef, lla, look, flags } = buf;

  let obsX = 0, obsY = 0, obsZ = 0;
  let sinLat = 0, cosLat = 0, sinLon = 0, cosLon = 0;
  if (observer) {
    [obsX, obsY, obsZ] = observer.ecef;
    sinLat = Math.sin(observer.lat * RAD); cosLat = Math.cos(observer.lat * RAD);
    sinLon = Math.sin(observer.lon * RAD); cosLon = Math.cos(observer.lon * RAD);
  }

  const geo = [0, 0, 0];
  let visible = 0;

  for (let i = 0; i < count; i++) {
    const rec = satrecs[i];
    const o3 = i * 3;
    if (!rec) { flags[i] = 0; continue; }

    // Minutes since this satellite's own epoch, computed without allocating
    // a Date. jdsatepochF carries the fractional part separately to keep the
    // sub-second precision that a single f64 JD would lose.
    const pv = satellite.sgp4(rec, minutesSinceEpoch(rec, jd));
    if (!pv || !pv.position || rec.error) {
      // error 6 is "satellite has decayed" -- worth showing distinctly.
      flags[i] = rec.error === 6 ? F_DECAY : 0;
      continue;
    }

    const px = pv.position.x, py = pv.position.y, pz = pv.position.z;
    // TEME -> ITRF is a single rotation about Z by GMST.
    const x = cosG * px + sinG * py;
    const y = -sinG * px + cosG * py;
    const z = pz;
    ecef[o3] = x; ecef[o3 + 1] = y; ecef[o3 + 2] = z;

    itrfToGeodetic(x, y, z, geo);
    lla[o3] = geo[0]; lla[o3 + 1] = geo[1]; lla[o3 + 2] = geo[2];

    let f = F_OK;
    if (isSunlit(x, y, z, sunEcefX, sunEcefY, sunEcefZ, sunDist)) f |= F_SUNLIT;

    if (observer) {
      const dx = x - obsX, dy = y - obsY, dz = z - obsZ;
      const range = Math.sqrt(dx * dx + dy * dy + dz * dz);
      const south = sinLat * cosLon * dx + sinLat * sinLon * dy - cosLat * dz;
      const east = -sinLon * dx + cosLon * dy;
      const zenith = cosLat * cosLon * dx + cosLat * sinLon * dy + sinLat * dz;
      const el = Math.asin(Math.max(-1, Math.min(1, zenith / range))) * DEG;
      let az = Math.atan2(east, -south) * DEG;
      if (az < 0) az += 360;
      look[o3] = az; look[o3 + 1] = el; look[o3 + 2] = range;
      if (el > 0) { f |= F_ABOVE; visible++; }
    }
    flags[i] = f;
  }

  lastCostMs = performance.now() - t0;
  smoothedCostMs = smoothedCostMs ? smoothedCostMs * 0.8 + lastCostMs * 0.2 : lastCostMs;

  postMessage({
    type: 'frame',
    timeMs: nowMs,
    gmst,
    sunEcef: [sunEcefX, sunEcefY, sunEcefZ],
    count,
    visible,
    costMs: lastCostMs,
    smoothedCostMs,
    ecef: buf.ecef, lla: buf.lla, look: buf.look, flags: buf.flags,
  }, [buf.ecef.buffer, buf.lla.buffer, buf.look.buffer, buf.flags.buffer]);
}

// --- ground track and orbit for the selection ------------------------------

/**
 * Sample one satellite over a time span.
 *
 * Used for the ground track and the orbit ellipse. Returns Earth-fixed and
 * geodetic samples; the caller decides which it wants.
 */
function sampleTrack(index, spanMinutes, steps) {
  const rec = satrecs[index];
  if (!rec) return null;
  const nowMs = serverNowMs();
  const lla = new Float32Array(steps * 3);
  const ecef = new Float32Array(steps * 3);
  const eci = new Float32Array(steps * 3);
  const geo = [0, 0, 0];

  for (let s = 0; s < steps; s++) {
    const offsetMin = -spanMinutes / 2 + (spanMinutes * s) / (steps - 1);
    const ms = nowMs + offsetMin * 60000;
    const jd = julianDate(ms);
    const gmst = gmstFromJd(jd);
    const pv = satellite.sgp4(rec, minutesSinceEpoch(rec, jd));
    const o3 = s * 3;
    if (!pv || !pv.position) continue;
    const px = pv.position.x, py = pv.position.y, pz = pv.position.z;
    eci[o3] = px; eci[o3 + 1] = py; eci[o3 + 2] = pz;
    const cosG = Math.cos(gmst), sinG = Math.sin(gmst);
    const x = cosG * px + sinG * py;
    const y = -sinG * px + cosG * py;
    ecef[o3] = x; ecef[o3 + 1] = y; ecef[o3 + 2] = pz;
    itrfToGeodetic(x, y, pz, geo);
    lla[o3] = geo[0]; lla[o3 + 1] = geo[1]; lla[o3 + 2] = geo[2];
  }
  return { lla, ecef, eci };
}

/** Az/el for one satellite across a pass, for the sky-dome arc. */
function samplePassArc(index, startMs, endMs, steps) {
  const rec = satrecs[index];
  if (!rec || !observer) return null;
  const arc = new Float32Array(steps * 2);
  const [obsX, obsY, obsZ] = observer.ecef;
  const sinLat = Math.sin(observer.lat * RAD), cosLat = Math.cos(observer.lat * RAD);
  const sinLon = Math.sin(observer.lon * RAD), cosLon = Math.cos(observer.lon * RAD);

  for (let s = 0; s < steps; s++) {
    const ms = startMs + (endMs - startMs) * (s / (steps - 1));
    const jd = julianDate(ms);
    const gmst = gmstFromJd(jd);
    const pv = satellite.sgp4(rec, minutesSinceEpoch(rec, jd));
    if (!pv || !pv.position) continue;
    const cosG = Math.cos(gmst), sinG = Math.sin(gmst);
    const x = cosG * pv.position.x + sinG * pv.position.y;
    const y = -sinG * pv.position.x + cosG * pv.position.y;
    const z = pv.position.z;
    const dx = x - obsX, dy = y - obsY, dz = z - obsZ;
    const range = Math.sqrt(dx * dx + dy * dy + dz * dz);
    const south = sinLat * cosLon * dx + sinLat * sinLon * dy - cosLat * dz;
    const east = -sinLon * dx + cosLon * dy;
    const zenith = cosLat * cosLon * dx + cosLat * sinLon * dy + sinLat * dz;
    let az = Math.atan2(east, -south) * DEG;
    if (az < 0) az += 360;
    arc[s * 2] = az;
    arc[s * 2 + 1] = Math.asin(Math.max(-1, Math.min(1, zenith / range))) * DEG;
  }
  return arc;
}

// --- message plumbing ------------------------------------------------------

function restartTimer() {
  if (timer) clearInterval(timer);
  timer = setInterval(tick, Math.max(20, 1000 / rateHz));
}

onmessage = (ev) => {
  const msg = ev.data;
  switch (msg.type) {
    case 'init': {
      const result = buildSatrecs(msg.bundle);
      postMessage({ type: 'ready', count, ...result });
      tick();
      restartTimer();
      break;
    }
    case 'observer':
      observer = {
        lat: msg.lat, lon: msg.lon, altM: msg.altM,
        ecef: observerEcef(msg.lat, msg.lon, msg.altM),
      };
      tick();
      break;
    case 'clock':
      // Applied to every propagation from here on. The browser's own clock is
      // never trusted: 3 seconds of error is ~22 km for a LEO satellite.
      timeOffsetMs = msg.offsetMs || 0;
      break;
    case 'rate':
      rateHz = Math.max(0.5, Math.min(30, msg.hz || 10));
      restartTimer();
      break;
    case 'recycle':
      // Main thread returning buffers after rendering.
      if (pool.length < 3) pool.push(msg.buffers);
      break;
    case 'track': {
      const track = sampleTrack(msg.index, msg.spanMinutes || 100, msg.steps || 240);
      if (track) {
        postMessage({
          type: 'track', index: msg.index, norad: msg.norad,
          lla: track.lla, ecef: track.ecef, eci: track.eci,
        }, [track.lla.buffer, track.ecef.buffer, track.eci.buffer]);
      }
      break;
    }
    case 'passArc': {
      const arc = samplePassArc(msg.index, msg.startMs, msg.endMs, msg.steps || 96);
      if (arc) {
        postMessage({ type: 'passArc', index: msg.index, norad: msg.norad, arc },
          [arc.buffer]);
      }
      break;
    }
    case 'stop':
      if (timer) { clearInterval(timer); timer = null; }
      break;
    default:
      break;
  }
};
