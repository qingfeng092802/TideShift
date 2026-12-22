# -*- coding: utf-8 -*-
"""Phase 2.1 验收测试：15 min 滚动 MPC 与影子模式偏差归因。"""
from __future__ import annotations

import time

import numpy as np
import pandas as pd
import pytest

from src.data.data_loader import day_price_temp, load_load_data
from src.engine.mpc_runner import MPCConfig, MPCRunner, TelemetrySnapshot
from src.utils.config import CONFIG


def _day_series():
    df = load_load_data()
    day = df[df["timestamp"].dt.strftime("%Y-%m-%d") == "2024-07-30"].sort_values("timestamp")
    ts = pd.DatetimeIndex(day["timestamp"]).to_pydatetime().tolist()
    price, amb = day_price_temp(df, "2024-07-30")
    load = day["load_kw"].to_numpy(dtype=float)
    return ts, price, amb, load


def test_mpc_backtest_runs_fast_and_attribution_closes():
    """96 步（24h）滚动回测（不重跑 3 次归因时）应远低于 20s；归因恒等式闭合。"""
    ts, price, amb, load = _day_series()
    # 注入合理预测偏差，验证偏差分解
    rng = np.random.default_rng(7)
    fc_load = load * (1.0 + rng.normal(0.0, 0.05, size=len(load)))

    runner = MPCRunner(CONFIG, MPCConfig(horizon_steps=24, terminal_soc_mode="target", mode="shadow"))
    t0 = time.perf_counter()
    summary = runner.run_backtest(
        timestamps=ts, prices=price, ambients=amb, actual_loads=load, forecast_loads=fc_load,
        compute_attribution=True,
    )
    elapsed = time.perf_counter() - t0
    assert elapsed < 25.0, f"MPC 回测耗时过高: {elapsed:.2f}s"
    assert summary.steps == 96
    assert summary.fallback_steps == 0
    assert summary.max_temp_c <= CONFIG.battery.temp_safe_max
    total_check = (
        summary.delta_forecast_yuan
        + summary.delta_bms_clamp_yuan
        + summary.delta_dr_penalty_yuan
        + summary.delta_residual_yuan
    )
    assert summary.delta_total_yuan == pytest.approx(total_check, abs=0.1)


def test_mpc_fallback_on_solver_failure():
    """单拍求解抛异常时，平滑回退移位计划或待机而不中断控制流。"""
    calls = {"n": 0}

    class FlakyOpt:
        def __init__(self, cfg):
            self.cfg = cfg

        def optimize(self, **_kw):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("solver boom")
            from src.agents.storage_optimization_agent import ScheduleResult

            n = self.cfg.battery.num_steps
            p = np.full(n, 200.0)
            return ScheduleResult(
                charge_power_kw=np.zeros(n), discharge_power_kw=p, net_power_kw=p,
                soc=np.full(n + 1, 0.5), battery_temp_c=np.full(n + 1, 25.0),
                arbitrage_revenue_yuan=0.0, degradation_cost_yuan=0.0, net_revenue_yuan=0.0,
                charge_energy_kwh=0.0, discharge_energy_kwh=0.0, max_battery_temp_c=25.0,
                equivalent_cycles=0.0, solver_status="Optimal",
            )

    runner = MPCRunner(CONFIG, MPCConfig(horizon_steps=8), optimizer_factory=FlakyOpt)
    snap = TelemetrySnapshot(
        timestamp=pd.Timestamp("2024-07-30 00:00"),
        soc=0.5, battery_temp_c=25.0, ambient_temp_c=25.0,
        measured_load_kw=1000.0, month_to_date_peak_kw=1000.0,
    )
    p1, e1, _, fb1 = runner.step(snap, np.ones(8), np.full(8, 25.0), np.full(8, 1000.0))
    assert fb1 is False and p1 == pytest.approx(200.0) and e1 == pytest.approx(200.0)

    # 第 2 拍求解失败 → 回退上一步移位值 200kW
    p2, e2, _, fb2 = runner.step(snap, np.ones(8), np.full(8, 25.0), np.full(8, 1000.0))
    assert fb2 is True and p2 == pytest.approx(200.0) and e2 == pytest.approx(200.0)


def test_mpc_bms_thermal_derating_clamp():
    """高温越入 45~55℃ 线性降额区时，硬联锁按比例限制下发功率。"""
    runner = MPCRunner(CONFIG, MPCConfig(horizon_steps=8))
    # 50℃ 位于 [45, 55] 正中 → 限流 50% (500 kW)
    clamped = runner._clamp_by_safety(900.0, soc=0.6, temp_c=50.0)
    assert clamped == pytest.approx(500.0, abs=1e-6)
    # 56℃ ≥ 55℃ → 强制停机 0 kW
    stopped = runner._clamp_by_safety(900.0, soc=0.6, temp_c=56.0)
    assert stopped == pytest.approx(0.0, abs=1e-6)
