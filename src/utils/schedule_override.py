# -*- coding: utf-8 -*-
"""运维自然语言排班/检修语义转结构化草案解析器（规则优先，绝不直控 PCS）。"""
from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from typing import Dict, Optional

_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
_TIME_RANGE_RE = re.compile(r"(\d{1,2})(?::(\d{2}))?\s*[-~至到]\s*(\d{1,2})(?::(\d{2}))?")
_PCT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")
_WEEKDAY_MAP = {
    "周一": 0, "星期一": 0,
    "周二": 1, "星期二": 1,
    "周三": 2, "星期三": 2,
    "周四": 3, "星期四": 3,
    "周五": 4, "星期五": 4,
    "周六": 5, "星期六": 5,
    "周日": 6, "星期日": 6, "周天": 6,
}


@dataclass(frozen=True)
class ScheduleOverrideDraft:
    date: str
    start_hour: float
    end_hour: float
    load_scale: float
    reason: str
    raw_text: str
    confidence: float = 0.85
    requires_confirmation: bool = True

    def to_dict(self) -> Dict[str, object]:
        return asdict(self)


def _resolve_date(text: str, base_date: date) -> str:
    m_date = _DATE_RE.search(text)
    if m_date:
        return m_date.group(1)
    if "后天" in text:
        return (base_date + timedelta(days=2)).isoformat()
    if "明天" in text or "明日" in text:
        return (base_date + timedelta(days=1)).isoformat()
    if "今天" in text or "今日" in text:
        return base_date.isoformat()
    for kw, target_wd in _WEEKDAY_MAP.items():
        if kw in text:
            delta = (target_wd - base_date.weekday()) % 7
            if delta == 0 and "下" in text:
                delta = 7
            return (base_date + timedelta(days=delta)).isoformat()
    return base_date.isoformat()


def parse_operator_override(
    text: str,
    *,
    default_date: Optional[str] = None,
) -> ScheduleOverrideDraft:
    """将运维自然语言排班/检修说明解析为待确认的结构化负荷覆盖草案。"""
    raw = str(text or "").strip()
    if not raw:
        raise ValueError("排班/检修说明不能为空")
    base = date.fromisoformat(default_date) if default_date else date.today()
    target_date = _resolve_date(raw, base)

    start_h, end_h = 0.0, 24.0
    m_tr = _TIME_RANGE_RE.search(_DATE_RE.sub(" ", raw))
    if m_tr:
        sh = int(m_tr.group(1)) + int(m_tr.group(2) or 0) / 60.0
        eh = int(m_tr.group(3)) + int(m_tr.group(4) or 0) / 60.0
        if not (0.0 <= sh < eh <= 24.0):
            raise ValueError(f"非法时间窗：{m_tr.group(0)}")
        start_h, end_h = round(sh, 2), round(eh, 2)

    m_pct = _PCT_RE.search(raw)
    if m_pct:
        load_scale = float(m_pct.group(1)) / 100.0
        conf = 0.92
    elif any(k in raw for k in ("停产", "全停", "停机")):
        load_scale = 0.15
        conf = 0.72
    elif any(k in raw for k in ("检修", "限产", "限负荷")):
        load_scale = 0.30
        conf = 0.72
    elif any(k in raw for k in ("加班", "满产", "增产")):
        load_scale = 1.20
        conf = 0.72
    else:
        raise ValueError("未能识别目标负荷比例（请提供百分比，如 '20%' 或 '120%'，或明确关键字如停产/检修/加班）")

    if not (0.0 <= load_scale <= 3.0):
        raise ValueError(f"负荷比例超出允许范围 [0%, 300%]：{load_scale * 100:.1f}%")

    if any(k in raw for k in ("检修", "维护")):
        reason = "maintenance"
    elif any(k in raw for k in ("停产", "全停", "放假", "节假日")):
        reason = "shutdown"
    elif any(k in raw for k in ("加班", "增产", "满产")):
        reason = "overtime"
    else:
        reason = "operator_override"

    return ScheduleOverrideDraft(
        date=target_date,
        start_hour=start_h,
        end_hour=end_h,
        load_scale=round(load_scale, 4),
        reason=reason,
        raw_text=raw,
        confidence=conf,
        requires_confirmation=True,
    )


def persist_operator_override(
    store,
    draft: ScheduleOverrideDraft,
    *,
    site_id: str = "default",
    actor: str = "session",
) -> Dict[str, object]:
    """运维显式确认后将覆盖系数写入 TSStore.beliefs 与链式审计日志。"""
    import pandas as pd

    sensor_id = f"{site_id}:operator_override"
    store.register_site(site_id, "默认储能站点" if site_id == "default" else site_id)
    store.register_sensor(sensor_id, site_id, "operator_override", "ratio", resolution_min=15)

    day_start = pd.Timestamp(f"{draft.date} 00:00:00")
    belief_time = pd.Timestamp.now().isoformat()
    slots_written = 0
    for step in range(96):
        h = step * 0.25
        if float(draft.start_hour) <= h < float(draft.end_hour):
            et = (day_start + pd.Timedelta(minutes=step * 15)).isoformat()
            store.write_belief(
                sensor_id,
                et,
                belief_time,
                float(draft.load_scale),
                source="operator_override",
            )
            slots_written += 1

    store.append_audit(
        actor,
        "schedule_override_confirm",
        {
            "site_id": site_id,
            "actor": actor,
            "date": draft.date,
            "start_hour": draft.start_hour,
            "end_hour": draft.end_hour,
            "load_scale": draft.load_scale,
            "reason": draft.reason,
            "raw_text": draft.raw_text,
            "slots_written": slots_written,
        },
    )
    return {
        "ok": True,
        "persisted": True,
        "sensor_id": sensor_id,
        "slots_written": slots_written,
        "actor": actor,
        "reason": draft.reason,
        "raw_text": draft.raw_text,
        "belief_time": belief_time,
    }


def apply_operator_overrides(
    df,
    store,
    target_date: str,
    *,
    site_id: str = "default",
    as_of: Optional[str] = None,
):
    """查询 TSStore 中有效的 operator_override 信念并乘到目标日对应 15min 槽位负荷。"""
    import pandas as pd

    if store is None or df is None or df.empty:
        return df, []
    sensor_id = f"{site_id}:operator_override"
    cutoff = as_of or pd.Timestamp.now().isoformat()
    beliefs = store.query_beliefs_as_of(sensor_id, as_of=cutoff, source="operator_override")
    if not beliefs:
        return df, []

    day_prefix = str(target_date)
    by_ts = {}
    for b in beliefs:
        et = pd.Timestamp(b["event_time"]).isoformat()
        if et.startswith(day_prefix):
            by_ts[et] = b
    if not by_ts:
        return df, []

    out_df = df.copy()
    applied = []
    ts_iso_series = pd.to_datetime(out_df["timestamp"]).map(lambda t: t.isoformat())
    for idx, ts_iso in ts_iso_series.items():
        if ts_iso in by_ts:
            b = by_ts[ts_iso]
            scale = float(b["value"])
            out_df.at[idx, "load_kw"] = float(out_df.at[idx, "load_kw"]) * scale
            applied.append({
                "event_time": ts_iso,
                "load_scale": scale,
                "belief_time": b["belief_time"],
                "source": b["source"],
            })
    return out_df, applied


def operator_override_digest(
    store,
    target_date: str,
    *,
    site_id: str = "default",
    as_of: Optional[str] = None,
) -> str:
    """计算目标日当前有效 operator_override 信念的稳定 SHA-256 摘要前 16 位。"""
    import pandas as pd

    if store is None or not target_date:
        return "none"
    sensor_id = f"{site_id}:operator_override"
    cutoff = as_of or pd.Timestamp.now().isoformat()
    beliefs = store.query_beliefs_as_of(sensor_id, as_of=cutoff, source="operator_override")
    if not beliefs:
        return "none"
    prefix = str(target_date)
    items = [
        (pd.Timestamp(b["event_time"]).isoformat(), round(float(b["value"]), 6), str(b["belief_time"]))
        for b in beliefs
        if pd.Timestamp(b["event_time"]).isoformat().startswith(prefix)
    ]
    if not items:
        return "none"
    items.sort()
    raw = "|".join(f"{et}:{sc}:{bt}" for et, sc, bt in items)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def apply_operator_overrides_month(
    df_month,
    store,
    month: str,
    *,
    site_id: str = "default",
    as_of: Optional[str] = None,
):
    """将整月各日期有效的 operator_override 信念按槽位乘到负荷曲线，返回 (df, applied_list)。"""
    import pandas as pd

    if store is None or df_month is None or df_month.empty:
        return df_month, []
    sensor_id = f"{site_id}:operator_override"
    cutoff = as_of or pd.Timestamp.now().isoformat()
    beliefs = store.query_beliefs_as_of(sensor_id, as_of=cutoff, source="operator_override")
    if not beliefs:
        return df_month, []
    prefix = str(month)
    by_ts = {}
    for b in beliefs:
        et = pd.Timestamp(b["event_time"]).isoformat()
        if et.startswith(prefix):
            by_ts[et] = b
    if not by_ts:
        return df_month, []
    out_df = df_month.copy()
    applied = []
    ts_iso_series = pd.to_datetime(out_df["timestamp"]).map(lambda t: t.isoformat())
    for idx, ts_iso in ts_iso_series.items():
        if ts_iso in by_ts:
            b = by_ts[ts_iso]
            scale = float(b["value"])
            out_df.at[idx, "load_kw"] = float(out_df.at[idx, "load_kw"]) * scale
            applied.append({
                "event_time": ts_iso,
                "load_scale": scale,
                "belief_time": b["belief_time"],
                "source": b["source"],
            })
    return out_df, applied
