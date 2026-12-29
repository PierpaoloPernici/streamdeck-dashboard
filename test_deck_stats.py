#!/usr/bin/env python3
"""Offline unit tests for deck_stats.py — no Stream Deck or hardware needed.

    .venv/bin/python test_deck_stats.py
"""

import builtins
import io
import os
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from pathlib import Path

import deck_stats as ds
import test_differential as td


def test_fmt_rate_and_uptime():
    assert set(ds.UNITS.values()) == {"B/s"}
    assert ds.fmt_rate(None) == "--"
    assert ds.fmt_rate(-1) == "--"
    assert ds.fmt_rate(0) == "0"
    assert ds.fmt_rate(420) == "420"
    assert ds.fmt_rate(45e3) == "45K"
    assert ds.fmt_rate(1.2e6) == "1.2M"
    assert ds.fmt_rate(1.5e9) == "1.5G"

    assert ds.fmt_uptime(None) is None
    assert ds.fmt_uptime(720) == "up 12m"
    assert ds.fmt_uptime(4 * 3600 + 7 * 60) == "up 4h 07m"
    assert ds.fmt_uptime(3 * 86400 + 4 * 3600 + 59) == "up 3d 04h"


def test_colors_and_crit_background():
    assert ds.key_color(None, 75, 90) == ds.COL_OFF
    assert ds.key_color(60, 75, 90) == ds.COL_OK
    assert ds.key_color(75, 75, 90) == ds.COL_WARN
    assert ds.key_color(90, 75, 90) == ds.COL_CRIT

    assert ds.load_color(None) == ds.COL_OFF
    assert ds.load_color(ds.CPU_COUNT * 0.5) == ds.COL_OK
    assert ds.load_color(ds.CPU_COUNT * 0.75) == ds.COL_WARN
    assert ds.load_color(ds.CPU_COUNT * 1.0) == ds.COL_CRIT

    assert ds.rail_color(None) == ds.COL_OFF
    assert ds.rail_color(12.0) == ds.COL_OK
    assert ds.rail_color(11.35) == ds.COL_WARN
    assert ds.rail_color(10.9) == ds.COL_CRIT
    assert ds.rail_color(13.1) == ds.COL_CRIT

    # Pixel (2, 20) is pure key background (below accent strip, left of value)
    for args, expected_bg in (
        (("LOAD", "loadpair", (ds.CPU_COUNT * 1.1, 0.5)), ds.COL_BG_CRIT),
        (("LOAD", "loadpair", (0.1, 0.1)), ds.COL_BG),
        (("12V", "v", 10.9), ds.COL_BG_CRIT),
        (("12V", "v", 13.1), ds.COL_BG_CRIT),
        (("12V", "v", 12.0), ds.COL_BG),
        (("TEMP", "temp", 95, 75, 90), ds.COL_BG_CRIT),
        (("CORE", "pct", 100, 90, 101), ds.COL_BG),
        (("TEMP", "temp", None, 75, 90), ds.COL_BG),
    ):
        img = ds.render_key(*args)
        try:
            assert img.getpixel((2, 20)) == expected_bg, (args, expected_bg)
        finally:
            img.close()

    tinted = ds.render_key("UTIL", "pct", 50, 60, 85, cell=(0, 0))
    try:
        assert tinted.getpixel((2, 20)) == ds._blend(
            ds.COL_BG, ds.CPU_ACCENT, ds.BG_TINT_ALPHA)
    finally:
        tinted.close()

    crit_tinted = ds.render_key("UTIL", "pct", 94, 60, 85, cell=(1, 0))
    try:
        assert crit_tinted.getpixel((2, 20)) == ds.COL_BG_CRIT
    finally:
        crit_tinted.close()

    rpm_img = ds.render_key("FAN", "rpm", 368)
    try:
        assert rpm_img.size == (ds.KEY_W, ds.KEY_H)
    finally:
        rpm_img.close()


def test_spark_points_flat_and_varying():
    x0, y0, x1, y1 = ds.SPARK_BOX
    flat = ds.spark_points([50.0, 50.0, 50.0, 50.0])
    assert len(flat) == 4
    mid_y = (y0 + y1) / 2.0
    assert all(abs(y - mid_y) < 1e-6 for _, y in flat)
    assert flat[0][0] == x0 and abs(flat[-1][0] - x1) < 1e-6

    varying = ds.spark_points([10.0, 20.0, 30.0])
    assert varying[0] == (x0, y1)
    assert varying[-1] == (x1, y0)
    assert all(x0 <= x <= x1 and y0 <= y <= y1 for x, y in varying)

    wobble = ds.spark_points([60.0, 61.0, 60.5], min_span=5.0)
    wobble_ys = [y for _, y in wobble]
    assert (max(wobble_ys) - min(wobble_ys)) < (y1 - y0) / 2.0

    zero_rates = ds.spark_points([0.0, 0.0, 0.0], min_span=1024.0, floor=0.0)
    assert all(abs(y - y1) < 1e-6 for _, y in zero_rates)


def test_env_num_validation():
    key = "_TEST_DECK_ENV_NUM"
    try:
        os.environ[key] = "2.5"
        assert ds._env_num(key, 1.5, low=0.1) == 2.5
        for bad in ("0", "-1", "nan", "inf", "-inf", "abc"):
            os.environ[key] = bad
            assert ds._env_num(key, 1.5, low=0.1) == 1.5, bad
        os.environ[key] = "150"
        assert ds._env_num(key, 70, int, low=0, high=100) == 70
        os.environ[key] = "-1"
        assert ds._env_num(key, 70, int, low=0, high=100) == 70
        os.environ[key] = "100"
        assert ds._env_num(key, 70, int, low=0, high=100) == 100
    finally:
        os.environ.pop(key, None)


def test_hwmon_attr_and_pwm_scaling():
    with tempfile.TemporaryDirectory() as td_name:
        root = Path(td_name)
        k10 = root / "k10"
        k10.mkdir()
        (k10 / "temp1_label").write_text("Tctl\n")
        (k10 / "temp3_label").write_text("Tccd1\n")
        (k10 / "temp4_label").write_text("Tccd2\n")
        assert ds.find_hwmon_attr(
            k10, "Tctl", "Tdie", "Package id 0", fallback="temp1_input"
        ) == "temp1_input"
        assert ds.find_hwmon_attr(k10, "Tccd1") == "temp3_input"
        assert ds.find_hwmon_attr(k10, "Tccd2") == "temp4_input"

        core = root / "core"
        core.mkdir()
        (core / "temp1_label").write_text("Package id 0\n")
        (core / "temp3_label").write_text("Core 1\n")
        assert ds.find_hwmon_attr(
            core, "Tctl", "Tdie", "Package id 0", fallback="temp1_input"
        ) == "temp1_input"
        assert ds.find_hwmon_attr(core, "Tccd1") is None
        assert ds.find_hwmon_attr(core, "Tccd2") is None

        psu = root / "psu"
        psu.mkdir()
        (psu / "pwm1").write_text("0\n")
        assert ds.hwmon_scaled(psu, "pwm1", 2.55) == 0.0
        (psu / "pwm1").write_text("69\n")
        assert abs(ds.hwmon_scaled(psu, "pwm1", 2.55) - (69 / 2.55)) < 1e-9
        (psu / "pwm1").write_text("255\n")
        assert abs(ds.hwmon_scaled(psu, "pwm1", 2.55) - 100.0) < 1e-9


def test_gpu_read_smi_parsing_and_errors():
    orig_run = subprocess.run
    try:
        subprocess.run = lambda *a, **kw: subprocess.CompletedProcess(
            a[0], 0, stdout="62, 85, [N/A], 310.5, 10240, 32607, 2500\n", stderr=""
        )
        g = ds.gpu_read_smi()
        assert g == {
            "temp": 62.0, "util": 85.0, "fan": None, "power": 310.5,
            "mem_used": 10240.0, "mem_total": 32607.0, "clk": 2.5,
        }, g

        subprocess.run = lambda *a, **kw: subprocess.CompletedProcess(
            a[0], 0,
            stdout="50, 10, 30, 50.0, 1000, 16000, 1800\n70, 90, 80, 200.0, 8000, 16000, 2400\n",
            stderr="",
        )
        g0 = ds.gpu_read_smi()
        assert g0["temp"] == 50.0 and g0["clk"] == 1.8

        for proc in (
            subprocess.CompletedProcess([], 1, stdout="", stderr="No devices"),
            subprocess.CompletedProcess([], 0, stdout="\n", stderr=""),
        ):
            subprocess.run = lambda *a, _p=proc, **kw: _p
            assert ds.gpu_read_smi() is None

        def missing(*a, **kw):
            raise FileNotFoundError("nvidia-smi")

        subprocess.run = missing
        assert ds.gpu_read_smi() is None
    finally:
        subprocess.run = orig_run


def test_gpu_backoff_and_recovery():
    app = ds.App()
    calls = 0
    ret_val = None
    orig_gpu_read = ds.gpu_read
    try:
        def fake_gpu_read():
            nonlocal calls
            calls += 1
            return ret_val

        ds.gpu_read = fake_gpu_read
        for i in range(ds.GPU_FAIL_LIMIT):
            assert app._read_gpu(10.0 + i * 1.5) is None
        assert calls == ds.GPU_FAIL_LIMIT
        assert app._read_gpu(10.0 + ds.GPU_FAIL_LIMIT * 1.5) is None
        assert calls == ds.GPU_FAIL_LIMIT
        ret_val = {"temp": 41.0}
        t_after = 10.0 + (ds.GPU_FAIL_LIMIT - 1) * 1.5 + ds.GPU_COOLDOWN_S
        assert app._read_gpu(t_after) == {"temp": 41.0}
        assert calls == ds.GPU_FAIL_LIMIT + 1
        assert app._gpu_fails == 0
    finally:
        ds.gpu_read = orig_gpu_read


def test_hwmon_reprobe_and_cache_invalidation():
    orig_corsair, orig_find = ds.CORSAIR, ds.find_hwmon
    try:
        with tempfile.TemporaryDirectory() as td_name:
            root = Path(td_name)
            old_psu = root / "hwmon9"
            old_psu.mkdir()
            (old_psu / "name").write_text("spd5118\n")
            new_psu = root / "hwmon12"
            new_psu.mkdir()
            (new_psu / "name").write_text("corsairpsu\n")

            ds.CORSAIR = old_psu
            probe_calls = 0
            found_psu = None

            def fake_find_hwmon(*names):
                nonlocal probe_calls
                probe_calls += 1
                return found_psu if "corsairpsu" in names else None

            ds.find_hwmon = fake_find_hwmon
            app = ds.App()
            for k in ("psu_vrm", "psu_fan_pct", "rail12"):
                app._slow_cache[k] = (90.0, 123)

            app._refresh_hwmons(100.0)
            assert probe_calls == 1 and "psu" in app._lost_hwmons
            app._refresh_hwmons(105.0)
            assert probe_calls == 1
            found_psu = new_psu
            app._refresh_hwmons(100.0 + ds.HWMON_REPROBE_S + 1.0)
            assert probe_calls == 2
            assert ds.CORSAIR == new_psu
            assert "psu" not in app._lost_hwmons
            for k in ("psu_vrm", "psu_fan_pct", "rail12"):
                assert k not in app._slow_cache
    finally:
        ds.CORSAIR, ds.find_hwmon = orig_corsair, orig_find


def test_cpu_pwr_rapl_and_fallback():
    orig_rapl, orig_range = ds.RAPL, ds.RAPL_RANGE
    try:
        with tempfile.TemporaryDirectory() as td_name:
            rf = Path(td_name) / "energy_uj"
            rf.write_text("9000000\n")
            ds.RAPL, ds.RAPL_RANGE = rf, 10000000
            app = ds.App()
            assert app.cpu_pwr({"t": 1.0, "psu_w": 300.0, "gpu": {"power": 100.0}}) is None
            rf.write_text("1500000\n")  # wrapped around 10_000_000 (+2_500_000 uJ)
            assert abs(app.cpu_pwr({"t": 2.0, "psu_w": 300.0, "gpu": {"power": 100.0}}) - 2.5) < 1e-9

        ds.RAPL = None
        app2 = ds.App()
        assert app2.cpu_pwr({"t": 1.0, "psu_w": 120.0, "gpu": {"power": 0.0}}) == 120.0
        assert app2.cpu_pwr({"t": 2.0, "psu_w": 80.0, "gpu": {"power": 100.0}}) == 0.0
        assert app2.cpu_pwr({"t": 3.0, "psu_w": None, "gpu": {"power": 100.0}}) is None
    finally:
        ds.RAPL, ds.RAPL_RANGE = orig_rapl, orig_range


def test_peak_window_and_rate():
    app = ds.App()
    assert app.peak("cpu", 50.0, 100.0) == 50.0
    assert isinstance(app.st["peaks"]["cpu"], deque)
    assert app.peak("cpu", 40.0, 100.0 + ds.PEAK_WINDOW + 1.0) == 40.0
    assert len(app.st["peaks"]["cpu"]) == 1

    assert app.rate("net_rx", 1000, 1.0) is None
    assert app.rate("net_rx", None, 2.0) is None
    assert app.rate("net_rx", 2500, 3.0) == 750.0
    assert app.rate("net_rx", 500, 4.0) is None
    assert app.rate("net_rx", 900, 5.0) == 400.0


def test_sample_lazy_and_slow_cache():
    orig = (
        ds.hwmon_value, ds.hwmon_scaled, ds._disk_usage, ds.gpu_read,
        ds._net_io, ds._disk_io, ds.App._cpu_clk, ds._loadavg,
        ds._core_max, ds.time.monotonic, ds.SLOW_SENSOR_SECONDS,
    )
    now_t = [100.0]
    fan_reads = 0
    slow_counts = {"nvme": 0, "vrm": 0, "pwm": 0, "12v": 0, "du": 0, "pwr": 0}
    try:
        ds.time.monotonic = lambda: now_t[0]
        ds.SLOW_SENSOR_SECONDS = 6.0

        def fake_hv(d, attr):
            nonlocal fan_reads
            if attr == "fan1_input":
                fan_reads += 1
                return 420
            return 0

        def fake_hs(d, attr, div):
            if d in ds.NVMES:
                slow_counts["nvme"] += 1
                return 35.0
            if attr == "power1_input":
                slow_counts["pwr"] += 1
                return 100.0
            if attr == "temp1_input" and d == ds.CORSAIR:
                slow_counts["vrm"] += 1
                return 40.0
            if attr == "pwm1":
                slow_counts["pwm"] += 1
                return 25.0
            if attr == "in1_input":
                slow_counts["12v"] += 1
                return 12.05
            return 50.0

        def fake_du():
            slow_counts["du"] += 1
            return 100e9, 200e9

        ds.hwmon_value = fake_hv
        ds.hwmon_scaled = fake_hs
        ds._disk_usage = fake_du
        ds.gpu_read = lambda: None
        ds._net_io = lambda: (1000, 2000)
        ds._disk_io = lambda: (3000, 4000)
        ds.App._cpu_clk = staticmethod(lambda: 4.5)
        ds._loadavg = lambda: [0.5, 0.4]
        ds._core_max = lambda: 20.0

        app = ds.App()
        s1 = app.sample()
        assert fan_reads == 0 and "psu_fan_rpm" not in s1.keys()
        assert s1.get("psu_fan_rpm") == 420 and fan_reads == 1
        assert s1["psu_fan_rpm"] == 420 and fan_reads == 1

        now_t[0] = 102.0
        app.sample()
        assert slow_counts["pwr"] == 2
        assert slow_counts["vrm"] == 1
        assert slow_counts["pwm"] == 1
        assert slow_counts["12v"] == 1
        assert slow_counts["du"] == 1
        assert slow_counts["nvme"] == len(ds.NVMES)

        now_t[0] = 106.5
        app.sample()
        assert slow_counts["pwr"] == 3
        assert slow_counts["vrm"] == 2
        assert slow_counts["pwm"] == 2
        assert slow_counts["12v"] == 2
        assert slow_counts["du"] == 2
        assert slow_counts["nvme"] == 2 * len(ds.NVMES)

        # ttl=0 always bypasses cache
        assert app._cached("vrm_zero", 106.5, 0.0, lambda: 1) == 1
        assert app._cached("vrm_zero", 106.5, 0.0, lambda: 2) == 2
    finally:
        (
            ds.hwmon_value, ds.hwmon_scaled, ds._disk_usage, ds.gpu_read,
            ds._net_io, ds._disk_io, ds.App._cpu_clk, ds._loadavg,
            ds._core_max, ds.time.monotonic, ds.SLOW_SENSOR_SECONDS,
        ) = orig


def test_net_io_physical_and_fallback():
    fake_net_dev = (
        "Inter-|   Receive |  Transmit\n"
        " face |bytes packets errs drop fifo frame compressed multicast|bytes packets errs drop fifo colls carrier compressed\n"
        "    lo: 9999 0 0 0 0 0 0 0 9999 0 0 0 0 0 0 0\n"
        "enp6s0: 1000 0 0 0 0 0 0 0 2000 0 0 0 0 0 0 0\n"
        "docker0: 500 0 0 0 0 0 0 0 500 0 0 0 0 0 0 0\n"
        "veth123: 500 0 0 0 0 0 0 0 500 0 0 0 0 0 0 0\n"
    )
    orig_open, orig_is_phys = builtins.open, ds._is_physical_iface
    try:
        builtins.open = lambda path, *a, **kw: (
            io.StringIO(fake_net_dev) if path == "/proc/net/dev" else orig_open(path, *a, **kw)
        )
        ds._is_physical_iface = lambda iface: iface == "enp6s0"
        assert ds._net_io() == (1000, 2000)

        ds._is_physical_iface = lambda iface: False
        assert ds._net_io() == (2000, 3000)

        def broken_open(path, *a, **kw):
            if path == "/proc/net/dev":
                raise OSError("proc unavailable")
            return orig_open(path, *a, **kw)

        builtins.open = broken_open
        assert ds._net_io() == (None, None)
    finally:
        builtins.open, ds._is_physical_iface = orig_open, orig_is_phys


def test_pick_deck():
    class MiniDeck:
        def key_layout(self):
            return (2, 3)

    class Mk2Deck:
        def key_layout(self):
            return (3, 5)

    class XLDeck:
        def key_layout(self):
            return (4, 8)

    xl = XLDeck()
    assert ds.pick_deck([MiniDeck(), Mk2Deck(), xl]) is xl
    assert ds.pick_deck([MiniDeck(), Mk2Deck()]) is None


def test_run_render_cache_and_sigterm():
    saved = (
        ds.WIDGETS, ds.UPDATE_SECONDS, ds.HISTORY_KEYS, ds.UNITS, ds.SUBS,
        ds._STOP, ds.App.sample, ds.render_key,
    )
    render_calls = 0
    try:
        real_rk = ds.render_key

        def counting_rk(*a, **kw):
            nonlocal render_calls
            render_calls += 1
            return real_rk(*a, **kw)

        ds.render_key = counting_rk
        val = [42.0]
        up = [3 * 86400 + 4 * 3600 + 10]
        widgets = [(row, col, f"K{row}{col}", "temp", lambda a, s: val[0], 75, 90)
                   for row in range(4) for col in range(ds.COLS)]
        widgets[0] = (0, 0, "TIME", "clock", lambda a, s: ("08:45", up[0]), 0, 0)
        ds.WIDGETS = widgets
        ds.HISTORY_KEYS = set()
        ds.UNITS = {}
        ds.SUBS = {}
        ds.UPDATE_SECONDS = 0.0
        ds._STOP = False

        ticks = [0]

        def fake_sample(self):
            ticks[0] += 1
            if ticks[0] == 2:
                up[0] += 15  # same minute -> clock spec unchanged
            if ticks[0] == 3:
                val[0] = 95.0  # value changed -> re-renders 31 temp keys
            if ticks[0] >= 5:
                ds._STOP = True
            return {}

        ds.App.sample = fake_sample
        deck = td.FakeDeck()
        ds.run(deck)
        assert render_calls == 63, render_calls

        render_calls = 0
        ticks[0] = 0
        ds._STOP = False
        ds.App.sample = lambda self: (
            ticks.__setitem__(0, ticks[0] + 1)
            or (setattr(ds, "_STOP", True) if ticks[0] >= 2 else None)
            or {}
        )
        ds.run(deck)
        assert render_calls == 32, render_calls
    finally:
        (
            ds.WIDGETS, ds.UPDATE_SECONDS, ds.HISTORY_KEYS, ds.UNITS, ds.SUBS,
            ds._STOP, ds.App.sample, ds.render_key,
        ) = saved

    ds._STOP = False
    ds._STOP_EVENT.clear()
    ds._graceful_sigterm(15, None)
    assert ds._STOP is True
    assert ds._STOP_EVENT.is_set()
    t0 = time.monotonic()
    assert ds._STOP_EVENT.wait(10.0) is True
    assert (time.monotonic() - t0) < 0.2
    ds._STOP = False
    ds._STOP_EVENT.clear()
    ds._WAKE_EVENT.clear()


def test_next_brightness_cycle():
    assert ds.next_brightness(100) == 70
    assert ds.next_brightness(70) == 25
    assert ds.next_brightness(25) == 0
    assert ds.next_brightness(0) == 100
    assert ds.next_brightness(80) == 70
    assert ds.next_brightness(50) == 25
    assert ds.next_brightness(10) == 0


def test_key_press_brightness_pause_and_wake():
    saved = (
        ds.WIDGETS, ds.UPDATE_SECONDS, ds.BRIGHTNESS, ds.HISTORY_KEYS,
        ds.UNITS, ds.SUBS, ds._STOP, ds.App.sample,
    )
    sample_calls = 0
    sample_evt = threading.Event()
    ds.APP.st["peaks"] = {"cpu": deque([(1.0, 99.0)]), "gpu": deque([(1.0, 88.0)])}
    ds.APP.st["rapl"] = 123456
    ds.APP.st["rapl_t"] = 10.0

    def wait_samples(target, timeout=1.0):
        deadline = time.monotonic() + timeout
        while sample_calls < target:
            rem = deadline - time.monotonic()
            assert rem > 0, f"timed out waiting for sample {target} (at {sample_calls})"
            sample_evt.clear()
            if sample_calls >= target:
                break
            sample_evt.wait(rem)

    try:
        ds.WIDGETS = [(row, col, f"K{row}{col}", "temp", lambda a, s: 42.0, 75, 90)
                      for row in range(4) for col in range(ds.COLS)]
        ds.HISTORY_KEYS = set()
        ds.UNITS = {}
        ds.SUBS = {}
        ds.UPDATE_SECONDS = 0.02
        ds.BRIGHTNESS = 70
        ds._STOP = False

        def fake_sample(self):
            nonlocal sample_calls
            sample_calls += 1
            sample_evt.set()
            return {}

        ds.App.sample = fake_sample
        deck = td.FakeDeck()
        t = threading.Thread(target=ds.run, args=(deck,), daemon=True)
        t.start()

        wait_samples(1)
        assert deck.brightness == 70

        # Reset CPU & GPU MAX peaks via key presses
        deck.press(ds.KEY_CPU_MAX)
        deck.press(ds.KEY_GPU_MAX)
        before = sample_calls
        wait_samples(before + 2)
        assert "cpu" not in ds.APP.st["peaks"]
        assert "gpu" not in ds.APP.st["peaks"]

        # Cycle brightness: 70 -> 25 -> 0 (paused)
        deck.press(ds.KEY_TIME)
        deadline = time.monotonic() + 1.0
        while deck.brightness != 25:
            assert time.monotonic() < deadline
            time.sleep(0.01)

        deck.press(ds.KEY_TIME)
        deadline = time.monotonic() + 1.0
        while deck.brightness != 0:
            assert time.monotonic() < deadline
            time.sleep(0.01)

        # Polling must pause while brightness == 0
        time.sleep(0.05)
        paused_calls = sample_calls
        time.sleep(0.10)
        assert sample_calls == paused_calls, (paused_calls, sample_calls)

        # Any key wakes from 0% -> 100%, resets baselines, and resumes polling
        deck.press(0)
        deadline = time.monotonic() + 1.0
        while deck.brightness != 100:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert ds.APP.st["rapl"] is None
        wait_samples(paused_calls + 1)

        # Pause again and verify SIGTERM wakes and exits promptly
        deck.press(ds.KEY_TIME)  # 100 -> 70
        deck.press(ds.KEY_TIME)  # 70 -> 25
        deck.press(ds.KEY_TIME)  # 25 -> 0
        deadline = time.monotonic() + 1.0
        while deck.brightness != 0:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        t0 = time.monotonic()
        ds._graceful_sigterm(15, None)
        t.join(timeout=1.0)
        assert not t.is_alive()
        assert (time.monotonic() - t0) < 0.5
        assert deck._key_callback is None
    finally:
        (
            ds.WIDGETS, ds.UPDATE_SECONDS, ds.BRIGHTNESS, ds.HISTORY_KEYS,
            ds.UNITS, ds.SUBS, ds._STOP, ds.App.sample,
        ) = saved
        ds._STOP = False
        ds._STOP_EVENT.clear()
        ds._WAKE_EVENT.clear()
        ds.APP.st["peaks"].clear()


def test_gpu_source_fallback_and_parking():
    t = [1000.0]
    now = lambda: t[0]  # noqa: E731
    logs = []

    class DeadNvml:
        def __init__(self):
            self.calls = 0

        def read(self):
            self.calls += 1
            raise ds.NvmlFatal("driver not loaded")

    def smi_ok():
        return {"temp": 42.0}

    src = ds.GpuSource(nvml=DeadNvml(), smi=smi_ok, log=logs.append, now=now)
    for _ in range(10):
        assert src.read() == {"temp": 42.0}
        t[0] += 1.5
    assert src.nvml.calls == ds.GPU_FAIL_LIMIT, src.nvml.calls
    assert src.spawns == 10
    assert logs and "NVML failed" in logs[0]

    t[0] += ds.GPU_COOLDOWN_S + 1   # cooldown expires -> one probe
    assert src.read() == {"temp": 42.0}
    assert src.nvml.calls == ds.GPU_FAIL_LIMIT + 1

    class BrokenSmi:
        def __init__(self):
            self.calls = 0

        def __call__(self):
            self.calls += 1
            raise FileNotFoundError("nvidia-smi: not found")

    t[0] = 1000.0
    src2 = ds.GpuSource(nvml=None, smi=BrokenSmi(), log=logs.append, now=now)
    for _ in range(10):
        assert src2.read() is None
        t[0] += 1.5
    assert src2.smi.calls == ds.GPU_FAIL_LIMIT, src2.smi.calls


def test_nvml_read_conversions_and_errors():
    def set_u(value, rc=0):
        def fn(*a):
            a[-1]._obj.value = value
            return rc
        return fn

    def set_util(*a):
        a[-1]._obj.gpu, a[-1]._obj.memory = 85, 40
        return 0

    def set_mem(*a):
        m = a[-1]._obj
        m.total, m.reserved, m.free, m.used = (
            32607 * 1024 ** 2, 438 * 1024 ** 2, 1000 * 1024 ** 2,
            10240 * 1024 ** 2)
        return 0

    class FakeLib:
        nvmlDeviceGetTemperature = staticmethod(set_u(62))
        nvmlDeviceGetUtilizationRates = staticmethod(set_util)
        nvmlDeviceGetFanSpeed = staticmethod(set_u(30))
        nvmlDeviceGetPowerUsage = staticmethod(set_u(310500))
        nvmlDeviceGetClockInfo = staticmethod(set_u(2500))
        nvmlDeviceGetMemoryInfo = staticmethod(set_u(0))

    n = ds.Nvml(0)
    n.handle, n.lib, n.mem_v2 = object(), FakeLib(), set_mem
    assert n.read() == {
        "temp": 62.0, "util": 85.0, "fan": 30.0, "power": 310.5,
        "mem_used": 10240.0, "mem_total": 32607.0, "clk": 2.5,
    }, n.read()
    # unsupported field -> None for that key only, not a crash
    n.lib.nvmlDeviceGetFanSpeed = staticmethod(set_u(0, ds.NVML_ERROR_NOT_SUPPORTED))
    assert n.read()["fan"] is None
    # fatal NVML error propagates so GpuSource can park the route
    n.lib.nvmlDeviceGetTemperature = staticmethod(set_u(0, 9))
    try:
        n.read()
    except ds.NvmlFatal:
        pass
    else:
        raise AssertionError("expected NvmlFatal")


def test_temppair_rendering():
    for args, expected_bg in (
        (("CCD", "temppair", (49.0, 46.0), 75, 90), ds.COL_BG),
        (("CCD", "temppair", (49.0, 92.0), 75, 90), ds.COL_BG_CRIT),
        (("CCD", "temppair", (92.0, 46.0), 75, 90), ds.COL_BG_CRIT),
        (("CCD", "temppair", (None, 46.0), 75, 90), ds.COL_BG),
        (("CCD", "temppair", (None, 92.0), 75, 90), ds.COL_BG_CRIT),
        (("CCD", "temppair", (100.0, 100.0), 75, 90), ds.COL_BG_CRIT),
        (("CCD", "temppair", (None, None), 75, 90), ds.COL_BG),
        (("CCD", "temppair", (49.0, None), 75, 90), ds.COL_BG),
        (("CCD", "temppair", (95.0, None), 75, 90), ds.COL_BG_CRIT),
    ):
        img = ds.render_key(*args)
        try:
            assert img.size == (ds.KEY_W, ds.KEY_H), (args, img.size)
            assert img.getpixel((2, 20)) == expected_bg, (args, expected_bg)
        finally:
            img.close()

    by_cell = {(w[0], w[1]): w for w in ds.WIDGETS}
    row, col, label, kind, getter, warn, crit = by_cell[(0, 6)]
    assert (row, col, label, kind, warn, crit) == (0, 6, "CCD", "temppair", 75, 90)
    assert getter(ds.APP, {"ccd1_temp": 49.0, "ccd2_temp": 46.0}) == (49.0, 46.0)
    assert getter(ds.APP, {"ccd1_temp": None, "ccd2_temp": 46.0}) == (None, 46.0)

    # Preview must include ccd2_temp and render cleanly offline.
    buf = io.StringIO()
    orig_stdout = sys.stdout
    try:
        sys.stdout = buf
        ds.preview()
    finally:
        sys.stdout = orig_stdout
    assert "(0,6) CCD    temppair -> (49.0, 46.0)" in buf.getvalue()


def main():
    checks = [
        test_fmt_rate_and_uptime,
        test_colors_and_crit_background,
        test_temppair_rendering,
        test_spark_points_flat_and_varying,
        test_env_num_validation,
        test_hwmon_attr_and_pwm_scaling,
        test_gpu_read_smi_parsing_and_errors,
        test_gpu_source_fallback_and_parking,
        test_nvml_read_conversions_and_errors,
        test_gpu_backoff_and_recovery,
        test_hwmon_reprobe_and_cache_invalidation,
        test_cpu_pwr_rapl_and_fallback,
        test_peak_window_and_rate,
        test_sample_lazy_and_slow_cache,
        test_net_io_physical_and_fallback,
        test_pick_deck,
        test_run_render_cache_and_sigterm,
        test_next_brightness_cycle,
        test_key_press_brightness_pause_and_wake,
    ]
    for check in checks:
        check()
        print(f"ok  {check.__name__}")
    print(f"\n{len(checks)} checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
