#!/usr/bin/python3
"""finals-cursor-guard: bring the pointer straight back when it escapes the game's monitor during play.

Problem: a covered game runs fullscreen on one monitor under XWayland. When its pointer capture is not holding
(a death screen, a transition, a lost grab, or a game that never grabs at all) a flick carries the cursor across the
edge onto the neighbouring monitor; with focus-follows-mouse the other window then takes keyboard focus and the
match is lost.

What it does: it acts only while the game is (1) the active fullscreen window and (2) actually playing, and only when
the cursor has just landed on a different *physical* monitor. It then warps the cursor back inside the game monitor
without touching focus (the game takes it back through follow_mouse), typically within 10-20 ms. It only ever issues `cursor.move`.

How "actually playing" is decided — this is the part that used to be wrong. The old rule was the pointer-lock
signature alone (mouse moving while the cursor stays put). That signature only exists while the game IS capturing the
pointer, i.e. exactly when no guard is needed; when the capture fails, which is the case the guard exists for, the
cursor follows the mouse and the signature never appears, so the guard never armed. It now also reads the game's own
statement of intent: a client that owns the mouse hides the X cursor (ShowCursor(FALSE) under Wine), and it does that
whether or not its capture is working. A hidden cursor therefore arms the guard in gameplay and a visible one leaves
menus, the lobby and loading screens alone, so you can still walk to the other monitor. The signature is kept as a
second source for setups where the cursor probe cannot reach XWayland.

`finals-accel guard free 30` lifts it for 30 s whatever the state (`SUPER + ALT + G` does this for 20 s), `guard off`
disables it. The decision logic (`Guard`) is pure and unit-tested; everything that touches the system is in
`Hypr`/`Activity`/`CursorProbe`.
"""
import argparse
import ctypes
import ctypes.util
import json
import mmap
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import time

GAME_CLASSES = ("steam_app_2073850", "steam_app_1285190", "steam_app_1422450")   # THE FINALS, Borderlands 4, Deadlock
GAME_IDS = (b"2073850", b"1285190", b"1422450")
APP_ARGS = tuple(b"AppId=" + app for app in GAME_IDS)       # how a Steam launch names the app
STATE = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "finals-mouse-accel"
CONTROL = STATE / "guard.json"
LOG = STATE / "cursor-guard.log"
POLL = 0.010            # seconds between samples while watching
IDLE_POLL = 0.5         # seconds between loop turns while the game is not running
PRESENCE_EVERY = 2.0    # seconds between /proc scans for the game
WINDOW_REFRESH = 0.25   # seconds between active-window queries
PROBE_REFRESH = 0.10    # seconds between cursor-visibility probes
MONITOR_REFRESH = 2.0
GRACE = 5.0             # seconds the gameplay evidence keeps the guard armed
GAME_SEEN = 1.5         # the game must have been the active fullscreen window this recently
LOCK_COUNTS = 25        # mouse counts within LOCK_WINDOW with a still cursor = pointer lock
LOCK_WINDOW = 0.10
MARGIN = 30             # px inside the game monitor's edge where the cursor is put back
COOLDOWN = 0.05
STORM_LIMIT, STORM_WINDOW, STORM_PAUSE = 6, 2.0, 10.0
# Repeated escapes look like a fight when the only evidence is the lock signature, so that path stands down for
# STORM_PAUSE. A hidden cursor means the game itself owns the mouse, so repeated escapes are a fast flick with a
# capture that is not holding; giving up for 10 s there is exactly the "it does not always work with two monitors"
# behaviour. Keep a much shorter brake so a warp that never takes effect still cannot spin forever.
STORM_LIMIT_HIDDEN, STORM_PAUSE_HIDDEN = 12, 1.0
DISARM = 0.5            # seconds of a visible cursor that release the guard (menus, lobby, loading)
PROBE_AUTHORITY = 1.0   # while the cursor probe reports, the lock signature may not arm the guard


class Monitor:
    def __init__(self, ident, name, x, y, width, height, scale):
        self.id, self.name, self.x, self.y = ident, name, x, y
        self.w, self.h = int(width / scale), int(height / scale)   # logical size, as Hyprland reports cursor positions
        self.physical = not (name.startswith("HEADLESS") or name.startswith("FALLBACK"))

    def contains(self, pos):
        return self.x <= pos[0] < self.x + self.w and self.y <= pos[1] < self.y + self.h

    def clamp_inside(self, pos, margin=MARGIN):
        return (min(max(pos[0], self.x + margin), self.x + self.w - 1 - margin),
                min(max(pos[1], self.y + margin), self.y + self.h - 1 - margin))


class Bounce:
    def __init__(self, to, address, source):
        self.to, self.address, self.source = to, address, source


class Guard:
    """Pure decision core. Feed observations; it returns a Bounce when the pointer must be put back."""

    def __init__(self, game_classes=GAME_CLASSES):
        self.game_classes = tuple(game_classes)
        self.game_seen = -1e9          # last time the game was the active fullscreen window
        self.game_monitor = None
        self.game_address = None
        self.armed_until = -1e9
        self.last_inside = None
        self.samples = []              # (t, pos, counts) over the lock window
        self.last_bounce = -1e9
        self.bounces = []
        self.paused_until = -1e9
        self.probe_seen = -1e9         # last time the cursor probe answered with a definite hidden/visible
        self.hidden_since = None
        self.visible_since = None
        self.armed_by = "signature"    # which evidence armed the guard: "cursor" (hidden cursor) or the fallback
        # Self-measurement while the game is the active fullscreen window: which gameplay evidence actually occurs?
        # cursor_hidden/visible say whether the game hides the X cursor (it owns the mouse) and locked/tracking
        # separate a captured pointer from a free one, so the next match shows which rule can be trusted here.
        self.seen = {'locked': 0, 'tracking': 0, 'escapes_blocked': 0,
                     'cursor_hidden': 0, 'cursor_visible': 0}

    def observe_window(self, now, window, monitors):
        """window: dict from `activewindow` (class, address, fullscreen, monitor) or None."""
        if window and window.get("class") in self.game_classes and window.get("fullscreen", 0) > 0:
            self.game_seen = now
            self.game_address = window.get("address")
            self.game_monitor = next((m for m in monitors if m.id == window.get("monitor")), self.game_monitor)

    def step(self, now, pos, counts, monitors, free=False, disabled=False, cursor_hidden=None):
        """One sample: cursor pos (x, y) or None, cumulative mouse counts, and whether the game hides the cursor."""
        if pos is None:
            return None
        if cursor_hidden is not None and now - self.game_seen <= GAME_SEEN:
            self.probe_seen = now
            self.seen["cursor_hidden" if cursor_hidden else "cursor_visible"] += 1
            if cursor_hidden:
                # The game hid the cursor: it owns the mouse and this is gameplay, whether or not its capture holds.
                self.hidden_since = now if self.hidden_since is None else self.hidden_since
                self.visible_since = None
                self.armed_until = now + GRACE
                self.armed_by = "cursor"
            else:
                # A visible cursor means menus, the lobby or a loading screen: the game is not aiming, so let go and
                # let the player move freely to the other monitor. Brief flicker at an edge must not disarm mid-fight, hence
                # DISARM rather than an instant release.
                self.visible_since = now if self.visible_since is None else self.visible_since
                self.hidden_since = None
                if now - self.visible_since >= DISARM:
                    self.armed_until = -1e9
        self.samples.append((now, pos, counts))
        while self.samples and now - self.samples[0][0] > LOCK_WINDOW:
            self.samples.pop(0)
        t0, p0, c0 = self.samples[0]
        moving = counts - c0 >= LOCK_COUNTS
        still = abs(pos[0] - p0[0]) <= 1 and abs(pos[1] - p0[1]) <= 1
        mon = self.game_monitor
        inside = mon is not None and mon.contains(pos)
        # A lock only makes sense inside the game monitor: a cursor pinned against a screen edge elsewhere, with the
        # mouse still moving, looks identical and must not arm the guard. This signature is a FALLBACK only: while the
        # cursor probe answers it is never trusted, because that ambiguity armed the guard 15 times during one
        # deliberate walk to the second monitor (2026-10-10).
        if moving and still and inside and now - self.probe_seen > PROBE_AUTHORITY:
            self.armed_until = now + GRACE
            self.armed_by = "signature"
        if moving and inside and now - self.game_seen <= GAME_SEEN:
            self.seen["locked" if still else "tracking"] += 1
        if mon is None:
            return None
        if inside:
            self.last_inside = pos
            return None
        # The cursor is outside the game monitor. Only act on a genuine escape.
        if disabled or free or now < self.paused_until:
            self.seen["escapes_blocked"] += 1   # an escape the guard was told not to handle
            return None
        if now - self.game_seen > GAME_SEEN or now >= self.armed_until:
            return None
        if now - self.last_bounce < COOLDOWN:
            return None
        other = next((m for m in monitors if m.physical and m.id != mon.id and m.contains(pos)), None)
        if other is None:
            return None   # off every monitor, or on a virtual output (the older cursor-guard handles that)
        self.bounces = [t for t in self.bounces if now - t < STORM_WINDOW] + [now]
        limit, pause = ((STORM_LIMIT_HIDDEN, STORM_PAUSE_HIDDEN) if self.armed_by == "cursor"
                        else (STORM_LIMIT, STORM_PAUSE))
        if len(self.bounces) >= limit:
            self.paused_until = now + pause   # a warp that is not taking effect: brake, then resume
            return None
        self.last_bounce = now
        target = mon.clamp_inside(self.last_inside or pos)
        return Bounce(target, self.game_address, other.name)


class Hypr:
    """Minimal Hyprland IPC: read-only JSON queries over the command socket, dispatches through hyprctl."""

    def __init__(self):
        self.runtime = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
        self.signature = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") or self.find_signature()

    def find_signature(self):
        wanted = os.environ.get("WAYLAND_DISPLAY", "wayland-1")
        try:
            out = subprocess.run(["hyprctl", "-j", "instances"], capture_output=True, text=True, timeout=5).stdout
            for inst in json.loads(out):
                if inst.get("wl_socket") == wanted:
                    return inst.get("instance")
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        return None

    def request(self, command, timeout=0.2):
        path = f"{self.runtime}/hypr/{self.signature}/.socket.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(path)
            sock.sendall(command.encode())
            chunks = []
            while True:
                data = sock.recv(65536)
                if not data:
                    break
                chunks.append(data)
        return b"".join(chunks).decode(errors="replace")

    def cursor(self):
        try:
            data = json.loads(self.request("j/cursorpos"))
            return int(data["x"]), int(data["y"])
        except (OSError, ValueError, KeyError):
            return None

    def active_window(self):
        try:
            data = json.loads(self.request("j/activewindow"))
            return data if isinstance(data, dict) and data else None
        except (OSError, ValueError):
            return None

    def monitors(self):
        try:
            return [Monitor(m["id"], m["name"], m["x"], m["y"], m["width"], m["height"], m["scale"])
                    for m in json.loads(self.request("j/monitors")) if not m.get("disabled")]
        except (OSError, ValueError, KeyError):
            return []

    def dispatch(self, expression):
        subprocess.run(["hyprctl", "-i", str(self.signature), "dispatch", expression], capture_output=True, timeout=2)


class Activity:
    """Reader for the proxy's activity page: [0] total absolute counts, [1] monotonic ns of the last motion."""

    def __init__(self, path=None):
        runtime = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
        self.path = Path(path or f"{runtime}/finals-accel/activity")
        self.map = None
        self.inode = None

    def counts(self):
        try:
            stat = self.path.stat()
            if self.map is None or stat.st_ino != self.inode:
                self.close()
                fd = os.open(self.path, os.O_RDONLY)
                try:
                    self.map = mmap.mmap(fd, 4096, prot=mmap.PROT_READ)
                finally:
                    os.close(fd)
                self.inode = stat.st_ino
            return struct.unpack_from("<Q", self.map, 0)[0]
        except (OSError, ValueError):
            self.close()
            return 0

    def close(self):
        if self.map is not None:
            self.map.close()
        self.map, self.inode = None, None


class CursorProbe:
    """Ask XWayland whether the cursor is currently hidden.

    A client that owns the mouse hides the cursor (Wine's ShowCursor(FALSE) on entering gameplay) and keeps it hidden
    while its capture is failing too, which makes this the honest gameplay signal the guard needs. Returns True for
    hidden, False for visible, and None when XWayland cannot be reached, so the caller falls back to the pointer-lock
    signature instead of guessing.
    """

    def __init__(self):
        self.libs = None
        self.display = None
        self.dead = False

    def _open(self):
        class Image(ctypes.Structure):
            _fields_ = [("x", ctypes.c_short), ("y", ctypes.c_short),
                        ("width", ctypes.c_ushort), ("height", ctypes.c_ushort),
                        ("xhot", ctypes.c_ushort), ("yhot", ctypes.c_ushort),
                        ("cursor_serial", ctypes.c_ulong), ("pixels", ctypes.POINTER(ctypes.c_ulong)),
                        ("atom", ctypes.c_ulong), ("name", ctypes.c_char_p)]
        try:
            x11 = ctypes.CDLL(ctypes.util.find_library("X11") or "libX11.so.6")
            xfixes = ctypes.CDLL(ctypes.util.find_library("Xfixes") or "libXfixes.so.3")
        except OSError:
            return False
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XFree.argtypes = [ctypes.c_void_p]
        xfixes.XFixesGetCursorImage.restype = ctypes.POINTER(Image)
        xfixes.XFixesGetCursorImage.argtypes = [ctypes.c_void_p]
        for display in (os.environ.get("DISPLAY"), ":0", ":1"):
            if not display:
                continue
            handle = x11.XOpenDisplay(display.encode())
            if handle:
                self.libs, self.display = (x11, xfixes, Image), handle
                return True
        return False

    def hidden(self):
        if self.dead:
            return None
        if self.display is None and not self._open():
            self.dead = True
            return None                       # no XWayland: the signature rules apply on their own
        x11, xfixes, _ = self.libs
        try:
            pointer = xfixes.XFixesGetCursorImage(self.display)
            if not pointer:
                return None
            image = pointer.contents
            count = image.width * image.height
            blank = count <= 1 or all((image.pixels[i] >> 24) == 0 for i in range(count))
            x11.XFree(pointer)
            return blank
        except (OSError, ValueError, AttributeError, IndexError):
            self.dead = True
            return None


def read_control():
    try:
        data = json.loads(CONTROL.read_text())
    except (OSError, ValueError):
        return False, False
    return data.get("mode") == "off", float(data.get("free_until", 0)) > time.time()


STATS = STATE / "guard-stats.json"


def write_stats(guard, now_iso):
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        tmp = STATS.with_suffix(".tmp")
        tmp.write_text(json.dumps({"time": now_iso, **guard.seen}))
        os.replace(tmp, STATS)
    except OSError:
        pass


def log_incident(record):
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        if LOG.exists() and LOG.stat().st_size > 1_000_000:
            LOG.rename(LOG.with_suffix(".log.old"))
        with LOG.open("a") as handle:
            handle.write(json.dumps(record) + "\n")
    except OSError:
        pass


def game_running():
    try:
        entries = list(os.scandir("/proc"))
    except OSError:
        return False
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            argv = Path(entry.path, "cmdline").read_bytes()[:8192].split(b"\0")
        except OSError:
            continue
        if b"SteamLaunch" in argv and any(marker in argv for marker in APP_ARGS):
            return True
    return False


def bounce(hypr, action, now_iso, record):
    """Put the pointer back inside the game monitor. Warp only — deliberately no `focus` dispatch.

    Focusing the game window explicitly was the wrong medicine on a live desktop: Hyprland's focus dispatcher on a window
    that is not on the current workspace switches workspaces (the other windows "disappear"), re-focusing an XWayland fullscreen surface this way can leave its
    input state dead (the game's movement keys and the mouse stop responding until an unrelated workspace round trip
    resets it), and an explicit refocus is what flashes the top bar over a fullscreen game. It is also unnecessary:
    with `input:follow_mouse = 1` the game gets focus back the moment the pointer is back inside its own monitor.
    """
    hypr.dispatch(f"hl.dsp.cursor.move({{ x = {action.to[0]}, y = {action.to[1]} }})")
    log_incident({"time": now_iso, "action": "bounce", **record})


def run(hypr, activity, game_present, clock=time.monotonic, sleep=time.sleep,
        wall=lambda: time.strftime("%Y-%m-%dT%H:%M:%S%z"), should_stop=lambda: False, probe=None):
    """The service loop, with every external dependency injected so the whole chain can be tested on fakes."""
    guard = Guard()
    probe = probe if probe is not None else CursorProbe()
    monitors, last_monitors, last_window = [], -1e9, -1e9
    last_presence, running, last_stats = -1e9, False, -1e9
    hidden, last_probe = None, -1e9
    while not should_stop():
        now = clock()
        if now - last_presence > PRESENCE_EVERY:   # scanning /proc is expensive: never per tick
            running, last_presence = game_present(), now
        if not running:
            sleep(IDLE_POLL)
            guard = Guard() if guard.game_monitor else guard
            continue
        if now - last_monitors > MONITOR_REFRESH or not monitors:
            monitors, last_monitors = hypr.monitors(), now
        if now - last_window > WINDOW_REFRESH:
            guard.observe_window(now, hypr.active_window(), monitors)
            last_window = now
        if now - last_stats > 5.0:
            write_stats(guard, wall())
            last_stats = now
        disabled, free = read_control()
        pos = hypr.cursor()
        if now - last_probe > PROBE_REFRESH:
            hidden, last_probe = probe.hidden(), now
        action = guard.step(now, pos, activity.counts(), monitors, free=free, disabled=disabled,
                            cursor_hidden=hidden)
        if action:
            bounce(hypr, action, wall(),
                   {"from": list(pos), "to": list(action.to), "left_for": action.source,
                    "armed_for_s": round(guard.armed_until - now, 2)})
            last_window = -1e9
        sleep(POLL)
    write_stats(guard, wall())   # a final snapshot when the loop ends


def build_parser():
    parser = argparse.ArgumentParser(
        prog="finals-cursor-guard",
        description="Watch fullscreen XWayland games on Hyprland and warp an escaped cursor back onto the game monitor.",
    )
    return parser


def main(argv=None):
    build_parser().parse_args(argv)
    print("finals-cursor-guard: watching for " + ", ".join(cls for cls in GAME_CLASSES), flush=True)
    run(Hypr(), Activity(), game_running)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
