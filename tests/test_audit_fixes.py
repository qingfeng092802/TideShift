# -*- coding: utf-8 -*-
"""源码逐行审读 8 项算法与数据口径修复的回归测试。"""
import copy
from dataclasses import replace

import numpy as np
import pandas as pd
import pytest

from src.agents import storage_optimization_agent as soa_mod
from src.agents.demand_response_agent import DemandResponseAgent, DRSignal
from src.agents.load_forecast_agent import LoadForecastAgent
from src.agents.storage_optimization_agent import StorageOptimizationAgent
from src.data.upload_adapter import adapt_uploaded_data
from src.utils.config import CONFIG


def test_cold_physical_correction_positive_sign_and_stats():
    agent = LoadForecastAgent(CONFIG)
    agent._temp_correction_fitted = True
    agent._temp_slope = 10.0
    agent._temp_intercept = 0.0

    load = np.full(96, 1000.0)  # 高于 min_process_load_kw(800kW)，避免下限钳制掩盖修正量
    temps = np.full(96, 22.0)
    temps[:10] = 10.0  # < 18℃，低温采暖应上调负荷

    corrected, corr_arr = agent._compute_temp_correction(load, temps, mode="data_driven")
    assert np.all(corr_arr[:10] > 0.0)
    assert np.allclose(corr_arr[:10], 40.0)  # abs(10.0) * (18 - 10) * 0.5
    assert np.allclose(corr_arr[10:], 0.0)
    assert np.allclose(corrected[:10], 1040.0)

    # 验证兼容返回值仍为 96 点绝对值之和
    _, mag_sum = agent._physical_correction(load, temps, mode="data_driven")
    assert mag_sum == pytest.approx(400.0)


def test_forecast_result_correction_mean_and_max():
    cfg = copy.deepcopy(CONFIG)
    agent = LoadForecastAgent(cfg)
    ts = pd.date_range("2025-01-01", periods=96 * 4, freq="15min")
    df = pd.DataFrame({
        "timestamp": ts,
        "load_kw": np.full(len(ts), 600.0),
        "ambient_temp_c": np.full(len(ts), 12.0),  # 低温触发 physical 修正
    })
    res = agent.predict_simple(df, "2025-01-04", apply_physical_correction=True)
    assert res.correction_magnitude_kw > 0.0
    assert res.correction_mean_kw == pytest.approx(res.correction_magnitude_kw / 96.0, abs=0.2)
    assert res.correction_max_kw >= res.correction_mean_kw


def test_dr_revenue_degradation_slices_from_start_idx():
    agent = DemandResponseAgent(copy.deepcopy(CONFIG))
    base_arr = np.zeros(96)
    base_arr[:40] = -400.0  # 窗前大功率充电，若从 t=0 算会大幅平移 SOC 轨迹
    adj_arr = base_arr.copy()
    dr_indices = np.arange(60, 68)
    adj_arr[dr_indices] = 500.0
    sig = DRSignal(
        start_time="2025-07-01 15:00",
        end_time="2025-07-01 17:00",
        target_reduction_kw=500.0,
        subsidy_per_kwh=1.0,
    )
    current_soc = 0.85
    rev = agent._check_dr_revenue(dr_indices, sig, base_arr, adj_arr, current_soc)

    dt = agent.battery_cfg.time_step_hours
    b_deg = agent.degradation_model.compute_degradation_from_power(
        base_arr[60:], initial_soc=current_soc, time_step_hours=dt
    )
    a_deg = agent.degradation_model.compute_degradation_from_power(
        adj_arr[60:], initial_soc=current_soc, time_step_hours=dt
    )
    expected = round(float(a_deg.degradation_cost_yuan - b_deg.degradation_cost_yuan), 2)
    assert rev["estimated_degradation"] == pytest.approx(expected, abs=0.01)


def test_dr_thermal_check_catches_final_step_overtemp():
    agent = DemandResponseAgent(copy.deepcopy(CONFIG))
    t_limit = agent.battery_cfg.temp_normal_max
    # 估算单步满功率放电温升，使第 95 步起步前 < t_limit、步末 > t_limit
    agent.thermal_model.reset(t_limit - 0.1)
    end_after_step = agent.thermal_model.step(agent.battery_cfg.rated_power_kw, t_limit, 0.25, 0.5)
    start_temp = t_limit - 0.5 * (end_after_step - (t_limit - 0.1))
    assert start_temp < t_limit

    base_arr = np.zeros(96)
    amb_arr = np.full(96, start_temp)
    dr_indices = np.array([95])
    chk = agent._check_thermal_safety(
        dr_indices, base_arr, current_soc=0.6, current_temp=start_temp,
        ambient_temp=amb_arr, target_reduction=agent.battery_cfg.rated_power_kw,
    )
    assert len(chk["temp_profile"]) == 96
    assert chk["temp_profile"][95] < t_limit
    assert chk["safe"] is False
    assert chk["estimated_max_temp"] >= t_limit


def test_dr_min_response_kw_reads_config():
    assert CONFIG.price.dr_min_response_kw == 50.0
    cfg = replace(CONFIG, price=replace(CONFIG.price, dr_min_response_kw=120.0))
    agent = DemandResponseAgent(cfg)
    tidx = pd.date_range("2025-07-01", periods=96, freq="15min")
    sig = DRSignal(
        start_time="2025-07-01 15:00",
        end_time="2025-07-01 17:00",
        target_reduction_kw=80.0,
        subsidy_per_kwh=2.0,
    )
    resp = agent.evaluate_and_respond(
        sig,
        base_schedule_power=np.zeros(96),
        current_soc=0.6,
        current_battery_temp=25.0,
        ambient_temp_profile=np.full(96, 25.0),
        load_profile=np.full(96, 2000.0),
        time_index=tidx,
    )
    assert resp.accepted is False


@pytest.mark.parametrize("use_pulp", [False, True])
def test_ancillary_reserve_respects_step_end_soc(monkeypatch, use_pulp):
    if use_pulp:
        monkeypatch.setattr(soa_mod, "highspy", None)
    cfg = copy.deepcopy(CONFIG)
    agent = StorageOptimizationAgent(cfg)
    prices = np.full(96, 0.5)
    prices[0:16] = 0.1
    prices[40:56] = 1.5
    amb = np.full(96, 25.0)
    res = agent.optimize(
        price_profile=prices,
        ambient_temp_profile=amb,
        initial_soc=0.5,
        enable_ancillary=True,
        ancillary_prices={
            "up": np.full(96, 0.4),
            "down": np.full(96, 0.4),
            "reg": np.full(96, 0.2),
        },
        include_thermal_constraint=False,
    )
    c_up = cfg.ancillary.reserve_duration_h / (cfg.battery.discharge_efficiency * cfg.battery.rated_capacity_kwh)
    c_dn = cfg.ancillary.reserve_duration_h * cfg.battery.charge_efficiency / cfg.battery.rated_capacity_kwh
    alpha = cfg.ancillary.reg_throughput_alpha
    soc = res.soc
    r_up = res.reserve_up_kw
    r_dn = res.reserve_down_kw
    r_reg = res.reserve_reg_kw
    assert np.all(soc[:-1] - c_up * (r_up + alpha * r_reg) >= cfg.battery.soc_min - 1e-5)
    assert np.all(soc[:-1] + c_dn * (r_dn + alpha * r_reg) <= cfg.battery.soc_max + 1e-5)
    assert np.all(soc[1:] - c_up * (r_up + alpha * r_reg) >= cfg.battery.soc_min - 1e-5)
    assert np.all(soc[1:] + c_dn * (r_dn + alpha * r_reg) <= cfg.battery.soc_max + 1e-5)


@pytest.mark.parametrize("use_pulp", [False, True])
def test_dr_baseline_kw_incremental_subsidy(monkeypatch, use_pulp):
    if use_pulp:
        monkeypatch.setattr(soa_mod, "highspy", None)
    cfg = copy.deepcopy(CONFIG)
    agent = StorageOptimizationAgent(cfg)
    prices = np.full(96, 0.5)
    prices[0:16] = 0.2
    prices[56:64] = 1.2
    amb = np.full(96, 25.0)
    dr_sig = {"start_idx": 56, "end_idx": 64, "target_reduction_kw": 400.0, "subsidy_per_kwh": 0.8}
    base = np.zeros(96)
    base[56:64] = 300.0  # 基线已在放电 300kW，仅超出 300kW 的增量计补贴

    res_inc = agent.optimize(
        prices, amb, initial_soc=0.5, dr_signal=dr_sig, dr_baseline_kw=base,
        include_thermal_constraint=False,
    )
    dt = cfg.battery.time_step_hours
    net = res_inc.discharge_power_kw - res_inc.charge_power_kw
    expected_inc = float(np.sum(np.maximum(0.0, net[56:64] - base[56:64])) * dt * 0.8)
    assert res_inc.dr_revenue_yuan == pytest.approx(expected_inc, abs=0.05)

    res_total = agent.optimize(
        prices, amb, initial_soc=0.5, dr_signal=dr_sig,
        include_thermal_constraint=False,
    )
    assert res_total.dr_revenue_yuan > res_inc.dr_revenue_yuan


@pytest.mark.parametrize("freq,dt_h", [("5min", 5 / 60), ("30min", 0.5), ("60min", 1.0)])
def test_upload_adapter_infers_dt_hours_industrial(freq, dt_h):
    ts = pd.date_range("2025-01-01", periods=6, freq=freq, tz="UTC")
    raw = pd.DataFrame({"timestamp": ts, "consumption": np.full(6, 1000.0)})  # 1 kWh / step
    out = adapt_uploaded_data(raw)
    assert np.allclose(out["load_kw"].to_numpy(), round(1.0 / dt_h, 1))


def test_upload_adapter_comstock_hourly_and_standard_cleaning():
    ts = pd.date_range("2025-01-01", periods=5, freq="60min")
    raw_cs = pd.DataFrame({
        "timestamp": ts,
        "models_used": np.full(5, 2.0),
        "out.electricity.total.energy_consumption.kwh": np.full(5, 400.0),
    })
    out_cs = adapt_uploaded_data(raw_cs)
    assert np.allclose(out_cs["load_kw"].to_numpy(), 200.0)  # 400 / 2 / 1.0h

    raw_std = pd.DataFrame({
        "timestamp": ["2025-01-01 00:30", "2025-01-01 00:00", "2025-01-01 00:15", "2025-01-01 00:15"],
        "load_kw": ["300", "100", "bad", "bad"],
    })
    out_std = adapt_uploaded_data(raw_std)
    assert list(out_std["timestamp"].dt.strftime("%H:%M")) == ["00:00", "00:15", "00:30"]
    assert list(out_std["load_kw"]) == [100.0, 200.0, 300.0]
