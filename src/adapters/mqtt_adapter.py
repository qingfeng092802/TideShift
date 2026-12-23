# -*- coding: utf-8 -*-
"""MQTT 边缘消息适配器（Phase 3.4，JSON 遥测 + LWT 心跳超时降级）。"""
from __future__ import annotations

import json
import time
import uuid
from typing import Any, Optional

import pandas as pd

from src.adapters.ems_protocol import (
    EMSAdapter,
    EMSCommandResult,
    EMSTelemetry,
    InterlockConfig,
    apply_safety_interlocks,
    write_enabled_from_env,
)
from src.utils.config import BatteryConfig


class MQTTAdapter(EMSAdapter):
    """MQTT 适配器（支持注入 mock client 做无 Broker 单测）。"""

    def __init__(
        self,
        battery_cfg: BatteryConfig,
        *,
        topic_prefix: str = "tideshift/ems",
        client: Optional[Any] = None,
        write_enabled: Optional[bool] = None,
        interlock_cfg: Optional[InterlockConfig] = None,
    ) -> None:
        self.battery_cfg = battery_cfg
        self.topic_prefix = topic_prefix.rstrip("/")
        self._client = client
        self.write_enabled = write_enabled_from_env() if write_enabled is None else bool(write_enabled)
        self.interlock_cfg = interlock_cfg or InterlockConfig(dt_hours=battery_cfg.time_step_hours)
        self._telemetry: dict[str, EMSTelemetry] = {}
        self._last_hb = time.monotonic()

    def on_telemetry_json(self, payload: str) -> EMSTelemetry:
        """处理订阅收到的标准 JSON 遥测帧并刷新心跳。"""
        data = json.loads(payload)
        tel = EMSTelemetry(
            site_id=str(data["site_id"]),
            timestamp=pd.Timestamp(data.get("timestamp", pd.Timestamp.now(tz="UTC").isoformat())),
            soc=float(data["soc"]),
            battery_temp_c=float(data["battery_temp_c"]),
            ambient_temp_c=float(data.get("ambient_temp_c", 25.0)),
            load_kw=float(data["load_kw"]),
            bms_fault=bool(data.get("bms_fault", False)),
            cell_v_min_mv=float(data["cell_v_min_mv"]) if data.get("cell_v_min_mv") is not None else None,
            cell_v_max_mv=float(data["cell_v_max_mv"]) if data.get("cell_v_max_mv") is not None else None,
            rack_fault_bitmap=int(data.get("rack_fault_bitmap", 0)),
            grid_connected=bool(data.get("grid_connected", True)),
        )
        self._telemetry[tel.site_id] = tel
        self._last_hb = time.monotonic()
        return tel

    def set_heartbeat_age(self, age_s: float) -> None:
        self._last_hb = time.monotonic() - max(0.0, float(age_s))

    def heartbeat(self) -> float:
        return max(0.0, time.monotonic() - self._last_hb)

    def read_telemetry(self, site_id: str) -> EMSTelemetry:
        if site_id not in self._telemetry:
            raise KeyError(f"尚未收到站点 {site_id!r} 的 MQTT 遥测")
        return self._telemetry[site_id]

    def write_power_setpoint(
        self,
        site_id: str,
        requested_kw: float,
        *,
        ttl_s: int = 900,
        actor: str = "system",
        dry_run: Optional[bool] = None,
    ) -> EMSCommandResult:
        tel = self.read_telemetry(site_id)
        applied, reasons = apply_safety_interlocks(
            requested_kw,
            tel,
            battery_cfg=self.battery_cfg,
            interlock_cfg=self.interlock_cfg,
            last_heartbeat_age_s=self.heartbeat(),
        )
        is_dry = (not self.write_enabled) if dry_run is None else bool(dry_run or not self.write_enabled)
        written = False
        if is_dry:
            reasons.append("EMS_WRITE_ENABLED=false 或 dry_run=true，拒绝发布 MQTT 控制帧")
        else:
            if self._client is None:
                raise RuntimeError("MQTT client 未配置，无法发布控制帧")
            topic = f"{self.topic_prefix}/{site_id}/setpoint"
            body = json.dumps({"applied_kw": applied, "ttl_s": int(ttl_s), "actor": actor}, ensure_ascii=False)
            self._client.publish(topic, body, qos=1)
            written = True
        return EMSCommandResult(
            cmd_id=uuid.uuid4().hex[:12],
            site_id=site_id,
            requested_kw=float(requested_kw),
            applied_kw=float(applied),
            written=written,
            interlock_reasons=reasons,
            dry_run=is_dry,
        )
