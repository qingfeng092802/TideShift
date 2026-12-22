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

    xlsx = export_bill_excel(rep)
    assert len(xlsx) > 2000
    with zipfile.ZipFile(io.BytesIO(xlsx)) as zf:
        assert "xl/workbook.xml" in zf.namelist()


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
