# -*- coding: utf-8 -*-
"""Phase 3 & Batch 3（B3-01 ~ B3-05）生产就绪与硬门禁验收测试。"""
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
from src.data.data_loader import load_load_data
from src.data.ts_store import TSStore
from src.engine.billing_reconciler import reconcile_month_bill
from src.engine.edge_store import EdgeStore
from src.engine.mpc_runner import MPCConfig, MPCRunner
from src.utils.config import CONFIG
from src.utils.market_rules import DEFAULT_GD_2026_PATH, _parse_yaml_subset, load_market_rule_pack
from src.utils.schedule_override import apply_operator_overrides, parse_operator_override


def test_p3_1_gd_2026_rule_pack_and_unverified_guard(tmp_path):
    pack = load_market_rule_pack(DEFAULT_GD_2026_PATH)
    assert pack.pack_id == "gd_2026_v1"
    assert pack.region["demand_contract_min_ratio"] == pytest.approx(0.40)
    assert pack.region["demand_over_penalty_threshold"] == pytest.approx(1.05)
    assert pack.region["high_load_factor_kwh_per_kva"] == pytest.approx(260.0)
    assert pack.region["high_load_factor_discount"] == pytest.approx(0.90)
    raw_yaml = DEFAULT_GD_2026_PATH.read_text(encoding="utf-8")
    assert "提前 5 个工作日" in raw_yaml
    assert "提前 15 个工作日" not in raw_yaml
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

    filled = tmp_path / "gd_verified.yaml"
    filled.write_text(raw_yaml.replace(": null", ": 1"), encoding="utf-8")
    ok_pack = load_market_rule_pack(filled, require_verified_dr_assessment=True)
    assert ok_pack.unverified_fields == ()

    # B3-03：兜底 YAML 解析器同名子键回归 + 与 PyYAML 一致性
    dup_yaml = (
        "a:\n"
        "  items:\n"
        "    k: 1\n"
        "b:\n"
        "  items:\n"
        "    - x\n"
        "    - y\n"
    )
    parsed = _parse_yaml_subset(dup_yaml)
    assert parsed["a"]["items"] == {"k": 1}
    assert parsed["b"]["items"] == ["x", "y"]
    try:
        import yaml  # type: ignore[import-untyped]

        assert _parse_yaml_subset(raw_yaml) == yaml.safe_load(raw_yaml)
    except ImportError:
        pass


def test_p3_1_mpc_dr_rebound_demand_coupling():
    """DR 放电 2h + 紧接低谷补电：启用需量耦合后不顶破当月最大需量且净收益非负。"""
    n = 32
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


def test_b3_01_override_verbatim_roundtrip_and_solve_consumption(tmp_path, monkeypatch):
    """原样回传 parse 返回的 14.5/16.5 JSON -> confirm 200 -> 负荷真乘 0.30；load_scale=2.6 通过。"""
    d1 = parse_operator_override("明天停产，负荷降至 20%", default_date="2026-12-26")
    assert d1.date == "2026-12-27" and d1.load_scale == pytest.approx(0.20) and d1.requires_confirmation is True
    d3 = parse_operator_override("周六加班负荷提升至 120%", default_date="2026-12-25")
    assert d3.date == "2026-12-26" and d3.load_scale == pytest.approx(1.20) and d3.reason == "overtime"

    backend_dir = str(Path(__file__).resolve().parents[1] / "backend")
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)
    import server  # type: ignore[import-not-found]

    db_path = tmp_path / "b301_ts.sqlite"
    auth_dir = tmp_path / "b301_auth"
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

    # 原样回传 parse 得到的 14.5 / 16.5（禁止 int 强转绕过）
    r_parse = client.post(
        "/api/schedule-override/parse",
        headers=ops_hdr,
        json={"text": "2026-12-28 14:30-16:30 检修限负荷 30%", "default_date": "2026-12-26"},
    )
    assert r_parse.status_code == 200, r_parse.text
    draft = r_parse.json()["draft"]
    assert draft["start_hour"] == 14.5 and draft["end_hour"] == 16.5
    assert draft["requires_confirmation"] is True
    assert (
        server._get_ts_store().query_beliefs_as_of(
            "default:operator_override", as_of="2027-01-01T00:00:00", source="operator_override"
        )
        == []
    )

    r_conf = client.post("/api/schedule-override/confirm", headers=ops_hdr, json={**draft, "site_id": "default"})
    assert r_conf.status_code == 200, r_conf.text
    assert r_conf.json()["slots_written"] == 8

    # 验证非 15min 对齐被 400 拒绝，load_scale=2.6 通过
    bad_align = {**draft, "start_hour": 14.1, "end_hour": 16.5}
    assert client.post("/api/schedule-override/confirm", headers=ops_hdr, json=bad_align).status_code == 400
    ok_high = {**draft, "date": "2026-12-29", "load_scale": 2.6}
    assert client.post("/api/schedule-override/confirm", headers=ops_hdr, json=ok_high).status_code == 200

    # 验证求解输入在 14:30-16:30 槽位负荷确实乘以 0.30
    ts = pd.date_range("2026-12-28 00:00", periods=96, freq="15min")
    raw_df = pd.DataFrame({"timestamp": ts, "load_kw": np.full(96, 1000.0)})
    adj_df, applied = apply_operator_overrides(
        raw_df, server._get_ts_store(), "2026-12-28", as_of="2027-01-01T00:00:00"
    )
    assert len(applied) == 8
    mask = (ts.hour * 60 + ts.minute >= 14 * 60 + 30) & (ts.hour * 60 + ts.minute < 16 * 60 + 30)
    assert np.allclose(adj_df.loc[mask, "load_kw"].to_numpy(), 300.0)
    assert np.allclose(adj_df.loc[~mask, "load_kw"].to_numpy(), 1000.0)


def test_b3_02_beliefs_no_meter_real_time_and_persist_failure(tmp_path, monkeypatch):
    """B3-02：beliefs 禁混 meter、每拍独立 belief_time、落库异常返回 persisted:False 或 503。"""
    backend_dir = str(Path(__file__).resolve().parents[1] / "backend")
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)
    import server  # type: ignore[import-not-found]

    db_path = tmp_path / "b302_ts.sqlite"
    auth_dir = tmp_path / "b302_auth"
    monkeypatch.setenv("ENERGY_TS_DB_PATH", str(db_path))
    monkeypatch.setattr(server, "_TS_STORE_INSTANCE", None)
    monkeypatch.setattr(server.auth_mod, "_config_dir", lambda: str(auth_dir))
    monkeypatch.setenv("ENERGY_AUTH_MODE", "env")
    monkeypatch.setenv("ADMIN_INITIAL_PASSWORD", "b302-pass-123")
    monkeypatch.setattr(server, "AUTH", server.auth_mod.AuthStore())

    client = TestClient(server.app)
    tok = client.post("/api/auth/login", json={"username": "admin", "password": "b302-pass-123"}).json()["token"]
    hdr = {"Authorization": f"Bearer {tok}"}

    r_mpc = client.post("/api/mpc/backtest", headers=hdr, json={"date": "2024-07-15", "horizon_steps": 8})
    assert r_mpc.status_code == 200, r_mpc.text
    assert r_mpc.json()["persisted"] is True

    con = sqlite3.connect(str(db_path))
    try:
        meter_in_beliefs = con.execute("SELECT COUNT(*) FROM beliefs WHERE source='meter'").fetchone()[0]
        assert meter_in_beliefs == 0
        distinct_bt = con.execute("SELECT COUNT(DISTINCT belief_time) FROM beliefs").fetchone()[0]
        assert distinct_bt > 10
    finally:
        con.close()

    # 注入落库异常：默认 persisted=False；开启 ENERGY_REQUIRE_PERSISTENCE=true 返回 503
    def _boom(**_kw):
        raise RuntimeError("disk full simulated")

    monkeypatch.setattr(server, "_persist_site_day", _boom)
    monkeypatch.delenv("ENERGY_REQUIRE_PERSISTENCE", raising=False)
    r_soft = client.post("/api/mpc/backtest", headers=hdr, json={"date": "2024-07-15", "horizon_steps": 8})
    assert r_soft.status_code == 200
    assert r_soft.json()["persisted"] is False
    assert "disk full" in (r_soft.json()["persist_error"] or "")

    monkeypatch.setenv("ENERGY_REQUIRE_PERSISTENCE", "true")
    r_hard = client.post("/api/mpc/backtest", headers=hdr, json={"date": "2024-07-15", "horizon_steps": 8})
    assert r_hard.status_code == 503


def test_b3_04_526_monthly_kwh_discount_and_export_passthrough(tmp_path, monkeypatch):
    """B3-04：月每 kVA >= 260 kWh 触发 526 号文 9 折；/api/export/bill 透传 hvac_cost_yuan。"""
    import io

    df = load_load_data()
    ts = pd.to_datetime(df["timestamp"])
    sub = df[ts.dt.date.isin(sorted(ts.dt.date.unique())[:30])].copy()
    # 放大负荷确保月每 kVA >= 260 kWh（3200 kVA * 260 = 832,000 kWh）
    sub["load_kw"] = sub["load_kw"] * 1.5
    rep = reconcile_month_bill(sub, month="2024-07")
    assert rep.no_storage_526_discount_applied is True
    assert rep.with_storage_526_discount_applied is True
    assert rep.market_rule_pack == "gd_2026_v1"

    backend_dir = str(Path(__file__).resolve().parents[1] / "backend")
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)
    import server  # type: ignore[import-not-found]

    monkeypatch.setenv("ENERGY_TS_DB_PATH", str(tmp_path / "b304.sqlite"))
    monkeypatch.setattr(server, "_TS_STORE_INSTANCE", None)
    monkeypatch.setattr(server.auth_mod, "_config_dir", lambda: str(tmp_path / "b304_auth"))
    monkeypatch.setenv("ENERGY_AUTH_MODE", "env")
    monkeypatch.setenv("ADMIN_INITIAL_PASSWORD", "b304-pass-123")
    monkeypatch.setattr(server, "AUTH", server.auth_mod.AuthStore())
    client = TestClient(server.app)
    tok = client.post("/api/auth/login", json={"username": "admin", "password": "b304-pass-123"}).json()["token"]
    hdr = {"Authorization": f"Bearer {tok}"}

    r_exp = client.get(
        "/api/export/bill?month=2024-07&hvac_cost_yuan=123.45&dr_subsidy_yuan=50&dr_penalty_yuan=10",
        headers=hdr,
    )
    assert r_exp.status_code == 200
    sum_df = pd.read_excel(io.BytesIO(r_exp.content), sheet_name="月度汇总")
    kv = dict(zip(sum_df["项目"].astype(str), sum_df["数值"], strict=False))
    assert float(kv["HVAC辅机成本(元)"]) == pytest.approx(123.45)
    assert float(kv["DR净收益(元)"]) == pytest.approx(40.0)


def _seed_30d_shadow_env(db_path: Path, edge_db_path: Path, *, mape_factor: float = 1.05, actor: str = "ops_1"):
    store = TSStore(str(db_path))
    ts = pd.date_range("2026-11-01 00:00", periods=30 * 96, freq="15min")
    loads = np.full(len(ts), 1000.0)
    df = pd.DataFrame({
        "timestamp": ts,
        "load_kw": loads,
        "price_yuan_per_kwh": np.full(len(ts), 0.6),
        "ambient_temp_c": np.full(len(ts), 25.0),
    })
    store.register_site("default", "演示站")
    store.upsert_meter_df("default", df)
    store.record_dispatch_run(
        run_id="r30", site_id="default", date="2026-11-01", caliber_version=2, params={}, report={}
    )
    # 写入配对预测信念（按每日前缀抽样足以计算 MAPE）
    for i in range(0, len(ts), 96):
        iso = ts[i].isoformat()
        bt = (ts[i] - pd.Timedelta(minutes=15)).isoformat()
        store.write_belief("default:load_kw", iso, bt, float(loads[i] * mape_factor), source="mpc_forecast:r30")
    store.append_shadow_rows(
        "r30",
        [
            {
                "timestamp": ts[i].isoformat(),
                "planned_p_kw": 200.0,
                "executed_p_kw": 195.0,
                "soc_after": 0.5,
                "temp_after_c": 28.0,
                "actual_grid_kw": 805.0,
                "fallback_used": False,
            }
            for i in range(0, len(ts), 16)
        ],
    )
    store.append_audit(actor, "mpc_backtest", {"ok": True})
    store.close()

    estore = EdgeStore(str(edge_db_path))
    for _ in range(200):
        estore.record_comm(True, 2.5)
    estore.record_outbox(
        idempotency_key="phys-1",
        plan_id="r30",
        site_id="default",
        mode="shadow",
        ts_utc=ts[0].isoformat(),
        planned_kw=200.0,
        clamped_kw=200.0,
        applied_kw=0.0,
        measured_kw=0.0,
        status="shadow_logged",
    )
    estore.close()


def test_b3_05_shadow_report_7_hard_gates_negative_and_positive(tmp_path):
    """B3-05：4 组反向门禁全判 HOLD_IN_SHADOW；全 7 项达标才判 READY_FOR_AUTO。"""
    # 反向 1：仅 4 个合成点 -> HOLD_IN_SHADOW
    db_4 = tmp_path / "four.sqlite"
    s4 = TSStore(str(db_4))
    ts4 = pd.date_range("2026-12-01 00:00", periods=4, freq="15min")
    s4.upsert_meter_df(
        "default",
        pd.DataFrame({
            "timestamp": ts4,
            "load_kw": [1000.0] * 4,
            "price_yuan_per_kwh": [0.5] * 4,
            "ambient_temp_c": [25.0] * 4,
        }),
    )
    s4.append_audit("ops_1", "mpc_backtest", {"ok": True})
    s4.close()
    r4 = export_shadow_report(db_4, tmp_path / "o4")
    assert r4["verdict"] == "HOLD_IN_SHADOW"
    assert "covered_days_ok" in r4["failed_gates"]
    assert "comm_availability_ok" in r4["failed_gates"]
    assert "physical_source_present" in r4["failed_gates"]

    # 反向 2：30 天但 MAPE 37% -> HOLD_IN_SHADOW
    db_m, edb_m = tmp_path / "mape.sqlite", tmp_path / "emape.sqlite"
    _seed_30d_shadow_env(db_m, edb_m, mape_factor=1.37)
    rm = export_shadow_report(db_m, tmp_path / "om", edge_db_path=edb_m)
    assert rm["verdict"] == "HOLD_IN_SHADOW"
    assert rm["forecast_mape_pct"] == pytest.approx(37.0, abs=0.1)
    assert "forecast_mape_ok" in rm["failed_gates"]

    # 反向 3：含 "session" actor -> HOLD_IN_SHADOW
    db_s, edb_s = tmp_path / "sess.sqlite", tmp_path / "esess.sqlite"
    _seed_30d_shadow_env(db_s, edb_s, mape_factor=1.05, actor="session")
    rs = export_shadow_report(db_s, tmp_path / "os", edge_db_path=edb_s)
    assert rs["verdict"] == "HOLD_IN_SHADOW"
    assert "audit_chain_clean" in rs["failed_gates"]

    # 反向 4：无物理执行来源（未提供 edge_db_path）-> HOLD_IN_SHADOW
    db_np, edb_np = tmp_path / "nophys.sqlite", tmp_path / "enophys.sqlite"
    _seed_30d_shadow_env(db_np, edb_np, mape_factor=1.05)
    rnp = export_shadow_report(db_np, tmp_path / "onp")
    assert rnp["verdict"] == "HOLD_IN_SHADOW"
    assert rnp["comm_availability_pct"] is None
    assert "physical_source_present" in rnp["failed_gates"]

    # 正向：全部 7 项硬条件满足 -> READY_FOR_AUTO
    db_ok, edb_ok = tmp_path / "ok30.sqlite", tmp_path / "eok30.sqlite"
    _seed_30d_shadow_env(db_ok, edb_ok, mape_factor=1.05, actor="ops_real")
    rok = export_shadow_report(db_ok, tmp_path / "ook", edge_db_path=edb_ok)
    assert rok["verdict"] == "READY_FOR_AUTO"
    assert rok["failed_gates"] == []
    assert Path(rok["md_path"]).exists()
    with Path(rok["csv_path"]).open(encoding="utf-8") as fh:
        assert len(list(csv.DictReader(fh))) > 0
