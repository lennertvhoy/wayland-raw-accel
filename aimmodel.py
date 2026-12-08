#!/usr/bin/env python3
"""aimmodel - the physical model behind the mouse-acceleration choices (offline, stdlib only).

Two models, both driven by your recorded input data (the proxy's per-frame and
per-direction recorders, not a hand-written assumption):

1. workspace model  (`aimmodel workspace`)
   The hand lives on a pad of finite width. It drifts (e.g. asymmetric left/right strokes), hits
   the edge, and the player lifts and repositions the mouse. The model Monte-Carlos that loop from
   the recorded stroke lengths and per-direction lift counts and answers the two questions the
   curve cannot: how many lifts a curve causes, and what the pad width buys.

2. decision support (`aimmodel prescreen`, `aimmodel ab-plan`)
   Pre-screen a candidate curve against the complaints it is meant to fix (flicks not snappy,
   running out of mousepad, close-range darts, the Lewis recoil fight) and turn the result into an
   A/B protocol with a pre-registered decision rule, so a human test is spent on a hypothesis the
   model can be wrong about in a stated way.

Everything is offline. Curves are evaluated through the proxy's own `--directions-at`, so every
number is the realised curve and not a design; the live mouse is never touched.

    aimmodel data                      # the recorded dataset the models read
    aimmodel workspace                 # the workspace model: travel, drift, lifts, pad width
    aimmodel prescreen --cand ...      # scorecards for candidate curves
    aimmodel ab-plan --cand ...        # the A/B protocol for the best candidate
    aimmodel validate                  # reproduce the reference benchmark numbers
"""
from __future__ import annotations

import argparse
import atexit
import importlib.machinery
import importlib.util
import json
import math
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from statistics import NormalDist

HOME = Path.home()
ROOT = Path(__file__).resolve().parent
BIN = HOME / '.local/share/finals-mouse-accel/accel-proxy'
CONFIG = HOME / '.config/finals-mouse-accel/config'
STATE = HOME / '.local/state/finals-mouse-accel'
STATS = STATE / 'stats.json'

DEG_PER_COUNT = 0.002          # THE FINALS at in-game sens 2 (the tracktest page's constant)
CM_PER_INCH = 2.54
LEFT, RIGHT, UP, DOWN = 0, 1, 2, 3
DIRECTIONS = ('left', 'right', 'up', 'down')

# The hand-speed grid every curve is probed on: 3-90 cm/s, log-spaced, fine enough that a linear
# interpolation in ln-speed is within 0.05% of the proxy's own monotone-cubic spline.
SPEED_GRID = [3.0 * (90.0 / 3.0) ** (i / 299.0) for i in range(300)]


# --------------------------------------------------------------------------------------------
# the curve, as the proxy realises it
# --------------------------------------------------------------------------------------------

def probe_directions(config, speeds):
    """The proxy's per-direction gain (left, right, up, down) at the given hand speeds.

    Offline: `--directions-at` returns before the proxy touches any device.
    """
    spec = ','.join(f'{s:.6f}' for s in speeds)
    out = subprocess.run([str(BIN), '--config', str(config), '--directions-at', spec],
                         capture_output=True, text=True, check=True).stdout.splitlines()
    rows = [tuple(map(float, row.split())) for row in out if row.strip()]
    if len(rows) != len(speeds):
        raise SystemExit(f'proxy returned {len(rows)} rows for {len(speeds)} speeds')
    return rows


class Curve:
    """A realised curve: the proxy's own gain, sampled on a log-spaced grid and interpolated in ln-speed."""

    def __init__(self, speeds, gains, label='', config_path=None, dpi=None):
        self.speeds = list(speeds)
        self.gains = list(gains)
        self.label = label
        self.config_path = str(config_path) if config_path else None
        self.dpi = dpi
        self._ls = [math.log(s) for s in self.speeds]
        self._lg = [math.log(g) for g in self.gains]

    @classmethod
    def probe(cls, config, direction='right', speeds=None):
        speeds = list(speeds or SPEED_GRID)
        rows = probe_directions(config, speeds)
        idx = {'left': 1, 'right': 2, 'up': 3, 'down': 4}[direction]
        return cls([r[0] for r in rows], [r[idx] for r in rows], label=f'{Path(config).name}:{direction}',
                   config_path=str(config))

    def gain(self, v):
        if v <= self.speeds[0]:
            return self.gains[0]
        if v >= self.speeds[-1]:
            return self.gains[-1]
        ls, lg = self._ls, self._lg
        log_v = math.log(v)
        lo, hi = 0, len(ls) - 1
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if ls[mid] <= log_v:
                lo = mid
            else:
                hi = mid
        t = (log_v - ls[lo]) / (ls[hi] - ls[lo])
        return math.exp(lg[lo] + t * (lg[hi] - lg[lo]))

    def slope(self, v, h=0.4):
        """d ln(gain) / d ln(speed): how much a hand-speed wobble moves the crosshair."""
        if v - h <= 0:
            return 0.0
        a, b = self.gain(v - h), self.gain(v + h)
        if a <= 0 or b <= 0:
            return 0.0
        return (math.log(b) - math.log(a)) / (math.log(v + h) - math.log(v - h))

    def max_slope(self, lo=5.0, hi=60.0, step=0.25):
        worst, at = 0.0, lo
        v = lo
        while v <= hi:
            s = self.slope(v)
            if s > worst:
                worst, at = s, v
            v += step
        return worst, at

    def min_ratio(self, other, lo=3.0, hi=90.0, step=0.25):
        """The lowest gain(this)/gain(other) over the band: below 1.0 means slower than `other` somewhere."""
        worst, at = 10.0, lo
        v = lo
        while v <= hi:
            r = self.gain(v) / other.gain(v)
            if r < worst:
                worst, at = r, v
            v += step
        return worst, at

    def monotone(self, lo=3.0, hi=90.0, step=0.25):
        v = lo
        while v + step <= hi:
            if self.gain(v + step) < self.gain(v) - 1e-9:
                return False
            v += step
        return True


def direction_gains(config, speeds):
    """(left, right, up, down) gains of a config, from the proxy."""
    rows = probe_directions(config, speeds)
    return {d: [r[i] for r in rows] for i, d in enumerate(DIRECTIONS, start=1)}


# --------------------------------------------------------------------------------------------
# the recorded dataset
# --------------------------------------------------------------------------------------------

def counts_per_cm(dpi):
    return dpi / CM_PER_INCH


@dataclass
class Stroke:
    """One recorded one-direction run of the hand."""
    direction: int
    length_cm: float
    peak_cm_s: float
    duration_s: float
    mean_cm_s: float


class StrokeData:
    """What the proxy recorded: per-frame speeds, per-direction strokes, lifts and distances."""

    def __init__(self, stats, device=None):
        self.stats = stats
        self.source = device or 'auto'
        devices = [d for d in stats.get('devices', []) if d.get('dir_run_len') and d.get('dpi')]
        if not devices:
            raise SystemExit('no device with a DPI and per-direction data in this stats file')
        dev = devices[0]
        for d in devices:
            if device and device in d.get('name', ''):
                dev = d
                break
        self.device = dev
        self.name = dev['name']
        self.dpi = dev['dpi']
        self.cpc = counts_per_cm(self.dpi)
        self.speed_edges = dev['speed_edges_cm_s']
        self.speed_frames = dev['speed_frames']
        self.speed_counts = dev['speed_counts']
        self.len_edges = dev['len_edges_cm']
        self.dir_run = dev['dir_run_len']
        self.dir_peak = dev['dir_peak_speeds']
        self.dir_counts = dev['dir_counts']
        self.dir_lifts = dev['dir_lifts']
        self.lifts = dev['lifts']
        self.burst_peaks = dev.get('burst_peaks') or []

    # -- derived quantities ------------------------------------------------------------------

    @property
    def minutes(self):
        """Minutes of movement with the curve active (the mouse polls at 1000 Hz)."""
        return max(sum(self.speed_frames) / 1000.0 / 60.0, 1e-9)

    def distance_cm(self, direction):
        return self.dir_counts[direction] / self.cpc

    def stroke_counts(self, direction):
        return sum(self.dir_run[direction])

    def lift_rate(self):
        """Lifts per minute, sideways only: the pad's width is the constraint, not its depth."""
        return self.lifts[0] / self.minutes

    def side_lift_rate(self):
        return self.lifts[0] / self.minutes

    def side_drift_cm(self):
        """The net sideways drift: how far right the hand ends up over the session."""
        return self.distance_cm(RIGHT) - self.distance_cm(LEFT)

    def side_recovery_cm(self):
        """What one lift gives back: the net drift divided by the sideways lifts.

        This is the number the workspace model needs and the recorded data can give: the hand
        drifts right, the pad stops it, he lifts the mouse and repositions it, and the drift is
        absorbed that way. The aggregate cannot say whether he repositions to a fixed spot or by
        a fixed gesture; both show up here as the same centimetres per lift.
        """
        return self.side_drift_cm() / max(self.lifts[0], 1)

    def band_speeds(self):
        """(edges, mean speed per band, hand distance per band) from the per-frame recorders.

        The mean speed of a band is exact: counts moved per frame, at the mouse's frame rate.
        """
        edges, means, dist = [], [], []
        for i, (count, frames) in enumerate(zip(self.speed_counts, self.speed_frames)):
            if not count or not frames:
                continue
            edges.append(self.speed_edges[i])
            means.append(count / frames * 1000.0 / self.cpc)
            dist.append(count / self.cpc)
        return edges, means, dist

    def burst_profile(self):
        """(peak speed, count) per burst-peak band, for weighting the flick metrics."""
        out = []
        for i, count in enumerate(self.burst_peaks):
            if not count:
                continue
            lo = self.speed_edges[i - 1] if i else 0.5
            hi = self.speed_edges[i]
            out.append((math.sqrt(lo * hi), count))
        return out

    # -- sampling ----------------------------------------------------------------------------

    def _sample_from(self, hist, edges, rng):
        total = sum(hist)
        if not total:
            return None
        pick = rng.uniform(0, total)
        acc = 0.0
        for i, count in enumerate(hist):
            acc += count
            if acc >= pick:
                lo = edges[i - 1] if i else edges[0] / 2.0
                hi = edges[i] if i < len(edges) else edges[-1] * 1.4
                return math.sqrt(lo * hi)
        return None

    def sample_strokes(self, n, rng, duration_s=(0.03, 0.40)):
        """Sample n strokes from the recorded per-direction run lengths and stroke peak speeds.

        The proxy records the two marginals separately, not their joint, so a sampled length and
        peak speed can be physically impossible (8 cm at 5 cm/s would take 2.5 s). Pairs are kept
        only when a half-sine profile of that peak and length fits in a plausible stroke time;
        the rest are resampled. The model reports the same metrics under a rank-paired and a
        rank-antiparallel sampling as well, so a conclusion that depends on the pairing shows up.
        """
        strokes = []
        dirs = [d for d in (LEFT, RIGHT, UP, DOWN) if sum(self.dir_run[d])]
        weights = [sum(self.dir_run[d]) for d in dirs]
        for _ in range(n):
            d = rng.choices(dirs, weights=weights)[0]
            length = None
            peak = None
            for _attempt in range(24):
                length = self._sample_from(self.dir_run[d], self.len_edges, rng)
                peak = self._sample_from(self.dir_peak[d], self.speed_edges, rng)
                if length is None or peak is None:
                    break
                dur = math.pi * length / (2.0 * peak)
                if duration_s[0] <= dur <= duration_s[1]:
                    break
            if not length or not peak:
                continue
            dur = math.pi * length / (2.0 * peak)
            strokes.append(Stroke(direction=d, length_cm=length, peak_cm_s=peak,
                                  duration_s=dur, mean_cm_s=length / dur))
        return strokes

    def sample_strokes_ranked(self, n, rng, anti=False):
        """Strokes with the length and peak histograms paired by rank (long stroke with a fast
        stroke, or against it). A sampling assumption check, not the default."""
        strokes = []
        for d in (LEFT, RIGHT, UP, DOWN):
            lens, peaks = self._expand(self.dir_run[d], self.len_edges), self._expand(self.dir_peak[d], self.speed_edges)
            if not lens or not peaks:
                continue
            k = min(len(lens), len(peaks))
            lens = sorted(lens, reverse=not anti)
            peaks = sorted(peaks, reverse=anti)
            for i in range(k):
                length, peak = lens[i], peaks[i]
                dur = math.pi * length / (2.0 * peak)
                strokes.append(Stroke(direction=d, length_cm=length, peak_cm_s=peak,
                                      duration_s=dur, mean_cm_s=length / dur))
        rng.shuffle(strokes)
        return strokes

    def _expand(self, hist, edges):
        out = []
        for i, count in enumerate(hist):
            if not count:
                continue
            lo = edges[i - 1] if i else edges[0] / 2.0
            hi = edges[i] if i < len(edges) else edges[-1] * 1.4
            value = math.sqrt(lo * hi)
            out.extend([value] * int(count))
        return out


# --------------------------------------------------------------------------------------------
# the travel model: the same screen work, the hand travel it costs
# --------------------------------------------------------------------------------------------

def demand_speed(curve, demand, lo=0.2, hi=400.0):
    """The hand speed at which `curve` delivers `demand` (screen cm/s per hand cm/s).

    The curve's output speed is monotone, so this is a well-defined fixed point: bisect on v.
    """
    if demand <= 0:
        return lo
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        if mid * curve.gain(mid) < demand:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def travel_index(ref, cand, band_speeds, band_distances):
    """Hand travel for the same screen work, relative to the reference curve.

    For every speed band of the recorded hand-distance profile: the screen work it did under the
    reference curve (hand distance x reference gain) has to be produced again under the candidate
    curve, at whatever hand speed the candidate needs for that demand. The ratio of the two hand
    speeds, weighted by the band's share of the hand travel, is the travel index.
    """
    total = sum(band_distances)
    if not total:
        return 1.0
    acc = 0.0
    for v, d in zip(band_speeds, band_distances):
        demand = v * ref.gain(v)
        v2 = demand_speed(cand, demand)
        acc += d * (v2 / v)
    return acc / total


def travel_index_bands(ref, cand, band_speeds, band_distances):
    """The per-band travel ratios behind travel_index(), for the table."""
    out = []
    for v, d in zip(band_speeds, band_distances):
        demand = v * ref.gain(v)
        v2 = demand_speed(cand, demand)
        out.append((v, d, v2, v2 / v))
    return out


HALF_SINE = [math.sin(math.pi * (i + 0.5) / 24.0) for i in range(24)]


def stroke_scale(ref, cand, stroke, cache=None):
    """The factor by which the hand travel of this stroke changes under the candidate curve.

    The stroke's speed profile is a half-sine over its own duration (mean = 2/pi x peak). The
    hand is scaled by `lam`: it covers the same screen work in the same time when
        integral of gain_cand(lam*v) * lam*v  =  integral of gain_ref(v) * v
    which is monotone in lam, so a bisection is exact.
    """
    v_mean = stroke.mean_cm_s
    if v_mean <= 0:
        return 1.0
    key = round(v_mean, 2)
    if cache is not None and key in cache:
        return cache[key]
    prof = [v_mean * s for s in HALF_SINE]
    ref_work = sum(ref.gain(v) * v for v in prof)

    def work(lam):
        return sum(cand.gain(lam * v) * lam * v for v in prof)

    lo, hi = 0.05, 8.0
    if work(hi) < ref_work:
        result = hi
    else:
        for _ in range(60):
            mid = 0.5 * (lo + hi)
            if work(mid) < ref_work:
                lo = mid
            else:
                hi = mid
        result = 0.5 * (lo + hi)
    if cache is not None:
        cache[key] = result
    return result


# --------------------------------------------------------------------------------------------
# the flick and tremor metrics
# --------------------------------------------------------------------------------------------

def flick_metrics(curve, degrees=20.0, peak=25.0, accel_ms=90.0, step_s=0.005, deg_per_cm=None):
    """Seconds and centimetres of hand travel to cover `degrees` of crosshair in a flick.

    The hand ramps to its peak over `accel_ms` (a linear ramp, the 2026-10-20 session's profile)
    and then holds it until the angle is covered.
    """
    if deg_per_cm is None:
        deg_per_cm = DEG_PER_COUNT * curve.dpi / CM_PER_INCH
    n = max(int(accel_ms / (step_s * 1000)), 1)
    travelled = angle = t = 0.0
    for i in range(n):
        v = peak * (i + 1) / n
        travelled += v * step_s
        angle += v * curve.gain(v) * deg_per_cm * step_s
        t += step_s
        if angle >= degrees:
            return t, travelled
    v = peak
    if v <= 0:
        return t, travelled
    extra_t = (degrees - angle) / (v * curve.gain(v) * deg_per_cm)
    return t + extra_t, travelled + v * extra_t


def flick_weighted(curve, ref, burst_profile, degrees=20.0, deg_per_cm=None, min_peak=5.0):
    """Hand travel per `degrees`-degree flick, weighted by the recorded burst-peak distribution.

    `min_peak` is the 2026-10-20 session's convention: a burst that peaks below 5 cm/s is a
    micro-adjustment rather than a flick, and is held at 5 cm/s for the weighting. It is the
    convention the published numbers (5.60 cm against 6.08 cm) were made with.
    """
    total = num = refnum = tnum = reft = 0.0
    for peak, count in burst_profile:
        peak = max(peak, min_peak)
        total += count
        t, cm = flick_metrics(curve, degrees, peak, deg_per_cm=deg_per_cm)
        rt, rcm = flick_metrics(ref, degrees, peak, deg_per_cm=deg_per_cm)
        num += count * cm
        refnum += count * rcm
        tnum += count * t
        reft += count * rt
    if not total:
        return 0.0, 0.0, 0.0, 0.0
    return num / total, refnum / total, tnum / total, reft / total


def tremor_degrees(curve, amp_cm=0.2, hz=10.0, deg_per_cm=None):
    """Crosshair wobble from a hand tremor of `amp_cm` at `hz`, in degrees."""
    if deg_per_cm is None:
        deg_per_cm = DEG_PER_COUNT * curve.dpi / CM_PER_INCH
    v = 2.0 * math.pi * hz * amp_cm
    return amp_cm * curve.gain(v) * deg_per_cm


# --------------------------------------------------------------------------------------------
# the workspace model
# --------------------------------------------------------------------------------------------

@dataclass
class WorkspaceParams:
    """The pad and the lift policy.

    `policy`:
      'gesture' - a lift moves the mouse back by a fixed distance (`shift_cm`), wherever it is.
      'home'    - a lift moves the mouse back to the home spot (`home_cm`).
    The recorded data cannot tell the two apart: both give the same aggregate recovery per lift.
    """
    width_cm: float = 45.0
    home_cm: float = 22.5
    policy: str = 'gesture'
    shift_cm: float = 8.8


@dataclass
class WorkspaceResult:
    strokes: int
    travel_cm: float
    right_cm: float
    left_cm: float
    net_cm: float
    edge_events: int
    edge_rate_per_min: float
    truncated_strokes: int
    lost_cm: float
    lost_deg: float
    minutes: float


def order_strokes(strokes, mode='sweep', rng=None, block=(3, 7)):
    """Put the strokes in a time order.

    The proxy records the per-direction stroke lengths and peak speeds as marginals; the order in
    which the strokes happened is not recorded. That order decides how much the hand's position
    wanders, and the wandering decides how often the pad edge is touched, so the path model is an
    assumption and is named here rather than hidden in the sampler.

      'random' - every stroke where it fell (maximum diffusion).
      'sweep'  - the hand sweeps one way for a few strokes and then comes back, which is what a
                 session looks like: the position oscillates and drifts, it does not diffuse.
    """
    if mode == 'random' or not strokes:
        return list(strokes)
    rng = rng or random.Random(0)
    out = []
    pool = list(strokes)
    rng.shuffle(pool)
    index = 0
    while index < len(pool):
        direction = pool[index].direction
        size = rng.randint(*block)
        block_strokes = []
        while index < len(pool) and len(block_strokes) < size:
            if pool[index].direction == direction:
                block_strokes.append(pool[index])
                index += 1
            else:
                break
        if not block_strokes:                      # the next stroke is the other way: take it alone
            block_strokes = [pool[index]]
            index += 1
        out.extend(block_strokes)
    return out


def simulate_workspace(strokes, scales, params, minutes, deg_per_cm, curve=None, horiz_only=True,
                       total_strokes=None):
    """Monte-Carlo the hand's position on the pad.

    `scales[i]` is the factor by which the candidate curve changes the hand travel of stroke i.
    The strokes are the recorded ones: their screen work is what he actually did under the
    reference curve, and the candidate curve has to produce the same screen work with a
    different amount of hand. When the hand runs out of pad the stroke is cut short: the screen
    work it could not do is lost, and the player lifts the mouse and repositions it.

    `total_strokes` is the number of sideways strokes the session had. The sample is scaled up
    to it, so the counts come out per session and per minute whatever the sample size.
    """
    x = params.home_cm
    travel = right = left = 0.0
    events = truncated = 0
    lost_cm = 0.0
    lost_screen = 0.0
    n = 0
    for stroke, lam in zip(strokes, scales):
        if horiz_only and stroke.direction in (UP, DOWN):
            continue
        n += 1
        want = stroke.length_cm * lam
        sign = 1.0 if stroke.direction == RIGHT else -1.0
        room = (params.width_cm - x) if sign > 0 else x
        if want > room:
            events += 1
            made = max(room, 0.0)
            lost = want - made
            lost_cm += lost
            # the hand travel that could not be made is screen work he never got
            if curve is not None:
                lost_screen += lost * curve.gain(stroke.mean_cm_s)
            travel += made
            if sign > 0:
                right += made
            else:
                left += made
            # the lift: the mouse is picked up, moved back, and put down again
            if params.policy == 'home':
                x = params.home_cm
            else:
                x = min(max(x - sign * params.shift_cm, 0.0), params.width_cm)
        else:
            x += sign * want
            travel += want
            if sign > 0:
                right += want
            else:
                left += want
    scale = 1.0
    if total_strokes and n:
        scale = total_strokes / n
    events = int(round(events * scale))
    travel *= scale
    right *= scale
    left *= scale
    lost_cm *= scale
    lost_screen *= scale
    return WorkspaceResult(strokes=int(round(n * scale)), travel_cm=travel, right_cm=right, left_cm=left,
                           net_cm=right - left, edge_events=events,
                           edge_rate_per_min=events / minutes if minutes else 0.0,
                           truncated_strokes=events, lost_cm=lost_cm,
                           lost_deg=lost_screen * deg_per_cm, minutes=minutes)


def analytic_lift_rate(drift_cm_per_min, recovery_cm):
    """Lifts per minute from the drift and what a lift recovers."""
    if recovery_cm <= 0:
        return float('inf')
    return drift_cm_per_min / recovery_cm


# --------------------------------------------------------------------------------------------
# how many trials a human test needs
# --------------------------------------------------------------------------------------------

def t_quantile(p, df):
    """The t quantile, from the normal quantile by the Cornish-Fisher expansion.

    Accurate enough for df >= 5, which is the range a trial count of 6 to 30 lives in.
    """
    z = NormalDist().inv_cdf(p)
    if df <= 0:
        return z
    g = lambda p_: ((p_ ** 3 + p_) / (4.0 * df)  # noqa: E731
                    + (5.0 * p_ ** 5 + 16.0 * p_ ** 3 + 3.0 * p_) / (96.0 * df ** 2)
                    + (3.0 * p_ ** 7 + 19.0 * p_ ** 5 + 17.0 * p_ ** 3 - 15.0 * p_) / (384.0 * df ** 3))
    return z + g(z)


def paired_differences(results, metric):
    """The paired A-B differences of one metric in a recorded tracktest run."""
    by_seed = {}
    for row in results:
        by_seed.setdefault(row.get('seed'), {})[row.get('variant')] = row.get(metric)
    diffs, means = [], []
    for pair in by_seed.values():
        a, b = pair.get('A'), pair.get('B')
        if a is None or b is None:
            continue
        diffs.append(a - b)
        means.append(0.5 * (a + b))
    return diffs, means


def recorded_runs(state=None):
    """The recorded tracktest runs (one file per session)."""
    state = state or STATE
    return sorted(state.glob('tracktest-*.json'))


def run_noise(metric='err_deg', runs=None):
    """The relative noise of a metric in the recorded runs: the sd of the paired differences
    over the mean of the metric, pooled over the runs.

    When the metric itself was never recorded, `err_deg` is used as the proxy and the result is
    marked as one: the flick scenario's own acquisition-time noise is only known once a flick run
    has been recorded.
    """
    runs = runs if runs is not None else recorded_runs()
    for wanted, proxy in ((metric, False), ('err_deg', True)):
        diffs, means = [], []
        for path in runs:
            try:
                data = json.loads(path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            d, m = paired_differences(data.get('results') or [], wanted)
            diffs.extend(d)
            means.extend(m)
        if len(diffs) < 2 or not means:
            continue
        mean = sum(means) / len(means)
        sd = math.sqrt(sum((d - sum(diffs) / len(diffs)) ** 2 for d in diffs) / (len(diffs) - 1))
        return {'pairs': len(diffs), 'metric': wanted, 'mean': mean, 'sd': sd,
                'relative': sd / abs(mean) if mean else float('inf'), 'runs': len(runs),
                'proxy': proxy}
    return None


def trials_for_effect(relative_noise, effect, power=0.80, alpha=0.05):
    """How many paired trials are needed to see a relative effect of `effect`.

    The critical value depends on the number of trials, so this iterates to a fixed point.
    """
    if not effect:
        return 0
    ratio = relative_noise / abs(effect)
    n = max(int(math.ceil((2.8 * ratio) ** 2)), 2)
    for _ in range(60):
        df = max(n - 1, 1)
        crit = t_quantile(1 - alpha / 2, df) + t_quantile(power, df)
        need = max(int(math.ceil((crit * ratio) ** 2)), 2)
        if need == n:
            break
        n = need
    return n


def min_detectable_effect(relative_noise, n, power=0.80, alpha=0.05):
    """The smallest relative effect `n` paired trials can see."""
    df = max(n - 1, 1)
    crit = t_quantile(1 - alpha / 2, df) + t_quantile(power, df)
    return crit * relative_noise / math.sqrt(n)


# --------------------------------------------------------------------------------------------
# candidate curves
# --------------------------------------------------------------------------------------------

def load_cli_designs():
    """The stored sideways designs from the finals-accel CLI (imported, not copied)."""
    path = ROOT / 'finals-accel'
    loader = importlib.machinery.SourceFileLoader('finals_accel_cli', str(path))
    spec = importlib.util.spec_from_loader('finals_accel_cli', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module.SIDEWAYS, module.SIDEWAYS_FLICK_RAMP, module.SIDEWAYS_FLICK_KNOTS


def flick_weight(v, lo, hi):
    """The proxy's smoothstep in ln-speed for the flick scale."""
    if v <= lo:
        return 0.0
    if v >= hi:
        return 1.0
    x = math.log(v / lo) / math.log(hi / lo)
    return x * x * (3 - 2 * x)


def design_config(base_config, lift, flick=1.0, out_path=None):
    """A config file with the sideways table of a stored design, for the proxy to evaluate."""
    designs, ramp, knots = load_cli_designs()
    design = designs[lift]
    lines = Path(base_config).read_text(encoding='utf-8').splitlines()
    base = 1.0
    for line in lines:
        if line.startswith('base ='):
            base = float(line.split('=')[1])
    keep = [ln for ln in lines if not ln.startswith('x_point ') and not ln.startswith('# sideways:')]
    if flick == 1.0:
        points = design
    else:
        merged = sorted(set([v for v, _ in design] + list(knots)))
        points = []
        for v in merged:
            base_gain = _spline_gain(design, v)
            points.append((v, round(base_gain * (1 + (flick - 1) * flick_weight(v, *ramp)), 4)))
    keep.append('# sideways: lift=%g%s' % (lift, '' if flick == 1.0 else ' flick=%g' % flick))
    for v, g in points:
        keep.append(f'x_point = {v:g} {g / base:.4f}')
    text = '\n'.join(keep) + '\n'
    if out_path:
        Path(out_path).write_text(text, encoding='utf-8')
        return Path(out_path)
    return text


def _spline_gain(points, x):
    """The proxy's table spline (monotone cubic in ln-speed), used to scale a design's flick end."""
    xs = [math.log(p) for p, _ in points]
    ys = [g for _, g in points]
    h = [xs[k + 1] - xs[k] for k in range(len(xs) - 1)]
    d = [(ys[k + 1] - ys[k]) / h[k] for k in range(len(xs) - 1)]
    m = [0.0] * len(xs)
    for k in range(1, len(xs) - 1):
        if d[k - 1] * d[k] > 0:
            w1, w2 = 2 * h[k] + h[k - 1], h[k] + 2 * h[k - 1]
            m[k] = (w1 + w2) / (w1 / d[k - 1] + w2 / d[k])
    if x <= points[0][0]:
        return ys[0]
    if x >= points[-1][0]:
        return ys[-1]
    k = max(i for i in range(len(xs) - 1) if x >= points[i][0])
    t = (math.log(x) - xs[k]) / h[k]
    return ((2 * t ** 3 - 3 * t ** 2 + 1) * ys[k] + (t ** 3 - 2 * t ** 2 + t) * h[k] * m[k]
            + (-2 * t ** 3 + 3 * t ** 2) * ys[k + 1] + (t ** 3 - t ** 2) * h[k] * m[k + 1])


# --------------------------------------------------------------------------------------------
# the session plumbing
# --------------------------------------------------------------------------------------------

def pick_stats(path=None):
    """The stats file to read.

    The live ~/.local/state/finals-mouse-accel/stats.json is rewritten by the running proxy, so
    a session's numbers are only safe in the minute-by-minute snapshots under snapshots/ (the
    proxy's own snapshot at exit is the last of them). Without an explicit path, the newest
    snapshot that holds enough movement is used - and while a tracktest is running, its synthetic
    input is not his hand, so the snapshots from before the tracktest started are preferred.
    """
    if path:
        path = Path(path)
        if not path.exists():
            raise SystemExit(f'no stats file at {path}')
        return path
    snaps = sorted((STATE / 'snapshots').glob('*.json'), key=lambda p: p.stat().st_mtime)
    started = tracktest_started()
    if started:
        before = [s for s in snaps if s.stat().st_mtime < started and has_data(s)]
        if before:
            return before[-1]
    for snap in reversed(snaps):
        if has_data(snap):
            return snap
    if STATS.exists():
        return STATS
    raise SystemExit('no stats file: play with the curve active, then run this again')


def tracktest_started():
    """When the last tracktest started, or None.

    The tracktest drives its own proxy, whose snapshots look like a session but are the page's
    synthetic mouse, not live hand input. The start time is remembered in the state directory,
    because the unit is gone by the time the next session is read.
    """
    mark = STATE / 'aimmodel-tracktest-start'
    try:
        out = subprocess.run(['systemctl', '--user', 'show', 'finals-tracktest.service',
                              '-p', 'ActiveEnterTimestamp', '--value'],
                             capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        out = ''
    match = re.search(r'(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2})', out)
    if match:
        try:
            started = datetime.strptime(f'{match.group(1)} {match.group(2)}', '%Y-%m-%d %H:%M:%S').timestamp()
            mark.write_text(str(started))
            return started
        except ValueError:
            pass
    try:
        return float(mark.read_text().strip())
    except (OSError, ValueError):
        return None


def has_data(path, min_minutes=5.0):
    """True when a stats file holds a session of at least `min_minutes` of movement.

    The running proxy keeps writing snapshots, and a fresh proxy's snapshot holds only a few
    seconds of movement: a session has to be long enough to be worth modelling. The threshold
    keeps the minute-by-minute snapshots of a short tracktest out of the way.
    """
    try:
        stats = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    stats = stats.get('stats', stats)
    for dev in stats.get('devices', []):
        if not dev.get('dpi'):
            continue
        if sum(dev.get('speed_frames') or []) >= min_minutes * 60000:
            return True
    return False


def session_minutes(path):
    try:
        stats = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return 0.0
    stats = stats.get('stats', stats)
    frames = 0
    for dev in stats.get('devices', []):
        frames += sum(dev.get('speed_frames') or [])
    return frames / 60000.0


def stats_time(path):
    """When the session in a stats file was recorded."""
    try:
        stats = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return Path(path).stat().st_mtime
    stats = stats.get('stats', stats)
    return float(stats.get('unix_time') or Path(path).stat().st_mtime)


def pick_ref_config(stats_path, explicit=None):
    """The config that was in force while the stats were recorded.

    The proxy does not record which curve was live, but every config change keeps the previous
    copy at ~/.local/state/finals-mouse-accel/config.before-<stamp>. The config in force at a
    given moment is the content of the backup whose mtime is the first one after it.
    """
    if explicit:
        return Path(explicit)
    when = stats_time(stats_path)
    backups = sorted(STATE.glob('config.before-*'), key=lambda p: p.stat().st_mtime)
    for backup in backups:
        if backup.stat().st_mtime > when:
            return backup
    return CONFIG


def load_data(stats_path, ref_config):
    stats = json.loads(Path(stats_path).read_text(encoding='utf-8'))
    stats = stats.get('stats', stats)
    data = StrokeData(stats)
    ref = Curve.probe(ref_config, 'right')
    ref.dpi = data.dpi
    return data, ref


def deg_per_cm(dpi):
    return DEG_PER_COUNT * dpi / CM_PER_INCH


# --------------------------------------------------------------------------------------------
# the commands
# --------------------------------------------------------------------------------------------

def cmd_data(args):
    stats_path = pick_stats(args.stats)
    ref = pick_ref_config(stats_path, args.ref_config)
    data, _ = load_data(stats_path, ref)
    print(f'stats     : {stats_path} ({time.strftime("%Y-%m-%d %H:%M", time.localtime(stats_path.stat().st_mtime))})')
    print(f'curve     : {ref} (the config in force when the session was recorded)')
    print(f'mouse     : {data.name}, {data.dpi} dpi, {data.cpc:.1f} counts/cm')
    print(f'movement  : {data.minutes:.1f} min of curve-active movement '
          f'({sum(data.speed_frames)} frames at 1000 Hz)')
    if args.sessions:
        print()
        print('  recorded sessions (the proxy snapshots, newest first):')
        snaps = sorted((STATE / 'snapshots').glob('*.json'), key=lambda p: p.stat().st_mtime, reverse=True)
        for snap in snaps[:args.sessions]:
            minutes = session_minutes(snap)
            mark = '*' if snap == stats_path else ' '
            print(f'   {mark} {snap.name}  {minutes:6.1f} min  '
                  f'{time.strftime("%Y-%m-%d %H:%M", time.localtime(snap.stat().st_mtime))}')
        print('    (* the one this run reads; pass --stats FILE to pin another)')
    print()
    total = sum(data.distance_cm(i) for i in range(4))
    if not total:
        print('this stats file holds no movement')
        return 1
    for i, name in enumerate(DIRECTIONS):
        d = data.distance_cm(i)
        print(f'  {name:<5} {d:9.1f} cm  {100 * d / total:5.1f}% of all travel   '
              f'{data.stroke_counts(i):5d} strokes   {data.dir_lifts[i]:4d} lift-like repeats')
    print(f'  net sideways drift: {data.side_drift_cm():+.1f} cm '
          f'({data.side_drift_cm() / data.minutes:+.1f} cm/min)')
    print(f'  lift-like repeats: {sum(data.lifts)} sideways {data.lifts[0]} '
          f'({data.lift_rate():.2f}/min sideways, {sum(data.lifts) / data.minutes:.2f}/min all)')
    print(f'  what a sideways lift recovers: {data.side_recovery_cm():.2f} cm '
          f'(the net drift divided by the sideways lifts)')
    print(f'  -> the lift rate is that balance: {analytic_lift_rate(data.side_drift_cm() / data.minutes, data.side_recovery_cm()):.2f}/min '
          f'(observed {data.lift_rate():.2f}/min)')
    print()
    edges, means, dist = data.band_speeds()
    total_d = sum(dist)
    print('  hand distance per speed band (the profile the travel model reads):')
    for i, (v, d) in enumerate(zip(means, dist)):
        lo = edges[i - 1] if i else 0.0
        print(f'    {lo:5.1f}-{edges[i]:5.1f} cm/s   mean {v:6.2f} cm/s   {d:8.1f} cm  {100 * d / total_d:5.1f}%')
    return 0


def cmd_workspace(args):
    stats_path = pick_stats(args.stats)
    ref_path = pick_ref_config(stats_path, args.ref_config)
    data, ref = load_data(stats_path, ref_path)
    edges, means, dist = data.band_speeds()
    dpc = deg_per_cm(data.dpi)
    rng = random.Random(args.seed)

    print(f'curve in force during the session: {ref_path}')
    cand = candidate_curve(args)
    if cand is None:
        cand = Curve.probe(CONFIG, 'right')
        cand.dpi = data.dpi
        print(f'candidate curve                  : {CONFIG} (the live config)')
    else:
        print(f'candidate curve                  : {cand.label}')

    index = travel_index(ref, cand, means, dist)
    print()
    print(f'hand travel for the same screen work: {index:.4f} of the recorded curve '
          f'({100 * (index - 1):+.1f}%)')
    print('  per band (recorded speed -> the speed the candidate needs for the same demand):')
    for v, d, v2, ratio in travel_index_bands(ref, cand, means, dist):
        print(f'    {v:6.2f} cm/s  {d:7.1f} cm  ->  {v2:6.2f} cm/s   x{ratio:.3f}')

    strokes = data.sample_strokes(args.sims, rng)
    cache = {}
    scales = [stroke_scale(ref, cand, s, cache) for s in strokes]
    drift = data.side_drift_cm()
    recovery = data.side_recovery_cm()
    drift_rate = drift / data.minutes
    total_strokes = data.stroke_counts(LEFT) + data.stroke_counts(RIGHT)

    print()
    print(f'workspace (Monte-Carlo, {len(strokes)} strokes, seed {args.seed}):')
    print(f'  recorded net drift: {drift:+.1f} cm over {data.minutes:.1f} min ({drift_rate:+.1f} cm/min)')
    print(f'  a lift recovers {recovery:.2f} cm on average (the net drift over the sideways lift count)')
    print(f'  -> the recorded lift rate is that balance: {data.lift_rate():.2f}/min. The candidate curve')
    scaled_drift = drift * index
    new_rate = analytic_lift_rate(scaled_drift / data.minutes, recovery)
    change = (100 * (new_rate / data.lift_rate() - 1)) if data.lift_rate() else 0.0
    print(f'     scales it: the drift becomes {scaled_drift:+.1f} cm ({scaled_drift / data.minutes:+.1f} cm/min)')
    print(f'     -> {new_rate:.2f} lifts/min ({change:+.0f}%), if a lift keeps')
    print('        recovering the same distance. That is the prediction the next session can check.')

    print()
    print(f'  pad width sweep (usable width, {args.policy} policy, {recovery:.1f} cm recovered per lift):')
    print('  the reference curve is simulated beside the candidate, so the ratio is what carries over:')
    for mode in ('sweep', 'random'):
        ordered = order_strokes(strokes, mode, rng)
        base_scales = [1.0] * len(ordered)
        print(f'    path model: {mode}')
        print('      width   events/min (ref -> cand)   cut short (ref -> cand)   travel lost')
        for width in (30, 40, 45, 50, 60, 80):
            params = WorkspaceParams(width_cm=width, home_cm=width / 2.0, policy=args.policy,
                                     shift_cm=recovery)
            a = simulate_workspace(ordered, base_scales, params, data.minutes, dpc, curve=ref,
                                   total_strokes=total_strokes)
            b = simulate_workspace(ordered, scales, params, data.minutes, dpc, curve=cand,
                                   total_strokes=total_strokes)
            print(f'      {width:4d} cm   {a.edge_rate_per_min:6.2f} -> {b.edge_rate_per_min:6.2f} '
                  f'({b.edge_rate_per_min / max(a.edge_rate_per_min, 1e-9):.2f}x)      '
                  f'{a.truncated_strokes:4d} -> {b.truncated_strokes:4d}          '
                  f'{a.lost_cm:7.1f} -> {b.lost_cm:7.1f} cm')
    print()
    print('  the absolute rate in that table is an artefact of the path model: the proxy records the')
    print('  stroke lengths and peak speeds as marginals, not their order in time, and the order is')
    print('  what decides how often the edge is touched. The lift rate that can be predicted from the')
    print('  data is the balance above (the drift against what a lift recovers); the table says what')
    print('  the width buys (travel that is not lost) and that the direction of every effect holds.')
    implied = implied_width(strokes, scales, data, recovery, args.policy, cand, dpc, args.path,
                            total_strokes)
    if implied > 120.0:
        print(f'  no plausible width reproduces the observed lift rate under the {args.path} path model')
        print(f'  (it would need {implied:.0f} cm): the recorded strokes cannot be an uncorrected random')
        print('  walk in time, so the hand is bounded and corrective. The lift rate comes from the')
        print('  balance above, not from the simulation.')
    else:
        print(f'  the width at which the {args.path} path model reproduces the observed lift rate: {implied:.1f} cm')
    return 0


def implied_width(strokes, scales, data, recovery, policy, curve=None, dpc=1.0, path='sweep',
                  total_strokes=None):
    """The usable width at which the model reproduces the observed lift rate."""
    target = data.lift_rate()
    ordered = order_strokes(strokes, path, random.Random(20261020))
    lo, hi = 5.0, 400.0
    for _ in range(40):
        mid = 0.5 * (lo + hi)
        params = WorkspaceParams(width_cm=mid, home_cm=mid / 2.0, policy=policy, shift_cm=recovery)
        res = simulate_workspace(ordered, scales, params, data.minutes, dpc, curve=curve,
                                  total_strokes=total_strokes)
        if res.edge_rate_per_min > target:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def candidate_curve(args):
    """The candidate curve: a config file, or a stored design (--design LIFT)."""
    if args.cand and args.cand != '-':
        path = Path(args.cand)
        if not path.exists():
            raise SystemExit(f'no such config: {path}')
        curve = Curve.probe(path, 'right')
        curve.label = str(path)
        return curve
    if getattr(args, 'design', None):
        tmp = tempfile.mkdtemp(prefix='aimmodel-')
        atexit.register(shutil.rmtree, tmp, True)
        path = design_config(CONFIG, args.design, args.flick, Path(tmp) / 'c')
        curve = Curve.probe(path, 'right')
        curve.label = f'design {args.design} flick {args.flick:g}'
        return curve
    return None


def cmd_prescreen(args):
    stats_path = pick_stats(args.stats)
    ref_path = pick_ref_config(stats_path, args.ref_config)
    data, ref = load_data(stats_path, ref_path)
    edges, means, dist = data.band_speeds()
    dpc = deg_per_cm(data.dpi)
    bursts = data.burst_profile()
    drift = data.side_drift_cm()
    recovery = data.side_recovery_cm()

    candidates = []
    if args.cand:
        candidates.append((Path(args.cand).name, Path(args.cand)))
    for lift in args.designs:
        candidates.append((f'design {lift} (flick {args.flick:g})', None))
    if not candidates:
        candidates.append((str(CONFIG), Path(CONFIG)))

    with tempfile.TemporaryDirectory(prefix='aimmodel-') as tmp:
        for name, path in candidates:
            if path is not None:
                cand = Curve.probe(path, 'right')
            else:
                lift = float(name.split()[1])
                p = design_config(CONFIG, lift, args.flick, Path(tmp) / f'design-{lift}')
                cand = Curve.probe(p, 'right')
            cand.dpi = data.dpi
            report(data, ref, cand, name, means, dist, bursts, dpc, drift, recovery, args)
    return 0


def report(data, ref, cand, name, means, dist, bursts, dpc, drift, recovery, args):
    index = travel_index(ref, cand, means, dist)
    cm, refcm, t, reft = flick_weighted(cand, ref, bursts, deg_per_cm=dpc)
    slope, at = cand.max_slope()
    rslope, rat = ref.max_slope()
    tremor = tremor_degrees(cand, deg_per_cm=dpc)
    rtremor = tremor_degrees(ref, deg_per_cm=dpc)
    worst, worst_at = cand.min_ratio(ref)
    mono = cand.monotone()
    up_down_same = vertical_unchanged(ref, cand)
    lift_rate = analytic_lift_rate(drift * index / data.minutes, recovery)

    print()
    print(f'=== {name} ===')
    print(f'  hand travel for the same screen work   {index:.4f}  ({100 * (index - 1):+.1f}% vs the recorded curve)')
    print(f'  hand travel per 20-degree flick        {cm:.2f} cm  (recorded curve {refcm:.2f} cm, '
          f'{100 * (cm / refcm - 1):+.0f}%)')
    print(f'  time for a 20-degree flick             {t:.3f} s  (recorded curve {reft:.3f} s, '
          f'{100 * (t / reft - 1):+.0f}%)')
    print(f'  steepest log-slope                     {slope:.2f} at {at:.1f} cm/s  '
          f'(recorded curve {rslope:.2f} at {rat:.1f} cm/s)')
    print(f'    a 10% hand-speed wobble moves the crosshair {100 * slope:.0f}% '
          f'(recorded curve {100 * rslope:.0f}%)')
    print(f'  tremor wobble (0.2 cm at 10 Hz)        {tremor:.2f} deg  (recorded curve {rtremor:.2f} deg, '
          f'{100 * (tremor / rtremor - 1):+.0f}%)')
    print(f'  slowest point relative to the recorded curve  x{worst:.3f} at {worst_at:.1f} cm/s  '
          f'({"never slower" if worst >= 0.999 else "SLOWER SOMEWHERE"})')
    print(f'  gain monotone                          {mono}')
    print(f'  up/down unchanged                      {up_down_same}')
    print(f'  predicted lift rate                    {lift_rate:.2f}/min  '
          f'(recorded {data.lift_rate():.2f}/min, {100 * (lift_rate / data.lift_rate() - 1):+.0f}%)')
    print('  verdict:')
    for line in verdict(ref, cand, index, cm / refcm, t / reft, slope / rslope, tremor / rtremor,
                        worst, mono, up_down_same, lift_rate / data.lift_rate()):
        print(f'    {line}')


def vertical_unchanged(ref, cand, tol=1e-9):
    """True when the candidate leaves the vertical gains exactly as the reference has them.

    The sideways table is only read for REL_X, so a candidate that only touches `x_point` cannot
    move the vertical. This is the check that says so, on the proxy's own numbers.
    """
    if not ref.config_path or not cand.config_path:
        return True
    speeds = [3.0 + i for i in range(88)]
    a = probe_directions(ref.config_path, speeds)
    b = probe_directions(cand.config_path, speeds)
    return all(abs(x[3] - y[3]) <= tol and abs(x[4] - y[4]) <= tol for x, y in zip(a, b))


def verdict(ref, cand, index, flick_cm_ratio, flick_t_ratio, slope_ratio, tremor_ratio, worst, mono,
            up_down_same, lift_ratio):
    """The decision rule: aim complaints evaluated one line each."""
    out = []
    if flick_t_ratio <= 0.95:
        out.append('flicks: faster acquisition, the "not snappy" complaint should improve')
    elif flick_t_ratio >= 1.02:
        out.append('flicks: SLOWER acquisition, that is the complaint it was supposed to fix')
    else:
        out.append('flicks: no real change in acquisition time')
    if lift_ratio <= 0.95:
        out.append('pad: fewer lifts predicted, the "running out of mousepad" complaint should improve')
    elif lift_ratio >= 1.05:
        out.append('pad: MORE lifts predicted, that is the complaint it was supposed to fix')
    else:
        out.append('pad: no real change in the lift rate')
    if slope_ratio <= 0.95:
        out.append('steadiness: flatter, a hand-speed wobble moves the crosshair less '
                   '(the opposite of "close range darts")')
    elif slope_ratio >= 1.05:
        out.append('steadiness: STEEPER, a wobble moves the crosshair more')
    else:
        out.append('steadiness: the slope is unchanged')
    if tremor_ratio >= 1.10:
        out.append('cost: the tremor wobble grows by '
                   f'{100 * (tremor_ratio - 1):.0f}% (this is the price of a flatter curve)')
    if worst < 0.999:
        out.append(f'FAIL: the curve is slower than the recorded one at {100 * (1 - worst):.1f}%')
    if not mono:
        out.append('FAIL: the gain is not monotone')
    if not up_down_same:
        out.append('FAIL: the vertical gains changed, the recoil fight would be disturbed')
    if not out:
        out.append('nothing to say')
    return out


def cmd_ab_plan(args):
    stats_path = pick_stats(args.stats)
    ref_path = pick_ref_config(stats_path, args.ref_config)
    data, ref = load_data(stats_path, ref_path)
    edges, means, dist = data.band_speeds()
    dpc = deg_per_cm(data.dpi)
    bursts = data.burst_profile()
    drift = data.side_drift_cm()
    recovery = data.side_recovery_cm()
    cand = candidate_curve(args)
    if cand is None:
        cand = Curve.probe(CONFIG, 'right')
        cand.dpi = data.dpi

    print('A/B plan for the candidate curve')
    print(f'  candidate   : {cand.label}')
    print(f'  reference   : {ref_path} (the curve in force during the recorded session)')
    index = travel_index(ref, cand, means, dist)
    cm, refcm, t, reft = flick_weighted(cand, ref, bursts, deg_per_cm=dpc)
    slope, at = cand.max_slope()
    rslope, _ = ref.max_slope()
    print()
    print('  the hypothesis, in numbers (all modelled, none measured):')
    print(f'    H1  a 20-degree flick takes {100 * (t / reft - 1):+.0f}% of the time and '
          f'{100 * (cm / refcm - 1):+.0f}% of the hand travel')
    print(f'    H2  the same screen work needs {100 * (index - 1):+.1f}% of the hand travel')
    print(f'    H3  a 10% hand-speed wobble moves the crosshair {100 * slope:.0f}% '
          f'(was {100 * rslope:.0f}%)')
    print()
    print('  the protocol:')
    print(f'    scenario : {args.scenario} (the one the complaints are about)')
    print(f'    pairs    : {args.trials} (the page holds one A and one B per pair, same seed)')
    print('    order    : the page alternates ABBA, the variant is never sent to the page')
    print('    live     : the candidate is written into the config, the reference into the B file')
    print()
    print('  can the planned test answer the question?')
    noise = run_noise(args.noise_metric)
    margin = args.margin
    if noise is None:
        print('    no recorded tracktest runs to estimate the noise from')
    else:
        effect = abs(t / reft - 1.0)
        need = trials_for_effect(noise['relative'], effect) if effect > 0 else 0
        mde = min_detectable_effect(noise['relative'], args.trials)
        if not margin:
            margin = 100.0 * mde
        print(f'    the recorded runs ({noise["pairs"]} pairs over {noise["runs"]} sessions, '
              f'metric {noise["metric"]}) have a paired noise of {100 * noise["relative"]:.1f}%'
              + ('  (a proxy: the flick scenario has no recorded run yet, so the error metric stands in)'
                 if noise['proxy'] else ''))
        print(f'    the model predicts a change of {100 * (t / reft - 1):+.0f}% in the flick acquisition time')
        print(f'    with {args.trials} pairs the test can see a change of {100 * mde:.1f}% or more')
        if need and need > args.trials:
            minutes = need * (2 * 20.0 + 8.0) / 60.0        # two 20 s trials plus the gap, per pair
            print(f'    -> UNDERPOWERED: {need} pairs are needed to see {100 * (t / reft - 1):+.0f}% '
                  f'(about {minutes:.0f} minutes of testing)')
            print(f'       so the {args.trials}-pair test cannot settle the model\'s prediction; it can only')
            print(f'       rule out a difference of {100 * mde:.1f}% or more. Either run more pairs, or')
            print(f'       decide on the model and use the test as a safety check, not as the evidence.')
        else:
            print(f'    -> powered: {args.trials} pairs are enough for a {100 * (t / reft - 1):+.0f}% effect')
    print()
    print('  the decision rule, fixed before the first trial:')
    print(f'    keep the candidate if the paired mean {args.metric} is better by more than '
          f'{margin:.1f}% and the 95% interval excludes 0;')
    print('    otherwise keep the recorded curve. Either way the numbers decide, not the feeling.')
    print()
    print('  reversal (one command, exact):')
    print('    finals-accel sideways --lift 1.2 --flick 1.1')
    print()
    print('  the B file for this plan (the reference curve, in the tracktest\'s format):')
    for line in sideways_table(ref.config_path):
        print(f'    {line}')
    return 0


def sideways_table(config_path):
    """The `x_point` lines of a config, in the tracktest B-file format."""
    if not config_path:
        return []
    out = []
    for line in Path(config_path).read_text(encoding='utf-8').splitlines():
        if line.startswith('x_point ='):
            _, _, value = line.partition('=')
            out.append(' '.join(value.split()))
    return out


def cmd_check(args):
    """Check the model's prediction against a later session.

    The workspace model makes one falsifiable prediction from a session: with a hotter curve the
    hand travels less, the rightward drift falls by the same share, and (if a lift recovers the
    same distance) the lift rate falls with it. This command compares that prediction with what
    a later session actually recorded.
    """
    new_path = Path(args.stats) if args.stats else pick_stats(None)
    ref_path = pick_ref_config(new_path, args.ref_config)
    new_data, new_curve = load_data(new_path, ref_path)
    base_path = Path(args.base) if args.base else pick_stats(None)
    base_ref = pick_ref_config(base_path, args.base_config)
    base_data, base_curve = load_data(base_path, base_ref)

    edges, means, dist = base_data.band_speeds()
    index = travel_index(base_curve, new_curve, means, dist)
    recovery = base_data.side_recovery_cm()
    predicted_drift = base_data.side_drift_cm() * index
    predicted_rate = analytic_lift_rate(predicted_drift / base_data.minutes, recovery)

    print(f'base session : {base_path}')
    print(f'               {base_ref}')
    print(f'               {base_data.minutes:.1f} min, drift {base_data.side_drift_cm():+.1f} cm '
          f'({base_data.side_drift_cm() / base_data.minutes:+.1f} cm/min), '
          f'{base_data.lift_rate():.2f} lifts/min, {recovery:.2f} cm recovered per lift')
    print(f'new session  : {new_path}')
    print(f'               {ref_path}')
    print(f'               {new_data.minutes:.1f} min, drift {new_data.side_drift_cm():+.1f} cm '
          f'({new_data.side_drift_cm() / new_data.minutes:+.1f} cm/min), '
          f'{new_data.lift_rate():.2f} lifts/min')
    print()
    print(f'  the model: the new curve needs {100 * (index - 1):+.1f}% of the hand travel, so the drift')
    print(f'  should fall to {predicted_drift:+.1f} cm and the lift rate to {predicted_rate:.2f}/min')
    actual_drift_rate = new_data.side_drift_cm() / new_data.minutes
    actual_rate = new_data.lift_rate()
    print(f'  measured : the drift is {actual_drift_rate:+.1f} cm/min and the lift rate {actual_rate:.2f}/min')
    if predicted_rate > 0:
        error = (actual_rate - predicted_rate) / predicted_rate
        print(f'  the lift rate is {100 * error:+.0f}% away from the prediction')
        if abs(error) <= 0.25:
            print('  -> the prediction holds (the difference is within a quarter)')
        else:
            print('  -> the prediction does not hold: the recovery per lift is probably not')
            print('     constant, or the path of the strokes changed. The travel model still does;')
            print('     the lift-rate part of it does not.')
    return 0


def cmd_validate(args):
    """Reproduce the numbers the 2026-10-20 session published, from the recorded data."""
    stats_path = pick_stats(args.stats)
    ref_path = pick_ref_config(stats_path, args.ref_config)
    data, ref = load_data(stats_path, ref_path)
    edges, means, dist = data.band_speeds()
    dpc = deg_per_cm(data.dpi)
    bursts = data.burst_profile()
    new_path = Path(args.new_config) if args.new_config else CONFIG
    new = Curve.probe(new_path, 'right')
    new.dpi = data.dpi

    print('published 2026-10-20 (design 1.3 against the curve of 1.2/1.1):')
    print('  same screen work needs 7.8% less hand travel        (published 0.922)')
    index = travel_index(ref, new, means, dist)
    print(f'  this model                                          {index:.4f}  ({100 * (index - 1):+.1f}%)')
    print('  a 20-degree flick at a 15 cm/s hand peak: 0.399 s / 5.3 cm   (published)')
    t, cm = flick_metrics(ref, 20.0, 15.0, deg_per_cm=dpc)
    print(f'    recorded curve  {t:.3f} s  {cm:.1f} cm')
    t2, cm2 = flick_metrics(new, 20.0, 15.0, deg_per_cm=dpc)
    print(f'    design 1.3      {t2:.3f} s  {cm2:.1f} cm')
    print('  weighted over his burst peaks: 5.60 cm against 6.08 cm   (published)')
    w, rw, _, _ = flick_weighted(new, ref, bursts, deg_per_cm=dpc)
    print(f'    recorded curve  {rw:.2f} cm')
    print(f'    design 1.3      {w:.2f} cm')
    print('  weighted over the flick-like bursts only (peak above 10 cm/s):')
    fast = [(p, c) for p, c in bursts if p >= 10.0]
    w2, rw2, _, _ = flick_weighted(new, ref, fast, deg_per_cm=dpc)
    print(f'    recorded curve  {rw2:.2f} cm   design 1.3 {w2:.2f} cm '
          f'({100 * (w2 / rw2 - 1):+.0f}%)')
    print('  steepest log-slope: 1.54 against 1.31   (published)')
    print(f'    recorded curve  {ref.max_slope()[0]:.2f}')
    print(f'    design 1.3      {new.max_slope()[0]:.2f}')
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='cmd', required=True)

    def common(p):
        p.add_argument('--stats', help='the proxy stats file (default: the live one)')
        p.add_argument('--ref-config', help='the curve in force when the session was recorded '
                                            '(default: the backup the stats fall between)')
        return p

    p = common(sub.add_parser('data', help='the recorded dataset the models read'))
    p.add_argument('--sessions', type=int, default=0, help='also list the recorded sessions')
    p.set_defaults(fn=cmd_data)

    p = common(sub.add_parser('workspace', help='the workspace model: travel, drift, lifts, pad width'))
    p.add_argument('--cand', help='a config file to compare against (default: the live config)')
    p.add_argument('--design', type=float, help='a stored sideways design (1.0-1.3) to compare against')
    p.add_argument('--flick', type=float, default=1.0)
    p.add_argument('--sims', type=int, default=20000)
    p.add_argument('--seed', type=int, default=20261020)
    p.add_argument('--policy', choices=('gesture', 'home'), default='gesture')
    p.add_argument('--path', choices=('sweep', 'random'), default='sweep',
                   help='how the strokes are put in time order (the proxy does not record it)')
    p.set_defaults(fn=cmd_workspace)

    p = common(sub.add_parser('prescreen', help='scorecards for candidate curves'))
    p.add_argument('--cand', help='a config file to screen')
    p.add_argument('--designs', type=float, nargs='*', default=[], help='stored designs to screen')
    p.add_argument('--flick', type=float, default=1.0)
    p.set_defaults(fn=cmd_prescreen)

    p = common(sub.add_parser('ab-plan', help='the A/B protocol for a candidate curve'))
    p.add_argument('--cand', help='a config file (default: the live config)')
    p.add_argument('--design', type=float)
    p.add_argument('--flick', type=float, default=1.0)
    p.add_argument('--scenario', default='flick')
    p.add_argument('--trials', type=int, default=12)
    p.add_argument('--metric', default='acquire time')
    p.add_argument('--noise-metric', default='err_deg',
                   help='the recorded metric the noise is estimated from')
    p.add_argument('--margin', type=float, default=0.0,
                   help='the decision margin in percent (default: the smallest effect the planned '
                        'test can actually see)')
    p.set_defaults(fn=cmd_ab_plan)

    p = common(sub.add_parser('check', help='check the model prediction against a later session'))
    p.add_argument('--base', help='the session the prediction is made from (default: the newest)')
    p.add_argument('--base-config', help='the curve in force during the base session')
    p.set_defaults(fn=cmd_check)

    p = common(sub.add_parser('validate', help='reproduce the numbers published on 2026-10-20'))
    p.add_argument('--new-config', help='the candidate config (default: the live one)')
    p.set_defaults(fn=cmd_validate)

    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == '__main__':
    sys.exit(main())
