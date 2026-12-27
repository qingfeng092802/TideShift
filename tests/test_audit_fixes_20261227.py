# -*- coding: utf-8 -*-
"""Regression tests for 2026-12-27 full-stack audit fixes (P0 + all P1)."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def isolated_env(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ENERGY_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("ENERGY_TS_DB_PATH", str(tmp_path / "ts.sqlite"))
    monkeypatch.setenv("ENERGY_AUTH_MODE", "persistent")
    monkeypatch.setenv("ADMIN_INITIAL_PASSWORD", "AdminTest#2026")
    monkeypatch.setenv("EDGE_PLAN_API_TOKEN", "edge-tok-reg")
    monkeypatch.setenv("EDGE_PLAN_SIGNING_SECRET", "edge-sign-reg")

    from backend import auth as auth_mod
    from backend import server as srv

    monkeypatch.setattr(auth_mod, "_config_dir", lambda: str(cfg_dir))
    monkeypatch.setattr(srv, "_TS_STORE_INSTANCE", None)
    monkeypatch.setattr(srv, "AUTH", auth_mod.AuthStore())

    orig_init = srv.AppState.__init__

    def _patched_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        self._SOLVE_DISK_DIR = str(tmp_path / "solve_cache")

    monkeypatch.setattr(srv.AppState, "__init__", _patched_init)
    srv._SESSIONS.clear()

    client = TestClient(srv.app, raise_server_exceptions=False)
    adm_tok = client.post(
        "/api/auth/login", json={"username": "admin", "password": "AdminTest#2026"}
    ).json()["token"]
    adm_hdr = {"Authorization": f"Bearer {adm_tok}"}

    r_cu = client.post(
        "/api/auth/users",
        headers=adm_hdr,
        json={"username": "vw_reg", "password": "ViewerPass#2026", "role": "viewer"},
    )
    assert r_cu.status_code == 200
    vw_tok = client.post(
        "/api/auth/login", json={"username": "vw_reg", "password": "ViewerPass#2026"}
    ).json()["token"]
    vw_hdr = {"Authorization": f"Bearer {vw_tok}"}

    yield client, srv, adm_hdr, vw_hdr
    store = srv._TS_STORE_INSTANCE
    if store is not None:
        try:
            store.close()
        except Exception:
            pass


def _wait_solve(client: TestClient, hdr: dict) -> dict:
    for _ in range(150):
        pr = client.get("/api/progress", headers=hdr).json()
        if not pr.get("running"):
            return pr
        time.sleep(0.1)
    raise AssertionError("solve timed out")


def test_be_p0_01_override_invalidates_cache_and_updates_billing(isolated_env):
    import io

    import openpyxl

    from src.utils.schedule_override import ScheduleOverrideDraft, persist_operator_override

    def _xlsx_summary(raw: bytes) -> dict:
        wb = openpyxl.load_workbook(io.BytesIO(raw), data_only=True)
        ws = wb[wb.sheetnames[0]]
        return {str(r[0]): r[1] for r in ws.iter_rows(values_only=True) if r and r[0] is not None and r[1] is not None}

    def _snap():
        dash = client.get("/api/page/dashboard", headers=adm_hdr).json()
        bill = client.post(
            "/api/billing/reconcile", headers=adm_hdr, json={"month": "2024-07", "demand_mode": "contract"}
        ).json()
        exp = client.get("/api/export/bill?month=2024-07&demand_mode=contract", headers=adm_hdr)
        assert exp.status_code == 200
        tr = client.get("/api/traces?limit=64", headers=adm_hdr).json()
        row = srv._get_ts_store()._conn.execute(
            "SELECT report_json FROM dispatch_runs WHERE date='2024-07-15' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        return dash, bill, _xlsx_summary(exp.content), tr, json.loads(row[0])

    client, srv, adm_hdr, _ = isolated_env
    s0 = client.post("/api/solve", headers=adm_hdr, json={"date": "2024-07-15", "force": True}).json()
    _wait_solve(client, adm_hdr)
    _dash_pre, bill_pre, xlsx_pre, tr_pre, rep_pre = _snap()
    assert len(rep_pre.get("applied_operator_override") or []) == 0
    assert xlsx_pre["无储能度电费(元)"] == bill_pre["no_storage_energy_bill_yuan"]

    r_ovr = client.post(
        "/api/schedule-override/confirm",
        headers=adm_hdr,
        json={
            "date": "2024-07-15",
            "start_hour": 14.0,
            "end_hour": 16.0,
            "load_scale": 0.2,
            "reason": "maintenance",
            "raw_text": "2024-07-15 14:00-16:00 20%",
        },
    )
    assert r_ovr.status_code == 200

    # First solve with force=false must miss old cache and recompute with override
    s1 = client.post("/api/solve", headers=adm_hdr, json={"date": "2024-07-15", "force": False}).json()
    assert s1["action"] == "started"
    assert s1["cache_key"] != s0["cache_key"]
    _wait_solve(client, adm_hdr)
    dash_f1, bill_f1, xlsx_f1, tr_f1, rep_f1 = _snap()

    # Second solve with force=false hits the new override-aware cache
    s2 = client.post("/api/solve", headers=adm_hdr, json={"date": "2024-07-15", "force": False}).json()
    assert s2["action"] == "cache_hit"
    _wait_solve(client, adm_hdr)
    dash_f2, bill_f2, xlsx_f2, tr_f2, rep_f2 = _snap()

    # Explicit force=true matches both force=false runs across dashboard/billing/xlsx/DB
    st = client.post("/api/solve", headers=adm_hdr, json={"date": "2024-07-15", "force": True}).json()
    assert st["action"] == "started"
    assert st["cache_key"] == s1["cache_key"]
    _wait_solve(client, adm_hdr)
    dash_t, bill_t, xlsx_t, tr_t, rep_t = _snap()

    for rep in (rep_f1, rep_f2, rep_t):
        assert len(rep.get("applied_operator_override") or []) == 8

    assert dash_f1["kpis"]["net"]["value"] == pytest.approx(dash_f2["kpis"]["net"]["value"])
    assert dash_f1["kpis"]["net"]["value"] == pytest.approx(dash_t["kpis"]["net"]["value"])
    assert dash_f1["waterfall"]["total"] == pytest.approx(dash_t["waterfall"]["total"])
    assert bill_f1["applied_operator_override_count"] == 8
    assert bill_f1["no_storage_energy_bill_yuan"] < bill_pre["no_storage_energy_bill_yuan"]
    assert bill_f1["no_storage_energy_bill_yuan"] == bill_f2["no_storage_energy_bill_yuan"]
    assert bill_f1["no_storage_energy_bill_yuan"] == bill_t["no_storage_energy_bill_yuan"]
    assert xlsx_f1["无储能度电费(元)"] == bill_f1["no_storage_energy_bill_yuan"]
    assert xlsx_f1["无储能度电费(元)"] == xlsx_f2["无储能度电费(元)"] == xlsx_t["无储能度电费(元)"]
    assert xlsx_f1["含储能购电费(元)"] == xlsx_f2["含储能购电费(元)"] == xlsx_t["含储能购电费(元)"]
    assert xlsx_f1["现金账单净节省(元)"] == xlsx_f2["现金账单净节省(元)"] == xlsx_t["现金账单净节省(元)"]
    # traces: real solves append ok records; cache_hit path does not emit a new trace (BE-P2-04)
    assert len(tr_f1["runs"]) == len(tr_pre["runs"]) + 1
    assert tr_f1["runs"][0]["status"] == "ok" and tr_f1["runs"][0]["kind"] == "solve"
    assert len(tr_f2["runs"]) == len(tr_f1["runs"])
    assert len(tr_t["runs"]) == len(tr_f1["runs"]) + 1
    assert tr_t["runs"][0]["status"] == "ok"

    # Bypass clear_solve_state(): digest alone must invalidate cache on a new override
    draft2 = ScheduleOverrideDraft(
        date="2024-07-15",
        start_hour=14.0,
        end_hour=16.0,
        load_scale=0.5,
        reason="maintenance-update",
        raw_text="2024-07-15 14:00-16:00 50%",
        requires_confirmation=False,
    )
    persist_operator_override(srv._get_ts_store(), draft2, site_id="default", actor="admin")
    s_bypass = client.post("/api/solve", headers=adm_hdr, json={"date": "2024-07-15", "force": False}).json()
    assert s_bypass["action"] == "started"
    assert s_bypass["cache_key"] != s1["cache_key"]
    _wait_solve(client, adm_hdr)


def test_global_p1_01_x_requested_with_and_csrf_cookie(isolated_env):
    client, _srv, _adm_hdr, _vw_hdr = isolated_env
    api_js = (ROOT / "web/js/api.js").read_text(encoding="utf-8")
    app_js = (ROOT / "web/js/app.js").read_text(encoding="utf-8")
    assert '"X-Requested-With": "TideShift"' in api_js
    assert app_js.count('"X-Requested-With": "TideShift"') >= 5

    c_cookie = TestClient(client.app)
    r_login = c_cookie.post(
        "/api/auth/login",
        json={"username": "admin", "password": "AdminTest#2026"},
        headers={"X-Auth-Mode": "cookie"},
    )
    assert r_login.status_code == 200
    assert c_cookie.post("/api/chat/clear", json={}).status_code == 403
    assert c_cookie.post("/api/chat/clear", json={}, headers={"X-Requested-With": "TideShift"}).status_code == 200


def test_be_p1_01_02_03_04_05_06_contracts(isolated_env):
    client, srv, adm_hdr, vw_hdr = isolated_env

    # BE-P1-01: NaN/Inf -> 422 (no 500)
    for path, raw in (
        ("/api/params", '{"price_peak": NaN}'),
        ("/api/params", '{"month_to_date_peak_kw": Infinity}'),
        ("/api/billing/reconcile", '{"dr_subsidy_yuan": NaN}'),
        ("/api/vpp/dispatch", '{"target_kw": NaN, "sites": [{"site_id": "s1"}]}'),
    ):
        r = client.post(path, headers={**adm_hdr, "Content-Type": "application/json"}, content=raw)
        assert r.status_code == 422, f"{path} {raw} -> {r.status_code}"

    # BE-P1-02: invalid date -> 422 (no 500)
    for path in (
        "/api/mpc/backtest",
        "/api/physics/compare",
        "/api/microgrid/simulate",
        "/api/market/stack",
        "/api/carbon/pareto",
    ):
        assert client.post(path, headers=adm_hdr, json={"date": "not-a-date"}).status_code == 422

    # BE-P1-03: negative power / negative bill cost -> 422
    r_sa = client.post(
        "/api/search/approve", headers=adm_hdr, json={"params": {"rated_power_kw": -500}}
    )
    assert r_sa.status_code == 422
    assert client.get("/api/export/bill?month=2024-07&hvac_cost_yuan=-99999", headers=adm_hdr).status_code == 422

    # BE-P1-04: malformed models -> 422, cross-origin empty key reuse blocked
    sess = srv._get_or_create_session("admin")
    sess.mp_state = {
        "providers": [
            {
                "id": "p1",
                "name": "ds",
                "base_url": "https://api.deepseek.com/v1",
                "api_key": "sk-dummy-secret",
                "api_format": "OpenAI",
                "models": ["deepseek-chat"],
            }
        ],
        "active_id": "p1",
    }
    assert (
        client.post(
            "/api/providers/test",
            headers=adm_hdr,
            json={"provider": {"models": 12345, "base_url": "https://api.deepseek.com/v1"}},
        ).status_code
        == 422
    )
    r_cross = client.post(
        "/api/providers/test",
        headers=adm_hdr,
        json={"provider": {"id": "p1", "base_url": "https://evil.example.com/v1", "api_key": "", "models": ["m"]}},
    )
    assert r_cross.status_code == 200 and r_cross.json()["ok"] is False
    assert "不同源" in r_cross.json()["msg"]

    # BE-P1-05: viewer denied on heavy/edge routes; admin & X-Edge-Token allowed
    assert client.post("/api/billing/reconcile", headers=vw_hdr, json={"month": "2024-07"}).status_code == 403
    assert client.get("/api/export/bill?month=2024-07", headers=vw_hdr).status_code == 403
    assert client.get("/api/edge/plans/latest", headers=vw_hdr).status_code == 403
    assert client.post("/api/billing/reconcile", headers=adm_hdr, json={"month": "2024-07"}).status_code == 200
    assert client.get("/api/edge/plans/latest", headers=adm_hdr).status_code == 200
    assert client.get("/api/edge/plans/latest", headers={"X-Edge-Token": "edge-tok-reg"}).status_code == 200

    # BE-P1-06: tampered audit chain -> readyz HTTP 503 with ok:false
    store = srv._get_ts_store()
    store._conn.execute("UPDATE audit_log SET detail_json='{\"tampered\":true}' WHERE seq=1")
    store._conn.commit()
    rz = client.get("/api/readyz")
    assert rz.status_code == 503 and rz.json()["ok"] is False


def test_p3_p1_04_worker_reports_persist_failure(isolated_env, monkeypatch):
    import solve_service as ss

    client, _srv, adm_hdr, _ = isolated_env
    old_p = ss._PERSIST_SITE_DAY

    def _boom(**kwargs):
        raise OSError("simulated disk full")

    ss.set_persist_hooks(persist_site_day=_boom, audit_safe=ss._AUDIT_SAFE, get_ts_store=ss._GET_TS_STORE)
    try:
        client.post("/api/solve", headers=adm_hdr, json={"date": "2024-07-16", "force": True})
        pr = _wait_solve(client, adm_hdr)
        assert pr["done"] is False
        assert pr["percent"] == 0
        assert pr["persisted"] is False
        assert "simulated disk full" in pr["error"]
    finally:
        ss.set_persist_hooks(persist_site_day=old_p, audit_safe=ss._AUDIT_SAFE, get_ts_store=ss._GET_TS_STORE)


def test_p3_p1_01_highs_cbc_hvac_gap_parity():
    from src.agents.storage_optimization_agent import StorageOptimizationAgent
    from src.data.data_loader import load_load_data
    from src.utils.config import CONFIG

    df = load_load_data()
    day = df[pd.to_datetime(df["timestamp"]).dt.date == pd.Timestamp("2024-07-15").date()].sort_values("timestamp")
    prices = day["price_yuan_per_kwh"].to_numpy(float)
    amb = day["ambient_temp_c"].to_numpy(float)
    loads = day["load_kw"].to_numpy(float)
    hvac = np.full(len(loads), 60.0)
    opt = StorageOptimizationAgent(CONFIG)
    r_h = opt.optimize(
        price_profile=prices,
        ambient_temp_profile=amb,
        initial_soc=0.50,
        load_profile_kw=loads,
        hvac_kw=hvac,
        optimize_demand=True,
        terminal_soc="cyclic",
    )
    inp = opt._prepare_inputs(
        price_profile=prices,
        ambient_temp_profile=amb,
        initial_soc=0.50,
        terminal_soc="cyclic",
        include_degradation_cost=True,
        dr_signal=None,
        load_profile_kw=loads,
        demand_cap_kw=None,
        month_to_date_peak_kw=None,
        optimize_demand=True,
        initial_temp_c=None,
        pv_profile_kw=None,
        deferrable_loads=None,
        export_price_profile=None,
        transformer_limit_kw=None,
        allow_export=None,
        export_limit_kw=None,
        curtail_penalty_yuan_per_kwh=None,
        enable_ancillary=None,
        ancillary_prices=None,
        da_commitment_kw=None,
        deviation_penalty_yuan_per_kwh=None,
        deviation_deadband_ratio=None,
        carbon_intensity_profile=None,
        carbon_price_yuan_per_kg=None,
        hvac_kw=hvac,
        time_limit_s=30,
        mip_gap=0.0001,
    )
    cp, dp, sv, deg_obj, st, tlh, ex = opt._solve_pulp(
        inp=inp,
        include_thermal_constraint=True,
        include_degradation_cost=True,
        soc_weighted_degradation=True,
        time_limit_s=30,
        mip_gap=0.0001,
    )
    r_c = opt._build_result(
        inp=inp,
        charge_power=cp,
        discharge_power=dp,
        soc_values=sv,
        deg_obj=deg_obj,
        solver_status=st,
        time_limit_hit=tlh,
        mip_gap=0.0001,
        extras=ex,
    )
    assert abs(r_h.net_revenue_yuan - r_c.net_revenue_yuan) < 0.01
    assert r_h.mip_gap_pct == pytest.approx(0.01)
    r_plain = opt.optimize(price_profile=prices, ambient_temp_profile=amb, initial_soc=0.50, terminal_soc="cyclic")
    assert r_plain.mip_gap_pct == pytest.approx(1.0)


def test_adaptive_mip_gap_thresholds():
    from src.agents.storage_optimization_agent import StorageOptimizationAgent
    from src.utils.config import CONFIG

    opt = StorageOptimizationAgent(CONFIG)
    n = CONFIG.battery.num_steps
    total_h = n * CONFIG.battery.time_step_hours
    prices = np.full(n, 1.0)
    amb = np.full(n, 25.0)
    zero_hvac = np.zeros(n)

    # base_bill == 100.0 (boundary <= 100) stays at 0.01 (1.0%)
    r_eq100 = opt.optimize(
        price_profile=prices, ambient_temp_profile=amb,
        load_profile_kw=np.full(n, 100.0 / total_h), hvac_kw=zero_hvac,
    )
    assert r_eq100.mip_gap_pct == pytest.approx(1.0)

    # base_bill == 500.0 (interior of (100, 10000)) scales to 1/500 = 0.002 (0.2%)
    r_mid = opt.optimize(
        price_profile=prices, ambient_temp_profile=amb,
        load_profile_kw=np.full(n, 500.0 / total_h), hvac_kw=zero_hvac,
    )
    assert r_mid.mip_gap_pct == pytest.approx(0.2)

    # base_bill == 20000.0 (>= 10000) clamps to floor 0.0001 (0.01%)
    r_hi = opt.optimize(
        price_profile=prices, ambient_temp_profile=amb,
        load_profile_kw=np.full(n, 20000.0 / total_h), hvac_kw=zero_hvac,
    )
    assert r_hi.mip_gap_pct == pytest.approx(0.01)

    # Non-microgrid keeps 0.01 (1.0%) even with large load_profile_kw (e.g. ancillary stacking)
    r_nomg = opt.optimize(
        price_profile=prices, ambient_temp_profile=amb,
        load_profile_kw=np.full(n, 20000.0 / total_h), enable_ancillary=True,
    )
    assert r_nomg.mip_gap_pct == pytest.approx(1.0)

    # Explicit mip_gap overrides adaptive rule
    r_exp = opt.optimize(
        price_profile=prices, ambient_temp_profile=amb,
        load_profile_kw=np.full(n, 20000.0 / total_h), hvac_kw=zero_hvac, mip_gap=0.005,
    )
    assert r_exp.mip_gap_pct == pytest.approx(0.5)


def test_p3_p1_02_03_05_modbus_edge_plans_and_no_future_leak(isolated_env):
    from src.adapters.modbus_tcp import ModbusTCPAdapter
    from src.agents.load_forecast_agent import NaiveBaselineForecaster
    from src.data.data_loader import load_load_data
    from src.utils.config import CONFIG

    # P3-P1-02: strict pymodbus 3.17 device_id= client
    class _Strict317:
        def read_holding_registers(self, address, count=1, device_id=1):
            class _R:
                registers = [500]

                def isError(self):
                    return False

            return _R()

        def write_register(self, address, value, device_id=1):
            class _R:
                registers = [value]

                def isError(self):
                    return False

            return _R()

    tel = ModbusTCPAdapter(CONFIG.battery, client=_Strict317(), write_enabled=True).read_telemetry("s1")
    assert tel.soc == pytest.approx(0.5)

    # P3-P1-03: targets_kw populated (96 pts) + idempotent GET + revision increments only on new dispatch_run
    client, _srv, adm_hdr, _ = isolated_env
    client.post("/api/solve", headers=adm_hdr, json={"date": "2024-07-15", "force": True})
    _wait_solve(client, adm_hdr)
    ep1 = client.get("/api/edge/plans/latest", headers={"X-Edge-Token": "edge-tok-reg"}).json()
    ep2 = client.get("/api/edge/plans/latest", headers={"X-Edge-Token": "edge-tok-reg"}).json()
    assert len(ep1["plan"]["targets_kw"]) == 96
    assert any(abs(x) > 0.1 for x in ep1["plan"]["targets_kw"])
    assert ep2["plan"]["revision"] == ep1["plan"]["revision"]
    client.post("/api/solve", headers=adm_hdr, json={"date": "2024-07-15", "force": True})
    _wait_solve(client, adm_hdr)
    ep3 = client.get("/api/edge/plans/latest", headers={"X-Edge-Token": "edge-tok-reg"}).json()
    assert ep3["plan"]["revision"] > ep2["plan"]["revision"]

    # P3-P1-05: NaiveBaselineForecaster empty history must not leak future mean
    df = load_load_data()
    only_future = df[pd.to_datetime(df["timestamp"]) >= pd.Timestamp("2024-07-15")].copy()
    tamp = only_future.copy()
    tamp["load_kw"] = 123456.0
    nb = NaiveBaselineForecaster()
    assert float(np.mean(nb.predict(only_future, "2024-07-15"))) == 0.0
    assert float(np.mean(nb.predict(tamp, "2024-07-15"))) == 0.0


def test_fe_p1_static_guards():
    app_js = (ROOT / "web/js/app.js").read_text(encoding="utf-8")
    pages_js = (ROOT / "web/js/pages.js").read_text(encoding="utf-8")
    css = (ROOT / "web/css/app.css").read_text(encoding="utf-8")
    assert app_js.count('setAttribute("closedby", "none")') >= 2
    assert 'onclick="location.reload()"' not in app_js
    assert not re.search(r"color:\s*var\(--accent\)", pages_js)
    assert "v4-ovr-sh" in pages_js and "v4-ovr-scale" in pages_js
    assert "font-variant-numeric: tabular-nums" in css
    assert 'html[data-theme="dark"] .pill-btn.emerald { background: #047857; }' in css
