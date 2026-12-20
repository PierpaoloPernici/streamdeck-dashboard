# Performance & Benchmarks

[← Back to README](../README.md)

Measured with `benchmark.py` on the reference machine (MSI X870E, Ryzen 9, RTX
5090, Corsair PSU, Stream Deck XL): Python 3.14.8, Pillow 13.0.0, psutil 7.2.2,
40 timed iterations per phase and a 180 s soak of the systemd service. All
figures below are **per tick** (sample + render + encode + push) for an uncached
**full 32-key push** — what the loop pays when every sensor is read and every
key is repainted:

| Phase | median | p95 | share |
|---|--:|--:|--:|
| Sensor acquisition (sysfs + psutil, `nvidia-smi` excluded) | 27.0 ms | 27.3 | 39 % |
| `nvidia-smi` subprocess | 11.2 ms | 11.8 | 16 % |
| Rendering the 32 key images | 3.4 ms | 3.5 | 5 % |
| PIL → native key format ×32 | 1.0 ms | 1.0 | 1.5 % |
| Pushing 32 images to the deck (USB) | 25.7 ms | 121.4 | 38 % |
| **Total** | **68.5 ms** | | **4.6 % of the 1500 ms interval** |

The `p95` of the USB row is the **first** refresh after the device is opened
(libusb/HID warm-up); the remaining ticks stay near 26 ms. The encode row is
worth a note: one cold pass costs 5 ms, 200 warm passes give the 1.0 ms above —
a first-sample number is not a per-tick number.

Inside the 27 ms of uncached acquisition, the cost is hardware, not Python:

| Source | median |
|---|--:|
| 5 `corsairpsu` attributes | 12.0 ms — 2.0 ms each: every read is a USB control transfer to the PSU |
| 3 NVMe temperatures | 4.0 ms — one SMART log command per controller |
| cpufreq ×16, `/proc/diskstats`, per-thread `cpu_percent` | 0.06–0.08 ms each |
| psutil mem/swap, `/proc/net/dev`, `statvfs`, loadavg, k10temp, RAPL | 0.001–0.03 ms each |

## Differential refresh

Before changing anything, the frames were only **observed**: the device was
wrapped in a proxy that compares and times every write while the real loop
keeps sending all 32 of them. Over 199 ticks at 1.5 s on a working desktop:

| what the observation showed | |
|---|--:|
| frames identical to the one before | 67 % of all keys |
| — plain keys (23 of them) | 89 % identical |
| — keys carrying a sparkline (9) | 10 % identical |
| keys that actually move per tick | median 11, min 7, max 14 |
| cost of comparing 32 encoded frames | 0.026 ms per tick |

So most of the USB traffic is re-sending a picture the key already shows. The
dashboard now caches each key's render input specification (with `TIME` uptime
normalized to the minute) so unchanged keys skip both `render_key()` and JPEG
encoding, and `push_key()` compares the **encoded bytes** per key as a final
guard before writing to the device: comparing the picture rather than the sensor
value alone ensures that a sparkline advancing or a value crossing its warn
threshold always updates the key.

| measured with the device free, A/B in the same process | |
|---|--:|
| full 32-key push | 26.5–27.0 ms per tick |
| differential push | **4.1 ms** median, p95 5.9, max 26.1 |
| saving | **22.4 ms/tick — 85 % of the USB phase** |
| frames pushed per tick, end to end (120 s run) | median 11, p95 14, max 16 of 32 |
| USB per tick, same 120 s run | 11.1 ms median, against ~31 ms for a full push |

How much is saved depends on how busy the machine is: 5–6 keys move per tick on
an idle desktop, ~11 while it works, which is why the USB row is a range
(4–11 ms) and not one number. The first tick after a reconnect still pushes
all 32.

`.venv/bin/python test_differential.py` checks the parts that are easy to get
wrong and impossible to notice from the outside, with a fake deck: the first
tick paints 32, later ticks only what changed, a reconnect repaints everything,
a failed HID write leaves the frame owed, and crossing a warn/crit threshold
really does produce different bytes.

## Slow-sensor caching and lazy polling

On top of differential rendering/push, sensor polling was trimmed so slow-moving
hardware endpoints are not hit on every 1.5 s tick:

- **Lazy unused sensors (`Sample`)**: `psu_fan_rpm` (`fan1_input`) stays wired
  and readable on demand without paying a ~2 ms USB control transfer to the PSU
  every tick when no key displays RPM.
- **Slow-sensor TTL (`DECK_SLOW_SECONDS`, default `6.0` s)**: `nvme_temps`,
  `psu_vrm`, `psu_fan_pct`, `rail12`, and `statvfs("/")` are cached for 6 s
  (4 ticks), while fast/sparkline sensors (`psu_w`, CPU, GPU, memory, I/O)
  continue polling every tick.

| `benchmark.py --skip-deck --skip-soak` (Python 3.14.10) | median | p95 | notes |
|---|--:|--:|---|
| `sample() without nvidia-smi` (`DECK_SLOW_SECONDS=0`) | 34.0 ms | 35.0 ms | uncached full poll (3 NVMe SMART 13.0 ms, 4 Corsair PSU ~10 ms) |
| `sample() without nvidia-smi` (`DECK_SLOW_SECONDS=6.0`) | **3.0 ms** | 3.4 ms | cached tick (3 of 4 ticks; **~91 % lower**, ~10.8 ms amortized) |
| Corsair PSU USB transfers | 1.75 / tick | | down from 5 / tick (−65 %) |
| NVMe SMART commands | −75 % | | 1 poll every 4 ticks instead of every tick |

## Resources & soak

Resources, sampled from `/proc` every 2 s for 180 s while the service ran:

| | mean | median | p95 | max |
|---|--:|--:|--:|--:|
| RSS | 35.2 MB | 35.2 | 35.2 | 35.2 |
| CPU (one core) | 0.78 % | 0.50 | 1.50 | 1.50 |

No growth over the window (35.1 → 35.2 MB), threads 4 → 4, file descriptors
8 → 8. systemd's own accounting agrees: 9.98 s of CPU over 9 min 51 s, 41.9 MB
peak. The 32 cached frames (~220 KB) and the JPEG encoder buffers are already
inside these numbers; the CPU is a little lower than before the differential
refresh, which is the write traffic disappearing.

**These are latencies, not CPU time.** Most of the tick time is waiting on
devices — a subprocess, a PSU register, the HID endpoint — which is why the
process uses under 1 % of a core. A rewrite in a compiled language would shrink
the ~3–4.5 ms of PIL work, not the sensor reads and the USB push, so it buys
nothing measurable here. The same question was asked of `nvidia-smi` itself, and the answer changed:
the GPU is now read through NVML via `ctypes` (0.5 ms instead of 11–20 ms per
tick, no fork/exec), with `nvidia-smi` kept as the fallback route — a broken
NVML route is parked for 60 s after 3 failures and probed once, rather than
paid for on every tick. The trade-off is real: mapping `libnvidia-ml` pulls
the driver's state into the process and RSS jumps by ~25 MB (35 → 60 MB).
`DECK_GPU_BACKEND=smi` restores the subprocess-only route. See
`experiments/nvml_ab.py` for the A/B harness that measured both routes.

## Headroom & running benchmarks

Headroom at faster refresh rates, *theoretical* (the measured per-tick time
divided by the interval — the behaviour of the PSU and the USB endpoint at high
rates is not benchmarked). With differential refresh and `DECK_SLOW_SECONDS=6.0`,
a typical cached tick spends ~3.0 ms on sysfs/`psutil`, ~0.5 ms on the
NVML GPU read, and ~4–11 ms on differential render/USB (~20–34 ms total, ~2–3 %
occupancy at 1.5 s; uncached ticks every 6 s still sit around 50–65 ms):

| `DECK_UPDATE_SECONDS` | tick occupancy |
|---|--:|
| 1.5 (default) | 3–4 % |
| 1.0 | 5–6 % |
| 0.5 | 9–11 % |
| 0.25 | 19–23 % |

The default stays 1.5 s: for temperatures and system statistics it is already
faster than readable, and it leaves the bus and the PSU idle. Refreshing faster
also does **not** make the differential refresh cheaper — at 0.5 s the share of
unchanged frames measured the same 67 % as at 1.5 s.

```bash
.venv/bin/python benchmark.py --skip-deck        # sensors + render + soak, device untouched
.venv/bin/python test_deck_stats.py              # unit checks, no device needed
.venv/bin/python test_differential.py            # push path, no device needed
systemctl --user stop deck-stats                 # the USB phase needs the device
.venv/bin/python benchmark.py --skip-soak
systemctl --user start deck-stats
```

`--soak-pid auto` (default) reads the `MainPID` of the running service, so the
RSS/CPU numbers come from the real process and cost it nothing; `--iters` sets
the iteration count.
