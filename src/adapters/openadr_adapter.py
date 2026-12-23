# -*- coding: utf-8 -*-
"""OpenADR 2.0b 需求响应事件解析器（Phase 3.4，安全标准库实现）。

将 `oadrDistributeEvent` XML 或等价 JSON 事件转换为 TideShift `DRSignal`，
直接接入既有 CBL 基线评估与调度链路；严格拒绝含 DOCTYPE / ENTITY 的 XML（防 XXE）。
"""
from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from typing import Any, Dict

from src.agents.demand_response_agent import DRSignal


def _strip_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def parse_openadr_event(
    payload: str,
    *,
    event_date: str = "2024-07-15",
    subsidy_per_kwh: float = 0.8,
    settlement_mode: str = "cbl",
) -> DRSignal:
    """解析 OpenADR 2.0b XML 或 JSON 事件文本并生成 DRSignal。"""
    text = (payload or "").strip()
    if not text:
        raise ValueError("OpenADR 事件载荷为空")
    date_str = event_date
    if text.startswith("{"):
        data: Dict[str, Any] = json.loads(text)
        date_str = str(data.get("date") or event_date)
        start_h = float(data["start_hour"])
        dur_h = float(data["duration_hours"])
        target_kw = float(data["target_kw"])
        dr_type = str(data.get("dr_type") or "peak_shaving")
        sub = float(data.get("subsidy_per_kwh", subsidy_per_kwh))
    else:
        upper = text.upper()
        if "<!DOCTYPE" in upper or "<!ENTITY" in upper:
            raise ValueError("检测到不安全 XML DTD/ENTITY 声明，已拒绝解析（XXE 防护）")
        root = ET.fromstring(text)
        vals: Dict[str, str] = {}
        for elem in root.iter():
            name = _strip_ns(elem.tag)
            if elem.text and elem.text.strip():
                vals.setdefault(name, elem.text.strip())
        date_str = vals.get("eventDate", event_date)
        start_h = float(vals.get("startHour", vals.get("dtstartHour", "14")))
        dur_h = float(vals.get("durationHours", vals.get("duration", "2")))
        target_kw = float(vals.get("signalValue", vals.get("value", "0")))
        raw_t = vals.get("signalType", "peak_shaving").lower()
        dr_type = "valley_filling" if "valley" in raw_t or "charge" in raw_t else "peak_shaving"
        sub = float(vals.get("subsidy", subsidy_per_kwh))

    if dur_h <= 0 or target_kw < 0:
        raise ValueError(f"OpenADR 事件参数非法：duration={dur_h}, target_kw={target_kw}")
    base_dt = datetime.strptime(date_str, "%Y-%m-%d") + timedelta(hours=start_h)
    end_dt = base_dt + timedelta(hours=dur_h)
    return DRSignal(
        start_time=base_dt.strftime("%Y-%m-%d %H:%M"),
        end_time=end_dt.strftime("%Y-%m-%d %H:%M"),
        target_reduction_kw=target_kw,
        subsidy_per_kwh=sub,
        dr_type=dr_type,
        settlement_mode=settlement_mode,
    )
