# -*- coding: utf-8 -*-
"""Phase 2.2 验收测试：数据质量体检、直接多步分位数预测、门禁路由与零泄漏。"""
from __future__ import annotations

import numpy as np
import pandas as pd

from src.data.upload_adapter import validate_load_dataset
from src.models.quantile_forecaster import DirectQuantileForecaster


def _regular_history(n_days: int = 16, end_date: str = "2024-07-30 23:45") -> pd.DataFrame:
    rng = np.random.default_rng(123)
    ts = pd.date_range(end=end_date, periods=n_days * 96, freq="15min")
    hour = ts.hour.values + ts.minute.values / 60.0
    temp = 26.0 + 6.0 * np.sin((hour - 8) * np.pi / 12)
    load = 1200.0 + 400.0 * np.sin((hour - 6) * np.pi / 12) ** 2 + rng.normal(0.0, 10.0, len(ts))
    return pd.DataFrame({"timestamp": ts, "load_kw": load, "ambient_temp_c": temp})


def _temp_driven_history(n_days: int = 18, end_date: str = "2024-07-30 23:45") -> pd.DataFrame:
    rng = np.random.default_rng(9)
    ts = pd.date_range(end=end_date, periods=n_days * 96, freq="15min")
    hour = ts.hour.values + ts.minute.values / 60.0
    # 温度每天大幅漂移，使朴素同时刻均值失准而温度特征模型占优
    day_idx = (ts.normalize() - ts[0].normalize()).days.values
    temp = 22.0 + 14.0 * (day_idx % 2) + 5.0 * np.sin((hour - 8) * np.pi / 12)
    load = 900.0 + 200.0 * np.sin((hour - 6) * np.pi / 12) ** 2 + 40.0 * (temp - 22.0) + rng.normal(0.0, 8.0, len(ts))
    return pd.DataFrame({"timestamp": ts, "load_kw": load, "ambient_temp_c": temp})


def test_validate_load_dataset_detects_anomalies():
    df = _regular_history(n_days=2)
    df = pd.concat([df, df.iloc[[0]]], ignore_index=True)  # 重复时间戳
    df.loc[3, "load_kw"] = -50.0  # 负负荷
    report = validate_load_dataset(df)
    assert report["ok"] is False
    assert report["duplicate_timestamps"] == 1
    assert report["negative_load_rows"] == 1


def test_quantile_forecast_is_causal_and_monotonic():
    df_clean = _regular_history(n_days=16, end_date="2024-08-01 23:45")
    df_tampered = df_clean.copy()
    df_tampered.loc[df_tampered["timestamp"] >= pd.Timestamp("2024-07-30 00:00"), "load_kw"] = 99999.0

    f = DirectQuantileForecaster(val_days=3, min_train_days=7, xgb_params={"n_estimators": 30, "max_depth": 3})
    r1 = f.predict(df_clean, "2024-07-30", force_model="xgb_direct")
    r2 = f.predict(df_tampered, "2024-07-30", force_model="xgb_direct")

    assert np.array_equal(r1.p10_load_kw, r2.p10_load_kw)
    assert np.array_equal(r1.p50_load_kw, r2.p50_load_kw)
    assert np.array_equal(r1.p90_load_kw, r2.p90_load_kw)
    assert np.all(r1.p10_load_kw <= r1.p50_load_kw + 1e-9)
    assert np.all(r1.p50_load_kw <= r1.p90_load_kw + 1e-9)


def test_gate_router_selects_xgb_when_it_beats_naive():
    df = _temp_driven_history()
    day_amb = df[df["timestamp"].dt.normalize() == pd.Timestamp("2024-07-30")]["ambient_temp_c"].to_numpy()
    f = DirectQuantileForecaster(val_days=3, min_train_days=7, xgb_params={"n_estimators": 40, "max_depth": 4})
    res = f.predict(df, "2024-07-30", ambient_forecast=day_amb)
    assert res.cv_folds == 3
    assert res.model_used == "xgb_direct"
    assert res.val_ml_mape < res.val_naive_mape


def test_gate_router_falls_back_on_insufficient_history():
    df = _regular_history(n_days=5)
    res = DirectQuantileForecaster(val_days=3, min_train_days=7).predict(df, "2024-07-30")
    assert res.model_used == "naive_baseline"
    assert res.cv_folds == 0
    assert np.all(res.p10_load_kw <= res.p50_load_kw)
    assert np.all(res.p50_load_kw <= res.p90_load_kw)
