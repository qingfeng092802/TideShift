# -*- coding: utf-8 -*-
"""EMS / BMS 现场协议抽象与安全硬联锁栈。

默认安全红线：
- EMS_WRITE_ENABLED 默认 false（只读/影子模式，任何下发均被拒绝并记录）；
- 不可逆硬联锁优先级：
  1) BMS 急停 / 过温过压故障 → 强制 0 kW；
  2) 通信看门狗超时 → 强制 0 kW；
  3) 变压器防过载 / 防逆流 → 钳制电网取电与反送功率；
  4) 热线性降额（45~55℃ 限流，>=55℃ 停机）；
  5) SOC 上下限防过充过放。
"""
from __future__ import annotations

import os
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Dict, List, Optional

import pandas as pd

from src.data.ts_store import TSStore
from src.models.battery_thermal_model import BatteryThermalModel
from src.utils.config import BatteryConfig


def write_enabled_from_env() -> bool:
    return os.getenv("EMS_WRITE_ENABLED", "false").strip().lower() in ("1", "true", "yes")


@dataclass(frozen=True)
class EMSTelemetry:
    site_id: str
    timestamp: pd.Timestamp
    soc: float
    battery_temp_c: float
    ambient_temp_c: float
    load_kw: float
    bms_fault: bool = False
    allow_backfeed: bool = False
    transformer_limit_kw: float = 3000.0
    # Phase 3.4：簇级 BMS 健康遥测与离网/孤岛状态（均带安全默认值）
    cell_v_min_mv: Optional[float] = None
    cell_v_max_mv: Optional[float] = None
    cell_t_min_c: Optional[float] = None
    cell_t_max_c: Optional[float] = None
    soh_pct: float = 100.0
    rack_fault_bitmap: int = 0
    grid_connected: bool = True


@dataclass(frozen=True)
class InterlockConfig:
    watchdog_timeout_s: float = 60.0
    max_backfeed_kw: float = 0.0
    dt_hours: float = 0.25
    cell_v_diff_derate_mv: float = 150.0
    cell_t_diff_derate_c: float = 8.0
    health_derate_ratio: float = 0.50


@dataclass(frozen=True)
class EMSCommandResult:
    cmd_id: str
    site_id: str
    requested_kw: float
    applied_kw: float
    written: bool
    interlock_reasons: List[str]
    dry_run: bool


def apply_safety_interlocks(
    requested_kw: float,
    telemetry: EMSTelemetry,
    *,
    battery_cfg: BatteryConfig,
    interlock_cfg: Optional[InterlockConfig] = None,
    last_heartbeat_age_s: float = 0.0,
) -> tuple[float, List[str]]:
    """按不可逆优先级执行 BMS/电网/热/SOC 安全硬联锁。"""
    icfg = interlock_cfg or InterlockConfig(dt_hours=battery_cfg.time_step_hours)
    reasons: List[str] = []
    p = float(requested_kw)

    # 1. BMS 急停 / 故障 / 簇故障位图
    if (
        telemetry.bms_fault
        or telemetry.rack_fault_bitmap != 0
        or telemetry.battery_temp_c >= battery_cfg.temp_safe_max
    ):
        reasons.append(
            f"BMS/簇故障或达到安全停机温度（fault_bitmap={telemetry.rack_fault_bitmap}），强制 0 kW"
        )
        return 0.0, reasons

    # 2. 通信看门狗超时
    if last_heartbeat_age_s > icfg.watchdog_timeout_s:
        reasons.append(f"通信看门狗超时（{last_heartbeat_age_s:.1f}s > {icfg.watchdog_timeout_s:.1f}s），强制 0 kW")
        return 0.0, reasons

    # 3. 额定功率 + 热线性降额 + 簇级压差/温差健康降额
    ratio = BatteryThermalModel(battery_cfg).get_power_limit(telemetry.battery_temp_c)
    p_lim = battery_cfg.rated_power_kw * ratio
    if abs(p) > p_lim + 1e-6:
        p = max(-p_lim, min(p_lim, p))
        reasons.append(f"热线性降额限幅至 ±{p_lim:.1f} kW（当前 {telemetry.battery_temp_c:.1f}℃）")

    v_diff = (
        float(telemetry.cell_v_max_mv - telemetry.cell_v_min_mv)
        if telemetry.cell_v_max_mv is not None and telemetry.cell_v_min_mv is not None
        else 0.0
    )
    t_diff = (
        float(telemetry.cell_t_max_c - telemetry.cell_t_min_c)
        if telemetry.cell_t_max_c is not None and telemetry.cell_t_min_c is not None
        else 0.0
    )
    if v_diff > icfg.cell_v_diff_derate_mv or t_diff > icfg.cell_t_diff_derate_c:
        h_lim = battery_cfg.rated_power_kw * icfg.health_derate_ratio
        if abs(p) > h_lim + 1e-6:
            p = max(-h_lim, min(h_lim, p))
            reasons.append(
                f"簇级健康降额限幅至 ±{h_lim:.1f} kW（压差 {v_diff:.0f}mV / 温差 {t_diff:.1f}℃）"
            )

    # 4. 变压器防过载（充电增加取电）与防逆流 / 孤岛保护
    # grid_kw = load_kw - p (p > 0 放电，p < 0 充电)
    if not telemetry.grid_connected:
        if p > telemetry.load_kw + 1e-6:
            p = max(0.0, telemetry.load_kw)
            reasons.append(f"离网/孤岛保护：禁止外送，放电钳制至本地负荷 {p:.1f} kW")
    min_p_for_xfmr = telemetry.load_kw - telemetry.transformer_limit_kw
    if p < min_p_for_xfmr - 1e-6:
        p = min(0.0, max(p, min_p_for_xfmr)) if min_p_for_xfmr <= 0 else min_p_for_xfmr
        reasons.append(f"变压器防过载钳制至 {p:.1f} kW")
    if telemetry.grid_connected and not telemetry.allow_backfeed:
        max_p_no_backfeed = telemetry.load_kw + icfg.max_backfeed_kw
        if p > max_p_no_backfeed + 1e-6:
            p = max(0.0, max_p_no_backfeed)
            reasons.append(f"防逆流钳制至 {p:.1f} kW")

    # 5. SOC 上下限保护
    cap = battery_cfg.rated_capacity_kwh
    dt = icfg.dt_hours
    if p > 0.0:
        max_dis = max(0.0, (telemetry.soc - battery_cfg.soc_min) * cap * battery_cfg.discharge_efficiency / dt)
        if p > max_dis + 1e-6:
            p = max_dis
            reasons.append(f"SOC下限保护钳制至 {p:.1f} kW")
    elif p < 0.0:
        max_chg = max(0.0, (battery_cfg.soc_max - telemetry.soc) * cap / (dt * battery_cfg.charge_efficiency))
        if p < -max_chg - 1e-6:
            p = -max_chg
            reasons.append(f"SOC上限保护钳制至 {p:.1f} kW")

    return p, reasons


class EMSAdapter(ABC):
    """现场 EMS 统一适配器接口（Modbus TCP / MQTT / IEC 104 可按此实现）。"""

    @abstractmethod
    def read_telemetry(self, site_id: str) -> EMSTelemetry: ...

    @abstractmethod
    def write_power_setpoint(
        self,
        site_id: str,
        requested_kw: float,
        *,
        ttl_s: int = 900,
        actor: str = "system",
        dry_run: Optional[bool] = None,
    ) -> EMSCommandResult: ...

    @abstractmethod
    def heartbeat(self) -> float: ...


class SimulatedEMSAdapter(EMSAdapter):
    """内置仿真 EMS 适配器（CI 测试与影子模式演练用，零外部设备依赖）。"""

    def __init__(
        self,
        battery_cfg: BatteryConfig,
        *,
        audit_store: Optional[TSStore] = None,
        write_enabled: Optional[bool] = None,
        interlock_cfg: Optional[InterlockConfig] = None,
    ) -> None:
        self.battery_cfg = battery_cfg
        self.audit_store = audit_store
        self.write_enabled = write_enabled_from_env() if write_enabled is None else bool(write_enabled)
        self.interlock_cfg = interlock_cfg or InterlockConfig(dt_hours=battery_cfg.time_step_hours)
        self._state: Dict[str, EMSTelemetry] = {}
        self._last_hb: float = time.monotonic()
        self.history: List[EMSCommandResult] = []

    def seed_telemetry(self, telemetry: EMSTelemetry) -> None:
        self._state[telemetry.site_id] = telemetry

    def set_heartbeat_age(self, age_s: float) -> None:
        self._last_hb = time.monotonic() - float(age_s)

    def heartbeat(self) -> float:
        self._last_hb = time.monotonic()
        return self._last_hb

    def read_telemetry(self, site_id: str) -> EMSTelemetry:
        if site_id not in self._state:
            raise KeyError(f"未找到站点 {site_id} 遥测快照")
        return self._state[site_id]

    def write_power_setpoint(
        self,
        site_id: str,
        requested_kw: float,
        *,
        ttl_s: int = 900,
        actor: str = "system",
        dry_run: Optional[bool] = None,
    ) -> EMSCommandResult:
        cmd_id = uuid.uuid4().hex[:12]
        tel = self.read_telemetry(site_id)
        hb_age = max(0.0, time.monotonic() - self._last_hb)
        safe_kw, reasons = apply_safety_interlocks(
            requested_kw, tel, battery_cfg=self.battery_cfg,
            interlock_cfg=self.interlock_cfg, last_heartbeat_age_s=hb_age,
        )
        effective_dry_run = (not self.write_enabled) if dry_run is None else bool(dry_run or not self.write_enabled)
        if effective_dry_run:
            reasons.append("EMS_WRITE_ENABLED=false 或 dry_run=True，未实际下发")
        res = EMSCommandResult(
            cmd_id=cmd_id,
            site_id=site_id,
            requested_kw=round(float(requested_kw), 2),
            applied_kw=round(0.0 if effective_dry_run else safe_kw, 2),
            written=not effective_dry_run,
            interlock_reasons=reasons,
            dry_run=effective_dry_run,
        )
        self.history.append(res)
        if self.audit_store is not None:
            self.audit_store.append_audit(
                actor,
                "ems_setpoint",
                {
                    "cmd_id": cmd_id,
                    "site_id": site_id,
                    "requested_kw": res.requested_kw,
                    "applied_kw": res.applied_kw,
                    "written": res.written,
                    "ttl_s": int(ttl_s),
                    "reasons": reasons,
                },
            )
        return res
