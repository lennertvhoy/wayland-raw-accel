#!/usr/bin/python3
"""End-to-end check of accel-proxy through the real kernel path, without touching the desktop.

A synthetic mouse (uinput) feeds throwaway proxy instances; the proxy's uinput clone is read back
and compared with the expected curve for three scenarios: classic curve, sync (motivity) curve, and
a mouse with no configured DPI, which must stay perfectly flat. A temporary udev rule
(/etc/udev/rules.d/72-fma-e2e.rules, removed afterwards; the number must stay below 73 so `uaccess`
is tagged in time) tells libinput to ignore both synthetic devices, so Hyprland never sees them and
the live cursor cannot move. The script refuses to emit any motion if Hyprland lists either device.

Needs: python-evdev (system python), /dev/uinput access and passwordless sudo for the rule.
Usage: ./e2e.py
"""
import json
import math
import os
from pathlib import Path
import select
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time

from evdev import InputDevice, UInput, ecodes as e, list_devices

_DEFAULT_BIN = Path.home() / '.local/share/finals-mouse-accel/accel-proxy'
_LOCAL_BIN = Path(__file__).resolve().parent / 'accel-proxy'
BIN = Path(os.environ.get('ACCEL_PROXY_BIN', _DEFAULT_BIN if _DEFAULT_BIN.exists() else _LOCAL_BIN))
RULE = Path('/etc/udev/rules.d/72-fma-e2e.rules')
SRC_NAME = 'fma-e2e-source'
CLONE_NAME = 'finals-accel: ' + SRC_NAME
DPI = 800.0
failures = []


def check(label, ok, detail=''):
    print(f'{"PASS" if ok else "FAIL"}  {label} {detail}')
    if not ok:
        failures.append(label)


def sudo(*cmd):
    subprocess.run(['sudo', '-n', *cmd], check=True, capture_output=True)


def find(name, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        for path in list_devices():
            try:
                dev = InputDevice(path)
            except OSError:
                continue
            if dev.name == name:
                return dev
            dev.close()
        time.sleep(0.1)
    return None


def stream(ui, cm_s, frames, dpi=DPI):
    """Feed a 1 kHz stream at a constant hand speed; return the per-frame counts sent."""
    counts, acc, sent = cm_s * dpi / 2.54 / 1000.0, 0.0, []
    tick = time.perf_counter()
    for _ in range(frames):
        acc += counts
        step = int(acc)
        acc -= step
        if step:
            ui.write(e.EV_REL, e.REL_X, step)
        ui.syn()
        sent.append(step)
        tick += 0.001
        while (left := tick - time.perf_counter()) > 0:
            if left > 0.0003:
                time.sleep(left - 0.00025)  # sleep releases the GIL so the reader thread keeps up
    return sent


class Collector(threading.Thread):
    def __init__(self, dev):
        super().__init__(daemon=True)
        self.dev, self.sums, self.other, self.stop = dev, [], [], False
        self.frame = 0
        self.dropped = 0

    def run(self):
        try:
            while not self.stop:
                if not select.select([self.dev.fd], [], [], 0.05)[0]:
                    continue
                for ev in self.dev.read():
                    if ev.type == e.EV_REL and ev.code == e.REL_X:
                        self.frame += ev.value
                    elif ev.type == e.EV_SYN and ev.code == e.SYN_DROPPED:
                        self.dropped += 1
                    elif ev.type == e.EV_SYN and ev.code == e.SYN_REPORT:
                        self.sums.append(self.frame)
                        self.frame = 0
                    elif ev.type in (e.EV_KEY, e.EV_REL):
                        self.other.append((ev.type, ev.code, ev.value))
        except OSError:
            pass  # the clone disappears when the proxy exits


def sync_gain(cm_s, motivity=1.4, sync=35.0):
    return motivity ** math.tanh(math.log(cm_s / sync))


RAMP_POINTS = [(3, 0.720), (9, 0.720), (10.7, 0.749), (12.7, 0.834), (15.2, 0.976), (18, 1.144), (21.5, 1.311),
               (25.6, 1.479), (30.4, 1.646), (36.2, 1.814), (43.1, 1.978), (51.3, 2.112), (61, 2.210), (72.6, 2.273),
               (86.4, 2.299), (102.8, 2.300), (108, 2.300)]


def table_gain(cm_s):
    """Monotone cubic (Fritsch-Carlson/Butland) in ln-speed with flat tails: the documented table curve."""
    xs, ys, n = [math.log(v) for v, _ in RAMP_POINTS], [g for _, g in RAMP_POINTS], len(RAMP_POINTS)
    h = [xs[k + 1] - xs[k] for k in range(n - 1)]
    d = [(ys[k + 1] - ys[k]) / h[k] for k in range(n - 1)]
    m = [0.0] * n
    for k in range(1, n - 1):
        if d[k - 1] * d[k] > 0:
            w1, w2 = 2 * h[k] + h[k - 1], h[k] + 2 * h[k - 1]
            m[k] = (w1 + w2) / (w1 / d[k - 1] + w2 / d[k])
    if cm_s <= RAMP_POINTS[0][0]:
        return ys[0]
    if cm_s >= RAMP_POINTS[-1][0]:
        return ys[-1]
    k = max(i for i in range(n - 1) if cm_s >= RAMP_POINTS[i][0])
    t = (math.log(cm_s) - xs[k]) / h[k]
    return ((2 * t ** 3 - 3 * t ** 2 + 1) * ys[k] + (t ** 3 - 2 * t ** 2 + t) * h[k] * m[k]
            + (-2 * t ** 3 + 3 * t ** 2) * ys[k + 1] + (t ** 3 - t ** 2) * h[k] * m[k + 1])


def classic_gain(cm_s):
    x = (cm_s - 30.0) / 40.0
    return 1.0 if x <= 0 else 1.0 + 0.5 * (1 - math.exp(-x * x))


def percentile_bucket(data):
    hist, edges = data['age_hist'], data['age_hist_us_lt']
    total, acc = sum(hist), 0
    for count, edge in zip(hist, edges):
        acc += count
        if acc / max(total, 1) >= 0.99:
            return edge
    return edges[-1]


def scenario(ui, tmp, label, config_lines, gain_fn):
    """Run one proxy instance against the synthetic mouse and compare steady-state gain with gain_fn."""
    cfg = Path(tmp) / f'{label}.cfg'
    stats = Path(tmp) / f'{label}.json'
    cfg.write_text('\n'.join([f'device = {SRC_NAME}', 'mode = always', 'window_ms = 5', *config_lines,
                              f'stats_path = {stats}']) + '\n')
    print(f'--- scenario: {label}')
    # A private runtime dir: the throwaway proxy must never touch the live proxy's activity page.
    env = dict(os.environ, XDG_RUNTIME_DIR=str(Path(tmp) / 'rt'))
    (Path(tmp) / 'rt').mkdir(exist_ok=True)
    proc = subprocess.Popen([str(BIN), '--config', str(cfg)], stderr=subprocess.PIPE, text=True, env=env)
    collector = clone = None
    try:
        clone = find(CLONE_NAME)
        check(f'[{label}] proxy created a uinput clone of the source device', clone is not None)
        if clone is None:
            proc.terminate()
            print('proxy log:', proc.communicate(timeout=10)[1])
            return
        time.sleep(0.4)
        seen = subprocess.run(['hyprctl', 'devices'], capture_output=True, text=True).stdout
        if 'fma-e2e' in seen:
            check('Hyprland ignores the synthetic devices (safety gate)', False)
            print('ABORT: Hyprland sees the test devices; no motion emitted.')
            raise SystemExit(1)
        collector = Collector(clone)
        collector.start()
        for cm_s in (5, 35, 150):
            # Warm up so the speed estimate has settled, then compare cumulative distance. Frames that
            # round to zero output are suppressed by the kernel (gain < 1 at slow speed), so frame
            # positions do not line up; distance does.
            stream(ui, cm_s, 300)
            time.sleep(0.2)
            collector.sums.clear()
            sent = stream(ui, cm_s, 400)
            time.sleep(0.3)
            got = collector.sums
            ratio = sum(got) / sum(sent) if sum(sent) else 0
            want = gain_fn(cm_s)
            check(f'[{label}] {cm_s:g} cm/s settles at x{want:.3f}', abs(ratio - want) <= 0.015,
                  f'got x{ratio:.3f}, {sum(sent)} counts in, {sum(got)} out, frames {len(got)}/{len(sent)}')
            time.sleep(0.2)
        collector.other.clear()
        for etype, code, value in ((e.EV_KEY, e.BTN_LEFT, 1), (e.EV_REL, e.REL_WHEEL, -1), (e.EV_KEY, e.BTN_LEFT, 0)):
            ui.write(etype, code, value)
            ui.syn()
        time.sleep(0.3)
        check(f'[{label}] buttons and wheel arrive unchanged',
              collector.other == [(e.EV_KEY, e.BTN_LEFT, 1), (e.EV_REL, e.REL_WHEEL, -1), (e.EV_KEY, e.BTN_LEFT, 0)],
              str(collector.other))
        proc.send_signal(signal.SIGUSR2)
        time.sleep(0.4)
        data = json.loads(stats.read_text())['devices'][0]
        page = Path(tmp) / 'rt' / 'finals-accel' / 'activity'
        counted = struct.unpack_from('<Q', page.read_bytes(), 0)[0] if page.exists() else -1
        check(f'[{label}] activity page counts exactly what the mouse sent', counted == data['in_counts'],
              f'page={counted} stats={data["in_counts"]}')
        p99 = percentile_bucket(data)
        print(f'INFO  [{label}] forwarding delay p99 < {p99} us, max {data["age_max_us"]:.0f} us, '
              f'{sum(data["age_hist"])} frames, gain range x{data["min_gain"]:.3f}-x{data["max_gain"]:.3f}, '
              f'dpi_unset={data["dpi_unset"]}')
        check(f'[{label}] latency p99 stays under 1 ms', p99 in (50, 100, 250, 500, 1000))
        check(f'[{label}] test reader never overflowed the clone buffer', collector.dropped == 0,
              f'SYN_DROPPED={collector.dropped}')
    finally:
        if collector:
            collector.stop = True
        proc.send_signal(signal.SIGTERM)
        proc.wait(10)
        time.sleep(0.3)


def main():
    rule = ('SUBSYSTEM=="input", KERNEL=="event*", ATTRS{name}=="fma-e2e*", ENV{LIBINPUT_IGNORE_DEVICE}="1", TAG+="uaccess"\n'
            'SUBSYSTEM=="input", KERNEL=="event*", ATTRS{name}=="finals-accel: fma-e2e*", ENV{LIBINPUT_IGNORE_DEVICE}="1", TAG+="uaccess"\n')
    with tempfile.TemporaryDirectory(prefix='fma-e2e-') as tmp:
        (Path(tmp) / 'rule').write_text(rule)
        sudo('install', '-m', '0644', str(Path(tmp) / 'rule'), str(RULE))
        sudo('udevadm', 'control', '--reload')
        ui = None
        try:
            ui = UInput({e.EV_KEY: [e.BTN_LEFT, e.BTN_RIGHT], e.EV_REL: [e.REL_X, e.REL_Y, e.REL_WHEEL]},
                        name=SRC_NAME, vendor=0x1234, product=0x5678, bustype=e.BUS_USB)
            time.sleep(0.6)
            dpi_line = f'dpi.{SRC_NAME} = {DPI:g}'
            scenario(ui, tmp, 'classic', ['curve = classic', 'offset_cm_s = 30', 'ramp_cm_s = 40', 'cap = 1.5', dpi_line],
                     classic_gain)
            scenario(ui, tmp, 'sync', ['curve = sync', 'sync_cm_s = 35', 'motivity = 1.4', 'gamma = 1.0', 'smooth = 0.5',
                                       dpi_line], sync_gain)
            scenario(ui, tmp, 'table', ['curve = table', dpi_line] + [f'point = {v:g} {g:.3f}' for v, g in RAMP_POINTS],
                     table_gain)
            scenario(ui, tmp, 'dpi-unset', ['curve = sync', 'sync_cm_s = 35', 'motivity = 1.4'], lambda _cm_s: 1.0)
        finally:
            if ui:
                ui.close()
            subprocess.run(['sudo', '-n', 'rm', '-f', str(RULE)])
            subprocess.run(['sudo', '-n', 'udevadm', 'control', '--reload'])
    print('RESULT', 'FAIL' if failures else 'PASS')
    sys.exit(1 if failures else 0)


if __name__ == '__main__':
    main()
