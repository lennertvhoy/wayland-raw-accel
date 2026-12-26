'use strict';
// Target paths for the aim-curve test. Pure JS (no DOM) so the same code runs in the browser and in tests.
// Units: degrees for angles, seconds for time. A scenario object comes from `finals-accel tracktest --scenario`.

// The path RNG. mulberry32, not xorshift32: xorshift32 draws nearly the same first numbers from neighbouring seeds, so the
// drill's consecutive rounds all landed on the same target distance (~9.85 m) and the same target speed, and the paired A/B
// trials were not independent paths.
function rng(seed) {
  let a = (seed >>> 0) || 1;
  return () => {
    a = (a + 0x6D2B79F5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

// Target speed. A scenario may give it directly in deg/s (the old static tracking tests) or physically in m/s (the duel: a
// person strafes at a real speed, so the angle it covers falls with distance instead of staying constant). Returns the
// angular speed in deg/s and the physical speed in m/s when the scenario defines one.
function trackSpeedParts(sc, dist, r) {
  if (sc.speed_mps_min != null) {
    const lo = sc.speed_mps_min, hi = sc.speed_mps_max != null ? sc.speed_mps_max : lo;
    const mps = lo + (hi - lo) * r();
    return { deg: Math.atan2(mps, dist) * 180 / Math.PI, mps };
  }
  return { deg: sc.speed_min != null ? sc.speed_min + (sc.speed_max - sc.speed_min) * r() : (sc.speed_deg_s || 96), mps: null };
}

function trackSpeed(sc, dist, r) {
  return trackSpeedParts(sc, dist, r).deg;
}

// A strafing target around the player: ADAD reversals, occasional slide bursts, optional jumps and/or a slow vertical sine.
function makeTrack(seed, sc) {
  const r = rng(seed);
  const dist = sc.dist_min != null ? sc.dist_min + (sc.dist_max - sc.dist_min) * r() : (sc.dist || 4);
  const sp = trackSpeedParts(sc, dist, r);
  const speed = sp.deg;
  const elAmp = sc.el_amp || 0, elPeriod = sc.el_period || 4;
  return {
    kind: 'track', dist, speed_mps: sp.mps, az: 0, el: 0, t: 0, dir: r() < .5 ? -1 : 1, next: .2 + .55 * r(), boost: 0, jump: -1,
    step(dt) {
      this.t += dt;
      this.next -= dt;
      this.boost = Math.max(0, this.boost - dt);
      if (this.next <= 0) {
        if (r() < (sc.reverse_prob != null ? sc.reverse_prob : .78)) this.dir = -this.dir;
        this.next = sc.rev_min + (sc.rev_max - sc.rev_min) * r();
        if (r() < (sc.boost_prob || 0)) this.boost = sc.boost_s || .4;
        if (this.jump < 0 && r() < (sc.jump_prob || 0)) this.jump = 0;
      }
      const v = speed * (this.boost > 0 ? (sc.boost || 1) : 1);
      this.az += this.dir * v * dt;
      if (this.az > sc.az_limit) { this.az = sc.az_limit; this.dir = -1; this.next = Math.max(this.next, .25 + .4 * r()); }
      else if (this.az < -sc.az_limit) { this.az = -sc.az_limit; this.dir = 1; this.next = Math.max(this.next, .25 + .4 * r()); }
      if (this.jump >= 0) {
        this.jump += dt;
        const h = this.jump < (sc.jump_s || .6) ? (sc.jump_height || 0) * Math.sin(Math.PI * this.jump / (sc.jump_s || .6)) : 0;
        this.el = Math.atan2(h, dist) * 180 / Math.PI;
        if (this.jump >= (sc.jump_s || .6)) { this.jump = -1; this.el = 0; }
      } else if (elAmp) {
        this.el = elAmp * Math.sin(2 * Math.PI * this.t / elPeriod);
      }
    },
    metrics() { return {}; },
  };
}

// Flash targets: a new target appears on alternating sides, the player flicks to it; score acquisition time and overshoot.
function makeFlick(seed, sc) {
  const r = rng(seed);
  const radiusDeg = Math.atan2(sc.radius, sc.dist) * 180 / Math.PI;
  const records = [];
  let n = 0, az = 0, el = 0, t = 0, acquired = false, acquireT = 0, after = 0, maxAfter = 0;
  function pick() {
    const side = n++ % 2 ? -1 : 1;
    az = side * (sc.min_angle + (sc.max_angle - sc.min_angle) * r());
    el = (r() * 2 - 1) * sc.el_limit;
    t = 0; acquired = false; acquireT = 0; after = 0; maxAfter = 0;
  }
  function finish(hit) {
    records.push({ hit, acquire: hit ? acquireT : sc.hold_s,
      overshoot: hit ? Math.max(0, maxAfter - radiusDeg) : 0 });
  }
  pick();
  return {
    kind: 'flick', dist: sc.dist, get az() { return az; }, get el() { return el; }, t: 0,
    step(dt) {
      t += dt; this.t = t;
      if (acquired) after += dt;
      if (!acquired && t >= sc.hold_s) { finish(false); pick(); }
      else if (acquired && after >= sc.settle_s) { finish(true); pick(); }
    },
    observe(err) {
      if (acquired) maxAfter = Math.max(maxAfter, err);
      else if (err <= radiusDeg) { acquired = true; acquireT = t; after = 0; maxAfter = err; }
    },
    metrics() {
      const hits = records.filter(x => x.hit);
      const mean = xs => xs.length ? xs.reduce((a, b) => a + b, 0) / xs.length : 0;
      return { acquire_s: mean(records.map(x => x.acquire)), overshoot_deg: mean(hits.map(x => x.overshoot)),
               flick_targets: records.length, flick_hits: hits.length };
    },
  };
}

function makePath(seed, sc) {
  return sc.kind === 'flick' ? makeFlick(seed, sc) : makeTrack(seed, sc);
}

// You, strafing with A/D (plus crouch and jump). The rule for two keys held at once: last-input priority (the last key
// pressed wins and the game never sees two keys down) or vanilla (both held = stopped).
// With SnapKey / SOCD last-input priority, the driver sends the newly pressed key and releases the group's active key, then
// restores the still-held key on release - the game never sees two keys and the direction follows the last key pressed. The
// model switches between the two rules atomically, while hardware sends release and press as two events (below the resolution
// of a 20 s round). The priority rule represents SOCD/SnapKey input and vanilla represents raw A/D.
// Records what dodging is made of: direction changes, their rhythm, standing still, and how the keys were used: what
// the game saw (one key down, both down, no key down - the last one stops you) and the physical input (how long each
// key was down, how many presses, how long a press lasted). A hold of A with rapid taps of D shows up as A down
// nearly the whole round with one long press and many short ones.
function makeMover(sc) {
  const m = sc.move || {};
  const vmax = m.speed || 4.7, tau = m.accel_tau || .07, arena = m.arena || 4, crouchK = m.crouch_k || .55;
  // The room the fight happens in (12 m wide by default) and the arena the player is actually clipped to. The arena is much
  // wider than the room on purpose: a one-way strafe pattern (hold A, tap D) walks out of a small room, and if the wall stops
  // him there the wall decides the fight instead of his aim. So the room is measured, not enforced.
  const roomHalf = (m.room || 12) / 2;
  return {
    x: 0, y: 0, v: 0, vy: 0, air: false, t: 0, snaptap: !!sc.snaptap,
    keys: { a: false, d: false, last: null, crouch: false },
    still: 0, both: false, overlaps: 0, overlap_s: 0, dir: 0, changes: 0, lastChange: null, intervals: [],
    wall_s: 0, out_s: 0, path: 0,
    t_one: 0, t_none: 0, t_both: 0, t_a: 0, t_d: 0,
    press_at: { a: null, d: null }, presses: { a: [], d: [] }, press_times: [],
    key(name, down) {
      if (name === 'a' || name === 'd') {
        if (down && !this.keys[name]) {
          this.keys.last = name; this.press_at[name] = this.t;
          this.press_times.push(this.t);            // when the press started: the tap rate and its rhythm come from this
        }
        if (!down && this.keys[name] && this.press_at[name] != null) {
          this.presses[name].push(this.t - this.press_at[name]);
          this.press_at[name] = null;
        }
        this.keys[name] = down;
      } else if (name === 'crouch') this.keys.crouch = down;
      else if (name === 'jump' && down && !this.air) { this.air = true; this.vy = m.jump_v || 4.2; }
    },
    intent() {
      const { a, d, last } = this.keys;
      if (a && d) return this.snaptap ? (last === 'a' ? -1 : 1) : 0;
      return a ? -1 : d ? 1 : 0;
    },
    step(dt) {
      this.t += dt;
      const want = this.intent();
      if (want !== 0 && want !== this.dir) {
        if (this.dir !== 0) {
          this.changes++;
          if (this.lastChange != null) this.intervals.push(this.t - this.lastChange);
          this.lastChange = this.t;
        } else if (this.lastChange == null) this.lastChange = this.t;
        this.dir = want;
      }
      const a = this.keys.a, d = this.keys.d, both = a && d;
      if (both && !this.both) this.overlaps++;
      if (both) this.overlap_s += dt;
      this.both = both;
      if (a) this.t_a += dt;
      if (d) this.t_d += dt;
      // What the game sees. With last-input priority at most one key reaches the game, so an overlap never stops
      // you; vanilla stops you whenever both keys are down.
      if (this.snaptap) { if (a || d) this.t_one += dt; else this.t_none += dt; }
      else if (both) this.t_both += dt;
      else if (a || d) this.t_one += dt;
      else this.t_none += dt;
      const target = want * vmax * (this.keys.crouch ? crouchK : 1);
      this.v += (target - this.v) * (1 - Math.exp(-dt / tau));
      this.x += this.v * dt;
      this.path += Math.abs(this.v) * dt;
      if (Math.abs(this.x) > arena) { this.x = Math.sign(this.x) * arena; this.v = 0; }
      // How long the pattern took him outside the room, and how long he was hard against the arena. The room is a measurement,
      // not a wall: the fight is his aim, not the furniture.
      if (Math.abs(this.x) > roomHalf) this.out_s += dt;
      if (Math.abs(this.x) >= arena - 0.01) this.wall_s += dt;
      if (this.air) {
        this.vy -= 9.8 * dt; this.y += this.vy * dt;
        if (this.y <= 0) { this.y = 0; this.vy = 0; this.air = false; }
      }
      if (Math.abs(this.v) < .6 && !this.air) this.still += dt;   // 'still' is this model's own threshold (0.6 m/s), not a
                                                                    // number from the game: compare rounds, not absolutes
    },
    metrics() {
      const iv = this.intervals, mean = iv.length ? iv.reduce((a, b) => a + b, 0) / iv.length : 0;
      const sd = iv.length > 1 ? Math.sqrt(iv.reduce((a, b) => a + (b - mean) ** 2, 0) / (iv.length - 1)) : 0;
      // A key still held at the end of the round is a press that never ended: count it, or a hold reads as "no presses".
      const pressList = k => {
        const p = this.presses[k].slice();
        if (this.press_at[k] != null) p.push(this.t - this.press_at[k]);
        return p;
      };
      const meanPress = list => list.length ? list.reduce((a, b) => a + b, 0) / list.length : 0;
      const pa = pressList('a'), pd = pressList('d');
      // The tap pace, for the cues in the page: how fast he taps and how long a press lasts. The length is the median, because a
      // hold (one key down for the whole round) must not drag the average up.
      const recent = this.press_times.slice(-9);
      const tapRate = recent.length >= 2 ? (recent.length - 1) / Math.max(1e-6, recent[recent.length - 1] - recent[0]) : 0;
      const lengths = pa.concat(pd).slice().sort((a, b) => a - b);
      const medianPress = lengths.length ? lengths[Math.floor(lengths.length / 2)] : 0;
      const t = this.t || 1;
      return { changes_per_s: this.t ? this.changes / this.t : 0, rhythm_cv: mean ? sd / mean : 0, interval_s: mean,
               still_frac: this.t ? this.still / this.t : 0, overlaps: this.overlaps, overlap_s: this.overlap_s,
               snaptap: this.snaptap ? 1 : 0,
               key_one_frac: this.t_one / t, key_both_frac: this.t_both / t, key_none_frac: this.t_none / t,
               phys_both_frac: this.overlap_s / t, key_a_frac: this.t_a / t, key_d_frac: this.t_d / t,
               press_a_ms: meanPress(pa) * 1000, press_d_ms: meanPress(pd) * 1000,
               presses_a: pa.length, presses_d: pd.length,
               presses_total: pa.length + pd.length,
               tap_rate: tapRate, tap_press_ms: medianPress * 1000,
               drift_m: this.x, path_m: this.path, out_frac: this.out_s / t, wall_frac: this.wall_s / t,
               press_ms_mean: meanPress(pa.concat(pd)) * 1000 };
    },
  };
}

// Aim scoring against the target. `body` (a person: shoulders and height in metres) is a rectangle on screen; without it the
// target is the round dot of the tracking/flick tests. Angles are degrees; both bodies are centred on the target path point.
function wrapDeg(d) { return ((d + 180) % 360 + 360) % 360 - 180; }
function aimOffsets(yaw, pitch, az, el) {
  return [wrapDeg(az - yaw) * Math.cos(el * Math.PI / 180), el - pitch];
}
function aimOnTarget(sc, dist, yaw, pitch, az, el) {
  const [daz, del] = aimOffsets(yaw, pitch, az, el);
  if (sc.body) {
    const halfW = Math.atan2(sc.body.half_w, dist) * 180 / Math.PI;
    const halfH = Math.atan2(sc.body.height / 2, dist) * 180 / Math.PI;
    return Math.abs(daz) <= halfW && Math.abs(del) <= halfH;
  }
  return Math.hypot(daz, del) <= Math.atan2(sc.radius, dist) * 180 / Math.PI;
}

// The enemy shoots at you like a person: it sees you `react_s` late, leads your movement by `lead` of what it saw, and adds aim
// noise. A shot hits when it lands inside your hitbox (sideways half width, height; crouching lowers it). Constant direction is
// easy to lead, standing still is free, and a reversal sends its lead the wrong way for about one reaction time.
function makeEnemy(seed, sc) {
  const e = sc.enemy || {}, r = rng((seed ^ 0x9e3779b9) >>> 0);
  const rate = e.rate || 8, react = e.react_s || .22, lead = e.lead != null ? e.lead : .8, noise = e.noise_m || .12;
  const halfW = e.half_w || .45, height = e.height || 1.8, crouchH = e.crouch_h || 1.1;
  const gauss = () => Math.sqrt(-2 * Math.log(r() + 1e-12)) * Math.cos(2 * Math.PI * r());
  const hist = [], revs = [];
  let seenDir = 0;
  // Rhythm reading: from the reversals it has seen, a regular ADAD (low spread of intervals) lets it project you forward through
  // the reversals it expects and aim there; an irregular one gives it nothing to read. Trust is capped (people are not perfect).
  function rhythm(seen, t) {
    if (revs.length < 3) return null;
    const iv = revs.slice(1).map((x, i) => x - revs[i]).slice(-6);
    const mean = iv.reduce((a, b) => a + b, 0) / iv.length;
    const sd = Math.sqrt(iv.reduce((a, b) => a + (b - mean) ** 2, 0) / iv.length);
    const trust = Math.max(0, 1 - (sd / mean) / (e.read_cv || .45)) * (e.read_max || .8);
    if (trust <= 0) return null;
    let x = seen[1], v = seen[2], tt = seen[0], next = revs[revs.length - 1] + mean;
    while (next <= tt) next += mean;
    while (tt < t) {
      const step = Math.min(t, next) - tt;
      x += v * step; tt += step;
      if (tt >= next) { v = -v; next += mean; }
    }
    return { x, trust };
  }
  return {
    shots: 0, hits: 0, acc: 0, lastHit: -1,
    step(dt, t, me) {
      const win = e.center_window_s || .8;
      hist.push([t, me.x, me.v, me.y]);
      while (hist.length > 2 && hist[1][0] < t - react - win) hist.shift();
      let k = hist.length - 1;
      while (k > 0 && hist[k][0] > t - react) k--;
      const seen = hist[k][0] <= t - react ? hist[k] : null;     // what it can see now: you, one reaction time ago
      if (seen) {
        const d = Math.abs(seen[2]) > 1 ? Math.sign(seen[2]) : 0;
        if (d && seenDir && d !== seenDir) revs.push(seen[0]);
        if (d) seenDir = d;
        if (revs.length > 8) revs.shift();
      }
      this.acc += dt;
      const interval = 1 / rate;
      while (this.acc >= interval) {
        this.acc -= interval;
        if (!seen) continue;
        this.shots++;
        const read = rhythm(seen, t);
        let leadX = seen[1] + seen[2] * react * lead;
        if (read) leadX = read.trust * read.x + (1 - read.trust) * leadX;
        // Against a wiggle that stays within about a hitbox (fast short ADAD), people stop chasing and aim at its centre.
        const xs = hist.filter(h => h[0] >= seen[0] - win && h[0] <= seen[0]).map(h => h[1]);
        const spread = Math.max(...xs) - Math.min(...xs);
        const recentRevs = revs.filter(x => x >= seen[0] - win).length;
        const w = Math.min(1, Math.max(0, (recentRevs - 1) / 2)) * Math.min(1, Math.max(0, (2.2 * halfW - spread) / halfW));
        const centerX = xs.reduce((a, b) => a + b, 0) / xs.length;
        const aimX = w * centerX + (1 - w) * leadX + noise * gauss();
        const h = me.keys.crouch ? crouchH : height;
        const aimY = seen[3] + h * .6 + noise * gauss();      // chest height of where it saw you
        if (Math.abs(aimX - me.x) <= halfW && aimY >= me.y && aimY <= me.y + h) { this.hits++; this.lastHit = t; }
      }
    },
    metrics() { return { enemy_shots: this.shots, enemy_hits: this.hits, hit_on_me: this.shots ? this.hits / this.shots : 0 }; },
  };
}

// Frame-time and error percentile helper for reproducible A/B trial exports.
function percentiles(values) {
  if (!Array.isArray(values) || !values.length) return { p50: null, p95: null, p99: null, count: 0, mean: null };
  const sorted = values.filter(v => Number.isFinite(v) && v >= 0).sort((a, b) => a - b);
  if (!sorted.length) return { p50: null, p95: null, p99: null, count: 0, mean: null };
  const pick = q => {
    const idx = Math.min(sorted.length - 1, Math.max(0, Math.ceil(q * sorted.length) - 1));
    return sorted[idx];
  };
  const mean = sorted.reduce((a, b) => a + b, 0) / sorted.length;
  return { p50: pick(0.50), p95: pick(0.95), p99: pick(0.99), count: sorted.length, mean };
}

// Standalone browser preview of the classic accel curve (same formula as accel-proxy.c).
function classicCurveGain(cmPerSec, cfg) {
  const base = cfg && cfg.base != null ? cfg.base : 1.0;
  const offset = cfg && cfg.offset_cm_s != null ? cfg.offset_cm_s : 25.0;
  const ramp = Math.max(1e-6, cfg && cfg.ramp_cm_s != null ? cfg.ramp_cm_s : 35.0);
  const cap = cfg && cfg.cap != null ? cfg.cap : 1.5;
  const x = (cmPerSec - offset) / ramp;
  if (x <= 0) return base;
  return base * (1 + (cap - 1) * (1 - Math.exp(-x * x)));
}

// RFC-4180 CSV serializer for reproducible A/B trial exports.
function trialsToCsv(trials) {
  const cols = [
    'trial_id', 'arm', 'mode', 'seed', 'scenario', 'duration_s',
    'on_target_pct', 'rms_err_deg', 'mean_err_deg', 'err_h_deg', 'err_v_deg',
    'overshoot_count', 'overshoot_deg', 'acquire_s', 'first_acquire_s',
    'frame_p50_ms', 'frame_p95_ms', 'frame_p99_ms', 'frame_samples',
    'accel_curve', 'accel_dpi', 'accel_offset_cm_s', 'accel_ramp_cm_s', 'accel_cap',
    'sens_scale', 'timestamp', 'unadjustedMovement',
  ];
  const esc = v => {
    if (v == null || (typeof v === 'number' && !Number.isFinite(v))) return '';
    const s = String(v);
    return /[",\n\r]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
  };
  const rows = [cols.join(',')];
  for (const t of trials || []) {
    const cfg = t.accel_config || {};
    const ft = t.frame_time_ms || {};
    const row = {
      trial_id: t.id,
      arm: t.arm || '',
      mode: t.mode || '',
      seed: t.seed != null ? t.seed : '',
      scenario: t.scenario || '',
      duration_s: t.duration_s != null ? t.duration_s.toFixed(3) : '',
      on_target_pct: t.on_target != null ? (100 * t.on_target).toFixed(2) : '',
      rms_err_deg: t.rms_err_deg != null ? t.rms_err_deg.toFixed(4) : '',
      mean_err_deg: t.err_deg != null ? t.err_deg.toFixed(4) : '',
      err_h_deg: t.err_h_deg != null ? t.err_h_deg.toFixed(4) : '',
      err_v_deg: t.err_v_deg != null ? t.err_v_deg.toFixed(4) : '',
      overshoot_count: t.overshoot_count != null ? t.overshoot_count : '',
      overshoot_deg: t.overshoot_deg != null ? t.overshoot_deg.toFixed(4) : '',
      acquire_s: t.acquire_s != null ? t.acquire_s.toFixed(4) : '',
      first_acquire_s: t.first_acquire_s != null ? t.first_acquire_s.toFixed(4) : '',
      frame_p50_ms: ft.p50 != null ? ft.p50.toFixed(3) : '',
      frame_p95_ms: ft.p95 != null ? ft.p95.toFixed(3) : '',
      frame_p99_ms: ft.p99 != null ? ft.p99.toFixed(3) : '',
      frame_samples: ft.count != null ? ft.count : '',
      accel_curve: cfg.curve || '',
      accel_dpi: cfg.dpi != null ? cfg.dpi : '',
      accel_offset_cm_s: cfg.offset_cm_s != null ? cfg.offset_cm_s : '',
      accel_ramp_cm_s: cfg.ramp_cm_s != null ? cfg.ramp_cm_s : '',
      accel_cap: cfg.cap != null ? cfg.cap : '',
      sens_scale: t.sens_scale != null ? t.sens_scale : '',
      timestamp: t.timestamp || '',
      unadjustedMovement: t.browser && t.browser.unadjustedMovement,
    };
    rows.push(cols.map(c => esc(row[c])).join(','));
  }
  return rows.join('\n') + '\n';
}

const API = {
  rng, trackSpeed, trackSpeedParts, aimOffsets, aimOnTarget, makePath, makeMover, makeEnemy,
  percentiles, classicCurveGain, trialsToCsv,
};
if (typeof module !== 'undefined' && module.exports) module.exports = API;
else globalThis.TrackPath = API;
