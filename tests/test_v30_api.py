# -*- coding: utf-8 -*-
"""Phase 3.0 & 3.1 API 端到端测试：2-RC/扩展老化对比、寻优试算与审批、光储充微网。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from backend import server
from src.agents import parameter_search_agent as psa


@pytest.fixture()
def v3_client(tmp_path, monkeypatch):
    monkeypatch.setenv("ENERGY_TS_DB_PATH", str(tmp_path / "v3_ts.sqlite"))
    monkeypatch.setattr(server, "_TS_STORE_INSTANCE", None)
    auth_mod = server.auth_mod
    monkeypatch.setattr(auth_mod, "_config_dir", lambda: str(tmp_path / "auth"))
    monkeypatch.setenv("ENERGY_AUTH_MODE", "env")
    monkeypatch.setenv("ADMIN_INITIAL_PASSWORD", "v30-test-password")
    monkeypatch.setattr(server, "AUTH", auth_mod.AuthStore())
    client = TestClient(server.app)
    r = client.post("/api/auth/login", json={"username": "admin", "password": "v30-test-password"})
    assert r.status_code == 200
    hdr = {"Authorization": f"Bearer {r.json()['token']}"}
    return client, hdr


def test_physics_compare_endpoint(v3_client):
    client, hdr = v3_client
    r = client.post(
        "/api/physics/compare",
        headers=hdr,
        json={
            "date": "2024-07-30",
            "hvac_cop": 3.0,
            "hvac_setpoint_c": 28.0,
            "enable_temp_aging": True,
            "enable_calendar_aging": True,
        },
    )
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ok"] is True
    assert len(d["rc1"]["temp_c"]) == 96
    assert len(d["rc2"]["core_temp_c"]) == 96
    assert d["rc2"]["hvac_energy_kwh"] >= 0.0
    assert d["degradation"]["calendar_ext_yuan"] > 0.0


def test_search_run_and_approve_flow(v3_client, monkeypatch):
    client, hdr = v3_client

    class _FakeAgent:
        def __init__(self, **_kwargs):
            pass

        def run(self, date: str, historical_data=None):
            c0 = psa.Candidate(params={}, net_revenue_yuan=1300.0, max_temp_c=44.5, source="default", stage="search")
            c1 = psa.Candidate(
                params={"soc_min": 0.15, "soc_max": 0.90},
                net_revenue_yuan=1355.0,
                max_temp_c=44.8,
                source="heuristic",
                stage="verify",
            )
            return psa.SearchReport(
                date=date,
                candidates=[c0, c1],
                winner=c1,
                verified_winner=c1,
                agent_won=True,
                improvement_yuan=55.0,
                improvement_pct=4.23,
                verdict="独立复验胜出",
                used_steps=1,
                stopped_by="budget",
                elapsed_s=0.1,
            )

    monkeypatch.setattr(psa, "ParameterSearchAgent", _FakeAgent)
    r = client.post("/api/search/run", headers=hdr, json={"date": "2024-07-30", "max_steps": 2})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["approved"] is False and body["agent_won"] is True
    assert body["winner_params"] == {"soc_min": 0.15, "soc_max": 0.90}

    # 非法 SOC 区间须返回 422
    bad_approve = client.post(
        "/api/search/approve",
        headers=hdr,
        json={"params": {"soc_min": 0.9, "soc_max": 0.2}},
    )
    assert bad_approve.status_code == 422

    # 合法参数采纳并恢复默认
    s = server._get_or_create_session("admin")
    old_params = dict(s.params)
    try:
        ra = client.post("/api/search/approve", headers=hdr, json={"params": body["winner_params"]})
        assert ra.status_code == 200, ra.text
        assert s.params["soc_min"] == 15.0
    finally:
        with s.lock:
            s.params = old_params


def test_microgrid_simulate_endpoint(v3_client):
    client, hdr = v3_client
    r = client.post(
        "/api/microgrid/simulate",
        headers=hdr,
        json={
            "date": "2024-07-15",
            "pv_capacity_kwp": 800.0,
            "allow_export": False,
            "enable_dynamic_capacity": True,
            "deferrable_loads": [
                {"name": "EV超充", "start_hour": 8, "end_hour": 20, "max_power_kw": 400, "energy_kwh": 600},
            ],
        },
    )
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ok"] is True
    assert d["backfeed_violation_steps"] == 0
    assert d["pv_used_kwh"] > 0.0
    assert len(d["grid_import_kw"]) == 96
    assert d["transformer_limit_kw"] is not None
    assert d["grid_peak_kw"] <= d["transformer_limit_kw"] + 0.5
