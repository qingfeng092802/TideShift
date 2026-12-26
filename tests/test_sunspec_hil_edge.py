# -*- coding: utf-8 -*-
"""Milestone 3（P2-1 ~ P2-3）验收测试：SunSpec 124/123 + HIL 仿真器 + 独立 1s IPO 边缘进程。"""
from __future__ import annotations

import ast
import json
import threading
import time
import urllib.request
from pathlib import Path

import numpy as np
import pytest

from edge.main import EdgeRuntime, create_status_server
from simulators.hil_bess_modbus import HILBessModbusSimulator
from src.adapters.sunspec_modbus import (
    SF_UNIMPLEMENTED,
    SunSpecModbusAdapter,
    decode_sunssf,
    discover_sunspec_models,
    encode_int16_clamped,
)
from src.engine.edge_control_loop import EdgeSnapshot, arbitrate_priority_stack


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
