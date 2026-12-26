# -*- coding: utf-8 -*-
"""Phase 3（P3-1 ~ P3-4）生产就绪验收测试。"""
from __future__ import annotations

import csv
import sqlite3
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from scripts.export_shadow_report import export_shadow_report
from src.data.ts_store import TSStore
from src.engine.mpc_runner import MPCConfig, MPCRunner
from src.utils.config import CONFIG
from src.utils.market_rules import DEFAULT_GD_2026_PATH, load_market_rule_pack
from src.utils.schedule_override import parse_operator_override


def test_p3_1_gd_2026_rule_pack_and_unverified_guard(tmp_path):
    pack = load_market_rule_pack(DEFAULT_GD_2026_PATH)
    assert pack.pack_id == "gd_2026_v1"
    assert pack.region["demand_contract_min_ratio"] == pytest.approx(0.40)
    assert pack.region["demand_over_penalty_threshold"] == pytest.approx(1.05)
    assert pack.region["high_load_factor_kwh_per_kva"] == pytest.approx(260.0)
    assert pack.region["high_load_factor_discount"] == pytest.approx(0.90)
    assert pack.participation_thresholds_mw["independent_user_annual_dr_min"] == pytest.approx(0.02)
    assert pack.participation_thresholds_mw["vpp_spot_energy_min"] == pytest.approx(1.0)
    assert pack.participation_thresholds_mw["vpp_dr_city_min"] == pytest.approx(5.0)
    assert pack.dr_rules_233["max_effective_ratio_R3"] == pytest.approx(1.20)
    for k in (
        "dr_rules_233.effective_lower_bound_R1",
        "dr_rules_233.assessment_param_R2",
        "dr_rules_233.interruptible_capacity_fee_P6",
        "dr_rules_233.coeff_M1",
        "dr_rules_233.exemption_ratio_N1",
        "dr_rules_233.user_surcharge_cap_Q1",
        "dr_rules_233.holiday_discount_K",
    ):
        assert k in pack.unverified_fields

    with pytest.raises(ValueError, match="effective_lower_bound_R1"):
        load_market_rule_pack(DEFAULT_GD_2026_PATH, require_verified_dr_assessment=True)

    # 全部核实填实后必须通过校验
    filled = tmp_path / "gd_verified.yaml"
    txt = DEFAULT_GD_2026_PATH.read_text(encoding="utf-8").replace(": null", ": 1")
    filled.write_text(txt, encoding="utf-8")
    ok_pack = load_market_rule_pack(filled, require_verified_dr_assessment=True)
    assert ok_pack.unverified_fields == ()


def test_p3_1_mpc_dr_rebound_demand_coupling():
    """DR 放电 2h + 紧接低谷补电：启用需量耦合后不顶破当月最大需量且净收益非负。"""
    n = 32  # 8 小时（15min 粒度）
    ts = pd.date_range("2026-07-21 12:00", periods=n, freq="15min").to_pydatetime().tolist()
    prices = np.concatenate([np.full(8, 1.30), np.full(24, 0.25)])
    ambients = np.full(n, 30.0)
    loads = np.concatenate([np.full(8, 1400.0), np.full(24, 1100.0)])
    dr_events = [{"start_idx": 0, "end_idx": 8, "target_kw": 500.0, "subsidy_per_kwh": 2.0, "dr_type": "peak_shaving"}]
    mtd_peak = 1400.0

    runner = MPCRunner(CONFIG, MPCConfig(horizon_steps=16, optimize_demand=True, mode="shadow"))
    res = runner.run_backtest(
        timestamps=ts,
        prices=prices,
        ambients=ambients,
        actual_loads=loads,
        initial_soc=0.65,
        initial_mtd_peak_kw=mtd_peak,
        dr_events=dr_events,
        compute_attribution=False,
    )
    assert res.new_month_peak_kw <= mtd_peak + 1e-2
    assert res.actual_demand_delta_yuan == pytest.approx(0.0, abs=1e-2)
    assert res.actual_net_yuan >= 0.0


def test_p3_2_schedule_override_parse_and_confirm(tmp_path, monkeypatch):
    d1 = parse_operator_override("明天停产，负荷降至 20%", default_date="2026-12-26")
    assert d1.date == "2026-12-27" and d1.load_scale == pytest.approx(0.20) and d1.requires_confirmation is True
    d2 = parse_operator_override("2026-12-27 08:00-18:00 检修限负荷 30%", default_date="2026-12-26")
    assert d2.date == "2026-12-27" and d2.start_hour == 8.0 and d2.end_hour == 18.0
    assert d2.load_scale == pytest.approx(0.30) and d2.reason == "maintenance"
    d3 = parse_operator_override("周六加班负荷提升至 120%", default_date="2026-12-25")
    assert d3.date == "2026-12-26" and d3.load_scale == pytest.approx(1.20) and d3.reason == "overtime"

    backend_dir = str(Path(__file__).resolve().parents[1] / "backend")
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)
    import server  # type: ignore[import-not-found]

    db_path = tmp_path / "p3_ts.sqlite"
    auth_dir = tmp_path / "p3_auth"
    monkeypatch.setenv("ENERGY_TS_DB_PATH", str(db_path))
    monkeypatch.setattr(server, "_TS_STORE_INSTANCE", None)
    monkeypatch.setattr(server.auth_mod, "_config_dir", lambda: str(auth_dir))
    monkeypatch.setenv("ENERGY_AUTH_MODE", "persistent")
    monkeypatch.setenv("ADMIN_INITIAL_PASSWORD", "p3-admin-pass-123")
    monkeypatch.setattr(server, "AUTH", server.auth_mod.AuthStore())

    client = TestClient(server.app)
    admin_tok = client.post(
        "/api/auth/login", json={"username": "admin", "password": "p3-admin-pass-123"}
    ).json()["token"]
    admin_hdr = {"Authorization": f"Bearer {admin_tok}"}
    assert (
        client.post(
            "/api/auth/users",
            headers=admin_hdr,
            json={"username": "ops_p3", "password": "ops-password-123", "role": "operator", "must_change": False},
        ).status_code
        == 200
    )
    ops_tok = client.post(
        "/api/auth/login", json={"username": "ops_p3", "password": "ops-password-123"}
    ).json()["token"]
    ops_hdr = {"Authorization": f"Bearer {ops_tok}"}

    # 1) parse 仅返回草案，不得写库
    r_parse = client.post(
        "/api/schedule-override/parse",
        headers=ops_hdr,
        json={"text": "2026-12-27 08:00-10:00 检修限负荷 30%", "default_date": "2026-12-26"},
    )
    assert r_parse.status_code == 200, r_parse.text
    draft = r_parse.json()["draft"]
    assert draft["requires_confirmation"] is True
    assert server._get_ts_store().query_beliefs_as_of(
        "default:operator_override", as_of="2027-01-01T00:00:00", source="operator_override"
    ) == []

    # 2) confirm 后写入 beliefs 与 audit_log（真实 actor），且可按 as_of 查回
    confirm_payload = {
        **draft,
        "start_hour": int(draft["start_hour"]),
        "end_hour": int(draft["end_hour"]),
        "site_id": "default",
    }
    r_conf = client.post("/api/schedule-override/confirm", headers=ops_hdr, json=confirm_payload)
    assert r_conf.status_code == 200, r_conf.text
    assert r_conf.json()["slots_written"] == 8
    beliefs = server._get_ts_store().query_beliefs_as_of(
        "default:operator_override", as_of="2027-01-01T00:00:00", source="operator_override"
    )
    assert len(beliefs) == 8 and beliefs[0]["value"] == pytest.approx(0.30)

    con = sqlite3.connect(str(db_path))
    try:
        actors = [
            r[0]
            for r in con.execute(
                "SELECT actor FROM audit_log WHERE action='schedule_override_confirm'"
            ).fetchall()
        ]
        assert actors == ["ops_p3"]
    finally:
        con.close()


def test_p3_4_export_shadow_report_ready_and_hold(tmp_path):
    db_ok = tmp_path / "shadow_ok.sqlite"
    store = TSStore(str(db_ok))
    ts = pd.date_range("2026-12-01 00:00", periods=4, freq="15min")
    df = pd.DataFrame({
        "timestamp": ts,
        "load_kw": [1000.0, 1100.0, 1200.0, 1300.0],
        "price_yuan_per_kwh": [0.3, 0.3, 0.8, 1.2],
        "ambient_temp_c": [25.0, 25.0, 26.0, 27.0],
    })
    store.register_site("default", "演示站")
    store.upsert_meter_df("default", df)
    for t_i, v in zip(ts, [1000.0, 1100.0, 1200.0, 1300.0], strict=False):
        iso = t_i.isoformat()
        store.write_belief("default:load_kw", iso, iso, v, source="meter")
        fc_bt = (t_i - pd.Timedelta(minutes=15)).isoformat()
        store.write_belief("default:load_kw", iso, fc_bt, v * 1.05, source="mpc_forecast")
    store.record_dispatch_run(
        run_id="r1", site_id="default", date="2026-12-01", caliber_version=2, params={}, report={}
    )
    store.append_shadow_rows(
        "r1",
        [
            {
                "timestamp": t_i.isoformat(),
                "planned_p_kw": 200.0,
                "executed_p_kw": 198.0,
                "soc_after": 0.5,
                "temp_after_c": 28.0,
                "actual_grid_kw": 900.0,
                "fallback_used": False,
            }
            for t_i in ts
        ],
    )
    store.append_audit("ops_1", "mpc_backtest", {"ok": True})
    store.close()

    rep_ok = export_shadow_report(db_ok, tmp_path / "out_ok", expected_steps=4)
    assert rep_ok["verdict"] == "READY_FOR_AUTO"
    assert rep_ok["comm_availability_pct"] == pytest.approx(100.0)
    assert rep_ok["forecast_mape_pct"] == pytest.approx(5.0, abs=0.01)
    assert Path(rep_ok["md_path"]).exists()
    with Path(rep_ok["csv_path"]).open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 4

    # 篡改审计链并含回退拍 -> HOLD_IN_SHADOW
    db_bad = tmp_path / "shadow_bad.sqlite"
    store_b = TSStore(str(db_bad))
    store_b.upsert_meter_df("default", df)
    store_b.record_dispatch_run(
        run_id="r2", site_id="default", date="2026-12-01", caliber_version=2, params={}, report={}
    )
    store_b.append_shadow_rows(
        "r2",
        [
            {
                "timestamp": ts[0].isoformat(),
                "planned_p_kw": 200.0,
                "executed_p_kw": 0.0,
                "soc_after": 0.5,
                "temp_after_c": 28.0,
                "actual_grid_kw": 1000.0,
                "fallback_used": True,
            },
        ],
    )
    store_b.append_audit("ops_1", "mpc_backtest", {"ok": True})
    store_b.close()
    con = sqlite3.connect(str(db_bad))
    con.execute("UPDATE audit_log SET detail_json='{\"tampered\":1}'")
    con.commit()
    con.close()

    rep_bad = export_shadow_report(db_bad, tmp_path / "out_bad")
    assert rep_bad["verdict"] == "HOLD_IN_SHADOW"
    assert rep_bad["audit_chain_ok"] is False
