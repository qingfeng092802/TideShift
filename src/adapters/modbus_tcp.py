# -*- coding: utf-8 -*-
"""Modbus TCP 边缘驱动（Phase 3.4，可配置点表缩放 + 可选 pymodbus 懒加载）。"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Any, Dict, Optional

import pandas as pd

from src.adapters.ems_protocol import (
    EMSAdapter,
    EMSCommandResult,
    EMSTelemetry,
    InterlockConfig,
    apply_safety_interlocks,
    write_enabled_from_env,
)
from src.adapters.sunspec_modbus import call_modbus
from src.utils.config import BatteryConfig
from src.utils.logger import get_logger

_log = get_logger("modbus_tcp")


@dataclass(frozen=True)
class RegisterDef:
    address: int
    scale: float = 1.0
    offset: float = 0.0
    signed: bool = False


def decode_register(raw: int, spec: RegisterDef) -> float:
    """按点表缩放与有符号补码解码单个保持寄存器。"""
    val = int(raw) & 0xFFFF
    if spec.signed and val >= 0x8000:
        val -= 0x10000
    return val * float(spec.scale) + float(spec.offset)


def encode_register(value: float, spec: RegisterDef) -> int:
    """将工程值按点表缩放编码为 16 位寄存器整数。"""
    scaled = int(round((float(value) - float(spec.offset)) / float(spec.scale)))
    if spec.signed:
        return max(-32768, min(32767, scaled)) & 0xFFFF
    return max(0, min(65535, scaled))


DEFAULT_POINT_MAP: Dict[str, RegisterDef] = {
    "soc": RegisterDef(address=100, scale=0.001),
    "battery_temp_c": RegisterDef(address=101, scale=0.1, signed=True),
    "ambient_temp_c": RegisterDef(address=102, scale=0.1, signed=True),
    "load_kw": RegisterDef(address=103, scale=1.0),
    "bms_fault": RegisterDef(address=104, scale=1.0),
    "setpoint_kw": RegisterDef(address=200, scale=1.0, signed=True),
}


class ModbusTCPAdapter(EMSAdapter):
    """基于可配置点表的 Modbus TCP 适配器（支持注入 mock client 做无硬件测试）。"""

    def __init__(
        self,
        battery_cfg: BatteryConfig,
        *,
        host: str = "127.0.0.1",
        port: int = 502,
        unit_id: int = 1,
        point_map: Optional[Dict[str, RegisterDef]] = None,
        client: Optional[Any] = None,
        write_enabled: Optional[bool] = None,
        interlock_cfg: Optional[InterlockConfig] = None,
    ) -> None:
        self.battery_cfg = battery_cfg
        self.host = host
        self.port = int(port)
        self.unit_id = int(unit_id)
        self.point_map = dict(point_map or DEFAULT_POINT_MAP)
        self._client = client
        self.write_enabled = write_enabled_from_env() if write_enabled is None else bool(write_enabled)
        self.interlock_cfg = interlock_cfg or InterlockConfig(dt_hours=battery_cfg.time_step_hours)
        self._last_hb = time.monotonic()

    def _ensure_client(self) -> Any:
        if self._client is not None:
            return self._client
        try:
            from pymodbus.client import ModbusTcpClient  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError("未安装可选依赖 edge（pymodbus）：pip install -e '.[edge]'") from exc
        self._client = ModbusTcpClient(host=self.host, port=self.port)
        self._client.connect()
        return self._client

    def heartbeat(self) -> float:
        return max(0.0, time.monotonic() - self._last_hb)

    def read_telemetry(self, site_id: str) -> EMSTelemetry:
        cli = self._ensure_client()
        pm = self.point_map

        def _rd(key: str) -> float:
            spec = pm[key]
            resp = call_modbus(cli.read_holding_registers, spec.address, count=1, unit_id=self.unit_id)
            if resp.isError():
                raise RuntimeError(f"Modbus 读取失败：{key} @ {spec.address}")
            return decode_register(resp.registers[0], spec)

        tel = EMSTelemetry(
            site_id=site_id,
            timestamp=pd.Timestamp.now(tz="UTC").tz_localize(None),
            soc=_rd("soc"),
            battery_temp_c=_rd("battery_temp_c"),
            ambient_temp_c=_rd("ambient_temp_c"),
            load_kw=_rd("load_kw"),
            bms_fault=bool(_rd("bms_fault") >= 1.0),
        )
        # 仅在全部寄存器成功读取且解码后刷新看门狗心跳
        self._last_hb = time.monotonic()
        return tel

    def write_power_setpoint(
        self,
        site_id: str,
        requested_kw: float,
        *,
        ttl_s: int = 900,
        actor: str = "system",
        dry_run: Optional[bool] = None,
    ) -> EMSCommandResult:
        is_dry = (not self.write_enabled) if dry_run is None else bool(dry_run or not self.write_enabled)
        if isinstance(ttl_s, bool) or int(ttl_s) <= 0:
            reason = f"非法指令 TTL（ttl_s={ttl_s} <= 0），拒绝下发 Modbus 写寄存器 (actor={actor})"
            _log.warning("site=%s actor=%s %s", site_id, actor, reason)
            return EMSCommandResult(
                cmd_id=uuid.uuid4().hex[:12],
                site_id=site_id,
                requested_kw=float(requested_kw),
                applied_kw=0.0,
                written=False,
                interlock_reasons=[reason],
                dry_run=is_dry,
            )

        # 在 read_telemetry() 刷新心跳之前采样，确保看门狗超期不会被写入自身掩盖
        pre_hb_age = self.heartbeat()
        if pre_hb_age > self.interlock_cfg.watchdog_timeout_s:
            reason = (
                f"通信看门狗超时（{pre_hb_age:.1f}s > {self.interlock_cfg.watchdog_timeout_s:.1f}s），"
                f"拒绝下发 Modbus 写寄存器 (actor={actor}, ttl_s={int(ttl_s)})"
            )
            _log.warning("site=%s actor=%s %s", site_id, actor, reason)
            return EMSCommandResult(
                cmd_id=uuid.uuid4().hex[:12],
                site_id=site_id,
                requested_kw=float(requested_kw),
                applied_kw=0.0,
                written=False,
                interlock_reasons=[reason],
                dry_run=is_dry,
            )

        tel = self.read_telemetry(site_id)
        applied, reasons = apply_safety_interlocks(
            requested_kw,
            tel,
            battery_cfg=self.battery_cfg,
            interlock_cfg=self.interlock_cfg,
            last_heartbeat_age_s=pre_hb_age,
        )
        written = False
        if is_dry:
            reasons.append("EMS_WRITE_ENABLED=false 或 dry_run=true，拒绝下发 Modbus 写寄存器")
        else:
            cli = self._ensure_client()
            spec = self.point_map["setpoint_kw"]
            reg_val = encode_register(applied, spec)
            resp = call_modbus(cli.write_register, spec.address, reg_val, unit_id=self.unit_id)
            if resp.isError():
                raise RuntimeError(f"Modbus 写寄存器失败 @ {spec.address}")
            rb = call_modbus(cli.read_holding_registers, spec.address, count=1, unit_id=self.unit_id)
            if rb.isError() or not getattr(rb, "registers", None):
                written = False
                reasons.append(f"写后回读失败 @ {spec.address}，判定写入未生效")
            else:
                rb_kw = decode_register(rb.registers[0], spec)
                tol = max(1.0, 0.02 * abs(float(applied)))
                if abs(rb_kw - float(applied)) > tol:
                    written = False
                    reasons.append(
                        f"写后回读偏差超标（目标={float(applied):.2f}kW，"
                        f"回读={rb_kw:.2f}kW，容差={tol:.2f}kW），判定写入未生效"
                    )
                else:
                    written = True
        _log.info(
            "site=%s actor=%s ttl_s=%d req=%.2f applied=%.2f written=%s dry_run=%s",
            site_id,
            actor,
            int(ttl_s),
            float(requested_kw),
            float(applied),
            written,
            is_dry,
        )
        return EMSCommandResult(
            cmd_id=uuid.uuid4().hex[:12],
            site_id=site_id,
            requested_kw=float(requested_kw),
            applied_kw=float(applied),
            written=written,
            interlock_reasons=reasons,
            dry_run=is_dry,
        )
