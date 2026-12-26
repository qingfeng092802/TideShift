# -*- coding: utf-8 -*-
"""Phase 3.2 月度 Bid-to-Bill 守恒对账单、Excel 导出与 API 端到端测试。"""
from __future__ import annotations

import io
import zipfile

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from backend import server
from src.data.data_loader import load_load_data
from src.engine.billing_reconciler import export_bill_excel, reconcile_month_bill


def test_reconcile_month_bill_identity_and_excel():
    df = load_load_data()
    ts = pd.to_datetime(df["timestamp"])
    month = str(ts.dt.strftime("%Y-%m").iloc[0])
    # 截取前 4 天做快速守恒断言
    first_days = sorted(ts.dt.date.unique())[:4]
    sub = df[ts.dt.date.isin(first_days)].copy()
    rep = reconcile_month_bill(
        sub,
        month=month,
        dr_subsidy_yuan=120.5,
        dr_penalty_yuan=20.5,
        hvac_cost_yuan=45.0,
    )
    assert rep.days_count == 4
    assert rep.balanced is True
    assert rep.reconciliation_error_yuan < 0.01
    assert rep.dr_net_yuan == pytest.approx(100.0)
    assert rep.hvac_cost_yuan == pytest.approx(45.0)
    assert rep.cash_bill is not None
    assert not hasattr(rep.cash_bill, "degradation_cost_yuan")
    assert rep.cash_bill.cash_balanced is True
    assert rep.cash_bill.cash_reconciliation_error_yuan < 0.01
    assert rep.project_economics is not None
    assert rep.project_economics.net_economic_saving_yuan == round(
        rep.cash_bill.cash_saving_yuan - rep.degradation_cost_yuan, 2
    )
    assert rep.skipped_incomplete_days == []
    assert rep.incomplete_day_warnings == []

    # 构造不完整日（第 5 天仅保留 40 个时槽）必须显式记录警告，不再静默丢弃
    fifth_day = sorted(ts.dt.date.unique())[4]
    incomplete_part = df[ts.dt.date == fifth_day].sort_values("timestamp").iloc[:40].copy()
    rep_inc = reconcile_month_bill(pd.concat([sub, incomplete_part], ignore_index=True), month=month)
    assert rep_inc.days_count == 4
    assert rep_inc.skipped_incomplete_days == [str(fifth_day)]
    assert len(rep_inc.incomplete_day_warnings) == 1
    assert str(fifth_day) in rep_inc.incomplete_day_warnings[0]
    assert "40/96" in rep_inc.incomplete_day_warnings[0]

    xlsx = export_bill_excel(rep_inc)
    assert len(xlsx) > 2000
    with zipfile.ZipFile(io.BytesIO(xlsx)) as zf:
        assert "xl/workbook.xml" in zf.namelist()
    summary_df = pd.read_excel(io.BytesIO(xlsx), sheet_name="月度汇总")
    items = set(summary_df["项目"].astype(str).tolist())
    assert "【现金账单汇总】" in items
    assert "【项目经济性汇总】" in items
    assert "跳过的不完整日" in items


def test_v31_sizing_and_billing_api(tmp_path, monkeypatch):
    monkeypatch.setenv("ENERGY_TS_DB_PATH", str(tmp_path / "v31_ts.sqlite"))
    monkeypatch.setattr(server, "_TS_STORE_INSTANCE", None)
    auth_mod = server.auth_mod
    monkeypatch.setattr(auth_mod, "_config_dir", lambda: str(tmp_path / "auth"))
    monkeypatch.setenv("ENERGY_AUTH_MODE", "env")
    monkeypatch.setenv("ADMIN_INITIAL_PASSWORD", "v31-test-password")
    monkeypatch.setattr(server, "AUTH", auth_mod.AuthStore())
    client = TestClient(server.app)

    tok = client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "v31-test-password"},
    ).json()["token"]
    hdr = {"Authorization": f"Bearer {tok}"}

    rs = client.post(
        "/api/sizing/run",
        headers=hdr,
        json={"power_mw_grid": [0.5], "duration_hours_grid": [2.0], "max_rep_days": 2},
    )
    assert rs.status_code == 200, rs.text
    assert rs.json()["ok"] is True and rs.json()["best"]["power_mw"] == 0.5

    # 非法月份格式须被 422 拦截（防路径注入）
    assert client.post("/api/billing/reconcile", headers=hdr, json={"month": "2024/../../etc"}).status_code == 422
    assert client.get("/api/export/bill?month=bad", headers=hdr).status_code == 422

    rb = client.post("/api/billing/reconcile", headers=hdr, json={"month": "2024-07", "demand_mode": "actual"})
    assert rb.status_code == 200, rb.text
    bd = rb.json()
    assert bd["ok"] is True and bd["balanced"] is True

    re_x = client.get("/api/export/bill?month=2024-07&demand_mode=contract", headers=hdr)
    assert re_x.status_code == 200
    assert "spreadsheetml.sheet" in re_x.headers["content-type"]
    assert len(re_x.content) > 2000


def test_b4_05_hvac_in_milp_and_no_double_billing():
    """B4-05：MILP 显式传入 hvac_kw 时电网平衡与账单准确包含 HVAC 且不重复计费。"""
    import numpy as np

    from src.agents.storage_optimization_agent import StorageOptimizationAgent
    from src.utils.config import CONFIG

    df = load_load_data()
    ts = pd.to_datetime(df["timestamp"])
    month = str(ts.dt.strftime("%Y-%m").iloc[0])
    first_days = sorted(ts.dt.date.unique())[:2]
    sub = df[ts.dt.date.isin(first_days)].copy()
    day = sub[pd.to_datetime(sub["timestamp"]).dt.date == first_days[0]].sort_values("timestamp")
    prices = day["price_yuan_per_kwh"].to_numpy(dtype=float)
    amb = day["ambient_temp_c"].to_numpy(dtype=float)
    loads = day["load_kw"].to_numpy(dtype=float)
    hvac = np.full(len(loads), 50.0)
    dt = float(CONFIG.battery.time_step_hours)

    opt = StorageOptimizationAgent(CONFIG)
    res_hv = opt.optimize(
        price_profile=prices,
        ambient_temp_profile=amb,
        load_profile_kw=loads,
        hvac_kw=hvac,
        optimize_demand=True,
    )
    assert res_hv.hvac_included_in_grid is True
    assert res_hv.grid_import_kw is not None and res_hv.grid_export_kw is not None
    expected_net_grid = loads + hvac + res_hv.charge_power_kw - res_hv.discharge_power_kw
    assert np.allclose(res_hv.grid_import_kw - res_hv.grid_export_kw, expected_net_grid, atol=1e-2)
    assert res_hv.microgrid_bill_yuan == pytest.approx(float(np.sum(res_hv.grid_import_kw * prices * dt)), abs=0.05)

    # 双账本防重复计费：含 hvac_kw 列时 hvac_cost_yuan 自动归零，残差 < 0.01
    sub_hv = sub.copy()
    sub_hv["hvac_kw"] = 50.0
    rep_auto = reconcile_month_bill(sub_hv, month=month, hvac_cost_yuan=999.0)
    assert rep_auto.hvac_included_in_grid is True
    assert rep_auto.cash_bill is not None
    assert rep_auto.cash_bill.hvac_cost_yuan == 0.0
    assert rep_auto.cash_bill.cash_balanced is True
    assert rep_auto.cash_bill.cash_reconciliation_error_yuan < 0.01

    # 显式传入 hvac_included_in_grid=True 时同样不得二次叠加 hvac_cost_yuan
    rep_flag = reconcile_month_bill(sub, month=month, hvac_cost_yuan=88.0, hvac_included_in_grid=True)
    assert rep_flag.hvac_included_in_grid is True
    assert rep_flag.cash_bill is not None
    assert rep_flag.cash_bill.hvac_cost_yuan == 0.0
    assert rep_flag.cash_bill.cash_balanced is True
    assert rep_flag.cash_bill.cash_reconciliation_error_yuan < 0.01
