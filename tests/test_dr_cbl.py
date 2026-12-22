# -*- coding: utf-8 -*-
"""Phase 2.0 验收测试：需求响应 CBL（High 5 of 10）基线结算与零泄漏验证。"""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from src.agents.demand_response_agent import DemandResponseAgent, DRSignal
from src.models.dr_cbl import compute_cbl, settle_dr_cbl
from src.utils.config import CONFIG


def _history_df(n_days: int = 16, end_date: str = "2024-07-30 23:45") -> pd.DataFrame:
    ts = pd.date_range(end=end_date, periods=n_days * 96, freq="15min")
    hour = ts.hour.values + ts.minute.values / 60.0
    day_idx = (ts.normalize() - ts[0].normalize()).days.values
    # 每日负荷略有梯次，便于验证 High 5 of 10
    load = 1200.0 + 300.0 * np.sin((hour - 6) * np.pi / 12) ** 2 + 10.0 * (day_idx % 7)
    return pd.DataFrame({
        "timestamp": ts,
        "load_kw": load,
        "price_yuan_per_kwh": 0.65,
        "ambient_temp_c": 28.0,
    })


def test_cbl_is_strictly_causal_under_future_tampering():
    """篡改 DR 当日及未来日期负荷为 99999，compute_cbl() 结果必须逐位不变。"""
    df_clean = _history_df(n_days=16, end_date="2024-08-01 23:45")
    df_tampered = df_clean.copy()
    mask = df_tampered["timestamp"] >= pd.Timestamp("2024-07-30 00:00")
    df_tampered.loc[mask, "load_kw"] = 99999.0

    tidx = pd.date_range("2024-07-30", periods=96, freq="15min")
    dr_idx = np.arange(60, 68)  # 15:00-17:00
    day_load = df_clean[df_clean["timestamp"].dt.normalize() == pd.Timestamp("2024-07-30")]["load_kw"].to_numpy()

    r1 = compute_cbl(df_clean, dr_idx, tidx, day_load_kw=day_load)
    r2 = compute_cbl(df_tampered, dr_idx, tidx, day_load_kw=day_load)
    assert np.array_equal(r1.cbl_kw, r2.cbl_kw)
    assert r1.adj_factor == r2.adj_factor
    assert r1.method == "high_k_of_n"
    assert r1.selected_days == 5


def test_cbl_adjustment_factor_is_clamped():
    """当日调整窗口负荷异常飙升/暴跌时，adj_factor 严格钳制在 [1-clip, 1+clip]。"""
    df = _history_df()
    tidx = pd.date_range("2024-07-30", periods=96, freq="15min")
    dr_idx = np.arange(60, 68)

    hi = compute_cbl(df, dr_idx, tidx, day_load_kw=np.full(96, 50000.0), adj_clip=0.20)
    lo = compute_cbl(df, dr_idx, tidx, day_load_kw=np.full(96, 10.0), adj_clip=0.20)
    assert hi.adj_factor == pytest.approx(1.20, abs=1e-4)
    assert lo.adj_factor == pytest.approx(0.80, abs=1e-4)


def test_cbl_settlement_delivery_floor_and_penalty():
    """达标率 < 80% 时补贴归零且罚金按公式精确核算。"""
    dr_idx = np.arange(60, 64)  # 1h
    cbl = np.full(96, 1500.0)
    load = np.full(96, 1500.0)
    # 放电 200kW，目标 400kW → 达标率 0.50 < 0.80
    power = np.zeros(96)
    power[dr_idx] = 200.0
    s_fail = settle_dr_cbl(
        cbl_kw=cbl, load_kw=load, adjusted_power_kw=power, dr_indices=dr_idx,
        target_reduction_kw=400.0, subsidy_per_kwh=1.0, dt_hours=0.25,
        min_delivery_ratio=0.80, penalty_per_kwh=0.5,
    )
    assert s_fail.passed_delivery_floor is False
    assert s_fail.subsidy_yuan == pytest.approx(0.0)
    assert s_fail.penalty_yuan == pytest.approx((320.0 - 200.0) * 0.5, abs=1e-6)

    # 放电 350kW，目标 400kW → 达标率 0.875 >= 0.80
    power[dr_idx] = 350.0
    s_ok = settle_dr_cbl(
        cbl_kw=cbl, load_kw=load, adjusted_power_kw=power, dr_indices=dr_idx,
        target_reduction_kw=400.0, subsidy_per_kwh=1.0, dt_hours=0.25,
        min_delivery_ratio=0.80, penalty_per_kwh=0.5,
    )
    assert s_ok.passed_delivery_floor is True
    assert s_ok.subsidy_yuan == pytest.approx(350.0, abs=1e-6)
    assert s_ok.penalty_yuan == pytest.approx(0.0)


def test_dr_agent_supports_cbl_mode_end_to_end():
    df = _history_df()
    tidx = pd.date_range("2024-07-30", periods=96, freq="15min")
    amb = np.full(96, 25.0)
    load = df[df["timestamp"].dt.normalize() == pd.Timestamp("2024-07-30")]["load_kw"].to_numpy()
    base = np.zeros(96)
    sig = DRSignal(
        start_time="2024-07-30 15:00", end_time="2024-07-30 16:00",
        target_reduction_kw=300.0, subsidy_per_kwh=1.5,
        settlement_mode="cbl", penalty_per_kwh=0.5,
    )
    resp = DemandResponseAgent(CONFIG).evaluate_and_respond(
        dr_signal=sig, base_schedule_power=base, current_soc=0.60,
        current_battery_temp=25.0, ambient_temp_profile=amb,
        load_profile=load, time_index=tidx, historical_data=df,
    )
    assert resp.feasibility_check["revenue"]["settlement_mode"] == "cbl"
    assert resp.delivery_ratio >= 0.0
    if resp.accepted:
        assert resp.cbl_kw is not None and len(resp.cbl_kw) == 96
