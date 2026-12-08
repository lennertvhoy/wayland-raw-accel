"""Regression coverage for accel-proxy.c.

Everything runs through the proxy's `--pipe` mode on synthetic struct input_event streams, so no
real mouse is grabbed, no uinput device is created and the live cursor is never touched. The one
service-mode test uses a device name that cannot exist and `mode = off`.
"""
import json
import math
from pathlib import Path
import random
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import threading
import time
import unittest

SRC = Path(__file__).resolve().parents[1] / "accel-proxy.c"
EV = struct.Struct("llHHi")
EV_SYN, EV_KEY, EV_REL = 0, 1, 2
SYN_REPORT, SYN_DROPPED = 0, 3
REL_X, REL_Y, REL_WHEEL = 0, 1, 8
BTN_LEFT = 0x110

CONFIG = """device = Test Mouse That Does Not Exist
dpi = 800
mode = always
base = 1.0
offset_cm_s = 30
ramp_cm_s = 40
cap = 1.5
window_ms = 5
"""


RAMP_POINTS = [(3, 0.720), (9, 0.720), (10.7, 0.749), (12.7, 0.834), (15.2, 0.976), (18, 1.144), (21.5, 1.311),
               (25.6, 1.479), (30.4, 1.646), (36.2, 1.814), (43.1, 1.978), (51.3, 2.112), (61, 2.210), (72.6, 2.273),
               (86.4, 2.299), (102.8, 2.300), (108, 2.300)]


def table_gain(points, cm_s, base=1.0):
    """Independent monotone cubic (Fritsch-Carlson/Butland) in ln-speed with flat tails, as documented."""
    xs, ys = [math.log(v) for v, _ in points], [g for _, g in points]
    n = len(points)
    h = [xs[k + 1] - xs[k] for k in range(n - 1)]
    d = [(ys[k + 1] - ys[k]) / h[k] for k in range(n - 1)]
    m = [0.0] * n
    for k in range(1, n - 1):
        if d[k - 1] * d[k] > 0:
            w1, w2 = 2 * h[k] + h[k - 1], h[k] + 2 * h[k - 1]
            m[k] = (w1 + w2) / (w1 / d[k - 1] + w2 / d[k])
    if cm_s <= points[0][0]:
        return base * ys[0]
    if cm_s >= points[-1][0]:
        return base * ys[-1]
    k = max(i for i in range(n - 1) if cm_s >= points[i][0])
    t = (math.log(cm_s) - xs[k]) / h[k]
    return base * ((2 * t ** 3 - 3 * t ** 2 + 1) * ys[k] + (t ** 3 - 2 * t ** 2 + t) * h[k] * m[k]
                   + (-2 * t ** 3 + 3 * t ** 2) * ys[k + 1] + (t ** 3 - t ** 2) * h[k] * m[k + 1])


def build(directory):
    exe = Path(directory) / "accel-proxy"
    subprocess.run(["gcc", "-O2", "-Wall", "-Wextra", "-o", str(exe), str(SRC), "-lm"], check=True)
    return exe


def pack(frames):
    """frames: [(t_ms, dx, dy, extras)] -> bytes. extras: [(type, code, value)] sent in the frame."""
    out = bytearray()
    for t_ms, dx, dy, extras in frames:
        sec, usec = divmod(int(round(t_ms * 1000)), 1_000_000)
        for etype, code, value in extras:
            out += EV.pack(sec, usec, etype, code, value)
        if dx:
            out += EV.pack(sec, usec, EV_REL, REL_X, dx)
        if dy:
            out += EV.pack(sec, usec, EV_REL, REL_Y, dy)
        out += EV.pack(sec, usec, EV_SYN, SYN_REPORT, 0)
    return bytes(out)


def unpack(data):
    return [EV.unpack_from(data, i) for i in range(0, len(data), EV.size)]


def frame_motion(events):
    """Group events into per-SYN_REPORT frames -> list of (dx, dy, others)."""
    frames, dx, dy, others = [], 0, 0, []
    for _s, _u, etype, code, value in events:
        if etype == EV_REL and code == REL_X:
            dx += value
        elif etype == EV_REL and code == REL_Y:
            dy += value
        elif etype == EV_SYN and code == SYN_REPORT:
            frames.append((dx, dy, others))
            dx, dy, others = 0, 0, []
        else:
            others.append((etype, code, value))
    return frames


def sync_gain(cm_s, base=1.0, sync=35.0, motivity=1.4, gamma=1.0, smooth=0.5):
    if cm_s <= 0:
        return base / motivity
    x = gamma * math.log(cm_s / sync)
    s = (1.0 if x > 0 else -1.0 if x < 0 else 0.0) if smooth <= 0 else math.tanh(x / (2 * smooth))
    return base * motivity ** s


def y_extra(vy_cm, py, down=(1.25, 12.0, 45.0), up=(1.10, 12.0, 45.0)):
    """Independent statement of the documented vertical extra: it reads the vertical component's own speed, smoothstep in
    ln-speed from 1.0 at the ramp start to the boost at the ramp end; down and up each have their own boost and ramp."""
    if py == 0:
        return 1.0
    boost, lo, hi = down if py > 0 else up
    s = 0.0 if vy_cm <= lo else 1.0 if vy_cm >= hi else (lambda x: x * x * (3 - 2 * x))(math.log(vy_cm / lo) / math.log(hi / lo))
    return 1 + (boost - 1) * s


def x_extra(vx_cm, px, left=(1.0, 12.0, 45.0), right=(1.0, 12.0, 45.0)):
    """Independent statement of the horizontal extras: same shape as the vertical ones, left and right independent."""
    return y_extra(vx_cm, -px, down=left, up=right)


def reference(frames, dpi=800.0, base=1.0, offset=30.0, ramp=40.0, cap=1.5, window=5.0, gain=None, yextra=None, xextra=None,
              yfollow=1.0, ydownfollow=1.0, xgain=None):
    """Independent Python statement of the documented curve, used for parity checks."""
    v, vx, vy, last, rx, ry, out = 0.0, 0.0, 0.0, None, 0.0, 0.0, []
    for t_ms, dx, dy, _extras in frames:
        if dx == 0 and dy == 0:
            # Button/wheel-only frames carry no motion: the proxy leaves the speed estimate alone.
            out.append((0, 0, 1.0))
            continue
        t = int(round(t_ms * 1000)) / 1000.0
        dt = 1000.0 if last is None else max(t - last, 0.05)
        last = t
        mag = math.hypot(dx, dy)
        dtr = 1.0 if dt > 4.0 else dt
        v = v * math.exp(-dt / window) + (mag / dtr) * (1 - math.exp(-dtr / window))
        vx = vx * math.exp(-dt / window) + (abs(dx) / dtr) * (1 - math.exp(-dtr / window))
        vy = vy * math.exp(-dt / window) + (abs(dy) / dtr) * (1 - math.exp(-dtr / window))
        cm_s = v * 1000.0 * 2.54 / dpi
        vy_cm = vy * 1000.0 * 2.54 / dpi
        vx_cm = vx * 1000.0 * 2.54 / dpi
        if gain is not None:
            g = gain(cm_s)
        else:
            x = (cm_s - offset) / ramp
            g = base if x <= 0 else base * (1 + (cap - 1) * (1 - math.exp(-x * x)))
        gb = g
        follow = yfollow * ydownfollow if dy > 0 else yfollow
        if follow < 1.0 and gain is not None and math.hypot(vx_cm, vy_cm) > 0:
            gb = gain(cm_s * math.hypot(vy_cm, follow * vx_cm) / math.hypot(vx_cm, vy_cm))
        gx = xgain(cm_s) if xgain else g   # a sideways table replaces the curve for REL_X, at the same total speed
        ox, oy = dx * (gx * (xextra(vx_cm, dx) if xextra else 1.0)) + rx, dy * (gb * (yextra(vy_cm, dy) if yextra else 1.0)) + ry
        ix, iy = math.floor(ox + 0.5), math.floor(oy + 0.5)
        rx, ry = ox - ix, oy - iy
        out.append((ix, iy, g))
    return out


def constant_speed(cm_s, frames=200, dpi=800.0, start_ms=1000.0):
    """1 kHz stream at a constant hand speed; sub-count remainders carried like a real sensor."""
    counts = cm_s * dpi / 2.54 / 1000.0
    acc, out = 0.0, []
    for i in range(frames):
        acc += counts
        step = int(acc)
        acc -= step
        out.append((start_ms + i, step, 0, []))
    return out


class ProxyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if shutil.which("gcc") is None:
            raise unittest.SkipTest("gcc not available")
        cls.tmp = tempfile.mkdtemp(prefix="fma-")
        cls.exe = build(cls.tmp)
        cls.cfg = Path(cls.tmp) / "config"
        cls.cfg.write_text(CONFIG)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def sync_cfg(self, extra=""):
        path = Path(self.tmp) / "sync"
        path.write_text(CONFIG + "curve = sync\nsync_cm_s = 35\nmotivity = 1.4\ngamma = 1.0\nsmooth = 0.5\n" + extra)
        return path

    def run_pipe(self, data, mode="--curve", extra=(), cfg=None):
        proc = subprocess.run([str(self.exe), "--config", str(cfg or self.cfg), "--pipe", mode, *extra],
                              input=data, capture_output=True, check=True, timeout=20)
        return proc.stdout

    def test_flat_mode_is_byte_identical(self):
        rng = random.Random(7)
        frames = []
        for i in range(500):
            extras = []
            if rng.random() < 0.05:
                extras.append((EV_KEY, BTN_LEFT, rng.choice([0, 1])))
            if rng.random() < 0.05:
                extras.append((EV_REL, REL_WHEEL, rng.choice([-1, 1])))
            frames.append((1000.0 + i, rng.randint(-40, 40), rng.randint(-40, 40), extras))
        data = pack(frames)
        out = self.run_pipe(data, "--flat")
        # Motion is re-emitted X then Y after other events in the frame; compare as frames.
        self.assertEqual([f[:2] for f in frame_motion(unpack(out))],
                         [f[:2] for f in frame_motion(unpack(data))])
        self.assertEqual([sorted(f[2]) for f in frame_motion(unpack(out))],
                         [sorted(f[2]) for f in frame_motion(unpack(data))])

    def test_below_offset_is_exactly_one_to_one(self):
        for cm_s in (2, 8, 15, 25):
            frames = constant_speed(cm_s)
            moved = frame_motion(unpack(self.run_pipe(pack(frames))))
            self.assertEqual(sum(f[0] for f in moved), sum(f[1] for f in frames), f"{cm_s} cm/s")

    def test_sustained_flick_reaches_cap_without_overshoot(self):
        frames = constant_speed(150, frames=400)
        moved = frame_motion(unpack(self.run_pipe(pack(frames))))
        tail_in = sum(f[1] for f in frames[200:])
        tail_out = sum(f[0] for f in moved[200:])
        self.assertAlmostEqual(tail_out / tail_in, 1.5, delta=0.01)
        self.assertLessEqual(tail_out / tail_in, 1.5005)

    def test_output_speed_is_strictly_increasing_in_hand_speed(self):
        previous = 0.0
        for cm_s in range(5, 200, 5):
            frames = constant_speed(cm_s, frames=400)
            moved = frame_motion(unpack(self.run_pipe(pack(frames))))
            out_speed = sum(f[0] for f in moved[200:]) / 200.0
            self.assertGreater(out_speed, previous, f"{cm_s} cm/s")
            previous = out_speed

    def test_matches_documented_curve(self):
        rng = random.Random(11)
        frames, t = [], 1000.0
        for _ in range(1500):
            burst = rng.choice([0, 0, 1, 3, 9, 20, 35, 60])
            t += rng.choice([1, 1, 1, 2, 5, 40])
            frames.append((t, int(burst * rng.choice([-1, 1])), rng.randint(-burst // 3, burst // 3), []))
        moved = frame_motion(unpack(self.run_pipe(pack(frames))))
        expected = reference(frames)
        self.assertEqual(len(moved), len(expected))
        drift = 0
        for got, want in zip(moved, expected):
            drift += (got[0] - want[0]) + (got[1] - want[1])
            self.assertLessEqual(abs(got[0] - want[0]), 1)
            self.assertLessEqual(abs(got[1] - want[1]), 1)
        self.assertLessEqual(abs(drift), 4)

    def test_no_movement_is_lost_or_invented(self):
        rng = random.Random(3)
        frames = [(1000.0 + i, rng.randint(-25, 25), rng.randint(-25, 25), []) for i in range(2000)]
        moved = frame_motion(unpack(self.run_pipe(pack(frames))))
        want = reference(frames)
        total_in = sum(f[1] for f in frames), sum(f[2] for f in frames)
        self.assertLessEqual(abs(sum(f[0] for f in moved) - sum(w[0] for w in want)), 1)
        self.assertLessEqual(abs(sum(f[1] for f in moved) - sum(w[1] for w in want)), 1)
        self.assertEqual(len(total_in), 2)

    def test_direction_is_preserved_at_speed(self):
        frames = [(1000.0 + i, 40, 20, []) for i in range(300)]
        moved = frame_motion(unpack(self.run_pipe(pack(frames))))
        sx, sy = sum(f[0] for f in moved[100:]), sum(f[1] for f in moved[100:])
        self.assertAlmostEqual(sy / sx, 0.5, delta=0.01)

    def test_buttons_and_wheel_pass_through_untouched(self):
        frames = [(1000.0, 5, 0, [(EV_KEY, BTN_LEFT, 1)]), (1001.0, 0, 0, [(EV_REL, REL_WHEEL, -1)]),
                  (1002.0, 7, 3, [(EV_KEY, BTN_LEFT, 0)])]
        moved = frame_motion(unpack(self.run_pipe(pack(frames))))
        self.assertEqual([f[2] for f in moved],
                         [[(EV_KEY, BTN_LEFT, 1)], [(EV_REL, REL_WHEEL, -1)], [(EV_KEY, BTN_LEFT, 0)]])

    def test_syn_dropped_discards_partial_frame(self):
        t = 1000
        data = (EV.pack(0, t * 1000, EV_REL, REL_X, 500) + EV.pack(0, t * 1000, EV_SYN, SYN_DROPPED, 0) +
                pack([(1001.0, 3, 0, [])]))
        moved = frame_motion(unpack(self.run_pipe(data)))
        self.assertEqual(sum(f[0] for f in moved), 3)

    def test_print_curve_matches_formula(self):
        out = subprocess.run([str(self.exe), "--config", str(self.cfg), "--print-curve"],
                             capture_output=True, text=True, check=True).stdout
        rows = [list(map(float, line.split())) for line in out.splitlines() if not line.startswith("#")]
        for hand, gain, screen, _counts in rows:
            x = (hand - 30) / 40
            want = 1.0 if x <= 0 else 1 + 0.5 * (1 - math.exp(-x * x))
            self.assertAlmostEqual(gain, want, places=3)
            self.assertAlmostEqual(screen, hand * want, delta=0.06)
        self.assertEqual(rows[0][1], 1.0)

    def test_bad_config_is_refused_before_any_device_is_touched(self):
        cases = ("cap = 9\n", "offset_cm_s = abc\n", "bogus = 1\n", "mode = sometimes\n", "dpi = 5\n",
                 "base\n", "motivity = 0.5\n", "smooth = 2\n", "gamma = 0\n", "curve = wavy\n", "sync_cm_s = 0\n")
        for bad in cases:
            cfg = Path(self.tmp) / "bad"
            cfg.write_text(CONFIG + bad)
            res = subprocess.run([str(self.exe), "--config", str(cfg), "--check"], capture_output=True, text=True)
            self.assertEqual(res.returncode, 2, bad)
        empty = Path(self.tmp) / "nodev"
        empty.write_text("dpi = 800\n")
        res = subprocess.run([str(self.exe), "--config", str(empty), "--check"], capture_output=True, text=True)
        self.assertEqual(res.returncode, 2)

    def test_shipped_default_config_is_valid(self):
        default = SRC.parent / "config.default"
        res = subprocess.run([str(self.exe), "--config", str(default), "--check"], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)

    def steady_ratio(self, cm_s, cfg, frames=500, mode="--curve"):
        sent = constant_speed(cm_s, frames=frames)
        moved = frame_motion(unpack(self.run_pipe(pack(sent), mode, cfg=cfg)))
        tail_in, tail_out = sum(f[1] for f in sent[300:]), sum(f[0] for f in moved[300:])
        return tail_out / tail_in

    def test_sync_curve_steady_state_matches_formula(self):
        cfg = self.sync_cfg()
        for cm_s in (5, 17.5, 35, 70, 150):
            self.assertAlmostEqual(self.steady_ratio(cm_s, cfg), sync_gain(cm_s), delta=0.015, msg=f"{cm_s} cm/s")

    def test_sync_curve_is_log_symmetric_around_the_pivot(self):
        cfg = self.sync_cfg()
        for k in (1.5, 2, 4):
            product = self.steady_ratio(35 * k, cfg) * self.steady_ratio(35 / k, cfg)
            self.assertAlmostEqual(product, 1.0, delta=0.03, msg=f"k={k}")

    def test_sync_curve_slows_slow_aim_and_speeds_flicks(self):
        cfg = self.sync_cfg()
        self.assertLess(self.steady_ratio(4, cfg), 0.75)
        self.assertGreater(self.steady_ratio(150, cfg), 1.3)
        self.assertLess(self.steady_ratio(150, cfg), 1.4001)

    def test_sync_output_speed_is_strictly_increasing(self):
        cfg = self.sync_cfg()
        previous = 0.0
        for cm_s in range(5, 200, 5):
            sent = constant_speed(cm_s, frames=400)
            moved = frame_motion(unpack(self.run_pipe(pack(sent), cfg=cfg)))
            out_speed = sum(f[0] for f in moved[200:]) / 200.0
            self.assertGreater(out_speed, previous, f"{cm_s} cm/s")
            previous = out_speed

    def test_sync_matches_reference_on_random_motion(self):
        rng = random.Random(21)
        frames, t = [], 1000.0
        for _ in range(1500):
            burst = rng.choice([0, 1, 2, 5, 9, 20, 35, 60])
            t += rng.choice([1, 1, 1, 2, 5, 40])
            frames.append((t, int(burst * rng.choice([-1, 1])), rng.randint(-burst // 3, burst // 3), []))
        moved = frame_motion(unpack(self.run_pipe(pack(frames), cfg=self.sync_cfg())))
        expected = reference(frames, gain=sync_gain)
        drift = 0
        for got, want in zip(moved, expected):
            drift += (got[0] - want[0]) + (got[1] - want[1])
            self.assertLessEqual(abs(got[0] - want[0]), 1)
            self.assertLessEqual(abs(got[1] - want[1]), 1)
        self.assertLessEqual(abs(drift), 4)

    def test_sync_smooth_zero_is_a_hard_step(self):
        cfg = self.sync_cfg("smooth = 0\n")
        self.assertAlmostEqual(self.steady_ratio(5, cfg), 1 / 1.4, delta=0.01)
        self.assertAlmostEqual(self.steady_ratio(150, cfg), 1.4, delta=0.01)

    def test_sync_print_curve_matches_formula(self):
        out = subprocess.run([str(self.exe), "--config", str(self.sync_cfg()), "--print-curve"],
                             capture_output=True, text=True, check=True).stdout
        rows = [list(map(float, line.split())) for line in out.splitlines() if not line.startswith("#")]
        for hand, gain, screen, _counts in rows:
            self.assertAlmostEqual(gain, sync_gain(hand), places=3)
            self.assertAlmostEqual(screen, hand * sync_gain(hand), delta=0.06)

    def table_cfg(self, points=RAMP_POINTS, extra=""):
        path = Path(self.tmp) / "table"
        path.write_text(CONFIG + "curve = table\n" + "".join(f"point = {v:g} {g:.3f}\n" for v, g in points) + extra)
        return path

    def gains_at(self, cfg, speeds):
        out = subprocess.run([str(self.exe), "--config", str(cfg), "--gain-at", ",".join(f"{s:g}" for s in speeds)],
                             capture_output=True, text=True, check=True).stdout
        return [float(line.split()[1]) for line in out.splitlines()]

    def test_table_curve_matches_the_independent_spline_everywhere(self):
        speeds = [0.5 * 1.05 ** i for i in range(0, 130)]  # 0.5 .. ~280 cm/s
        got = self.gains_at(self.table_cfg(), speeds)
        for speed, gain in zip(speeds, got):
            self.assertAlmostEqual(gain, table_gain(RAMP_POINTS, speed), places=5, msg=f"{speed:.2f} cm/s")

    def test_table_curve_is_flat_below_and_above_its_points_and_exact_at_them(self):
        cfg = self.table_cfg()
        self.assertEqual(set(round(g, 6) for g in self.gains_at(cfg, [0, 0.1, 1, 2.9, 3, 5, 8, 9])), {0.72})
        self.assertEqual(set(round(g, 6) for g in self.gains_at(cfg, [108, 150, 400, 1000])), {2.3})
        for speed, gain in RAMP_POINTS:
            self.assertAlmostEqual(self.gains_at(cfg, [speed])[0], gain, places=5)

    def test_table_curve_never_dips_and_output_speed_always_rises(self):
        speeds = [1.0 * 1.01 ** i for i in range(0, 560)]  # 1 .. ~260 cm/s in 1% steps
        gains = self.gains_at(self.table_cfg(), speeds)
        for k in range(1, len(speeds)):
            self.assertGreaterEqual(gains[k] + 1e-9, gains[k - 1], f"gain dips at {speeds[k]:.2f} cm/s")
            self.assertGreater(speeds[k] * gains[k], speeds[k - 1] * gains[k - 1])

    def test_table_curve_has_no_corners(self):
        # Slope in ln-speed must be continuous: compare one-sided slopes just either side of every control point.
        cfg = self.table_cfg()
        eps = 1e-3
        for speed, _ in RAMP_POINTS[1:-1]:
            lo, mid, hi = (speed * math.exp(-eps), speed, speed * math.exp(eps))
            g_lo, g_mid, g_hi = self.gains_at(cfg, [lo, mid, hi])
            left, right = (g_mid - g_lo) / eps, (g_hi - g_mid) / eps
            self.assertAlmostEqual(left, right, delta=0.02, msg=f"corner at {speed} cm/s")

    def test_ramp_design_goals_hold(self):
        cfg = self.table_cfg()
        recoil = self.gains_at(cfg, [2, 3, 4, 5, 6, 7, 8, 9])
        self.assertAlmostEqual(max(recoil) / min(recoil), 1.0, places=6)          # perfectly steady recoil band
        g20, g30, g40, g50, g60 = self.gains_at(cfg, [20, 30, 40, 50, 60])
        self.assertAlmostEqual(g20, 1.24, delta=0.02)                              # moderate-speed feel kept
        self.assertAlmostEqual(g30, 1.63, delta=0.02)
        self.assertGreater(g40, 1.88)                                              # faster turns
        self.assertGreater(g50, 2.05)
        self.assertGreater(g60, 2.15)
        fine = self.gains_at(cfg, [1.0 * 1.005 ** i for i in range(0, 1100)])
        self.assertLess(max(abs(fine[i + 1] - fine[i]) / math.log(1.005) for i in range(len(fine) - 1)), 1.10)

    def test_table_base_scales_every_gain(self):
        plain = self.gains_at(self.table_cfg(), [5, 30, 80])
        scaled = self.gains_at(self.table_cfg(extra="base = 1.25\n"), [5, 30, 80])
        for a, b in zip(plain, scaled):
            self.assertAlmostEqual(b, 1.25 * a, places=5)

    def test_table_pipe_matches_the_reference_on_random_motion(self):
        rng = random.Random(33)
        frames, t = [], 1000.0
        for _ in range(1500):
            burst = rng.choice([0, 1, 2, 5, 9, 20, 35, 60, 90])
            t += rng.choice([1, 1, 1, 2, 5, 40])
            frames.append((t, int(burst * rng.choice([-1, 1])), rng.randint(-burst // 3, burst // 3), []))
        moved = frame_motion(unpack(self.run_pipe(pack(frames), cfg=self.table_cfg(), extra=("--dpi", "3200"))))
        expected = reference(frames, dpi=3200.0, gain=lambda cm: table_gain(RAMP_POINTS, cm))
        drift = 0
        for got, want in zip(moved, expected):
            drift += (got[0] - want[0]) + (got[1] - want[1])
            self.assertLessEqual(abs(got[0] - want[0]), 1)
            self.assertLessEqual(abs(got[1] - want[1]), 1)
        self.assertLessEqual(abs(drift), 4)

    def test_bad_tables_are_refused(self):
        good = "".join(f"point = {v:g} {g:.3f}\n" for v, g in RAMP_POINTS)
        cases = {
            "one point": "curve = table\npoint = 10 1.0\n",
            "no points": "curve = table\n",
            "unsorted speeds": "curve = table\npoint = 20 1.0\npoint = 10 1.2\n",
            "equal speeds": "curve = table\npoint = 10 1.0\npoint = 10 1.2\n",
            "decreasing gain": "curve = table\npoint = 10 1.2\npoint = 20 1.0\n",
            "missing gain": "curve = table\npoint = 10\npoint = 20 1.0\n",
            "extra token": "curve = table\npoint = 10 1.0 7\npoint = 20 1.1\n",
            "gain too small": "curve = table\npoint = 10 0.1\npoint = 20 1.0\n",
            "gain too big": "curve = table\npoint = 10 1.0\npoint = 20 5\n",
            "zero speed": "curve = table\npoint = 0 1.0\npoint = 20 1.1\n",
            "too many points": "curve = table\n" + "".join(f"point = {1 + i} {1 + i / 100:.2f}\n" for i in range(25)),
        }
        for label, body in cases.items():
            cfg = Path(self.tmp) / "badtable"
            cfg.write_text(CONFIG + body)
            res = subprocess.run([str(self.exe), "--config", str(cfg), "--check"], capture_output=True, text=True)
            self.assertEqual(res.returncode, 2, label)
        ok = Path(self.tmp) / "goodtable"
        ok.write_text(CONFIG + "curve = table\n" + good)
        self.assertEqual(subprocess.run([str(self.exe), "--config", str(ok), "--check"], capture_output=True).returncode, 0)

    def vertical_cfg(self, y_boost=1.25, y_up=1.10, extra=""):
        return self.table_cfg(extra=f"y_boost = {y_boost}\ny_up_boost = {y_up}\n" + extra)

    def axis_stream(self, cm_s, axis, sign=1, frames=500, dpi=3200.0):
        counts, acc, out = cm_s * dpi / 2.54 / 1000.0, 0.0, []
        for i in range(frames):
            acc += counts
            step = int(acc)
            acc -= step
            out.append((1000.0 + i, step * sign if axis == "x" else 0, step * sign if axis == "y" else 0, []))
        return out

    def axis_ratio(self, cm_s, axis, sign, cfg):
        sent = self.axis_stream(cm_s, axis, sign)
        moved = frame_motion(unpack(self.run_pipe(pack(sent), cfg=cfg, extra=("--dpi", "3200"))))
        idx = 0 if axis == "x" else 1
        tail_in = sum(f[idx + 1] for f in sent[300:])
        tail_out = sum(m[idx] for m in moved[300:])
        return tail_out / tail_in

    def test_vertical_boost_is_off_by_default(self):
        plain = self.table_cfg()
        for cm_s in (5, 20, 40):
            self.assertAlmostEqual(self.axis_ratio(cm_s, "y", 1, plain), table_gain(RAMP_POINTS, cm_s), delta=0.012)
            self.assertAlmostEqual(self.axis_ratio(cm_s, "y", -1, plain), table_gain(RAMP_POINTS, cm_s), delta=0.012)

    def test_vertical_boost_leaves_horizontal_and_slow_movement_untouched(self):
        cfg = self.vertical_cfg()
        for cm_s in (5, 10, 40, 80):
            for sign in (1, -1):
                self.assertAlmostEqual(self.axis_ratio(cm_s, "x", sign, cfg), table_gain(RAMP_POINTS, cm_s), delta=0.012,
                                       msg=f"horizontal {cm_s} cm/s")
        for cm_s in (4, 8, 11):                      # below the ramp-in speed vertical is exactly the plain curve
            for sign in (1, -1):
                self.assertAlmostEqual(self.axis_ratio(cm_s, "y", sign, cfg), table_gain(RAMP_POINTS, cm_s), delta=0.012,
                                       msg=f"vertical {cm_s} cm/s")

    def test_vertical_boost_ramps_in_and_each_direction_follows_its_own_setting(self):
        cfg = self.vertical_cfg(1.25, 1.45)
        for cm_s in (20, 30, 40, 60):
            base = table_gain(RAMP_POINTS, cm_s)
            down = self.axis_ratio(cm_s, "y", 1, cfg)
            up = self.axis_ratio(cm_s, "y", -1, cfg)
            self.assertAlmostEqual(down, base * y_extra(cm_s, 1, up=(1.45, 12.0, 45.0)), delta=0.03 * base, msg=f"down {cm_s}")
            self.assertAlmostEqual(up, base * y_extra(cm_s, -1, up=(1.45, 12.0, 45.0)), delta=0.03 * base, msg=f"up {cm_s}")
            self.assertGreater(down, base * 1.01)
            self.assertGreater(up, down)
        self.assertAlmostEqual(self.axis_ratio(80, "y", -1, cfg) / table_gain(RAMP_POINTS, 80), 1.45, delta=0.03)
        self.assertAlmostEqual(self.axis_ratio(80, "y", 1, cfg) / table_gain(RAMP_POINTS, 80), 1.25, delta=0.03)

    def test_the_boost_reads_the_vertical_components_speed_not_the_total(self):
        # A fast horizontal flick with a slow vertical part must not drag the vertical part into the boost.
        cfg = self.table_cfg(extra="y_boost = 1.5\ny_boost_from_cm_s = 5\ny_boost_to_cm_s = 15\n")
        for vy_cm, boosted in ((3.0, False), (16.0, True)):
            counts_x, counts_y = 60 * 3200 / 2.54 / 1000, vy_cm * 3200 / 2.54 / 1000
            ax = ay = 0.0
            frames = []
            for i in range(500):
                ax += counts_x
                ay += counts_y
                sx, sy = int(ax), int(ay)
                ax -= sx
                ay -= sy
                frames.append((1000.0 + i, sx, sy, []))
            moved = frame_motion(unpack(self.run_pipe(pack(frames), cfg=cfg, extra=("--dpi", "3200"))))
            ratio_x = sum(m[0] for m in moved[300:]) / sum(f[1] for f in frames[300:])
            ratio_y = sum(m[1] for m in moved[300:]) / sum(f[2] for f in frames[300:])
            self.assertAlmostEqual(ratio_y / ratio_x, 1.5 if boosted else 1.0, delta=0.06, msg=f"vy={vy_cm}")

    def test_vertical_curves_never_dip_and_output_speed_always_rises(self):
        cfg = self.vertical_cfg(1.6, 1.4)
        speeds = [1.0 * 1.01 ** i for i in range(0, 520)]
        out = subprocess.run([str(self.exe), "--config", str(cfg), "--vertical-at", ",".join(f"{s:g}" for s in speeds)],
                             capture_output=True, text=True, check=True).stdout.splitlines()
        rows = [tuple(map(float, line.split())) for line in out]
        for k in range(1, len(rows)):
            for col in (1, 2):
                self.assertGreaterEqual(rows[k][col] + 1e-9, rows[k - 1][col], f"dip at {rows[k][0]:.2f} cm/s")
                self.assertGreater(rows[k][0] * rows[k][col], rows[k - 1][0] * rows[k - 1][col])

    def test_vertical_extra_matches_the_reference_on_random_motion(self):
        rng = random.Random(77)
        frames, t = [], 1000.0
        for _ in range(1500):
            burst = rng.choice([0, 1, 2, 5, 9, 20, 35, 60, 90])
            t += rng.choice([1, 1, 1, 2, 5, 40])
            frames.append((t, int(burst * rng.choice([-1, 1])), int(burst * rng.choice([-1, 1]) * rng.random()), []))
        moved = frame_motion(unpack(self.run_pipe(pack(frames), cfg=self.vertical_cfg(), extra=("--dpi", "3200"))))
        expected = reference(frames, dpi=3200.0, gain=lambda cm: table_gain(RAMP_POINTS, cm), yextra=y_extra)
        drift = 0
        for got, want in zip(moved, expected):
            drift += (got[0] - want[0]) + (got[1] - want[1])
            self.assertLessEqual(abs(got[0] - want[0]), 1)
            self.assertLessEqual(abs(got[1] - want[1]), 1)
        self.assertLessEqual(abs(drift), 4)

    def test_bad_vertical_settings_are_refused(self):
        for label, extra in {"boost too big": "y_boost = 3\n", "boost too small": "y_boost = 0.1\n",
                             "up too big": "y_up_boost = 2.5\n", "range reversed": "y_boost_from_cm_s = 50\ny_boost_to_cm_s = 20\n",
                             "range empty": "y_boost_from_cm_s = 30\ny_boost_to_cm_s = 30\n", "not a number": "y_boost = lots\n",
                             "up range reversed": "y_up_from_cm_s = 50\ny_up_to_cm_s = 20\n", "up range empty": "y_up_from_cm_s = 9\ny_up_to_cm_s = 9\n"}.items():
            cfg = self.table_cfg(extra=extra)
            self.assertEqual(subprocess.run([str(self.exe), "--config", str(cfg), "--check"], capture_output=True).returncode, 2, label)

    def keep(self, cfg, name):
        """table_cfg always rewrites the same file; keep a private copy when a test needs two configs at once."""
        kept = Path(self.tmp) / f"{name}.cfg"
        kept.write_text(Path(cfg).read_text())
        return kept

    def diagonal_ratios(self, vx_cm, vy_cm, cfg, sign=1):
        counts_x, counts_y = vx_cm * 3200 / 2.54 / 1000, vy_cm * 3200 / 2.54 / 1000
        ax = ay = 0.0
        frames = []
        for i in range(600):
            ax += counts_x
            ay += counts_y
            sx, sy = int(ax), int(ay)
            ax -= sx
            ay -= sy
            frames.append((1000.0 + i, sx, sy * sign, []))
        moved = frame_motion(unpack(self.run_pipe(pack(frames), cfg=cfg, extra=("--dpi", "3200"))))
        return (sum(m[0] for m in moved[400:]) / sum(f[1] for f in frames[400:]),
                sum(m[1] for m in moved[400:]) / sum(f[2] for f in frames[400:]))

    def test_y_follow_one_is_the_old_behaviour_byte_for_byte(self):
        rng = random.Random(5)
        frames, t = [], 1000.0
        for _ in range(1200):
            t += rng.choice([1, 1, 2, 5, 40])
            frames.append((t, rng.randint(-40, 40), rng.randint(-25, 25), []))
        plain = self.run_pipe(pack(frames), cfg=self.vertical_cfg(), extra=("--dpi", "3200"))
        explicit = self.run_pipe(pack(frames), cfg=self.vertical_cfg(extra="y_follow = 1\n"), extra=("--dpi", "3200"))
        self.assertEqual(plain, explicit)

    def test_y_follow_lets_a_slow_pull_keep_its_own_gain_while_the_hand_sweeps_sideways(self):
        # 60 cm/s sideways with a 3 cm/s vertical pull: coupled, both axes get the 60 cm/s gain; separated, the pull gets its own.
        coupled = self.diagonal_ratios(60.0, 3.0, self.vertical_cfg(1.0, 1.0))
        self.assertAlmostEqual(coupled[1] / coupled[0], 1.0, delta=0.05)
        for follow, speed in ((0.0, 3.0), (0.5, math.hypot(3.0, 30.0))):
            cfg = self.vertical_cfg(1.0, 1.0, extra=f"y_follow = {follow}\n")
            ratio_x, ratio_y = self.diagonal_ratios(60.0, 3.0, cfg)
            self.assertAlmostEqual(ratio_x, table_gain(RAMP_POINTS, math.hypot(60.0, 3.0)), delta=0.03, msg=f"follow={follow}")
            self.assertAlmostEqual(ratio_y, table_gain(RAMP_POINTS, speed), delta=0.05, msg=f"follow={follow}")
            self.assertLess(ratio_y, ratio_x)

    def test_y_follow_changes_nothing_for_purely_horizontal_or_purely_vertical_movement(self):
        plain, separated = self.vertical_cfg(1.0, 1.0), self.vertical_cfg(1.0, 1.0, extra="y_follow = 0\n")
        for cm_s in (4, 15, 40):
            for axis, sign in (("x", 1), ("x", -1), ("y", 1), ("y", -1)):
                self.assertAlmostEqual(self.axis_ratio(cm_s, axis, sign, plain), self.axis_ratio(cm_s, axis, sign, separated), delta=0.012)

    def test_y_follow_matches_the_reference_on_random_motion(self):
        rng = random.Random(31)
        frames, t = [], 1000.0
        for _ in range(1500):
            burst = rng.choice([0, 1, 2, 5, 9, 20, 35, 60, 90])
            t += rng.choice([1, 1, 1, 2, 5, 40])
            frames.append((t, int(burst * rng.choice([-1, 1])), int(burst * rng.choice([-1, 1]) * rng.random()), []))
        for follow in (0.0, 0.5):
            cfg = self.vertical_cfg(extra=f"y_follow = {follow}\n")
            moved = frame_motion(unpack(self.run_pipe(pack(frames), cfg=cfg, extra=("--dpi", "3200"))))
            expected = reference(frames, dpi=3200.0, gain=lambda cm: table_gain(RAMP_POINTS, cm), yextra=y_extra, yfollow=follow)
            drift = 0
            for got, want in zip(moved, expected):
                drift += (got[0] - want[0]) + (got[1] - want[1])
                self.assertLessEqual(abs(got[0] - want[0]), 1, msg=f"follow={follow}")
                self.assertLessEqual(abs(got[1] - want[1]), 1, msg=f"follow={follow}")
            self.assertLessEqual(abs(drift), 4, msg=f"follow={follow}")

    def test_y_down_follow_decouples_downward_pulls_only(self):
        cfg_off = self.keep(self.vertical_cfg(1.0, 1.0), "dfo-off")
        cfg_down = self.keep(self.vertical_cfg(1.0, 1.0, extra="y_down_follow = 0\n"), "dfo-down")
        # sideways 30 cm/s with a 4 cm/s vertical part
        up_off, up_down = self.diagonal_ratios(30.0, 4.0, cfg_off, sign=-1), self.diagonal_ratios(30.0, 4.0, cfg_down, sign=-1)
        self.assertAlmostEqual(up_off[1], up_down[1], delta=0.01)                    # upward movement is untouched
        self.assertAlmostEqual(up_off[0], up_down[0], delta=0.01)
        dn_off, dn_down = self.diagonal_ratios(30.0, 4.0, cfg_off, sign=1), self.diagonal_ratios(30.0, 4.0, cfg_down, sign=1)
        self.assertAlmostEqual(dn_off[0], dn_down[0], delta=0.01)                    # horizontal is untouched
        self.assertAlmostEqual(dn_down[1], table_gain(RAMP_POINTS, 4.0), delta=0.05) # the pull keeps its own gain
        self.assertGreater(dn_off[1], 1.5 * dn_down[1])                              # and the coupled one was much higher

    def test_y_down_follow_multiplies_y_follow_for_down_only(self):
        both = self.keep(self.vertical_cfg(1.0, 1.0, extra="y_follow = 0.5\ny_down_follow = 0.5\n"), "dfm-both")
        single = self.keep(self.vertical_cfg(1.0, 1.0, extra="y_follow = 0.25\n"), "dfm-single")
        for sign in (1, -1):
            a, b = self.diagonal_ratios(30.0, 6.0, both, sign), self.diagonal_ratios(30.0, 6.0, single, sign)
            if sign == 1:
                self.assertAlmostEqual(a[1], b[1], delta=0.04)                       # down: 0.5 x 0.5 = 0.25
            else:
                self.assertGreater(a[1], b[1] * 1.15)                                # up only sees y_follow 0.5

    def test_y_down_follow_matches_the_reference_on_random_motion(self):
        rng = random.Random(53)
        frames, t = [], 1000.0
        for _ in range(1500):
            burst = rng.choice([0, 1, 2, 5, 9, 20, 35, 60, 90])
            t += rng.choice([1, 1, 1, 2, 5, 40])
            frames.append((t, int(burst * rng.choice([-1, 1])), int(burst * rng.choice([-1, 1]) * rng.random()), []))
        for follow, down in ((1.0, 0.25), (0.5, 0.5)):
            cfg = self.vertical_cfg(extra=f"y_follow = {follow}\ny_down_follow = {down}\n")
            moved = frame_motion(unpack(self.run_pipe(pack(frames), cfg=cfg, extra=("--dpi", "3200"))))
            expected = reference(frames, dpi=3200.0, gain=lambda cm: table_gain(RAMP_POINTS, cm), yextra=y_extra, yfollow=follow, ydownfollow=down)
            drift = 0
            for got, want in zip(moved, expected):
                drift += (got[0] - want[0]) + (got[1] - want[1])
                self.assertLessEqual(abs(got[0] - want[0]), 1, msg=f"{follow},{down}")
                self.assertLessEqual(abs(got[1] - want[1]), 1, msg=f"{follow},{down}")
            self.assertLessEqual(abs(drift), 4, msg=f"{follow},{down}")

    def test_bad_y_follow_is_refused(self):
        for label, extra in {"above one": "y_follow = 1.5\n", "negative": "y_follow = -0.1\n", "not a number": "y_follow = some\n",
                             "down above one": "y_down_follow = 1.2\n", "down negative": "y_down_follow = -0.5\n"}.items():
            cfg = self.table_cfg(extra=extra)
            self.assertEqual(subprocess.run([str(self.exe), "--config", str(cfg), "--check"], capture_output=True).returncode, 2, label)

    def test_vertical_gain_recorder_keeps_applied_and_coupled_gain_apart(self):
        out = Path(self.tmp) / "vgain.json"
        frames = self.diagonal_stream(60.0, 3.0)
        cfg = self.vertical_cfg(1.0, 1.0, extra="y_follow = 0\n")
        self.run_pipe(pack(frames), cfg=cfg, extra=("--dpi", "3200", "--stats-out", str(out)))
        data = json.loads(out.read_text())["devices"][0]
        edges, bands = data["vgain_edges"], data["vgain_band_edges_cm_s"]
        down_row = (len(bands) + 1) + 1                      # down rows follow the up rows; band index 1 is 2-4 cm/s
        applied, coupled = data["vgain_applied"][down_row], data["vgain_coupled"][down_row]
        self.assertGreater(sum(applied), 400)
        self.assertEqual(sum(applied), sum(coupled))
        self.assertEqual([sum(r) for r in data["vgain_applied"][:len(bands) + 1]], [0] * (len(bands) + 1))   # nothing moved up
        mean_bucket = lambda row: sum(i * n for i, n in enumerate(row)) / sum(row)   # noqa: E731
        self.assertLess(mean_bucket(applied) + 3, mean_bucket(coupled))                # the coupled gain is far higher at 60 cm/s sideways
        self.assertEqual(len(edges), len(applied) - 1)

    def diagonal_stream(self, vx_cm, vy_cm, frames=600, dpi=3200.0):
        counts_x, counts_y = vx_cm * dpi / 2.54 / 1000, vy_cm * dpi / 2.54 / 1000
        ax = ay = 0.0
        out = []
        for i in range(frames):
            ax += counts_x
            ay += counts_y
            sx, sy = int(ax), int(ay)
            ax -= sx
            ay -= sy
            out.append((1000.0 + i, sx, sy, []))
        return out

    def test_axis_recorders_separate_horizontal_vertical_and_direction(self):
        sent = (self.axis_stream(30, "x", -1, frames=300) + [(f[0] + 400, f[1], f[2], []) for f in self.axis_stream(20, "y", -1, frames=200)]
                + [(f[0] + 800, f[1], f[2], []) for f in self.axis_stream(20, "y", 1, frames=100)])
        out = Path(self.tmp) / "axes.json"
        self.run_pipe(pack(sent), cfg=self.table_cfg(), extra=("--dpi", "3200", "--stats-out", str(out)))
        data = json.loads(out.read_text())["devices"][0]
        self.assertGreater(sum(data["axis_x_frames"]), 250)
        self.assertGreater(sum(data["axis_y_frames"]), 250)
        left, right, up, down = data["dir_counts"]
        self.assertEqual((right, down > 0, up > down, left > 0), (0, True, True, True))
        self.assertEqual(left + up + down, sum(abs(f[1]) + abs(f[2]) for f in sent))
        # a purely horizontal stream leaves the vertical histogram empty
        out2 = Path(self.tmp) / "axes2.json"
        self.run_pipe(pack(self.axis_stream(30, "x")), cfg=self.table_cfg(), extra=("--dpi", "3200", "--stats-out", str(out2)))
        horizontal_only = json.loads(out2.read_text())["devices"][0]
        self.assertEqual((sum(horizontal_only["axis_y_frames"]), horizontal_only["dir_counts"][2:]), (0, [0, 0]))

    @staticmethod
    def stroke(start_ms, axis, sign, cm_s, dur_ms, dpi=3200.0, taper_ms=0):
        """1 kHz frames of one stroke at a constant speed, optionally decelerating linearly to zero over the last taper_ms."""
        frames, acc = [], 0.0
        for i in range(dur_ms):
            speed = cm_s * (dur_ms - i) / taper_ms if taper_ms and i >= dur_ms - taper_ms else cm_s
            acc += speed * dpi / 2.54 / 1000.0
            step = int(acc)
            acc -= step
            if step:
                frames.append((start_ms + i, step * sign if axis == "x" else 0, step * sign if axis == "y" else 0, []))
        return frames

    def lifts_for(self, frames):
        """Run a stream and return the stats. A tiny stroke 900 ms later on each axis closes the last real run (runs are
        recorded when they end); it is too small to be counted itself and too late to count as a lift."""
        end = max(f[0] for f in frames) + 900
        closers = self.stroke(end, "x", 1, 5, 20) + self.stroke(end, "y", 1, 5, 20)
        out = Path(self.tmp) / "lifts.json"
        self.run_pipe(pack(sorted(frames + closers, key=lambda f: f[0])), cfg=self.table_cfg(),
                      extra=("--dpi", "3200", "--stats-out", str(out)))
        return json.loads(out.read_text())["devices"][0]

    def test_swipe_lift_swipe_is_counted_as_lift_like_repeats(self):
        frames = []
        for k in range(3):                      # three 6 cm swipes left, 150 ms apart, each ending abruptly
            frames += self.stroke(1000 + k * 300, "x", -1, 40, 150)
        data = self.lifts_for(frames)
        self.assertEqual(data["lifts"], [2, 0])
        self.assertEqual(sum(data["lift_len_x"]), 2)
        self.assertEqual(data["lift_len_x"][5] + data["lift_len_x"][6], 2)          # 4-8 cm strokes
        self.assertEqual(sum(data["run_len_x"]), 3)

    def test_a_tiny_twitch_after_an_abrupt_stop_is_not_a_lift(self):
        frames = self.stroke(1000, "x", -1, 40, 150) + self.stroke(1300, "x", -1, 5, 20)    # 0.1 cm follow-up
        self.assertEqual(self.lifts_for(frames)["lifts"], [0, 0])

    def test_the_same_pattern_is_counted_on_the_vertical_axis_only(self):
        frames = self.stroke(1000, "y", -1, 20, 200) + self.stroke(1350, "y", -1, 20, 200)
        self.assertEqual(self.lifts_for(frames)["lifts"], [0, 1])

    def test_pushing_back_without_lifting_is_not_a_lift(self):
        frames = self.stroke(1000, "x", -1, 40, 150) + self.stroke(1150, "x", 1, 25, 150) + self.stroke(1330, "x", -1, 40, 150)
        self.assertEqual(self.lifts_for(frames)["lifts"], [0, 0])

    def test_a_natural_slow_stop_and_resume_is_not_a_lift(self):
        frames = (self.stroke(1000, "x", -1, 40, 200, taper_ms=80) + self.stroke(1400, "x", -1, 40, 200, taper_ms=80))
        self.assertEqual(self.lifts_for(frames)["lifts"], [0, 0])

    def test_short_strokes_and_long_pauses_are_not_lifts(self):
        short = self.stroke(1000, "x", -1, 40, 50) + self.stroke(1200, "x", -1, 40, 50)             # 2 cm each is long enough
        tiny = self.stroke(1000, "x", -1, 20, 30) + self.stroke(1150, "x", -1, 20, 30)               # 0.6 cm each is not
        pause = self.stroke(1000, "x", -1, 40, 150) + self.stroke(1950, "x", -1, 40, 150)            # 800 ms is not a lift gap
        self.assertEqual(self.lifts_for(short)["lifts"], [1, 0])
        self.assertEqual(self.lifts_for(tiny)["lifts"], [0, 0])
        self.assertEqual(self.lifts_for(pause)["lifts"], [0, 0])

    def test_a_single_count_against_a_run_is_jitter_not_a_reversal(self):
        a, b = self.stroke(1000, "x", -1, 40, 150), self.stroke(1300, "x", -1, 40, 150)
        jitter = [(1150 + 60, 1, 0, [])]                    # one stray count the other way during the pause
        self.assertEqual(self.lifts_for(a + jitter + b)["lifts"], [1, 0])

    def directions_cfg(self, extra=""):
        return self.table_cfg(extra=extra)

    def test_left_and_right_have_independent_boosts_and_the_vertical_axis_is_untouched(self):
        cfg = self.directions_cfg("x_left_boost = 1.4\nx_right_boost = 1.1\n")
        for cm_s in (4, 11):                                  # below the ramp-in speed nothing changes
            for sign in (1, -1):
                self.assertAlmostEqual(self.axis_ratio(cm_s, "x", sign, cfg), table_gain(RAMP_POINTS, cm_s), delta=0.012)
        for cm_s in (30, 60):
            base = table_gain(RAMP_POINTS, cm_s)
            left = self.axis_ratio(cm_s, "x", -1, cfg)
            right = self.axis_ratio(cm_s, "x", 1, cfg)
            self.assertAlmostEqual(left, base * x_extra(cm_s, -1, left=(1.4, 12.0, 45.0)), delta=0.03 * base, msg=f"left {cm_s}")
            self.assertAlmostEqual(right, base * x_extra(cm_s, 1, right=(1.1, 12.0, 45.0)), delta=0.03 * base, msg=f"right {cm_s}")
            self.assertGreater(left, right)
            for sign in (1, -1):                              # vertical stays on the plain curve
                self.assertAlmostEqual(self.axis_ratio(cm_s, "y", sign, cfg), base, delta=0.03 * base)

    def test_a_horizontal_boost_reads_the_horizontal_components_speed(self):
        cfg = self.table_cfg(extra="x_left_boost = 1.5\nx_left_from_cm_s = 5\nx_left_to_cm_s = 15\n")
        for vx_cm, boosted in ((3.0, False), (16.0, True)):
            counts_x, counts_y = vx_cm * 3200 / 2.54 / 1000, 60 * 3200 / 2.54 / 1000
            ax = ay = 0.0
            frames = []
            for i in range(500):
                ax += counts_x
                ay += counts_y
                sx, sy = int(ax), int(ay)
                ax -= sx
                ay -= sy
                frames.append((1000.0 + i, -sx, sy, []))      # slow leftward part, fast vertical flick
            moved = frame_motion(unpack(self.run_pipe(pack(frames), cfg=cfg, extra=("--dpi", "3200"))))
            ratio_x = sum(m[0] for m in moved[300:]) / sum(f[1] for f in frames[300:])
            ratio_y = sum(m[1] for m in moved[300:]) / sum(f[2] for f in frames[300:])
            self.assertAlmostEqual(ratio_x / ratio_y, 1.5 if boosted else 1.0, delta=0.06, msg=f"vx={vx_cm}")

    def test_directions_at_matches_the_other_probes(self):
        cfg = self.directions_cfg("x_left_boost = 1.3\ny_up_boost = 1.6\ny_boost = 1.2\n")
        speeds = [2, 8, 20, 40, 80]
        out = subprocess.run([str(self.exe), "--config", str(cfg), "--directions-at", ",".join(map(str, speeds))],
                             capture_output=True, text=True, check=True).stdout.splitlines()
        vert = subprocess.run([str(self.exe), "--config", str(cfg), "--vertical-at", ",".join(map(str, speeds))],
                              capture_output=True, text=True, check=True).stdout.splitlines()
        for row, vrow, speed in zip(out, vert, speeds):
            v, left, right, up, down = map(float, row.split())
            self.assertEqual(v, speed)
            self.assertAlmostEqual(right, table_gain(RAMP_POINTS, speed), places=5)          # right is neutral
            self.assertAlmostEqual(down, float(vrow.split()[1]), places=5)
            self.assertAlmostEqual(up, float(vrow.split()[2]), places=5)
            self.assertGreaterEqual(left + 1e-9, right)
            self.assertGreaterEqual(up + 1e-9, down - 1e-9 if speed < 8 else down)           # up ramps in earlier than down by default? no: same defaults

    def test_every_direction_never_dips(self):
        cfg = self.directions_cfg("x_left_boost = 1.9\nx_right_boost = 1.7\ny_boost = 1.6\ny_up_boost = 1.9\n")
        speeds = [1.0 * 1.01 ** i for i in range(0, 520)]
        out = subprocess.run([str(self.exe), "--config", str(cfg), "--directions-at", ",".join(f"{s:g}" for s in speeds)],
                             capture_output=True, text=True, check=True).stdout.splitlines()
        rows = [tuple(map(float, line.split())) for line in out]
        for k in range(1, len(rows)):
            for col in (1, 2, 3, 4):
                self.assertGreaterEqual(rows[k][col] + 1e-9, rows[k - 1][col], f"dip in column {col} at {rows[k][0]:.2f} cm/s")
                self.assertGreater(rows[k][0] * rows[k][col], rows[k - 1][0] * rows[k - 1][col])

    def test_four_directions_match_the_reference_on_random_motion(self):
        rng = random.Random(404)
        frames, t = [], 1000.0
        for _ in range(1500):
            burst = rng.choice([0, 1, 2, 5, 9, 20, 35, 60, 90])
            t += rng.choice([1, 1, 1, 2, 5, 40])
            frames.append((t, int(burst * rng.choice([-1, 1]) * rng.random()), int(burst * rng.choice([-1, 1]) * rng.random()), []))
        extra = ("x_left_boost = 1.35\nx_left_from_cm_s = 6\nx_left_to_cm_s = 30\nx_right_boost = 0.9\n"
                 "y_boost = 1.3\ny_boost_from_cm_s = 5\ny_boost_to_cm_s = 18\ny_up_boost = 1.8\ny_up_from_cm_s = 2.5\ny_up_to_cm_s = 14\n")
        moved = frame_motion(unpack(self.run_pipe(pack(frames), cfg=self.table_cfg(extra=extra), extra=("--dpi", "3200"))))
        expected = reference(frames, dpi=3200.0, gain=lambda cm: table_gain(RAMP_POINTS, cm),
                             xextra=lambda cm, dx: x_extra(cm, dx, left=(1.35, 6.0, 30.0), right=(0.9, 12.0, 45.0)),
                             yextra=lambda cm, dy: y_extra(cm, dy, down=(1.3, 5.0, 18.0), up=(1.8, 2.5, 14.0)))
        drift = 0
        for got, want in zip(moved, expected):
            drift += (got[0] - want[0]) + (got[1] - want[1])
            self.assertLessEqual(abs(got[0] - want[0]), 1)
            self.assertLessEqual(abs(got[1] - want[1]), 1)
        self.assertLessEqual(abs(drift), 4)

    def test_bad_horizontal_settings_are_refused(self):
        for label, extra in {"left too big": "x_left_boost = 3\n", "right too small": "x_right_boost = 0.1\n",
                             "left range reversed": "x_left_from_cm_s = 40\nx_left_to_cm_s = 20\n",
                             "right range empty": "x_right_from_cm_s = 9\nx_right_to_cm_s = 9\n"}.items():
            cfg = self.table_cfg(extra=extra)
            self.assertEqual(subprocess.run([str(self.exe), "--config", str(cfg), "--check"], capture_output=True).returncode, 2, label)

    # A sideways table (x_point): REL_X reads its own spline instead of the main curve; gains above x4 are allowed (up to x8).
    SIDE_POINTS = [(3, 0.65), (6, 0.85), (12, 1.3), (20, 2.4), (45, 6.5), (70, 7.05)]

    def sideways_cfg(self, extra=""):
        return self.table_cfg(extra="".join(f"x_point = {v:g} {g:.4f}\n" for v, g in self.SIDE_POINTS) + extra)

    def directions_rows(self, cfg, speeds):
        out = subprocess.run([str(self.exe), "--config", str(cfg), "--directions-at", ",".join(f"{s:g}" for s in speeds)],
                             capture_output=True, text=True, check=True).stdout.splitlines()
        return [tuple(map(float, line.split())) for line in out]

    def test_a_sideways_table_sets_left_and_right_and_leaves_up_and_down_alone(self):
        speeds = [0.5 * 1.04 ** i for i in range(0, 130)]
        plain = self.directions_rows(self.table_cfg(), speeds)
        side = self.directions_rows(self.sideways_cfg(), speeds)
        for p, s in zip(plain, side):
            want = table_gain(self.SIDE_POINTS, s[0])
            self.assertAlmostEqual(s[1], want, places=5, msg=f"left {s[0]:.2f}")
            self.assertAlmostEqual(s[2], want, places=5, msg=f"right {s[0]:.2f}")
            self.assertEqual((s[3], s[4]), (p[3], p[4]), f"up/down moved at {s[0]:.2f}")

    def test_a_sideways_table_is_scaled_by_base_and_the_left_right_extras_still_multiply(self):
        speeds = [2, 8, 20, 40, 80]
        rows = self.directions_rows(self.sideways_cfg("base = 1.3\nx_left_boost = 1.4\n"), speeds)
        for v, left, right, _up, _down in rows:
            want = 1.3 * table_gain(self.SIDE_POINTS, v)
            self.assertAlmostEqual(right, want, places=5)
            self.assertAlmostEqual(left, want * x_extra(v, -1, left=(1.4, 12.0, 45.0)), places=5)

    def test_vertical_motion_is_byte_identical_with_or_without_a_sideways_table(self):
        rng = random.Random(18)
        frames, t = [], 1000.0
        for _ in range(1200):
            t += rng.choice([1, 1, 2, 5, 40])
            frames.append((t, 0, rng.choice([-1, 1]) * rng.choice([0, 1, 3, 8, 20, 45, 80]), []))
        plain = self.run_pipe(pack(frames), cfg=self.keep(self.table_cfg(), "side-plain"), extra=("--dpi", "3200"))
        side = self.run_pipe(pack(frames), cfg=self.sideways_cfg(), extra=("--dpi", "3200"))
        self.assertEqual(side, plain)

    def test_a_sideways_table_matches_the_reference_on_random_motion(self):
        rng = random.Random(1018)
        frames, t = [], 1000.0
        for _ in range(1500):
            burst = rng.choice([0, 1, 2, 5, 9, 20, 35, 60, 90])
            t += rng.choice([1, 1, 1, 2, 5, 40])
            frames.append((t, int(burst * rng.choice([-1, 1]) * rng.random()), int(burst * rng.choice([-1, 1]) * rng.random()), []))
        extra = "y_up_boost = 1.8\ny_up_from_cm_s = 2.5\ny_up_to_cm_s = 14\ny_down_follow = 0.25\n"
        moved = frame_motion(unpack(self.run_pipe(pack(frames), cfg=self.sideways_cfg(extra), extra=("--dpi", "3200"))))
        expected = reference(frames, dpi=3200.0, gain=lambda cm: table_gain(RAMP_POINTS, cm), ydownfollow=0.25,
                             xgain=lambda cm: table_gain(self.SIDE_POINTS, cm),
                             yextra=lambda cm, dy: y_extra(cm, dy, down=(1.0, 12.0, 45.0), up=(1.8, 2.5, 14.0)))
        drift = 0
        for got, want in zip(moved, expected):
            drift += (got[0] - want[0]) + (got[1] - want[1])
            self.assertLessEqual(abs(got[0] - want[0]), 1)
            self.assertLessEqual(abs(got[1] - want[1]), 1)
        self.assertLessEqual(abs(drift), 4)

    def test_a_sideways_table_never_dips_and_sideways_output_speed_always_rises(self):
        speeds = [1.0 * 1.01 ** i for i in range(0, 460)]
        rows = self.directions_rows(self.sideways_cfg(), speeds)
        for k in range(1, len(rows)):
            for col in (1, 2):
                self.assertGreaterEqual(rows[k][col] + 1e-9, rows[k - 1][col], f"dip at {rows[k][0]:.2f} cm/s")
                self.assertGreater(rows[k][0] * rows[k][col], rows[k - 1][0] * rows[k - 1][col])

    def test_bad_sideways_tables_are_refused(self):
        cases = {
            "one point": "x_point = 10 1.0\n",
            "unsorted speeds": "x_point = 20 1.0\nx_point = 10 1.2\n",
            "equal speeds": "x_point = 10 1.0\nx_point = 10 1.2\n",
            "decreasing gain": "x_point = 10 1.2\nx_point = 20 1.0\n",
            "missing gain": "x_point = 10\nx_point = 20 1.0\n",
            "extra token": "x_point = 10 1.0 7\nx_point = 20 1.1\n",
            "gain too small": "x_point = 10 0.1\nx_point = 20 1.0\n",
            "gain too big": "x_point = 10 1.0\nx_point = 20 8.5\n",
            "zero speed": "x_point = 0 1.0\nx_point = 20 1.1\n",
            "too many points": "".join(f"x_point = {1 + i} {1 + i / 100:.2f}\n" for i in range(25)),
        }
        for label, body in cases.items():
            cfg = self.table_cfg(extra=body)
            self.assertEqual(subprocess.run([str(self.exe), "--config", str(cfg), "--check"], capture_output=True).returncode, 2, label)
        self.assertEqual(subprocess.run([str(self.exe), "--config", str(self.sideways_cfg()), "--check"], capture_output=True).returncode, 0)

    def test_per_direction_recorders_file_each_stroke_under_its_own_direction(self):
        frames = []
        plan = [("x", -1)] * 3 + [("x", 1)] * 2 + [("y", -1)] * 4 + [("y", 1)]            # left x3, right x2, up x4, down x1
        for k, (axis, sign) in enumerate(plan):
            frames += self.stroke(1000 + k * 400, axis, sign, 30 if axis == "x" else 12, 150)
        data = self.lifts_for(frames)
        counts = [sum(row) for row in data["dir_run_len"]]
        self.assertEqual(counts, [3, 2, 4, 1])
        self.assertEqual([sum(row) for row in data["dir_peak_speeds"]], [3, 2, 4, 1])
        self.assertGreater(sum(data["dir_speed_frames"][0]), 300)
        self.assertEqual(sum(data["dir_speed_frames"][0]) + sum(data["dir_speed_frames"][1]), sum(data["axis_x_frames"]))
        self.assertEqual(sum(data["dir_speed_frames"][2]) + sum(data["dir_speed_frames"][3]), sum(data["axis_y_frames"]))
        # a 30 cm/s stroke peaks in the 25-40 cm/s buckets, a 12 cm/s vertical stroke in 10-16
        peak_bucket = lambda row: max(range(len(row)), key=row.__getitem__)  # noqa: E731
        self.assertIn(peak_bucket(data["dir_peak_speeds"][0]), (9, 10))
        self.assertIn(peak_bucket(data["dir_peak_speeds"][2]), (5, 6, 7))

    def test_lift_like_repeats_are_attributed_to_the_right_direction(self):
        frames = self.stroke(1000, "x", 1, 40, 150) + self.stroke(1300, "x", 1, 40, 150)
        data = self.lifts_for(frames)
        self.assertEqual(data["dir_lifts"], [0, 1, 0, 0])
        self.assertEqual(sum(data["dir_lift_len"][1]), 1)
        self.assertEqual(sum(data["dir_lift_len"][0]) + sum(data["dir_lift_len"][2]) + sum(data["dir_lift_len"][3]), 0)

    def test_unset_dpi_is_refused_for_pipe_and_never_guessed(self):
        cfg = Path(self.tmp) / "nodpi"
        cfg.write_text(CONFIG.replace("dpi = 800\n", ""))
        res = subprocess.run([str(self.exe), "--config", str(cfg), "--pipe", "--curve"], input=b"",
                             capture_output=True)
        self.assertEqual(res.returncode, 2)
        self.assertIn(b"needs a DPI", res.stderr)
        ok = subprocess.run([str(self.exe), "--config", str(cfg), "--pipe", "--curve", "--dpi", "1600"],
                            input=b"", capture_output=True)
        self.assertEqual(ok.returncode, 0)

    def test_speed_histogram_and_burst_peaks(self):
        frames = constant_speed(20, 400, start_ms=1000.0)
        for start in (1600.0, 2000.0, 2400.0):
            frames += constant_speed(60, 100, start_ms=start)
        frames += constant_speed(60, 5, start_ms=3000.0)  # a 5-frame twitch is not a flick
        out = Path(self.tmp) / "speeds.json"
        self.run_pipe(pack(frames), extra=("--stats-out", str(out)))
        data = json.loads(out.read_text())["devices"][0]
        self.assertEqual(sum(data["speed_counts"]), sum(abs(f[1]) for f in frames))
        slow = data["speed_frames"][7] + data["speed_frames"][8]      # 16-25 cm/s
        fast = data["speed_frames"][12]                               # 50-65 cm/s
        self.assertGreater(slow, 0.9 * 400 - 20)
        self.assertGreater(fast, 0.8 * 305 - 40)
        peaks = data["burst_peaks"]
        self.assertEqual(sum(peaks), 4, peaks)                        # the 400-frame run + three 100-frame flicks
        self.assertEqual(peaks[12], 3)
        self.assertEqual(peaks[7] + peaks[8], 1)

    def test_flat_mode_records_no_speed_statistics(self):
        out = Path(self.tmp) / "flat.json"
        self.run_pipe(pack(constant_speed(60, 200)), "--flat", extra=("--stats-out", str(out)))
        self.assertEqual(sum(json.loads(out.read_text())["devices"][0]["speed_frames"]), 0)

    def test_service_mode_exits_cleanly_and_grabs_nothing(self):
        cfg = Path(self.tmp) / "svc"
        stats = Path(self.tmp) / "svc-stats.json"  # never the live stats file: the proxy writes it on exit
        runtime = Path(tempfile.mkdtemp(prefix="rt-", dir=self.tmp))  # never the live activity page either
        cfg.write_text(CONFIG.replace("mode = always", "mode = off") + f"stats_path = {stats}\n")
        proc = subprocess.Popen([str(self.exe), "--config", str(cfg)], stderr=subprocess.PIPE, text=True,
                                env={"XDG_RUNTIME_DIR": str(runtime), "PATH": "/usr/bin"})
        time.sleep(0.6)
        self.assertIsNone(proc.poll(), "service exited early")
        activity = runtime / "finals-accel" / "activity"
        self.assertTrue(activity.exists(), "the activity page for the cursor guard must exist while running")
        self.assertEqual(activity.stat().st_size, 4096)
        proc.send_signal(signal.SIGTERM)
        _out, err = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 0, err)
        self.assertIn("stopped", err)
        self.assertNotIn("proxying", err)
        self.assertEqual(json.loads(stats.read_text())["devices"], [])  # final snapshot is written on exit
        archives = list(Path(self.tmp).glob("session-*.json"))          # and a per-session copy survives restarts
        self.assertEqual(len(archives), 1, archives)
        self.assertEqual(json.loads(archives[0].read_text())["devices"], [])
        self.assertFalse(activity.exists(), "the activity page is removed on exit so a stale one cannot arm the guard")


class FakeHyprland:
    """Stands in for Hyprland's two sockets so focus switching is tested without a compositor."""

    def __init__(self, base, active_class):
        self.dir = Path(base) / "hypr" / "testsig"
        self.dir.mkdir(parents=True)
        self.active_class = active_class
        self.events = None
        self.closed = threading.Event()
        self.listeners = []
        self.threads = []
        for name, target in ((".socket.sock", self._serve_query), (".socket2.sock", self._serve_events)):
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.bind(str(self.dir / name))
            sock.listen(2)
            sock.settimeout(0.05)
            self.listeners.append(sock)
            t = threading.Thread(target=target, args=(sock,), daemon=True)
            t.start()
            self.threads.append(t)

    def _serve_query(self, sock):
        while not self.closed.is_set():
            try:
                conn, _ = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                conn.recv(64)
                conn.sendall(f"Window 0x1 -> title:\n\tclass: {self.active_class}\n".encode())
            except OSError:
                pass
            finally:
                conn.close()

    def _serve_events(self, sock):
        while not self.closed.is_set():
            try:
                self.events, _ = sock.accept()
                return
            except socket.timeout:
                continue
            except OSError:
                return

    def send(self, line):
        self.events.sendall(line.encode() + b"\n")

    def close(self):
        """Hyprland going away: no listeners, no socket files, event stream closed."""
        self.closed.set()
        for t in self.threads:
            t.join(timeout=1.0)
        for sock in self.listeners:
            sock.close()
        for name in (".socket.sock", ".socket2.sock"):
            (self.dir / name).unlink(missing_ok=True)
        if self.events:
            self.events.close()


class FocusSwitchingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if shutil.which("gcc") is None:
            raise unittest.SkipTest("gcc not available")
        cls.tmp = tempfile.mkdtemp(prefix="fmaf-")
        cls.exe = build(cls.tmp)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def start(self, active_class, extra=""):
        base = tempfile.mkdtemp(prefix="h-", dir=self.tmp)
        self.stats = Path(base) / "stats.json"
        cfg = Path(base) / "config"
        cfg.write_text(CONFIG.replace("mode = always", "mode = auto") + f"stats_path = {self.stats}\n" + extra)
        self.hypr = FakeHyprland(base, active_class)
        env = {"XDG_RUNTIME_DIR": base, "HYPRLAND_INSTANCE_SIGNATURE": "testsig", "PATH": "/usr/bin"}
        self.proc = subprocess.Popen([str(self.exe), "--config", str(cfg)], env=env, stderr=subprocess.PIPE, text=True)
        self.log = []
        self.reader = threading.Thread(target=lambda: [self.log.append(line) for line in self.proc.stderr],
                                       daemon=True)
        self.reader.start()
        self.wait_for("connected to hyprland events")
        self.addCleanup(self.stop)

    def stop(self):
        self.proc.send_signal(signal.SIGTERM)
        self.proc.wait(10)
        self.reader.join(3)
        self.proc.stderr.close()
        self.hypr.close()

    def wait_for(self, text):
        deadline = time.time() + 5
        while time.time() < deadline:
            if any(text in line for line in self.log):
                return
            time.sleep(0.02)
        self.fail(f"never saw {text!r}; log: {self.log}")

    def curve_active(self):
        self.proc.send_signal(signal.SIGUSR2)
        deadline = time.time() + 3
        while time.time() < deadline:
            if self.stats.exists():
                try:
                    data = json.loads(self.stats.read_text())
                    self.stats.unlink()
                    return data["curve_active"]
                except ValueError:
                    pass
            time.sleep(0.02)
        self.fail("no stats written")

    def test_curve_follows_game_window_focus(self):
        self.start("foot")
        self.assertFalse(self.curve_active())
        self.hypr.send("activewindow>>steam_app_2073850,THE FINALS")
        self.wait_for("curve ON")
        self.assertTrue(self.curve_active())
        self.hypr.send("activewindowv2>>0xabc")  # unrelated event must not flip anything
        self.hypr.send("workspace>>3")
        time.sleep(0.15)
        self.assertTrue(self.curve_active())
        self.hypr.send("activewindow>>foot,terminal")
        self.wait_for("curve off")
        self.assertFalse(self.curve_active())
        self.hypr.send("activewindow>>steam_app_2073850,")
        self.wait_for("curve ON")
        self.hypr.send("activewindow>>,")  # focus left every window
        deadline = time.time() + 3
        while time.time() < deadline and self.curve_active():
            time.sleep(0.05)
        self.assertFalse(self.curve_active())

    def test_game_already_focused_when_proxy_starts(self):
        self.start("steam_app_2073850")
        self.assertTrue(self.curve_active())

    def wait_new(self, text, before):
        """Wait for a NEW log line containing text (the log keeps earlier ones)."""
        deadline = time.time() + 5
        while time.time() < deadline:
            if sum(text in line for line in self.log) > before:
                return
            time.sleep(0.02)
        self.fail(f"never saw a new {text!r}; log: {self.log}")

    def send_and_wait(self, event, text):
        before = sum(text in line for line in self.log)
        self.hypr.send(event)
        self.wait_new(text, before)

    def test_a_class_list_turns_the_curve_on_for_each_listed_window_and_only_exact_names(self):
        self.start("foot", "focus_class = steam_app_2073850,steam_app_2646660\n")
        self.assertFalse(self.curve_active())
        self.send_and_wait("activewindow>>steam_app_2646660,Aimcademy", "curve ON")
        self.assertTrue(self.curve_active())
        self.send_and_wait("activewindow>>steam_app_264666,almost", "curve off")   # a prefix of a listed class is not that class
        self.assertFalse(self.curve_active())
        self.send_and_wait("activewindow>>steam_app_2073850,THE FINALS", "curve ON")
        self.assertTrue(self.curve_active())
        self.hypr.send("activewindow>>,")                                 # an empty class never matches the list
        deadline = time.time() + 3
        while time.time() < deadline and self.curve_active():
            time.sleep(0.05)
        self.assertFalse(self.curve_active())

    def test_the_second_listed_class_already_focused_when_proxy_starts(self):
        self.start("steam_app_2646660", "focus_class = steam_app_2073850,steam_app_2646660\n")
        self.assertTrue(self.curve_active())

    def test_losing_the_event_socket_fails_safe_to_flat(self):
        self.start("steam_app_2073850")
        self.assertTrue(self.curve_active())
        self.hypr.close()
        self.wait_for("event socket closed")
        self.assertFalse(self.curve_active())
        time.sleep(2.3)  # past one retry: still flat while Hyprland is unreachable
        self.assertFalse(self.curve_active())


if __name__ == "__main__":
    unittest.main()
