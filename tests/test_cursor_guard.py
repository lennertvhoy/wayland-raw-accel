"""Regression coverage for cursor-guard.py.

The decision core is exercised on synthetic timelines (fake clock, fake cursor, fake mouse activity), the Hyprland
IPC against a fake socket server, and the dispatch strings against a recording stub. Nothing here touches the real
compositor, cursor or windows.
"""
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import json
import os
from pathlib import Path
import socket
import struct
import tempfile
import threading
import unittest

TOOL = Path(__file__).resolve().parents[1] / "cursor-guard.py"


def load_module():
    loader = SourceFileLoader("cursor_guard", str(TOOL))
    module = module_from_spec(spec_from_loader("cursor_guard", loader))
    loader.exec_module(module)
    return module


def layout(m):
    """Sample dual-monitor layout: DP-1 (left, 1280x800) touches HDMI-A-1 (right, 1600x900, where the game runs)."""
    return [m.Monitor(1, "HEADLESS-1", -10000, 0, 1920, 1080, 4 / 3),
            m.Monitor(2, "DP-1", 0, 0, 1920, 1200, 1.5),
            m.Monitor(0, "HDMI-A-1", 1280, 0, 2560, 1440, 1.6)]


GAME = {"class": "steam_app_2073850", "address": "0xabc", "fullscreen": 2, "monitor": 0}
TERMINAL = {"class": "foot", "address": "0xdef", "fullscreen": 0, "monitor": 2}


class Timeline:
    """Drives a Guard with a fake 100 Hz clock and returns the first Bounce (or None)."""

    def __init__(self, m, window=GAME):
        self.m, self.monitors = m, layout(m)
        self.guard = m.Guard()
        self.now, self.counts, self.pos = 100.0, 0, (1900, 450)
        self.window = window
        self.last_window = -1.0
        self.bounces = []

    def tick(self, pos=None, moved=0, window=None, **flags):
        self.now += 0.01
        self.pos = pos or self.pos
        self.counts += moved
        if window is not None:
            self.window = window
        if self.now - self.last_window >= 0.25:
            self.guard.observe_window(self.now, self.window, self.monitors)
            self.last_window = self.now
        action = self.guard.step(self.now, self.pos, self.counts, self.monitors, **flags)
        if action:
            self.bounces.append(action)
        return action

    def play_locked(self, seconds, **flags):
        """Gameplay: the mouse moves a lot, the cursor does not."""
        for _ in range(int(seconds * 100)):
            self.tick(moved=40, **flags)

    def menu_wander(self, seconds, **flags):
        """Menus: the cursor follows the mouse."""
        x = self.pos[0]
        for _ in range(int(seconds * 100)):
            x = max(1300, x - 3) if x > 1300 else min(2800, x + 3)
            self.tick(pos=(x, 450), moved=3, **flags)


class DecisionTests(unittest.TestCase):
    def setUp(self):
        self.m = load_module()
        self.t = Timeline(self.m)

    def test_escape_during_gameplay_is_bounced_back_inside_and_refocuses_the_game(self):
        self.t.pos = (1295, 450)
        self.t.play_locked(1.0)
        action = self.t.tick(pos=(1200, 450))  # flicked across the left edge onto DP-1
        self.assertIsNotNone(action)
        self.assertEqual(action.address, "0xabc")
        self.assertEqual(action.source, "DP-1")
        self.assertEqual(action.to, (1310, 450))   # last position inside, pushed 30 px in from the edge
        x, y = action.to
        self.assertTrue(self.t.monitors[2].contains((x, y)))

    def test_escape_far_from_the_last_position_still_lands_inside(self):
        self.t.pos = (2000, 300)
        self.t.play_locked(1.0)
        action = self.t.tick(pos=(900, 300))
        self.assertTrue(self.t.monitors[2].contains(action.to))

    def test_menus_are_never_interfered_with(self):
        self.t.menu_wander(2.0)
        for x in range(1290, 1000, -20):
            self.assertIsNone(self.t.tick(pos=(x, 400), moved=15))
        self.assertEqual(self.t.bounces, [])

    def test_a_hidden_cursor_arms_the_guard_even_when_the_capture_is_not_holding(self):
        # The old rule needed "mouse moving while the cursor stays put", which never happens when the game's capture
        # has failed — the very case the guard exists for. A game that hides the cursor is in gameplay regardless of
        # whether its capture is holding, so a visible-free rule would have left this escape unblocked.
        x = 2000
        for _ in range(150):
            x -= 4
            self.t.tick(pos=(x, 450), moved=40, cursor_hidden=True)   # mouse and cursor both moving: no signature
        action = self.t.tick(pos=(1000, 450), moved=40, cursor_hidden=True)
        self.assertIsNotNone(action)
        self.assertEqual(action.source, "DP-1")
        self.assertGreater(self.t.guard.seen["cursor_hidden"], 100)
        self.assertEqual(self.t.guard.seen["locked"], 0)

    def test_a_visible_cursor_releases_the_guard_even_just_after_gameplay(self):
        # gameplay, then the game shows a cursor again (loading screen / lobby): after DISARM the pointer is free even
        # though the gameplay GRACE was still running, which is the "stuck in a loading menu" case.
        self.t.play_locked(1.0, cursor_hidden=True)
        for _ in range(70):                                    # 0.7 s of menus with the cursor shown
            self.t.tick(pos=(2000, 450), moved=20, cursor_hidden=False)
        self.assertIsNone(self.t.tick(pos=(1100, 450), moved=20, cursor_hidden=False))
        self.assertEqual(self.t.bounces, [])

    def test_the_lock_signature_cannot_arm_the_guard_while_the_probe_answers(self):
        # 2026-10-10: a cursor pinned on a screen edge read as "locked", so the guard armed during ordinary use and
        # fought a deliberate walk to the second monitor (15 bounces, focus flapping). The probe must overrule it.
        self.t.pos = (2000, 450)
        for _ in range(100):
            self.t.tick(moved=40, cursor_hidden=False)         # mouse moving, cursor still, cursor visible
        self.assertIsNone(self.t.tick(pos=(1100, 450), moved=40, cursor_hidden=False))
        self.assertEqual(self.t.bounces, [])

    def test_a_visible_cursor_leaves_menus_and_loading_screens_alone(self):
        # No lock signature and a visible cursor: the game is not playing, so walking to the other monitor is allowed.
        for x in range(2000, 1000, -20):
            self.assertIsNone(self.t.tick(pos=(x, 450), moved=20, cursor_hidden=False))
        self.assertEqual(self.t.bounces, [])
        self.assertGreater(self.t.guard.seen["cursor_visible"], 10)

    def test_the_cursor_evidence_is_ignored_while_the_game_is_not_active(self):
        t = Timeline(self.m, window=TERMINAL)          # e.g. a fullscreen video hiding the cursor on the other screen
        for x in range(2000, 1000, -20):
            self.assertIsNone(t.tick(pos=(x, 450), moved=20, cursor_hidden=True))
        self.assertEqual(t.guard.seen["cursor_hidden"], 0)
        self.assertEqual(t.bounces, [])

    def test_the_lock_signature_expires_after_the_grace_period(self):
        self.t.play_locked(1.0)
        self.t.menu_wander(5.5)
        self.assertIsNone(self.t.tick(pos=(900, 400), moved=10))

    def test_still_inside_the_grace_period_after_play_stops(self):
        self.t.pos = (1295, 450)
        self.t.play_locked(1.0)
        for _ in range(200):  # 2 s of the cursor standing still, mouse idle (e.g. death screen)
            self.t.tick()
        self.assertIsNotNone(self.t.tick(pos=(1100, 450), moved=30))

    def test_switching_focus_with_the_keyboard_is_not_an_escape(self):
        self.t.play_locked(1.0)
        self.t.tick(window=TERMINAL)                 # focus moved by keyboard, cursor still on the game monitor
        for _ in range(250):
            self.assertIsNone(self.t.tick(moved=0))
        self.assertIsNone(self.t.tick(pos=(900, 400), moved=30))  # later walk to the terminal: game long gone

    def test_a_game_that_was_never_fullscreen_active_is_ignored(self):
        t = Timeline(self.m, window=dict(GAME, fullscreen=0))
        t.play_locked(1.0)
        self.assertIsNone(t.tick(pos=(900, 400)))
        t = Timeline(self.m, window=TERMINAL)
        t.play_locked(1.0)
        self.assertIsNone(t.tick(pos=(900, 400)))

    def test_free_mode_and_off_switch_suppress_the_guard(self):
        self.t.play_locked(1.0)
        self.assertIsNone(self.t.tick(pos=(900, 400), free=True))
        self.assertIsNone(self.t.tick(pos=(890, 400), disabled=True))

    def test_other_virtual_and_nowhere_positions_are_left_alone(self):
        self.t.play_locked(1.0)
        self.assertIsNone(self.t.tick(pos=(-9000, 400)))     # HEADLESS-1: the older cursor-guard handles that
        self.assertIsNone(self.t.tick(pos=(-500, 400)))      # off every monitor

    def test_a_cursor_pinned_on_the_other_monitor_never_arms_the_guard(self):
        self.t.pos = (150, 400)          # on DP-1, pinned against its left edge, mouse still being pushed
        self.t.play_locked(2.0)
        self.assertIsNone(self.t.tick(pos=(140, 400), moved=40))
        self.assertEqual(self.t.bounces, [])
        self.assertEqual(self.t.guard.seen["locked"], 0)   # and it is not counted as a lock either

    def test_lock_needs_both_mouse_motion_and_a_still_cursor(self):
        t = Timeline(self.m)
        for _ in range(300):                                  # idle mouse, still cursor
            t.tick()
        self.assertIsNone(t.tick(pos=(900, 400)))
        t = Timeline(self.m)
        x = 2000
        for _ in range(300):                                  # moving mouse, moving cursor
            x -= 2
            t.tick(pos=(x if x > 1300 else 2000, 450), moved=40)
        self.assertIsNone(t.tick(pos=(900, 400)))

    def test_cooldown_prevents_double_bounces_in_one_instant(self):
        self.t.play_locked(1.0)
        self.assertIsNotNone(self.t.tick(pos=(900, 400)))
        self.assertIsNone(self.t.tick(pos=(900, 400)))

    def test_a_fight_with_something_else_makes_the_guard_stand_down(self):
        self.t.play_locked(1.0)
        results = []
        for _ in range(40):
            self.t.play_locked(0.02)
            results.append(self.t.tick(pos=(900, 400)))
            self.t.tick(pos=(1500, 450), moved=40)
        self.assertLessEqual(sum(1 for r in results if r), self.m.STORM_LIMIT - 1)
        self.assertGreater(self.t.guard.paused_until, self.t.now)

    def test_a_fast_flick_keeps_the_guard_at_work_when_the_cursor_is_hidden(self):
        # The hidden cursor means the game owns the mouse, so repeated escapes are a fast flick, not a fight. The old
        # rule stood down for 10 s after 6 bounces in 2 s: the first few escapes were caught and then it gave up, which
        # is what "it does not always work with two monitors" felt like. Eight escapes inside 2 s must all be caught.
        for attempt in range(8):
            for _ in range(20):                                            # 0.2 s back inside, still playing
                self.t.tick(pos=(1500, 450), moved=40, cursor_hidden=True)
            self.assertIsNotNone(self.t.tick(pos=(900, 400), moved=40, cursor_hidden=True), f"escape {attempt + 1}")
        self.assertEqual(len(self.t.bounces), 8)
        self.assertLess(self.t.guard.paused_until - self.t.now, self.m.STORM_PAUSE)

    def test_a_warp_that_never_takes_effect_still_brakes_briefly(self):
        # Safety net kept: if the compositor ignores the warp the guard must not spin forever, but the brake is short
        # enough that the player is not left unprotected.
        braked = None
        for _ in range(200):
            self.t.tick(pos=(900, 400), moved=40, cursor_hidden=True)      # never comes back inside
            if braked is None and self.t.guard.paused_until > self.t.now:
                braked = self.t.guard.paused_until - self.t.now
        self.assertIsNotNone(braked)                                       # the brake does fire
        self.assertLessEqual(braked, self.m.STORM_PAUSE_HIDDEN)            # ... and lasts a second, not ten
        self.assertLessEqual(len(self.t.guard.bounces), 2 * self.m.STORM_LIMIT_HIDDEN)
        self.assertGreater(self.t.guard.paused_until, self.t.now)
        self.assertLessEqual(self.t.guard.paused_until - self.t.now, self.m.STORM_PAUSE_HIDDEN)

    def test_self_measurement_separates_a_locked_pointer_from_a_tracking_one(self):
        self.t.play_locked(1.0)                       # 100 samples, mouse moving, cursor still
        self.assertGreater(self.t.guard.seen["locked"], 90)
        self.assertEqual(self.t.guard.seen["tracking"], 0)
        self.t.menu_wander(1.0)                       # the cursor follows the mouse
        self.assertGreater(self.t.guard.seen["tracking"], 90)

    def test_self_measurement_only_counts_while_the_game_is_active(self):
        t = Timeline(self.m, window=TERMINAL)
        t.play_locked(1.0)
        self.assertEqual(t.guard.seen, {"locked": 0, "tracking": 0, "escapes_blocked": 0,
                                        "cursor_hidden": 0, "cursor_visible": 0})

    def test_unknown_cursor_position_does_nothing(self):
        self.assertIsNone(self.t.guard.step(self.t.now + 0.01, None, 0, self.t.monitors))


class GeometryTests(unittest.TestCase):
    def test_logical_sizes_match_hyprland(self):
        m = load_module()
        dp, hdmi = layout(m)[1], layout(m)[2]
        self.assertEqual((dp.w, dp.h, hdmi.w, hdmi.h), (1280, 800, 1600, 900))
        self.assertTrue(hdmi.contains((1280, 0)) and not hdmi.contains((1279, 0)) and not hdmi.contains((2880, 0)))
        self.assertTrue(dp.physical and hdmi.physical and not layout(m)[0].physical)
        self.assertEqual(hdmi.clamp_inside((1285, 5)), (1310, 30))
        self.assertEqual(hdmi.clamp_inside((5000, 5000)), (2849, 869))


class ActivityTests(unittest.TestCase):
    def test_reads_counts_survives_restarts_and_missing_files(self):
        m = load_module()
        with tempfile.TemporaryDirectory(prefix="act-") as tmp:
            path = Path(tmp) / "activity"
            activity = m.Activity(path)
            self.assertEqual(activity.counts(), 0)                       # no proxy running
            path.write_bytes(struct.pack("<QQ", 1234, 99) + b"\0" * 4080)
            self.assertEqual(activity.counts(), 1234)
            with path.open("r+b") as handle:                             # live update through the mapping
                handle.write(struct.pack("<Q", 5000))
            self.assertEqual(activity.counts(), 5000)
            path.unlink()
            path.write_bytes(struct.pack("<QQ", 7, 0) + b"\0" * 4080)    # proxy restarted: new file
            self.assertEqual(activity.counts(), 7)
            activity.close()


class FakeSocketServer:
    def __init__(self, runtime, signature, replies):
        directory = Path(runtime) / "hypr" / signature
        directory.mkdir(parents=True)
        self.replies, self.requests = replies, []
        self.closed = threading.Event()
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(str(directory / ".socket.sock"))
        self.sock.listen(4)
        self.sock.settimeout(0.05)
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        while not self.closed.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                request = conn.recv(4096).decode()
                self.requests.append(request)
                conn.sendall(self.replies.get(request, "").encode())
            except OSError:
                pass
            finally:
                conn.close()

    def close(self):
        self.closed.set()
        self.thread.join(timeout=1.0)
        self.sock.close()


class IpcTests(unittest.TestCase):
    def test_queries_parse_real_reply_shapes(self):
        m = load_module()
        with tempfile.TemporaryDirectory(prefix="hy-") as tmp:
            replies = {
                "j/cursorpos": '{"x": 880, "y": 432}',
                "j/activewindow": json.dumps(GAME),
                "j/monitors": json.dumps([
                    {"id": 2, "name": "DP-1", "x": 0, "y": 0, "width": 1920, "height": 1200, "scale": 1.5, "disabled": False},
                    {"id": 0, "name": "HDMI-A-1", "x": 1280, "y": 0, "width": 2560, "height": 1440, "scale": 1.6,
                     "disabled": False}]),
            }
            server = FakeSocketServer(tmp, "sig", replies)
            old = dict(os.environ)
            os.environ.update(XDG_RUNTIME_DIR=tmp, HYPRLAND_INSTANCE_SIGNATURE="sig")
            try:
                hypr = m.Hypr()
                self.assertEqual(hypr.cursor(), (880, 432))
                self.assertEqual(hypr.active_window()["class"], "steam_app_2073850")
                self.assertEqual([(mon.name, mon.w, mon.h) for mon in hypr.monitors()],
                                 [("DP-1", 1280, 800), ("HDMI-A-1", 1600, 900)])
            finally:
                os.environ.clear()
                os.environ.update(old)
                server.close()

    def test_a_dead_compositor_yields_none_not_a_crash(self):
        m = load_module()
        with tempfile.TemporaryDirectory(prefix="hy-") as tmp:
            old = dict(os.environ)
            os.environ.update(XDG_RUNTIME_DIR=tmp, HYPRLAND_INSTANCE_SIGNATURE="nobody")
            try:
                hypr = m.Hypr()
                self.assertIsNone(hypr.cursor())
                self.assertIsNone(hypr.active_window())
                self.assertEqual(hypr.monitors(), [])
            finally:
                os.environ.clear()
                os.environ.update(old)


class DispatchTests(unittest.TestCase):
    def test_a_bounce_only_moves_the_cursor_and_never_touches_focus(self):
        m = load_module()
        sent = []

        class Recorder:
            def dispatch(self, expression):
                sent.append(expression)

        with tempfile.TemporaryDirectory(prefix="log-") as tmp:
            m.STATE, m.LOG = Path(tmp), Path(tmp) / "cursor-guard.log"
            m.bounce(Recorder(), m.Bounce((1310, 450), "0xabc", "DP-1"), "2026-10-10T23:00:00+0200",
                     {"from": [1200, 450], "to": [1310, 450], "left_for": "DP-1", "armed_for_s": 4.2})
            # follow_mouse gives the game its focus back once the pointer is inside: a focus dispatch here caused
            # workspace switches, dead game input and the top bar flashing over the game.
            self.assertEqual(sent, ["hl.dsp.cursor.move({ x = 1310, y = 450 })"])
            logged = json.loads(m.LOG.read_text().splitlines()[0])
            self.assertEqual((logged["action"], logged["left_for"]), ("bounce", "DP-1"))

    def test_nothing_in_the_tool_can_send_other_dispatches(self):
        import re
        text = TOOL.read_text()
        self.assertEqual(set(re.findall(r"hl\.dsp\.[a-z_.]+", text)), {"hl.dsp.cursor.move"})
        self.assertEqual(text.count("dispatch("), 1 + text.count("def dispatch("))  # the one bounce dispatch + helper


class LoopTests(unittest.TestCase):
    """The real service loop (`run`) on fakes: activity page, cursor, window and monitors scripted tick by tick."""

    def run_loop(self, cursor_for_tick, counts_for_tick, ticks=400, game_present=True, window=GAME, hidden=False):
        m = load_module()
        sent, state = [], {"tick": 0}

        class FakeProbe:
            def hidden(self):
                return hidden

        class FakeHypr:
            def monitors(self):
                return layout(m)

            def active_window(self):
                return window

            def cursor(self):
                return state.get("moved_to") or cursor_for_tick(state["tick"])

            def dispatch(self, expression):
                sent.append(expression)
                if "cursor.move" in expression:   # the real compositor moves the cursor where it was told to
                    import re
                    x, y = map(int, re.findall(r"-?\d+", expression))
                    state["moved_to"] = (x, y)

        class FakeActivity:
            def counts(self):
                return counts_for_tick(state["tick"])

        def sleep(_seconds):
            state["tick"] += 1
            if state.get("moved_to") and state["tick"] % 5 == 0 and cursor_for_tick(state["tick"]) != state["moved_to"]:
                pass   # (the scripted cursor stays where the bounce put it, like a hand that stopped moving)

        with tempfile.TemporaryDirectory(prefix="loop-") as tmp:
            m.STATE, m.LOG, m.STATS, m.CONTROL = Path(tmp), Path(tmp) / "g.log", Path(tmp) / "s.json", Path(tmp) / "c.json"
            m.run(FakeHypr(), FakeActivity(), lambda: game_present, clock=lambda: state["tick"] * 0.01 + 50.0,
                  sleep=sleep, wall=lambda: "2026-10-10T23:00:00+0200", should_stop=lambda: state["tick"] >= ticks,
                  probe=FakeProbe())
            log = [json.loads(line) for line in m.LOG.read_text().splitlines()] if m.LOG.exists() else []
            stats = json.loads(m.STATS.read_text()) if m.STATS.exists() else None
        return sent, log, stats

    def test_full_chain_gameplay_then_escape_moves_the_cursor_back_once(self):
        def cursor(tick):   # parked at the left edge of the game monitor, then flicked onto DP-1 at tick 250
            return (1290, 420) if tick < 250 else (1100, 420)
        # gameplay is now defined by the game hiding the cursor (its capture never holds on this machine)
        sent, log, stats = self.run_loop(cursor, lambda tick: tick * 40, hidden=True)
        self.assertEqual(sent, ["hl.dsp.cursor.move({ x = 1310, y = 420 })"])   # a warp, never a focus
        self.assertEqual(len(log), 1)
        self.assertEqual((log[0]["from"], log[0]["left_for"]), ([1100, 420], "DP-1"))
        self.assertGreater(stats["locked"], 50)

    def test_full_chain_menu_use_never_dispatches(self):
        def cursor(tick):   # the cursor follows the mouse out of the game monitor
            return (max(1000, 2000 - tick * 4), 420)
        sent, log, _ = self.run_loop(cursor, lambda tick: tick * 6)
        self.assertEqual((sent, log), ([], []))

    def test_full_chain_without_the_game_running_does_nothing(self):
        sent, log, _ = self.run_loop(lambda tick: (1100, 420), lambda tick: tick * 40, game_present=False)
        self.assertEqual((sent, log), ([], []))

    def test_full_chain_without_the_proxy_never_arms(self):
        # no activity page (proxy not running) means counts stay 0: a guard that cannot see the mouse must not act
        sent, log, _ = self.run_loop(lambda tick: (1290, 420) if tick < 250 else (1100, 420), lambda tick: 0)
        self.assertEqual((sent, log), ([], []))

    def test_full_chain_hidden_cursor_blocks_an_escape_the_lock_signature_would_miss(self):
        # mouse and cursor move together (so no lock signature) and only the hidden cursor says "gameplay"
        def cursor(tick):
            return (2800 - (tick % 200) * 4, 420) if tick < 260 else (1100, 420)
        sent, log, stats = self.run_loop(cursor, lambda tick: tick * 40, hidden=True)
        self.assertEqual(len(log), 1)
        self.assertIn("cursor.move", sent[0])
        self.assertEqual(len(sent), 1)          # warp only: no focus dispatch to disturb the desktop
        self.assertGreater(stats["cursor_hidden"], 100)   # the decision-level test proves this arming needed no signature


class ControlTests(unittest.TestCase):
    def test_control_file_semantics(self):
        m = load_module()
        with tempfile.TemporaryDirectory(prefix="ctl-") as tmp:
            m.CONTROL = Path(tmp) / "guard.json"
            self.assertEqual(m.read_control(), (False, False))
            m.CONTROL.write_text(json.dumps({"mode": "off"}))
            self.assertEqual(m.read_control(), (True, False))
            m.CONTROL.write_text(json.dumps({"mode": "on", "free_until": 4102444800}))
            self.assertEqual(m.read_control(), (False, True))
            m.CONTROL.write_text(json.dumps({"mode": "on", "free_until": 1}))
            self.assertEqual(m.read_control(), (False, False))
            m.CONTROL.write_text("not json")
            self.assertEqual(m.read_control(), (False, False))

    def test_help_flag_prints_usage_and_exits_zero(self):
        import subprocess
        import sys
        res = subprocess.run([sys.executable, str(TOOL), "--help"], capture_output=True, text=True, timeout=5)
        self.assertEqual(res.returncode, 0)
        self.assertIn("usage:", res.stdout.lower())
        self.assertIn("finals-cursor-guard", res.stdout)


if __name__ == "__main__":
    unittest.main()
