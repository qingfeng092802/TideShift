# -*- coding: utf-8 -*-
"""v2.1 后端接线端到端测试：探针、需量/CBL 参数透传、MPC 影子、分位数门禁与审计链。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from backend import server
from src import __version__


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("ENERGY_TS_DB_PATH", str(tmp_path / "test_ts.sqlite"))
    monkeypatch.setattr(server, "_TS_STORE_INSTANCE", None)
    auth_mod = server.auth_mod
    monkeypatch.setattr(auth_mod, "_config_dir", lambda: str(tmp_path / "auth"))
    monkeypatch.setenv("ENERGY_AUTH_MODE", "env")
    monkeypatch.setenv("ADMIN_INITIAL_PASSWORD", "v21-test-password")
    monkeypatch.setattr(server, "AUTH", auth_mod.AuthStore())
    return TestClient(server.app)


def _login_headers(client):
    r = client.post("/api/auth/login", json={"username": "admin", "password": "v21-test-password"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def test_healthz_and_readyz_are_exempt(client):
    r1 = client.get("/api/healthz")
    assert r1.status_code == 200
    assert r1.json() == {"ok": True, "version": __version__}

    r2 = client.get("/api/readyz")
    assert r2.status_code == 200
    body = r2.json()
    assert body["ok"] is True and body["audit_chain_ok"] is True


def test_v21_endpoints_require_auth(client):
    assert client.get("/api/audit/verify").status_code == 401
    assert client.post("/api/mpc/backtest", json={}).status_code == 401
    assert client.post("/api/forecast/quantile", json={}).status_code == 401


def test_v21_params_cache_key_and_endpoints_end_to_end(client):
    hdr = _login_headers(client)
    s = server._get_or_create_session("admin")
    old_params = dict(s.params)
    try:
        k0 = server._cache_key_payload(s)
        r_p = client.post(
            "/api/params",
            headers=hdr,
            json={
                "optimize_demand_charge": True,
                "month_to_date_peak_kw": 2300.0,
                "dr_settlement_mode": "cbl",
            },
        )
        assert r_p.status_code == 200, r_p.text
        got_p = r_p.json()["params"]
        assert got_p["optimize_demand_charge"] is True
        assert got_p["month_to_date_peak_kw"] == 2300.0
        assert got_p["dr_settlement_mode"] == "cbl"
        k1 = server._cache_key_payload(s)
        assert k1 != k0

        # 非法负需量须被拒
        r_bad = client.post("/api/params", headers=hdr, json={"month_to_date_peak_kw": -10.0})
        assert r_bad.status_code == 422

        # 分位数预测 + 数据体检
        r_q = client.post("/api/forecast/quantile", headers=hdr, json={"date": "2024-07-30", "val_days": 2})
        assert r_q.status_code == 200, r_q.text
        qd = r_q.json()
        assert qd["ok"] is True
        assert qd["model_used"] in ("xgb_direct", "naive_baseline")
        assert len(qd["p50_load_kw"]) == 96
        assert qd["dataset_quality"]["ok"] is True

        # MPC 单日影子回测
        r_m = client.post(
            "/api/mpc/backtest",
            headers=hdr,
            json={"date": "2024-07-30", "horizon_steps": 8, "compute_attribution": False},
        )
        assert r_m.status_code == 200, r_m.text
        md = r_m.json()
        assert md["ok"] is True and md["mode"] == "shadow" and md["steps"] == 96

        # 审计链验证（上面 mpc/backtest 已写入 1 条留痕）
        r_a = client.get("/api/audit/verify", headers=hdr)
        assert r_a.status_code == 200
        assert r_a.json()["ok"] is True and r_a.json()["count"] >= 1
    finally:
        with s.lock:
            s.params = old_params
