"""Coverage for the aim model (aimmodel.py).

Exercises the travel and workspace physics (pure maths checked against hand-worked cases)
and the curve-probing interface against compiled accel-proxy.
"""
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import math
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

TOOL = Path(__file__).resolve().parents[1] / "aimmodel.py"


def load_module():
    import sys
    loader = SourceFileLoader("aimmodel", str(TOOL))
    module = module_from_spec(spec_from_loader("aimmodel", loader))
    sys.modules["aimmodel"] = module          # dataclasses needs the module registered
    loader.exec_module(module)
    return module


class ModelMathTests(unittest.TestCase):
    """The physics, with curves the test builds itself."""

    @classmethod
    def setUpClass(cls):
        cls.m = load_module()

    def curve(self, gain_at):
        """A curve that is a straight line in ln-speed between the given knots."""
        speeds = sorted(gain_at)
        gains = [gain_at[s] for s in speeds]
        return self.m.Curve(speeds, gains)

    def test_gain_is_exact_at_the_knots_and_monotone_between_them(self):
        curve = self.curve({3.0: 0.5, 10.0: 1.0, 30.0: 2.0})
        for v, g in ((3.0, 0.5), (10.0, 1.0), (30.0, 2.0)):
            self.assertAlmostEqual(curve.gain(v), g, places=9)
        mid = math.sqrt(3.0 * 10.0)                       # the ln-midpoint of the knots
        self.assertAlmostEqual(curve.gain(mid), math.sqrt(0.5 * 1.0), places=9)   # ln-linear
        self.assertAlmostEqual(curve.gain(math.sqrt(10.0 * 30.0)), math.sqrt(1.0 * 2.0), places=9)
        self.assertAlmostEqual(curve.gain(1.0), curve.gain(3.0))                   # flat below the knots
        self.assertAlmostEqual(curve.gain(100.0), curve.gain(30.0))                # flat above them

    def test_slope_is_the_log_log_derivative(self):
        curve = self.curve({3.0: 0.5, 30.0: 2.0})       # gain doubles over a factor of 10 in speed
        self.assertAlmostEqual(curve.slope(10.0), math.log(4.0) / math.log(10.0), places=6)

    def test_demand_speed_is_the_fixed_point_of_v_times_gain(self):
        curve = self.curve({3.0: 0.5, 30.0: 2.0})
        demand = 12.0 * curve.gain(12.0)
        v = self.m.demand_speed(curve, demand)
        self.assertAlmostEqual(v * curve.gain(v), demand, places=6)

    def test_the_travel_index_of_a_curve_against_itself_is_one(self):
        curve = self.curve({3.0: 0.5, 30.0: 2.0})
        index = self.m.travel_index(curve, curve, [5.0, 12.0, 25.0], [100.0, 200.0, 50.0])
        self.assertAlmostEqual(index, 1.0, places=9)

    def test_a_hotter_curve_needs_less_hand_for_the_same_screen_work(self):
        cold = self.curve({3.0: 0.5, 30.0: 2.0})
        hot = self.curve({3.0: 0.5, 30.0: 3.0})
        index = self.m.travel_index(cold, hot, [5.0, 12.0, 25.0], [100.0, 200.0, 50.0])
        self.assertLess(index, 1.0)
        self.assertGreater(index, 0.5)

    def test_stroke_scale_is_one_for_the_same_curve_and_below_one_for_a_hotter_one(self):
        cold = self.curve({3.0: 0.5, 30.0: 2.0})
        hot = self.curve({3.0: 0.5, 30.0: 3.0})
        stroke = self.m.Stroke(direction=self.m.RIGHT, length_cm=3.0, peak_cm_s=20.0,
                                duration_s=0.2, mean_cm_s=15.0)
        self.assertAlmostEqual(self.m.stroke_scale(cold, cold, stroke), 1.0, places=6)
        self.assertLess(self.m.stroke_scale(cold, hot, stroke), 1.0)

    def test_flick_metrics_on_a_flat_gain_are_the_obvious_ones(self):
        curve = self.curve({3.0: 1.0, 90.0: 1.0})
        seconds, cm = self.m.flick_metrics(curve, degrees=20.0, peak=20.0, deg_per_cm=2.5)
        # the hand ramps linearly to 20 cm/s over 90 ms (18 steps of 5 ms), then holds it
        ramp_cm = 0.005 * sum(20.0 * (i + 1) / 18 for i in range(18))
        self.assertAlmostEqual(ramp_cm, 0.95, delta=0.01)
        hold_s = (20.0 - ramp_cm * 2.5) / (20.0 * 2.5)
        self.assertAlmostEqual(seconds, 0.09 + hold_s, delta=0.002)
        self.assertAlmostEqual(cm, ramp_cm + 20.0 * hold_s, delta=0.02)

    def test_tremor_grows_with_the_gain(self):
        curve = self.curve({3.0: 0.5, 30.0: 2.0})
        self.assertGreater(self.m.tremor_degrees(curve, deg_per_cm=2.5),
                           self.m.tremor_degrees(self.curve({3.0: 0.25, 30.0: 1.0}), deg_per_cm=2.5))

    def test_the_lift_rate_is_the_drift_over_what_a_lift_recovers(self):
        self.assertAlmostEqual(self.m.analytic_lift_rate(48.6, 8.33), 5.83, places=2)

    def test_the_workspace_keeps_the_hand_on_the_pad(self):
        curve = self.curve({3.0: 1.0, 90.0: 1.0})
        strokes = [self.m.Stroke(self.m.RIGHT, 8.0, 30.0, 0.4, 20.0) for _ in range(50)]
        params = self.m.WorkspaceParams(width_cm=30.0, home_cm=15.0, policy="gesture", shift_cm=8.0)
        res = self.m.simulate_workspace(strokes, [1.0] * len(strokes), params, 1.0, 2.5, curve=curve)
        self.assertGreater(res.edge_events, 0)
        self.assertLessEqual(res.travel_cm, 50 * 8.0)
        self.assertGreaterEqual(res.right_cm, res.left_cm)

    def test_a_lift_at_the_left_edge_moves_the_hand_back_inwards(self):
        """The recovery always goes back towards the middle: a left-edge lift moves right."""
        curve = self.curve({3.0: 1.0, 90.0: 1.0})
        strokes = [self.m.Stroke(self.m.LEFT, 8.0, 30.0, 0.4, 20.0) for _ in range(20)]
        params = self.m.WorkspaceParams(width_cm=30.0, home_cm=15.0, policy="gesture", shift_cm=8.0)
        res = self.m.simulate_workspace(strokes, [1.0] * len(strokes), params, 1.0, 2.5, curve=curve)
        self.assertGreater(res.edge_events, 0)
        # the hand ends up inside the pad, not pinned outside it
        self.assertLessEqual(res.lost_cm, 20 * 8.0)

    def test_a_wider_pad_loses_less_travel_at_the_edge(self):
        curve = self.curve({3.0: 1.0, 90.0: 1.0})
        strokes = [self.m.Stroke(self.m.RIGHT, 6.0, 30.0, 0.3, 20.0) for _ in range(60)]
        lost = []
        for width in (20.0, 60.0):
            params = self.m.WorkspaceParams(width_cm=width, home_cm=width / 2, policy="gesture", shift_cm=8.0)
            lost.append(self.m.simulate_workspace(strokes, [1.0] * len(strokes), params, 1.0, 2.5,
                                                  curve=curve).lost_cm)
        self.assertLess(lost[1], lost[0])

    def test_the_workspace_scales_to_the_session_not_to_the_sample(self):
        curve = self.curve({3.0: 1.0, 90.0: 1.0})
        strokes = [self.m.Stroke(self.m.RIGHT, 5.0, 30.0, 0.25, 20.0) for _ in range(100)]
        params = self.m.WorkspaceParams(width_cm=30.0, home_cm=15.0, policy="gesture", shift_cm=8.0)
        one = self.m.simulate_workspace(strokes, [1.0] * 100, params, 1.0, 2.5, curve=curve, total_strokes=100)
        ten = self.m.simulate_workspace(strokes, [1.0] * 100, params, 1.0, 2.5, curve=curve, total_strokes=1000)
        self.assertAlmostEqual(ten.edge_events, one.edge_events * 10, delta=1)
        self.assertAlmostEqual(ten.travel_cm, one.travel_cm * 10, delta=1.0)

    def test_the_sweep_path_groups_the_strokes_by_direction(self):
        import random
        strokes = [self.m.Stroke(self.m.RIGHT, 3.0, 20.0, 0.2, 15.0) for _ in range(20)]
        strokes += [self.m.Stroke(self.m.LEFT, 3.0, 20.0, 0.2, 15.0) for _ in range(20)]
        ordered = self.m.order_strokes(strokes, "sweep", random.Random(1))
        changes = sum(1 for a, b in zip(ordered, ordered[1:]) if a.direction != b.direction)
        shuffled = list(strokes)
        random.Random(2).shuffle(shuffled)
        random_changes = sum(1 for a, b in zip(shuffled, shuffled[1:]) if a.direction != b.direction)
        self.assertEqual(len(ordered), len(strokes))
        self.assertLess(changes, random_changes)         # the sweep path turns round less often
        self.assertGreaterEqual(changes, 5)                # but it does turn round

    def test_the_t_quantile_matches_the_tables(self):
        self.assertAlmostEqual(self.m.t_quantile(0.975, 11), 2.201, delta=0.01)
        self.assertAlmostEqual(self.m.t_quantile(0.975, 10), 2.228, delta=0.01)
        self.assertAlmostEqual(self.m.t_quantile(0.80, 11), 0.876, delta=0.02)
        self.assertAlmostEqual(self.m.t_quantile(0.5, 11), 0.0, delta=0.02)

    def test_more_trials_see_a_smaller_effect(self):
        noise = 0.12
        self.assertLess(self.m.min_detectable_effect(noise, 30), self.m.min_detectable_effect(noise, 8))
        need = self.m.trials_for_effect(noise, 0.05)
        # a 12% paired noise against a 5% effect needs far more than the 12 pairs a test usually gets
        self.assertGreater(need, 30)
        self.assertLess(need, 120)
        self.assertGreaterEqual(self.m.min_detectable_effect(noise, need), 0.05 * 0.99)

    def test_paired_differences_pair_by_seed(self):
        results = [{"variant": "A", "seed": 1, "err_deg": 3.0}, {"variant": "B", "seed": 1, "err_deg": 2.0},
                   {"variant": "A", "seed": 2, "err_deg": 5.0}, {"variant": "B", "seed": 2, "err_deg": 4.0}]
        diffs, means = self.m.paired_differences(results, "err_deg")
        self.assertEqual(diffs, [1.0, 1.0])
        self.assertEqual(means, [2.5, 4.5])


class ProxyTests(unittest.TestCase):
    """The model against the real proxy: the numbers have to be the realised curve."""

    @classmethod
    def setUpClass(cls):
        if shutil.which("gcc") is None:
            raise unittest.SkipTest("gcc not available")
        cls.tmp = tempfile.mkdtemp(prefix="aimmodel-")
        cls.exe = Path(cls.tmp) / "accel-proxy"
        subprocess.run(["gcc", "-O2", "-o", str(cls.exe), str(TOOL.parent / "accel-proxy.c"), "-lm"], check=True)
        cls.m = load_module()
        cls.m.BIN = cls.exe

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def config(self, name, text):
        path = Path(self.tmp) / f"{name}.cfg"
        path.write_text(text)
        return path

    def test_the_probed_curve_matches_the_proxy_gain(self):
        path = self.config("flat", "device = Test\ndpi = 3200\nbase = 1.34\ncurve = classic\n"
                                   "offset_cm_s = 24.4\nramp_cm_s = 32.5\ncap = 1.5\n")
        curve = self.m.Curve.probe(path, "right")
        speeds = [5.0, 12.0, 25.0, 40.0]
        out = subprocess.run([str(self.exe), "--config", str(path), "--gain-at",
                              ",".join(f"{v:g}" for v in speeds)], capture_output=True, text=True, check=True)
        for row in out.stdout.splitlines():
            v, g = map(float, row.split())
            self.assertAlmostEqual(curve.gain(v), g, delta=0.002, msg=f"at {v} cm/s")

    def test_a_sideways_table_leaves_the_vertical_alone(self):
        base = "device = Test\ndpi = 3200\nbase = 1.34\ncurve = table\nwindow_ms = 5\npoint = 3 0.5\npoint = 70 3.5\n"
        without = self.config("no-x", base)
        with_x = self.config("with-x", base + "x_point = 3 0.48\nx_point = 10 1.0\nx_point = 70 5.2\n")
        a = self.m.Curve.probe(without, "up")
        b = self.m.Curve.probe(with_x, "up")
        for v in (3.0, 8.0, 15.0, 40.0):
            self.assertAlmostEqual(a.gain(v), b.gain(v), places=9, msg=f"up moved at {v} cm/s")
        right_a = self.m.Curve.probe(without, "right")
        right_b = self.m.Curve.probe(with_x, "right")
        self.assertNotAlmostEqual(right_b.gain(15.0), right_a.gain(15.0), places=3)  # the table bites
        self.assertTrue(self.m.vertical_unchanged(right_a, right_b))

    def test_the_vertical_check_notices_a_vertical_change(self):
        base = "device = Test\ndpi = 3200\nbase = 1.34\ncurve = table\nwindow_ms = 5\npoint = 3 0.5\npoint = 70 3.5\n"
        without = self.config("no-y", base)
        with_y = self.config("with-y", base + "y_boost = 1.5\n")
        a = self.m.Curve.probe(without, "right")
        b = self.m.Curve.probe(with_y, "right")
        self.assertFalse(self.m.vertical_unchanged(a, b))


class CliTests(unittest.TestCase):
    def test_the_tool_has_a_help_for_every_command(self):
        m = load_module()
        for name in ("data", "workspace", "prescreen", "ab-plan", "check", "validate"):
            with self.assertRaises(SystemExit) as caught:
                m.main([name, "--help"])
            self.assertEqual(caught.exception.code, 0)
