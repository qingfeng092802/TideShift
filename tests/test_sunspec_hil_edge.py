# -*- coding: utf-8 -*-
"""Milestone 3（P2-1 ~ P2-3）验收测试：SunSpec 124/123 + HIL 仿真器 + 独立 1s IPO 边缘进程。"""
from __future__ import annotations

import ast
import json
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from edge.main import EdgeRuntime, create_status_server
from simulators.hil_bess_modbus import HILBessModbusSimulator
from src.adapters.sunspec_modbus import (
    DEFAULT_MODEL_123_PATH,
    DEFAULT_MODEL_124_PATH,
    SF_UNIMPLEMENTED,
    SunSpecModbusAdapter,
    decode_sunssf,
    discover_sunspec_models,
    encode_int16_clamped,
    load_sunspec_model_json,
)
from src.engine.edge_control_loop import DispatchCommand, EdgeControlLoop, EdgeSnapshot, arbitrate_priority_stack
from src.engine.edge_store import EdgeStore, sign_edge_plan


def test_sunspec_official_golden_offsets_and_type_error_not_swallowed():
    # 硬编码整数黄金偏移断言（禁止引用 mdef.points 自我断言）
    m124 = load_sunspec_model_json(DEFAULT_MODEL_124_PATH)
    m123 = load_sunspec_model_json(DEFAULT_MODEL_123_PATH)
    assert m124.length == 24
    assert m124.points["WChaDisChaGra_SF"].offset == 19
    assert m124.points["VAChaMax_SF"].offset == 20
    assert m124.points["MinRsvPct_SF"].offset == 21
    assert m124.points["ChaState_SF"].offset == 22
    assert m124.points["StorAval_SF"].offset == 23
    assert m124.points["InBatV_SF"].offset == 24
    assert m124.points["InOutWRte_SF"].offset == 25
    assert m123.length == 24
    assert m123.points["WMaxLimPct_SF"].offset == 23
    assert m123.points["OutPFSet_SF"].offset == 24
    assert m123.points["VArPct_SF"].offset == 25

    # 官方布局下 400 kW 给定实发 400 kW +/- 1% 且 SOC=0.55 读数精确
    sim_off = HILBessModbusSimulator(rated_power_kw=1000.0, capacity_kwh=2000.0, initial_soc=0.55)
    ad_off = SunSpecModbusAdapter(sim_off, write_enabled=True)
    st = ad_off.read_storage_state()
    assert st["soc"] == pytest.approx(0.55, abs=1e-4)
    ad_off.apply_setpoint_nonblocking(400.0, dry_run=False)
    phys = sim_off.step(1.0)
    assert abs(phys["actual_power_kw"] - 400.0) <= 4.0

    # discover_sunspec_models 绝不得吞掉 TypeError / AttributeError
    class _BuggyClient:
        def read_holding_registers(self, *_a, **_kw):
            raise TypeError("unexpected keyword argument 'slave'")

    with pytest.raises(TypeError, match="unexpected keyword"):
        discover_sunspec_models(_BuggyClient(), base_addrs=(40000,))


def test_sunspec_edge_loop_store_signed_plans_and_healthz_503(tmp_path, monkeypatch):
    import sys
    import urllib.error

    from fastapi.testclient import TestClient

    db = tmp_path / "edge_buf.sqlite"
    store = EdgeStore(str(db))
    sim = HILBessModbusSimulator(rated_power_kw=1000.0, capacity_kwh=2000.0, initial_soc=0.55)
    adapter = SunSpecModbusAdapter(sim, write_enabled=True, comm_recorder=store.record_comm)

    # EdgeControlLoop 可直接驱动 SunSpecModbusAdapter 且 written=False 不标记 applied
    loop = EdgeControlLoop(adapter, mode="auto", edge_store=store)
    ts = pd.Timestamp("2026-12-26 10:00:00")
    cmd_ok = DispatchCommand(
        plan_id="p1", site_id="default", idempotency_key="ik-1",
        target_kw=300.0, valid_from=ts, valid_to=ts + pd.Timedelta(minutes=15),
    )
    r_ok = loop.execute_tick(cmd_ok, now=ts, measured_power_kw=300.0)
    assert r_ok.status == "applied"
    assert store.has_idempotency_key("ik-1") is True

    # 重启新 EdgeControlLoop 仍记得已消费幂等键
    loop_re = EdgeControlLoop(adapter, mode="auto", edge_store=store)
    assert loop_re.execute_tick(cmd_ok, now=ts).status == "duplicate_skipped"

    # dry_run / write_enabled=False 时 written=False -> 记 rejected 且不消费幂等键
    ro_adapter = SunSpecModbusAdapter(sim, write_enabled=False)
    ro_loop = EdgeControlLoop(ro_adapter, mode="auto", edge_store=store)
    cmd_rej = DispatchCommand(
        plan_id="p1", site_id="default", idempotency_key="ik-rej",
        target_kw=300.0, valid_from=ts, valid_to=ts + pd.Timedelta(minutes=15),
    )
    r_rej = ro_loop.execute_tick(cmd_rej, now=ts)
    assert r_rej.status in ("rejected", "blocked", "failed")
    assert store.has_idempotency_key("ik-rej") is False

    # 签名计划验签（正确 / 篡改 / 重放 / 时钟漂移 > 5s / 过期窗）
    now_u = datetime.now(timezone.utc)
    secret = "edge-hmac-secret-test"
    base_plan = {
        "plan_id": "pl-1",
        "site_id": "default",
        "revision": 1,
        "issued_at_utc": now_u.isoformat(),
        "valid_from_utc": (now_u - timedelta(minutes=1)).isoformat(),
        "valid_to_utc": (now_u + timedelta(minutes=15)).isoformat(),
        "targets_kw": [250.0, 300.0],
    }
    assert store.get_active_plan_target("default", now_utc=now_u) == (None, "NO_VALID_PLAN")
    signed = sign_edge_plan(base_plan, secret)
    assert store.ingest_signed_plan(signed, secret, now_utc=now_u)[0] is True
    assert store.get_active_plan_target("default", now_utc=now_u) == (250.0, "ACTIVE")
    # 重放同 revision 被拒
    assert store.ingest_signed_plan(signed, secret, now_utc=now_u)[0] is False
    # 篡改被拒
    tampered = {**signed, "revision": 2, "targets_kw": [999.0]}
    assert store.ingest_signed_plan(tampered, secret, now_utc=now_u)[0] is False
    # 时钟漂移 > 5s 被拒
    skew_plan = sign_edge_plan({**base_plan, "plan_id": "pl-2", "revision": 2}, secret)
    assert store.ingest_signed_plan(skew_plan, secret, now_utc=now_u + timedelta(seconds=10))[0] is False

    # EdgeRuntime 无计划时置 NO_VALID_PLAN 并保持 0 kW；降级 manual 后 /healthz 返回 503
    rt = EdgeRuntime(adapter, control_mode="auto", env_enabled=True, edge_store=store)
    rt.run_cycle(p_load_kw=1200.0, now_utc=now_u + timedelta(hours=2))
    assert rt.health_payload()["last_plan_status"] == "NO_VALID_PLAN"
    srv = create_status_server(rt, port=0)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        assert urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3).status == 200
        adapter.degraded_to_manual = True
        rt.run_cycle(p_load_kw=1200.0, now_utc=now_u + timedelta(hours=2))
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3)
        assert exc_info.value.code == 503
    finally:
        srv.shutdown()
        srv.server_close()
    store.close()

    # 管理区 GET /api/edge/plans/latest：机器令牌校验与 HMAC 签发
    backend_dir = str(Path(__file__).resolve().parents[1] / "backend")
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)
    import server  # type: ignore[import-not-found]

    monkeypatch.setenv("EDGE_PLAN_API_TOKEN", "mach-tok-xyz")
    monkeypatch.setenv("EDGE_PLAN_SIGNING_SECRET", secret)
    client = TestClient(server.app)
    assert client.get("/api/edge/plans/latest").status_code == 401
    r_ok_api = client.get("/api/edge/plans/latest", headers={"X-Edge-Token": "mach-tok-xyz"})
    assert r_ok_api.status_code == 200
    assert r_ok_api.json()["ok"] is True


def test_sunspec_discovery_sf_guard_and_write_order():
    sim = HILBessModbusSimulator(rated_power_kw=1000.0, capacity_kwh=2000.0, initial_soc=0.60)
    models = discover_sunspec_models(sim, base_addrs=(40000,))
    assert set(models.keys()) >= {1, 123, 124}
    assert models[124] == sim.m124_addr

    # SF 0x8000 未实现哨兵值必须报错
    with pytest.raises(ValueError, match="0x8000"):
        decode_sunssf(SF_UNIMPLEMENTED)
    assert decode_sunssf((-2) & 0xFFFF) == -2

    # int16 饱和裁剪
    assert encode_int16_clamped(500.0, -2) == 32767
    assert encode_int16_clamped(-500.0, -2) == ((-32768) & 0xFFFF)

    adapter = SunSpecModbusAdapter(sim, write_enabled=True)
    r = adapter.apply_setpoint_nonblocking(400.0, dry_run=False, ramp_s=2, revert_timeout_s=30)
    assert r.written is True
    assert r.pending_verify_kw == pytest.approx(400.0)
    # 强制写入顺序：最后一条写寄存器必须是 StorCtl_Mod
    ctl_addr = sim._p124("StorCtl_Mod")
    assert sim.write_log[-1] == (ctl_addr, 2)

    # 释放控制权写 StorCtl_Mod=0
    adapter.release_control()
    assert sim._get124("StorCtl_Mod") == 0


def test_hil_closed_loop_tracking_watchdog_silent_drop_and_bms_derate():
    sim = HILBessModbusSimulator(rated_power_kw=1000.0, capacity_kwh=2000.0, initial_soc=0.60)
    adapter = SunSpecModbusAdapter(sim, write_enabled=True, max_consecutive_failures=3, revert_timeout_s=5)
    runtime = EdgeRuntime(adapter, control_mode="auto", env_enabled=True, watchdog_timeout_s=5.0)

    # 1) 正常功率跟踪（第 1 拍写，第 2 拍回读核验 ok）
    d1, r1 = runtime.run_cycle(
        p_load_kw=1200.0, allowed_charge_kw=1000.0, allowed_discharge_kw=1000.0, l2_plan_kw=300.0
    )
    assert d1.active_layer == "P4" and d1.target_kw == pytest.approx(300.0) and r1.written is True
    phys = sim.step(1.0)
    assert phys["actual_power_kw"] == pytest.approx(300.0, abs=1.0)
    _, r2 = runtime.run_cycle(
        p_load_kw=1200.0, allowed_charge_kw=1000.0, allowed_discharge_kw=1000.0, l2_plan_kw=300.0
    )
    assert r2.verify_status == "ok"

    # 2) BMS 突降 50%：2 个周期内必须钳位至 500 kW
    sim.inject_fault("bms_derate", 0.5)
    d_bms, _ = runtime.run_cycle(
        p_load_kw=1500.0,
        allowed_charge_kw=sim.allowed_power_kw,
        allowed_discharge_kw=sim.allowed_power_kw,
        l2_plan_kw=900.0,
    )
    assert d_bms.active_layer == "P1" and d_bms.target_kw == pytest.approx(500.0)
    phys_bms = sim.step(1.0)
    assert phys_bms["actual_power_kw"] == pytest.approx(500.0, abs=1.0)
    sim.clear_fault("bms_derate")

    # 3) 静默丢写连续 3 拍触发告警并降级为 manual
    sim.inject_fault("silent_drop_write", True)
    # 逐拍写入不同设定值，确保每次下发后下一拍回读都出现明显偏差
    for idx, tgt in enumerate((200.0, 600.0, 800.0, 400.0)):
        runtime.run_cycle(
            p_load_kw=1500.0, allowed_charge_kw=1000.0, allowed_discharge_kw=1000.0, l2_plan_kw=tgt
        )
        if idx >= 3:
            break
    assert adapter.degraded_to_manual is True
    assert runtime.control_mode == "manual"
    assert runtime.can_write_hardware is False
    sim.clear_fault("silent_drop_write")

    # 4) 断网超时：InOutWRte_RvrtTms 倒计时归零自动释放控制权归零
    adapter.reset_manual_degradation()
    runtime.control_mode = "auto"
    runtime.run_cycle(
        p_load_kw=1500.0, allowed_charge_kw=1000.0, allowed_discharge_kw=1000.0, l2_plan_kw=400.0
    )
    for _ in range(6):
        phys_end = sim.step(1.0)
    assert phys_end["stor_ctl_mod"] == 0.0
    assert phys_end["actual_power_kw"] == 0.0

    # 5) 故障注入覆盖：disconnect / estop / sensor_stuck
    sim.inject_fault("disconnect", True)
    d_disc, r_disc = runtime.run_cycle(
        p_load_kw=1200.0, allowed_charge_kw=1000.0, allowed_discharge_kw=1000.0, l2_plan_kw=300.0
    )
    assert d_disc.active_layer == "P0" and d_disc.release_control is True and r_disc.written is False
    sim.clear_fault("disconnect")

    sim.inject_fault("estop", True)
    d_estop = arbitrate_priority_stack(
        EdgeSnapshot(
            ts_utc="2026-12-26T00:00:00Z", telemetry_age_s=0.1, p_load_kw=1000.0,
            soc=0.5, allowed_charge_kw=1000.0, allowed_discharge_kw=1000.0, estop_active=True, l2_plan_kw=500.0,
        )
    )
    assert d_estop.active_layer == "P0" and d_estop.target_kw == 0.0
    sim.clear_fault("estop")

    before_stuck = sim.read_holding_registers(sim._p124("ChaState"), count=1).registers[0]
    sim.inject_fault("sensor_stuck", True)
    sim.soc = 0.25
    sim.step(1.0)
    after_stuck = sim.read_holding_registers(sim._p124("ChaState"), count=1).registers[0]
    assert after_stuck == before_stuck
    sim.clear_fault("sensor_stuck")


def test_priority_stack_dual_gate_zero_web_deps_and_p99_latency():
    # P2 防逆流 & 需量压线 & P3 DR 覆写
    d_exp = arbitrate_priority_stack(
        EdgeSnapshot(
            ts_utc="2026-12-26T00:00:00Z", telemetry_age_s=0.2, p_load_kw=300.0,
            soc=0.6, allowed_charge_kw=1000.0, allowed_discharge_kw=1000.0,
            l2_plan_kw=800.0, allow_backfeed=False, export_limit_kw=0.0,
        )
    )
    assert d_exp.active_layer == "P2" and d_exp.target_kw == pytest.approx(300.0)

    d_dem = arbitrate_priority_stack(
        EdgeSnapshot(
            ts_utc="2026-12-26T00:00:00Z", telemetry_age_s=0.2, p_load_kw=1000.0,
            soc=0.6, allowed_charge_kw=1000.0, allowed_discharge_kw=1000.0,
            l2_plan_kw=-600.0, demand_cap_kw=1200.0,
        )
    )
    assert d_dem.active_layer == "P2" and d_dem.target_kw == pytest.approx(-200.0)

    d_dr = arbitrate_priority_stack(
        EdgeSnapshot(
            ts_utc="2026-12-26T00:00:00Z", telemetry_age_s=0.2, p_load_kw=1000.0,
            soc=0.6, allowed_charge_kw=1000.0, allowed_discharge_kw=1000.0,
            l2_plan_kw=-300.0, active_dr_kw=400.0,
        )
    )
    assert d_dr.active_layer == "P3" and d_dr.target_kw == pytest.approx(400.0)

    # 双重启用门控：EDGE_CONTROL_ENABLED=false 或 shadow 绝不写入
    sim = HILBessModbusSimulator()
    adapter = SunSpecModbusAdapter(sim, write_enabled=True)
    rt_shadow = EdgeRuntime(adapter, control_mode="shadow", env_enabled=True)
    rt_disabled = EdgeRuntime(adapter, control_mode="auto", env_enabled=False)
    rt_shadow.run_cycle(p_load_kw=1200.0, allowed_charge_kw=1000.0, allowed_discharge_kw=1000.0, l2_plan_kw=300.0)
    rt_disabled.run_cycle(p_load_kw=1200.0, allowed_charge_kw=1000.0, allowed_discharge_kw=1000.0, l2_plan_kw=300.0)
    assert len(sim.write_log) == 0

    # edge/main.py 零 fastapi / Web UI / LLM 依赖
    edge_src = Path("edge/main.py").read_text(encoding="utf-8")
    tree = ast.parse(edge_src)
    imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for n in node.names:
                imports.add(n.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.add(node.module.split(".")[0])
    assert imports.isdisjoint({"fastapi", "uvicorn", "langchain", "langgraph", "openai"})

    # 100 拍连续运行：验证单周期 P99 < 250ms 与 /healthz、/metrics 端点
    rt_auto = EdgeRuntime(SunSpecModbusAdapter(sim, write_enabled=True), control_mode="auto", env_enabled=True)
    times_ms = []
    for _ in range(100):
        t0 = time.perf_counter()
        rt_auto.run_cycle(p_load_kw=1200.0, allowed_charge_kw=1000.0, allowed_discharge_kw=1000.0, l2_plan_kw=250.0)
        sim.step(1.0)
        times_ms.append((time.perf_counter() - t0) * 1000.0)
    assert float(np.percentile(times_ms, 99)) < 250.0

    srv = create_status_server(rt_auto, host="127.0.0.1", port=0)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        hz = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3).read().decode("utf-8"))
        assert hz["ok"] is True and hz["cycles_total"] == 100
        mt = urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=3).read().decode("utf-8")
        assert "tideshift_edge_cycles_total 100" in mt
    finally:
        srv.shutdown()
        srv.server_close()


def test_sunspec_fc3_fc16_block_io_and_roundtrip_budget():
    """B4-07：SunSpec FC3 块读 + FC16 块写稳态单拍总往返 <= 4 次，且末条写为 StorCtl_Mod。"""
    sim = HILBessModbusSimulator(rated_power_kw=1000.0, capacity_kwh=2000.0, initial_soc=0.60)
    ctl_addr = sim._p124("StorCtl_Mod")

    class _CountingClient:
        def __init__(self, inner, *, support_fc16=True):
            self._inner = inner
            self._support_fc16 = support_fc16
            self.ops = []
            if support_fc16:
                self.write_registers = self._write_registers

        def read_holding_registers(self, address, count=1, slave=1, device_id=None):
            self.ops.append(("fc3", address, count))
            return self._inner.read_holding_registers(address, count=count, slave=slave, device_id=device_id)

        def write_register(self, address, value, slave=1, device_id=None):
            self.ops.append(("fc6", address, value))
            return self._inner.write_register(address, value, slave=slave, device_id=device_id)

        def _write_registers(self, address, values, slave=1, device_id=None):
            self.ops.append(("fc16", address, list(values)))
            return self._inner.write_registers(address, values, slave=slave, device_id=device_id)

    cli = _CountingClient(sim, support_fc16=True)
    adapter = SunSpecModbusAdapter(cli, write_enabled=True)
    adapter.ensure_discovered()

    # 第 1 拍（idle）：1 次 FC3 + 1 次 FC16 + 1 次 FC6 = 3 次往返 <= 4
    cli.ops.clear()
    r1 = adapter.apply_setpoint_nonblocking(400.0, dry_run=False, ramp_s=2, revert_timeout_s=30)
    assert r1.written is True
    assert len(cli.ops) <= 4, f"tick 1 ops too many: {cli.ops}"
    assert any(op[0] == "fc16" for op in cli.ops)
    writes_1 = [op for op in cli.ops if op[0] in ("fc6", "fc16")]
    assert writes_1[-1] == ("fc6", ctl_addr, 2)

    # 第 2 拍（带上一拍回读核验）：复用状态与 SF，仍仅 3 次往返 <= 4
    sim.step(1.0)
    cli.ops.clear()
    r2 = adapter.apply_setpoint_nonblocking(350.0, dry_run=False, ramp_s=2, revert_timeout_s=30)
    assert r2.written is True and r2.verify_status == "ok"
    assert len(cli.ops) <= 4, f"tick 2 ops too many: {cli.ops}"
    writes_2 = [op for op in cli.ops if op[0] in ("fc6", "fc16")]
    assert writes_2[-1] == ("fc6", ctl_addr, 2)

    # 不支持 write_registers 时优雅回退逐寄存器写，且末条写仍为 StorCtl_Mod
    cli_fb = _CountingClient(sim, support_fc16=False)
    adapter_fb = SunSpecModbusAdapter(cli_fb, write_enabled=True)
    adapter_fb.ensure_discovered()
    cli_fb.ops.clear()
    r_fb = adapter_fb.apply_setpoint_nonblocking(200.0, dry_run=False, ramp_s=1, revert_timeout_s=30)
    assert r_fb.written is True
    writes_fb = [op for op in cli_fb.ops if op[0] == "fc6"]
    assert len(writes_fb) == 6
    assert writes_fb[-1] == ("fc6", ctl_addr, 2)
