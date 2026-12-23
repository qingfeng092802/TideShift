# -*- coding: utf-8 -*-
"""现货市场辅助服务价格与分时边际碳排放因子模型（Phase 3.3，零外部依赖）。"""
from __future__ import annotations

import math
from typing import Dict

import numpy as np
import pandas as pd


def has_negative_prices(prices: np.ndarray) -> bool:
    """检测电价序列是否包含负电价时段。"""
    arr = np.asarray(prices, dtype=float)
    return bool(np.any(arr < -1e-9))


def generate_carbon_intensity_profile(
    timestamps: pd.Series | pd.DatetimeIndex,
    *,
    base_kg_per_kwh: float = 0.53,
) -> np.ndarray:
    """生成典型分时电网边际碳排放因子曲线（kgCO2/kWh）。

    午间光伏大发期碳强度显著下降（约 ×0.58），早晚煤电/气电顶峰期上升（约 ×1.28），
    供成本-碳排双目标 Pareto 分析与演示使用；真实业务应替换为省级交易中心/电网披露值。
    """
    if not math.isfinite(base_kg_per_kwh) or base_kg_per_kwh < 0.0:
        raise ValueError(f"base_kg_per_kwh 须为非负有限数，收到 {base_kg_per_kwh!r}")
    ts = pd.to_datetime(timestamps)
    if isinstance(ts, pd.DatetimeIndex):
        ts = pd.Series(ts)
    if len(ts) == 0:
        return np.empty(0, dtype=float)
    hours = ts.dt.hour.to_numpy(dtype=float) + ts.dt.minute.to_numpy(dtype=float) / 60.0
    # 午间光伏槽最低，晚间 19:00-21:00 最高
    solar_dip = np.maximum(0.0, np.cos(0.5 * math.pi * (hours - 12.5) / 5.5)) ** 1.4
    evening_peak = np.exp(-0.5 * ((hours - 19.5) / 2.2) ** 2)
    factor = 1.0 - 0.42 * solar_dip + 0.28 * evening_peak
    return np.round(np.maximum(0.05, base_kg_per_kwh * factor), 4)


def generate_ancillary_prices(
    timestamps: pd.Series | pd.DatetimeIndex,
    *,
    reg_base: float = 0.12,
    up_base: float = 0.06,
    down_base: float = 0.04,
) -> Dict[str, np.ndarray]:
    """生成典型分时二次调频/上调备用/下调备用容量报价曲线（元/(kW·h)）。"""
    ts = pd.to_datetime(timestamps)
    if isinstance(ts, pd.DatetimeIndex):
        ts = pd.Series(ts)
    n = len(ts)
    if n == 0:
        return {"reg": np.empty(0), "up": np.empty(0), "down": np.empty(0)}
    hours = ts.dt.hour.to_numpy(dtype=float) + ts.dt.minute.to_numpy(dtype=float) / 60.0
    peak_boost = 1.0 + 0.55 * ((hours >= 9.0) & (hours < 12.0) | (hours >= 17.0) & (hours < 21.0))
    noon_dip = 1.0 + 0.70 * ((hours >= 11.0) & (hours < 15.0))
    return {
        "reg": np.round(reg_base * peak_boost, 4),
        "up": np.round(up_base * peak_boost, 4),
        "down": np.round(down_base * noon_dip, 4),
    }
