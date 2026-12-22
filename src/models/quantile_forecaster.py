# -*- coding: utf-8 -*-
"""直接多步分位数负荷预测器（Direct Multi-step + Purged Walk-Forward CV + 自动门禁路由）。

相比单步递归预测：
- 消除 96 步递归误差累积；
- 原生输出 P10 / P50 / P90 区间（非交叉排序保证单调性），供需量鲁棒缓冲使用；
- 在严格因果的扩展窗口验证集上自动对比朴素基线，未跑赢时自动回退并披露原因。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Literal, Optional, Tuple

import numpy as np
import pandas as pd

from src.agents.load_forecast_agent import (
    POINTS_PER_DAY,
    NaiveBaselineForecaster,
    _safe_mape_rmse,
)
from src.utils.logger import get_logger

log = get_logger("quantile_forecaster")

_FEATURE_COLS = ("slot_id", "dayofweek", "is_weekend", "lag_1d", "lag_7d", "mean_3d", "ambient_temp_c")


@dataclass(frozen=True)
class QuantileForecastResult:
    """直接多步分位数预测输出。"""
    p10_load_kw: np.ndarray
    p50_load_kw: np.ndarray
    p90_load_kw: np.ndarray
    model_used: Literal["xgb_direct", "naive_baseline"]
    val_ml_mape: float
    val_naive_mape: float
    gate_reason: str
    cv_folds: int
    test_mape: Optional[float] = None
    test_rmse: Optional[float] = None


def _build_direct_features(df: pd.DataFrame) -> pd.DataFrame:
    """构造严格因果的直接多步特征表（所有滞后仅引用历史完整日）。"""
    work = df.copy()
    work["timestamp"] = pd.to_datetime(work["timestamp"])
    work = work.sort_values("timestamp").reset_index(drop=True)
    work["slot_id"] = work["timestamp"].dt.hour * 4 + work["timestamp"].dt.minute // 15
    work["dayofweek"] = work["timestamp"].dt.dayofweek
    work["is_weekend"] = (work["dayofweek"] >= 5).astype(float)
    work["date"] = work["timestamp"].dt.normalize()
    if "ambient_temp_c" not in work.columns:
        work["ambient_temp_c"] = 25.0

    # 用 (date, slot_id) 透视表构造 lag_1d / lag_7d / mean_3d，彻底杜绝行位移错位
    pivot = work.pivot_table(index="date", columns="slot_id", values="load_kw", aggfunc="mean").sort_index()
    lag1 = pivot.shift(1)
    lag7 = pivot.shift(7).fillna(lag1)
    mean3 = pivot.shift(1).rolling(3, min_periods=1).mean()

    def _lookup(mat: pd.DataFrame) -> np.ndarray:
        vals = np.empty(len(work), dtype=float)
        idx_map = {d: i for i, d in enumerate(mat.index)}
        arr = mat.to_numpy(dtype=float)
        cols = {int(c): j for j, c in enumerate(mat.columns)}
        dates = work["date"].tolist()
        slots = work["slot_id"].tolist()
        for k, (d, s) in enumerate(zip(dates, slots, strict=False)):
            ri = idx_map.get(d)
            ci = cols.get(int(s))
            vals[k] = arr[ri, ci] if (ri is not None and ci is not None) else np.nan
        return vals

    work["lag_1d"] = _lookup(lag1)
    work["lag_7d"] = _lookup(lag7)
    work["mean_3d"] = _lookup(mean3)
    return work


def _future_day_features(
    hist_df: pd.DataFrame,
    target_date: pd.Timestamp,
    ambient_forecast: Optional[np.ndarray] = None,
) -> pd.DataFrame:
    """仅用 hist_df（timestamp < target_date）为目标日生成 96 行特征。"""
    tidx = pd.date_range(start=target_date, periods=POINTS_PER_DAY, freq="15min")
    slots = (tidx.hour * 4 + tidx.minute // 15).to_numpy(dtype=int)
    dow = int(target_date.dayofweek)
    is_wknd = float(dow >= 5)

    h = hist_df.copy()
    h["timestamp"] = pd.to_datetime(h["timestamp"])
    h["date"] = h["timestamp"].dt.normalize()
    h["slot_id"] = h["timestamp"].dt.hour * 4 + h["timestamp"].dt.minute // 15
    pivot = h.pivot_table(index="date", columns="slot_id", values="load_kw", aggfunc="mean").sort_index()
    global_slot_mean = pivot.mean(axis=0).reindex(slots).fillna(float(h["load_kw"].mean())).to_numpy(dtype=float)

    def _row_or_fallback(offset_days: int) -> np.ndarray:
        if len(pivot) >= offset_days:
            row = pivot.iloc[-offset_days].reindex(slots).to_numpy(dtype=float)
            return np.where(np.isfinite(row), row, global_slot_mean)
        return global_slot_mean

    lag1 = _row_or_fallback(1)
    lag7 = _row_or_fallback(7)
    recent3 = pivot.tail(3).mean(axis=0).reindex(slots).to_numpy(dtype=float)
    mean3 = np.where(np.isfinite(recent3), recent3, global_slot_mean)

    if ambient_forecast is not None and len(ambient_forecast) == POINTS_PER_DAY:
        amb = np.asarray(ambient_forecast, dtype=float)
    elif "ambient_temp_c" in h.columns:
        tp = h.pivot_table(index="date", columns="slot_id", values="ambient_temp_c", aggfunc="mean")
        t_mean = tp.mean(axis=0).reindex(slots).fillna(float(h["ambient_temp_c"].mean())).to_numpy(dtype=float)
        amb = t_mean
    else:
        amb = np.full(POINTS_PER_DAY, 25.0, dtype=float)

    return pd.DataFrame({
        "slot_id": slots,
        "dayofweek": dow,
        "is_weekend": is_wknd,
        "lag_1d": lag1,
        "lag_7d": lag7,
        "mean_3d": mean3,
        "ambient_temp_c": amb,
    })


class DirectQuantileForecaster:
    """基于 XGBoost 分位数回归的直接多步预测器 + Purged Walk-Forward CV 门禁。"""

    def __init__(
        self,
        *,
        val_days: int = 3,
        min_train_days: int = 7,
        xgb_params: Optional[Dict] = None,
    ) -> None:
        self.val_days = max(1, int(val_days))
        self.min_train_days = max(3, int(min_train_days))
        self.xgb_params = dict(xgb_params or {"n_estimators": 60, "max_depth": 4, "learning_rate": 0.08})

    def _fit_quantile_models(self, x_train: np.ndarray, y_train: np.ndarray) -> List:
        import xgboost as xgb

        models = []
        for alpha in (0.1, 0.5, 0.9):
            params = {
                **self.xgb_params,
                "objective": "reg:quantileerror",
                "quantile_alpha": alpha,
                "random_state": 42,
                "n_jobs": 2,
                "verbosity": 0,
            }
            m = xgb.XGBRegressor(**params)
            m.fit(x_train, y_train)
            models.append(m)
        return models

    @staticmethod
    def _predict_sorted(models: List, x_pred: np.ndarray) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
        raw = np.vstack([np.asarray(m.predict(x_pred), dtype=float) for m in models])
        raw = np.sort(raw, axis=0)
        return raw[0], raw[1], raw[2]

    def predict(
        self,
        historical_data: pd.DataFrame,
        forecast_date: str,
        *,
        ambient_forecast: Optional[np.ndarray] = None,
        force_model: Optional[Literal["xgb_direct", "naive_baseline"]] = None,
    ) -> QuantileForecastResult:
        """执行严格因果预测并自动通过 Walk-Forward CV 门禁选择更优模型。"""
        target_dt = pd.to_datetime(forecast_date).normalize()
        ts_col = pd.to_datetime(historical_data["timestamp"])
        hist = historical_data.loc[ts_col < target_dt].sort_values("timestamp").copy()

        # 目标日真值仅用于离线指标统计，严禁进入训练或门禁
        day_df = historical_data.loc[ts_col.dt.normalize() == target_dt].sort_values("timestamp")
        actual = (
            day_df["load_kw"].to_numpy(dtype=float)
            if len(day_df) == POINTS_PER_DAY
            else None
        )

        naive = NaiveBaselineForecaster()
        naive_pred = naive.predict(hist, forecast_date)

        unique_days = sorted(pd.to_datetime(hist["timestamp"]).dt.normalize().unique()) if not hist.empty else []
        if force_model == "naive_baseline" or len(unique_days) < self.min_train_days + self.val_days:
            spread = np.maximum(np.abs(naive_pred) * 0.05, 10.0)
            p10 = np.maximum(0.0, naive_pred - spread)
            p90 = naive_pred + spread
            reason = (
                "强制指定朴素基线"
                if force_model == "naive_baseline"
                else f"历史天数 {len(unique_days)} < {self.min_train_days + self.val_days}，自动回退朴素基线"
            )
            t_mape, t_rmse = (
                _safe_mape_rmse(actual, naive_pred) if actual is not None else (None, None)
            )
            return QuantileForecastResult(
                p10_load_kw=p10,
                p50_load_kw=naive_pred,
                p90_load_kw=p90,
                model_used="naive_baseline",
                val_ml_mape=0.0,
                val_naive_mape=0.0,
                gate_reason=reason,
                cv_folds=0,
                test_mape=round(t_mape, 2) if t_mape is not None else None,
                test_rmse=round(t_rmse, 1) if t_rmse is not None else None,
            )

        # Purged Walk-Forward CV（最近 val_days 天逐日扩展，严守因果）
        feat_df = _build_direct_features(hist)
        val_dates = unique_days[-self.val_days:]
        ml_mapes: List[float] = []
        naive_mapes: List[float] = []
        naive_resids: List[np.ndarray] = []
        for vd in val_dates:
            tr = feat_df.loc[feat_df["date"] < vd].dropna(subset=list(_FEATURE_COLS) + ["load_kw"])
            va = feat_df.loc[feat_df["date"] == vd].dropna(subset=list(_FEATURE_COLS) + ["load_kw"])
            if len(tr) < POINTS_PER_DAY * 3 or len(va) < POINTS_PER_DAY:
                continue
            models_cv = self._fit_quantile_models(
                tr[list(_FEATURE_COLS)].to_numpy(dtype=float),
                tr["load_kw"].to_numpy(dtype=float),
            )
            _, p50_va, _ = self._predict_sorted(models_cv, va[list(_FEATURE_COLS)].to_numpy(dtype=float))
            y_va = va["load_kw"].to_numpy(dtype=float)
            m_ml, _ = _safe_mape_rmse(y_va, p50_va)
            nv_pred = naive.predict(hist, pd.Timestamp(vd).strftime("%Y-%m-%d"))
            if len(nv_pred) == len(y_va):
                m_nv, _ = _safe_mape_rmse(y_va, nv_pred)
                naive_resids.append(y_va - nv_pred)
            else:
                m_nv = m_ml
            ml_mapes.append(m_ml)
            naive_mapes.append(m_nv)

        val_ml = float(np.mean(ml_mapes)) if ml_mapes else float("inf")
        val_nv = float(np.mean(naive_mapes)) if naive_mapes else 0.0
        use_ml = force_model == "xgb_direct" or (force_model is None and val_ml < val_nv)

        if use_ml:
            full_tr = feat_df.dropna(subset=list(_FEATURE_COLS) + ["load_kw"])
            models = self._fit_quantile_models(
                full_tr[list(_FEATURE_COLS)].to_numpy(dtype=float),
                full_tr["load_kw"].to_numpy(dtype=float),
            )
            x_future = _future_day_features(hist, target_dt, ambient_forecast=ambient_forecast)
            p10, p50, p90 = self._predict_sorted(models, x_future[list(_FEATURE_COLS)].to_numpy(dtype=float))
            model_used: Literal["xgb_direct", "naive_baseline"] = "xgb_direct"
            reason = (
                "强制指定直接多步 XGBoost"
                if force_model == "xgb_direct"
                else f"Walk-Forward CV 通过（XGB {val_ml:.2f}% < 基线 {val_nv:.2f}%）"
            )
        else:
            p50 = naive_pred
            if naive_resids:
                all_r = np.concatenate(naive_resids)
                q10_r, q90_r = float(np.quantile(all_r, 0.1)), float(np.quantile(all_r, 0.9))
            else:
                q10_r, q90_r = -0.05 * float(np.mean(naive_pred)), 0.05 * float(np.mean(naive_pred))
            p10 = np.maximum(0.0, p50 + q10_r)
            p90 = np.maximum(p50, p50 + q90_r)
            model_used = "naive_baseline"
            reason = f"门禁回退朴素基线（XGB {val_ml:.2f}% >= 基线 {val_nv:.2f}%）"

        t_mape, t_rmse = _safe_mape_rmse(actual, p50) if actual is not None else (None, None)
        return QuantileForecastResult(
            p10_load_kw=p10,
            p50_load_kw=p50,
            p90_load_kw=p90,
            model_used=model_used,
            val_ml_mape=round(val_ml if np.isfinite(val_ml) else 0.0, 2),
            val_naive_mape=round(val_nv, 2),
            gate_reason=reason,
            cv_folds=len(ml_mapes),
            test_mape=round(t_mape, 2) if t_mape is not None else None,
            test_rmse=round(t_rmse, 1) if t_rmse is not None else None,
        )
