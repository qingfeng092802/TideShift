# -*- coding: utf-8 -*-
"""Regression tests for 2026-12-28 priority P2 fixes (BE-P2-01, BE-P2-02, BE-P2-03, P3-P2-02)."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from src.agents.coordinator_agent import CoordinatorAgent
from src.agents.langgraph_coordinator import LangGraphCoordinator
from src.agents.llm_explainer import DecisionDigest, check_grounding
from src.agents.load_forecast_agent import LoadForecastAgent
from src.data.data_loader import load_load_data
from src.models.dr_cbl import compute_cbl, settle_dr_cbl
from src.utils.config import CONFIG
from src.utils.text_guard import StreamingHtmlSanitizer, guard_ai_output


def test_be_p2_01_xgb_flags_wired_through_agents_and_coordinators():
    df = load_load_data()
    a_on = LoadForecastAgent(CONFIG, apply_floor=True, recursive=True)
    a_off = LoadForecastAgent(CONFIG, apply_floor=False, recursive=False)
    assert a_on.apply_floor is True and a_on.recursive is True
    assert a_off.apply_floor is False and a_off.recursive is False

    # Verify predict_simple respects apply_physical_correction (xgb_temp_corr)
    r_tc_on = a_on.predict_simple(df, "2024-07-15", apply_physical_correction=True)
    r_tc_off = a_on.predict_simple(df, "2024-07-15", apply_physical_correction=False)
    assert r_tc_on.physical_correction_applied is True
    assert r_tc_off.physical_correction_applied is False

    # Verify coordinators forward xgb_temp_corr/xgb_floor/xgb_recursive without error
    lg = LangGraphCoordinator(CONFIG)
    rep_lg = lg.run_daily_scheduling(
        date="2024-07-15",
        historical_data=df,
        use_ml_forecast=False,
        xgb_temp_corr=False,
        xgb_floor=False,
        xgb_recursive=False,
        enable_explanation=False,
    )
    assert rep_lg is not None
    assert lg._last_state is not None
    assert lg._last_state["forecast_result"].physical_correction_applied is False

    co = CoordinatorAgent(config=CONFIG, xgb_floor=False, xgb_recursive=False)
    assert co.load_agent.apply_floor is False and co.load_agent.recursive is False
    rep_co = co.run_daily_scheduling(
        date="2024-07-15",
        historical_data=df,
        use_ml_forecast=False,
        xgb_temp_corr=False,
    )
    assert rep_co is not None
    assert co.state.forecast_result is not None
    assert co.state.forecast_result.physical_correction_applied is False


def test_be_p2_02_text_guard_and_unit_bucketed_grounding():
    assert guard_ai_output('<img src=x onerror=alert(1)>ok') == "ok"
    assert guard_ai_output('<svg/onload=alert(1)>ok') == "ok"
    assert guard_ai_output('<iframe src="javascript:alert(1)"></iframe>ok') == "ok"
    assert guard_ai_output('<a href="javascript:alert(1)">click</a>') == "click"

    # Streaming sanitizer: nested <script> and quoted '>' inside attribute
    s1 = StreamingHtmlSanitizer()
    out1 = s1.feed("<scr<script>ipt>alert(1)</script>ok") + s1.flush()
    assert "alert(1)" not in out1.lower() and "<script" not in out1.lower() and out1.strip() == "ok"

    s2 = StreamingHtmlSanitizer()
    out2 = s2.feed('<img src=">" onerror=alert(1)>ok') + s2.flush()
    assert "onerror" not in out2.lower() and out2 == "ok"

    s3 = StreamingHtmlSanitizer()
    out3 = (
        s3.feed("<scr<scr")
        + s3.feed("<script>ipt>ipt>alert(1)</script>ok")
        + s3.flush()
    )
    assert "alert(1)" not in out3.lower() and out3 == "ok"

    s4 = StreamingHtmlSanitizer()
    out4 = s4.feed("a<b and <script>x</script>ok") + s4.flush()
    assert "script" not in out4.lower() and out4 == "a<b and ok"

    # Unit-bucketed grounding: ASCII °C matched, hallucinated 88.5°C must NOT match improvement_pct=88.7%
    digest = DecisionDigest(
        date="2024-07-15",
        net_revenue_yuan=1245.3,
        max_temp_c=44.0,
        improvement_pct=88.7,
        equivalent_cycles=1.5,
    )
    rep_bad = check_grounding("最高温度 88.5°C，日净收益 1245.30 元。", digest)
    assert any("88.5" in u for u in rep_bad.unknown)
    assert rep_bad.grounded == 1

    rep_ok = check_grounding("最高温度 44.0°C，提升 88.7%。", digest)
    assert rep_ok.unknown == [] and rep_ok.grounded == 2


def test_be_p2_03_pareto_negative_lambda_and_site_config_bounds(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ENERGY_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("ENERGY_TS_DB_PATH", str(tmp_path / "ts.sqlite"))
    monkeypatch.setenv("ENERGY_AUTH_MODE", "env")
    monkeypatch.setenv("ADMIN_INITIAL_PASSWORD", "P2Test#2026")

    from backend import auth as auth_mod
    from backend import server as srv

    monkeypatch.setattr(auth_mod, "_config_dir", lambda: str(cfg_dir))
    monkeypatch.setattr(srv, "_TS_STORE_INSTANCE", None)
    monkeypatch.setattr(srv, "AUTH", auth_mod.AuthStore())
    srv._SESSIONS.clear()

    client = TestClient(srv.app)
    tok = client.post("/api/auth/login", json={"username": "admin", "password": "P2Test#2026"}).json()["token"]
    hdr = {"Authorization": f"Bearer {tok}"}

    r1 = client.post("/api/carbon/pareto", headers=hdr, json={"date": "2024-07-15", "lambdas": [-1.0, 0.0]})
    assert r1.status_code == 422
    r2 = client.post("/api/carbon/pareto", headers=hdr, json={"date": "2024-07-15", "lambdas": [0.0, 1.0]})
    assert r2.status_code == 200

    big_keys = {f"k{i}": i for i in range(40)}
    r3 = client.post("/api/sites", headers=hdr, json={"site_id": "s_big", "name": "big", "config": big_keys})
    assert r3.status_code == 422
    big_val = {"blob": "x" * 5000}
    r4 = client.post("/api/sites", headers=hdr, json={"site_id": "s_blob", "name": "blob", "config": big_val})
    assert r4.status_code == 422

    store = srv._TS_STORE_INSTANCE
    if store is not None:
        store.close()


def test_p3_p2_02_cbl_rejects_nan_and_empty_history_no_echo():
    tidx = pd.date_range("2024-07-30", periods=96, freq="15min")
    dr_idx = np.arange(60, 64)
    day_load = np.full(96, 1500.0)
    empty_hist = pd.DataFrame(columns=["timestamp", "load_kw", "price_yuan_per_kwh", "ambient_temp_c"])

    cbl_empty = compute_cbl(empty_hist, dr_idx, tidx, day_load_kw=day_load)
    assert cbl_empty.method == "no_history"
    assert cbl_empty.selected_days == 0
    assert float(np.max(np.abs(cbl_empty.cbl_kw))) == 0.0

    # Single NaN inside DR window must raise ValueError instead of silently yielding 0 & penalty
    cbl = np.full(96, 1500.0)
    load_nan = np.full(96, 1500.0)
    load_nan[61] = np.nan
    power = np.zeros(96)
    power[dr_idx] = 400.0
    with pytest.raises(ValueError, match="NaN/Inf"):
        settle_dr_cbl(
            cbl_kw=cbl,
            load_kw=load_nan,
            adjusted_power_kw=power,
            dr_indices=dr_idx,
            target_reduction_kw=400.0,
            subsidy_per_kwh=1.0,
            dt_hours=0.25,
            penalty_per_kwh=0.5,
        )
