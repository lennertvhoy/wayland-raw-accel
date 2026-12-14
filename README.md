# wayland-raw-accel

Raw mouse acceleration scales cursor sensitivity with physical hand speed, keeping slow micro-adjustments steady while speeding up wide turns across the mousepad. Under Wayland and XWayland, games that lock the pointer read unaccelerated relative deltas straight from `libinput`, bypassing desktop compositor acceleration settings.

`wayland-raw-accel` solves this on Linux in userspace with a zero-dependency C proxy that reads raw input events (`evdev`) and emits a virtual mouse (`uinput`), paired with a control CLI, an offline aim/workspace model, a multi-monitor cursor guard, and a playable 3D Canvas aim-tracking benchmark.

**Playable 3D aim benchmark (GitHub Pages):** [lennertvhoy.github.io/wayland-raw-accel](https://lennertvhoy.github.io/wayland-raw-accel/) (`docs/index.html`, runs in any desktop browser on Windows, macOS, or Linux with Pointer Lock; turn off OS or driver mouse acceleration while testing so Run B does not double-accelerate)

## Why Wayland needs a sub-compositor proxy

Out-of-tree kernel modules (such as `leetmouse`, an out-of-tree Linux mouse-acceleration kernel driver, or custom HID drivers) break across kernel upgrades and have no way to disable acceleration when you alt-tab out of a game.

*Technical note:* Wayland games lock the pointer via the `zwp_relative_pointer_v1` and `zwp_pointer_constraints_v1` protocols (or XWayland raw input), receiving raw `libinput` deltas without desktop scaling.

`accel-proxy` runs as a zero-dependency C daemon directly below `libinput`:

- **Pointer-only grab (`EVIOCGRAB`):** grabs only the configured mouse pointer node, never keyboards or consumer-control interfaces on composite dongles.
- **Physical hand-speed curves (`cm/s`):** converts raw counts using measured hardware DPI and carries sub-count fractional remainders across frames so zero motion is lost at low gains.
- **Fail-safe by design:** if `accel-proxy` exits or crashes, the kernel immediately releases the grab and destroys the virtual `uinput` clone, returning the physical mouse to its normal path.
- **Window-aware (`mode = auto`):** listens to Hyprland `activewindow>>` events so acceleration applies only while a matching `focus_class` is focused; desktop motion stays 1:1 flat.

## Pipeline

```mermaid
flowchart LR
    Mouse["Physical Mouse (/dev/input/eventX)"] -->|"EVIOCGRAB (pointer only)"| Proxy["accel-proxy (C userspace daemon)"]
    Hypr["Hyprland activewindow IPC"] -->|"mode = auto"| Proxy
    Cfg["config + SIGUSR1 hot-reload"] --> Proxy
    Proxy -->|"cm/s curve + sub-count carry"| Uinput["/dev/uinput virtual clone"]
    Uinput --> Libinput["libinput / Wayland / XWayland"]
    Libinput --> App["Raw-input Game or Desktop"]
```

## Playable 3D Canvas Aim Benchmark

Open the [live GitHub Pages benchmark](https://lennertvhoy.github.io/wayland-raw-accel/) (built directly from [`docs/index.html`](docs/index.html), with live seeded A/B `classic` curve simulation and an audio walkthrough) or open `tracktest.html?standalone` locally in any modern desktop browser with Pointer Lock support.

- **Five 20-second scenarios:** Close Tracking, Long-Range Tracking, Flicks, Recoil Control, and Strafe Duel (with strafing, crouch/jump movement, and live horizontal/vertical error traces).
- **Sensitivity control:** adjust effective sensitivity (`cm/360°`) in-page for standalone runs, or pair `tracktest.html` with the local CLI for blind curve comparison.
- **Blind paired A/B curve testing:** `finals-accel tracktest` serves the page locally, randomizes A/B trial order, hot-reloads `accel-proxy` between rounds, and summarizes paired results:

```bash
./finals-accel tracktest --scenario close --b-set motivity=1.5 --trials 12
```

## Curve families & components

All curves evaluate physical hand speed (`cm/s`) with a time-weighted exponential moving average (`window_ms`). Choose `classic` for flat slow tracking with a capped speedup on fast turns, `sync` for a smooth S-curve around one anchor speed, or `table` for an arbitrary custom shape:

- **`classic`:** flat `base` gain up to `offset_cm_s`, smooth zero-slope knee (`1 - exp(-x^2)`), saturating at `base * cap` (previewed live in the browser benchmark).
- **`sync`:** Raw Accel Synchronous curve pivoting around `sync_cm_s`, where `motivity` sets the maximum speedup/slowdown ratio around that anchor speed: `gain(v) = base * motivity ^ tanh(gamma * ln(v / sync_cm_s) / (2 * smooth))`.
- **`table`:** arbitrary `point = <cm/s> <gain>` knots joined with monotone cubic interpolation (Fritsch-Carlson / Butland Hermite spline, which transitions smoothly without overshooting between knots) in `ln(speed)` with flat tails.
- **Directional shaping:** optional sideways-only spline (`x_point`), independent per-direction boosts (`x_left_boost`, `x_right_boost`, `y_boost`, `y_up_boost`), and vertical decoupling (`y_follow`, `y_down_follow`).

The CLI retains its historical `finals-accel` command name so existing systemd units, scripts, and configs keep working without breaking changes, even though the proxy itself is game-agnostic.

### Core tool

| File | Role |
|---|---|
| [`accel-proxy.c`](accel-proxy.c) | Zero-dependency C `evdev` to `uinput` daemon (`--check`, `--print-curve`, `--gain-at`, `--directions-at`, `--pipe` offline simulation) |
| [`finals-accel`](finals-accel) | Control CLI: presets, `SIGUSR1` hot-reload, ruler/A4 DPI measurement, speed histograms, blind A/B tests, and adaptive drills |
| [`docs/index.html`](docs/index.html) / [`tracktest.html`](tracktest.html) | Standalone GitHub Pages and CLI-backed 3D Canvas aim benchmark + [`tracktest-path.js`](tracktest-path.js) target simulator |

### Optional utilities

| File | Role |
|---|---|
| [`aimmodel.py`](aimmodel.py) | Offline physical workspace & mousepad-lift Monte-Carlo model + A/B statistical power planner (stdlib-only) |
| [`cursor-guard.py`](cursor-guard.py) | Hyprland/XWayland multi-monitor pointer-escape guard (XFixes cursor visibility + lock-signature fallback) |
| [`game-sens`](game-sens) | Counts-per-360° measurement helper for matching sensitivity across games |
| [`atk-readout.py`](atk-readout.py) | Read-only HID DPI-stage reader for ATK/VXE 1K receivers (`OpenMouse-Project/mouse-protocol`) |
| [`design-sideways.py`](design-sideways.py) | Offline LP solver (NumPy/SciPy) for designing smooth sideways spline tables |
| [`e2e.py`](e2e.py) | Real kernel `/dev/uinput` round-trip verification harness (`python-evdev`) |

## Quick start

**Prerequisites:** Linux with `gcc`, Python 3.10+, `/dev/uinput`, and read access to your mouse's `evdev` node (Hyprland optional for `mode = auto`).

### 1. Build and run the offline test suite

```bash
make build
make test
```

No root privileges or physical mouse hardware are required to build or run `make test`.

### 2. Configure your mouse

Find your mouse's exact `evdev` name:

```bash
libinput list-devices | grep -E 'Device:|Kernel:'
```

Copy [`config.default`](config.default) to `~/.config/finals-mouse-accel/config`, set `device = <exact evdev name>`, and uncomment `# focus_class = steam_app_YOUR_APP_ID` with your target game's Wayland/XWayland window class (or set `mode = always` to run everywhere). Validate and inspect the curve without grabbing any device:

```bash
./accel-proxy --config ~/.config/finals-mouse-accel/config --check
./accel-proxy --config ~/.config/finals-mouse-accel/config --print-curve --dpi 1600
```

### 3. Install an unprivileged `udev` rule (recommended)

Avoid adding your user account to the `input` group: membership in `input` grants every process in your desktop session read access to `/dev/input/event*` keyboard devices, turning any untrusted app into a potential keylogger. Instead, tag only your specific mouse pointer node (`ENV{ID_INPUT_MOUSE}=="1"`) and `/dev/uinput` with `TAG+="uaccess"`, so `systemd-logind` grants scoped ACL access only to your active seat and leaves all keyboards unreadable.

Look up your mouse's USB vendor and product IDs via `lsusb` or `udevadm info`, edit [`udev/72-wayland-raw-accel.rules.example`](udev/72-wayland-raw-accel.rules.example), and install it:

```bash
sudo install -m 0644 udev/72-wayland-raw-accel.rules.example /etc/udev/rules.d/72-wayland-raw-accel.rules
sudo udevadm control --reload && sudo udevadm trigger --action=change --subsystem-match=input
```

### 4. Measure real DPI and enable the user service

```bash
make install
finals-accel measure --cm 29.7 --apply   # slide across an A4 sheet's long edge
finals-accel install                      # installs & enables systemd/finals-mouse-accel.service
```

Everyday CLI commands:

```bash
finals-accel status                       # service state, active window match, live stats
finals-accel curve                        # print active gain table
finals-accel preset sync                  # apply a built-in preset and hot-reload
finals-accel set motivity 1.45            # validate, save, and SIGUSR1 hot-reload
finals-accel off && finals-accel on       # stop or resume the user service
```

## Testing & verification

```bash
make build && make test
```

- Runs `python3 -m unittest discover -s tests -p 'test_*.py' -v` across the C proxy (`--pipe`, curve math, reload, mock Hyprland IPC), CLI, aim model, cursor guard, and HID parser.
- Browser page tests automatically run when `node` and `chromium`/`google-chrome` are present on `PATH` and skip cleanly otherwise.
- For real kernel-path verification against `/dev/uinput`, run `python3 e2e.py` (requires `python-evdev` and `/dev/uinput` write permission).

## Status & limits

- **Linux-only (`evdev` + `uinput`):** built and tested on Wayland/XWayland; not applicable to Windows or macOS.
- **Compositor integration:** automatic per-window switching (`mode = auto`) and `cursor-guard.py` use Hyprland's IPC socket. On other Wayland compositors, set `mode = always` or toggle the service via `finals-accel on|off`.
- **Game-agnostic core:** built-in CLI presets and recoil benchmark profiles started from competitive FPS tuning, and the CLI keeps its historical `finals-accel` name for backward compatibility. Set `device`, `dpi`, and `focus_class` (or `mode = always`) to use the proxy with any game.
- **Optional dependencies:** `accel-proxy.c`, `finals-accel`, `aimmodel.py`, `cursor-guard.py`, and `atk-readout.py` use only C/Python standard libraries. `design-sideways.py` requires `numpy` and `scipy`; `e2e.py` requires `python-evdev`.
- **HID DPI readout scope:** `atk-readout.py` is read-only and supports the OpenMouse ATK/VXE 1K protocol; for any other mouse, calibrate once with `finals-accel measure`.

## License

MIT: Copyright (c) 2026 Lennert Van Hoyweghen. See [LICENSE](LICENSE).

---

Part of [lennertvhoy.github.io](https://lennertvhoy.github.io/) · [Live 3D Aim Benchmark](https://lennertvhoy.github.io/wayland-raw-accel/)
