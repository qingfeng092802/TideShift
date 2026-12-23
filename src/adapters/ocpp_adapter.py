# -*- coding: utf-8 -*-
"""OCPP 1.6J/2.0.1 EV 充电桩限功率协议构建器（Phase 3.4，零强依赖）。"""
from __future__ import annotations

from typing import Dict


def build_charging_profile(
    connector_id: int,
    limit_kw: float,
    *,
    duration_s: int = 900,
    profile_id: int = 1,
) -> Dict[str, object]:
    """生成 OCPP SetChargingProfile 载荷（对接 Phase 3.1 EV 动态扩容指令）。"""
    if connector_id < 0:
        raise ValueError(f"connector_id 须非负，收到 {connector_id!r}")
    if limit_kw < 0.0:
        raise ValueError(f"limit_kw 须非负，收到 {limit_kw!r}")
    return {
        "action": "SetChargingProfile",
        "connectorId": int(connector_id),
        "csChargingProfiles": {
            "chargingProfileId": int(profile_id),
            "stackLevel": 1,
            "chargingProfilePurpose": "TxDefaultProfile",
            "chargingProfileKind": "Relative",
            "chargingSchedule": {
                "duration": int(max(60, duration_s)),
                "chargingRateUnit": "W",
                "chargingSchedulePeriod": [
                    {"startPeriod": 0, "limit": round(float(limit_kw) * 1000.0, 1)},
                ],
            },
        },
    }
