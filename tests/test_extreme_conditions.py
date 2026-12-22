# -*- coding: utf-8 -*-
"""Phase 2.3 验收测试：2-RC HVAC 热模型、Arrhenius/日历老化、自放电与 5 大极端工况。"""
from __future__ import annotations

import numpy as np
import pytest

from src.agents.storage_optimization_agent import StorageOptimizationAgent
from src.data.data_loader import day_price_temp, load_load_data
from src.models.battery_degradation_model import (
    BatteryDegradationModel,
    arrhenius_factor,
    calendar_aging_cost_yuan,
    compute_degradation_extended,
)
from src.models.battery_thermal_model import TwoRCHVACThermalModel
from src.utils.config import CONFIG


def test_hvac_failure_triggers_derating_and_protects_temp():
    """空调失效（Q_hvac_max=0 且 R_sa 翻倍）时自动降额保护，不失控飙升。"""
    p = np.full(96, 1000.0)
    amb = np.full(96, 35.0)
    healthy = TwoRCHVACThermalModel(CONFIG.battery, q_hvac_max_w=40_000.0).simulate(
        p, amb, initial_temp=28.0, auto_derate=True
    )
    failed = TwoRCHVACThermalModel(
        CONFIG.battery, q_hvac_max_w=0.0, r_sa_k_w=0.0012
    ).simulate(p, amb, initial_temp=28.0, auto_derate=True)
    assert healthy["hvac_energy_kwh"] > 0.0
    assert failed["hvac_energy_kwh"] == pytest.approx(0.0)
    assert failed["max_core_temp_c"] <= CONFIG.battery.temp_safe_max + 0.5
    assert np.mean(failed["executed_power_kw"]) < np.mean(p)


def test_arrhenius_calendar_and_self_discharge_monotonic():
    """高温与高 SOC 单调抬升老化成本；自放电开启后静置 SOC 单调下降。"""
    assert float(arrhenius_factor(25.0)) == pytest.approx(1.0, abs=1e-6)
    assert float(arrhenius_factor(45.0)) > float(arrhenius_factor(25.0))

    low_soc_cost = calendar_aging_cost_yuan(
        np.full(96, 0.2), np.full(96, 25.0), dt_hours=0.25, cfg=CONFIG.battery
    )
    high_soc_hot_cost = calendar_aging_cost_yuan(
        np.full(96, 0.9), np.full(96, 40.0), dt_hours=0.25, cfg=CONFIG.battery
    )
    assert high_soc_hot_cost > low_soc_cost * 2.0

    deg = BatteryDegradationModel(CONFIG.battery)
    idle = np.zeros(96)
    hot = np.full(96, 38.0)
    r_off = compute_degradation_extended(deg, idle, hot, initial_soc=0.6)
    r_on = compute_degradation_extended(
        deg, idle, hot, initial_soc=0.6,
        enable_temp_aging=True, enable_calendar_aging=True, enable_self_discharge=True,
    )
    assert r_on["soc_trajectory"][-1] < r_off["soc_trajectory"][-1]
    assert r_on["total_degradation_yuan"] > r_off["total_degradation_yuan"]


def test_extreme_heatwave_negative_price_soc_bounds_and_step_cap():
    """极端热浪、极值初态、负电价暴跌、阶跃限电均安全闭环（无静默越界/无作弊）。"""
    df = load_load_data()
    price, _ = day_price_temp(df, "2024-07-30")
    sa = StorageOptimizationAgent(CONFIG)

    # 1) 夏季热浪（38~42℃）：Optimal 或显式 Infeasible，绝不静默超温
    heatwave = np.linspace(38.0, 42.0, 96)
    try:
        r_hw = sa.optimize(price, heatwave, initial_soc=0.5)
        assert r_hw.max_battery_temp_c <= CONFIG.battery.temp_normal_max + 0.5
    except ValueError as exc:
        assert "Infeasible" in str(exc) or "不可行" in str(exc)

    # 2) 极低 / 极高初始 SOC
    amb = np.full(96, 25.0)
    for s0 in (CONFIG.battery.soc_min, CONFIG.battery.soc_max):
        r_s = sa.optimize(price, amb, initial_soc=s0, terminal_soc="cyclic")
        assert r_s.soc_violation_steps == 0
        assert r_s.soc.min() >= CONFIG.battery.soc_min - 1e-6
        assert r_s.soc.max() <= CONFIG.battery.soc_max + 1e-6

    # 3) 负电价暴跌（午间 4h -0.5 元/kWh）→ 零同时充放电
    neg_p = price.copy()
    neg_p[40:56] = -0.5
    r_neg = sa.optimize(neg_p, amb, initial_soc=0.5)
    assert np.minimum(r_neg.charge_power_kw, r_neg.discharge_power_kw).max() < 1e-6

    # 4) 阶跃限电：物理可行 1h 尖峰成功削峰；物理超限 4h（需 1600kWh > 1330kWh）明确报 Infeasible
    load_ok = np.full(96, 1500.0)
    load_ok[44:48] = 2200.0
    r_cap = sa.optimize(price, amb, load_profile_kw=load_ok, demand_cap_kw=1800.0)
    assert float(np.max(load_ok - r_cap.net_power_kw)) <= 1800.0 + 1e-3

    load_over = np.full(96, 1500.0)
    load_over[40:56] = 2200.0
    with pytest.raises(ValueError, match="Infeasible|不可行"):
        sa.optimize(price, amb, load_profile_kw=load_over, demand_cap_kw=1800.0)
