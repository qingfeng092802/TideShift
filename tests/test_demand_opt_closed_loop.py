# -*- coding: utf-8 -*-
"""Phase 2.0 验收测试：月度最大需量（MD）凸线性化联合优化闭环。"""
from __future__ import annotations

from dataclasses import replace

import numpy as np
import pytest

from src.agents.storage_optimization_agent import StorageOptimizationAgent
from src.data.data_loader import day_price_temp, load_load_data
from src.utils.config import CONFIG, DemandTariffConfig
from src.utils.demand_charge import basic_charge, incremental_demand_charge


def _base_day():
    df = load_load_data()
    price, amb = day_price_temp(df, "2024-07-30")
    return df, price, amb


def test_contract_mode_below_band_matches_pure_arbitrage():
    """合同制未触发 105% 阈值时，需量增量成本为 0，优化解与纯套利一致。"""
    _, price, amb = _base_day()
    load = np.full(96, 1200.0)
    dem = DemandTariffConfig(
        mode="contract", contract_demand_kw=2400.0, over_contract_band=1.05, optimize_demand_charge=True
    )
    cfg = replace(CONFIG, demand=dem)
    sa = StorageOptimizationAgent(cfg)

    r_arb = sa.optimize(price, amb, optimize_demand=False, mip_gap=0.01)
    r_md = sa.optimize(
        price, amb, load_profile_kw=load, month_to_date_peak_kw=2300.0, optimize_demand=True, mip_gap=0.01
    )
    assert r_md.demand_charge_delta_yuan == pytest.approx(0.0, abs=1e-6)
    assert r_md.arbitrage_revenue_yuan == pytest.approx(r_arb.arbitrage_revenue_yuan, abs=5.0)
    assert r_md.new_month_peak_kw == pytest.approx(2300.0, abs=1e-2)


def test_contract_mode_shaves_spike_above_band():
    """合同制出现超出 105% 阈值尖峰时，优化器主动放电削峰并精准核算增量需量电费。"""
    _, price, amb = _base_day()
    load = np.full(96, 1600.0)
    load[44:48] = 2750.0  # 超出 2400*1.05=2520 kW 阈值 230 kW
    dem = DemandTariffConfig(
        mode="contract",
        contract_demand_kw=2400.0,
        over_contract_band=1.05,
        over_band_price_multiplier=2.0,
        demand_price_yuan_per_kw_month=36.1,
        optimize_demand_charge=True,
    )
    cfg = replace(CONFIG, demand=dem)
    sa = StorageOptimizationAgent(cfg)

    r_open = sa.optimize(price, amb, optimize_demand=False, mip_gap=0.01)
    open_peak = float(np.max(load - r_open.net_power_kw))
    r_closed = sa.optimize(
        price, amb, load_profile_kw=load, month_to_date_peak_kw=2300.0, optimize_demand=True, mip_gap=0.01
    )
    expected_delta = incremental_demand_charge(2300.0, r_closed.new_month_peak_kw, cfg=dem)
    assert r_closed.demand_charge_delta_yuan == pytest.approx(expected_delta, abs=0.05)
    assert r_closed.new_month_peak_kw <= max(2520.0, open_peak) + 1e-2
    assert r_closed.net_revenue_yuan == pytest.approx(
        r_closed.arbitrage_revenue_yuan + r_closed.dr_revenue_yuan
        - r_closed.degradation_cost_yuan - r_closed.demand_charge_delta_yuan,
        abs=0.05,
    )


def test_actual_mode_rolling_month_beats_or_equals_open_loop():
    """actual 模式下 30 天滚动联合优化总账单净收益不劣于纯套利开环策略。"""
    df, _, _ = _base_day()
    dates = sorted(df["timestamp"].dt.strftime("%Y-%m-%d").unique())
    dem = DemandTariffConfig(
        mode="actual", demand_price_yuan_per_kw_month=36.1, optimize_demand_charge=True
    )
    cfg = replace(CONFIG, demand=dem)
    sa = StorageOptimizationAgent(cfg)

    mtd_open = 0.0
    mtd_closed = 0.0
    energy_open = 0.0
    energy_closed = 0.0
    for d in dates:
        day = df[df["timestamp"].dt.strftime("%Y-%m-%d") == d].sort_values("timestamp")
        load = day["load_kw"].to_numpy(dtype=float)
        price = day["price_yuan_per_kwh"].to_numpy(dtype=float)
        amb = day["ambient_temp_c"].to_numpy(dtype=float)

        ro = sa.optimize(price, amb, optimize_demand=False, mip_gap=0.01)
        rc = sa.optimize(
            price, amb, load_profile_kw=load, month_to_date_peak_kw=mtd_closed, optimize_demand=True, mip_gap=0.01
        )
        mtd_open = max(mtd_open, float(np.max(load - ro.net_power_kw)))
        mtd_closed = max(mtd_closed, float(np.max(load - rc.net_power_kw)))
        energy_open += ro.arbitrage_revenue_yuan - ro.degradation_cost_yuan
        energy_closed += rc.arbitrage_revenue_yuan - rc.degradation_cost_yuan

    total_open = energy_open - basic_charge(mtd_open, cfg=dem).charge_yuan
    total_closed = energy_closed - basic_charge(mtd_closed, cfg=dem).charge_yuan
    assert mtd_closed <= mtd_open + 1.0
    assert total_closed >= total_open - 10.0, f"闭环 {total_closed:.2f} < 开环 {total_open:.2f}"


def test_optimize_demand_requires_load_profile():
    _, price, amb = _base_day()
    sa = StorageOptimizationAgent(CONFIG)
    with pytest.raises(ValueError, match="load_profile_kw"):
        sa.optimize(price, amb, optimize_demand=True)
    with pytest.raises(ValueError, match="month_to_date_peak_kw"):
        sa.optimize(price, amb, load_profile_kw=np.full(96, 1000.0), optimize_demand=True, month_to_date_peak_kw=-1.0)
