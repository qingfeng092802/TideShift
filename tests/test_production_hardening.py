# -*- coding: utf-8 -*-
"""生产化纠偏最小回归测试（CBL 截断/封顶、526 号文 9 折、HVAC 平衡、Redis 限流接入、L1 算控闭环）。"""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from src.adapters.ems_protocol import EMSTelemetry, SimulatedEMSAdapter
from src.engine.edge_control_loop import DispatchCommand, EdgeControlLoop
from src.models.dr_cbl import settle_dr_cbl
from src.utils.config import CONFIG, DemandTariffConfig
from src.utils.demand_charge import basic_charge, grid_import_kw


def test_cbl_allows_negative_slot_offset_and_caps_at_120_pct():
    """响应窗口内正负时段必须互相抵消（不逐槽截正），且超额补贴按 120% 封顶。"""
    dr_idx = np.arange(60, 64)  # 4 个 15min 槽 = 1h
    cbl = np.full(96, 1500.0)
    load = np.full(96, 1500.0)
    power = np.zeros(96)
    # 前两槽放电 +200kW，后两槽反向充电 -200kW → 净响应应为 0，而非被逐槽截正算成均值 100kW
    power[60:62] = 200.0
    power[62:64] = -200.0
    s_offset = settle_dr_cbl(
        cbl_kw=cbl, load_kw=load, adjusted_power_kw=power, dr_indices=dr_idx,
        target_reduction_kw=200.0, subsidy_per_kwh=2.0, dt_hours=0.25,
    )
    assert s_offset.response_power_kw == pytest.approx(0.0, abs=1e-6)
    assert s_offset.response_energy_kwh == pytest.approx(0.0, abs=1e-6)
    assert s_offset.subsidy_yuan == pytest.approx(0.0, abs=1e-6)

    # 超额放电 400kW（目标 200kW，200% 履约）→ 补贴按 120%（240 kWh）封顶
    power[60:64] = 400.0
    s_cap = settle_dr_cbl(
        cbl_kw=cbl, load_kw=load, adjusted_power_kw=power, dr_indices=dr_idx,
        target_reduction_kw=200.0, subsidy_per_kwh=2.0, dt_hours=0.25,
        max_settlement_ratio=1.20,
    )
    assert s_cap.passed_delivery_floor is True
    assert s_cap.response_energy_kwh == pytest.approx(400.0, abs=1e-6)
    assert s_cap.subsidy_yuan == pytest.approx(240.0 * 2.0, abs=1e-6)


def test_demand_charge_526_high_load_factor_discount_and_hvac_grid_import():
    """526 号文月每 kVA >= 260 kWh 需量电价 9 折；grid_import_kw 支持计入 HVAC 辅电。"""
    cfg = DemandTariffConfig(
        mode="contract",
        transformer_kva=1000.0,
        contract_demand_kw=800.0,
        demand_price_yuan_per_kw_month=40.0,
    )
    # 250 kWh/kVA < 260 → 不打折
    r_no_disc = basic_charge(800.0, cfg=cfg, monthly_energy_kwh=250_000.0)
    assert r_no_disc.discount_applied is False
    assert r_no_disc.charge_yuan == pytest.approx(800.0 * 40.0, abs=1e-6)

    # 260 kWh/kVA >= 260 → 9 折
    r_disc = basic_charge(800.0, cfg=cfg, monthly_energy_kwh=260_000.0)
    assert r_disc.discount_applied is True
    assert r_disc.charge_yuan == pytest.approx(800.0 * 40.0 * 0.90, abs=1e-6)

    # HVAC 辅电并入电网侧取电功率
    imp = grid_import_kw([100.0], [20.0], [10.0], hvac_kw=[15.0])
    assert imp[0] == pytest.approx(125.0, abs=1e-6)


def test_edge_control_loop_modes_bms_clamp_ttl_and_readback():
    """L1 控制器：Shadow 不写入、Auto 真实写入并校验 BMS 夹紧/幂等/TTL/回读告警。"""
    adapter = SimulatedEMSAdapter(CONFIG.battery, write_enabled=True)
    ts = pd.Timestamp("2026-12-25 10:00:00")
    adapter.seed_telemetry(EMSTelemetry(
        site_id="site-1", timestamp=ts, soc=0.60, battery_temp_c=30.0,
        ambient_temp_c=25.0, load_kw=1200.0, allow_backfeed=False,
    ))
    loop = EdgeControlLoop(adapter, mode="shadow")

    # 1) Shadow 模式绝不写设备
    cmd1 = DispatchCommand(
        plan_id="p1", site_id="site-1", idempotency_key="k1",
        target_kw=500.0, valid_from=ts, valid_to=ts + pd.Timedelta(minutes=15),
    )
    r_shadow = loop.execute_tick(cmd1, now=ts)
    assert r_shadow.status == "shadow_logged"
    assert r_shadow.applied_kw == 0.0
    assert adapter.history[-1].written is False

    # 2) Auto 模式 + BMS 动态限功率夹紧 + 写后回读偏差告警
    loop.set_mode("auto")
    cmd2 = DispatchCommand(
        plan_id="p1", site_id="site-1", idempotency_key="k2",
        target_kw=800.0, valid_from=ts, valid_to=ts + pd.Timedelta(minutes=15),
        bms_allowed_discharge_kw=300.0,
    )
    r_auto = loop.execute_tick(cmd2, now=ts, measured_power_kw=120.0)
    assert r_auto.status == "applied"
    assert r_auto.clamped_kw == pytest.approx(300.0)
    assert r_auto.applied_kw == pytest.approx(300.0)
    assert r_auto.tracking_alarm is True
    assert adapter.history[-1].written is True

    # 3) 幂等键防重放
    r_dup = loop.execute_tick(cmd2, now=ts)
    assert r_dup.status == "duplicate_skipped"

    # 4) TTL 过期指令丢弃
    cmd3 = DispatchCommand(
        plan_id="p1", site_id="site-1", idempotency_key="k3",
        target_kw=200.0, valid_from=ts, valid_to=ts + pd.Timedelta(minutes=5),
    )
    r_exp = loop.execute_tick(cmd3, now=ts + pd.Timedelta(minutes=10))
    assert r_exp.status == "expired_dropped"

    # 5) Manual 模式释放控制权
    loop.set_mode("manual")
    cmd4 = DispatchCommand(
        plan_id="p1", site_id="site-1", idempotency_key="k4",
        target_kw=200.0, valid_from=ts, valid_to=ts + pd.Timedelta(minutes=15),
    )
    r_man = loop.execute_tick(cmd4, now=ts)
    assert r_man.status == "manual_skipped"


def test_middleware_external_login_store_branches(monkeypatch):
    """回归：middleware.py 曾漏 import os，覆盖未设与已设 REDIS_URL 两个分支。"""
    import sys
    from pathlib import Path

    backend_dir = str(Path(__file__).resolve().parents[1] / "backend")
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)
    import middleware  # type: ignore[import-not-found]

    import src.services.state_store as state_store_mod

    def _reset_cache():
        monkeypatch.setattr(middleware, "_STATE_STORE_CACHE", None)
        monkeypatch.setattr(middleware, "_STATE_STORE_INIT_DONE", False)

    # 分支 1：未配置 REDIS_URL → 返回 None，回退进程内表（不得抛 NameError）
    monkeypatch.delenv("REDIS_URL", raising=False)
    _reset_cache()
    assert middleware._get_external_login_store() is None

    # 分支 2：已配置 REDIS_URL → 调用 build_state_store() 走外部存储
    fake_store = state_store_mod.InMemoryStateStore()
    called = []

    def _fake_build():
        called.append(True)
        return fake_store

    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:6379/0")
    monkeypatch.setattr(state_store_mod, "build_state_store", _fake_build)
    _reset_cache()
    assert middleware._get_external_login_store() is fake_store
    assert called == [True]
    key = "127.0.0.1|tester"
    for _ in range(middleware._LOGIN_MAX_FAILS):
        middleware._login_record_fail(key)
    rem = middleware._login_rate_limited(key)
    assert rem is not None and rem > 0
    middleware._login_record_success(key)
    assert middleware._login_rate_limited(key) is None


def test_user_config_dir_isolation_and_concurrent_writes(monkeypatch, tmp_path):
    """ENERGY_CONFIG_DIR 隔离 + 非 admin 用户按 sub 哈希分文件且并发写互不覆盖。"""
    import sys
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path

    backend_dir = str(Path(__file__).resolve().parents[1] / "backend")
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)
    import state  # type: ignore[import-not-found]

    cfg_dir = tmp_path / "isolated_cfg"
    monkeypatch.setenv("ENERGY_CONFIG_DIR", str(cfg_dir))

    p_admin = Path(state._user_config_path("admin"))
    p_alice = Path(state._user_config_path("alice"))
    p_bob = Path(state._user_config_path("bob"))
    assert p_admin.parent == cfg_dir
    assert p_admin.name == "user_config.json"
    assert len({p_admin, p_alice, p_bob}) == 3

    def _write_and_read(idx: int):
        sub = f"user-{idx}"
        payload = {"soc_min": 10 + idx, "soc_max": 85 + (idx % 10), "rated_power": 500 + idx * 10}
        state._save_persisted_user_config(payload, sub)
        loaded = state._load_persisted_user_config(sub)
        return idx, loaded

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_write_and_read, range(10)))

    for idx, loaded in results:
        assert loaded["soc_min"] == 10 + idx
        assert loaded["soc_max"] == 85 + (idx % 10)
        assert loaded["rated_power"] == 500 + idx * 10
    assert list(cfg_dir.glob("*.tmp")) == []


def test_cookie_auth_csrf_and_bearer_compat(monkeypatch):
    """P0-3：HttpOnly Cookie 登录/登出、ENERGY_COOKIE_SECURE、跨源 CSRF 403、Bearer 兼容。"""
    import sys
    from pathlib import Path

    from fastapi.testclient import TestClient

    backend_dir = str(Path(__file__).resolve().parents[1] / "backend")
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)
    import server  # type: ignore[import-not-found]

    server.AUTH.set_password("test-password-123")
    monkeypatch.delenv("ENERGY_COOKIE_SECURE", raising=False)
    client = TestClient(server.app)

    r_login = client.post(
        "/api/auth/login",
        json={"username": server.AUTH.username, "password": "test-password-123"},
    )
    assert r_login.status_code == 200
    sc = r_login.headers.get("set-cookie", "").lower()
    assert "ts_session=" in sc and "httponly" in sc and "samesite=lax" in sc
    assert "secure" not in sc
    bearer_tok = r_login.json()["token"]

    # Cookie 读请求正常放行
    assert client.get("/api/bootstrap").status_code == 200

    # Cookie 写请求：跨站 Origin / Referer / 缺头均必须 403
    assert (
        client.post("/api/params", json={"soc_min": 20}, headers={"Origin": "https://evil.example"}).status_code
        == 403
    )
    assert (
        client.post("/api/params", json={"soc_min": 20}, headers={"Referer": "https://evil.example/a"}).status_code
        == 403
    )
    assert client.post("/api/params", json={"soc_min": 20}).status_code == 403

    # Cookie 写请求：同源 Origin 放行
    assert client.post("/api/params", json={"soc_min": 20}, headers={"Origin": "http://testserver"}).status_code == 200

    # Bearer 向下兼容（无 Origin 也放行）
    assert (
        client.post(
            "/api/params",
            json={"soc_min": 20},
            headers={"Authorization": f"Bearer {bearer_tok}"},
        ).status_code
        == 200
    )

    # 登出清理 Cookie 并使原会话失效（同源 Origin）
    r_out = client.post("/api/auth/logout", headers={"Origin": "http://testserver"})
    assert r_out.status_code == 200
    assert "max-age=0" in r_out.headers.get("set-cookie", "").lower() or 'ts_session=""' in r_out.headers.get(
        "set-cookie", ""
    ).lower()
    assert client.get("/api/bootstrap").status_code == 401

    # ENERGY_COOKIE_SECURE=true 时 Set-Cookie 携带 Secure（HTTP 客户端不会回传该 Cookie）
    monkeypatch.setenv("ENERGY_COOKIE_SECURE", "true")
    client_sec = TestClient(server.app)
    r_sec = client_sec.post(
        "/api/auth/login",
        json={"username": server.AUTH.username, "password": "test-password-123"},
    )
    assert "secure" in r_sec.headers.get("set-cookie", "").lower()
    assert client_sec.get("/api/bootstrap").status_code == 401


def test_chat_exception_sanitizes_html_and_text_guard_fixes_signs(monkeypatch):
    """P0-4：/api/chat 异常不泄漏 HTML；text_guard 修正典型符号逻辑反转。"""
    import sys
    from pathlib import Path

    from fastapi.testclient import TestClient

    from src.utils.text_guard import guard_ai_output

    assert guard_ai_output("衰减成本降低 -216.8%") == "衰减成本上升 216.8%"
    assert guard_ai_output("电费下降 -12.5%") == "电费上升 12.5%"
    assert guard_ai_output("本月节省 -50.5 元") == "本月增加支出 50.5 元"
    assert guard_ai_output("峰段减少 -10 kWh") == "峰段增加 10 kWh"
    assert guard_ai_output("<html><script>alert(1)</script><body>502 Bad Gateway</body></html>") == "502 Bad Gateway"

    backend_dir = str(Path(__file__).resolve().parents[1] / "backend")
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)
    import server  # type: ignore[import-not-found]

    class _BrokenAgent:
        mode = "llm"
        fallback_reason = ""

        def respond(self, _msg: str) -> str:
            raise RuntimeError("<html><body>502 Bad Gateway</body></html>")

    server.AUTH.set_password("test-password-123")
    monkeypatch.setattr(server, "ensure_solved", lambda: True)
    monkeypatch.setattr(server, "create_agent", lambda *a, **kw: _BrokenAgent())
    client = TestClient(server.app)
    r_login = client.post(
        "/api/auth/login",
        json={"username": server.AUTH.username, "password": "test-password-123"},
    )
    tok = r_login.json()["token"]
    r_chat = client.post(
        "/api/chat",
        json={"message": "为什么今天收益变低"},
        headers={"Authorization": f"Bearer {tok}"},
    )
    assert r_chat.status_code == 200
    reply = r_chat.json()["reply"]
    assert "<html" not in reply.lower() and "bad gateway" not in reply.lower()
    assert "异常" in reply


def test_e2e_solve_and_mpc_persist_all_seven_tables(tmp_path, monkeypatch):
    """P1-1：端到端验证 /api/solve + /api/mpc/backtest 落库 7 张表且 audit_log actor 为真实登录用户。"""
    import sqlite3
    import sys
    import time
    from pathlib import Path

    from fastapi.testclient import TestClient

    backend_dir = str(Path(__file__).resolve().parents[1] / "backend")
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)
    import server  # type: ignore[import-not-found]

    db_path = tmp_path / "e2e_ts.sqlite"
    auth_dir = tmp_path / "e2e_auth"
    monkeypatch.setenv("ENERGY_TS_DB_PATH", str(db_path))
    monkeypatch.setattr(server, "_TS_STORE_INSTANCE", None)
    monkeypatch.setattr(server.auth_mod, "_config_dir", lambda: str(auth_dir))
    monkeypatch.setenv("ENERGY_AUTH_MODE", "persistent")
    monkeypatch.setenv("ADMIN_INITIAL_PASSWORD", "e2e-admin-pass-123")
    monkeypatch.setattr(server, "AUTH", server.auth_mod.AuthStore())

    client = TestClient(server.app)
    r_admin = client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "e2e-admin-pass-123"},
    )
    assert r_admin.status_code == 200, r_admin.text
    admin_hdr = {"Authorization": f"Bearer {r_admin.json()['token']}"}

    r_create = client.post(
        "/api/auth/users",
        headers=admin_hdr,
        json={"username": "ops_e2e", "password": "ops-password-123", "role": "operator", "must_change": False},
    )
    assert r_create.status_code == 200, r_create.text

    r_ops = client.post(
        "/api/auth/login",
        json={"username": "ops_e2e", "password": "ops-password-123"},
    )
    assert r_ops.status_code == 200, r_ops.text
    ops_hdr = {"Authorization": f"Bearer {r_ops.json()['token']}"}

    # 关闭 ML 预测以加快端到端求解，并真实触发 /api/solve 与 /api/mpc/backtest
    assert client.post("/api/params", headers=ops_hdr, json={"use_ml_forecast": False}).status_code == 200
    r_solve = client.post("/api/solve", headers=ops_hdr, json={"date": "2024-07-15", "force": True})
    assert r_solve.status_code == 200, r_solve.text
    if r_solve.json().get("action") == "started":
        deadline = time.time() + 30.0
        while time.time() < deadline:
            prog = client.get("/api/progress", headers=ops_hdr).json()
            if prog.get("done") or (not prog.get("running") and prog.get("solved")):
                break
            time.sleep(0.1)
        assert not prog.get("error"), f"solve failed: {prog}"

    r_mpc = client.post(
        "/api/mpc/backtest",
        headers=ops_hdr,
        json={"date": "2024-07-15", "horizon_steps": 8, "compute_attribution": False},
    )
    assert r_mpc.status_code == 200, r_mpc.text

    con = sqlite3.connect(str(db_path))
    try:
        for table in (
            "sites",
            "sensors",
            "meter_series",
            "beliefs",
            "dispatch_runs",
            "mpc_shadow_log",
            "audit_log",
        ):
            cnt = con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
            assert cnt > 0, f"table {table} is empty"
        actors = {
            row[0]
            for row in con.execute(
                "SELECT actor FROM audit_log WHERE action IN ('solve', 'mpc_backtest')"
            ).fetchall()
        }
        assert actors == {"ops_e2e"}
    finally:
        con.close()

    store = server._get_ts_store()
    ok, chain_cnt = store.verify_audit_chain()
    assert ok is True and chain_cnt >= 2
    run_id = r_mpc.json()["run_id"]
    beliefs = store.query_beliefs_as_of(
        "default:load_kw", as_of="2024-07-16T00:00:00", source=f"mpc_forecast:{run_id}"
    )
    assert len(beliefs) > 0


def test_b4_02_mpc_api_48h_horizon_records_and_strategies():
    """B4-02：horizon_steps=144/192 返回 200，支持 include_records / include_strategies / dr_events。"""
    import sys
    from pathlib import Path

    from fastapi.testclient import TestClient

    backend_dir = str(Path(__file__).resolve().parents[1] / "backend")
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)
    import server  # type: ignore[import-not-found]

    server.AUTH.set_password("b402-pass-123")
    client = TestClient(server.app)
    r_login = client.post(
        "/api/auth/login",
        json={"username": server.AUTH.username, "password": "b402-pass-123"},
    )
    hdr = {"Authorization": f"Bearer {r_login.json()['token']}"}

    r_144 = client.post(
        "/api/mpc/backtest",
        headers=hdr,
        json={"date": "2024-07-15", "horizon_steps": 144, "dr_events": []},
    )
    assert r_144.status_code == 200, r_144.text
    assert "records" not in r_144.json()
    assert "strategies" not in r_144.json()

    r_192 = client.post(
        "/api/mpc/backtest",
        headers=hdr,
        json={
            "date": "2024-07-15",
            "horizon_steps": 192,
            "include_records": True,
            "include_strategies": True,
            "dr_events": [],
        },
    )
    assert r_192.status_code == 200, r_192.text
    body = r_192.json()
    assert isinstance(body["records"], list) and len(body["records"]) == body["steps"]
    assert set(body["strategies"].keys()) == {
        "No-BESS",
        "Rule-TOU",
        "Rule-PeakShave",
        "MPC-Forecast",
        "MPC-Oracle",
    }


def test_b4_04_streaming_html_sanitizer_arbitrary_chunks():
    """B4-04：流式 HTML 过滤器跨任意 chunk 拦截 <script> 标签并保留数学小于号。"""
    from src.utils.text_guard import StreamingHtmlSanitizer

    payload = "正常文本 <script>alert(1)</script> 结束"
    split_cases = [
        ["正常文本 <sc", "ript>alert(1)</scr", "ipt> 结束"],
        [payload[i : i + 1] for i in range(len(payload))],
        [payload[i : i + 2] for i in range(0, len(payload), 2)],
        [payload[i : i + 3] for i in range(0, len(payload), 3)],
        [payload[i : i + 5] for i in range(0, len(payload), 5)],
        [payload[i : i + 7] for i in range(0, len(payload), 7)],
    ]
    for chunks in split_cases:
        guard = StreamingHtmlSanitizer()
        out = "".join(guard.feed(c) for c in chunks) + guard.flush()
        assert "<script" not in out.lower(), f"leaked tag for {chunks!r}: {out!r}"
        assert "alert(1)" not in out.lower(), f"leaked script body for {chunks!r}: {out!r}"
        assert "正常文本" in out and "结束" in out

    math_guard = StreamingHtmlSanitizer()
    math_out = math_guard.feed("温度 < 45℃ 且 SOC < 90%") + math_guard.flush()
    assert math_out == "温度 < 45℃ 且 SOC < 90%"


def test_b4_04_cookie_login_hides_token_and_csrf_boundary(monkeypatch):
    """B4-04：X-Auth-Mode: cookie 隐藏明文 token；CSRF 拦跨站/null Origin，仅无来源头放行 X-Requested-With。"""
    import sys
    from pathlib import Path

    from fastapi.testclient import TestClient

    backend_dir = str(Path(__file__).resolve().parents[1] / "backend")
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)
    import server  # type: ignore[import-not-found]

    server.AUTH.set_password("b404-pass-123")
    monkeypatch.delenv("ENERGY_COOKIE_SECURE", raising=False)
    client = TestClient(server.app)

    # 浏览器 Cookie 模式登录响应不返回明文 token
    r_cookie_login = client.post(
        "/api/auth/login",
        headers={"X-Auth-Mode": "cookie"},
        json={"username": server.AUTH.username, "password": "b404-pass-123"},
    )
    assert r_cookie_login.status_code == 200
    assert "token" not in r_cookie_login.json()
    assert "ts_session=" in r_cookie_login.headers.get("set-cookie", "").lower()

    # 恶意跨站 Origin 与 Origin: null 即使携带 X-Requested-With 也必须 403
    assert (
        client.post(
            "/api/params",
            json={"soc_min": 20},
            headers={"Origin": "https://evil.example", "X-Requested-With": "TideShift"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/params",
            json={"soc_min": 20},
            headers={"Origin": "null", "X-Requested-With": "TideShift"},
        ).status_code
        == 403
    )
    # 无 Origin/Referer 且无 X-Requested-With 仍 403
    assert client.post("/api/params", json={"soc_min": 20}).status_code == 403
    # 无 Origin/Referer 但带 X-Requested-With: TideShift 允许非浏览器工具放行
    assert (
        client.post(
            "/api/params",
            json={"soc_min": 20},
            headers={"X-Requested-With": "TideShift"},
        ).status_code
        == 200
    )
