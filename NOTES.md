# APOGEE — build notes

A self-hosted satellite tracking station. Runs headless on the Arduino UNO Q,
serves a mission-control web GUI to any browser on the LAN, tracks the full
public catalogue, and drives the board's LED matrix as a physical pass
indicator.

**Target:** `http://apogee.local:8090`

---

## What this actually holds

| | |
|---|---|
| Objects in catalogue | **16,232** (active payloads + rocket bodies, no debris) |
| SATCAT metadata rows | 70,217 (of which 35,440 are decayed and excluded) |
| SatNOGS transmitters | 5,002 |
| TLE bundle to browser | ~900 KB gzipped |
| Passes cached (48 h) | ~180,000 |
| Tests | 185, all against reference values |

Debris *propagation* is off by default (`APOGEE_INCLUDE_DEBRIS=1` turns it on,
roughly tripling the object count). It is a lot of propagation for objects
nobody watches. The debris **tracker** works regardless — see below — because
the population census comes from SATCAT, which we hold in full either way.

---

## The architecture decision

The board is the **catalogue authority and observatory**; the browser is the
**propagator and renderer**.

```
UNO Q                                  Browser
─────                                  ───────
TLE fetch, validation, SQLite          satellite.js SGP4 in a Web Worker
Pass prediction (expensive, cached)    13,130 objects at 10 Hz off-thread
Authoritative UTC                      three.js globe + canvas 2D views
LED matrix via Bridge RPC
Serves bundle + static frontend
        │                                      ▲
        └──── TLE bundle once (744 KB) ────────┘
              + pass tables + time sync
```

The laptop or phone running the browser has more CPU than the board, so it
gets the propagation. The board keeps the jobs that genuinely need to be
central: one catalogue, one clock, expensive pass searches computed once and
shared, and the hardware. Multiple viewers therefore cost the board nothing,
and the GUI stays at 60 fps regardless of what the board is doing.

**Measured:** the browser propagates the whole catalogue and does every
coordinate transform in **9.3 ms**, so 10 Hz is a 10% duty cycle. Streaming
positions from the board instead would have been ~130 KB/s per viewer.

---

## Verification

The astronomy core was verified before any of the GUI was written.

**Against Skyfield** (which applies polar motion and ΔUT1; this code
deliberately does not), ISS over 24 hours at 137 s steps:

| Quantity | Max difference |
|---|---|
| Elevation | 0.0023° (8 arcsec) |
| Azimuth | 0.0088° |
| Range | 23 m |
| Sub-satellite point | 0.00034° (~38 m) |

**Against Heavens-Above**, ISS over Greenwich, comparing time of closest
approach (which does not depend on the elevation threshold each tool uses):

| Reference TCA | APOGEE | Δ |
|---|---|---|
| 7 Aug 10:06:45, 47° | 10:06:45, 47.4° | 0 s |
| 7 Aug 11:43:27, 86° | 11:43:27, 86.3° | 0 s |
| 8 Aug 10:55:39, 87° | 10:55:39, 87.4° | 0 s |
| 8 Aug 12:32:28, 82° | 12:32:28, 81.5° | 0 s |
| 9 Aug 11:44:40, 89° | 11:44:39, 89.2° | 1 s |

Twelve of twelve matched to 0–1 s. APOGEE reports AOS/LOS at the geometric 0°
horizon; Heavens-Above uses a 10° floor, which is why our AOS times are earlier
and we list additional sub-10° passes.

**Browser against server** — two independent implementations of the same
mathematics, 626 objects compared simultaneously:

| | Median | Max |
|---|---|---|
| Elevation | 0.005° | 0.107° |
| Azimuth | 0.008° | 0.72° |
| Range | 0.20 km | 1.03 km |
| Illumination state | 626/626 agree | — |

The residuals track the 0.17 s gap between the two samples exactly (a LEO
satellite covers 1.3 km in that time).

**Terminator** — the map's night polygon was checked against independently
computed sun elevation on a 1,260-point global grid: **zero mismatches**,
including the polar day and polar night regions.

---

## Accuracy honesty

Every number the UI shows is meant to be checkable.

- **TLE age** is shown per object as a badge (`good` / `fair` / `stale` /
  `unreliable`) and as a column in the pass table. `/api/satellite/{id}`
  returns an `accuracy` object with an estimated along-track error range,
  derived from the rule that SGP4 is ~1 km at epoch and degrades 1–3 km/day.
- **Magnitudes** are labelled `est` unless the object is in the small
  intrinsic-magnitude table (ISS, CSS, HST, NOAA, …). Everything else is a
  name-prefix guess or an RCS-derived estimate. Radar cross-section is not
  optical area and can be an order of magnitude out; the code says so.
- **"Observable" is not the same as "visible."** `illuminated` means only that
  the satellite is sunlit while the observer's sky is dark. Most objects that
  satisfy it are navigation satellites at magnitude 10–12 that no unaided eye
  will ever see. The pass table therefore reads `naked eye` (≤ mag 6),
  `optics` (dimmer), or `lit` (no magnitude estimate available).
- **Clock offset** between the browser and the station is measured, not
  assumed, and displayed in the header. A 3 s client clock error would put a
  LEO satellite ~22 km off.

### What is deliberately omitted, and what it costs

| Omitted | Error | Why |
|---|---|---|
| Polar motion (PEF → ITRF) | < 0.5″, < 15 m on the ground | Needs an IERS table fetched from the network |
| ΔUT1 (\|DUT1\| < 0.9 s) | ~415 m of longitude; **~0.05 s of pass timing** | Same, and irrelevant to pass times |
| Atmospheric refraction | Lifts a horizon object ~0.57° | Real horizons have trees and buildings; correcting implies precision the situation lacks |
| JPL ephemeris for the sun | Analytic sun is good to ~0.01° (~1 km of terminator) | A 17 MB kernel download is a network dependency a field tracker must not have |

All of these are far below SGP4's own error, which is the number that actually
matters and is the one surfaced in the UI.

---

## The debris tracker

Opened from the **Debris…** button, served by `/api/debris/*`, implemented in
`catalog/debris.py` and `astro/conjunction.py`.

### Two populations that must never be added together

| | Source | Live figure |
|---|---|---|
| **Catalogued** | SATCAT, every object ever assigned a number | 12,505 debris in orbit, 23,329 already reentered |
| **Tracked** | The `satellites` table — what we hold current elements for | 13,130 objects, of which 2 are debris with the debris groups off |

The census does not depend on which GP groups are being fetched, so it is
right whether or not debris propagation is enabled. The tracked count is what
this station can actually propagate. A UI showing only the second number would
announce that low Earth orbit is clean; showing only the first would claim a
coverage the board does not have. Both are displayed, with the gap explained.

### Breakup events

The four CelesTrak publishes as their own groups — Fengyun-1C (2007),
Iridium 33 / Cosmos 2251 (2009), Cosmos 1408 (2021). Each carries its
historical catalogued fragment count as *context* alongside the live count
from our own catalogue; the two differ, because fragments decay and because a
group we do not fetch contributes nothing. Events with zero tracked fragments
are still listed, since an event silently missing from the table reads as "this
never happened" rather than "that group is not being fetched". A test asserts
every registry entry has a group that is actually in `DEBRIS_GROUPS`.

### Decay estimates come from measurement, not a model

Mean motion rises as an orbit decays, and the store already keeps the previous
element set. With `a ∝ n^(-2/3)`, a measured `dn/dt` gives
`da/dt = -(2/3)(a/n)(dn/dt)` with no atmosphere model at all. Extrapolating
that to 120 km is the estimate. It is refused outright when the two element
sets are less than a day apart (that measures fit noise), when mean motion is
falling (that is a burn, not decay), and when eccentricity exceeds 0.1.

The verdict is deliberately coarse — `imminent` / `weeks` / `months` / `years`
/ `stable` / `unknown`. Drag accelerates as the orbit drops, so a linear
extrapolation is systematically long; the figure is labelled an upper bound
rather than being multiplied by a fudge factor.

**On a freshly populated catalogue every row reads "no previous element set",
and that is correct, not a bug.** `prev_mean_motion` is only written when a
refresh brings a *changed* TLE for an object, so the rate becomes measurable
from the second refresh onwards. Until then the watch list falls back to
perigee and says so in the basis column.

### Close-approach screening

`/api/debris/conjunctions` screens one object against the tracked population.
Shell-overlap filter (from stored mean elements, no propagation), coarse grid,
runs below a gate, golden-section refinement. For the ISS against 13,130
objects: 9,533 share its shell, 4,000 propagated at the candidate ceiling, 0.4 s
on a laptop.

**It is not conjunction assessment and the response says so.** TLEs carry no
covariance and their own error is kilometres, so a 2 km miss here is
indistinguishable from a hit. The note travels with the data, not just in the
UI, and a test asserts it is present.

### Three things the real catalogue taught this code

All three passed unit tests and were only caught by running against the live
13,130-object database. They are the reason the smoke test exists.

1. **Screening the ISS returned 2,162 approaches with Poisk.** Poisk is docked
   to the ISS, so their element sets are near identical and the separation
   series is a flat zero — which makes *every* sample a local minimum. The
   unit was wrong: an approach is a contiguous **run** below the gate, not a
   sample. One run is one approach, and a pair that stays inside the threshold
   for the whole window is now labelled `co_orbital` rather than counted. The
   ISS now reports 9 approaches, 6 of them docked vehicles.

2. **The reentry watch was topped by Cluster II.** Its element set implies a
   21 km perigee next to a 131,000 km apogee. Drag acts almost entirely at
   perigee, so it lowers *apogee* and circularises an ellipse rather than
   dropping perigee — projecting perigee downwards is simply the wrong model
   for an eccentric orbit. Eccentricity above 0.1 is now excluded from both
   the estimate and the watch list.

3. **SATCAT uses abbreviations.** `PAY`, `R/B`, `DEB`, `UNK` — not the long
   forms the parser was written against. The census silently reported zero
   payloads and zero rocket bodies. Normalised in SQL rather than at parse
   time, so no re-fetch is needed. `UNK` and `TBA` now fall through to the
   name rules and end at `unknown`, because "to be assigned" is not evidence
   of a payload.

---

## Upstream discipline

CelesTrak serves this catalogue for free and asks clients not to poll. That is
enforced structurally rather than by convention:

- **8-hour hard floor.** `fetch_text()` will not touch the network inside it,
  and `force=True` does not override it. The manual refresh endpoint is
  subject to the same floor.
- **2.5 s spacing between requests.** A full refresh walks ~30 groups. Firing
  them back to back earned a `403` during development; the pacing is global,
  so any code path that triggers a fetch is throttled.
- **Rate-limit cooldown.** A `403`/`429` is never retried. The whole refresh
  cycle stands down for 15 minutes, keeps whatever it already collected, and
  the `RateLimited` type is preserved all the way up so the group loop stops
  rather than walking on to the next group.
- **Conditional GET where it works.** Measured: `gp.php` is generated per
  request and returns **no ETag and no Last-Modified**, so the local TTL is the
  only throttle available. `pub/satcat.csv` is a static file and does return
  both, so a weekly refresh usually costs a 304 instead of 6.7 MB.
- **Serve stale rather than nothing.** Every failure path falls back to the
  cached copy. A stale tracker is useful; a blank one is not.

---

## Bugs worth remembering

These were all found by testing, and all of them fail *silently* rather than
loudly — which is why they are recorded here.

1. **`satellite.js` 5.x has no `jdsatepochF`.** The Python `sgp4` module splits
   the epoch across two fields; satellite.js keeps it in one. Reading the split
   field gave `undefined`, `jd - x - undefined` is `NaN`, and every NaN
   comparison is false — so the failure surfaced as *"nothing is above the
   horizon and everything is sunlit"* rather than as an error. `JSON.stringify`
   renders NaN as `null`, which made it look like detached buffers.

2. **A mean-motion floor of 0.5 rev/day silently discarded real objects.**
   Chandra (0.378), Cluster II (0.449) and MMS (0.284) are valid deep-space
   TLEs with multi-day periods. The floor threw away exactly the eccentric
   orbits the GUI gives their own regime colour. It is now 0.01, which still
   catches an all-zeros field.

3. **The horizon pre-filter used the equatorial radius.** True elevation is
   measured from the *geodetic* zenith, which is tilted up to 0.19° from the
   geocentric radius, and an observer away from the equator sits below 6378 km.
   Both made the cheap test *stricter* than reality, so it dropped satellites
   that were genuinely up. It now uses the observer's own geocentric radius
   plus a 0.5° margin, folded in with the cosine addition formula so it is
   still one dot product and no `arccos`.

4. **Transferable buffers are recycled**, so a frame cached by a view during
   `draw()` can be detached by the time a click handler reads it. Picking would
   intermittently stop working. The views now read the live frame.

5. **The bundle assumed circular orbits** when deriving a regime from mean
   motion, collapsing every Molniya and GTO object into LEO or MEO.

6. **A long refresh interval killed the refresh thread.** `Event.wait()`
   converts its timeout to milliseconds for the underlying lock, and Windows
   refuses anything past `2**31` ms — about 24.8 days — with `OverflowError:
   timeout value is too large`. Raised inside the scheduler thread, it killed
   the thread outright: the catalogue would never refresh again, and the only
   trace was a traceback on stdout that a background service throws away. Any
   `APOGEE_REFRESH_HOURS` above ~595 reached it, which is a plausible setting
   for a station that spends months offline. The wait is now issued in
   one-hour chunks, which also bounds how long a shutdown blocks behind a
   sleeping scheduler. Found by running the Windows build.

---

## Operations

```bash
./deploy.sh install     # deps, systemd unit, apogee.local via Avahi
./deploy.sh update      # pull, reinstall deps, restart
./deploy.sh sketch      # compile and upload the MCU sketch
./deploy.sh logs        # journalctl -f
./deploy.sh status      # systemd status + /healthz
```

`/healthz` distinguishes *up* from *healthy*: it reports catalogue age and a
`catalog_stale` flag, because a board serving a month-old catalogue is running
but is not fine.

### Environment

| Variable | Default | Notes |
|---|---|---|
| `APOGEE_PORT` | 8090 | |
| `APOGEE_DATA_DIR` | `~/.apogee` | DB + HTTP cache; outside the tree so a redeploy cannot wipe it |
| `APOGEE_LAT` / `APOGEE_LON` / `APOGEE_ALT_M` | Greenwich | Default observer |
| `APOGEE_REFRESH_HOURS` | 8 | |
| `APOGEE_MIN_FETCH_HOURS` | 8 | The politeness floor. Do not lower this. |
| `APOGEE_INCLUDE_DEBRIS` | off | ~28k objects instead of ~13k |
| `APOGEE_PASS_HOURS` | 48 | Pass search window |
| `APOGEE_DARK_SUN_EL` | −6 | Civil twilight; −12 for stricter darkness |
| `APOGEE_MATRIX` | on | Set to 0 to run with no hardware |
| `APOGEE_DEBRIS_SHELL_KM` | 50 | Altitude bin width for the shell histogram |
| `APOGEE_REENTRY_PERIGEE_KM` | 300 | Perigee below which an object joins the reentry watch |
| `APOGEE_CONJUNCTION_KM` | 10 | Default screening threshold |
| `APOGEE_CONJUNCTION_HOURS` | 24 | Default screening window |
| `APOGEE_CONJUNCTION_MAX` | 4000 | Candidate ceiling; raise it on a laptop, not on the board |

### Performance on this hardware

Measured on a development laptop; expect roughly 5–8× on the board's
Cortex-A53.

| Operation | Time |
|---|---|
| Live look angles, whole catalogue | 68 ms |
| Full 24 h pass sweep, 13,113 objects | 44 s → 55 s including storage |
| Catalogue refresh (~30 groups, paced) | ~60 s + 75 s of deliberate spacing |
| Bundle build + gzip | 14 s (cached in memory afterwards) |

The pass sweep runs in the background in priority order — stations, visual,
amateur, cubesat, science, weather, navigation first — so the schedule is
useful within seconds of a cold start.

---

## Running on the board (verified on hardware)

Deployed to an Arduino UNO Q (Debian 13 aarch64, 4 cores, 1.7 GB RAM) as an
**Arduino App Lab app**, not a systemd service. That choice is forced and
correct: `arduino.app_utils` -- the Bridge to the MCU -- exists only inside the
App Lab container, and the board has no passwordless sudo, so a host-side
install cannot reach the hardware anyway. `deploy.sh` remains for a board
dedicated to APOGEE with no App Lab.

```bash
# from the app directory on the board
arduino-app-cli app import apogee-app.zip
arduino-app-cli app start user:apogee
arduino-app-cli app logs user:apogee
```

App Lab runs **one app at a time** and flashes the sketch belonging to whichever
app is started, so switching apps reflashes the MCU. Starting APOGEE stops
QCTL and vice versa; both survive the switch.

### Measured on the UNO Q

| Operation | Board | Laptop, for scale |
|---|---|---|
| Full catalogue fetch (30 groups, paced) + SATCAT + SatNOGS | ~4 min | ~2 min |
| Full 48 h pass sweep, 16,232 objects | **~21 min** | 55 s |
| Browser propagation of the served catalogue | 11.7 ms/frame | 9.3 ms |
| Catalogue served | 16,232 objects, 70,217 SATCAT rows, 5,002 transmitters | |

The board is roughly **20x slower** than the laptop on the pass sweep, not the
5-8x originally guessed. It runs once per catalogue refresh in the background,
in priority order, so the schedule is useful long before it finishes.

The browser measured the board's clock **631 ms** away from the laptop's and
corrected for it. That is 5 km of along-track error for a LEO satellite, and
exactly why the offset is measured rather than assumed.

### Three bugs that only appeared on real hardware

1. **The catalogue did not survive a restart.** App Lab destroys and recreates
   the container on every stop/start, so `$HOME` is ephemeral. The data
   directory defaulted there, so each restart discarded the whole catalogue and
   re-downloaded ~10 MB from CelesTrak -- precisely the hammering the fetch
   layer exists to prevent, and it left the board useless offline. The app
   directory is bind-mounted read-write from the host at `/app`, so the default
   is now `/app/data` when that mount is present and writable.

2. **A failed refresh claimed to be fresh.** CelesTrak rate-limited the board
   partway through a cycle. The run recorded errors and scheduled a 30-minute
   retry, but it stamped the success timestamp anyway -- so after a restart the
   catalogue looked fresh, the backoff was forgotten, and a partial catalogue
   (811 of 16,232 objects) would have sat there for the full eight hours.
   There are now two stamps: `last_refresh_utc` advances only on a complete,
   error-free cycle, and `last_refresh_attempt_utc` separately throttles
   retries so a crash loop cannot become a request storm.

3. **The firmware probe sent the wrong arity.** `get_status(String)` takes an
   argument; probing it with none made the router answer "missing call
   parameters", which is a `ValueError` -- indistinguishable from "no such
   method". The panel stayed dark while the firmware was working perfectly.
   Each contract now supplies its own probe arguments, and detection
   distinguishes a definite "wrong firmware" (stop asking) from a timeout
   (keep retrying, because the MCU is reset when the app starts and the first
   probes routinely land before it is listening).

### Talking to the MCU

The driver detects which firmware is loaded rather than assuming:

* **native** -- `sketch/sketch.ino` from this repo. `matrix_frame(104 bits)`,
  `matrix_brightness`, `rgb_all`, String -> String.
* **qctl** -- the control-panel firmware on this board. `mtx_frame(26 hex)`,
  `mtx_bright(int)`, `rgb3`/`rgb4(r,g,b)`, typed positional args.

Supporting both means APOGEE can drive whichever firmware happens to be
flashed, instead of reflashing and breaking the other app.

### Access point mode

`nmcli` puts wlan0 into AP mode so the board is its own network in a field:

```bash
nmcli connection up apogee-ap                      # hotspot, 10.42.0.1
nmcli connection up "<your home SSID>"             # back to a client
```

The hotspot has **no internet**, so the 8-hourly refresh cannot run while it is
active. That is fine for a night out -- the catalogue is on disk and SGP4
degrades by 1-3 km/day -- but rejoin a network with internet every few days.
The AP profile has `autoconnect-priority 100`, so the board comes up as a
hotspot after a power cycle.

## Known limitations

- **The RGB indicator path is unverified.** The 8×13 matrix path reuses the
  contract already proven on this board by LED Matrix Studio. The four RGB
  channels compile against either a Modulino Pixels node or the built-in RGB
  LED, but neither has been exercised on hardware from here. The Python side
  is fully tested against a stub that speaks the same contract.
- **`GROUP=active` returns 403 for us.** Every other group works. A single
  properly paced request to `active` was also refused, so this is not the
  request rate — CelesTrak is declining that specific query from this client,
  most likely because it is by far their largest and they gate it. The
  categorised groups already cover 13,130 objects, and `active` is only the
  catch-all for anything they have not filed under a named group, so the
  practical loss is small. It is retried once per refresh cycle and skipped
  cleanly when refused. **Do not "fix" this by retrying harder** — if it stays
  refused, the thing to change is the `User-Agent` (which currently carries a
  placeholder URL) or to fetch the remainder from Space-Track instead.
- **Brightness on the matrix is 8-level temporal PWM** at 60 Hz, because
  `ArduinoLEDMatrix` has no brightness API. The eye's response is roughly
  logarithmic, so more levels would not read as smoother.
- **Group names drift.** `noaa` and `swarm` are not valid CelesTrak groups
  despite appearing in older documentation; both were removed after returning
  `Invalid query`. A group that vanishes is logged and skipped, not fatal.
- **Magnitude for most objects is a guess.** See the honesty section above.

---

## Layout

```
apogee/
├── app.yaml                    App Lab manifest
├── deploy.sh                   install / update / sketch / logs / status
├── NOTES.md
├── python/
│   ├── main.py                 entry point (App Lab or standalone)
│   ├── config.py               every tunable, env-overridable
│   ├── server.py               FastAPI: bundle, passes, time sync, WS
│   ├── jobs.py                 background pass computation
│   ├── matrix.py               LED geometry + Bridge driver
│   ├── catalog/                fetch, store, satcat, debris, refresh
│   ├── astro/                  propagate, passes, illumination, doppler,
│   │                           conjunction
│   └── static/                 index.html, app.js, worker.js, globe.js,
│                               views2d.js, debris.js, vendor/
├── sketch/                     sketch.ino, sketch.yaml
└── tests/                      185 tests
```

JS libraries and the coastline data are **vendored**. The board may have no
outbound internet in a field, and a tracker that needs a CDN to draw the sky is
a bad tracker.
