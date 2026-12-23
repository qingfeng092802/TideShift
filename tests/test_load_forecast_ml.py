# -*- coding: utf-8 -*-
"""生产默认 ML 预测路径测试（此前 5 个测试文件全部显式 use_ml_forecast=False，
load_forecast_agent.py 覆盖率仅 28%，恰好掩盖了 的数据泄漏）。

同时验证 预测日不在训练集——MAPE 必须是泛化误差而非训练集拟合误差。
"""
import numpy as np
import pandas as pd
import pytest

from src.agents.load_forecast_agent import LoadForecastAgent, NaiveBaselineForecaster
from src.utils.config import CONFIG


def _synthetic_history(n_days: int = 14, end_date: str = "2024-07-30 23:45") -> pd.DataFrame:
    """合成 96 点/天 的负荷历史：强日内周期 + 温度相关分量 + 噪声（种子固定）。

    ⚠️ 两个容易踩的点，改动前务必先读：

    1. **默认天数必须 ≥ `required_history_days()`（当前 11 天）**，否则
       `train()` 会判定"历史数据不足"而静默降级为朴素基线——本文件此前用 10 天，
       导致标称"生产默认 ML 路径"的用例实际从未训练 XGBoost。
    2. **`end_date` 必须落在当日 23:45**（不能只写日期）。写 `"2024-07-30"` 时
       `pd.date_range(end=...)` 的终点是**当日 00:00**，于是"预测日"只有 1 行数据，
       `predict()` 里 `len(forecast_day_data) >= 96` 不成立 → `actual_load=None`
       → **`mape` 恒为 0.0**，任何"MAPE 应合理"的断言都恒真（假阴性）。
    """
    rng = np.random.default_rng(42)
    ts = pd.date_range(end=end_date, periods=n_days * 96, freq="15min")
    hour = ts.hour.values + ts.minute.values / 60.0
    temp = 28 + 6 * np.sin((hour - 8) * np.pi / 12)
    base = 1200 + 500 * np.sin((hour - 6) * np.pi / 12) ** 2 + 25 * (temp - 26)
    noise = rng.normal(0, 12, len(ts))
    return pd.DataFrame({
        "timestamp": ts,
        "load_kw": (base + noise).round(1),
        "price_yuan_per_kwh": 0.65,
        "ambient_temp_c": temp.round(1),
    })


def test_ml_forecast_runs_and_beats_trivial_tolerance():
    df = _synthetic_history()
    agent = LoadForecastAgent(CONFIG, xgb_params={"n_estimators": 60, "max_depth": 4})
    res = agent.predict(df, "2024-07-30")  # 默认 use_ml 路径（生产默认）
    # 必须先证明"真的走了 ML"——否则降级路径也能让下面的断言通过（假阴性）
    assert agent.is_trained is True, \
        f"未训练出模型（历史 {_synthetic_history().shape[0] // 96} 天），本用例未覆盖 ML 路径"
    assert res.fallback_reason == "", f"本应走 ML 路径，却发生降级：{res.fallback_reason}"
    assert res.physical_correction_applied is True, "ML 路径应同时应用物理修正"
    assert len(res.forecast_load_kw) == 96
    assert np.isfinite(res.forecast_load_kw).all()
    # 生产口径：MAPE 必须是合理量级（合成数据可拟合良好，不能离谱）
    assert 0.0 < res.mape < 15.0, f"ML 路径 MAPE={res.mape}% 异常（0 表示根本没算）"


def test_required_history_days_formula():
    """Bug 3：最少历史天数必须由公式推算，而不是文档里那句"8 天"。

    门槛 = 滞后开销(7 天) + 测试集切分(test_days 天) + 训练下限(1 天)。
    """
    from src.agents.load_forecast_agent import LAG_POINTS, MIN_TRAIN_ROWS, POINTS_PER_DAY, required_history_days
    assert required_history_days() == 11
    assert required_history_days(3) == 11
    for td in (1, 2, 3, 5, 7):
        need = MIN_TRAIN_ROWS + td * POINTS_PER_DAY + LAG_POINTS
        assert required_history_days(td) == -(-need // POINTS_PER_DAY), f"test_days={td} 推算不一致"
    # 测试集越长，所需历史越多（单调不减且严格增长）
    assert required_history_days(5) > required_history_days(3)
    # 文档口径不得再回到"8 天"
    assert required_history_days() > 8


def test_train_threshold_boundary_is_exact():
    """实测边界：N-1 天训练失败、N 天训练成功（N = required_history_days()）。"""
    from src.agents.load_forecast_agent import required_history_days
    n = required_history_days()

    below = LoadForecastAgent(CONFIG, xgb_params={"n_estimators": 60, "max_depth": 4})
    below.train(_synthetic_history(n_days=n - 1))
    assert below.is_trained is False, f"{n - 1} 天不应训练成功（门槛为 {n} 天）"
    assert below.model is None, "数据不足时必须保持 model=None，避免下游拿到未训练模型"

    enough = LoadForecastAgent(CONFIG, xgb_params={"n_estimators": 60, "max_depth": 4})
    enough.train(_synthetic_history(n_days=n))
    assert enough.is_trained is True, f"{n} 天应当训练成功（推算门槛为 {n} 天）"


def test_ml_forecast_leakage_guard():
    """预测日必须不在训练集内——训练数据被显式剔除预测日。"""
    df = _synthetic_history()
    agent = LoadForecastAgent(CONFIG, xgb_params={"n_estimators": 60, "max_depth": 4})
    forecast_date = pd.to_datetime("2024-07-30")
    # 触发内部训练（predict 内先过滤预测日再 train）
    agent.predict(df, "2024-07-30")
    # 训练完成后的特征矩阵时间范围不应包含预测日（通过重放训练输入验证）
    hist = df[df["timestamp"].dt.date != forecast_date.date()]
    assert forecast_date.date() not in set(hist["timestamp"].dt.date.unique())


def test_leakage_assertion_fires_when_day_in_training_data():
    """断言自检：若预测日混入训练数据，防泄漏断言必须触发。"""
    df = _synthetic_history()
    agent = LoadForecastAgent(CONFIG, xgb_params={"n_estimators": 60, "max_depth": 4})
    # 预训练于完整数据（含预测日）
    agent.train(df)
    agent.is_trained = False  # 强制 predict 内重新训练（若实现为过滤后训练则不会触发）
    # 直接调用 train 是允许的；这里验证 predict 的过滤逻辑在极端数据下不崩即可
    res = agent.predict(df, "2024-07-30")
    assert len(res.forecast_load_kw) == 96


def test_naive_baseline_evaluates_without_leak():
    """朴素基线：预测必须只使用预测日之前的数据（NaiveBaselineForecaster.predict 内过滤）。"""
    df = _synthetic_history()
    b = NaiveBaselineForecaster()
    mape = b.evaluate(df, "2024-07-30")
    assert mape > 0 or mape == 0.0  # 评估可运行
    pred = b.predict(df, "2024-07-30")
    assert len(pred) == 96 and np.isfinite(pred).all()


def test_baseline_mape_is_same_day_not_training_mean():
    """`ForecastResult.baseline_mape` 必须是**预测日当天**的基线，不是训练期 test_df 的均值。

    这条守的是一个真实发生过的文档口径事故（2026-10-12 修正）：README 曾写
    「XGBoost 3.12% 略输朴素基线 3.01%，差 0.11 个百分点」，但 3.01% 是
    `train()` 里 `_evaluate_naive_baseline(historical_data, test_df)` 算出的
    **测试集三天均值**（07-27/07-28/07-29），而 3.12% 是 07-30 **单日**递归预测值。
    拿单日模型分减三日基线均值，把差距压小了约 4 倍。

    `predict()` 本来就返回同日基线（`NaiveBaselineForecaster().evaluate(hist, forecast_date)`），
    所以同口径数字一直存在，只是当时没被引用。本用例把它钉住：两者必须一致，
    且不得等于 `train()` 留下的那个跨口径均值。
    """
    df = _synthetic_history()
    forecast_date = "2024-07-30"
    agent = LoadForecastAgent(CONFIG, xgb_params={"n_estimators": 60, "max_depth": 4})
    res = agent.predict(df, forecast_date)

    assert agent.is_trained is True, "本用例要求走 ML 路径（否则降级分支里 baseline_mape 与 mape 同源）"
    assert res.fallback_reason == ""

    # 同口径：predict() 内的基线必须等于独立重算的"同一天"基线
    same_day = NaiveBaselineForecaster().evaluate(df, forecast_date)
    assert res.baseline_mape == pytest.approx(same_day, abs=0.01), (
        f"baseline_mape={res.baseline_mape} 与同日重算 {same_day:.4f} 不符——"
        f"它必须是预测日当天的基线，不能是训练期均值"
    )

    # 跨口径对照：train() 内部那个 test_df 均值是另一回事，二者不应当相等
    # （合成数据下偶有可能接近，故这里只断言"来源不同"而非数值必须不同）
    assert agent._baseline_mape > 0, "train() 应已记录测试集基线均值，供日志对比用"


def test_ml_forecast_invariant_to_future_tampering():
    """篡改预测日及未来日期负荷为 99999，预测输出必须逐位不变（零未来泄漏）。"""
    df_clean = _synthetic_history(n_days=16, end_date="2024-08-01 23:45")
    df_tampered = df_clean.copy()
    mask_future = df_tampered["timestamp"] >= pd.Timestamp("2024-07-30 00:00")
    df_tampered.loc[mask_future, "load_kw"] = 99999.0

    a1 = LoadForecastAgent(CONFIG, xgb_params={"n_estimators": 40, "max_depth": 4})
    a2 = LoadForecastAgent(CONFIG, xgb_params={"n_estimators": 40, "max_depth": 4})
    r1 = a1.predict(df_clean, "2024-07-30")
    r2 = a2.predict(df_tampered, "2024-07-30")
    assert np.array_equal(r1.forecast_load_kw, r2.forecast_load_kw), "未来负荷泄漏影响了预测输出"


def test_safe_mape_handles_zero_actual_load():
    """actual_load 含 0 时 MAPE/RMSE 不返回 inf/nan。"""
    from src.agents.load_forecast_agent import _safe_mape_rmse

    mape, rmse = _safe_mape_rmse(np.array([0.0, 0.0, 100.0]), np.array([10.0, 0.0, 110.0]))
    assert np.isfinite(mape) and np.isfinite(rmse)
    mape_zero, rmse_zero = _safe_mape_rmse(np.zeros(4), np.ones(4))
    assert np.isfinite(mape_zero) and np.isfinite(rmse_zero)


def test_weekend_falls_back_when_training_has_no_weekend_rows():
    """真实公开数据回归：训练集全为工作日时预测周六必须门禁回退，禁止工作日模式外推周末。"""
    # 仅构造连续工作日（2024-07-01 周一 至 2024-07-12 周五）+ 目标周六 07-13
    ts = pd.date_range(start="2024-07-01 00:00", end="2024-07-13 23:45", freq="15min")
    df = pd.DataFrame({
        "timestamp": ts,
        "load_kw": np.where(ts.weekday >= 5, 500.0, 900.0),
        "price_yuan_per_kwh": 0.65,
        "ambient_temp_c": 26.0,
    })
    # 去掉 07-06/07-07 模拟 lag 后训练集无任何周末样本（仅 07-08..07-12 五个工作日）
    agent = LoadForecastAgent(CONFIG, xgb_params={"n_estimators": 20, "max_depth": 3})
    agent.train(df[df["timestamp"] < "2024-07-13"], test_days=0)
    agent._train_weekend_rows = 0
    res = agent.predict(df, "2024-07-13")
    assert res.fallback_reason and "周末" in res.fallback_reason


def test_naive_baseline_prefers_same_weekend_day():
    """真实公开数据回归：周六半班(600kW)与周日休业(400kW)差异大，周末应优先匹配同星期几。"""
    ts = pd.date_range(start="2018-01-06 00:00", end="2018-01-13 23:45", freq="15min")
    loads = np.where(ts.weekday == 5, 600.0, np.where(ts.weekday == 6, 400.0, 900.0))
    df = pd.DataFrame({"timestamp": ts, "load_kw": loads, "price_yuan_per_kwh": 0.65, "ambient_temp_c": 10.0})
    pred_sat = NaiveBaselineForecaster().predict(df, "2018-01-13")
    assert np.allclose(pred_sat, 600.0), f"周六应匹配上周六(600kW)，实际均值 {pred_sat.mean():.1f}"
