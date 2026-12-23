# -*- coding: utf-8 -*-
"""Phase 3.3 收益叠加、偏差考核、负电价互斥与碳感知 Pareto 单测与 API 测试。"""
from __future__ import annotations

import time

import numpy as np
import pandas as pd
from fastapi.testclient import TestClient

from backend import server
from src.agents.storage_optimization_agent import StorageOptimizationAgent, compute_carbon_pareto
from src.data.data_loader import load_load_data
from src.data.upload_adapter import vectorized_default_prices
from src.engine.billing_reconciler import reconcile_month_bill
from src.models.market_profiles import (
    generate_ancillary_prices,
    generate_carbon_intensity_profile,
    has_negative_prices,
)
from src.utils.config import CONFIG


def _sample_day():
    ts = pd.date_range("2024-07-15 00:00", periods=96, freq="15min")
    prices = vectorized_default_prices(ts)
    amb = np.full(96, 30.0)
    hours = np.arange(96) * 0.25
    loads = 1200.0 + 400.0 * np.sin((hours - 6.0) * np.pi / 12.0).clip(0.0)
    return ts, prices, amb, loads


def test_disabled_ancillary_matches_baseline():
    _, prices, amb, _ = _sample_day()
    opt = StorageOptimizationAgent(CONFIG)
    r0 = opt.optimize(price_profile=prices, ambient_temp_profile=amb)
    r1 = opt.optimize(price_profile=prices, ambient_temp_profile=amb, enable_ancillary=False)
    assert abs(r0.net_revenue_yuan - r1.net_revenue_yuan) < 1e-6
    assert r1.ancillary_revenue_yuan == 0.0 and r1.reserve_up_kw is None


def test_revenue_stacking_power_and_soc_coupling():
    ts, prices, amb, loads = _sample_day()
    anc_p = generate_ancillary_prices(ts, reg_base=0.15, up_base=0.08, down_base=0.05)
    opt = StorageOptimizationAgent(CONFIG)
    t0 = time.perf_counter()
    res = opt.optimize(
        price_profile=prices,
        ambient_temp_profile=amb,
        load_profile_kw=loads,
        enable_ancillary=True,
        ancillary_prices=anc_p,
    )
    dt_s = time.perf_counter() - t0
    assert dt_s < 2.0, f"收益叠加求解过慢：{dt_s:.3f}s"
    assert res.reserve_up_kw is not None and res.reserve_down_kw is not None and res.reserve_reg_kw is not None
    assert res.ancillary_revenue_yuan > 0.0

    pmax = CONFIG.battery.rated_power_kw
    cap = CONFIG.battery.rated_capacity_kwh
    tau = CONFIG.ancillary.reserve_duration_h
    alpha = CONFIG.ancillary.reg_throughput_alpha
    # 功率包络硬耦合：任意步不得越界
    up_env = res.net_power_kw + res.reserve_up_kw + res.reserve_reg_kw
    dn_env = -res.net_power_kw + res.reserve_down_kw + res.reserve_reg_kw
    assert float(np.max(up_env)) <= pmax + 1e-3
    assert float(np.max(dn_env)) <= pmax + 1e-3
    # SOC 余量硬耦合
    soc_lo = res.soc[:-1] - (res.reserve_up_kw + alpha * res.reserve_reg_kw) * tau / (
        CONFIG.battery.discharge_efficiency * cap
    )
    soc_hi = res.soc[:-1] + (res.reserve_down_kw + alpha * res.reserve_reg_kw) * tau * (
        CONFIG.battery.charge_efficiency / cap
    )
    assert float(np.min(soc_lo)) >= CONFIG.battery.soc_min - 1e-4
    assert float(np.max(soc_hi)) <= CONFIG.battery.soc_max + 1e-4


def test_negative_price_grid_mutex():
    ts, prices, amb, _ = _sample_day()
    neg_prices = prices.copy()
    neg_prices[44:56] = -0.25
    assert has_negative_prices(neg_prices) is True
    opt = StorageOptimizationAgent(CONFIG)
    res = opt.optimize(
        price_profile=neg_prices,
        ambient_temp_profile=amb,
        load_profile_kw=np.full(96, 400.0),
        pv_profile_kw=np.zeros(96),
        export_price_profile=np.zeros(96),
        allow_export=True,
        export_limit_kw=2000.0,
    )
    assert res.grid_import_kw is not None and res.grid_export_kw is not None
    # 负电价时段严禁同时买电与卖电
    assert float(np.max(np.minimum(res.grid_import_kw, res.grid_export_kw))) <= 1e-3


def test_deviation_penalty_discourages_deviation():
    _, prices, amb, _ = _sample_day()
    opt = StorageOptimizationAgent(CONFIG)
    da_flat = np.zeros(96)
    res_free = opt.optimize(price_profile=prices, ambient_temp_profile=amb)
    res_pen = opt.optimize(
        price_profile=prices,
        ambient_temp_profile=amb,
        da_commitment_kw=da_flat,
        deviation_deadband_ratio=0.05,
        deviation_penalty_yuan_per_kwh=5.0,
    )
    assert float(np.sum(np.abs(res_pen.net_power_kw))) < float(np.sum(np.abs(res_free.net_power_kw)))
    assert res_pen.deviation_penalty_yuan <= 1e-2


def test_carbon_pareto_monotonicity():
    ts, prices, amb, loads = _sample_day()
    ci = generate_carbon_intensity_profile(ts)
    opt = StorageOptimizationAgent(CONFIG)
    pts = compute_carbon_pareto(
        opt,
        price_profile=prices,
        carbon_intensity_profile=ci,
        ambient_temp_profile=amb,
        load_profile_kw=loads,
        lambdas=(0.0, 0.5, 2.0, 10.0),
        mip_gap=0.0,
    )
    carbons = [p["carbon_emission_kg"] for p in pts]
    costs = [p["econ_cost_yuan"] for p in pts]
    # 允许极小浮点/热边界误差
    for i in range(len(pts) - 1):
        assert carbons[i + 1] <= carbons[i] + 0.5, f"碳排未非增：{carbons}"
        assert costs[i + 1] >= costs[i] - 0.5, f"成本未非减：{costs}"


def test_billing_reconciler_with_ancillary_and_v32_api(tmp_path, monkeypatch):
    df = load_load_data()
    ts = pd.to_datetime(df["timestamp"])
    sub = df[ts.dt.date.isin(sorted(ts.dt.date.unique())[:2])].copy()
    rep = reconcile_month_bill(sub, month="2024-07", enable_ancillary=True)
    assert rep.balanced is True and rep.reconciliation_error_yuan < 0.01
    assert rep.ancillary_net_yuan > 0.0

    monkeypatch.setenv("ENERGY_TS_DB_PATH", str(tmp_path / "v32_ts.sqlite"))
    monkeypatch.setattr(server, "_TS_STORE_INSTANCE", None)
    auth_mod = server.auth_mod
    monkeypatch.setattr(auth_mod, "_config_dir", lambda: str(tmp_path / "auth"))
    monkeypatch.setenv("ENERGY_AUTH_MODE", "env")
    monkeypatch.setenv("ADMIN_INITIAL_PASSWORD", "v32-test-password")
    monkeypatch.setattr(server, "AUTH", auth_mod.AuthStore())
    client = TestClient(server.app)
    tok = client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "v32-test-password"},
    ).json()["token"]
    hdr = {"Authorization": f"Bearer {tok}"}

    rs = client.post("/api/market/stack", headers=hdr, json={"date": "2024-07-15"})
    assert rs.status_code == 200, rs.text
    sd = rs.json()
    assert sd["ok"] is True and sd["ancillary_yuan"] > 0.0 and len(sd["reserve_reg_kw"]) == 96

    rp = client.post("/api/carbon/pareto", headers=hdr, json={"date": "2024-07-15", "lambdas": [0.0, 1.0, 5.0]})
    assert rp.status_code == 200, rp.text
    assert rp.json()["ok"] is True and len(rp.json()["points"]) == 3
    assert client.post("/api/carbon/pareto", headers=hdr, json={"lambdas": [0.0]}).status_code == 422
