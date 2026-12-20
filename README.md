# Deck Stats — Stream Deck 8×4 dashboard

![Deck Stats — Stream Deck XL dashboard](assets/streamdeck3d.jpeg)

> 3D render of the dashboard (shown values are simulated). [Open the current version preview](assets/deck-mockup.png) directly, or expand it below.

<details>
<summary>Preview of the current version (<code>deck_stats.py --preview</code>)</summary>

![Current version preview](assets/deck-mockup.png)

</details>

Standalone Linux system monitor for **Elgato Stream Deck XL** (32 keys =
4 rows × 8 columns). No Elgato host app or OpenDeck plugin required — plain
Python, `psutil`, `hwmon`/RAPL, and NVML (with `nvidia-smi` fallback), with differential rendering
and USB push.

## Layout

```
        0     1     2     3     4     5     6     7
CPU     UTIL  TEMP  MAX   CLK   PWR   LOAD  CCD1  CORE
GPU     UTIL  TEMP  MAX   CLK   PWR   FAN   VRAM  MEM
SYSTEM  TIME  NV1   NV2   NV3   DSK   SWAP  RAM   MEM
I/O+PSU DOWN  UP    READ  WRITE PSU   FAN   VRM   12V
```

Columns 0–4 of the CPU and GPU rows align vertically (`UTIL`, `TEMP`, `MAX`,
`CLK`, `PWR`), `PSU` sits beneath the `PWR` keys, and PSU `FAN` sits beneath
GPU `FAN`. Missing sensors render `--` instead of a fake `0`.

## Controls

- **`TIME`**: cycles brightness (`100 % → 70 % → 25 % → off`). While off
  (`0 %`), sensor polling and rendering pause completely; pressing **any key**
  wakes back to `100 %`.
- **CPU `MAX` / GPU `MAX`**: resets that key's rolling peak window immediately.

## Installation

```bash
# 1. Dependencies (no paths are hardcoded)
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 2. Permissions (Stream Deck udev rules + group-readable RAPL) — needs sudo
./install-udev.sh

# 3. Run manually
.venv/bin/python deck_stats.py

# 4. Or install the systemd user service (paths resolved at install time)
./install-service.sh
journalctl --user -u deck-stats -f
```

`install-service.sh` generates `~/.config/systemd/user/deck-stats.service` from
`deck-stats.service` (remove with `./install-service.sh --remove`) and enables
`loginctl enable-linger` so the dashboard survives SSH logout and starts at
boot on headless machines.

## Configuration

Override defaults in `~/.config/deck-stats.env` (loaded via `EnvironmentFile`
and preserved across `./install-service.sh` re-runs), via
`systemctl --user edit deck-stats`, or in your shell:

| Variable | Default | Meaning |
|---|---|---|
| `DECK_UPDATE_SECONDS` | `1.5` | refresh interval (s) |
| `DECK_SLOW_SECONDS` | `6.0` | cache interval (s) for slow sensors (NVMe, PSU VRM/fan/12V, disk free); `0` disables |
| `DECK_BRIGHTNESS` | `70` | initial deck brightness `0–100` |
| `DECK_PEAK_WINDOW` | `3600` | rolling horizon of the `MAX` keys (s) |
| `DECK_GPU_INDEX` | `0` | GPU index for NVML / `nvidia-smi -i` |
| `DECK_GPU_BACKEND` | `auto` | `auto` (NVML, `nvidia-smi` fallback), `nvml`, or `smi` (subprocess only) |
| `DECK_GPU_POWER_MAX` | `550` | GPU board power limit (W); warn at 65 %, crit at 90 % |
| `DECK_PSU_POWER_MAX` | `650` | PSU rated output (W); warn at 70 %, crit at 92 % |

## Adapting to your hardware

The default layout targets a high-end AMD + NVIDIA + Corsair PSU desktop, but
includes [AGENTS.md](AGENTS.md) with a read-only hardware probe and adaptation
playbook for AI coding assistants (Intel CPUs, AMD/Intel GPUs, systems without
a Corsair PSU, non-XL Stream Decks, or distro udev groups). After cloning, ask
your agent:

> Read `AGENTS.md`, run the read-only hardware check on this machine, and tell
> me what works as-is vs what should be adapted before changing anything.

## Utilities

```bash
.venv/bin/python deck_stats.py --preview   # render 8×4 preview to /tmp/deck_preview
.venv/bin/python benchmark.py --help       # per-tick latency & soak breakdown
.venv/bin/python test_deck_stats.py        # offline unit checks (16 tests)
.venv/bin/python test_differential.py      # offline differential push checks (7 tests)
journalctl --user -u deck-stats -f         # live service logs
```

## Documentation

- [Design, graphic rules & data sources](docs/design-and-sensors.md) — key typography, color thresholds, sparkline/bar rules, sensor mapping, and implementation notes
- [Performance & benchmarks](docs/performance.md) — ~3.0 ms cached sysfs/psutil acquisition, differential USB push (−85 % USB time), resource soak, and headroom
- [Related projects](docs/related-projects.md) — comparison with other standalone monitors and OpenDeck/Elgato plugins
- [Hardware discovery guide for AI agents](AGENTS.md) — probe checklist and adaptation playbook

## License

MIT — see [LICENSE](LICENSE).
