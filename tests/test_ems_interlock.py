# -*- coding: utf-8 -*-
"""Phase 2.4 验收测试：EMS 默认只读、安全硬联锁优先级与审计留痕。"""
from __future__ import annotations

import pandas as pd
import pytest

from src.adapters.ems_protocol import (
    EMSTelemetry,
    InterlockConfig,
    SimulatedEMSAdapter,
    apply_safety_interlocks,
)
from src.data.ts_store import TSStore
from src.utils.config import CONFIG


def test_ems_default_read_only_blocks_writes(tmp_path):
    store = TSStore(str(tmp_path / "ems.db"))
    try:
        adapter = SimulatedEMSAdapter(CONFIG.battery, audit_store=store, write_enabled=False)
        tel = EMSTelemetry(
            site_id="s1", timestamp=pd.Timestamp("2024-07-15 12:00"),
            soc=0.6, battery_temp_c=30.0, ambient_temp_c=28.0, load_kw=1500.0,
        )
        adapter.seed_telemetry(tel)
        res = adapter.write_power_setpoint("s1", 500.0, actor="operator")
        assert res.written is False
        assert res.dry_run is True
        assert res.applied_kw == pytest.approx(0.0)
        ok, cnt = store.verify_audit_chain()
        assert ok is True and cnt == 1
    finally:
        store.close()


def test_safety_interlocks_enforce_priority_order():
    base = {
        "site_id": "s1",
        "timestamp": pd.Timestamp("2024-07-15 12:00"),
        "soc": 0.6,
        "battery_temp_c": 30.0,
        "ambient_temp_c": 28.0,
        "load_kw": 400.0,
        "transformer_limit_kw": 1000.0,
        "allow_backfeed": False,
    }
    # 1) BMS 故障 → 强制 0 kW
    p, rs = apply_safety_interlocks(800.0, EMSTelemetry(**{**base, "bms_fault": True}), battery_cfg=CONFIG.battery)
    assert p == 0.0 and any("BMS" in r for r in rs)

    # 2) 看门狗超时 → 强制 0 kW
    p, rs = apply_safety_interlocks(
        800.0, EMSTelemetry(**base), battery_cfg=CONFIG.battery,
        interlock_cfg=InterlockConfig(watchdog_timeout_s=30.0), last_heartbeat_age_s=60.0,
    )
    assert p == 0.0 and any("看门狗" in r for r in rs)

    # 3) 热降额（50℃ → 500 kW 上限）+ 防逆流（load=400 kW → 最多放 400 kW）
    p, rs = apply_safety_interlocks(
        900.0, EMSTelemetry(**{**base, "battery_temp_c": 50.0}), battery_cfg=CONFIG.battery
    )
    assert p == pytest.approx(400.0)
    assert any("热线性降额" in r for r in rs) and any("防逆流" in r for r in rs)

    # 4) 变压器防过载（load=400, limit=1000 → 最大充电 600 kW 即 -600）
    p, rs = apply_safety_interlocks(-900.0, EMSTelemetry(**base), battery_cfg=CONFIG.battery)
    assert p == pytest.approx(-600.0) and any("防过载" in r for r in rs)
