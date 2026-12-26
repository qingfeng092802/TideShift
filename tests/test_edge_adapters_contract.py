# -*- coding: utf-8 -*-
"""Phase 3.4 边缘协议适配器契约与簇级 BMS / 孤岛硬联锁测试。"""
from __future__ import annotations

import json

import pandas as pd
import pytest

from src.adapters.ems_protocol import EMSTelemetry, apply_safety_interlocks
from src.adapters.iec104_adapter import encode_setpoint_frame
from src.adapters.modbus_tcp import DEFAULT_POINT_MAP, ModbusTCPAdapter, decode_register, encode_register
from src.adapters.mqtt_adapter import MQTTAdapter
from src.adapters.ocpp_adapter import build_charging_profile
from src.adapters.openadr_adapter import parse_openadr_event
from src.utils.config import CONFIG


class _FakeResp:
    def __init__(self, registers):
        self.registers = registers

    def isError(self):
        return False


class _FakeModbusClient:
    def __init__(self, regs, *, silent_drop_write=False):
        self.regs = dict(regs)
        self.writes = []
        self.silent_drop_write = silent_drop_write

    def read_holding_registers(self, address, count=1, slave=1):
        return _FakeResp([self.regs[address]])

    def write_register(self, address, value, slave=1):
        self.writes.append((address, value))
        if not self.silent_drop_write:
            self.regs[address] = value
        return _FakeResp([value])


class _FakeMQTTClient:
    def __init__(self):
        self.published = []

    def publish(self, topic, payload, qos=1):
        self.published.append((topic, payload, qos))


def test_bms_health_derate_and_island_interlocks():
    base = EMSTelemetry(
        site_id="s1",
        timestamp=pd.Timestamp("2024-07-15 12:00"),
        soc=0.6,
        battery_temp_c=30.0,
        ambient_temp_c=30.0,
        load_kw=400.0,
        allow_backfeed=True,
    )
    # 压差 200mV 降额 50% -> 500kW
    tel_vd = EMSTelemetry(**{**base.__dict__, "cell_v_min_mv": 3200.0, "cell_v_max_mv": 3400.0})
    p_vd, r_vd = apply_safety_interlocks(900.0, tel_vd, battery_cfg=CONFIG.battery)
    assert p_vd == pytest.approx(400.0) or p_vd <= 500.0
    assert any("压差" in x for x in r_vd)

    # 簇故障位图非零强停
    tel_flt = EMSTelemetry(**{**base.__dict__, "rack_fault_bitmap": 4})
    p_flt, _ = apply_safety_interlocks(500.0, tel_flt, battery_cfg=CONFIG.battery)
    assert p_flt == 0.0

    # 离网孤岛禁止外送，限至本地负荷 400kW
    tel_isl = EMSTelemetry(**{**base.__dict__, "grid_connected": False})
    p_isl, r_isl = apply_safety_interlocks(800.0, tel_isl, battery_cfg=CONFIG.battery)
    assert p_isl == pytest.approx(400.0)
    assert any("孤岛" in x for x in r_isl)


def test_modbus_mqtt_write_guards_and_codecs():
    spec_t = DEFAULT_POINT_MAP["battery_temp_c"]
    raw_neg = encode_register(-12.5, spec_t)
    assert decode_register(raw_neg, spec_t) == pytest.approx(-12.5)

    cli = _FakeModbusClient({100: 600, 101: 300, 102: 280, 103: 900, 104: 0})
    mb_ro = ModbusTCPAdapter(CONFIG.battery, client=cli, write_enabled=False)
    res_ro = mb_ro.write_power_setpoint("s1", 300.0)
    assert res_ro.written is False and res_ro.dry_run is True and len(cli.writes) == 0

    mb_rw = ModbusTCPAdapter(CONFIG.battery, client=cli, write_enabled=True)
    res_rw = mb_rw.write_power_setpoint("s1", 300.0, dry_run=False)
    assert res_rw.written is True and len(cli.writes) == 1

    mq_cli = _FakeMQTTClient()
    mq = MQTTAdapter(CONFIG.battery, client=mq_cli, write_enabled=True)
    mq.on_telemetry_json(json.dumps({"site_id": "s1", "soc": 0.6, "battery_temp_c": 30, "load_kw": 800}))
    mq.set_heartbeat_age(120.0)
    res_hb = mq.write_power_setpoint("s1", 500.0, dry_run=False)
    assert res_hb.applied_kw == 0.0 and any("看门狗" in x for x in res_hb.interlock_reasons)


def test_iec104_ocpp_and_openadr_security():
    f = encode_setpoint_frame(16385, 250.5)
    assert f["asdu_type"] == "C_SE_NC_1" and f["value"] == 250.5

    prof = build_charging_profile(1, 120.0, duration_s=900)
    assert prof["action"] == "SetChargingProfile"
    assert prof["csChargingProfiles"]["chargingSchedule"]["chargingSchedulePeriod"][0]["limit"] == 120000.0  # type: ignore[index]

    xml = (
        "<oadrEvent><startHour>14</startHour><durationHours>2</durationHours>"
        "<signalValue>400</signalValue></oadrEvent>"
    )
    sig = parse_openadr_event(xml, event_date="2024-07-15")
    assert sig.start_time == "2024-07-15 14:00" and sig.end_time == "2024-07-15 16:00"
    assert sig.target_reduction_kw == 400.0

    sig_j = parse_openadr_event(
        json.dumps({"start_hour": 2, "duration_hours": 3, "target_kw": 300, "dr_type": "valley_filling"}),
        event_date="2024-07-15",
    )
    assert sig_j.start_time == "2024-07-15 02:00" and sig_j.end_time == "2024-07-15 05:00"
    assert sig_j.dr_type == "valley_filling"

    with pytest.raises(ValueError, match="XXE"):
        parse_openadr_event('<!DOCTYPE foo [<!ENTITY x "bar">]><r>&x;</r>')


class _ErrorResp:
    def isError(self):
        return True


class _FailingModbusClient(_FakeModbusClient):
    def __init__(self, regs, fail_at_addr=None):
        super().__init__(regs)
        self.fail_at_addr = fail_at_addr

    def read_holding_registers(self, address, count=1, slave=1):
        if self.fail_at_addr is None or address == self.fail_at_addr:
            return _ErrorResp()
        return super().read_holding_registers(address, count=count, slave=slave)


def test_modbus_watchdog_disconnect_expiry_and_ttl_guard():
    # 1) 读寄存器失败时不得刷新看门狗心跳
    fail_cli = _FailingModbusClient({100: 600, 101: 300, 102: 280, 103: 900, 104: 0}, fail_at_addr=103)
    mb_fail = ModbusTCPAdapter(CONFIG.battery, client=fail_cli, write_enabled=True)
    mb_fail._last_hb -= 120.0
    age_before = mb_fail.heartbeat()
    with pytest.raises(RuntimeError, match="Modbus 读取失败"):
        mb_fail.read_telemetry("s1")
    assert mb_fail.heartbeat() >= age_before

    # 2) 心跳超期（兼容默认 watchdog_timeout_s=60.0）时必须 100% 拒绝下发写寄存器
    ok_cli = _FakeModbusClient({100: 600, 101: 300, 102: 280, 103: 900, 104: 0})
    mb_exp = ModbusTCPAdapter(CONFIG.battery, client=ok_cli, write_enabled=True)
    assert mb_exp.interlock_cfg.watchdog_timeout_s == pytest.approx(60.0)
    mb_exp._last_hb -= 75.0
    res_exp = mb_exp.write_power_setpoint("s1", 300.0, actor="ops-1", ttl_s=120, dry_run=False)
    assert res_exp.written is False
    assert res_exp.applied_kw == 0.0
    assert len(ok_cli.writes) == 0
    assert any("看门狗" in r and "ops-1" in r for r in res_exp.interlock_reasons)

    # 3) ttl_s <= 0 或布尔值必须拒绝写入
    mb_ttl = ModbusTCPAdapter(CONFIG.battery, client=ok_cli, write_enabled=True)
    for bad_ttl in (0, -10, False):
        res_bad = mb_ttl.write_power_setpoint("s1", 300.0, actor="ops-2", ttl_s=bad_ttl, dry_run=False)  # type: ignore[arg-type]
        assert res_bad.written is False
        assert res_bad.applied_kw == 0.0
        assert any("TTL" in r and "ops-2" in r for r in res_bad.interlock_reasons)
    assert len(ok_cli.writes) == 0


def test_modbus_write_readback_silent_drop_rejected():
    """B4-07：旧 ModbusTCPAdapter 写后回读发现静默丢写时必须返回 written=False。"""
    drop_cli = _FakeModbusClient(
        {100: 600, 101: 300, 102: 280, 103: 900, 104: 0, 200: 0},
        silent_drop_write=True,
    )
    mb = ModbusTCPAdapter(CONFIG.battery, client=drop_cli, write_enabled=True)
    res = mb.write_power_setpoint("s1", 300.0, actor="ops-rb", ttl_s=120, dry_run=False)
    assert len(drop_cli.writes) == 1
    assert res.written is False
    assert any("回读偏差" in r for r in res.interlock_reasons)

    # 正常回读在容差内（如目标 300.0、回读 298.0 <= 6.0）判定成功
    class _JitterClient(_FakeModbusClient):
        def write_register(self, address, value, slave=1):
            self.writes.append((address, value))
            self.regs[address] = 298
            return _FakeResp([value])

    jit_cli = _JitterClient({100: 600, 101: 300, 102: 280, 103: 900, 104: 0, 200: 0})
    mb_ok = ModbusTCPAdapter(CONFIG.battery, client=jit_cli, write_enabled=True)
    res_ok = mb_ok.write_power_setpoint("s1", 300.0, actor="ops-rb", ttl_s=120, dry_run=False)
    assert res_ok.written is True
