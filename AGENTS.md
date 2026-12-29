# AGENTS.md — Hardware Discovery & Adaptation Guide

This repository implements a standalone Linux system monitor for **Elgato Stream Deck XL** (`deck_stats.py`). The default layout and thresholds were tuned on one reference desktop (MSI X870E, AMD Ryzen 9, NVIDIA RTX 5090, Corsair PSU, 3 NVMe drives). When a user clones this repository on a different machine, follow this workflow to probe the host hardware first and adapt configuration or code cleanly.

---

## Architecture & Guardrails

- **Single-file app**: all sensor acquisition, rendering, and HID push logic lives in `deck_stats.py`.
- **Validated grid**: `WIDGETS` must cover the `ROWS x COLS` (default `4 x 8`) grid exactly once; `HISTORY_KEYS`, `UNITS`, and `SUBS` must only reference valid `(row, col)` cells (`_check_layout()` enforces this at import time).
- **Env-first rule**: prefer `~/.config/deck-stats.env` (loaded via `EnvironmentFile=-%h/.config/deck-stats.env` in `deck-stats.service`) for numeric/threshold tuning (`DECK_UPDATE_SECONDS`, `DECK_SLOW_SECONDS`, `DECK_BRIGHTNESS`, `DECK_PEAK_WINDOW`, `DECK_GPU_INDEX`, `DECK_GPU_POWER_MAX`, `DECK_PSU_POWER_MAX`) before editing Python code.
- **Polling discipline**:
  - Keep unused sensors lazy inside `Sample(..., lazy={...})` so they are not polled every tick.
  - Cache slow hardware endpoints (NVMe SMART, PSU non-power attributes, `statvfs`) via `App._cached(..., SLOW_SENSOR_SECONDS)` instead of polling them on every tick.
  - Let `run()`'s pre-render `spec` cache and `push_key()` skip unchanged keys.
- **No hardcoded paths**: `install-service.sh` substitutes `@REPO@` and `@PYTHON@` into `deck-stats.service`. Never commit absolute user paths.
- **Offline tests**: keep `test_deck_stats.py` and `test_differential.py` 100% offline (mock hardware/sysfs/subprocess in tests).
- **Docs & assets in sync**: before committing any layout, visual, sensor, or test change, regenerate the preview (`deck_stats.py --preview`), update `assets/deck-mockup.png` when visuals change, and keep `README.md`, `docs/`, and `AGENTS.md` aligned.

---

## Step 1 — Read-Only Hardware Discovery

Run this read-only probe first to inspect what is available on the host before proposing any edits:

```bash
echo "=== Stream Deck ==="
lsusb -d 0fd9: || echo "No Elgato Stream Deck detected on USB"

echo "=== CPU & Memory ==="
lscpu | grep -E 'Model name|Vendor ID|CPU\(s\):' || true
free -h

echo "=== hwmon sensors ==="
for h in /sys/class/hwmon/hwmon*; do
    [ -e "$h/name" ] || continue
    dev="$(basename "$(readlink -f "$h/device" 2>/dev/null)" 2>/dev/null || true)"
    echo "[$h] name=$(cat "$h/name" 2>/dev/null) device=$dev"
    for f in "$h"/*_label "$h"/temp*_input "$h"/fan*_input "$h"/pwm[0-9] "$h"/power*_input "$h"/in*_input; do
        [ -e "$f" ] || continue
        echo "  $(basename "$f"): $(cat "$f" 2>/dev/null || echo unreadable)"
    done
done

echo "=== RAPL powercap ==="
for d in /sys/class/powercap/intel-rapl:*; do
    [ -e "$d/energy_uj" ] || continue
    echo "$d name=$(cat "$d/name" 2>/dev/null) perms=$(ls -l "$d/energy_uj")"
done

echo "=== GPU ==="
if command -v nvidia-smi >/dev/null 2>&1; then
    nvidia-smi -L || true
    nvidia-smi --query-gpu=index,name,power.limit,memory.total,fan.speed --format=csv,noheader || true
else
    echo "nvidia-smi not found; DRM devices:"
    for card in /sys/class/drm/card[0-9]*/device; do
        [ -e "$card/vendor" ] || continue
        echo "  $card vendor=$(cat "$card/vendor") driver=$(basename "$(readlink -f "$card/driver")" 2>/dev/null)"
    done
fi

echo "=== Storage & Filesystems ==="
df -h / /home 2>/dev/null | uniq || df -h /
lsblk -d -o NAME,TYPE,MODEL,SIZE

echo "=== Network, Groups & Fonts ==="
for i in /sys/class/net/*; do
    echo "  $(basename "$i"): physical=$([ -e "$i/device" ] && echo yes || echo no)"
done
echo "groups: $(id -nG)"
find /usr/share/fonts /usr/local/share/fonts /Library/Fonts -name 'DejaVuSans*Bold.ttf' 2>/dev/null || true
```

---

## Step 2 — Present Findings & Ask Before Editing

Before editing any file or running `sudo ./install-udev.sh`, summarize your findings to the user in a concise table:

1. **Works out-of-the-box**: metrics backed by matching sensors found on the host.
2. **Will show `--` as-is**: metrics whose expected hardware is absent (e.g., `corsairpsu`, `Tccd1` on Intel, fewer than 3 NVMe drives, non-NVIDIA GPU).
3. **Discovered alternatives**: any available motherboard `hwmon` (`nct6775`, `it87`, `asus-ec-sensors`), liquid cooler (`liquidctl` / kernel `hwmon`), `drivetemp` SATA drives, `amdgpu`/`i915`/`xe` DRM/hwmon nodes, or extra mount points.
4. **Proposed plan**: clearly separate `~/.config/deck-stats.env` overrides from any requested `deck_stats.py` or `install-udev.sh` edits, and wait for confirmation.

---

## Step 3 — Hardware-to-Code Adaptation Playbook

| Probe finding | What to adapt |
|---|---|
| Different GPU TDP, PSU wattage, brightness, or multi-GPU index | Set `DECK_GPU_POWER_MAX`, `DECK_PSU_POWER_MAX`, `DECK_BRIGHTNESS`, `DECK_GPU_INDEX` in `~/.config/deck-stats.env` (no code edit needed). |
| No `corsairpsu` PSU (`hwmon` missing) | Row 3 cols `4–7` (`PSU`, `FAN`, `VRM`, `12V`) show `--`. Repurpose them in `WIDGETS`, `ACCENTS`, `HISTORY_KEYS`, `SUBS` using motherboard `hwmon` (fans, chipset/VRM temp, VCore), AIO temp, or extra disk/network/mount keys. |
| Intel CPU (`coretemp`, no `Tccd1`) | `CCD` `(0, 6)` intentionally renders `--` (`CCD1_TEMP_ATTR` and `CCD2_TEMP_ATTR` are `None`). Keep `--` or replace `(0, 6)` in `WIDGETS` (e.g. CPU fan RPM, package power, or `Core 0` temp). |
| Fewer or more than 3 NVMe drives, or SATA drives | Adjust `(2, 1..3)` in `WIDGETS` (or load `drivetemp` kernel module and add `find_hwmons("drivetemp")` for SATA temperatures). Keep one fixed slot per drive so missing readings never shift neighboring labels. |
| AMD GPU (`amdgpu`) or Intel GPU (`i915` / `xe`) | Replace/extend `gpu_read()` in `deck_stats.py` using sysfs/hwmon (`/sys/class/drm/cardN/device/gpu_busy_percent`, `mem_info_vram_used`, `mem_info_vram_total`, and `amdgpu` hwmon `temp1_input`, `power1_average`/`power1_input`, `fan1_input`, `freq1_input`), returning the exact same dict schema (`temp`, `util`, `fan`, `power`, `mem_used` in MiB, `mem_total` in MiB, `clk` in GHz). Zero subprocess overhead. |
| Non-XL Stream Deck (e.g. MK.2 `3x5` 72×72, Mini `2x3` 80×80) | Update `ROWS`, `COLS`, `KEY_W`, `KEY_H`, `VALUE_MAX_W`, `LABEL_XY`/`UNIT_XY`/`BAR_BOX`/`SPARK_BOX`/`SUB_CY`, `WIDGETS`, `_accent_map()`, `HISTORY_KEYS`, `UNITS`, `SUBS`, `KEY_TIME`, `KEY_CPU_MAX`, `KEY_GPU_MAX`, and `_check_layout()`. `pick_deck()` already checks `(ROWS, COLS)`. |
| User is not in group `users` (common on Ubuntu/Debian/Fedora) | Either add the user (`sudo usermod -aG users "$USER"` + re-login) or change `GROUP=` in `install-udev.sh` to an existing group the user belongs to (e.g. `plugdev` or `video`). |
| Separate `/home` or data mount to monitor | Adjust `_disk_usage(path=...)` in `deck_stats.py` and `SUBS[(2, 4)]` (or add a second disk-usage key). |
| Missing `DejaVuSansCondensed-Bold.ttf` | Recommend installing the distro package (`ttf-dejavu` / `fonts-dejavu-core` / `dejavu-sans-fonts`) or add its directory to `_FONT_DIRS`. |

---

## Step 4 — Mandatory Verification

After making any code changes:

1. **Run offline unit and differential tests** (update or add tests in `test_deck_stats.py` for any new sensor parser or layout change):
   ```bash
   .venv/bin/python test_deck_stats.py
   .venv/bin/python test_differential.py
   ```
2. **Render and inspect the offline preview**:
   ```bash
   .venv/bin/python deck_stats.py --preview
   ```
   Check `/tmp/deck_preview/deck_mockup.png` to confirm no text clipping, collisions, or broken layouts. When layout or visuals change, copy it to `assets/deck-mockup.png` and sync `README.md` / `docs/` before committing.
3. **Check polling overhead**:
   ```bash
   .venv/bin/python benchmark.py --skip-deck --skip-soak --iters 15
   ```
   Verify `sample() without nvidia-smi` and total tick budget stay low (cache slow sysfs/USB/SMART attributes under `SLOW_SENSOR_SECONDS`).
4. **Apply on the live machine (only after user confirmation)**:
   ```bash
   ./install-udev.sh        # if udev/RAPL permissions are not installed yet
   ./install-service.sh     # installs/refreshes user unit + linger
   systemctl --user restart deck-stats
   journalctl --user -u deck-stats -n 20 --no-pager
   ```
