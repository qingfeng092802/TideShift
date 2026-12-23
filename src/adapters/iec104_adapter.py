# -*- coding: utf-8 -*-
"""IEC 60870-5-104 遥测/遥调协议契约骨架（Phase 3.4，零外部依赖）。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict


@dataclass(frozen=True)
class IEC104Point:
    ioa: int
    name: str
    scale: float = 1.0
    asdu_type: str = "M_ME_NC_1"


def encode_setpoint_frame(ioa: int, power_kw: float, *, scale: float = 1.0) -> Dict[str, object]:
    """构造 IEC 104 浮点遥调命令 C_SE_NC_1 标准化载荷字典。"""
    if ioa <= 0:
        raise ValueError(f"IEC 104 IOA 须为正整数，收到 {ioa!r}")
    return {
        "asdu_type": "C_SE_NC_1",
        "ioa": int(ioa),
        "value": round(float(power_kw) * float(scale), 4),
    }
