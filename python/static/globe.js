/*
 * APOGEE globe.
 *
 * The signature view: a dark Earth that knows where the sun is, with the whole
 * catalogue drawn as a single THREE.Points cloud whose per-vertex colour
 * carries illumination state. Sunlit objects glow warm; eclipsed ones drop to
 * dim outlines. Watching a constellation wink out as it crosses into Earth's
 * shadow *is* the observing condition, made legible.
 *
 * One draw call for 13,000 objects. Never one mesh per satellite -- that path
 * ends at 13,000 draw calls and a slideshow.
 *
 * Continents are drawn as hairline vectors rather than a bitmap texture. That
 * suits the almanac aesthetic, and it means no megabyte image has to be
 * vendored for a tracker that must work with no internet.
 */

import * as THREE from './vendor/three.module.min.js';

const EARTH_RADIUS_KM = 6378.137;
const SCENE_SCALE = 1.0 / EARTH_RADIUS_KM;  // scene units per km

// Regime colours, matching the CSS custom properties exactly.
const REGIME_COLOURS = [
  [1.00, 0.635, 0.227],   // LEO  #FFA23A
  [0.310, 0.820, 0.878],  // MEO  #4FD1E0
  [0.725, 0.545, 1.00],   // GEO  #B98BFF
  [1.00, 0.373, 0.635],   // HEO  #FF5FA2
  [0.408, 0.451, 0.490],  // unknown
];
const ECLIPSED_MIX = 0.16;   // how much of the regime colour survives eclipse
const ECLIPSED_TINT = [0.169, 0.192, 0.220];  // --eclipsed #2B3138

const F_OK = 1, F_SUNLIT = 2, F_ABOVE = 4;

export class Globe {
  constructor(canvas) {
    this.canvas = canvas;
    this.renderer = new THREE.WebGLRenderer({
      canvas, antialias: true, alpha: false, powerPreference: 'high-performance',
    });
    this.renderer.setClearColor(0x000000, 1);

    this.scene = new THREE.Scene();
    this.camera = new THREE.PerspectiveCamera(38, 1, 0.01, 100);

    // Spherical camera state, driven by the minimal controls below.
    this.distance = 3.2;
    this.theta = 0.4;      // azimuth, radians
    this.phi = 1.2;        // polar, radians
    this.autoRotate = false;

    this.count = 0;
    this.meta = null;
    this.selection = -1;
    this.sunDir = new THREE.Vector3(1, 0, 0);
    this.filterMask = null;   // Uint8Array: 1 = draw this object

    this._buildEarth();
    this._buildPoints();
    this._buildSelectionLayers();
    this._attachControls();

    // Freezing motion for people who asked for less of it is not optional.
    const reduced = window.matchMedia('(prefers-reduced-motion: reduce)');
    this.reducedMotion = reduced.matches;
    reduced.addEventListener('change', (e) => { this.reducedMotion = e.matches; });
  }

  // --- construction --------------------------------------------------------

  _buildEarth() {
    // The globe body. A shader rather than a texture: it gives a true
    // day/night terminator computed from the real sun direction, and costs
    // nothing to ship.
    const geometry = new THREE.SphereGeometry(1, 96, 64);
    this.earthMaterial = new THREE.ShaderMaterial({
      uniforms: {
        uSunDir: { value: this.sunDir },
        // The terminator is the signature of this view, so the day side has
        // to be bright enough that the boundary reads at a glance. Too dark
        // and the globe is a black disc with the sun's position invisible.
        uDayColor: { value: new THREE.Color(0x1d354a) },
        uNightColor: { value: new THREE.Color(0x03060a) },
        uRimColor: { value: new THREE.Color(0x35536e) },
        uRedMode: { value: 0.0 },
      },
      vertexShader: `
        varying vec3 vNormal;
        varying vec3 vView;
        void main() {
          vNormal = normalize(mat3(modelMatrix) * normal);
          vec4 world = modelMatrix * vec4(position, 1.0);
          vView = normalize(cameraPosition - world.xyz);
          gl_Position = projectionMatrix * viewMatrix * world;
        }`,
      fragmentShader: `
        uniform vec3 uSunDir;
        uniform vec3 uDayColor;
        uniform vec3 uNightColor;
        uniform vec3 uRimColor;
        uniform float uRedMode;
        varying vec3 vNormal;
        varying vec3 vView;
        void main() {
          float sun = dot(normalize(vNormal), normalize(uSunDir));
          // Widen the transition to roughly the real penumbra plus civil
          // twilight, so the terminator reads as a band rather than a knife
          // edge -- which is also physically closer to the truth.
          float day = smoothstep(-0.12, 0.12, sun);
          vec3 base = mix(uNightColor, uDayColor, day);
          float rim = pow(1.0 - max(dot(normalize(vNormal), normalize(vView)), 0.0), 3.0);
          vec3 col = base + uRimColor * rim * 0.5;
          if (uRedMode > 0.5) {
            float lum = dot(col, vec3(0.3, 0.59, 0.11));
            col = vec3(lum * 1.15, lum * 0.12, lum * 0.10);
          }
          gl_FragColor = vec4(col, 1.0);
        }`,
    });
    this.earth = new THREE.Mesh(geometry, this.earthMaterial);
    this.scene.add(this.earth);

    // Graticule: 30 degree meridians and parallels, very quiet.
    this.graticule = this._buildGraticule();
    this.scene.add(this.graticule);
  }

  _buildGraticule() {
    const pts = [];
    const R = 1.001;
    for (let lon = -180; lon < 180; lon += 30) {
      for (let lat = -90; lat < 90; lat += 3) {
        pts.push(...llToVec(lat, lon, R), ...llToVec(lat + 3, lon, R));
      }
    }
    for (let lat = -60; lat <= 60; lat += 30) {
      for (let lon = -180; lon < 180; lon += 3) {
        pts.push(...llToVec(lat, lon, R), ...llToVec(lat, lon + 3, R));
      }
    }
    const geo = new THREE.BufferGeometry();
    geo.setAttribute('position', new THREE.Float32BufferAttribute(pts, 3));
    this.graticuleMaterial = new THREE.LineBasicMaterial({
      color: 0x1e252c, transparent: true, opacity: 0.55,
    });
    return new THREE.LineSegments(geo, this.graticuleMaterial);
  }

  /** Coastlines from the vendored Natural Earth polylines. */
  setCoastline(polylines) {
    if (this.coastline) {
      this.scene.remove(this.coastline);
      this.coastline.geometry.dispose();
    }
    const pts = [];
    const R = 1.002;
    for (const flat of polylines) {
      for (let i = 0; i + 3 < flat.length; i += 2) {
        pts.push(...llToVec(flat[i + 1], flat[i], R));
        pts.push(...llToVec(flat[i + 3], flat[i + 2], R));
      }
    }
    const geo = new THREE.BufferGeometry();
    geo.setAttribute('position', new THREE.Float32BufferAttribute(pts, 3));
    this.coastMaterial = new THREE.LineBasicMaterial({
      color: 0x4d6070, transparent: true, opacity: 0.85,
    });
    this.coastline = new THREE.LineSegments(geo, this.coastMaterial);
    this.scene.add(this.coastline);
  }

  _buildPoints() {
    this.pointsGeometry = new THREE.BufferGeometry();
    this.pointsMaterial = new THREE.ShaderMaterial({
      uniforms: {
        uSize: { value: 2.6 },
        uPixelRatio: { value: Math.min(window.devicePixelRatio || 1, 2) },
        uRedMode: { value: 0.0 },
      },
      vertexShader: `
        attribute vec3 color;
        attribute float size;
        varying vec3 vColor;
        uniform float uSize;
        uniform float uPixelRatio;
        void main() {
          vColor = color;
          vec4 mv = modelViewMatrix * vec4(position, 1.0);
          // Slight distance attenuation keeps a GEO shell from overwhelming
          // the LEO swarm in the foreground.
          gl_PointSize = uSize * size * uPixelRatio * (3.0 / -mv.z);
          gl_Position = projectionMatrix * mv;
        }`,
      fragmentShader: `
        varying vec3 vColor;
        uniform float uRedMode;
        void main() {
          // Round, soft-edged points. Square points read as noise at this density.
          vec2 d = gl_PointCoord - vec2(0.5);
          float r = dot(d, d);
          if (r > 0.25) discard;
          float alpha = smoothstep(0.25, 0.06, r);
          vec3 col = vColor;
          if (uRedMode > 0.5) {
            float lum = dot(col, vec3(0.3, 0.59, 0.11));
            col = vec3(lum, lum * 0.10, lum * 0.08);
          }
          gl_FragColor = vec4(col, alpha);
        }`,
      transparent: true,
      depthWrite: false,
      blending: THREE.AdditiveBlending,
    });
    this.points = new THREE.Points(this.pointsGeometry, this.pointsMaterial);
    this.points.frustumCulled = false;
    this.scene.add(this.points);
  }

  _buildSelectionLayers() {
    // Orbit ellipse, drawn in inertial space and counter-rotated so it stays
    // fixed against the stars while the Earth turns beneath it.
    this.orbitMaterial = new THREE.LineBasicMaterial({
      color: 0xffa23a, transparent: true, opacity: 0.75,
    });
    this.orbitLine = new THREE.Line(new THREE.BufferGeometry(), this.orbitMaterial);
    this.orbitLine.frustumCulled = false;
    this.scene.add(this.orbitLine);

    this.trackMaterial = new THREE.LineBasicMaterial({
      color: 0xfff3d6, transparent: true, opacity: 0.55,
    });
    this.trackLine = new THREE.Line(new THREE.BufferGeometry(), this.trackMaterial);
    this.trackLine.frustumCulled = false;
    this.scene.add(this.trackLine);

    // Observer marker plus the line of sight to the selected object.
    const markerGeo = new THREE.SphereGeometry(0.012, 12, 8);
    this.observerMarker = new THREE.Mesh(
      markerGeo, new THREE.MeshBasicMaterial({ color: 0x4fd1e0 }));
    this.observerMarker.visible = false;
    this.scene.add(this.observerMarker);

    this.sightMaterial = new THREE.LineBasicMaterial({
      color: 0x4fd1e0, transparent: true, opacity: 0.4,
    });
    this.sightLine = new THREE.Line(new THREE.BufferGeometry(), this.sightMaterial);
    this.sightLine.visible = false;
    this.sightLine.frustumCulled = false;
    this.scene.add(this.sightLine);

    // Halo around the current selection.
    this.selectionMarker = new THREE.Mesh(
      new THREE.SphereGeometry(0.018, 12, 10),
      new THREE.MeshBasicMaterial({ color: 0xffffff, wireframe: true,
        transparent: true, opacity: 0.9 }));
    this.selectionMarker.visible = false;
    this.scene.add(this.selectionMarker);
  }

  // --- catalogue -----------------------------------------------------------

  setCatalogue(meta) {
    this.meta = meta;
    this.count = meta.count;
    this.positions = new Float32Array(this.count * 3);
    this.colors = new Float32Array(this.count * 3);
    this.sizes = new Float32Array(this.count).fill(1);
    this.pointsGeometry.setAttribute(
      'position', new THREE.BufferAttribute(this.positions, 3));
    this.pointsGeometry.setAttribute(
      'color', new THREE.BufferAttribute(this.colors, 3));
    this.pointsGeometry.setAttribute(
      'size', new THREE.BufferAttribute(this.sizes, 1));
    this.pointsGeometry.setDrawRange(0, this.count);
  }

  setFilterMask(mask) {
    this.filterMask = mask;
  }

  /**
   * Consume one propagation frame.
   *
   * Called at the worker's rate (~10 Hz), not per rendered frame: uploading
   * 13,000 positions at 60 fps would be pointless work for motion the eye
   * cannot resolve at globe scale.
   */
  updateFrame(frame) {
    if (!this.count) return;
    const { ecef, flags, sunEcef } = frame;
    const pos = this.positions, col = this.colors, siz = this.sizes;
    const regimes = this.meta.regime;
    const mask = this.filterMask;

    this.sunDir.set(sunEcef[0], sunEcef[1], sunEcef[2]).normalize();
    this.earthMaterial.uniforms.uSunDir.value = this.sunDir;

    for (let i = 0; i < this.count; i++) {
      const o = i * 3;
      const f = flags[i];
      if (!(f & F_OK) || (mask && !mask[i])) {
        // Park hidden objects at the origin with zero size; cheaper than
        // rebuilding the buffer and keeps indices stable for picking.
        siz[i] = 0;
        pos[o] = 0; pos[o + 1] = 0; pos[o + 2] = 0;
        continue;
      }
      pos[o] = ecef[o] * SCENE_SCALE;
      pos[o + 1] = ecef[o + 1] * SCENE_SCALE;
      pos[o + 2] = ecef[o + 2] * SCENE_SCALE;

      const rc = REGIME_COLOURS[regimes[i]] || REGIME_COLOURS[4];
      if (f & F_SUNLIT) {
        // Warm and bright: lift towards the sunlit cream (#FFF3D6).
        col[o] = rc[0] * 0.72 + 0.28;
        col[o + 1] = rc[1] * 0.72 + 0.26;
        col[o + 2] = rc[2] * 0.72 + 0.20;
        siz[i] = (f & F_ABOVE) ? 1.7 : 1.0;
      } else {
        col[o] = rc[0] * ECLIPSED_MIX + ECLIPSED_TINT[0];
        col[o + 1] = rc[1] * ECLIPSED_MIX + ECLIPSED_TINT[1];
        col[o + 2] = rc[2] * ECLIPSED_MIX + ECLIPSED_TINT[2];
        siz[i] = (f & F_ABOVE) ? 1.2 : 0.75;
      }
    }

    this.pointsGeometry.attributes.position.needsUpdate = true;
    this.pointsGeometry.attributes.color.needsUpdate = true;
    this.pointsGeometry.attributes.size.needsUpdate = true;

    if (this.selection >= 0 && this.selection < this.count) {
      const o = this.selection * 3;
      this.selectionMarker.visible = (flags[this.selection] & F_OK) !== 0;
      this.selectionMarker.position.set(pos[o], pos[o + 1], pos[o + 2]);
      if (this.observerMarker.visible && this.selectionMarker.visible) {
        this._updateSightLine(pos[o], pos[o + 1], pos[o + 2]);
      }
    } else {
      this.selectionMarker.visible = false;
      this.sightLine.visible = false;
    }
  }

  setSelection(index) {
    this.selection = index == null ? -1 : index;
    if (this.selection < 0) {
      this.selectionMarker.visible = false;
      this.sightLine.visible = false;
      this.orbitLine.geometry.setAttribute(
        'position', new THREE.Float32BufferAttribute([], 3));
      this.trackLine.geometry.setAttribute(
        'position', new THREE.Float32BufferAttribute([], 3));
    }
  }

  /** Orbit ellipse (inertial) and ground track (Earth-fixed) for the selection. */
  setTrack(track) {
    const { ecef, lla } = track;
    const n = ecef.length / 3;

    const orbit = new Float32Array(n * 3);
    for (let i = 0; i < n * 3; i++) orbit[i] = ecef[i] * SCENE_SCALE;
    this.orbitLine.geometry.setAttribute(
      'position', new THREE.BufferAttribute(orbit, 3));
    this.orbitLine.geometry.computeBoundingSphere();

    // Ground track: project the sub-satellite point onto the surface.
    const ground = new Float32Array(n * 3);
    for (let i = 0; i < n; i++) {
      const v = llToVec(lla[i * 3], lla[i * 3 + 1], 1.006);
      ground[i * 3] = v[0]; ground[i * 3 + 1] = v[1]; ground[i * 3 + 2] = v[2];
    }
    this.trackLine.geometry.setAttribute(
      'position', new THREE.BufferAttribute(ground, 3));
    this.trackLine.geometry.computeBoundingSphere();
  }

  setObserver(lat, lon, altM) {
    const v = llToVec(lat, lon, 1.0 + (altM / 1000) * SCENE_SCALE);
    this.observerMarker.position.set(v[0], v[1], v[2]);
    this.observerMarker.visible = true;
    this._observerVec = v;
  }

  _updateSightLine(x, y, z) {
    if (!this._observerVec) return;
    const v = this._observerVec;
    const arr = new Float32Array([v[0], v[1], v[2], x, y, z]);
    this.sightLine.geometry.setAttribute('position', new THREE.BufferAttribute(arr, 3));
    this.sightLine.geometry.computeBoundingSphere();
    this.sightLine.visible = true;
  }

  setRedMode(on) {
    const v = on ? 1.0 : 0.0;
    this.earthMaterial.uniforms.uRedMode.value = v;
    this.pointsMaterial.uniforms.uRedMode.value = v;
    this.coastMaterial?.color.set(on ? 0x8a1512 : 0x4d6070);
    this.graticuleMaterial.color.set(on ? 0x2a0806 : 0x1e252c);
    this.orbitMaterial.color.set(on ? 0xff3b30 : 0xffa23a);
    this.trackMaterial.color.set(on ? 0xcc2a22 : 0xfff3d6);
    this.sightMaterial.color.set(on ? 0x992019 : 0x4fd1e0);
    this.observerMarker.material.color.set(on ? 0xff3b30 : 0x4fd1e0);
  }

  // --- picking -------------------------------------------------------------

  /** Nearest drawn satellite to a screen point, or -1. */
  pick(clientX, clientY, radiusPx = 14) {
    if (!this.count) return -1;
    const rect = this.canvas.getBoundingClientRect();
    const nx = ((clientX - rect.left) / rect.width) * 2 - 1;
    const ny = -((clientY - rect.top) / rect.height) * 2 + 1;

    const v = new THREE.Vector3();
    let best = -1;
    let bestDist = (radiusPx / rect.width * 2) ** 2;
    const pos = this.positions;
    for (let i = 0; i < this.count; i++) {
      if (this.sizes[i] === 0) continue;
      v.set(pos[i * 3], pos[i * 3 + 1], pos[i * 3 + 2]).project(this.camera);
      if (v.z > 1) continue;
      const dx = v.x - nx;
      const dy = (v.y - ny) * (rect.height / rect.width);
      const d = dx * dx + dy * dy;
      if (d < bestDist) { bestDist = d; best = i; }
    }
    return best;
  }

  // --- controls ------------------------------------------------------------

  _attachControls() {
    let dragging = false, lastX = 0, lastY = 0, moved = 0;
    const el = this.canvas;

    const down = (x, y) => { dragging = true; lastX = x; lastY = y; moved = 0; };
    const move = (x, y) => {
      if (!dragging) return;
      const dx = x - lastX, dy = y - lastY;
      moved += Math.abs(dx) + Math.abs(dy);
      lastX = x; lastY = y;
      this.theta -= dx * 0.005;
      this.phi = Math.max(0.05, Math.min(Math.PI - 0.05, this.phi - dy * 0.005));
    };
    const up = () => { dragging = false; };

    el.addEventListener('pointerdown', (e) => {
      el.setPointerCapture(e.pointerId); down(e.clientX, e.clientY);
    });
    el.addEventListener('pointermove', (e) => move(e.clientX, e.clientY));
    el.addEventListener('pointerup', (e) => {
      up();
      // Distinguish a click from a drag so rotating the globe does not also
      // change the selection.
      if (moved < 5 && this.onPick) {
        const idx = this.pick(e.clientX, e.clientY);
        if (idx >= 0) this.onPick(idx);
      }
    });
    el.addEventListener('pointercancel', up);
    el.addEventListener('wheel', (e) => {
      e.preventDefault();
      this.distance = Math.max(1.15, Math.min(12,
        this.distance * (1 + Math.sign(e.deltaY) * 0.1)));
    }, { passive: false });
  }

  // --- render --------------------------------------------------------------

  resize() {
    const w = this.canvas.clientWidth || 1;
    const h = this.canvas.clientHeight || 1;
    this.renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    this.renderer.setSize(w, h, false);
    this.camera.aspect = w / h;
    this.camera.updateProjectionMatrix();
    this.pointsMaterial.uniforms.uPixelRatio.value =
      Math.min(window.devicePixelRatio || 1, 2);
  }

  render(dtSeconds) {
    if (this.autoRotate && !this.reducedMotion) this.theta += dtSeconds * 0.04;
    const sp = Math.sin(this.phi), cp = Math.cos(this.phi);
    this.camera.position.set(
      this.distance * sp * Math.sin(this.theta),
      this.distance * cp,
      this.distance * sp * Math.cos(this.theta));
    this.camera.lookAt(0, 0, 0);
    this.renderer.render(this.scene, this.camera);
  }
}

/**
 * Geodetic lat/lon to a scene vector.
 *
 * Scene axes are chosen so +Y is the north pole and the Earth-fixed X/Y plane
 * maps to the scene's X/Z plane -- which is what lets raw ECEF coordinates
 * from the worker be used with only an axis swap.
 */
function llToVec(latDeg, lonDeg, r) {
  const lat = latDeg * Math.PI / 180, lon = lonDeg * Math.PI / 180;
  return [
    r * Math.cos(lat) * Math.cos(lon),
    r * Math.sin(lat),
    -r * Math.cos(lat) * Math.sin(lon),
  ];
}
