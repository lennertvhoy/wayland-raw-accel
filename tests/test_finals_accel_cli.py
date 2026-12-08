"""Regression coverage for the CLI and measuring helpers in finals-accel (fake mice on pipes)."""
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import math
import os
from pathlib import Path
import struct
import threading
import time
import unittest

TOOL = Path(__file__).resolve().parents[1] / "finals-accel"
EVENT = struct.Struct("llHHi")


def load_module():
    loader = SourceFileLoader("finals_accel", str(TOOL))
    module = module_from_spec(spec_from_loader("finals_accel", loader))
    loader.exec_module(module)
    return module


def rel_x(value):
    return EVENT.pack(0, 0, 2, 0, value) + EVENT.pack(0, 0, 0, 0, 0)


class FakeMouse:
    def __init__(self):
        self.read_fd, self.write_fd = os.pipe()

    def send(self, counts):
        os.write(self.write_fd, rel_x(counts))

    def close(self):
        os.close(self.read_fd)
        os.close(self.write_fd)


class MeasureTests(unittest.TestCase):
    def setUp(self):
        self.cli = load_module()
        self.mouse = FakeMouse()
        self.addCleanup(self.mouse.close)
        self.fds = {"VXE": self.mouse.read_fd}

    def run_stroke(self, before_ready):
        """before_ready(): the 'hand' sends counts, then the second Enter arrives."""
        over = threading.Event()

        def hand():
            before_ready()
            over.set()

        threading.Thread(target=hand, daemon=True).start()
        return self.cli.collect_stroke(self.fds, over.is_set)

    def test_counts_from_the_very_start_of_the_stroke_are_kept(self):
        # The old code discarded the first 0.2 s after Enter; a hand that starts at once lost that share.
        def hand():
            for _ in range(40):
                self.mouse.send(100)
                time.sleep(0.01)
        sums = self.run_stroke(hand)
        self.assertEqual(sums["VXE"][0], 4000)

    def test_a_long_fast_stroke_does_not_overflow_or_lose_counts(self):
        def hand():
            for _ in range(300):
                self.mouse.send(10)
                time.sleep(0.001)
        self.assertEqual(self.run_stroke(hand)["VXE"][0], 3000)

    def test_counts_queued_just_before_the_second_enter_are_included(self):
        sums = self.run_stroke(lambda: self.mouse.send(777))
        self.assertEqual(sums["VXE"][0], 777)

    def test_leftward_strokes_report_a_negative_sum_but_dpi_uses_the_magnitude(self):
        sums = self.run_stroke(lambda: self.mouse.send(-500))
        self.assertEqual(sums["VXE"][0], -500)

    def test_stage_hint_and_rounding(self):
        self.assertEqual(self.cli.stage_hint(3080), "closest common stage 3200 (-3.8%)")
        self.assertEqual(self.cli.stage_hint(2210), "closest common stage 2400 (-7.9%)")
        self.assertEqual(self.cli.stage_hint(5600), "")  # 5600 is >10% from both 4800 (+16.7%) and 6400 (-12.5%)
        self.assertEqual(self.cli.nominal_dpi(2603), 2600)
        self.assertEqual(self.cli.nominal_dpi(3187), 3200)
        self.assertEqual(self.cli.nominal_dpi(7960), 8000)


class FeelPreservingTests(unittest.TestCase):
    def setUp(self):
        self.cli = load_module()

    def test_correcting_a_dpi_rescales_the_speed_settings_inversely(self):
        values = {"dpi.VXE": ["2600"], "sync_cm_s": ["22"], "motivity": ["1.65"]}
        up = self.cli.feel_preserving_updates(values, "VXE", 3200)
        self.assertEqual(up["dpi.VXE"], 3200)
        self.assertAlmostEqual(float(up["sync_cm_s"]), 22 * 2600 / 3200, places=1)
        self.assertNotIn("motivity", up)  # not a speed setting
        # same behaviour in counts per ms: speed_cm = counts * 2.54 / dpi, gain depends on speed_cm / pivot
        counts_per_ms = 20.0
        before = counts_per_ms * 1000 * 2.54 / 2600 / 22
        after = counts_per_ms * 1000 * 2.54 / 3200 / float(up["sync_cm_s"])
        self.assertAlmostEqual(before, after, places=2)

    def test_unset_defaults_are_made_explicit_and_scaled(self):
        up = self.cli.feel_preserving_updates({"dpi": ["800"]}, "VXE", 1600)
        self.assertEqual(up["sync_cm_s"], "17.5")
        self.assertEqual(up["offset_cm_s"], "15")
        self.assertEqual(up["ramp_cm_s"], "20")

    def test_first_time_or_unchanged_dpi_touches_nothing_else(self):
        self.assertEqual(self.cli.feel_preserving_updates({}, "VXE", 2600), {"dpi.VXE": 2600})
        self.assertEqual(self.cli.feel_preserving_updates({"dpi.VXE": ["2600"]}, "VXE", 2610), {"dpi.VXE": 2610})


class ReadoutSummaryTests(unittest.TestCase):
    def setUp(self):
        self.cli = load_module()
        # sample receiver answer (CID/MID 2,126), trimmed to what the summary uses
        self.unverified = {
            "ok": True, "cid": 2, "mid": 126, "unverified": True, "polling_code": 1, "stage_count": 4, "active_stage": 3,
            "stages": [
                {"candidates": {"step50": [2000, 2000], "paw3395se": [1700, 1700], "legacy10": [400, 400]}},
                {"candidates": {"step50": [4000, 4000], "paw3395se": [3400, 3400], "legacy10": [800, 800]}},
                {"candidates": {"step50": [8000, 8000], "paw3395se": [6800, 6800], "legacy10": [1600, 1600]}},
                {"candidates": {"step50": [16000, 16000], "legacy10": [3200, 3200]}},
            ]}

    def test_unverified_summary_marks_the_model_and_cross_checks_the_measurement(self):
        text = "\n".join(self.cli.readout_lines(self.unverified, configured_dpi=2600))
        self.assertIn("UNVERIFIED", text)
        self.assertIn("legacy10   400 / 800 / 1600 / 3200   active = 3200; every stage is a common value", text)
        self.assertIn("active stage vs your measured 2600: -19%", text)
        self.assertIn("step50", text)
        self.assertIn("cannot decode all stages", text)  # paw3395se has no code for the 16000 stage

    def test_verified_summary_and_failures(self):
        verified = {"ok": True, "brand": "VXE", "model": "R1 Pro Max", "unverified": False, "polling_code": 1,
                    "stage_count": 2, "active_stage": 1, "stages": [{"x": 800, "y": 800}, {"x": 3200, "y": 3200}]}
        text = "\n".join(self.cli.readout_lines(verified))
        self.assertIn("VXE R1 Pro Max", text)
        self.assertIn("800 / 3200   active = 3200", text)
        self.assertEqual(self.cli.readout_lines({"ok": False, "error": "no answer"}), ["readout failed: no answer"])


class PresetTests(unittest.TestCase):
    """Every shipped preset must be accepted by the real proxy, and the table presets must keep their promises."""

    @classmethod
    def setUpClass(cls):
        import shutil
        import subprocess
        import tempfile
        if shutil.which("gcc") is None:
            raise unittest.SkipTest("gcc not available")
        cls.tmp = tempfile.mkdtemp(prefix="fap-")
        cls.exe = Path(cls.tmp) / "accel-proxy"
        subprocess.run(["gcc", "-O2", "-o", str(cls.exe), str(TOOL.parent / "accel-proxy.c"), "-lm"], check=True)
        cls.cli = load_module()

    @classmethod
    def tearDownClass(cls):
        import shutil
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def config_for(self, name):
        settings = dict(self.cli.PRESETS[name])
        points = settings.pop("points", [])
        text = "device = Test Mouse\ndpi = 3200\n" + "".join(f"{k} = {v}\n" for k, v in settings.items())
        text += "".join(f"point = {v:g} {g:.3f}\n" for v, g in points)
        path = Path(self.tmp) / f"{name}.cfg"
        path.write_text(text)
        return path

    def run_exe(self, path, *args):
        import subprocess
        return subprocess.run([str(self.exe), "--config", str(path), *args], capture_output=True, text=True)

    def test_every_preset_is_a_valid_config(self):
        for name in self.cli.PRESETS:
            res = self.run_exe(self.config_for(name), "--check")
            self.assertEqual(res.returncode, 0, f"{name}: {res.stderr}")

    def test_ramp_presets_keep_the_recoil_band_flat_and_flicks_fast(self):
        for name, flick_floor in (("ramp", 2.05), ("ramp-smooth", 1.90)):
            out = self.run_exe(self.config_for(name), "--gain-at", "2,4,6,8,50").stdout.split("\n")
            gains = [float(line.split()[1]) for line in out if line]
            self.assertEqual(set(round(g, 4) for g in gains[:4]), {0.72}, name)
            self.assertGreater(gains[4], flick_floor, name)

    def gains(self, name, speeds):
        out = self.run_exe(self.config_for(name), "--gain-at", ",".join(f"{s:.4f}" for s in speeds)).stdout.split("\n")
        return [float(line.split()[1]) for line in out if line]

    @staticmethod
    def flick_weight(v, lo=10.0, hi=40.0):
        if v <= lo:
            return 0.0
        if v >= hi:
            return 1.0
        x = math.log(v / lo) / math.log(hi / lo)
        return x * x * (3 - 2 * x)

    def test_sens2_preset_is_the_tested_slow_curve_with_a_flick_boost_on_top(self):
        # Independent statement of the construction: ramp-turn gain x (1 + 1.25 x smoothstep(10..40 cm/s)).
        speeds = [1.0 * 1.02 ** i for i in range(0, 330)]
        new, old = self.gains("ramp-sens2", speeds), self.gains("ramp-turn", speeds)
        for v, got, base in zip(speeds, new, old):
            want = base * (1 + 1.25 * self.flick_weight(v))
            self.assertAlmostEqual(got, want, delta=max(0.02, 0.015 * want), msg=f"{v:.1f} cm/s")

    def test_sens2_preset_keeps_the_slow_end_exactly_and_reaches_sens_four_and_a_half_at_flick_speed(self):
        slow = self.gains("ramp-sens2", [1, 3, 6, 9])
        self.assertEqual({round(g, 3) for g in slow}, {0.72})                      # the curve tested at in-game sens 2
        flick = self.gains("ramp-sens2", [60, 80, 120])
        self.assertAlmostEqual(flick[2] * 2, 4.5 * 2.35, delta=0.15)                # effective sens at game sens 2 vs sens 4.5 old cap
        self.assertAlmostEqual(self.gains("ramp-sens2", [40])[0] * 2, 4.5 * self.gains("ramp-turn", [40])[0], delta=0.5)

    def test_sens2_preset_never_dips_and_has_no_corners(self):
        speeds = [1.0 * 1.01 ** i for i in range(0, 520)]
        gains = self.gains("ramp-sens2", speeds)
        for k in range(1, len(gains)):
            self.assertGreaterEqual(gains[k] + 1e-9, gains[k - 1], f"dip at {speeds[k]:.1f} cm/s")
            self.assertGreater(speeds[k] * gains[k], speeds[k - 1] * gains[k - 1])  # output speed always rises
        self.assertLess(max(abs(b - a) for a, b in zip(gains, gains[1:])), 0.06)   # no step larger than 0.06 per 1% of speed
        self.assertLessEqual(max(gains), 5.4)

    def test_sens2_preset_keeps_existing_direction_settings(self):
        want = {"y_boost": 1.6, "y_boost_from_cm_s": 9.0, "y_boost_to_cm_s": 13.5,
                "y_up_boost": 1.8, "y_up_from_cm_s": 2.5, "y_up_to_cm_s": 14}
        for key, value in want.items():
            self.assertEqual(self.cli.PRESETS["ramp-sens2"][key], value, key)
        self.assertNotIn("y_follow", self.cli.PRESETS["ramp-sens2"])               # the reset default (1) applies

    def test_ramp_preset_is_smoother_at_the_ends_than_a_hard_corner(self):
        # no jump anywhere on a fine grid (largest single-step change in gain per 1% of speed)
        out = self.run_exe(self.config_for("ramp"), "--gain-at", ",".join(f"{1.0 * 1.01 ** i:.4f}" for i in range(600))).stdout
        gains = [float(line.split()[1]) for line in out.split("\n") if line]
        self.assertLess(max(abs(b - a) for a, b in zip(gains, gains[1:])), 0.012)


class VerticalPresetTests(unittest.TestCase):
    """The vertical preset must apply, be fully reset by any other preset, and its axis report must read the recorders."""

    @classmethod
    def setUpClass(cls):
        import shutil
        import subprocess
        import tempfile
        if shutil.which("gcc") is None:
            raise unittest.SkipTest("gcc not available")
        cls.tmp = tempfile.mkdtemp(prefix="fav-")
        cls.exe = Path(cls.tmp) / "accel-proxy"
        subprocess.run(["gcc", "-O2", "-o", str(cls.exe), str(TOOL.parent / "accel-proxy.c"), "-lm"], check=True)

    @classmethod
    def tearDownClass(cls):
        import shutil
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.cli = load_module()
        self.cli.CONFIG = Path(self.tmp) / "config"
        self.cli.STATE = Path(self.tmp) / "state"
        self.cli.PIDFILE = self.cli.STATE / "proxy.pid"
        self.cli.BIN = self.exe
        self.cli.CONFIG.write_text("device = Test Mouse\ndpi.Test Mouse = 3200\n")

    def apply(self, name):
        import argparse
        self.assertEqual(self.cli.preset(argparse.Namespace(name=name)), 0)
        _, values = self.cli.read_config()
        return values

    def test_vertical_preset_sets_the_boost_and_every_other_preset_clears_it(self):
        want = self.cli.PRESETS["ramp-turn-v"]
        values = self.apply("ramp-turn-v")
        for key in ("y_boost", "y_up_boost", "y_boost_from_cm_s", "y_boost_to_cm_s", "y_up_from_cm_s", "y_up_to_cm_s"):
            self.assertEqual(float(values[key][0]), float(want[key]), key)
        self.assertGreater(float(values["y_up_boost"][0]), float(values["y_boost"][0]))     # up is the wrist's weak direction
        self.assertLess(float(values["y_up_from_cm_s"][0]), float(values["y_boost_from_cm_s"][0]))  # and starts earlier
        self.assertEqual((values["x_left_boost"], values["x_right_boost"]), (["1.0"], ["1.0"]))  # left/right stay neutral until measured
        self.assertEqual(len(values["point"]), len(self.cli.PRESETS["ramp-turn"]["points"]))
        for name in ("ramp-turn", "ramp", "wrist", "sync", "standard"):
            values = self.apply(name)
            for key, default in self.cli.DIRECTION_DEFAULTS.items():
                self.assertEqual(float(values[key][0]), float(default), f"{name}: {key}")

    def tuned_gains(self, speeds, **kwargs):
        import argparse
        import subprocess
        args = dict(slow=1.0, flick=2.25, start=10.0, end=40.0, sens=2.0, dry_run=False, mid=1.0, mid_from=4.0, mid_to=16.0)
        args.update(kwargs)
        self.assertEqual(self.cli.tune(argparse.Namespace(**args)), 0)
        out = subprocess.run([str(self.exe), "--config", str(self.cli.CONFIG), "--gain-at", ",".join(f"{s:g}" for s in speeds)],
                             capture_output=True, text=True, check=True).stdout.split("\n")
        return [float(line.split()[1]) for line in out if line]

    def test_tune_with_its_defaults_reproduces_the_sens2_preset(self):
        import subprocess
        speeds = [1.0 * 1.03 ** i for i in range(0, 160)]
        got = self.tuned_gains(speeds)
        self.apply("ramp-sens2")
        out = subprocess.run([str(self.exe), "--config", str(self.cli.CONFIG), "--gain-at", ",".join(f"{s:g}" for s in speeds)],
                             capture_output=True, text=True, check=True).stdout.split("\n")
        want = [float(line.split()[1]) for line in out if line]
        for v, a, b in zip(speeds, got, want):
            self.assertAlmostEqual(a, b, delta=max(0.01, 0.01 * b), msg=f"{v:.1f} cm/s")

    def test_tune_slow_and_flick_move_their_own_ends_only(self):
        slower = self.tuned_gains([4, 9, 70], slow=0.8)
        self.assertAlmostEqual(slower[0], 0.72 * 0.8, delta=0.01)
        self.assertAlmostEqual(slower[2], 2.35 * 2.25, delta=0.1)               # the flick end did not move
        softer = self.tuned_gains([4, 9, 70], flick=1.8)
        self.assertAlmostEqual(softer[0], 0.72, delta=0.01)                       # the slow end did not move
        self.assertAlmostEqual(softer[2], 2.35 * 1.8, delta=0.1)

    def test_tune_curves_never_dip_for_any_allowed_combination(self):
        speeds = [1.0 * 1.02 ** i for i in range(0, 330)]
        for slow, flick, start, end in ((0.5, 1.0, 10, 40), (1.0, 3.0, 8, 60), (1.3, 1.3, 10, 40), (0.9, 2.0, 20, 25), (1.6, 3.0, 5, 200)):
            gains = self.tuned_gains(speeds, slow=slow, flick=flick, start=start, end=end)
            for k in range(1, len(gains)):
                self.assertGreaterEqual(gains[k] + 1e-9, gains[k - 1], f"{(slow, flick, start, end)}: dip at {speeds[k]:.1f}")
                self.assertGreater(speeds[k] * gains[k], speeds[k - 1] * gains[k - 1])

    def directions(self, speeds):
        import subprocess
        out = subprocess.run([str(self.exe), "--config", str(self.cli.CONFIG), "--directions-at", ",".join(f"{s:g}" for s in speeds)],
                             capture_output=True, text=True, check=True).stdout.splitlines()
        return [tuple(map(float, row.split())) for row in out]

    def test_tune_mid_boosts_sideways_mid_speeds_and_keeps_slow_and_sideways_flicks(self):
        speeds = [2, 4, 8, 12, 16, 30, 60]
        self.tuned_gains([1], slow=0.9)
        plain = self.directions(speeds)
        self.tuned_gains([1], slow=0.9, mid=1.4)
        boosted = self.directions(speeds)
        for before, after in zip(plain, boosted):
            speed = before[0]
            if speed <= 4:
                self.assertAlmostEqual(after[1], before[1], delta=0.01, msg=f"{speed} cm/s: slow end moved")
            if speed >= 30:
                self.assertAlmostEqual(after[1], before[1], delta=0.03 * before[1], msg=f"{speed} cm/s: sideways flick moved")
            self.assertAlmostEqual(after[1], after[2], delta=1e-6)                   # left and right stay symmetric
        mid = {b[0]: b[1] / a[1] for a, b in zip(plain, boosted)}
        self.assertGreater(mid[8], 1.1)
        self.assertGreater(mid[12], 1.25)
        self.assertLess(mid[16], mid[12] + 0.05)                                         # the boost does not grow into the flick range
        self.assertLess(boosted[-1][4], plain[-1][4])                                    # vertical flicks scale by 1 / mid (documented price)

    def test_tune_mid_never_dips_sideways_or_vertically(self):
        speeds = [1.0 * 1.02 ** i for i in range(0, 330)]
        self.tuned_gains([1], slow=0.9, mid=1.6, mid_from=3.0, mid_to=14.0)
        rows = self.directions(speeds)
        for column in (1, 4):
            for k in range(1, len(rows)):
                self.assertGreaterEqual(rows[k][column] + 1e-9, rows[k - 1][column], f"col {column}: dip at {rows[k][0]:.1f}")
                self.assertGreater(rows[k][0] * rows[k][column], rows[k - 1][0] * rows[k - 1][column])

    def nudge(self, what, direction):
        import argparse
        return self.cli.nudge(argparse.Namespace(what=what, direction=direction))

    def test_tune_remembers_its_numbers_and_nudge_tracking_moves_only_the_sideways_boost(self):
        self.tuned_gains([1], slow=0.9, mid=1.4)
        self.assertEqual(self.cli.tune_state()["mid"], 1.4)
        before = self.cli.read_config()[1]
        self.assertEqual(self.nudge("tracking", "more"), 0)
        after = self.cli.read_config()[1]
        self.assertEqual(self.cli.tune_state()["mid"], 1.5)
        self.assertEqual(self.cli.tune_state()["slow"], 0.9)                         # the other numbers are carried over
        self.assertEqual((after["x_left_boost"], after["x_right_boost"]), (["1.5"], ["1.5"]))
        for key in ("y_boost", "y_up_boost", "y_follow", "y_down_follow", "dpi.Test Mouse"):
            self.assertEqual(after.get(key), before.get(key), key)
        self.assertEqual(self.nudge("tracking", "less"), 0)
        self.assertEqual(self.cli.tune_state()["mid"], 1.4)

    def test_nudge_tracking_stops_at_its_limits(self):
        self.tuned_gains([1], slow=0.9, mid=1.0)
        self.assertEqual(self.nudge("tracking", "less"), 1)                          # already at 1.0
        self.tuned_gains([1], slow=0.9, mid=1.8)
        self.assertEqual(self.nudge("tracking", "more"), 1)                          # already at 1.8
        self.assertEqual(self.cli.tune_state()["mid"], 1.8)

    def test_nudge_recoil_steps_the_downward_gain_as_a_constant_boost(self):
        self.apply("ramp-sens2")
        self.cli.set_keys({"y_boost": "1.7", "y_boost_from_cm_s": "0.5", "y_boost_to_cm_s": "1.0"})
        before = self.cli.read_config()[1]
        self.assertEqual(self.nudge("recoil", "less"), 0)
        after = self.cli.read_config()[1]
        self.assertEqual(after["y_boost"], ["1.6"])
        self.assertEqual((after["y_boost_from_cm_s"], after["y_boost_to_cm_s"]), (["0.5"], ["1.0"]))
        for key in ("y_up_boost", "x_left_boost", "point", "base"):
            self.assertEqual(after.get(key), before.get(key), key)
        self.cli.set_keys({"y_boost": "2.0"})
        self.assertEqual(self.nudge("recoil", "more"), 1)
        self.cli.set_keys({"y_boost": "0.8"})
        self.assertEqual(self.nudge("recoil", "less"), 1)

    def tune_1012(self):
        """The tune the sideways curves were designed against (live from 2026-10-12 18:33 to 10-18)."""
        self.tuned_gains([1], slow=0.9, flick=3.0, start=12.0, end=45.0, mid=1.5, mid_from=5.0, mid_to=20.0, sens=3.0)

    def sideways(self, lift=1.2, off=False, dry_run=False, flick=None):
        import argparse
        return self.cli.sideways(argparse.Namespace(lift=lift, flick=flick, off=off, dry_run=dry_run, sens=2.0))

    SIDE_SPEEDS = [1.0 * 1.005 ** i for i in range(0, 860) if 1.0 * 1.005 ** i <= 90]

    @staticmethod
    def steepest(rows, lo=10, hi=50):
        return max((math.log(rows[k + 1][1]) - math.log(rows[k][1])) / math.log(rows[k + 1][0] / rows[k][0])
                   for k in range(len(rows) - 1) if lo <= rows[k][0] <= hi)

    def test_every_stored_sideways_curve_meets_its_design_against_the_tune_it_was_built_for(self):
        self.tune_1012()
        before = self.directions(self.SIDE_SPEEDS)
        for lift in sorted(self.cli.SIDEWAYS):
            if lift == 1.3:
                continue                                    # the 2026-10-20 redesign has its own contract, checked below
            self.assertEqual(self.sideways(lift), 0)
            after = self.directions(self.SIDE_SPEEDS)
            for b, a in zip(before, after):
                v, ratio = b[0], a[1] / b[1]
                self.assertEqual((a[3], a[4]), (b[3], b[4]), f"lift {lift}: up/down moved at {v:.2f}")
                self.assertAlmostEqual(a[1], a[2], places=9)                               # left and right symmetric
                if v <= 3:
                    self.assertAlmostEqual(ratio, 1.0, places=5, msg=f"lift {lift}: micro-aim moved at {v:.2f}")
                elif 5 <= v <= 13:
                    self.assertGreaterEqual(ratio, lift - 0.007, f"lift {lift}: slow tracking not lifted at {v:.2f}")
                    self.assertLessEqual(ratio, lift + 0.085, f"lift {lift}: slow tracking lifted too far at {v:.2f}")
                elif 16 <= v < 45:
                    self.assertLessEqual(ratio, 1.007, f"lift {lift}: close range got hotter at {v:.2f}")
                elif v >= 45:
                    self.assertAlmostEqual(ratio, 1.0, delta=0.005, msg=f"lift {lift}: flicks moved at {v:.2f}")
            for k in range(1, len(after)):
                self.assertGreaterEqual(after[k][1] + 1e-9, after[k - 1][1], f"lift {lift}: dip at {after[k][0]:.2f}")
                self.assertGreater(after[k][0] * after[k][1], after[k - 1][0] * after[k - 1][1])
            self.assertLessEqual(self.steepest(after), 1.56, f"lift {lift}")                 # 25% wobble instead of 30%
            self.assertGreater(self.steepest(before), 2.0)

    def test_the_2026_10_20_redesign_is_flatter_and_hotter_than_the_curve_it_replaced(self):
        """Design 1.3 (2026-10-20): the band he actually travels in is hotter, the climb is flatter, up/down are untouched."""
        self.tune_1012()
        self.assertEqual(self.sideways(1.2, flick=1.1), 0)
        old = self.directions(self.SIDE_SPEEDS)
        self.assertEqual(self.sideways(1.3, flick=1), 0)            # the live state: design 1.3, no extra flick scale
        new = self.directions(self.SIDE_SPEEDS)
        for o, n in zip(old, new):
            v, ratio = o[0], n[1] / o[1]
            self.assertEqual((n[3], n[4]), (o[3], o[4]), f"design 1.3: up/down moved at {v:.2f}")
            self.assertAlmostEqual(n[1], n[2], places=9)                               # left and right symmetric
            if v <= 3:
                self.assertAlmostEqual(ratio, 1.0, places=5, msg=f"design 1.3: micro-aim moved at {v:.2f}")
            elif v <= 5:
                self.assertGreaterEqual(ratio, 0.995, f"design 1.3: slower than the old curve at {v:.2f}")
            elif v < 8:
                self.assertGreaterEqual(ratio, 1.03, f"design 1.3: slow tracking not lifted at {v:.2f}")
            elif v <= 30:
                self.assertGreater(ratio, 1.12, f"design 1.3: working band not hotter at {v:.2f}")
            elif v < 45:
                self.assertGreaterEqual(ratio, 1.09, f"design 1.3: flick band not hotter at {v:.2f}")
            else:
                self.assertGreaterEqual(ratio, 1.10, f"design 1.3: top not hotter at {v:.2f}")
        for k in range(1, len(new)):
            self.assertGreaterEqual(new[k][1] + 1e-9, new[k - 1][1], f"design 1.3: dip at {new[k][0]:.2f}")
            self.assertGreater(new[k][0] * new[k][1], new[k - 1][0] * new[k - 1][1])
        self.assertLessEqual(self.steepest(new), 1.35, "design 1.3: steeper than designed")
        self.assertLess(self.steepest(new), self.steepest(old), "design 1.3: the climb is not flatter than the old curve")

    def test_sideways_writes_its_table_and_off_restores_the_tune_exactly(self):
        self.tune_1012()
        before_text, before = self.cli.CONFIG.read_text(), self.directions(self.SIDE_SPEEDS)
        self.assertEqual(self.sideways(1.2), 0)
        values = self.cli.read_config()[1]
        self.assertEqual(self.cli.sideways_state(), (True, 1.2))
        self.assertEqual((values["x_left_boost"], values["x_right_boost"]), (["1.0"], ["1.0"]))   # the table carries the shape
        self.assertEqual(len(values["x_point"]), len(self.cli.SIDEWAYS[1.2]))
        for key in ("point", "base", "y_boost", "y_up_boost", "y_down_follow"):            # main curve and vertical untouched
            self.assertEqual(values.get(key), self.parse(before_text).get(key), key)
        self.assertEqual(self.sideways(off=True), 0)
        self.assertEqual(self.directions(self.SIDE_SPEEDS), before)
        self.assertEqual(self.cli.sideways_state(), (False, None))
        self.assertNotIn("x_point", self.cli.CONFIG.read_text())
        self.assertNotIn("# sideways:", self.cli.CONFIG.read_text())

    @staticmethod
    def parse(text):
        values = {}
        for line in text.splitlines():
            line = line.split("#", 1)[0].strip()
            if "=" in line:
                key, val = (part.strip() for part in line.split("=", 1))
                values.setdefault(key, []).append(val)
        return values

    def test_tune_and_presets_remove_the_sideways_curve(self):
        self.tune_1012()
        self.assertEqual(self.sideways(1.2), 0)
        self.tune_1012()
        self.assertEqual(self.cli.sideways_state(), (False, None))
        self.assertEqual(self.sideways(1.1), 0)
        self.apply("ramp-sens2")
        self.assertEqual(self.cli.sideways_state(), (False, None))
        self.assertNotIn("# sideways:", self.cli.CONFIG.read_text())

    def test_nudge_tracking_steps_the_sideways_lift_and_recoil_keeps_the_table(self):
        self.tune_1012()
        self.assertEqual(self.sideways(1.2), 0)
        self.assertEqual(self.nudge("tracking", "more"), 0)                          # 1.2 -> 1.3 (the 2026-10-20 redesign)
        self.assertEqual(self.cli.sideways_state(), (True, 1.3))
        self.assertEqual(self.nudge("tracking", "more"), 1)                          # 1.3 is the top
        self.assertEqual(self.nudge("tracking", "less"), 0)
        self.assertEqual(self.cli.sideways_state(), (True, 1.2))
        self.assertEqual(self.nudge("tracking", "less"), 0)
        self.assertEqual(self.cli.sideways_state(), (True, 1.1))
        self.assertEqual(self.cli.tune_state()["mid"], 1.5)                          # the tune underneath is untouched
        tables = self.cli.read_config()[1]["x_point"]
        self.assertEqual(self.nudge("recoil", "more"), 0)
        self.assertEqual(self.cli.read_config()[1]["x_point"], tables)
        self.assertEqual(self.nudge("tracking", "less"), 0)
        self.assertEqual(self.nudge("tracking", "less"), 1)                          # 1.0 is the bottom
        self.assertEqual(self.cli.sideways_state(), (True, 1.0))

    def test_the_flick_scale_moves_only_sideways_flicks_and_keeps_the_curve_steady(self):
        self.tune_1012()
        self.assertEqual(self.sideways(1.2), 0)
        plain = self.directions(self.SIDE_SPEEDS)
        self.assertEqual(self.sideways(1.2, flick=1.1), 0)
        boosted = self.directions(self.SIDE_SPEEDS)
        for p, b in zip(plain, boosted):
            v, ratio = p[0], b[1] / p[1]
            self.assertEqual((b[3], b[4]), (p[3], p[4]), f"up/down moved at {v:.2f}")
            if v <= 32:
                self.assertAlmostEqual(ratio, 1.0, delta=0.002, msg=f"tracking moved at {v:.2f}")
            elif v >= 55:
                self.assertAlmostEqual(ratio, 1.1, delta=0.005, msg=f"flick not scaled at {v:.2f}")
            else:
                self.assertTrue(1.0 - 0.002 <= ratio <= 1.1 + 0.005, f"{v:.2f}: {ratio:.3f}")
        for k in range(1, len(boosted)):
            self.assertGreaterEqual(boosted[k][1] + 1e-9, boosted[k - 1][1], f"dip at {boosted[k][0]:.2f}")
        self.assertLessEqual(self.steepest(boosted, 10, 60), 1.56)
        self.assertEqual(self.cli.sideways_flick(), 1.1)
        self.assertEqual(self.sideways(1.1), 0)                                       # changing the lift keeps the flick scale
        self.assertEqual((self.cli.sideways_state(), self.cli.sideways_flick()), ((True, 1.1), 1.1))

    def test_nudge_flicks_steps_the_flick_scale_and_needs_the_sideways_curve(self):
        self.tune_1012()
        before = self.cli.CONFIG.read_text()
        self.assertEqual(self.nudge("flicks", "more"), 1)                            # no sideways curve: refused, nothing written
        self.assertEqual(self.cli.CONFIG.read_text(), before)
        self.assertEqual(self.sideways(1.2), 0)
        self.assertEqual(self.nudge("flicks", "more"), 0)
        self.assertEqual((self.cli.sideways_state(), self.cli.sideways_flick()), ((True, 1.2), 1.1))
        self.assertEqual(self.nudge("tracking", "less"), 0)                          # tracking keeps the flick scale
        self.assertEqual((self.cli.sideways_state(), self.cli.sideways_flick()), ((True, 1.1), 1.1))
        self.assertEqual(self.nudge("flicks", "more"), 0)
        self.assertEqual(self.nudge("flicks", "more"), 0)
        self.assertEqual(self.nudge("flicks", "more"), 1)                            # 1.3 is the top
        self.assertEqual(self.cli.sideways_flick(), 1.3)
        self.assertEqual(self.sideways(1.2, flick=1.5), 1)

    def test_sideways_dry_run_and_a_bad_lift_change_nothing(self):
        self.tune_1012()
        before = self.cli.CONFIG.read_text()
        self.assertEqual(self.sideways(1.2, dry_run=True), 0)
        self.assertEqual(self.sideways(1.4), 1)
        self.assertEqual(self.sideways(0.9), 1)
        self.assertEqual(self.cli.CONFIG.read_text(), before)

    def test_tune_refuses_bad_numbers_and_a_dry_run_changes_nothing(self):
        import argparse
        self.apply("ramp-sens2")
        before = self.cli.CONFIG.read_text()
        good = dict(slow=1.0, flick=2.25, start=10.0, end=40.0, sens=2.0, dry_run=False, mid=1.0, mid_from=4.0, mid_to=16.0)
        for bad in (dict(slow=0.2), dict(slow=2.0), dict(flick=3.5), dict(slow=1.5, flick=1.2), dict(start=40.0, end=10.0), dict(end=300.0),
                    dict(mid=0.9), dict(mid=2.0), dict(mid=1.4, mid_from=20.0, mid_to=10.0), dict(slow=1.5, flick=1.6, mid=1.5)):
            self.assertEqual(self.cli.tune(argparse.Namespace(**{**good, **bad})), 1, str(bad))
            self.assertEqual(self.cli.CONFIG.read_text(), before, str(bad))
        self.assertEqual(self.cli.tune(argparse.Namespace(**{**good, "slow": 0.7, "dry_run": True})), 0)
        self.assertEqual(self.cli.CONFIG.read_text(), before)
        self.assertIn("y_boost = 1.6", before)                                  # the direction settings are never touched by tune

    def test_gun_profiles_change_only_the_downward_extra(self):
        import argparse
        import subprocess
        self.apply("ramp-sens2")
        before = self.cli.read_config()[1]
        gains = {}
        for name in ("medium", "heavy"):
            self.assertEqual(self.cli.profile(argparse.Namespace(name=name)), 0)
            now = self.cli.read_config()[1]
            for key in ("curve", "base", "point", "y_up_boost", "y_up_from_cm_s", "y_up_to_cm_s", "y_follow", "y_down_follow",
                        "x_left_boost", "x_right_boost"):
                self.assertEqual(now[key], before[key], f"{name}: {key}")
            for key, value in self.cli.PROFILES[name].items():
                self.assertEqual(float(now[key][0]), value, f"{name}: {key}")
            out = subprocess.run([str(self.exe), "--config", str(self.cli.CONFIG), "--directions-at", "2,4,6,9,12,14,20,40"],
                                 capture_output=True, text=True, check=True).stdout.splitlines()
            gains[name] = [tuple(map(float, row.split())) for row in out]
        for med, hvy in zip(gains["medium"], gains["heavy"]):
            self.assertEqual(med[1:4], hvy[1:4], f"{med[0]} cm/s: left/right/up must not change")
        slow = [(m[4], h[4]) for m, h in zip(gains["medium"], gains["heavy"]) if m[0] <= 9]
        self.assertAlmostEqual(gains['heavy'][0][4], 0.72 * self.cli.PROFILES['heavy']['y_boost'], delta=0.05)   # the constant boost is in the flat band
        for m, h in slow:
            self.assertAlmostEqual(h / m, self.cli.PROFILES['heavy']['y_boost'] / self.cli.PROFILES['medium']['y_boost'], delta=0.05)
        for rows in gains.values():
            col = [r[4] for r in rows]
            self.assertEqual(col, sorted(col))                                           # the downward gain never dips

    def test_vertical_settings_can_be_tuned_and_are_validated(self):
        import argparse
        self.apply("ramp-turn-v")
        self.assertEqual(self.cli.set_cmd(argparse.Namespace(key="y_boost", value="1.4")), 0)
        self.assertEqual(self.cli.read_config()[1]["y_boost"], ["1.4"])
        self.assertEqual(self.cli.set_cmd(argparse.Namespace(key="y_boost", value="9")), 1)       # refused by the proxy
        self.assertEqual(self.cli.read_config()[1]["y_boost"], ["1.4"])                               # unchanged

    def test_axis_report_reads_the_recorders(self):
        edges = [2, 4, 6, 8, 10, 13, 16, 20, 25, 30, 40, 50, 65, 80, 100, 130, 170, 220, 300]
        dev = {"speed_edges_cm_s": edges,
               "axis_x_frames": [0, 0, 0, 0, 0, 0, 0, 0, 10, 40, 30, 5, 0, 0, 0, 0, 0, 0, 0, 0],
               "axis_y_frames": [0, 10, 40, 30, 15, 5, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
               "dir_counts": [300, 400, 100, 200]}
        lines = "\n".join(self.cli.axis_lines(dev))
        self.assertIn("horizontal:  half under 30 cm/s", lines)
        self.assertIn("vertical:    half under 6 cm/s", lines)
        self.assertIn("left 30%  right 40%  up 10%  down 20%", lines)
        self.assertIn("up:down 0.50", lines)
        self.assertEqual(self.cli.axis_lines({}), [])
        self.assertEqual(self.cli.axis_lines(dict(dev, axis_y_frames=[0] * 20)), [])


class RunLinesTests(unittest.TestCase):
    def setUp(self):
        self.cli = load_module()

    def test_the_lift_report_reads_the_recorders_and_flags_itself_as_an_estimate(self):
        edges = [0.5, 1, 2, 3, 4, 6, 8, 10, 13, 16, 20, 25, 30, 40, 60]
        blank = [0] * 16
        dev = {"len_edges_cm": edges, "speed_frames": [6000] * 10,                        # 60 s of movement
               "run_len_x": [0, 0, 5, 20, 30, 25, 10, 5, 3, 2, 0, 0, 0, 0, 0, 0],
               "run_len_y": [0, 10, 30, 10, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
               "lift_len_x": [0, 0, 0, 0, 0, 4, 6, 2, 0, 0, 0, 0, 0, 0, 0, 0], "lift_len_y": blank, "lifts": [12, 0]}
        text = "\n".join(self.cli.run_lines(dev))
        self.assertIn("horizontal one-direction strokes: 100", text)
        self.assertIn("12, 12.0 per minute of movement", text)
        self.assertIn("estimate", text)
        self.assertIn("strokes that ended in one: half under 8 cm", text)
        self.assertIn("vertical one-direction strokes: 50", text)
        self.assertIn("0.0 per minute", text)
        self.assertEqual(self.cli.run_lines({}), [])
        self.assertEqual(self.cli.run_lines(dict(dev, run_len_x=blank, run_len_y=blank)), [])


def smoothstep_ramp(v, lo, hi):
    if v >= hi:
        return 1.0
    if v <= lo:
        return 0.0
    x = math.log(v / lo) / math.log(hi / lo)
    return x * x * (3 - 2 * x)


class DirectionRuleTests(unittest.TestCase):
    """The equal-gain rule is checked on a smooth stand-in for the base curve, including that it does not drift."""

    @staticmethod
    def base(v):
        return 0.72 + 1.6 * (1 - math.exp(-((v / 25.0) ** 2)))

    def setUp(self):
        self.cli = load_module()
        self.extras = {}                                  # direction -> (boost, from, to) currently applied

    def eff(self, name, v):
        boost, lo, hi = self.extras.get(name, (1.0, 12.0, 45.0))
        return self.base(v) * (1 + (boost - 1) * smoothstep_ramp(v, lo, hi))

    PEAKS = {"left": 40.0, "right": 36.0, "up": 8.0, "down": 24.0}   # up needs far more help than down; both capped would tie

    def test_the_strongest_direction_is_the_reference_and_the_weak_ones_get_a_boost(self):
        plan = self.cli.plan_from_peaks(self.PEAKS, self.eff, self.base)
        self.assertTrue(plan["left"]["reference"])
        self.assertLess(plan["right"]["boost"], 1.15)                       # nearly as strong: barely touched
        self.assertGreater(plan["up"]["boost"], 1.4)                        # a weak direction gets a real boost
        self.assertGreater(plan["up"]["boost"], plan["down"]["boost"])
        for name in ("right", "up", "down"):
            self.assertLessEqual(plan[name]["boost"], 2.0)
            self.assertLess(plan[name]["from"], plan[name]["to"])
        self.assertGreaterEqual(plan["down"]["from"], 9.0)                  # the recoil band (flat to 9 cm/s) stays flat
        self.assertFalse(any(plan[n].get("keep") for n in ("right", "up", "down")))  # nothing is configured yet

    def test_it_never_weakens_a_direction_already_boosted_more(self):
        self.extras["up"] = (2.0, 2.5, 14.0)                 # the current manual setting is stronger than 60% equalisation
        plan = self.cli.plan_from_peaks({"left": 40.0, "right": 36.0, "up": 14.4, "down": 24.0}, self.eff, self.base)
        self.assertTrue(plan["up"]["keep"])
        self.assertGreater(plan["up"]["current_gain"], plan["up"]["suggested_gain"])
        self.assertFalse(plan["down"]["keep"])

    def test_the_recoil_floor_follows_the_given_value(self):
        plan = self.cli.plan_from_peaks(self.PEAKS, self.eff, self.base, down_floor=12.0)
        self.assertGreaterEqual(plan["down"]["from"], 12.0)

    def test_strength_scales_the_suggestion_from_nothing_to_full(self):
        none = self.cli.plan_from_peaks(self.PEAKS, self.eff, self.base, strength=0.0)
        part = self.cli.plan_from_peaks(self.PEAKS, self.eff, self.base, strength=0.5)
        full = self.cli.plan_from_peaks(self.PEAKS, self.eff, self.base, strength=1.0)
        for name in ("right", "up", "down"):
            self.assertEqual(none[name]["boost"], 1.0)
            self.assertLessEqual(part[name]["boost"], full[name]["boost"])
        self.assertGreater(full["up"]["boost"], part["up"]["boost"])

    def test_applying_the_plan_and_letting_the_hand_adapt_does_not_make_the_rule_run_away(self):
        first = self.cli.plan_from_peaks(self.PEAKS, self.eff, self.base)
        demand = {name: self.PEAKS[name] * self.eff(name, self.PEAKS[name]) for name in self.PEAKS}
        for name in ("right", "up", "down"):
            self.extras[name] = (first[name]["boost"], first[name]["from"], first[name]["to"])
        # the hand now needs less speed for the same screen movement: solve P * eff(P) = demand for each direction
        adapted = {}
        for name, want in demand.items():
            lo, hi = 0.1, 400.0
            for _ in range(80):
                mid = (lo + hi) / 2
                lo, hi = (mid, hi) if mid * self.eff(name, mid) < want else (lo, mid)
            adapted[name] = (lo + hi) / 2
        second = self.cli.plan_from_peaks(adapted, self.eff, self.base)
        for name in ("right", "up", "down"):
            self.assertAlmostEqual(second[name]["boost"], first[name]["boost"], delta=0.03, msg=name)
            self.assertAlmostEqual(second[name]["to"], first[name]["to"], delta=0.25 * first[name]["to"], msg=name)

    def test_bucket_mid_finds_the_bucket_holding_the_requested_fraction(self):
        edges = [2, 4, 6, 8, 10]
        counts = [0, 0, 0, 90, 5, 5]                      # 90% of the mass is in 6-8
        self.assertAlmostEqual(self.cli.bucket_mid(counts, edges, 0.9), math.sqrt(6 * 8), places=6)
        self.assertAlmostEqual(self.cli.bucket_mid([10, 0, 0, 0, 0, 0], edges, 0.9), math.sqrt(1 * 2), places=6)
        self.assertIsNone(self.cli.bucket_mid([0] * 6, edges, 0.9))

    def test_the_direction_report_reads_the_recorders(self):
        edges = [2, 4, 6, 8, 10, 13, 16, 20, 25, 30, 40, 50, 65, 80, 100, 130, 170, 220, 300]
        len_edges = [0.5, 1, 2, 3, 4, 6, 8, 10, 13, 16, 20, 25, 30, 40, 60]

        def row(index, n):
            r = [0] * 20
            r[index] = n
            return r

        def lrow(index, n):
            r = [0] * 16
            r[index] = n
            return r

        dev = {"speed_edges_cm_s": edges, "len_edges_cm": len_edges, "speed_frames": [6000] * 10,
               "dir_counts": [400, 300, 100, 200],
               "dir_peak_speeds": [row(10, 50), row(9, 40), row(3, 30), row(4, 30)],
               "dir_run_len": [lrow(5, 50), lrow(5, 40), lrow(2, 30), lrow(3, 30)],
               "dir_lifts": [6, 3, 0, 0]}
        text = "\n".join(self.cli.direction_lines(dev))
        self.assertIn("left   40%     50 strokes", text)
        self.assertIn("right  30%     40 strokes", text)
        self.assertIn("lifts 6 (6.0/min)", text)
        self.assertIn("up", text)
        self.assertEqual(self.cli.direction_lines({}), [])

    def test_recoil_lines_show_the_gain_spread_per_vertical_band_and_hide_thin_rows(self):
        bands, gains = [2, 4, 6, 9, 13], [0.73, 0.85, 1.0, 1.15, 1.3, 1.5, 1.75, 2.0, 2.4]

        def row(**buckets):
            r = [0] * 10
            for index, n in buckets.items():
                r[int(index[1:])] = n
            return r

        empty = row()
        applied = [empty] * 12
        coupled = [empty] * 12
        applied[6 + 1] = row(b0=900)                                  # down, 2-4 cm/s: always the floor
        coupled[6 + 1] = row(b0=500, b4=300, b7=100)                  # the same frames if total speed had been followed
        applied[6 + 3] = row(b0=50)                                   # down, 6-9: too few frames to report
        dev = {"vgain_applied": applied, "vgain_coupled": coupled, "vgain_band_edges_cm_s": bands, "vgain_edges": gains}
        text = "\n".join(self.cli.recoil_lines(dev))
        self.assertIn("down", text)
        self.assertIn("2-4 cm/s", text)
        self.assertIn("applied p10 <0.73  median <0.73  p90 <0.73", text)
        self.assertIn("total-speed coupling: p10 <0.73  median <0.73  p90 <2", text)
        self.assertNotIn("6-9", text)
        self.assertEqual(self.cli.recoil_lines({}), [])


class SuggestEndToEndTests(VerticalPresetTests):
    """suggest-directions on recorded-looking data, against the real proxy and a private config."""

    def stats(self, strokes=60):
        edges = [2, 4, 6, 8, 10, 13, 16, 20, 25, 30, 40, 50, 65, 80, 100, 130, 170, 220, 300]

        def row(index, n):
            r = [0] * 20
            r[index] = n
            return r

        def lrow(index, n):
            r = [0] * 16
            r[index] = n
            return r

        return {"devices": [{"name": "Test Mouse", "dpi": 3200, "speed_edges_cm_s": edges,
                             "len_edges_cm": [0.5, 1, 2, 3, 4, 6, 8, 10, 13, 16, 20, 25, 30, 40, 60],
                             "dir_peak_speeds": [row(10, strokes), row(10, strokes), row(3, strokes), row(4, strokes)],
                             "dir_run_len": [lrow(5, strokes), lrow(5, strokes), lrow(2, strokes), lrow(3, strokes)]}]}

    def run_suggest(self, stats, apply=False, strength=0.6, min_strokes=40):
        import argparse
        import contextlib
        import io
        self.cli.load_stats = lambda: stats
        self.apply("ramp-turn")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = self.cli.suggest_directions(argparse.Namespace(apply=apply, strength=strength, min_strokes=min_strokes))
        return rc, out.getvalue()

    def test_it_prints_a_plan_and_applying_it_writes_valid_keys(self):
        rc, text = self.run_suggest(self.stats(), apply=True)
        self.assertEqual(rc, 0)
        self.assertIn("reference: unchanged", text)
        self.assertIn("extra x", text)
        _, values = self.cli.read_config()
        self.assertGreater(float(values["y_up_boost"][0]), 1.2)                       # the weak vertical gets a real boost
        self.assertGreaterEqual(float(values["y_boost_from_cm_s"][0]), 9.0)           # down keeps the recoil band flat
        self.assertEqual(self.run_suggest(self.stats(), apply=False)[0], 0)           # and the result is still a valid config

    def test_not_enough_strokes_changes_nothing(self):
        before = self.cli.CONFIG.read_text() if self.cli.CONFIG.exists() else ""
        rc, text = self.run_suggest(self.stats(strokes=10))
        self.assertEqual(rc, 1)
        self.assertIn("not enough strokes", text)
        _, values = self.cli.read_config()
        self.assertEqual(values["y_up_boost"], ["1.0"])




def fake_device(scale=1, name="VXE"):
    """Counters shaped like the proxy's stats.json device entry; scale multiplies every counter."""
    return {"name": name, "dpi": 3200, "frames": 60000 * scale,
            "speed_edges_cm_s": [2, 4, 6, 8, 10, 13, 16, 20, 25, 30, 40, 50, 65, 80, 100, 130, 170, 220, 300],
            "len_edges_cm": [0.5, 1, 2, 3, 4, 6, 8, 10, 13, 16, 20, 25, 30, 40, 60],
            "speed_frames": [3000 * scale] * 20,                       # 60000 frames = 1 minute
            "dir_counts": [315000 * scale] * 2 + [0, 0],               # about 250 cm each way per minute at 3200 dpi
            "dir_lifts": [2 * scale, 5 * scale, 0, 0],
            "dir_peak_speeds": [[scale] * 20, [scale] * 20, [0] * 20, [0] * 20],
            "dir_run_len": [[0, scale] + [scale] * 14, [0, scale] + [scale] * 14, [0] * 16, [0] * 16]}


class MatchTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.cli = load_module()
        self.tmp = Path(tempfile.mkdtemp(prefix="fam-"))
        self.cli.STATE = self.tmp
        self.cli.SNAPS = self.tmp / "snapshots"
        self.cli.STATS = self.tmp / "stats.json"
        self.cli.PIDFILE = self.tmp / "proxy.pid"

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def line(t, text):
        return f"{t:.6f} host finals-accel[1]: {text}"

    def test_focus_blocks_join_alt_tabs_drop_menus_and_end_an_open_block_now(self):
        lines = [self.line(100, "game window focused: curve ON"), self.line(400, "game window unfocused: curve off"),
                 self.line(410, "game window focused: curve ON"), self.line(900, "game window unfocused: curve off"),
                 self.line(1000, "game window focused: curve ON"), self.line(1100, "game window unfocused: curve off"),
                 "-- boot --", self.line(2000, "game window focused: curve ON")]
        self.assertEqual(self.cli.focus_blocks(lines, now=2500), [(100.0, 900.0), (2000.0, 2500)])
        exited = [self.line(10, "game window focused: curve ON"), self.line(500, "game exited: stopping proxy")]
        self.assertEqual(self.cli.focus_blocks(exited), [(10.0, 500.0)])

    def test_the_window_brackets_the_block_with_snapshots_of_one_proxy_run(self):
        snaps = [{"unix": 50, "pid": 1}, {"unix": 300, "pid": 1}, {"unix": 950, "pid": 1}, {"unix": 960, "pid": 2}]
        before, after = self.cli.match_window((100, 900), snaps)
        self.assertEqual((before["unix"], after["unix"]), (50, 950))
        restarted = [{"unix": 50, "pid": 1}, {"unix": 90, "pid": 2}, {"unix": 1000, "pid": 1}]
        self.assertEqual(self.cli.match_window((100, 900), restarted)[1], None)     # pid 1's later copy is another run's
        self.assertIsNone(self.cli.match_window((100, 900), [{"unix": 200, "pid": 1}]))

    def test_the_difference_of_two_snapshots_is_the_play_in_between(self):
        before, after = fake_device(2), fake_device(5)
        got = self.cli.play_summary([self.cli.counters_minus(after, before)])
        want = self.cli.play_summary([fake_device(3)])
        for key, value in want.items():
            self.assertAlmostEqual(got[key], value, places=6, msg=key)
        self.assertAlmostEqual(want["minutes"], 3.0)
        self.assertAlmostEqual(want["hand_cm_min"], 500.0, places=0)
        self.assertAlmostEqual(want["edge_per_min"], 5.0)
        self.assertEqual(self.cli.counters_minus(after, before)["len_edges_cm"], after["len_edges_cm"])   # edges are kept

    def test_match_reports_the_last_block_and_refuses_without_snapshots(self):
        import argparse
        import contextlib
        import io
        import json
        self.cli.journal_lines = lambda: [self.line(1000, "game window focused: curve ON"),
                                          self.line(1600, "game window unfocused: curve off")]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.cli.match(argparse.Namespace(back=0, list=False)), 1)
        self.assertIn("no snapshots", out.getvalue())
        self.cli.SNAPS.mkdir()
        for t, scale in ((990, 4), (1300, 6), (1620, 10)):
            (self.cli.SNAPS / f"{t}.json").write_text(json.dumps({"unix": t, "pid": 7, "stats": {"devices": [fake_device(scale)]}}))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.cli.match(argparse.Namespace(back=0, list=False)), 0)
        text = out.getvalue()
        self.assertIn("this match", text)
        self.assertIn(" 6.0 min", text)                           # 10 - 4 minutes of counters
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.cli.match(argparse.Namespace(back=1, list=False)), 1)

    def test_snapshot_keeps_a_copy_only_when_the_counters_moved_and_prunes_old_ones(self):
        import json
        import subprocess
        import sys
        import time
        control = self.tmp / "frames"
        control.write_text("100")
        fake = (f"import json, signal, time\n"
                f"def dump(*_):\n"
                f"    open({str(self.cli.STATS)!r}, 'w').write(json.dumps({{'devices': [{{'frames': int(open({str(control)!r}).read())}}]}}))\n"
                f"signal.signal(signal.SIGUSR2, dump)\n"
                f"while True: time.sleep(0.05)\n")
        proc = subprocess.Popen([sys.executable, "-I", "-c", fake])
        self.addCleanup(proc.kill)
        time.sleep(0.3)
        self.cli.SNAPS.mkdir()
        stale = self.cli.SNAPS / f"{int(time.time()) - 4 * 86400}.json"
        stale.write_text("{}")
        frames = self.cli.snapshot(proc.pid, None)
        self.assertEqual(frames, 100)
        kept = [p for p in self.cli.SNAPS.glob("*.json")]
        self.assertEqual(len(kept), 1)                            # the new copy; the 4-day-old one is pruned
        self.assertEqual(json.loads(kept[0].read_text())["pid"], proc.pid)
        time.sleep(1.1)
        self.assertEqual(self.cli.snapshot(proc.pid, frames), 100)
        self.assertEqual(len(list(self.cli.SNAPS.glob("*.json"))), 1)   # unchanged counters: no new copy
        control.write_text("250")
        self.assertEqual(self.cli.snapshot(proc.pid, frames), 250)
        self.assertEqual(len(list(self.cli.SNAPS.glob("*.json"))), 2)


class AbTestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import shutil
        import subprocess
        import tempfile
        if shutil.which("gcc") is None:
            raise unittest.SkipTest("gcc not available")
        cls.tmp = Path(tempfile.mkdtemp(prefix="faab-"))
        cls.exe = cls.tmp / "accel-proxy"
        subprocess.run(["gcc", "-O2", "-o", str(cls.exe), str(TOOL.parent / "accel-proxy.c"), "-lm"], check=True)

    @classmethod
    def tearDownClass(cls):
        import shutil
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.cli = load_module()
        self.cli.CONFIG = self.tmp / "config"
        self.cli.STATE = self.tmp / "state"
        self.cli.PIDFILE = self.cli.STATE / "proxy.pid"
        self.cli.BIN = self.exe
        self.cli.CONFIG.write_text("device = Test Mouse\ndpi.Test Mouse = 3200\ncurve = table\npoint = 3 0.6\npoint = 70 3\n"
                                   "x_point = 3 0.6\nx_point = 70 5\n")

    def test_events_count_only_the_chosen_mode(self):
        lines = ["[TrackTrainingManager] Starting with skill level 198", "noise",
                 "[TechniqueTrainingManager] Duration of current run: 175.2 seconds.",
                 "[TrackTrainingManager] Duration of current run: 60 seconds.",
                 "[TrackTrainingManager] Starting with skill level -3"]
        self.assertEqual(self.cli.ab_events(lines, "TrackTraining"), [("start", 198), ("end", None), ("start", -3)])

    def test_track_plan_pairs_one_a_and_one_b_on_each_path(self):
        plan = self.cli.track_plan(12, 500)
        self.assertEqual(len(plan), 12)
        for k in range(0, 12, 2):
            self.assertEqual(plan[k]["seed"], plan[k + 1]["seed"])
            self.assertEqual({plan[k]["variant"], plan[k + 1]["variant"]}, {"A", "B"})
        self.assertEqual(len({p["seed"] for p in plan}), 6)
        self.assertEqual("".join(p["variant"] for p in plan[:4]), "ABBA")       # order alternates against learning trends

    def test_paired_result_is_exact_and_signed_b_minus_a(self):
        res = [{"variant": v, "seed": s, "err_deg": e, "on_target": o}
               for s, (ea, eb) in enumerate([(5, 4), (6, 5), (4, 3), (7, 6)])
               for v, e, o in (("A", ea, 0.5), ("B", eb, 0.6))]
        out = self.cli.paired_result(res)
        self.assertEqual(out["pairs"], 4)
        self.assertAlmostEqual(out["err_diff"], -1.0)
        self.assertAlmostEqual(out["err_p"], 2 / 16)                            # all four pairs agree: 2 of 16 sign patterns
        self.assertAlmostEqual(out["on_diff"], 0.1)
        self.assertIsNone(self.cli.paired_result([{"variant": "A", "seed": 1, "err_deg": 1, "on_target": 1}]))

    def test_paired_result_compares_scenario_metrics(self):
        res = [{"variant": v, "seed": s, "err_deg": e, "on_target": o, "acquire_s": a, "overshoot_deg": q}
               for s, (ea, eb, aa, ab, qa, qb) in enumerate([(5, 4, 1.0, 0.8, 3, 2), (6, 5, 1.2, 0.9, 4, 3)])
               for v, e, o, a, q in (("A", ea, 0.5, aa, qa), ("B", eb, 0.6, ab, qb))]
        out = self.cli.paired_result(res, ("err_deg", "on_target", "acquire_s", "overshoot_deg"))
        self.assertAlmostEqual(out["acquire_s_diff"], -0.25)
        self.assertAlmostEqual(out["overshoot_deg_diff"], -1.0)
        self.assertAlmostEqual(out["acquire_s_A"], 1.1)
        self.assertAlmostEqual(out["acquire_s_B"], 0.85)

    def test_track_scenario_payloads_are_public_and_weapon_specific(self):
        close = self.cli.track_scenario("close")
        self.assertEqual(close["kind"], "track")
        self.assertNotIn("variant", close)
        recoil = self.cli.track_scenario("recoil", "shak")
        self.assertEqual((recoil["kind"], recoil["weapon"]), ("recoil", "ShAK-50"))
        self.assertEqual((recoil["recoil"]["rpm"], recoil["recoil"]["mag"]), (420, 20))      # ShAK-50: 420 RPM, 20 rounds
        self.assertNotEqual(self.cli.track_scenario("recoil", "lewis")["recoil"], recoil["recoil"])

    def test_tracktest_path_module_stays_in_bounds_and_scores_flicks(self):
        import json
        import shutil
        import subprocess
        node = shutil.which("node")
        if node is None:
            self.skipTest("node not available")
        script = """
const {makePath}=require(process.argv[1]);
const sc=JSON.parse(process.argv[2]);
const p=makePath(7, sc);
let maxAz=0;
for (let i=0;i<1200;i++) {
  p.step(1/60);
  maxAz=Math.max(maxAz, Math.abs(p.az));
  if (p.observe) p.observe(0);
}
console.log(JSON.stringify({maxAz, metrics:p.metrics()}));
"""
        for name in ("close", "long", "recoil"):
            sc = self.cli.track_scenario(name)
            out = subprocess.run([node, "-e", script, str(TOOL.parent / "tracktest-path.js"), json.dumps(sc)],
                                 capture_output=True, text=True, check=True, timeout=10)
            got = json.loads(out.stdout)
            self.assertLessEqual(got["maxAz"], sc["az_limit"] + 1e-6, name)
        flick = self.cli.track_scenario("flick")
        out = subprocess.run([node, "-e", script, str(TOOL.parent / "tracktest-path.js"), json.dumps(flick)],
                             capture_output=True, text=True, check=True, timeout=10)
        got = json.loads(out.stdout)["metrics"]
        self.assertGreater(got["flick_targets"], 0)
        self.assertGreater(got["flick_hits"], 0)
        self.assertLess(got["acquire_s"], 0.1)

    def test_tracktest_session_over_http_switches_blind_and_restores(self):
        import argparse
        import contextlib
        import io
        import json
        import socket
        import threading
        import time
        import urllib.request
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        bfile = self.tmp / "tb.txt"
        bfile.write_text("3 0.6\n70 4\n")
        live = self.cli.CONFIG.read_text()
        applied = []
        real_write = self.cli.write_config

        def spy(lines):
            applied.append("B" if any(l.startswith("# sideways: tracktest-B") for l in lines)
                           else ("A-on" if "mode = always" in lines else "live"))
            return real_write(lines)
        self.cli.write_config = spy
        out, rc = io.StringIO(), {}

        def run():
            with contextlib.redirect_stdout(out):
                rc["rc"] = self.cli.tracktest(argparse.Namespace(b_points=str(bfile), b_set=[], scenario="close", weapon="lewis",
                                                                 trials=4, warmups=1, port=port, seed=7, idle_timeout=30,
                                                                 no_proxy=True))
        t = threading.Thread(target=run, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{port}"
        for _ in range(50):
            try:
                page = urllib.request.urlopen(base + "/", timeout=2).read().decode()
                break
            except OSError:
                time.sleep(0.1)
        self.assertIn("Aim Curve Test", page)

        def post(path, body=None):
            req = urllib.request.Request(base + path, data=json.dumps(body or {}).encode(), headers={"Content-Type": "application/json"})
            return json.loads(urllib.request.urlopen(req, timeout=5).read())
        post("/calibrate", {"phase": "start"})
        self.assertEqual(post("/calibrate", {"phase": "end", "counts": 1000})["scale"], 1.0)   # no proxy: neutral scale
        trials = []
        while True:
            nxt = post("/next")
            if nxt.get("done"):
                break
            self.assertNotIn("variant", nxt)                                    # the page never learns the variant
            post("/go")
            trials.append(nxt)
            post("/result", {"id": nxt["id"], "err_deg": 3.0 if applied[-1] == "B" else 4.0, "on_target": 0.5})
        t.join(10)
        self.assertEqual(rc.get("rc"), 0)
        self.assertEqual(len(trials), 5)                                        # 1 warm-up + 4 scored
        go_variants = [v for v in applied if v in ("A-on", "B")]
        self.assertEqual(go_variants, ["A-on", "A-on", "A-on", "B", "B", "A-on"])   # calibration, warm-up, then A B | B A
        self.assertEqual(applied[-1], "live")
        self.assertEqual(self.cli.CONFIG.read_text(), live)
        self.assertIn("Aim error: A 4.00 deg, B 3.00 deg", out.getvalue())

    def test_tracktest_recoil_b_set_records_metrics_and_restores(self):
        import argparse
        import contextlib
        import io
        import json
        import socket
        import threading
        import time
        import urllib.request
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        live = self.cli.CONFIG.read_text()
        seen = []
        real_write = self.cli.write_config

        def spy(lines):
            seen.append(list(lines))
            return real_write(lines)
        self.cli.write_config = spy
        out, rc = io.StringIO(), {}

        def run():
            with contextlib.redirect_stdout(out):
                rc["rc"] = self.cli.tracktest(argparse.Namespace(
                    b_points=None, b_set=["y_boost=1.7"], scenario="recoil", weapon="lewis",
                    trials=2, warmups=0, port=port, seed=9, idle_timeout=30, no_proxy=True))
        t = threading.Thread(target=run, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{port}"
        for _ in range(50):
            try:
                page = urllib.request.urlopen(base + "/", timeout=2).read().decode()
                break
            except OSError:
                time.sleep(0.1)
        self.assertIn("Aim Curve Test", page)
        self.assertIn("tracktest-path.js", page)

        def post(path, body=None):
            req = urllib.request.Request(base + path, data=json.dumps(body or {}).encode(), headers={"Content-Type": "application/json"})
            return json.loads(urllib.request.urlopen(req, timeout=5).read())
        self.assertEqual(urllib.request.urlopen(base + "/tracktest-path.js", timeout=2).status, 200)
        post("/calibrate", {"phase": "start"})
        post("/calibrate", {"phase": "end", "counts": 1000})
        nxt = post("/next")
        self.assertEqual(nxt["scenario"]["kind"], "recoil")
        self.assertEqual(nxt["scenario"]["weapon"], "Lewis Gun")
        self.assertNotIn("variant", nxt)
        post("/go")
        post("/result", {"id": nxt["id"], "err_deg": 4.0, "on_target": 0.5, "shots": 40, "fire_frac": 0.9,
                         "kick_deg": 64, "hand_down_deg": 48, "corr_ratio": 0.75})
        nxt = post("/next")
        post("/go")
        post("/result", {"id": nxt["id"], "err_deg": 4.0, "on_target": 0.5, "shots": 44, "fire_frac": 0.9,
                         "kick_deg": 70, "hand_down_deg": 56, "corr_ratio": 0.8})
        self.assertTrue(post("/next").get("done"))
        t.join(10)
        self.assertEqual(rc.get("rc"), 0)
        self.assertTrue(any("y_boost = 1.7" in lines for lines in seen))       # variant B applied the requested key
        self.assertFalse(any("y_boost = 1.7" in lines for lines in seen[:1]))   # the live config was not changed
        self.assertEqual(self.cli.CONFIG.read_text(), live)
        self.assertIn("Down-correction ratio", out.getvalue())
        self.assertIn("Trigger held", out.getvalue())
        self.assertIn("Shots: A 40, B 44", out.getvalue())

    def test_custom_training_events_follow_only_that_training(self):
        cfg = lambda cid: f"[GameModeRunner] Runner initializing config <color=#FFFFFFFF>{cid}</color> (trial: <color=#FFFFFFFF>False</color>)"
        tf2, other = "b620a48a-483b-4137-a407-586a742f3f67", "c7fa9c4d-cc0b-4108-9bf6-3e31637677b9"
        lines = [cfg(tf2), "[GameModeRunner] Starting with eased-in skill level 200 (w/o ease in: 200",
                 "[SteamStats] Incrementing Steam stat 'STAT_CUSTOM_TRAINING_COMPLETED' by 1",
                 "[SteamStats] Incrementing Steam stat (global) 'STAT_CUSTOM_TRAINING_COMPLETED_GLOBAL' by 1",
                 cfg(tf2), "[GameModeRunner] Starting with eased-in skill level 37 (w/o ease in: 41",
                 cfg(other), "[GameModeRunner] Starting with eased-in skill level 200 (w/o ease in: 200",
                 "[SteamStats] Incrementing Steam stat 'STAT_CUSTOM_TRAINING_COMPLETED' by 1"]
        state = {}
        self.assertEqual(self.cli.ab_events(lines[:4], "Custom:b620a48a", state), [("start", 200), ("end", None)])
        self.assertEqual(self.cli.ab_events(lines[4:], "Custom:b620a48a", state), [("start", 41)])   # the other training is ignored
        self.assertEqual(self.cli.ab_events(lines, "TrackTraining"), [])

    def test_permutation_test_and_means(self):
        res = self.cli.ab_result([("A", 1), ("B", 9), ("B", 8), ("A", 2), ("B", 7), ("A", 0), ("A", 1), ("B", 10)])
        self.assertAlmostEqual(res["mean_a"], 1.0)
        self.assertAlmostEqual(res["mean_b"], 8.5)
        self.assertAlmostEqual(res["p"], 2 / 70)                       # only the observed split and its mirror are as extreme
        same = self.cli.ab_result([("A", 3), ("B", 3), ("B", 3), ("A", 3)])
        self.assertEqual(same["p"], 1.0)
        self.assertIsNone(self.cli.ab_result([("A", 1)]))

    def test_band_share_reads_the_horizontal_recorder(self):
        dev = fake_device(1)
        dev["axis_x_frames"] = [0] * 20
        dev["axis_x_frames"][8] = 100                                  # all frames at 20-25 cm/s
        self.assertAlmostEqual(self.cli.band_share(dev), 1.0)
        dev["axis_x_frames"][2] = 100                                  # plus the same number at 4-6 cm/s
        self.assertAlmostEqual(self.cli.band_share(dev), 22.5 / 27.5)

    def test_end_to_end_switches_in_the_balanced_order_and_restores_the_live_config(self):
        import argparse
        import contextlib
        import io
        import threading
        import time
        log = self.tmp / "Player.log"
        log.write_text("old content from an earlier run\n")
        bfile = self.tmp / "b.txt"
        bfile.write_text("3 0.6\n70 4\n")
        live = self.cli.CONFIG.read_text()
        seen = []
        real_write = self.cli.write_config

        def spy(lines):
            seen.append("B" if any(l.startswith("# sideways: abtest-B") for l in lines) else "A")
            return real_write(lines)
        self.cli.write_config = spy

        def player():
            time.sleep(0.8)
            with log.open("a") as f:
                for level in (200, 205, 203, 210, 212):
                    f.write(f"[TrackTrainingManager] Starting with skill level {level}\n"); f.flush(); time.sleep(0.6)
                    if level != 212:
                        f.write("[TrackTrainingManager] Duration of current run: 60 seconds.\n"); f.flush(); time.sleep(0.6)
        threading.Thread(target=player, daemon=True).start()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = self.cli.abtest(argparse.Namespace(b_points=str(bfile), mode="TrackTraining", runs=4, log=str(log), timeout=30,
                                                    from_start=False))
        self.assertEqual(rc, 0)
        self.assertEqual(seen, ["A", "B", "B", "A", "A"])            # run 1 A, then B, B, A, and the live config restored
        self.assertEqual(self.cli.CONFIG.read_text(), live)
        text = out.getvalue()
        self.assertIn("A (live) mean +3.5, B mean +2.5", text)       # A: +5 (run 1) and +2 (run 4); B: -2 (run 2) and +7 (run 3)
        self.assertNotIn("old content", text)


DUEL_SIM = r"""
const T = require(process.argv[1]);
const [style, snaptap, rollMs, seeds] = JSON.parse(process.argv[2]);
const out = [];
for (let seed = 1; seed <= seeds; seed++) {
  // The hold pattern would otherwise pin the player against the wall (one direction held), which
  // says nothing about the key accounting these tests are about.
  const sc = { snaptap, move: style.hold ? { arena: style.arena || 1000, room: style.room || 12 } : {}, enemy: {} };
  const me = T.makeMover(sc), en = T.makeEnemy(seed, sc), r = T.rng(seed + 7);
  let t = 0, next = 0, key = "d", release = null, held = false; const dt = 1 / 480;
  while (t < 20) {
    if (style.hold) {
      // The SnapKey pattern: one key held down for the whole round, the other tapped.
      if (!held) { me.key("a", true); held = true; }
      if (style.period && t >= next) {
        me.key("d", true);
        // The tap has to last at least one frame, or the game never sees it.
        release = { key: "d", at: t + (rollMs > 0 ? rollMs / 1000 : dt) };
        next = t + (style.jitter ? style.period * (0.4 + 1.2 * r()) : style.period);
      }
    } else if (style.period && t >= next) {
      const o = key === "d" ? "a" : "d"; me.key(o, true);
      if (rollMs > 0) release = { key, at: t + rollMs / 1000 }; else me.key(key, false);
      key = o; next = t + (style.jitter ? style.period * (0.4 + 1.2 * r()) : style.period);
    }
    if (release && t >= release.at) { me.key(release.key, false); release = null; }
    me.step(dt); en.step(dt, t, me); t += dt;
  }
  out.push({ ...me.metrics(), ...en.metrics() });
}
console.log(JSON.stringify(out));
"""


class DuelModelTests(unittest.TestCase):
    """The dodge model behind the duel drill (tracktest-path.js), run in Node."""

    def sim(self, style, snaptap=True, roll_ms=0, seeds=30):
        import json
        import shutil
        import subprocess
        node = shutil.which("node")
        if node is None:
            self.skipTest("node not available")
        out = subprocess.run([node, "-e", DUEL_SIM, str(TOOL.parent / "tracktest-path.js"), json.dumps([style, snaptap, roll_ms, seeds])],
                             capture_output=True, text=True, check=True).stdout
        rows = json.loads(out)
        return {k: sum(r[k] for r in rows) / len(rows) for k in rows[0]}

    def test_standing_still_is_always_hit(self):
        m = self.sim({})
        self.assertGreater(m["hit_on_me"], 0.97)
        self.assertGreater(m["still_frac"], 0.99)
        self.assertEqual(m["changes_per_s"], 0)

    def test_the_cues_read_the_tap_pace_and_the_flick_length(self):
        """The page's cues come from the mover: the rate of the last presses and the length of a typical press (the median, so
        a hold does not skew it). The hold-A / tap-D chain must read as the taps, not as the hold."""
        fast = self.sim({"hold": True, "period": 0.25, "jitter": 0}, True, 110, 10)
        self.assertAlmostEqual(fast["tap_rate"], 4.0, delta=0.6)      # a tap every 0.25 s
        self.assertAlmostEqual(fast["tap_press_ms"], 110, delta=15)    # the flick, not the 20 s hold
        slow = self.sim({"hold": True, "period": 0.5, "jitter": 0}, True, 200, 10)
        self.assertAlmostEqual(slow["tap_rate"], 2.0, delta=0.4)
        self.assertAlmostEqual(slow["tap_press_ms"], 200, delta=20)

    def test_the_room_is_measured_not_enforced(self):
        """A one-way strafe pattern (hold A, tap D - which is what the SnapKey is for) walks out of a small room. If the wall
        stopped him there, the wall would decide the fight instead of his aim: the same pattern scored 54% hits on him in an
        open arena and 76% in the 12 m room. So the arena is wide and the room is measured."""
        m = self.sim({"hold": True, "period": 0.33, "arena": 30.0, "room": 12.0}, True, 120, 10)
        self.assertLess(m["wall_frac"], 0.01)                 # the arena never stops him
        self.assertGreater(m["out_frac"], 0.0)                # but the drill says how much of the round he was outside a 12 m room
        self.assertLess(m["hit_on_me"], 0.75)                 # and his pattern is not punished for it
        # The same pattern in a small room that really does stop him: that is the artefact the drill no longer has.
        room = self.sim({"hold": True, "period": 0.33, "arena": 6.0, "room": 12.0}, True, 120, 10)
        self.assertGreater(room["hit_on_me"], m["hit_on_me"] + 0.1)

    def test_a_readable_rhythm_is_punished_and_irregular_strafes_win(self):
        fixed = self.sim({"period": 0.3})
        irregular = self.sim({"period": 0.3, "jitter": 1})
        self.assertLess(fixed["rhythm_cv"], 0.05)
        self.assertGreater(irregular["rhythm_cv"], 0.25)
        self.assertLess(irregular["hit_on_me"], fixed["hit_on_me"] - 0.15)

    def test_tiny_fast_wiggles_get_centre_aimed(self):
        sweet = self.sim({"period": 0.3, "jitter": 1})
        jiggle = self.sim({"period": 0.12, "jitter": 1})
        slow = self.sim({"period": 1.0, "jitter": 1})
        self.assertLess(sweet["hit_on_me"], jiggle["hit_on_me"] - 0.1)
        self.assertLess(sweet["hit_on_me"], slow["hit_on_me"] - 0.1)

    def test_snap_tap_only_matters_when_both_keys_are_held(self):
        clean_on, clean_off = self.sim({"period": 0.3, "jitter": 1}, True), self.sim({"period": 0.3, "jitter": 1}, False)
        self.assertAlmostEqual(clean_on["hit_on_me"], clean_off["hit_on_me"], places=6)     # no overlap: identical
        self.assertEqual(clean_on["overlaps"], 0)
        roll_on = self.sim({"period": 0.3, "jitter": 1}, True, 100)
        roll_off = self.sim({"period": 0.3, "jitter": 1}, False, 100)
        self.assertGreater(roll_on["overlaps"], 10)
        self.assertGreater(roll_off["still_frac"], roll_on["still_frac"])               # vanilla stops while both are held
        self.assertLess(roll_on["hit_on_me"], roll_off["hit_on_me"])

    def test_the_key_split_tells_a_hold_a_tap_and_a_gap_apart(self):
        """What the game sees: one key down the whole round = a hold. Both down for part of it = rolled presses (a stop with
        vanilla handling). Neither down = a gap between taps, which stops the strafe as surely as an overlap does."""
        clean = self.sim({"period": 0.3, "jitter": 1}, True)
        self.assertAlmostEqual(clean["key_one_frac"], 1.0, places=3)                    # the game always sees one key
        self.assertAlmostEqual(clean["key_both_frac"], 0.0, places=3)                   # last-input priority: never two
        self.assertAlmostEqual(clean["key_none_frac"], 0.0, places=3)
        self.assertAlmostEqual(clean["key_one_frac"] + clean["key_both_frac"] + clean["key_none_frac"], 1.0, places=6)
        roll = self.sim({"period": 0.3, "jitter": 1}, True, 100)
        self.assertAlmostEqual(roll["key_both_frac"], 0.0, places=3)                    # priority: the game never sees both
        self.assertGreater(roll["phys_both_frac"], 0.2)                                # but the hands did overlap
        self.assertAlmostEqual(roll["key_none_frac"], 0.0, places=3)
        vanilla = self.sim({"period": 0.3, "jitter": 1}, False, 100)
        self.assertGreater(vanilla["key_both_frac"], 0.2)                               # vanilla: the game sees both, and stops
        self.assertAlmostEqual(vanilla["key_one_frac"] + vanilla["key_both_frac"] + vanilla["key_none_frac"], 1.0, places=6)

    def test_the_snapkey_pattern_holds_one_key_and_taps_the_other(self):
        """Hold-A / tap-D setup: A held for the whole round, D tapped. With last-input priority the game sees one key at a
        time, so the strafe never stops; with vanilla handling every tap is a stop."""
        # A 40 ms tap, which is what a real tap of a key is.
        hold = self.sim({"period": 0.3, "jitter": 1, "hold": True}, True, 40)
        self.assertAlmostEqual(hold["key_a_frac"], 1.0, places=3)                       # A down the whole round
        self.assertLess(hold["key_d_frac"], 0.2)                                       # D only during the taps
        self.assertEqual(hold["presses_a"], 1)                                         # one long press of A
        self.assertGreater(hold["presses_d"], 20)                                      # many short taps of D
        self.assertGreater(hold["press_a_ms"], 15000)                                  # A was never released
        self.assertLess(hold["press_d_ms"], 100)                                       # D was tapped, not held
        self.assertAlmostEqual(hold["key_none_frac"], 0.0, places=3)                   # never a gap: always one key down
        self.assertAlmostEqual(hold["key_both_frac"], 0.0, places=3)                   # the game never sees two keys
        self.assertGreater(hold["changes_per_s"], 2.0)                                 # the taps are the direction changes
        self.assertLess(hold["still_frac"], 0.15)                                      # and the strafe keeps moving
        # With vanilla handling the game sees both keys during every tap, so the direction never flips: the taps
        # are only slowdowns. With last-input priority (the SnapKey) every tap is an instant direction change.
        vanilla = self.sim({"period": 0.3, "jitter": 1, "hold": True}, False, 40)
        self.assertGreater(vanilla["key_both_frac"], 0.1)                              # the game sees both keys
        self.assertLess(vanilla["changes_per_s"], 0.5)                                # and so the direction never flips
        self.assertGreater(hold["changes_per_s"], vanilla["changes_per_s"] + 2.0)


class DrillTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import shutil
        import subprocess
        import tempfile
        if shutil.which("gcc") is None:
            raise unittest.SkipTest("gcc not available")
        cls.tmp = Path(tempfile.mkdtemp(prefix="fadr-"))
        cls.exe = cls.tmp / "accel-proxy"
        subprocess.run(["gcc", "-O2", "-o", str(cls.exe), str(TOOL.parent / "accel-proxy.c"), "-lm"], check=True)

    @classmethod
    def tearDownClass(cls):
        import shutil
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.cli = load_module()
        self.cli.CONFIG = self.tmp / "config"
        self.cli.STATE = self.tmp / "state"
        self.cli.PIDFILE = self.cli.STATE / "proxy.pid"
        self.cli.STATS = self.cli.STATE / "stats.json"
        self.cli.DRILL_HISTORY = self.cli.STATE / "drill-history.json"
        self.cli.TRAIN_HISTORY = self.cli.STATE / "train-history.json"
        self.cli.BIN = self.exe
        self.cli.CONFIG.write_text("device = Test Mouse\ndpi.Test Mouse = 3200\ncurve = table\npoint = 3 0.6\npoint = 70 3\n")
        self.cli.STATE.mkdir(parents=True, exist_ok=True)
        for history in (self.cli.DRILL_HISTORY, self.cli.TRAIN_HISTORY):   # every test starts with an empty history
            if history.exists():
                history.unlink()

    def test_duel_and_cashout_payloads(self):
        duel = self.cli.track_scenario("duel")
        self.assertTrue(duel["duel"])
        self.assertEqual((duel["weapon"], duel["recoil"]["rpm"], duel["recoil"]["mag"]), ("ShAK-50", 420, 20))
        self.assertEqual(duel["ads"]["zoom"], 1.25)
        self.assertIn("react_s", duel["enemy"])
        self.assertEqual(duel["body"], {"half_w": 0.45, "height": 1.8})
        self.assertEqual(duel["move"]["arena"], 30.0)          # the arena is wide: the room is measured, not enforced
        self.assertEqual(duel["move"]["room"], 12.0)
        self.assertIsNone(duel["speed_min"])                                  # angular speed comes from physical m/s
        self.assertEqual((duel["speed_mps_min"], duel["speed_mps_max"]), (3.5, 5.5))
        self.assertNotIn("duel", self.cli.track_scenario("cashout"))

    def test_body_hitbox_and_physical_target_speed(self):
        import json
        import shutil
        import subprocess
        node = shutil.which("node")
        if node is None:
            self.skipTest("node not available")
        duel = self.cli.track_scenario("duel")
        circle = dict(duel)
        circle.pop("body")
        script = """
const T=require(process.argv[1]);
const body=JSON.parse(process.argv[2]), dot=JSON.parse(process.argv[3]);
const at=(sc,daz,del)=>T.aimOnTarget(sc, 10, 0, 0, daz, del);
console.log(JSON.stringify({
 body: [at(body,0,0), at(body,2.5,0), at(body,3.0,0), at(body,0,4.5), at(body,0,5.5)],
 dot: [at(dot,0,0), at(dot,1.5,0), at(dot,2.0,0)],
 speed10: T.trackSpeed({speed_mps_min:4, speed_mps_max:4}, 10, () => 0),
 speed20: T.trackSpeed({speed_mps_min:4, speed_mps_max:4}, 20, () => 0)
}));
"""
        out = subprocess.run([node, "-e", script, str(TOOL.parent / "tracktest-path.js"), json.dumps(duel), json.dumps(circle)],
                             capture_output=True, text=True, check=True, timeout=10)
        got = json.loads(out.stdout)
        self.assertEqual(got["body"], [True, True, False, True, False])
        self.assertEqual(got["dot"], [True, True, False])
        self.assertAlmostEqual(got["speed10"], 21.8, delta=0.1)               # 4 m/s at 10 m
        self.assertAlmostEqual(got["speed20"], 11.31, delta=0.1)              # the same person at 20 m covers half the angle

    def test_auto_difficulty_scales_a_body_and_keeps_the_circle_path(self):
        body = self.cli.track_scenario("cashout")
        self.cli.auto_difficulty(body, 0.1)
        self.assertGreater(body["body"]["half_w"], 0.45)
        self.assertGreater(body["body"]["height"], 1.8)
        dot = self.cli.track_scenario("close")
        self.cli.auto_difficulty(dot, 0.1)
        self.assertGreater(dot["radius"], 0.32)

    def test_every_drill_round_gets_its_own_distance_and_speed(self):
        """Regression: xorshift32 gave neighbouring seeds nearly the same first numbers, so all four duels were the same fight
        (~9.85 m, the same target speed) and the 6-15 m range the scenario promises never happened."""
        import json
        import shutil
        import subprocess
        node = shutil.which("node")
        if node is None:
            self.skipTest("node not available")
        duel = self.cli.track_scenario("duel")
        script = """
const T=require(process.argv[1]);
const sc=JSON.parse(process.argv[2]), seeds=JSON.parse(process.argv[3]);
const out=seeds.map(s=>{const p=T.makePath(s, sc); return {dist:p.dist, mps:p.speed_mps};});
console.log(JSON.stringify(out));
"""
        out = subprocess.run([node, "-e", script, str(TOOL.parent / "tracktest-path.js"), json.dumps(duel),
                              json.dumps(list(self.cli.DRILL_SEEDS))],
                             capture_output=True, text=True, check=True, timeout=10)
        rows = json.loads(out.stdout)
        dists = [r["dist"] for r in rows]
        speeds = [r["mps"] for r in rows]
        self.assertEqual(len(set(round(d, 3) for d in dists)), len(dists))       # no two rounds at the same distance
        self.assertEqual(len(set(round(s, 3) for s in speeds)), len(speeds))     # no two rounds at the same speed
        self.assertTrue(all(duel["dist_min"] <= d <= duel["dist_max"] for d in dists))
        self.assertTrue(all(duel["speed_mps_min"] - 1e-6 <= s <= duel["speed_mps_max"] + 1e-6 for s in speeds))
        duel_rows = rows[:4]
        self.assertGreater(max(r["dist"] for r in duel_rows) - min(r["dist"] for r in duel_rows), 2.0)   # the four duels differ

    def test_aim_by_distance_bands_use_the_stored_target_distance(self):
        hist = [{"model": self.cli.DRILL_MODEL, "results": [
            {"scenario": "duel", "dist": 7.0, "on_target": 0.2}, {"scenario": "duel", "dist": 8.0, "on_target": 0.4},
            {"scenario": "duel", "dist": 10.0, "on_target": 0.3}, {"scenario": "flick", "dist": 10.0, "on_target": 0.5}]},
            {"model": self.cli.DRILL_MODEL - 1, "results": [{"scenario": "duel", "dist": 7.0, "on_target": 0.9}]}]
        bands = self.cli.drill_distance_bands(hist)
        self.assertEqual([b[0] for b in bands], ["6-9 m", "9-12 m"])
        self.assertAlmostEqual(bands[0][1], 0.3)          # (0.2 + 0.4) / 2
        self.assertEqual(bands[0][2], 2)
        self.assertAlmostEqual(bands[1][1], 0.3)
        self.assertEqual(bands[1][2], 1)
        text = "\n".join(self.cli.drill_lines(hist))
        self.assertIn("6-9 m 30.0% (n=2)", text)
        self.assertNotIn("90.0%", text)                   # the older model is skipped

    def run_drill(self, port_holder, sessions_scores, mode='drill', score=None):
        import argparse
        import contextlib
        import io
        import json
        import socket
        import threading
        import time
        import urllib.request
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        out = io.StringIO()
        rc = {}

        def run():
            with contextlib.redirect_stdout(out):
                rc["rc"] = self.cli.drill(argparse.Namespace(history=False, warmups=1, port=port, idle_timeout=30, no_proxy=True),
                                          mode=mode)
        t = threading.Thread(target=run, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{port}"
        for _ in range(50):
            try:
                urllib.request.urlopen(base + "/", timeout=2).read()
                break
            except OSError:
                time.sleep(0.1)

        def post(path, body=None):
            req = urllib.request.Request(base + path, data=json.dumps(body or {}).encode(), headers={"Content-Type": "application/json"})
            return json.loads(urllib.request.urlopen(req, timeout=5).read())
        post("/calibrate", {"phase": "start"})
        post("/calibrate", {"phase": "end", "counts": 100})
        seen = []
        while True:
            nxt = post("/next")
            if nxt.get("done"):
                self.assertTrue(nxt.get("drill"))
                break
            seen.append(nxt)
            post("/go")
            sc = nxt["scenario"]
            body = {"id": nxt["id"], "err_deg": 3.0,
                    "on_target": score(len(seen), sc) if score else sessions_scores, "hit_on_me": 0.5 if sc.get("snaptap") else 0.6,
                    "changes_per_s": 3.0, "still_frac": 0.1, "rhythm_cv": 0.3, "overlap_s": 0.2,
                    "err_h_deg": 2.5, "err_v_deg": 1.5,
                    "key_one_frac": 0.5, "key_both_frac": 0.3, "key_none_frac": 0.2,
                    "press_a_ms": 140, "press_d_ms": 130,
                    "dist": 9.5 if sc["kind"] != "flick" else 10.0}
            if sc["kind"] == "flick":
                body.update(acquire_s=0.6, overshoot_deg=1.0)
            else:
                body.update(tgt_speed=4.2)
            post("/result", body)
        history = json.loads(urllib.request.urlopen(base + "/history", timeout=5).read())   # the page's progress view, after done
        t.join(10)
        return rc.get("rc"), seen, out.getvalue(), history

    def test_drill_runs_the_fixed_battery_and_keeps_history(self):
        rc, seen, text, history = self.run_drill(None, 0.4)
        self.assertEqual(rc, 0)
        self.assertEqual(len(history["history"]), 1)                                  # the finished session is in the view
        self.assertTrue(history["trends"])
        self.assertEqual(len(seen), 1 + len(self.cli.DRILL_BATTERY))                  # warm-up + battery
        scored = [s for s in seen if not s.get("warmup")]
        self.assertEqual([s["seed"] for s in scored], list(self.cli.DRILL_SEEDS))     # same paths every session
        # every duel uses his SnapKey chain: hold A and press D -> right, hold A alone -> left
        self.assertEqual([s["scenario"].get("snaptap") for s in scored if s["scenario"]["kind"] != "flick"], [True] * 6)
        hist = self.cli.drill_history()
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["model"], self.cli.DRILL_MODEL)
        self.assertEqual(history["model"], self.cli.DRILL_MODEL)
        self.assertAlmostEqual(hist[0]["summary"]["duel"]["on_target"], 0.4)
        self.assertAlmostEqual(hist[0]["summary"]["duel_snapkey"]["hit_on_me"], 0.5)
        self.assertNotIn("duel_raw", hist[0]["summary"])   # the raw A/D arm only runs with --arms both
        self.assertAlmostEqual(hist[0]["summary"]["flick"]["acquire_s"], 0.6)
        self.assertAlmostEqual(hist[0]["results"][0]["dist"], 9.5)             # the target distance of the round
        self.assertAlmostEqual(hist[0]["results"][0]["tgt_speed"], 4.2)       # and how fast it moved
        self.assertAlmostEqual(hist[0]["results"][0]["err_h_deg"], 2.5)       # sideways error, apart from the total
        self.assertAlmostEqual(hist[0]["results"][0]["err_v_deg"], 1.5)       # up/down error
        self.assertAlmostEqual(hist[0]["results"][0]["key_one_frac"], 0.5)    # time with exactly one strafe key down
        self.assertAlmostEqual(hist[0]["results"][0]["key_none_frac"], 0.2)  # time with no strafe key down
        self.assertAlmostEqual(hist[0]["results"][0]["press_a_ms"], 140)      # how long an A press lasted
        self.assertTrue(history["bands"])                                    # aim per distance band, for the page
        self.assertEqual(history["bands"][0][0], "9-12 m")
        self.assertIn("Enemy hits on you", text)          # the SnapKey arm is the only arm by default
        self.assertNotIn("60% without", text)              # the raw A/D arm only runs with --arms both
        self.assertEqual(self.cli.CONFIG.read_text().count("mode = always"), 0)       # live config restored
        rc2, _, text2, _ = self.run_drill(None, 0.55)
        self.assertEqual(rc2, 0)
        self.assertEqual(len(self.cli.drill_history()), 2)
        self.assertIn("now    55.0%   previous    40.0%   best    55.0%", text2)

    def test_the_drill_runs_his_snapkey_chain_and_the_raw_arm_only_on_request(self):
        """His hardware means two keys down is RIGHT (the last pressed wins), never stopped. The drill's default battery is six
        duels on that chain; the raw A/D arm, where two keys stop him, is a state he cannot be in and runs only with --arms both."""
        self.assertEqual(len(self.cli.DRILL_BATTERY), 8)
        self.assertTrue(all(o.get("snaptap", True) for _, o in self.cli.DRILL_BATTERY[:6]))
        self.assertEqual([o.get("snaptap") for _, o in self.cli.DRILL_BATTERY_BOTH[:4]],
                         [True, False, True, False])
        self.assertEqual(len(self.cli.DRILL_SEEDS), 8)

    def test_the_drill_fights_with_default_weapon(self):
        """Default drill duels use the Lewis Gun; --weapon shak switches weapons."""
        import argparse
        import json as _json
        import socket
        import threading
        import time
        import urllib.request
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        threading.Thread(target=lambda: self.cli.drill(argparse.Namespace(
            history=False, warmups=1, port=port, idle_timeout=20, no_proxy=True, weapon=None), mode="drill"), daemon=True).start()
        base = f"http://127.0.0.1:{port}"
        for _ in range(60):
            try:
                urllib.request.urlopen(base + "/", timeout=2).read()
                break
            except OSError:
                time.sleep(0.1)

        def post(path, body=None):
            req = urllib.request.Request(base + path, data=_json.dumps(body or {}).encode(),
                                         headers={"Content-Type": "application/json"})
            return _json.loads(urllib.request.urlopen(req, timeout=5).read())

        post("/calibrate", {"phase": "start"})
        post("/calibrate", {"phase": "end", "counts": 100})
        seen = []
        while True:
            nxt = post("/next")
            if nxt.get("done"):
                break
            post("/go")
            seen.append(nxt["scenario"].get("weapon"))
            body = {"id": nxt["id"], "err_deg": 3.0, "on_target": 0.4}
            if nxt["scenario"]["kind"] == "flick":
                body.update(acquire_s=0.6, overshoot_deg=1.0)
            post("/result", body)
        time.sleep(0.5)
        self.assertTrue(seen)
        self.assertEqual(set(seen) - {None}, {"Lewis Gun"})      # the duels use the Lewis; the flicks carry no weapon
        hist = _json.loads(self.cli.DRILL_HISTORY.read_text())
        self.assertEqual(hist[-1]["weapon"], "lewis")            # and the session records which gun it was

    def test_the_recoil_is_a_repeating_pattern_not_a_staircase(self):
        """A real weapon's recoil comes back down; the old staircase climbed 2.2 deg per shot for the whole magazine (44 deg per
        20-round mag), which made the drill about 5x harsher than the game."""
        shak = self.cli.WEAPONS["shak"]
        self.assertTrue(shak["pattern"])
        self.assertAlmostEqual(shak["pattern"][0], shak["kick_deg"])            # the first shot is the full kick
        whole, rest = divmod(shak["mag"], len(shak["pattern"]))
        net_per_mag = whole * sum(shak["pattern"]) + sum(shak["pattern"][:rest])
        staircase = shak["kick_deg"] * shak["mag"]
        self.assertLess(net_per_mag, staircase / 4)                            # a fraction of the staircase
        self.assertGreater(net_per_mag, 0)                                     # and it still climbs a little
        self.assertAlmostEqual(shak["pattern"][0], 2.2)                        # estimated first-shot kick
        lewis = self.cli.WEAPONS["lewis"]
        self.assertTrue(lewis["pattern"])
        self.assertNotIn("pattern", self.cli.WEAPONS["ks"])                    # a shotgun does not need one

    def test_the_training_ladder_and_its_adjustment(self):
        import json
        """The training ladder: level 0 is a close, slow target, level 10 is the drill's hardest case. The level follows the
        player accuracy: down when missing, up when too easy, steady inside the band."""
        # Test train_level_params formula: (2.5 + 12.5*t, 0.5 + 5.0*t) where t = level/10
        first = self.cli.train_level_params(0.0)
        self.assertEqual(first, (2.5, 0.5))                        # level 0
        last = self.cli.train_level_params(10.0)
        self.assertEqual(last, (15.0, 5.5))                        # level 10
        mid = self.cli.train_level_params(5.0)
        self.assertEqual(mid, (8.75, 3.0))                         # level 5
        self.assertLess(first[0], mid[0])
        self.assertLess(mid[0], last[0])
        self.assertLess(first[1], mid[1])
        self.assertLess(mid[1], last[1])
        
        # Test train_next_level proportional logic: level 5, on_target 0.1 (below 0.3)
        result = self.cli.train_next_level(5.0, 0.1)
        expected = 5.0 - 0.8 * (0.30 - 0.10) / 0.30
        self.assertAlmostEqual(result, expected, places=4)
        
        # Test train_next_level proportional logic: level 5, on_target 0.9 (above 0.6)
        result = self.cli.train_next_level(5.0, 0.9)
        expected = 5.0 + 0.5 * (0.90 - 0.60) / 0.40
        self.assertAlmostEqual(result, expected, places=4)
        
        # Test inside the band: no change
        result = self.cli.train_next_level(5.0, 0.45)
        self.assertEqual(result, 5.0)                              # inside the band: no change
        
        # Test clamp at minimum (level 0)
        result = self.cli.train_next_level(0.0, 0.05)              # below 0.3: would go negative
        self.assertEqual(result, 0.0)                              # the floor holds
        
        # Test clamp at maximum (level 10)
        result = self.cli.train_next_level(10.0, 0.95)             # above 0.6: would go above 10
        self.assertEqual(result, 10.0)                             # and the ceiling holds
        
        # Test angular half-width calculations
        import math
        angle0 = math.degrees(math.atan(0.45 / first[0]))          # at level 0: atan(0.45/2.5)
        angle10 = math.degrees(math.atan(0.45 / last[0]))          # at level 10: atan(0.45/15)
        self.assertAlmostEqual(angle0, 10.2, places=1)             # 10.2 degrees at level 0
        self.assertAlmostEqual(angle10, 1.7, places=1)             # 1.7 degrees at level 10
        
        scen = self.cli.train_scenario('duel', 5.0, {'snaptap': True})
        self.assertEqual(scen['dist_min'], scen['dist_max'])       # one distance per level
        self.assertAlmostEqual(scen['dist_min'], mid[0])
        self.assertEqual(scen['body'], {'half_w': 0.45, 'height': 1.8})  # the body stays a real body

    def test_the_training_mode_raises_the_level_when_hitting(self):
        import json
        rc, seen, text, history = self.run_drill(None, 0.0, mode='train', score=lambda i, sc: 0.61)
        self.assertEqual(rc, 0)
        self.assertTrue(history["trends"])
        self.assertEqual(history["trends"][0][1], 'level')                         # the level is the headline
        hist = json.loads(self.cli.TRAIN_HISTORY.read_text())
        self.assertEqual(len(hist), 1)
        session = hist[0]
        self.assertEqual(session["mode"], 'train')
        # With 61% on target (above 0.6 threshold), the level should rise
        self.assertGreater(session["level_end"], session["level_start"])           # 61% on target: the level rose
        levels = [r["level"] for r in session["results"] if r["scenario"] == 'duel']
        self.assertEqual(levels, sorted(levels))                                    # and it only ever went up
        dists = [s["scenario"]["dist_min"] for s in seen if not s.get("warmup") and s["scenario"].get("dist_min")]
        # The distances should increase as the level rises from 0.0 upwards
        self.assertLess(dists[0], dists[-1])                                        # the target got further away
        self.assertEqual(self.cli.DRILL_HISTORY.exists(), False)                   # the drill history is untouched

    def test_the_training_mode_lowers_the_level_when_missing(self):
        import json
        rc, seen, text, history = self.run_drill(None, 0.0, mode='train', score=lambda i, sc: 0.05)
        self.assertEqual(rc, 0)
        hist = json.loads(self.cli.TRAIN_HISTORY.read_text())
        session = hist[0]
        self.assertEqual(session["level_start"], 2.0)                               # the ladder starts at level 2
        self.assertLess(session["level_end"], session["level_start"])              # and a bad round walks it down
        dists = [s["scenario"]["dist_min"] for s in seen if not s.get("warmup") and s["scenario"].get("dist_min")]
        # Level 2 is 5.0 m: the target is close enough that his 6 degree error is a real fight but still hittable, and a
        # round he misses walks the level down a step at a time (one step per pair of duels).
        self.assertAlmostEqual(dists[0], 5.0, places=6)
        self.assertEqual(dists[0], dists[1], "a pair of duels is fought at the same level")
        self.assertLess(dists[2], dists[0], "the level did not walk down")

    def test_the_training_level_carries_over_across_a_target_model_change(self):
        """A model bump must not throw training progress away: the level comes from the last session that has one, whatever
        target model it used."""
        import json
        self.cli.TRAIN_HISTORY.parent.mkdir(parents=True, exist_ok=True)
        self.cli.TRAIN_HISTORY.write_text(json.dumps([
            {"date": "old", "model": 1, "mode": "train", "level_start": 1.0, "level_end": 4.5,
             "results": [], "summary": {}}]))
        rc, seen, text, history = self.run_drill(None, 0.0, mode='train', score=lambda i, sc: 0.5)
        self.assertEqual(rc, 0)
        hist = json.loads(self.cli.TRAIN_HISTORY.read_text())
        self.assertEqual(hist[-1]["level_start"], 4.5)                             # picked up where he left off
        dists = [s["scenario"]["dist_min"] for s in seen if not s.get("warmup") and s["scenario"].get("dist_min")]
        self.assertAlmostEqual(dists[0], self.cli.train_level_params(4.5)[0], places=6)

    def test_the_training_mode_prints_its_own_history_and_its_own_distance_bands(self):
        """The training mode keeps its own history file and its own level range, so its summary must not read the drill's
        history and its distance bands have to cover the distances its levels actually produce (2.5 m to 15 m)."""
        import json
        rc, seen, text, history = self.run_drill(None, 0.5, mode='train')
        self.assertEqual(rc, 0)
        # The test's rounds report 9.5 m: in the drill's bands that is "9-12 m", in the training bands "8-11 m".
        self.assertIn("8-11 m", text)
        self.assertNotIn("9-12 m", text)
        hist = json.loads(self.cli.TRAIN_HISTORY.read_text())
        self.assertEqual(hist[0]["model"], self.cli.TRAIN_MODEL)
        self.assertEqual(self.cli.TRAIN_DIST_BANDS[0][0], 2.5)
        self.assertEqual(self.cli.TRAIN_DIST_BANDS[-1][1], 16.0)

    def test_progress_skips_sessions_from_an_older_target_model(self):
        hist = [{"model": self.cli.DRILL_MODEL - 1, "summary": {"duel": {"on_target": 0.9}}},
                {"model": self.cli.DRILL_MODEL, "summary": {"duel": {"on_target": 0.4}}}]
        text = "\n".join(self.cli.drill_lines(hist))
        self.assertIn("40.0%", text)
        self.assertNotIn("90.0%", text)

    def test_priority_arm_trend(self):
        """The dodging trends now read the 'duel_snapkey' summary group instead of 'duel'."""
        # Build a history with two sessions:
        # Session 1: 'duel' summary has changes_per_s of 2.4 (the average of the two arms)
        # Session 2: 'duel_snapkey' summary has 4.8
        hist = [
            {
                "model": self.cli.DRILL_MODEL,
                "summary": {
                    "duel": {"changes_per_s": 2.4},  # Priority arm average
                    "duel_snapkey": {"changes_per_s": 4.8}  # Priority arm only
                }
            },
            {
                "model": self.cli.DRILL_MODEL,
                "summary": {
                    "duel": {"changes_per_s": 2.4},  # Priority arm average
                    "duel_snapkey": {"changes_per_s": 4.8}  # Priority arm only
                }
            }
        ]
        # The drill_lines helper should show the trend from the priority arm ('duel_snapkey'),
        # which has 4.8, not the averaged 'duel' which has 2.4
        text = "\n".join(self.cli.drill_lines(hist))
        # The trend line for "Direction changes per second" should contain 4.8, not 2.4
        self.assertIn("Direction changes per second", text)
        self.assertIn("4.8", text)
        self.assertNotIn("2.4", text)

    def test_corrupt_history_handling(self):
        """Reading a corrupt history file should degrade to an empty history, not crash."""
        # Write invalid JSON into the drill history file
        import json
        self.cli.DRILL_HISTORY.write_text("invalid json content")
        
        # Reading the history should not raise an exception and return an empty list
        hist = self.cli.drill_history()
        self.assertEqual(hist, [])
        
        # Printing the progress should not raise an exception
        lines = self.cli.drill_lines(hist)
        self.assertEqual(lines, [])  # No lines from empty history
        
        # The drill server's /history route should still answer with an empty history
        # Note: We can't easily test this without actually running the server,
        # but we've verified that drill_history() handles corruption gracefully


    # --- the drill page itself, in a real browser -------------------------------------------------
    # Python has no WebSocket client, so the DevTools connection is made by a small Node script (Node has a global WebSocket).
    NODE_DRIVER = """
let page = null;
for (let i = 0; i < 60 && !page; i++) {          // the browser can answer before the page exists
  const list = await (await fetch('http://127.0.0.1:' + process.argv[2] + '/json/list')).json();
  page = list.find(t => t.type === 'page' && t.url.includes(process.argv[3]));
  if (!page) await new Promise(r => setTimeout(r, 250));
}
if (!page) { console.log(JSON.stringify({ error: 'no page', exceptions: [] })); process.exit(0); }
const ws = new WebSocket(page.webSocketDebuggerUrl);
await new Promise((res, rej) => { ws.addEventListener('open', res); ws.addEventListener('error', rej); });
let next = 0; const pending = new Map(); const exceptions = [];
ws.addEventListener('message', e => {
  const m = JSON.parse(e.data);
  if (m.method === 'Runtime.exceptionThrown') exceptions.push(m.params.exceptionDetails.exception?.description || 'exception');
  if (m.id && pending.has(m.id)) { pending.get(m.id)(m); pending.delete(m.id); }
});
const send = (method, params = {}) => new Promise(res => { const id = ++next; pending.set(id, res); ws.send(JSON.stringify({ id, method, params })); });
await send('Runtime.enable');
const r = await send('Runtime.evaluate', { expression: process.argv[4], awaitPromise: true, returnByValue: true });
console.log(JSON.stringify({ value: r.result?.result?.value, exceptions }));
ws.close();
"""

    def start_drill_server(self):
        import argparse
        import contextlib
        import io
        import socket
        import threading
        import time
        import urllib.request
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        out = io.StringIO()
        state = {}

        def run():
            with contextlib.redirect_stdout(out):
                state["rc"] = self.cli.drill(argparse.Namespace(history=False, warmups=1, port=port,
                                                                 idle_timeout=20, no_proxy=True), mode="drill")
        threading.Thread(target=run, daemon=True).start()
        base = f"http://127.0.0.1:{port}"
        for _ in range(60):
            try:
                urllib.request.urlopen(base + "/", timeout=2).read()
                break
            except OSError:
                time.sleep(0.1)
        return base

    def page_value(self, got):
        """The page's result: the usual case is a JSON string, but an expression that returns an object gives an object."""
        import json
        v = got.get('value')
        data = {}
        if isinstance(v, str):
            try:
                data = json.loads(v)
            except ValueError:
                data = {}
        elif isinstance(v, dict):
            data = v
        if not data:
            self.fail(f"the page returned nothing (page exceptions: {got.get('exceptions')})")
        return data

    def drive_page(self, base, expression, timeout=120, attempts=2):
        """Run an expression in the drill page over the DevTools protocol; return its value and any page exception.

        The page tests start a real browser, so they have to survive a loaded machine: the browser gets a long time to come up
        and a failed attempt is retried once."""
        import json
        import shutil
        import socket
        import subprocess
        import tempfile
        chrome = shutil.which("chromium") or shutil.which("chromium-browser") or shutil.which("google-chrome")
        node = shutil.which("node")
        if not chrome or not node:
            self.skipTest("chromium or node not available for the page tests")
        last = ""
        for attempt in range(attempts):
            import time
            import urllib.request
            try:                                   # the drill server has to be up: without it the page never loads
                urllib.request.urlopen(base + "/", timeout=5).read()
            except OSError as exc:
                self.fail(f"the drill server on {base} did not answer: {exc}")
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                port = s.getsockname()[1]
            cache_dir = Path.home() / ".cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            profile = tempfile.mkdtemp(prefix="page-test-", dir=str(cache_dir))
            script = Path(profile) / "driver.mjs"
            script.write_text(self.NODE_DRIVER)
            log = Path(profile) / "chrome.log"
            shm = Path("/dev/shm")
            try:
                shm_free = shm.stat().st_blocks * 512 >= 512 * 1024 * 1024
            except OSError:
                shm_free = False
            args = [chrome, "--headless=new", "--no-sandbox", f"--remote-debugging-port={port}",
                    f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
                    "--disable-extensions", "--disable-background-networking", base + "/"]
            if not shm_free:
                args.insert(3, "--disable-dev-shm-usage")
            env = dict(os.environ, TMPDIR=profile, TMP=profile, TEMP=profile)
            with open(log, "wb") as errfile:
                proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=errfile, env=env)
            try:
                up = False
                for _ in range(240):                      # up to a minute for the browser to come up
                    if proc.poll() is not None:           # it died: say so instead of waiting out the clock
                        last = f"the browser exited with {proc.returncode}: {log.read_text()[-400:]}"
                        break
                    try:
                        urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1).read()
                        up = True
                        break
                    except OSError:
                        time.sleep(0.25)
                if not up:
                    if last:
                        continue
                    last = f"the browser never opened its debugging port: {log.read_text()[-400:]}"
                    continue
                out = subprocess.run([node, str(script), str(port), base.split("//")[1].split(":")[0], expression],
                                     capture_output=True, text=True, timeout=timeout)
                if out.stdout.strip():
                    # The driver prints the result as JSON; take the last line that parses, so a stray line cannot break it.
                    for line in reversed(out.stdout.strip().split("\n")):
                        try:
                            return json.loads(line)
                        except ValueError:
                            continue
                    last = out.stdout.strip()[-400:]
                last = out.stderr[-400:]
            except subprocess.TimeoutExpired:
                last = f"the page driver timed out after {timeout} s"
            finally:
                proc.kill()
                try:
                    proc.wait(timeout=10)
                except Exception:
                    pass
                shutil.rmtree(profile, ignore_errors=True)
        self.fail(f"the page driver said nothing: {last}")

    def test_the_page_keeps_a_held_key_across_a_round_boundary(self):
        """The bug of 2026-10-19: a key held across the end of a round sends no new keydown, so the page started the next round
        with the key "up" and the player stopped while actually holding it."""
        import json
        base = self.start_drill_server()
        got = self.drive_page(base, """(async () => {
          const wait = ms => new Promise(r => setTimeout(r, ms));
          await post('/calibrate', { phase: 'start' });
          await post('/calibrate', { phase: 'end', counts: 100 });
          await nextTrial();
          state = 'running';
          document.dispatchEvent(new KeyboardEvent('keydown', { code: 'KeyA', bubbles: true }));
          await wait(250);
          const held = { intent: me.intent(), stopped: me.intent() === 0, a: me.keys.a };
          resetDuel();                       // the next round: a new mover, A still physically held
          state = 'running';
          await wait(250);
          const after = { intent: me.intent(), stopped: me.intent() === 0, a: me.keys.a };
          return JSON.stringify({ held, after });
        })()""")
        self.assertEqual(got['exceptions'], [])
        data = self.page_value(got)
        self.assertEqual(data['held']['intent'], -1)
        self.assertFalse(data['held']['stopped'])
        self.assertEqual(data['after']['intent'], -1, 'the key held across the round boundary was lost')
        self.assertFalse(data['after']['stopped'])

    def test_the_page_applies_the_recoil_pattern(self):
        """The page must use the pattern: firing ten shots must climb the view by the pattern's net, not by ten kicks."""
        import json
        base = self.start_drill_server()
        got = self.drive_page(base, """(async () => {
          const wait = ms => new Promise(r => setTimeout(r, ms));
          await post('/calibrate', { phase: 'start' });
          await post('/calibrate', { phase: 'end', counts: 100 });
          await nextTrial();
          state = 'running';
          const pattern = SCEN.recoil.pattern;
          const start = pitch;
          stats.firing = true;
          stats.ammo = SCEN.recoil.mag;
          for (let i = 0; i < 10; i++) { stats.shotT = 60 / SCEN.recoil.rpm; fireUpdate(0.001); }
          return JSON.stringify({ climbed: pitch - start, patternNet: pattern.reduce((a, b) => a + b, 0),
                                  staircase: 10 * SCEN.recoil.kick_deg, shots: stats.shots });
        })()""")
        self.assertEqual(got['exceptions'], [])
        data = self.page_value(got)
        self.assertEqual(data['shots'], 10)
        self.assertAlmostEqual(data['climbed'], data['patternNet'], places=3)
        self.assertLess(data['climbed'], data['staircase'] / 4)

    def test_the_page_starts_the_recoil_pattern_over_with_every_magazine(self):
        """A real magazine starts the pattern again, so the net climb per magazine is the documented one and not a slice of it."""
        import json
        base = self.start_drill_server()
        got = self.drive_page(base, """(async () => {
          const wait = ms => new Promise(r => setTimeout(r, ms));
          await post('/calibrate', { phase: 'start' });
          await post('/calibrate', { phase: 'end', counts: 100 });
          await nextTrial();
          state = 'running';
          const w = SCEN.recoil, pattern = w.pattern, net = pattern.reduce((a, b) => a + b, 0);
          // Fire one whole magazine (47 rounds for the Lewis) and watch the pattern index.
          stats.firing = true; stats.ammo = w.mag;
          const start = pitch; let reloaded = false;
          for (let i = 0; i < w.mag; i++) { stats.shotT = 60 / w.rpm; fireUpdate(0.001); if (stats.reload > 0) reloaded = true; }
          const afterMag = stats.shotN;
          // The next magazine must start the pattern over: the first shot climbs by pattern[0] again.
          stats.reload = 0; stats.ammo = w.mag; stats.shotT = 60 / w.rpm;
          const p0 = pitch; fireUpdate(0.001);
          return JSON.stringify({ net, climbed: pitch - start, afterMag, reloaded, firstOfNext: pitch - p0, pattern0: pattern[0] });
        })()""")
        self.assertEqual(got['exceptions'], [])
        data = self.page_value(got)
        self.assertTrue(data['reloaded'], 'the magazine never ran out')
        self.assertEqual(data['afterMag'], 0, 'the pattern did not restart with the new magazine')
        self.assertAlmostEqual(data['firstOfNext'], data['pattern0'], places=6)

    def test_the_page_draws_the_dodge_cues_with_the_model_bands(self):
        """The pace, flick and rhythm meters have to be on the canvas, and the bands they aim for are the model's."""
        import json
        base = self.start_drill_server()
        got = self.drive_page(base, """(async () => {
          const wait = ms => new Promise(r => setTimeout(r, ms));
          const inked = (x, y, w, h) => { const d = g.getImageData(x, y, w, h).data; let n = 0;
            for (let i = 0; i < d.length; i += 4) if (d[i] > 40 || d[i+1] > 40 || d[i+2] > 40) n++; return n; };
          await post('/calibrate', { phase: 'start' });
          await post('/calibrate', { phase: 'end', counts: 100 });
          await nextTrial();
          state = 'running';
          // Hold-A, tap-D three times a second.
          document.dispatchEvent(new KeyboardEvent('keydown', { code: 'KeyA', bubbles: true }));
          for (let i = 0; i < 6; i++) {
            document.dispatchEvent(new KeyboardEvent('keydown', { code: 'KeyD', bubbles: true }));
            await wait(110);
            document.dispatchEvent(new KeyboardEvent('keyup', { code: 'KeyD', bubbles: true }));
            await wait(220);
          }
          const m = me.metrics();
          const d = devicePixelRatio;
          return JSON.stringify({ rate: m.tap_rate, press: m.tap_press_ms, cv: m.rhythm_cv,
                                  cues: SCEN.cues, ink: inked(20 * d, 100 * d, 320 * d, 60 * d) });
        })()""")
        self.assertEqual(got['exceptions'], [])
        data = self.page_value(got)
        self.assertGreater(data['rate'], 2.0)
        self.assertGreater(data['press'], 60)
        self.assertEqual(data['cues']['tap_rate'], [1.8, 2.4])
        self.assertEqual(data['cues']['press_ms'], [150, 250])
        self.assertGreater(data['ink'], 0, 'the dodge cues drew nothing')

    def test_a_round_runs_without_a_page_exception_and_draws_the_hud(self):
        """A drawing bug must never freeze the drill: the animation loop has to survive a full round and the live readouts have
        to be on the canvas."""
        import json
        base = self.start_drill_server()
        got = self.drive_page(base, """(async () => {
          const wait = ms => new Promise(r => setTimeout(r, ms));
          const inked = (x, y, w, h) => { const d = g.getImageData(x, y, w, h).data; let n = 0;
            for (let i = 0; i < d.length; i += 4) if (d[i] > 40 || d[i+1] > 40 || d[i+2] > 40) n++; return n; };
          await post('/calibrate', { phase: 'start' });
          await post('/calibrate', { phase: 'end', counts: 100 });
          await nextTrial();
          state = 'running';
          const t0 = performance.now(); let frames = 0;
          const count = () => { frames++; if (performance.now() - t0 < 8000) requestAnimationFrame(count); };
          requestAnimationFrame(count);
          await wait(8500);
          const box = { w: 470 * devicePixelRatio, h: 92 * devicePixelRatio };
          const x0 = Math.floor(cv.width / 2 - box.w / 2), y0 = cv.height - box.h - 18 * devicePixelRatio;
          return JSON.stringify({
            frames, trace: traceH.length,
            hud: inked(10, 55, 700 * devicePixelRatio, 40 * devicePixelRatio),
            traceTop: inked(x0 + 4, y0 + 4, box.w - 8, box.h / 2 - 10),
            traceBottom: inked(x0 + 4, y0 + box.h / 2 + 2, box.w - 8, box.h / 2 - 10),
          });
        })()""")
        self.assertEqual(got['exceptions'], [])
        data = self.page_value(got)
        self.assertGreater(data['frames'], 200, 'the animation loop stopped')
        self.assertGreater(data['hud'], 0, 'the live HUD drew nothing')
        self.assertGreater(data['traceTop'], 0, 'the sideways trace drew nothing')
        self.assertGreater(data['traceBottom'], 0, 'the up/down trace drew nothing')


class LiveConfigCase(unittest.TestCase):
    """A private config validated by a freshly built proxy (no tests of its own)."""

    @classmethod
    def setUpClass(cls):
        import shutil
        import subprocess
        import tempfile
        if shutil.which("gcc") is None:
            raise unittest.SkipTest("gcc not available")
        cls.tmp = tempfile.mkdtemp(prefix="fav-freeze-")
        cls.exe = Path(cls.tmp) / "accel-proxy"
        subprocess.run(["gcc", "-O2", "-o", str(cls.exe), str(TOOL.parent / "accel-proxy.c"), "-lm"], check=True)

    @classmethod
    def tearDownClass(cls):
        import shutil
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        import tempfile
        self.cli = load_module()
        work = Path(tempfile.mkdtemp(dir=self.tmp))
        self.cli.CONFIG = work / "config"
        self.cli.STATE = work / "state"
        self.cli.PIDFILE = self.cli.STATE / "proxy.pid"
        self.cli.BIN = self.exe
        self.cli.CONFIG.write_text("device = Test Mouse\ndpi.Test Mouse = 3200\ncurve = table\npoint = 3 0.6\npoint = 70 3\n")


class TestConfigTests(LiveConfigCase):
    """A test's or drill's restore must never put a stale copy back over a change made while it ran (2026-10-20 incident)."""

    def test_a_change_made_while_a_test_sat_idle_survives_its_restore(self):
        cfg = self.cli.TestConfig()
        self.cli.CONFIG.write_text(self.cli.CONFIG.read_text() + "point = 40 2\n")     # the fix applied meanwhile
        fixed = self.cli.CONFIG.read_text()
        self.assertIsNotNone(cfg.write(cfg.live))                                      # the timeout's restore
        self.assertEqual(self.cli.CONFIG.read_text(), fixed)
        self.assertIsNotNone(cfg.write(self.cli.edited_lines(cfg.live, {"mode": "always"})))   # and every later write
        self.assertEqual(self.cli.CONFIG.read_text(), fixed)

    def test_the_normal_round_trip_still_switches_and_restores(self):
        cfg = self.cli.TestConfig()
        before = self.cli.CONFIG.read_text()
        self.assertIsNone(cfg.write(self.cli.edited_lines(cfg.live, {"mode": "always"})))
        self.assertIn("mode = always", self.cli.CONFIG.read_text())
        self.assertIsNone(cfg.write(cfg.live))
        self.assertEqual(self.cli.CONFIG.read_text(), before)
        self.assertFalse(cfg.foreign)


class FreezeTests(LiveConfigCase):
    """A freeze file next to the config refuses every curve change; DPI corrections and the tests' own switching still work."""

    def freeze(self, **kwargs):
        import argparse
        args = dict(until=None, reason=None, off=False)
        args.update(kwargs)
        return self.cli.freeze(argparse.Namespace(**args))

    def set(self, key, value):
        import argparse
        return self.cli.set_cmd(argparse.Namespace(key=key, value=value))

    @staticmethod
    def day(offset):
        import datetime
        return datetime.date.today() + datetime.timedelta(days=offset)

    def test_a_freeze_refuses_every_curve_change_and_leaves_the_config_alone(self):
        import argparse
        self.assertEqual(self.freeze(until=self.day(21).isoformat(), reason="three weeks on one curve"), 0)
        before = self.cli.CONFIG.read_text()
        self.assertEqual(self.set("base", "1.5"), 3)
        self.assertEqual(self.cli.preset(argparse.Namespace(name="ramp")), 3)
        self.assertEqual(self.cli.CONFIG.read_text(), before)
        self.assertIn("three weeks on one curve", self.cli.freeze_path().read_text())

    def test_a_dpi_correction_and_the_drills_own_switching_pass_a_freeze(self):
        self.freeze(until=self.day(21).isoformat())
        self.assertEqual(self.set("dpi.Test Mouse", "1600"), 0)
        self.assertIn("dpi.Test Mouse = 1600", self.cli.CONFIG.read_text())
        cfg = self.cli.TestConfig()                                                   # the tracktest / drill path
        self.assertIsNone(cfg.write(self.cli.edited_lines(cfg.live, {"mode": "always"})))
        self.assertIn("mode = always", self.cli.CONFIG.read_text())
        self.assertIsNone(cfg.write(cfg.live))
        self.assertNotIn("mode = always", self.cli.CONFIG.read_text())

    def test_the_freeze_ends_on_its_day_and_off_lifts_it(self):
        self.freeze(until=self.day(1).isoformat())
        self.assertIsNotNone(self.cli.freeze_state())
        self.assertIsNone(self.cli.freeze_state(today=self.day(1)))
        self.assertIn("ended", self.cli.freeze_line(today=self.day(1)))
        self.assertEqual(self.freeze(off=True), 0)
        self.assertFalse(self.cli.freeze_path().exists())
        self.assertEqual(self.set("base", "1.5"), 0)

    def test_a_bad_date_is_refused_and_an_unreadable_file_stays_frozen(self):
        self.assertEqual(self.freeze(until="13-11-2026"), 2)
        self.assertEqual(self.freeze(until=self.day(0).isoformat()), 2)
        self.assertFalse(self.cli.freeze_path().exists())
        self.cli.freeze_path().write_text("until = soon\n")
        self.assertIsNotNone(self.cli.freeze_state())
        self.assertEqual(self.set("base", "1.5"), 3)

    def test_the_freeze_belongs_to_the_config_it_sits_next_to(self):
        self.assertEqual(self.cli.freeze_path(), self.cli.CONFIG.parent / "freeze")
        self.assertIn("none", self.cli.freeze_line())


class RootResolutionTests(unittest.TestCase):
    def test_root_resolves_env_override_repo_clone_and_installed_share_dir(self):
        import tempfile
        cli = load_module()
        with tempfile.TemporaryDirectory(prefix="wra-root-") as tmp:
            root = Path(tmp)
            env_dir = root / "custom"
            env_dir.mkdir()
            self.assertEqual(
                cli._resolve_root(script_file=root / "bin/finals-accel", env={"WAYLAND_RAW_ACCEL_ROOT": str(env_dir)}, home=root),
                env_dir.resolve(),
            )
            repo_dir = root / "repo"
            repo_dir.mkdir()
            (repo_dir / "accel-proxy.c").write_text("/* stub */\n")
            self.assertEqual(
                cli._resolve_root(script_file=repo_dir / "finals-accel", env={}, home=root),
                repo_dir.resolve(),
            )
            prefix = root / "prefix"
            (prefix / "bin").mkdir(parents=True)
            (prefix / "share" / "wayland-raw-accel").mkdir(parents=True)
            (prefix / "share" / "wayland-raw-accel" / "accel-proxy.c").write_text("/* stub */\n")
            self.assertEqual(
                cli._resolve_root(script_file=prefix / "bin" / "finals-accel", env={}, home=root),
                (prefix / "share" / "wayland-raw-accel").resolve(),
            )
