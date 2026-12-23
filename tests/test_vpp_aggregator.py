# -*- coding: utf-8 -*-
"""Phase 3.4 多站 VPP FlexEnvelope 聚合与故障重分配测试。"""
from __future__ import annotations

from fastapi.testclient import TestClient

from backend import server
from src.engine.vpp_aggregator import SiteState, aggregate_envelopes, dispatch_vpp_target


def test_vpp_aggregation_derate_and_fault_reallocation():
    sites = [
        SiteState("A", 1000.0, 2000.0, soc=0.60, marginal_deg_cost_yuan_per_kwh=0.20),
        SiteState("B", 1000.0, 2000.0, soc=0.60, rack_fault_bitmap=1, marginal_deg_cost_yuan_per_kwh=0.10),
        SiteState("C", 1000.0, 2000.0, soc=0.60, cell_v_diff_mv=200.0, marginal_deg_cost_yuan_per_kwh=0.30),
    ]
    env = aggregate_envelopes(sites)
    # A=1000, B=0(故障锁定), C=500(压差降额50%)
    assert env.total_up_kw == 1500.0
    assert env.sites[1].fault_locked is True
    assert env.sites[2].derated is True

    # 下发 1200kW：先给健康低成本 A=1000，剩余 200 自动转给 C
    res = dispatch_vpp_target(sites, 1200.0)
    assert res.allocations["B"] == 0.0
    assert res.allocations["A"] == 1000.0
    assert res.allocations["C"] == 200.0
    assert res.shortfall_kw == 0.0

    # 超包络指令 1800kW 显式上报缺额 300kW
    res_over = dispatch_vpp_target(sites, 1800.0)
    assert res_over.allocated_kw == 1500.0
    assert res_over.shortfall_kw == 300.0


def test_v33_sites_and_vpp_api(tmp_path, monkeypatch):
    monkeypatch.setenv("ENERGY_TS_DB_PATH", str(tmp_path / "v33_ts.sqlite"))
    monkeypatch.setattr(server, "_TS_STORE_INSTANCE", None)
    auth_mod = server.auth_mod
    monkeypatch.setattr(auth_mod, "_config_dir", lambda: str(tmp_path / "auth"))
    monkeypatch.setenv("ENERGY_AUTH_MODE", "env")
    monkeypatch.setenv("ADMIN_INITIAL_PASSWORD", "v33-test-password")
    monkeypatch.setattr(server, "AUTH", auth_mod.AuthStore())
    client = TestClient(server.app)
    tok = client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "v33-test-password"},
    ).json()["token"]
    hdr = {"Authorization": f"Bearer {tok}"}

    assert client.post("/api/sites", headers=hdr, json={"site_id": "s1", "name": "一号站"}).status_code == 200
    assert len(client.get("/api/sites", headers=hdr).json()["sites"]) == 1

    rv = client.post(
        "/api/vpp/dispatch",
        headers=hdr,
        json={
            "target_kw": 800.0,
            "sites": [
                {"site_id": "s1", "rated_power_kw": 500, "rated_capacity_kwh": 1000, "soc": 0.6},
                {"site_id": "s2", "rated_power_kw": 500, "rated_capacity_kwh": 1000, "soc": 0.6},
            ],
        },
    )
    assert rv.status_code == 200, rv.text
    assert rv.json()["shortfall_kw"] == 0.0
