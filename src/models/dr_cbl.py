# -*- coding: utf-8 -*-
"""需求响应客户基线负荷（CBL, Customer Baseline Load）结算与考核模块。

遵循工业界常见的 High 5 of 10（最近 10 个同类型日里取目标窗口平均负荷最高的 5 天）规则，
可选当日调整窗口（默认响应前 2~4 小时）比例校准并钳制于 [1 - clip, 1 + clip]，
同时支持最低履约达标率门槛（默认 80%）与欠发考核罚金计算。

时间因果铁律：仅读取 timestamp < dr_date 00:00 的历史数据，绝不泄漏当日或未来负荷。
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from typing import Optional

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class CBLResult:
    """CBL 基线计算结果。"""
    cbl_kw: np.ndarray           # 长度与目标日相同的基线负荷曲线（kW）
    raw_cbl_kw: np.ndarray       # 当日调整前基线曲线（kW）
    adj_factor: float            # 当日校准系数（已钳制）
    selected_days: int           # 实际入选相似日天数
    method: str                  # "high_k_of_n" / "all_available_same_type" / "fallback_flat"


@dataclass(frozen=True)
class CBLSettlement:
    """按 CBL 口径核算后的 DR 结算结果。"""
    response_power_kw: float     # 窗口平均有效响应功率（kW，非负幅度）
    response_energy_kwh: float   # 窗口有效响应电量（kWh，非负幅度）
    target_energy_kwh: float     # 窗口目标响应电量（kWh）
    delivery_ratio: float        # 履约达标率（response_energy / target_energy）
    subsidy_yuan: float          # 实得补贴（元）
    penalty_yuan: float          # 欠发考核罚金（元）
    net_dr_settlement_yuan: float  # 补贴 - 罚金（未扣电池衰减）
    passed_delivery_floor: bool  # 是否达到最低达标率门槛


_log = logging.getLogger(__name__)


def _is_weekend_series(ts: pd.Series) -> pd.Series:
    return ts.dt.dayofweek >= 5


def compute_cbl(
    historical_data: pd.DataFrame,
    dr_indices: np.ndarray,
    time_index: pd.DatetimeIndex,
    *,
    day_load_kw: Optional[np.ndarray] = None,
    top_k: int = 5,
    window_days: int = 10,
    adj_clip: float = 0.20,
    adj_hours: float = 2.0,
    adj_buffer_hours: float = 2.0,
) -> CBLResult:
    """按 High K of N 规则计算严格因果的当日 CBL 基线曲线。"""
    if top_k <= 0 or window_days <= 0:
        raise ValueError("top_k 与 window_days 必须为正整数")
    if not (0.0 <= adj_clip <= 1.0):
        raise ValueError(f"adj_clip 须位于 [0, 1]，收到 {adj_clip!r}")

    tidx = pd.DatetimeIndex(pd.to_datetime(time_index))
    n = len(tidx)
    if n == 0:
        raise ValueError("time_index 不能为空")
    idx_arr = np.asarray(dr_indices, dtype=int)
    if len(idx_arr) == 0:
        raise ValueError("dr_indices 不能为空")

    target_day = tidx[0].normalize()
    is_weekend = target_day.dayofweek >= 5

    # 严格排除当日及未来日期，确保零泄漏
    ts_col = pd.to_datetime(historical_data["timestamp"])
    if (tidx.tz is not None) != (ts_col.dt.tz is not None):
        raise ValueError("historical_data.timestamp 与 time_index 时区属性不一致")

    hist = historical_data.loc[ts_col < target_day].copy()
    if hist.empty:
        # 严格因果隔离：无历史数据时禁止回显当日实测负荷充当基线
        _log.warning("compute_cbl: %s 之前无历史数据，返回全 0.0 基线（no_history）", target_day.date())
        fallback = np.zeros(n, dtype=float)
        return CBLResult(fallback, fallback.copy(), 1.0, 0, "no_history")

    hist["_ts"] = pd.to_datetime(hist["timestamp"])
    hist["_date"] = hist["_ts"].dt.normalize()
    hist["_slot"] = hist["_ts"].dt.hour * 4 + hist["_ts"].dt.minute // 15
    hist["_load"] = pd.to_numeric(hist["load_kw"], errors="coerce")
    hist = hist.dropna(subset=["_load"])

    # 优先选同工作日/周末类型；不足时退回全部历史日
    same_type = hist.loc[_is_weekend_series(hist["_ts"]) == is_weekend]
    pool = same_type if not same_type.empty else hist

    # 构造 (date, slot) 矩阵并取最近 window_days 个完整度足够的日期
    target_slots = (tidx.hour * 4 + tidx.minute // 15).to_numpy(dtype=int)
    dr_slots = target_slots[idx_arr]
    pivot = pool.pivot_table(index="_date", columns="_slot", values="_load", aggfunc="mean")
    pivot = pivot.sort_index()
    # 只保留至少覆盖目标 DR 窗口全部时槽的历史日
    valid_dates = [d for d in pivot.index if np.isfinite(pivot.loc[d].reindex(dr_slots).to_numpy(dtype=float)).all()]
    if not valid_dates:
        mean_val = float(hist["_load"].mean()) if len(hist) else 0.0
        fallback = np.full(n, mean_val, dtype=float)
        return CBLResult(fallback, fallback.copy(), 1.0, 0, "fallback_flat")

    recent = valid_dates[-window_days:]
    if len(recent) >= top_k:
        scores = [
            (float(pivot.loc[d].reindex(dr_slots).mean()), d)
            for d in recent
        ]
        scores.sort(key=lambda x: x[0], reverse=True)
        chosen = [d for _, d in scores[:top_k]]
        method = "high_k_of_n"
    else:
        chosen = recent
        method = "all_available_same_type"

    sub = pivot.loc[chosen].reindex(columns=target_slots)
    raw_cbl = sub.mean(axis=0, skipna=True).to_numpy(dtype=float)
    if not np.isfinite(raw_cbl).all():
        fill = float(np.nanmean(raw_cbl)) if np.isfinite(raw_cbl).any() else 0.0
        raw_cbl = np.where(np.isfinite(raw_cbl), raw_cbl, fill)

    # 当日校准系数：响应开始前 [start - adj_buffer - adj_hours, start - adj_buffer)
    adj_factor = 1.0
    if day_load_kw is not None and len(day_load_kw) == n:
        day_arr = np.asarray(day_load_kw, dtype=float)
        dr_start_ts = tidx[int(idx_arr[0])]
        adj_end = dr_start_ts - pd.Timedelta(hours=adj_buffer_hours)
        adj_start = adj_end - pd.Timedelta(hours=adj_hours)
        adj_mask = (tidx >= adj_start) & (tidx < adj_end)
        if adj_mask.any():
            denom = float(np.mean(raw_cbl[adj_mask]))
            numer = float(np.mean(day_arr[adj_mask]))
            if math.isfinite(denom) and denom > 1e-6 and math.isfinite(numer) and numer >= 0.0:
                ratio = numer / denom
                adj_factor = float(np.clip(ratio, 1.0 - adj_clip, 1.0 + adj_clip))

    cbl_kw = raw_cbl * adj_factor
    return CBLResult(
        cbl_kw=cbl_kw,
        raw_cbl_kw=raw_cbl,
        adj_factor=round(adj_factor, 4),
        selected_days=len(chosen),
        method=method,
    )


def settle_dr_cbl(
    *,
    cbl_kw: np.ndarray,
    load_kw: np.ndarray,
    adjusted_power_kw: np.ndarray,
    dr_indices: np.ndarray,
    target_reduction_kw: float,
    subsidy_per_kwh: float,
    dt_hours: float,
    dr_type: str = "peak_shaving",
    min_delivery_ratio: float = 0.80,
    max_settlement_ratio: float = 1.20,
    penalty_per_kwh: float = 0.0,
) -> CBLSettlement:
    """按 CBL 净负荷差核算响应量、补贴、履约达标率与欠发罚金。

    说明：
    - 响应窗口内允许各时段正负响应互相抵消后再汇总，避免逐槽 `max(0, ...)` 截断高估有效响应量；
    - 实得补贴电量按 `max_settlement_ratio`（默认 120%）封顶，超额部分不额外计发补贴。
    """
    idx = np.asarray(dr_indices, dtype=int)
    cbl_w = np.asarray(cbl_kw, dtype=float)[idx]
    load_w = np.asarray(load_kw, dtype=float)[idx]
    pwr_w = np.asarray(adjusted_power_kw, dtype=float)[idx]
    if not (np.isfinite(cbl_w).all() and np.isfinite(load_w).all() and np.isfinite(pwr_w).all()):
        raise ValueError("DR CBL 结算窗口含 NaN/Inf（电表缺测或基线无效），拒绝静默归零计罚")
    for name, scalar in (
        ("target_reduction_kw", target_reduction_kw),
        ("subsidy_per_kwh", subsidy_per_kwh),
        ("dt_hours", dt_hours),
        ("penalty_per_kwh", penalty_per_kwh),
    ):
        if not math.isfinite(float(scalar)):
            raise ValueError(f"DR CBL 结算参数 {name} 须为有限数值")

    # 电网侧净负荷 = 实际用户负荷 - 储能放电（充电为负，自动增加净负荷）
    net_load_w = load_w - pwr_w
    if dr_type == "valley_filling":
        raw_resp_kw = net_load_w - cbl_w
    else:
        raw_resp_kw = cbl_w - net_load_w

    resp_p_avg = max(0.0, float(np.mean(raw_resp_kw))) if len(raw_resp_kw) else 0.0
    resp_e = max(0.0, float(np.sum(raw_resp_kw) * dt_hours))
    target_e = max(0.0, float(target_reduction_kw) * len(idx) * dt_hours)
    ratio = (resp_e / target_e) if target_e > 1e-9 else 0.0
    passed = bool(ratio >= min_delivery_ratio - 1e-9)

    billable_e = (
        min(resp_e, float(max_settlement_ratio) * target_e)
        if max_settlement_ratio > 0.0 and target_e > 1e-9
        else resp_e
    )
    subsidy = (billable_e * float(subsidy_per_kwh)) if passed else 0.0
    shortfall = max(0.0, min_delivery_ratio * target_e - resp_e)
    penalty = shortfall * max(0.0, float(penalty_per_kwh))

    return CBLSettlement(
        response_power_kw=resp_p_avg,
        response_energy_kwh=resp_e,
        target_energy_kwh=target_e,
        delivery_ratio=ratio,
        subsidy_yuan=subsidy,
        penalty_yuan=penalty,
        net_dr_settlement_yuan=subsidy - penalty,
        passed_delivery_floor=passed,
    )
