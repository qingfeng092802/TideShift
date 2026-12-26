# -*- coding: utf-8 -*-
"""批次 1 最小回归测试：TS-09 / TS-18 / TS-19 / OBS-1。"""
import io
import os
import re
import sys
import threading
import time
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import server  # noqa: E402

from src.agents.demand_response_agent import DRResponse, DRSignal  # noqa: E402


@pytest.fixture(scope="module")
def client():
    server.AUTH.set_password("test-password-123")
    return TestClient(server.app)


def _auth_headers(client) -> dict:
    r = client.post(
        "/api/auth/login",
        json={"username": server.AUTH.username, "password": "test-password-123"},
    )
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _make_csv_bytes(timestamps: list[str]) -> bytes:
    lines = ["timestamp,load_kw,price_yuan_per_kwh,ambient_temp_c"]
    for i, ts in enumerate(timestamps):
        lines.append(f"{ts},{500 + (i % 20) * 10},0.85,26.5")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _ascending_96_timestamps() -> list[str]:
    idx = pd.date_range("2024-07-15 00:00:00", periods=96, freq="15min")
    return [t.strftime("%Y-%m-%d %H:%M:%S") for t in idx]


def test_ts09_upload_rejects_reversed_and_out_of_order_csv(client):
    """TS-09：倒序/乱序/重复时间戳 CSV 必须返回 400（含行号中文提示），且不覆盖当前有效数据集。"""
    hdr = _auth_headers(client)
    asc_ts = _ascending_96_timestamps()

    try:
        # 1. 先上传合法升序 CSV 作为当前有效数据集
        ok_resp = client.post(
            "/api/upload",
            headers=hdr,
            files={"file": ("valid.csv", io.BytesIO(_make_csv_bytes(asc_ts)), "text/csv")},
        )
        assert ok_resp.status_code == 200, ok_resp.text
        assert ok_resp.json()["ok"] is True
        boot_before = client.get("/api/bootstrap", headers=hdr).json()
        assert boot_before["data_info"]["is_custom"] is True
        rows_before = boot_before["data_info"]["rows"]

        # 2. 倒序 CSV -> 400 + 中文含行号提示
        rev_resp = client.post(
            "/api/upload",
            headers=hdr,
            files={"file": ("reversed.csv", io.BytesIO(_make_csv_bytes(list(reversed(asc_ts)))), "text/csv")},
        )
        assert rev_resp.status_code == 400, rev_resp.text
        rev_body = rev_resp.json()
        assert rev_body.get("ok") is False
        rev_msg = rev_body.get("msg") or rev_body.get("detail") or ""
        assert "第 3 行" in rev_msg and "升序" in rev_msg

        # 3. 乱序 CSV（第 10 个数据点早于第 9 个，即 CSV 第 11 行）-> 400 + 中文含行号提示
        shuffled = list(asc_ts)
        shuffled[8], shuffled[9] = shuffled[9], shuffled[8]
        shuf_resp = client.post(
            "/api/upload",
            headers=hdr,
            files={"file": ("shuffled.csv", io.BytesIO(_make_csv_bytes(shuffled)), "text/csv")},
        )
        assert shuf_resp.status_code == 400, shuf_resp.text
        shuf_body = shuf_resp.json()
        assert shuf_body.get("ok") is False
        shuf_msg = shuf_body.get("msg") or shuf_body.get("detail") or ""
        assert "第 11 行" in shuf_msg and "升序" in shuf_msg

        # 4. 确认当前有效数据集未被覆盖
        boot_after = client.get("/api/bootstrap", headers=hdr).json()
        assert boot_after["data_info"]["is_custom"] is True
        assert boot_after["data_info"]["rows"] == rows_before
    finally:
        client.delete("/api/upload", headers=hdr)


def test_ts18_thermal_dr_log_classifies_rejection_reason(monkeypatch, client):
    """TS-18：功率裕度不足驳回不得误标超温；真超温驳回正确标示超温驳回。"""
    hdr = _auth_headers(client)
    sess = server._get_or_create_session("admin")

    n = 96
    t_idx = pd.date_range("2024-07-15 00:00:00", periods=n, freq="15min")
    zeros = np.zeros(n, dtype=float)
    dummy_viz = {
        "time_index": t_idx,
        "load_forecast": np.full(n, 600.0),
        "load_actual": np.full(n, 600.0),
        "price": np.full(n, 0.8),
        "charge_power": zeros.copy(),
        "discharge_power": zeros.copy(),
        "soc": np.full(n, 0.5),
        "battery_temp": np.full(n, 29.2),
        "ambient_temp": np.full(n, 25.0),
        "dr_responses": [
            DRResponse(
                accepted=False,
                reason="功率裕度不足：基础调度已占用额定功率，剩余可响应功率 0kW 低于最小阈值",
                adjusted_power_kw=zeros.copy(),
                response_power_kw=0.0,
                response_energy_kwh=0.0,
                subsidy_revenue_yuan=0.0,
                degradation_cost_yuan=0.0,
                net_dr_revenue_yuan=0.0,
                max_temp_during_dr_c=29.2,
                feasibility_check={"thermal_safety": {"safe": True, "estimated_max_temp": 29.2}},
            ),
            DRResponse(
                accepted=False,
                reason="热安全校验失败：预计温度48.6℃超过阈值，且安全响应功率不足",
                adjusted_power_kw=zeros.copy(),
                response_power_kw=0.0,
                response_energy_kwh=0.0,
                subsidy_revenue_yuan=0.0,
                degradation_cost_yuan=0.0,
                net_dr_revenue_yuan=0.0,
                max_temp_during_dr_c=48.6,
                feasibility_check={"thermal_safety": {"safe": False, "estimated_max_temp": 48.6}},
            ),
        ],
    }
    dummy_rep = SimpleNamespace(
        net_revenue_yuan=100.0,
        arbitrage_revenue_yuan=120.0,
        dr_subsidy_yuan=0.0,
        degradation_cost_yuan=20.0,
        max_battery_temp_c=30.0,
        equivalent_cycles=0.5,
        solver_status="optimal",
        time_limit_hit=False,
        alerts=[],
    )
    dummy_sigs = [
        DRSignal(start_time="2024-07-15 14:00", end_time="2024-07-15 15:00",
                 target_reduction_kw=400.0, subsidy_per_kwh=0.8, dr_type="peak_shaving"),
        DRSignal(start_time="2024-07-15 16:00", end_time="2024-07-15 17:00",
                 target_reduction_kw=800.0, subsidy_per_kwh=0.8, dr_type="peak_shaving"),
    ]

    monkeypatch.setattr(server, "ensure_solved", lambda: True)
    monkeypatch.setattr(server, "_compute_pure_econ", lambda: None)
    monkeypatch.setattr(sess, "report", dummy_rep)
    monkeypatch.setattr(sess, "viz", dummy_viz)
    monkeypatch.setattr(sess, "pe_report", dummy_rep)
    monkeypatch.setattr(sess, "pe_viz", dummy_viz)
    monkeypatch.setattr(sess, "dr_signals", dummy_sigs)

    r = client.get("/api/page/thermal", headers=hdr)
    assert r.status_code == 200, r.text
    dr_log = r.json()["dr_log"]
    assert len(dr_log) == 2

    # 第一条：功率裕度不足驳回
    row_pm = dr_log[0]
    assert row_pm["reject_category"] == "power_margin"
    assert row_pm["reject_category"] != "thermal"
    assert "超温" not in row_pm["thermal"]
    assert "功率裕度不足" in row_pm["thermal"]
    assert "功率裕度不足" in row_pm["reason"]

    # 第二条：真实热安全超温驳回
    row_th = dr_log[1]
    assert row_th["reject_category"] == "thermal"
    assert "超温驳回" in row_th["thermal"]
    assert "48.6" in row_th["thermal"]


def test_ts19_dr_trigger_boundaries_and_frontend_alignment(client):
    """TS-19：后端 DR 触发接口边界值校验与前端声明范围对齐。"""
    hdr = _auth_headers(client)
    sess = server._get_or_create_session("admin")
    orig_manual = list(sess.manual_dr_signals)

    try:
        # 越界值必须被拒（400）
        for bad_payload in [
            {"start": "10:00", "end": "11:00", "target": 0, "subsidy": 0.8, "dr_type": "削峰"},
            {"start": "10:00", "end": "11:00", "target": 10001, "subsidy": 0.8, "dr_type": "削峰"},
            {"start": "10:00", "end": "11:00", "target": 400, "subsidy": -1, "dr_type": "削峰"},
            {"start": "10:00", "end": "11:00", "target": 400, "subsidy": 21, "dr_type": "削峰"},
        ]:
            r = client.post("/api/dr/trigger", headers=hdr, json=bad_payload)
            assert r.status_code == 400, f"expected 400 for {bad_payload}, got {r.status_code}"

        # 合法边界值必须被接受（200）
        for ok_payload in [
            {"start": "09:00", "end": "10:00", "target": 1, "subsidy": 0, "dr_type": "削峰", "force": True},
            {"start": "11:00", "end": "12:00", "target": 10000, "subsidy": 20, "dr_type": "削峰", "force": True},
        ]:
            r = client.post("/api/dr/trigger", headers=hdr, json=ok_payload)
            assert r.status_code == 200, f"expected 200 for {ok_payload}, got {r.status_code}: {r.text}"

        # 前端声明范围与后端一致且调用原生 reportValidity()
        pages_js_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "web", "js", "pages.js",
        )
        with open(pages_js_path, "r", encoding="utf-8") as f:
            pages_src = f.read()
        assert re.search(r'id="dr-target"[^>]*min="1"[^>]*max="10000"', pages_src)
        assert re.search(r'id="dr-subsidy"[^>]*min="0"[^>]*max="20"', pages_src)
        assert "targetEl.reportValidity()" in pages_src
        assert "subsidyEl.reportValidity()" in pages_src
    finally:
        with sess.lock:
            sess.manual_dr_signals = orig_manual


def test_obs1_progress_does_not_block_on_session_lock(client):
    """OBS-1：求解持锁期间并发请求 GET /api/progress 不阻塞且 200ms 内返回 200。"""
    hdr = _auth_headers(client)
    sess = server._get_or_create_session("admin")

    lock_acquired = threading.Event()
    release_lock = threading.Event()

    def _hold_main_lock():
        with sess.lock:
            lock_acquired.set()
            release_lock.wait(timeout=2.0)

    holder = threading.Thread(target=_hold_main_lock, daemon=True)
    holder.start()
    assert lock_acquired.wait(timeout=1.0), "failed to acquire session main lock"

    try:
        t0 = time.perf_counter()
        r = client.get("/api/progress", headers=hdr)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert r.status_code == 200, r.text
        assert elapsed_ms < 200.0, f"GET /api/progress blocked for {elapsed_ms:.1f}ms while session lock held"
        body = r.json()
        assert "running" in body and "solved" in body
    finally:
        release_lock.set()
        holder.join(timeout=2.0)
