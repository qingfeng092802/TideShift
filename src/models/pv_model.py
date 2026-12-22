# -*- coding: utf-8 -*-
"""轻量光伏出力估算模型（Phase 3.1，零外部依赖）。

用于无实测光伏曲线时的屋顶光伏 15 分钟出力生成与输入校验；
若用户 CSV 已带 pv_kw 列，优先直接使用实测值。
"""
from __future__ import annotations

import math
from typing import Optional

import numpy as np
import pandas as pd

from src.utils.config import CONFIG, PVConfig

# 各月相对晴空日照系数（华南典型经验值，供演示/预估，非气象站实测）
_MONTH_CLEAR_SCALE = {
    1: 0.68, 2: 0.66, 3: 0.72, 4: 0.78, 5: 0.86, 6: 0.92,
    7: 1.00, 8: 0.96, 9: 0.90, 10: 0.84, 11: 0.76, 12: 0.70,
}


def generate_pv_profile(
    timestamps: pd.Series | pd.DatetimeIndex,
    *,
    capacity_kwp: Optional[float] = None,
    cfg: Optional[PVConfig] = None,
    cloud_factor: float = 1.0,
) -> np.ndarray:
    """按时间戳与装机容量估算光伏交流出力曲线（kW）。"""
    pv_cfg = cfg or CONFIG.pv
    cap = float(pv_cfg.capacity_kwp if capacity_kwp is None else capacity_kwp)
    if not math.isfinite(cap) or cap < 0.0:
        raise ValueError(f"capacity_kwp 须为非负有限数，收到 {cap!r}")
    if not math.isfinite(cloud_factor) or cloud_factor < 0.0:
        raise ValueError(f"cloud_factor 须为非负有限数，收到 {cloud_factor!r}")

    ts = pd.to_datetime(timestamps)
    if isinstance(ts, pd.DatetimeIndex):
        ts = pd.Series(ts)
    n = len(ts)
    if n == 0 or cap == 0.0:
        return np.zeros(n, dtype=float)

    hours = ts.dt.hour.to_numpy(dtype=float) + ts.dt.minute.to_numpy(dtype=float) / 60.0
    months = ts.dt.month.to_numpy(dtype=int)
    month_scale = np.array([_MONTH_CLEAR_SCALE.get(int(m), 0.85) for m in months], dtype=float)

    half_w = max(0.5, float(pv_cfg.daylight_half_width_h))
    rel = (hours - float(pv_cfg.peak_sun_hour)) / half_w
    shape = np.where(np.abs(rel) < 1.0, np.maximum(0.0, np.cos(0.5 * math.pi * rel)) ** 1.35, 0.0)
    eff = min(max(float(pv_cfg.system_efficiency), 0.0), 1.0)
    out = cap * eff * month_scale * shape * min(float(cloud_factor), 1.2)
    return np.maximum(np.round(out, 2), 0.0)


def normalize_pv_profile(pv_kw: np.ndarray, expected_len: int) -> np.ndarray:
    """校验并归一化外部光伏功率曲线（长度一致、有限且非负）。"""
    arr = np.asarray(pv_kw, dtype=float)
    if arr.ndim != 1 or arr.size != expected_len:
        raise ValueError(f"pv_profile_kw 长度须为 {expected_len}，收到 {arr.size}")
    if not np.isfinite(arr).all():
        raise ValueError("pv_profile_kw 含 NaN/Inf")
    if np.any(arr < -1e-9):
        raise ValueError("pv_profile_kw 含负值")
    return np.maximum(arr, 0.0)
