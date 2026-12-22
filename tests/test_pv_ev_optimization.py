# -*- coding: utf-8 -*-
"""Phase 3.1 光储充一体化、防逆流、可平移负荷与变压器动态扩容单测。"""
from __future__ import annotations

import time

import numpy as np
import pandas as pd
import pytest

from src.agents.storage_optimization_agent import StorageOptimizationAgent
from src.data.upload_adapter import validate_load_dataset, vectorized_default_prices
from src.models.pv_model import generate_pv_profile, normalize_pv_profile
from src.utils.config import CONFIG, DeferrableLoadConfig


def _sample_day(date: str = "2024-07-15"):
    ts = pd.date_range(f"{date} 00:00", periods=96, freq="15min")
    prices = vectorized_default_prices(ts)
    amb = np.full(96, 30.0)
    hours = np.arange(96) * 0.25
    loads = 1200.0 + 400.0 * np.sin((hours - 6.0) * np.pi / 12.0).clip(0.0)
    return ts, prices, amb, loads


def test_pv_profile_and_validation():
    ts, _, _, _ = _sample_day()
    pv = generate_pv_profile(ts, capacity_kwp=1000.0)
    assert pv.shape == (96,)
    assert pv[0] == 0.0 and pv[95] == 0.0
    assert pv[48] > 500.0
    with pytest.raises(ValueError):
        normalize_pv_profile(np.array([-1.0] * 96), 96)

    df = pd.DataFrame({"timestamp": ts, "load_kw": np.full(96, 100.0), "pv_kw": pv})
    assert validate_load_dataset(df)["ok"] is True
    df.loc[5, "pv_kw"] = -2.0
    rep = validate_load_dataset(df)
    assert rep["ok"] is False and rep["negative_pv_rows"] == 1


def test_microgrid_disabled_matches_v22_baseline():
    _, prices, amb, _ = _sample_day()
    opt = StorageOptimizationAgent(CONFIG)
    r1 = opt.optimize(price_profile=prices, ambient_temp_profile=amb)
    r2 = opt.optimize(
        price_profile=prices,
        ambient_temp_profile=amb,
        pv_profile_kw=None,
        deferrable_loads=(),
        allow_export=False,
    )
    assert abs(r1.net_revenue_yuan - r2.net_revenue_yuan) < 1e-6
    assert r2.grid_import_kw is None and r2.pv_used_kwh == 0.0


def test_no_backfeed_pv_absorption_and_zero_export():
    ts, prices, amb, _ = _sample_day()
    # 制造午间光伏大于负荷，验证防逆流严格成立
    loads = np.full(96, 300.0)
    pv = generate_pv_profile(ts, capacity_kwp=1800.0)
    opt = StorageOptimizationAgent(CONFIG)
    res = opt.optimize(
        price_profile=prices,
        ambient_temp_profile=amb,
        load_profile_kw=loads,
        pv_profile_kw=pv,
        allow_export=False,
    )
    assert res.grid_export_kw is not None
    assert float(np.max(res.grid_export_kw)) <= 1e-4
    assert res.backfeed_violation_steps == 0
    assert res.pv_used_kwh > 0.0
    assert res.pv_curtailed_kwh > 0.0
    assert 0.0 < res.self_consumption_rate < 1.0


def test_transformer_limit_and_deferrable_loads_speed():
    ts, prices, amb, loads = _sample_day()
    pv = generate_pv_profile(ts, capacity_kwp=800.0)
    # 紧变压器上限 + 3 组可平移负荷
    dls = [
        DeferrableLoadConfig("EV-A", start_idx=0, end_idx=40, max_power_kw=400.0, energy_kwh=800.0),
        DeferrableLoadConfig("EV-B", start_idx=32, end_idx=80, max_power_kw=300.0, energy_kwh=600.0),
        DeferrableLoadConfig("Cold", start_idx=40, end_idx=96, max_power_kw=250.0, energy_kwh=500.0),
    ]
    xfmr_lim = 1750.0
    opt = StorageOptimizationAgent(CONFIG)
    t0 = time.perf_counter()
    res = opt.optimize(
        price_profile=prices,
        ambient_temp_profile=amb,
        load_profile_kw=loads,
        pv_profile_kw=pv,
        deferrable_loads=dls,
        transformer_limit_kw=xfmr_lim,
        allow_export=False,
    )
    dt_s = time.perf_counter() - t0
    assert dt_s < 2.0, f"光储充求解过慢：{dt_s:.3f}s"
    assert res.grid_import_kw is not None
    assert float(np.max(res.grid_import_kw)) <= xfmr_lim + 1e-3
    assert res.deferrable_schedule_kw is not None
    assert res.deferrable_unserved_kwh <= 1e-3
    # 总交付电量与需求电量闭合（1900 kWh）
    assert abs(float(np.sum(res.deferrable_schedule_kw) * 0.25) - 1900.0) < 1.0


def test_grid_mutex_when_export_price_exceeds_import():
    ts, prices, amb, _ = _sample_day()
    loads = np.full(96, 500.0)
    pv = generate_pv_profile(ts, capacity_kwp=1200.0)
    # 极端场景：上网电价高于购电价，必须触发互斥二进制防止同时买电和卖电套利
    high_sell = prices + 0.2
    opt = StorageOptimizationAgent(CONFIG)
    res = opt.optimize(
        price_profile=prices,
        ambient_temp_profile=amb,
        load_profile_kw=loads,
        pv_profile_kw=pv,
        export_price_profile=high_sell,
        allow_export=True,
        export_limit_kw=2000.0,
    )
    assert res.grid_import_kw is not None and res.grid_export_kw is not None
    simultaneous = np.minimum(res.grid_import_kw, res.grid_export_kw)
    assert float(np.max(simultaneous)) <= 1e-3
