# wayland-raw-accel

Compare slow tracking with fast turns. Mouse acceleration raises sensitivity as your hand speeds up. A steady hand can still make small adjustments while a fast swipe turns you further.

**Try the [browser benchmark](https://lennertvhoy.github.io/wayland-raw-accel/)** with a mouse on Windows, macOS or Linux. A desktop browser with Pointer Lock captures your mouse for a round. Press Esc to release it. No account or driver installation is needed. On a phone you can inspect the curve and listen to the guide.

**For Linux players**, the optional proxy reads mouse events through the Linux event interface (`evdev`) and emits a virtual mouse through `uinput`. A game requesting raw input can then receive the adjusted movement on Wayland or XWayland. The project includes a command-line tool, an offline aim model and a multi-monitor cursor guard. [Check two curves offline](#quick-start) before giving the proxy access to your mouse.

## Why Wayland needs a sub-compositor proxy

Some games request unaccelerated movement from the Linux input library (`libinput`). They can bypass desktop settings even when your ordinary cursor accelerates. Wayland offers relative motion (`zwp_relative_pointer_v1`) and pointer locking (`zwp_pointer_constraints_v1`). XWayland also supports raw input. Locking a pointer alone does not guarantee raw movement.

External kernel drivers such as `leetmouse` can need rebuilding after kernel upgrades. They do not have the desktop’s window focus information. The C proxy runs in userspace and can follow focus on Hyprland.

`accel-proxy` runs as a zero-dependency C daemon directly below `libinput`:

- **Pointer-only grab (`EVIOCGRAB`):** grabs only the configured mouse pointer node, never keyboards or consumer-control interfaces on composite dongles.
- **Physical hand-speed curves (`cm/s`):** converts raw counts using measured mouse resolution in counts per inch (DPI) and carries sub-count fractional remainders across frames so zero motion is lost at low gains.
- **Fail-safe by design:** if `accel-proxy` exits or crashes, the kernel immediately releases the grab and destroys the virtual `uinput` clone, returning the physical mouse to its normal path.
- **Window-aware (`mode = auto`):** listens to Hyprland `activewindow>>` events so acceleration applies only while a matching `focus_class` is focused. The proxy leaves desktop motion unchanged.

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

Open the [live benchmark with audio](https://lennertvhoy.github.io/wayland-raw-accel/) or open [`docs/index.html`](docs/index.html) locally after cloning. The local [`tracktest.html`](tracktest.html) also supports `?standalone`. The five 20-second scenarios cover Close Tracking, Long-Range Tracking, Flicks, Recoil Control and Strafe Duel, with live horizontal and vertical error traces.

- **Match a pair.** Switch off system and driver acceleration to avoid doubling the effect. Set your mouse DPI and base sensitivity (centimetres per full turn). Use the same scenario and seed (path number) for A and B. Browser A stays flat. B simulates the `classic` curve. Ordinary pointer movement may still carry system scaling if the browser cannot provide unadjusted input. Keep the input mode fixed.
- **Check the trade-off.** Warm up, then alternate which setting goes first over three to five pairs. Compare time on target and large misses alongside frame timing. Repeat on another seed. If B gets to new targets faster in Flicks but loses precision in Close Tracking, choose for the task you play most. A single stuttering round tells you little.
- **Test blind on Linux.** The [local comparison](#blind-comparison-on-linux) uses the proxy and your saved settings for A. This is a different experiment from the flat browser baseline.

## Curve families & components

All curves evaluate physical hand speed (`cm/s`) with a time-weighted exponential moving average (`window_ms`). Choose `classic` for flat slow tracking with a capped speedup on fast turns, `sync` for a smooth S-curve around one anchor speed, or `table` for a custom shape.

- **`classic`:** flat `base` gain up to `offset_cm_s`, smooth zero-slope knee (`1 - exp(-x^2)`), saturating at `base * cap` (previewed live in the browser benchmark).
- **`sync`:** Raw Accel Synchronous curve pivoting around `sync_cm_s`, where `motivity` sets the maximum speedup/slowdown ratio around that anchor speed. The formula is `gain(v) = base * motivity ^ tanh(gamma * ln(v / sync_cm_s) / (2 * smooth))`.
- **`table`:** arbitrary `point = <cm/s> <gain>` knots joined with monotone cubic interpolation (Fritsch-Carlson / Butland Hermite spline, which transitions smoothly without overshooting between knots) in `ln(speed)` with flat tails.
- **Directional shaping:** optional sideways-only spline (`x_point`), independent per-direction boosts (`x_left_boost`, `x_right_boost`, `y_boost`, `y_up_boost`), and vertical decoupling (`y_follow`, `y_down_follow`).

The command-line interface (CLI) retains its historical `finals-accel` command name so existing systemd units, scripts, and configs keep working without breaking changes, even though the proxy itself is game-agnostic.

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

### 1. Build and run the offline test suite

On Linux you need Git, Make, GCC, Linux input headers and Python 3.10 or later. For example, on Ubuntu 24.04 or Debian 12, install the build tools if missing.

```bash
sudo apt install git build-essential linux-libc-dev python3
```

Start in a directory where you want the clone. The build, tests and tables need neither root nor mouse access.

```bash
git clone https://github.com/lennertvhoy/wayland-raw-accel.git
cd wayland-raw-accel
make build
make test
./accel-proxy --config config.default --check
./accel-proxy --config config.default --print-curve --dpi 1600
sed 's/^cap = 1[.]5$/cap = 1.8/' config.default | ./accel-proxy --config /dev/stdin --print-curve --dpi 1600
```

The second table changes just the maximum multiplier (`cap`) in a copy sent through the pipe. Both tables use an example resolution of 1600 DPI. Read the `gain` column as the multiplier applied to movement.

| Hand speed | A · cap 1.5 | B · cap 1.8 |
|---|---:|---:|
| 20 cm/s | 1.0000 | 1.0000 |
| 30 cm/s | 1.0000 | 1.0000 |
| 70 cm/s | 1.3161 | 1.5057 |

The default `classic` curve starts accelerating above 30 cm/s. A slow tracking drill might never reach the part that differs. Try fast turns as well. If the columns match at every speed, check the selected curve and parameter before playing. Changing `motivity` affects only `sync`. The browser starts with a different offset and ramp. To preview these Linux defaults there, set Offset to 30 and Accel ramp to 40.

### 2. Configure your mouse

The remaining steps are for live Linux use. They assume a Wayland session with systemd, a mouse, access to `/dev/uinput` and permission to read the mouse’s pointer event node. Hyprland is needed for automatic focus switching. Run the following in the same shell from the clone. Find the exact name on the `N: Name` line for the device with a mouse handler.

```bash
grep -E '^(N: Name|H: Handlers)' /proc/bus/input/devices
config="$HOME/.config/finals-mouse-accel/config"
mkdir -p "$(dirname "$config")"
test -e "$config" || cp config.default "$config"
```

Edit `~/.config/finals-mouse-accel/config` in your text editor. Replace `Example Gaming Mouse` with that exact name without the quotes. For the comparison below, keep the [default](config.default) classic settings. On Hyprland uncomment `focus_class` and replace the example with your game’s window class from `hyprctl activewindow`. On other compositors use `mode = always` to apply the curve everywhere while the proxy runs. Validate your file offline.

```bash
./accel-proxy --config "$config" --check
```

### 3. Install an unprivileged `udev` rule (recommended)

If you already have the required access, skip this step. Avoid joining the `input` group, which can expose keyboard events to every program running as you. On a system using systemd-logind, `uaccess` can grant the active user access to a specific pointer node. Access to `/dev/uinput` separately lets programs running as you create virtual input devices.

For a USB mouse, get the vendor and product IDs with `lsusb` (from `usbutils`) or `udevadm info` on its event node. Copy the [rule template](udev/72-wayland-raw-accel.rules.example) to a temporary file.

```bash
rule=$(mktemp)
cp udev/72-wayland-raw-accel.rules.example "$rule"
printf 'Edit %s\n' "$rule"
```

In the printed file, **uncomment the line beginning `# SUBSYSTEM==`** and replace `VVVV` and `MMMM` with the four lowercase hexadecimal digits for vendor and product respectively. Keep the `ID_INPUT_MOUSE` match. The template only covers the pointer. If the active user also needs write access to `/dev/uinput`, add this separate line.

```text
KERNEL=="uinput", SUBSYSTEM=="misc", TAG+="uaccess"
```

Check your edited rule and back up any existing rule at the destination before installing it. Reconnect the mouse after reloading the rules. If the system does not provide `/dev/uinput`, the live proxy cannot run.

```bash
sudo install -m 0644 "$rule" /etc/udev/rules.d/72-wayland-raw-accel.rules
sudo udevadm control --reload
sudo udevadm trigger --action=change --subsystem-match=input
sudo udevadm trigger --action=change --subsystem-match=misc --sysname-match=uinput
test -w /dev/uinput && echo "Virtual mouse access available"
```

### 4. Measure real DPI and enable the user service

Install the tools for your user, then measure the configured mouse across the long edge of an A4 sheet. Press Enter, slide 29.7 cm to the right without lifting, stop and press Enter again. Repeat when prompted. If the strokes disagree, repeat the measurement before continuing. A mouse without a configured DPI passes through unchanged.

```bash
make install
export PATH="$HOME/.local/bin:$PATH"
finals-accel measure --cm 29.7 --apply
```

### Blind comparison on Linux

With the calibrated mouse, verify the saved curve and print both tables again. This example assumes the default single `cap` line, `curve = classic`, base 1, offset 30 and ramp 40. Check for the gains above before running the blind test. The example DPI affects the counts column. The live test uses your saved calibration.

```bash
config="$HOME/.config/finals-mouse-accel/config"
./accel-proxy --config "$config" --print-curve --dpi 1600
sed 's/^cap = 1[.]5$/cap = 1.8/' "$config" | ./accel-proxy --config /dev/stdin --print-curve --dpi 1600
```

Start with system and driver acceleration off. The command starts a local server and can launch the proxy itself. Open the address it prints in a desktop browser and follow the calibration prompts. The proxy applies the test curve across the desktop during calibration and trials. Leave the configuration alone until the test finishes.

```bash
finals-accel tracktest --scenario close --b-set cap=1.8 --trials 12
```

After two warm-ups, the tool pairs 12 scored rounds on six paths. It hides the setting and reloads the proxy’s settings between rounds. The paths are random by default. The order is fixed, with each setting going first in three pairs. A uses the saved cap of 1.5 and B uses 1.8. Inspect the paired report in the terminal. Repeat with `--scenario flick` to check quick turns. If your hand never crosses the threshold, similar scores tell you little about the higher cap.

### Optional game service

```bash
finals-accel install
finals-accel status
```

The supplied user service watches for Steam launches of THE FINALS, Aimcademy, Borderlands 4 and Deadlock. Changing `focus_class` alone does not extend that list. For another game, with no other proxy running, run `./accel-proxy --config "$HOME/.config/finals-mouse-accel/config"` in the clone and stop it with Ctrl+C.

Everyday commands for the installed tools include the following.

```bash
finals-accel status                       # service state, active window match, live stats
finals-accel curve                        # print active gain table
finals-accel preset sync                  # switch to a different curve family
finals-accel set motivity 1.45            # adjust that sync curve and reload
finals-accel off && finals-accel on       # stop and restart the game watcher
```

## Testing & verification

```bash
make build && make test
```

- Runs `python3 -m unittest discover -s tests -p 'test_*.py' -v` across the C proxy (`--pipe`, curve math, reload, mock Hyprland IPC), CLI, aim model, cursor guard, and HID parser.
- Browser page tests automatically run when `node` and `chromium`/`google-chrome` are present on `PATH` and skip cleanly otherwise.
- For real kernel-path verification against `/dev/uinput`, run `python3 e2e.py` (requires `python-evdev` and `/dev/uinput` write permission).

## Status & limits

- **Linux proxy (`evdev` + `uinput`)**. The proxy has been tested on Wayland and XWayland. Only the standalone browser test runs on Windows and macOS.
- **Compositor integration:** automatic per-window switching (`mode = auto`) and `cursor-guard.py` use Hyprland's IPC socket. On other Wayland compositors, set `mode = always` while running the proxy. The game watcher still checks for supported launches.
- **Game-agnostic core:** built-in CLI presets and recoil benchmark profiles started from competitive FPS tuning, and the CLI keeps its historical `finals-accel` name for backward compatibility. Set `device`, `dpi`, and `focus_class` (or `mode = always`) to use the proxy with any game.
- **Optional dependencies:** `accel-proxy.c`, `finals-accel`, `aimmodel.py`, `cursor-guard.py`, and `atk-readout.py` use only C/Python standard libraries. `design-sideways.py` requires `numpy` and `scipy`. `e2e.py` requires `python-evdev`.
- **HID DPI readout scope:** `atk-readout.py` is read-only and supports the OpenMouse ATK/VXE 1K protocol; for any other mouse, calibrate once with `finals-accel measure`.

## License

MIT: Copyright (c) 2026 Lennert Van Hoyweghen. See [LICENSE](LICENSE).

---

Part of [lennertvhoy.github.io](https://lennertvhoy.github.io/) · [Live 3D Aim Benchmark](https://lennertvhoy.github.io/wayland-raw-accel/)
