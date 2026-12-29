# Design, Graphic Rules & Data Sources

[← Back to README](../README.md)

## Graphic rules

- 4–6 char label on top, small; large centered value
- Value typeset in DejaVu Sans **Condensed** Bold when the distro ships it
  (plain Bold otherwise), so 5-character values such as `28.3G` or `412W`
  still render cleanly at arm's length
- Unit suffixes (`%`, `W`, `G`, `K`, `M`) sit baseline-aligned at ~66 % of the
  digit size and slightly muted so numbers pop; `°` stays at cap height
- A separate unit sits in the top-right corner only where the value carries none
  of its own — the rates: `DOWN` `UP` `READ` `WRITE` show `B/s`. If the label
  plus the unit would not fit, the unit is dropped for that key only
- `LOAD` shows the 1 min average large, with the 5 min one as a small second line
- `CCD` shows `Tccd1` and `Tccd2` as two rows (`C1` / `C2`) with independent
  threshold colors (and the critical background tint if either reaches `crit`),
  falling back to a single centered temperature on single-CCD CPUs or `--` when
  neither is available
- `TIME` shows the clock large, with the uptime underneath: `up 3d 04h`,
  `up 4h 07m`, `up 12m`. Uptime comes from `psutil.boot_time()`, so it also
  covers suspend time (a `time.monotonic()` uptime would not)
- `MEM` (GPU), `MEM` (RAM) and `DSK` show the total as a small second line:
  `28.3G` over `/32G`, `842G` over `/1.8T` (`>= 100G` omits decimals, totals
  `>= 1024G` format in TB). A missing total means no line, never a fake one
- `DSK` is the free space on `/` — what a normal user can still write, not
  counting the reserve the root filesystem keeps for itself
- Antialiased pill progress bar **only** on `UTIL`, `CORE`, `VRAM`, `RAM`,
  `SWAP` and `FAN` % (with a matching dark-red track when in critical state)
- **Sparkline** (last 40 samples, ~1 min at 1.5 s) rendered 2× supersampled with
  a soft area fill and current-value dot in the bottom zone of the keys that
  would otherwise leave it empty: CPU/GPU `TEMP`, CPU/GPU `PWR`, `PSU`, `DOWN`,
  `UP`, `READ`, `WRITE`. The bottom zone holds exactly one thing, in priority
  order: bar → sub-line → sparkline. The line is scaled min-max over the window
  with per-kind minimum spans so small noise stays calm, `0`-anchored for rate
  sparklines, and drawn in the key's current color (neutral gray for
  white-valued keys)
- A 4 px accent strip (3 px solid + 1 px fade) on the top edge of every key
  marks its group: blue = CPU row, violet = GPU row, cyan = SYSTEM row, gray =
  `TIME` (a clock, not a system metric) and the I/O keys, pink = the
  power-supply half of row 3. Non-critical keys also receive a subtle background
  tint (and matching bar track) blended from their group accent
  (`BG_TINT_ALPHA`), while critical keys still switch to solid dark red
  (`COL_BG_CRIT`). These hues are outside the green/amber/red family on purpose,
  which is reserved for status
- `UTIL` is the average load across all threads; `CORE` is the busiest single
  logical CPU. On a wide CPU the two tell different stories: 3 % average can
  still mean one thread pinned at 100 %. `CORE` is amber from 90 %, and
  deliberately **never red**: one saturated thread is normal, not an alarm
- Temperatures: green normal → yellow → red
- `LOAD` has no absolute warning level: it is normalised by core count, yellow
  from 70 % of the cores, red from 100 %. The 5 min average stays a gray sub-line
- `12V` displays 1 decimal (`12.1V`) and is colored by the deviation from
  12.00 V: yellow from 5 %, red from 8 %
- `SWAP` is yellow from 50 % and red from 80 % — in use at all is the signal,
  saturating it is the alarm
- Any key that reaches its critical threshold (`COL_CRIT`) also gets a dark red
  background tint, red accent strip, and subtle red inner border so the alarm
  survives the distance
- `--` = sensor unavailable at that moment (never a placeholder `0`)

## Data sources

| Group | Sources |
|---|---|
| CPU | `psutil.cpu_percent` (UTIL average, CORE busiest thread), `/proc/loadavg` (LOAD, 1 and 5 min), `k10temp` or `coretemp` hwmon (TEMP, CCD1/CCD2), RAPL (PWR), cpufreq (max core CLK) |
| GPU | NVML via `ctypes` (util, temp, VRAM, power, fan, clock); `nvidia-smi` fallback |
| SYSTEM | RAM/swap (`psutil.virtual_memory`, `psutil.swap_memory`), NVMe hwmon temperatures (NV1–NV3), `os.statvfs("/")` (DSK: free space) |
| I/O | `/proc/net/dev` (DOWN, UP — physical NICs preferred), `/proc/diskstats` (READ, WRITE) |
| PSU | `corsairpsu` hwmon *(optional: power, VRM, fan, 12 V rail)* |
| Clock | local time, `psutil.boot_time()` (uptime, suspend-aware) |

Everything is auto-detected: the CPU temperature chip, the RAPL package
domain, the NVMe drives and the PSU are looked up at startup and reported on
the first log line (`Sensors: {...}`). Missing sensors simply render `--`.

## Implementation notes

- Fixed-rate loop: the interval is measured with `time.monotonic()`, so slow
  ticks do not accumulate drift. The GPU read costs ~0.5 ms via NVML (measured,
  see [Performance & Benchmarks](performance.md)); `nvidia-smi` is only the
  fallback route, so no subprocess is spawned per tick.
- `CLK` is the highest current core clock across all cores (`scaling_cur_freq`),
  not `cpu0`: the sampler's own core is a poor proxy for boost.
- `MAX` is a rolling peak over `DECK_PEAK_WINDOW`, not an all-time maximum, so
  an old spike does not pin the key forever. Pressing CPU `MAX` or GPU `MAX`
  clears that key's peak immediately.
- Rates (DOWN/UP/READ/WRITE) start from the second tick (the first one samples
  the baseline). Network I/O prefers physical interfaces (`/sys/class/net/<if>/device`)
  when present to avoid double-counting virtual bridges/VPN/container interfaces.
- Disk I/O counts whole block devices only: partitions are reported by
  `/proc/diskstats` with overlapping counters and would double the rate.
- `NV1`–`NV3` follow controller order (`nvme0`, `nvme1`, `nvme2`), not `hwmonN`
  numbering: the latter is assigned at probe time and can change between boots,
  which would silently swap the drive behind a label. Extra drives are reported
  on the startup log line (`Sensors: {...}`); SATA disks expose no temperature
  unless the `drivetemp` module is loaded (they are not read yet).
- `nvme_temps` keeps one slot per controller, `None` when a drive is not
  reporting. Dropping unavailable readings from the list would shift the later
  drives onto the previous labels and show a temperature for the wrong disk;
  with a fixed slot the silent drive shows `--` and the others stay put.
- Unused sensors (such as `psu_fan_rpm` / `fan1_input`) are wrapped in a lazy
  `Sample` reader so they stay wired in code without being polled every tick.
- In the GPU row, a field the driver cannot read (NVML `NOT_SUPPORTED` /
  `nvidia-smi` `[N/A]`) is a missing value, not a read failure: that key shows
  `--`, the rest of the row stays live and nothing is logged every tick. Only
  a read that genuinely failed (NVML fatal error, timeout, missing binary,
  short CSV row) blanks the whole GPU block; each route backs off for 60 s
  after 3 consecutive failures and is then probed once.
- Each key checks its render input `spec` first (skipping PIL rendering and
  JPEG encoding when unchanged), and `push_key()` compares the **encoded bytes**
  with the frame currently on the key. The caches belong to one connection cycle
  and start empty, so after an unplug or an error all 32 keys are re-sent. A
  write that fails leaves the frame owed, so the next tick tries it again.
- If the deck is unplugged the script reconnects automatically; if a `hwmon`
  device resets and changes index, `App` re-probes it automatically. On exit
  (Ctrl-C or SIGTERM from systemd) it blanks the keys instead of leaving stale
  numbers lit.
- If RAPL still gives "Permission denied" (`-r--------`), re-run
  `./install-udev.sh` (and verify your user is in group `users`).

## Reference setup and known adaptations

Measurements were tuned on one machine (MSI X870E + Ryzen 9 + RTX 5090,
Corsair PSU); other hardware works, some keys fall back:

| Key | Intended | Fallback when unavailable |
|---|---|---|
| CPU PWR | RAPL package power | **PSU total − GPU** (rest of the system) if the counter is unreadable |
| PSU FAN | motherboard fan | no fan sensor on the MSI board → uses the PSU fan (pwm %) |
| PSU 12V | vcore | vcore not exposed → **PSU 12V rail** |
| GPU MAX | hotspot | hotspot not exposed by `nvidia-smi` → rolling peak of GPU temp |

See [AGENTS.md](../AGENTS.md) if you want an AI coding assistant to probe your
hardware and adapt the dashboard automatically.
