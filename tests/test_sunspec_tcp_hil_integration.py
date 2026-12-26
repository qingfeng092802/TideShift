# -*- coding: utf-8 -*-
"""B2-03 动态 TCP HIL 仿真器集成测试（桥接 DataBlock 必跑；pymodbus 可用时跑真实 Socket）。"""
from __future__ import annotations

import ast
import importlib.util
import json
import socket
import threading
import time
import urllib.request
from pathlib import Path

import numpy as np
import pytest

from edge.main import EdgeRuntime
from simulators.hil_bess_modbus import (
    HILBessModbusSimulator,
    SimBridgeDataBlock,
    run_tcp_server,
    start_fault_http_server,
)
from src.adapters.sunspec_modbus import SunSpecModbusAdapter, discover_sunspec_models

HAS_PYMODBUS = importlib.util.find_spec("pymodbus") is not None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_hil_does_not_import_driver_offsets_and_bridge_datablock_works():
    hil_src = Path("simulators/hil_bess_modbus.py").read_text(encoding="utf-8")
    tree = ast.parse(hil_src)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert "sunspec_modbus" not in node.module
        if isinstance(node, ast.Import):
            for n in node.names:
                assert "sunspec_modbus" not in n.name

    sim = HILBessModbusSimulator(rated_power_kw=1000.0, capacity_kwh=2000.0, initial_soc=0.55)
    blk = SimBridgeDataBlock(sim)
    assert blk.validate(sim.BASE_ADDR, 2) is True
    assert blk.getValues(sim.BASE_ADDR, 2) == [0x5375, 0x6E53]

    # 实时转发写入并响应 silent_drop_write / disconnect 故障
    ctl_addr = sim._p124("StorCtl_Mod")
    blk.setValues(ctl_addr, [2])
    assert blk.getValues(ctl_addr, 1) == [2]

    sim.inject_fault("silent_drop_write", True)
    blk.setValues(ctl_addr, [0])
    assert blk.getValues(ctl_addr, 1) == [2]
    sim.clear_fault("silent_drop_write")

    sim.inject_fault("disconnect", True)
    assert blk.validate(sim.BASE_ADDR, 2) is False
    sim.clear_fault("disconnect")

    # HTTP 故障注入端点 POST /fault
    srv = start_fault_http_server(sim, port=0)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/fault",
            data=json.dumps({"kind": "bms_derate", "value": 0.5}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        res = json.loads(urllib.request.urlopen(req, timeout=3).read().decode("utf-8"))
        assert res["ok"] is True
        assert sim.allowed_power_kw == pytest.approx(500.0)
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.skipif(not HAS_PYMODBUS, reason="pymodbus not installed in this environment")
def test_real_tcp_socket_sunspec_hil_closed_loop():
    from pymodbus.client import ModbusTcpClient  # type: ignore[import-not-found]

    port = _free_port()
    stop_ev = threading.Event()
    sim = HILBessModbusSimulator(rated_power_kw=1000.0, capacity_kwh=2000.0, initial_soc=0.55)
    t = threading.Thread(
        target=run_tcp_server,
        kwargs={"host": "127.0.0.1", "port": port, "sim": sim, "step_interval_s": 0.2, "stop_event": stop_ev},
        daemon=True,
    )
    t.start()
    time.sleep(0.5)

    cli = ModbusTcpClient(host="127.0.0.1", port=port)
    try:
        assert cli.connect() is True
        models = discover_sunspec_models(cli, base_addrs=(40000,))
        assert set(models.keys()) >= {1, 123, 124}

        adapter = SunSpecModbusAdapter(cli, write_enabled=True, revert_timeout_s=2)
        rt = EdgeRuntime(adapter, control_mode="auto", env_enabled=True)
        times_ms = []
        for _ in range(10):
            t0 = time.perf_counter()
            rt.run_cycle(p_load_kw=1200.0, l2_plan_kw=400.0)
            times_ms.append((time.perf_counter() - t0) * 1000.0)
        assert float(np.percentile(times_ms, 99)) < 250.0
        # 10 拍真 TCP 耗时通常低于物理线程步长 (0.2s)，等待至少 1 拍物理演化后再核验实际功率
        time.sleep(0.35)
        assert abs(sim.actual_power_kw - 400.0) <= 4.0

        # 停止写入等待 RvrtTms 倒计时自动归零
        time.sleep(2.6)
        assert sim._get124("StorCtl_Mod") == 0
        assert sim.actual_power_kw == 0.0

        # 静默丢写连续 3 拍降级 manual
        sim.inject_fault("silent_drop_write", True)
        for tgt in (200.0, 600.0, 800.0, 300.0):
            rt.run_cycle(p_load_kw=1200.0, l2_plan_kw=tgt)
        assert adapter.degraded_to_manual is True
    finally:
        cli.close()
        stop_ev.set()
