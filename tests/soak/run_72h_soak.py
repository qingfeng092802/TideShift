# -*- coding: utf-8 -*-
"""72h Soak 长稳压测脚本（串联 HIL + SunSpec + EdgeRuntime + 周期性 MPCRunner）。

用法：
- 真实 72h：python tests/soak/run_72h_soak.py --duration-s 259200
- 快速 CI 冒烟：python tests/soak/run_72h_soak.py --fast-ci
"""
from __future__ import annotations

import argparse
import gc
import json
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from edge.main import EdgeRuntime  # noqa: E402
from simulators.hil_bess_modbus import HILBessModbusSimulator  # noqa: E402
from src.adapters.sunspec_modbus import SunSpecModbusAdapter  # noqa: E402
from src.engine.mpc_runner import MPCConfig, MPCRunner, TelemetrySnapshot  # noqa: E402
from src.utils.config import CONFIG  # noqa: E402


def _rss_mb() -> float:
    """读取当前进程真实 RSS（MB）；绝不使用 tracemalloc 伪值或 0.0 MB。"""
    import os

    try:
        import psutil

        return float(psutil.Process(os.getpid()).memory_info().rss) / 1048576.0
    except ImportError:
        pass

    statm = Path("/proc/self/statm")
    if statm.exists():
        parts = statm.read_text(encoding="ascii").split()
        if len(parts) >= 2:
            return float(int(parts[1]) * os.sysconf("SC_PAGE_SIZE")) / 1048576.0

    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class _ProcessMemoryCounters(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        psapi.GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(_ProcessMemoryCounters),
            wintypes.DWORD,
        ]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        counters = _ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(counters)
        if psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
            return float(counters.WorkingSetSize) / 1048576.0

    try:
        import resource

        raw = float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        return raw / 1048576.0 if sys.platform == "darwin" else raw / 1024.0
    except ImportError as exc:
        raise RuntimeError("无法获取真实进程 RSS（psutil、/proc/self/statm、Win32 API 与 resource 均不可用）") from exc


def run_soak(
    *,
    ticks: Optional[int] = None,
    duration_s: float = 259200.0,
    realtime: bool = False,
    mpc_every_ticks: int = 15,
    warmup_ticks: int = 10,
) -> Dict[str, object]:
    """执行长稳闭环压测并返回门禁指标字典。"""
    sim = HILBessModbusSimulator(rated_power_kw=1000.0, capacity_kwh=2000.0, initial_soc=0.55)
    adapter = SunSpecModbusAdapter(sim, write_enabled=True, revert_timeout_s=60)
    runtime = EdgeRuntime(adapter, control_mode="auto", env_enabled=True, watchdog_timeout_s=5.0)
    mpc = MPCRunner(CONFIG, MPCConfig(horizon_steps=8, mode="shadow"))

    prices = np.array([0.30, 0.35, 0.70, 1.10, 1.20, 0.80, 0.50, 0.30], dtype=float)
    ambients = np.full(8, 28.0, dtype=float)
    loads = np.full(8, 1200.0, dtype=float)

    # 预热以消除首拍模型发现与求解器一次性初始化对前半程延迟的偏置
    for _ in range(max(0, int(warmup_ticks))):
        runtime.run_cycle(p_load_kw=1200.0, allowed_charge_kw=1000.0, allowed_discharge_kw=1000.0, l2_plan_kw=200.0)
        sim.step(1.0)
    snap0 = TelemetrySnapshot(
        timestamp=pd.Timestamp("2026-12-26 00:00:00"),
        soc=0.55, battery_temp_c=28.0, ambient_temp_c=28.0, measured_load_kw=1200.0, month_to_date_peak_kw=1400.0,
    )
    l2_plan_kw, _, _, _ = mpc.step(snap0, prices, ambients, loads)

    gc.collect()
    rss_start = _rss_mb()
    edge_ms: List[float] = []
    mpc_ms: List[float] = []
    unhandled = 0
    done_ticks = 0
    t_begin = time.monotonic()

    target_ticks = int(ticks) if ticks is not None else None
    while True:
        if target_ticks is not None and done_ticks >= target_ticks:
            break
        if target_ticks is None and (time.monotonic() - t_begin) >= float(duration_s):
            break
        t0 = time.perf_counter()
        try:
            if mpc_every_ticks > 0 and done_ticks > 0 and done_ticks % mpc_every_ticks == 0:
                t_m = time.perf_counter()
                snap = TelemetrySnapshot(
                    timestamp=pd.Timestamp("2026-12-26 00:00:00") + pd.Timedelta(seconds=done_ticks),
                    soc=max(0.2, min(0.9, sim.soc)),
                    battery_temp_c=min(44.0, sim.temp_c),
                    ambient_temp_c=28.0,
                    measured_load_kw=1200.0,
                    month_to_date_peak_kw=1400.0,
                )
                l2_plan_kw, _, _, _ = mpc.step(snap, prices, ambients, loads)
                mpc_ms.append((time.perf_counter() - t_m) * 1000.0)
            t_e = time.perf_counter()
            runtime.run_cycle(
                p_load_kw=1200.0,
                allowed_charge_kw=sim.allowed_power_kw,
                allowed_discharge_kw=sim.allowed_power_kw,
                l2_plan_kw=l2_plan_kw,
            )
            sim.step(1.0)
            edge_ms.append((time.perf_counter() - t_e) * 1000.0)
        except Exception:
            unhandled += 1
        done_ticks += 1
        if realtime:
            rem = 1.0 - (time.perf_counter() - t0)
            if rem > 0.0:
                time.sleep(rem)

    gc.collect()
    rss_end = _rss_mb()
    rss_delta_mb = rss_end - rss_start
    rss_growth_pct = (rss_delta_mb / rss_start) * 100.0 if rss_start > 0.0 else float("inf")
    arr = np.asarray(edge_ms, dtype=float)
    p99_ms = float(np.percentile(arr, 99)) if len(arr) else 0.0
    # 以纯边缘 1s IPO 稳态耗时评估漂移率（独立分离 15min 级 L2 MPC 求解拍）
    mid = len(arr) // 2
    first_p95 = float(np.percentile(arr[:mid], 95)) if mid > 0 else 0.0
    second_p95 = float(np.percentile(arr[mid:], 95)) if (len(arr) - mid) > 0 else 0.0
    creep_ratio = (second_p95 + 0.05) / max(first_p95 + 0.05, 1e-6)
    mpc_p95 = float(np.percentile(np.asarray(mpc_ms, dtype=float), 95)) if mpc_ms else 0.0

    passed = (
        unhandled == 0
        and rss_start > 10.0
        and rss_delta_mb < 50.0
        and rss_growth_pct < 10.0
        and creep_ratio < 1.2
        and p99_ms < 250.0
    )
    return {
        "ticks_completed": done_ticks,
        "unhandled_exceptions": unhandled,
        "rss_start_mb": round(rss_start, 2),
        "rss_end_mb": round(rss_end, 2),
        "rss_delta_mb": round(rss_delta_mb, 2),
        "rss_growth_pct": round(rss_growth_pct, 2),
        "loop_p99_ms": round(p99_ms, 3),
        "mpc_p95_ms": round(mpc_p95, 3),
        "first_half_p95_ms": round(first_p95, 3),
        "second_half_p95_ms": round(second_p95, 3),
        "latency_creep_ratio": round(creep_ratio, 3),
        "elapsed_s": round(time.monotonic() - t_begin, 3),
        "passed": bool(passed),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="TideShift 72h Soak 长稳压测脚本")
    ap.add_argument("--duration-s", type=float, default=259200.0, help="持续秒数（默认 72h = 259200s）")
    ap.add_argument("--ticks", type=int, default=None, help="固定执行拍数（设置后优先于 duration-s）")
    ap.add_argument("--realtime", action="store_true", help="按 1s 真实节拍 sleep")
    ap.add_argument("--fast-ci", action="store_true", help="快速 CI 冒烟模式（300 拍加速，约 0.5-3 秒）")
    ap.add_argument("--json-out", default=None, help="可选 JSON 报告输出路径")
    args = ap.parse_args()

    if args.fast_ci:
        report = run_soak(ticks=300, realtime=False, mpc_every_ticks=50, warmup_ticks=20)
    else:
        report = run_soak(
            ticks=args.ticks,
            duration_s=args.duration_s,
            realtime=args.realtime,
            mpc_every_ticks=60,
            warmup_ticks=15,
        )

    text = json.dumps(report, ensure_ascii=False, indent=2)
    print(text)
    if args.json_out:
        out_p = Path(args.json_out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(text + "\n", encoding="utf-8")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
