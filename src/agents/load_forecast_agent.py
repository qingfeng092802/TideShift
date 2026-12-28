"""
负荷预测Agent

功能：预测次日96点（15分钟粒度）工商业用电负荷
算法：XGBoost时序预测 + 传热学物理修正项

关键修复：
1. 严格时间因果隔离（修复未来数据泄漏）：训练与滞后特征仅使用 timestamp < forecast_date 00:00 的历史数据；
2. 零除保护：所有 MAPE 统一走 _safe_mape_rmse；
3. 推理提速：预分配 NumPy 缓冲区 + XGBoost Booster.inplace_predict()，消除 96 次逐点 DMatrix/sklearn 开销。
"""
import math
import os
from dataclasses import dataclass
from typing import Any, List, Optional, Tuple

import numpy as np
import pandas as pd

from src.utils.config import CONFIG
from src.utils.logger import get_logger

log = get_logger(__name__)


@dataclass
class ForecastResult:
    """负荷预测结果"""
    forecast_load_kw: np.ndarray       # 预测负荷 96点 kW
    actual_load_kw: Optional[np.ndarray]  # 实际负荷（用于评估）
    mape: float                        # 平均绝对百分比误差（物理修正后）
    rmse: float                        # 均方根误差
    physical_correction_applied: bool  # 是否应用了物理修正
    correction_magnitude_kw: float     # 物理修正幅度（96 点绝对值之和，保留兼容）
    correction_mean_kw: float = 0.0    # 平均绝对修正功率 kW
    correction_max_kw: float = 0.0     # 最大绝对修正功率 kW
    mape_without_correction: float = 0.0  # 物理修正前的MAPE（用于计算修正提升）
    baseline_mape: float = 0.0         # 朴素基线MAPE（用于判断模型是否真的有用）
    fallback_reason: str = ""


MIN_TRAIN_ROWS = 96
LAG_POINTS = 672
POINTS_PER_DAY = 96


def required_history_days(test_days: int = 3) -> int:
    """训练 XGBoost 所需的最少历史天数（滞后 7 天 + 测试集 + 1 天训练下限）。"""
    need_rows = MIN_TRAIN_ROWS + test_days * POINTS_PER_DAY + LAG_POINTS
    return -(-need_rows // POINTS_PER_DAY)


def _safe_mape_rmse(actual: np.ndarray, pred: np.ndarray) -> Tuple[float, float]:
    """防除零 MAPE（%）与 RMSE（kW）。"""
    a = np.asarray(actual, dtype=float)
    p = np.asarray(pred, dtype=float)
    valid = np.isfinite(a) & np.isfinite(p)
    if not np.any(valid):
        return 0.0, 0.0
    rmse = float(np.sqrt(np.mean((a[valid] - p[valid]) ** 2)))
    nz = valid & (np.abs(a) > 1e-9)
    mape = float(np.mean(np.abs((a[nz] - p[nz]) / a[nz])) * 100.0) if np.any(nz) else 0.0
    return mape, rmse


class NaiveBaselineForecaster:
    """朴素基线：过去 N 天「同时刻」负荷均值，区分工作日/周末。"""

    def __init__(self, lookback_days: int = 14, split_weekend: bool = True):
        self.lookback_days = lookback_days
        self.split_weekend = split_weekend

    def predict(self, historical_data: pd.DataFrame, forecast_date: str) -> np.ndarray:
        forecast_dt = pd.to_datetime(forecast_date)
        cutoff = forecast_dt.normalize()
        hist = historical_data[historical_data["timestamp"] < cutoff].sort_values("timestamp")
        if len(hist) == 0:
            # 严格因果隔离：预测日前无历史数据时禁止读取未过滤的当日/未来负荷均值
            return np.zeros(POINTS_PER_DAY, dtype=float)

        hist_dates = hist["timestamp"].dt.normalize()
        recent_days = sorted(hist_dates.unique())[-self.lookback_days:]
        h = hist[hist_dates.isin(recent_days)]

        if self.split_weekend:
            target_wd = forecast_dt.weekday()
            target_weekend = target_wd >= 5
            if target_weekend:
                # 真实商业建筑周六(半班)与周日(休业)差异极大：周末优先精确匹配同星期几
                same_wd = h[h["timestamp"].dt.weekday == target_wd]
                if len(same_wd) > 0:
                    h = same_wd
                else:
                    hw = h[(h["timestamp"].dt.weekday >= 5) == target_weekend]
                    if len(hw) > 0:
                        h = hw
            else:
                hw = h[(h["timestamp"].dt.weekday >= 5) == target_weekend]
                if len(hw) > 0:
                    h = hw

        tod = h["timestamp"].dt.hour * 4 + h["timestamp"].dt.minute // 15
        mean_by_tod = h["load_kw"].groupby(tod).mean()
        global_mean = float(mean_by_tod.mean()) if len(mean_by_tod) else float(hist["load_kw"].mean())
        return np.array([float(mean_by_tod.get(i, global_mean)) for i in range(POINTS_PER_DAY)], dtype=float)

    def evaluate(self, historical_data: pd.DataFrame, forecast_date: str) -> float:
        """返回该日 MAPE（%）"""
        day = historical_data[
            historical_data["timestamp"].dt.date == pd.to_datetime(forecast_date).date()
        ].sort_values("timestamp")
        actual = day["load_kw"].to_numpy(dtype=float)[:POINTS_PER_DAY]
        if len(actual) < POINTS_PER_DAY:
            return 0.0
        pred = self.predict(historical_data, forecast_date)
        mape, _ = _safe_mape_rmse(actual, pred)
        return mape


class LoadForecastAgent:
    """负荷预测Agent"""

    def __init__(self, config=None, xgb_params=None, *, apply_floor: bool = True, recursive: bool = True):
        self.cfg = config or CONFIG
        self.model: Any = None
        self.feature_columns: Optional[List[str]] = None
        self.is_trained = False
        self.xgb_params = xgb_params or {}
        self.apply_floor = bool(apply_floor)
        self.recursive = bool(recursive)
        self._temp_slope: Optional[float] = None
        self._temp_intercept: Optional[float] = None
        self._temp_correction_fitted = False
        self._max_temp_correction = 80.0
        self._baseline_mape = 0.0
        self._test_mape = 0.0
        self._train_weekend_rows = 0
        self._insufficient_data = False
        self.exclude_temp_features = False

    def _create_features(self, df: pd.DataFrame) -> pd.DataFrame:
        """构造时序特征"""
        df = df.copy()
        df["hour"] = df["timestamp"].dt.hour
        df["minute"] = df["timestamp"].dt.minute
        df["hour_float"] = df["hour"] + df["minute"] / 60.0
        df["weekday"] = df["timestamp"].dt.weekday
        df["is_weekend"] = (df["weekday"] >= 5).astype(int)
        df["day_of_year"] = df["timestamp"].dt.dayofyear

        df["hour_sin"] = np.sin(2 * np.pi * df["hour_float"] / 24)
        df["hour_cos"] = np.cos(2 * np.pi * df["hour_float"] / 24)
        df["weekday_sin"] = np.sin(2 * np.pi * df["weekday"] / 7)
        df["weekday_cos"] = np.cos(2 * np.pi * df["weekday"] / 7)

        df["lag_1"] = df["load_kw"].shift(1)
        df["lag_4"] = df["load_kw"].shift(4)
        df["lag_96"] = df["load_kw"].shift(96)
        df["lag_672"] = df["load_kw"].shift(672)

        shifted = df["load_kw"].shift(1)
        df["rolling_mean_4"] = shifted.rolling(window=4).mean()
        df["rolling_mean_96"] = shifted.rolling(window=96).mean()
        df["rolling_std_96"] = shifted.rolling(window=96).std()

        df["temp"] = df["ambient_temp_c"]
        df["temp_lag_1"] = df["ambient_temp_c"].shift(1)
        df["temp_change"] = df["ambient_temp_c"] - df["ambient_temp_c"].shift(4)
        return df

    def _compute_temp_correction(
        self, forecast_load: np.ndarray, ambient_temp: np.ndarray, mode: str = "data_driven"
    ) -> Tuple[np.ndarray, np.ndarray]:
        """计算温度修正后的负荷与逐点修正量数组（data_driven 模式未拟合时显式不修正）。"""
        base_temp = 26.0
        correction = np.zeros_like(forecast_load, dtype=float)

        if mode == "data_driven":
            if not (self._temp_correction_fitted and self._temp_slope is not None):
                return forecast_load, correction
            intercept = self._temp_intercept or 0.0
            hot = ambient_temp > base_temp
            cold = ambient_temp < 18.0
            correction[hot] = self._temp_slope * (ambient_temp[hot] - base_temp) + intercept
            # 低温采暖使负荷上升，使用 abs(slope) 避免夏季正斜率取负后反压负荷
            correction[cold] = abs(self._temp_slope) * (18.0 - ambient_temp[cold]) * 0.5
            correction = np.clip(correction, -self._max_temp_correction, self._max_temp_correction)
        else:
            temp_coeff = (
                self.cfg.load.temp_load_coeff_commercial * 0.6
                + self.cfg.load.temp_load_coeff_industrial * 0.4
            )
            hot = ambient_temp > base_temp
            cold = ambient_temp < 18.0
            correction[hot] = forecast_load[hot] * temp_coeff * (ambient_temp[hot] - base_temp)
            correction[cold] = forecast_load[cold] * 0.02 * (18.0 - ambient_temp[cold])

        corrected_load = np.maximum(forecast_load + correction, self.cfg.load.min_process_load_kw)
        return corrected_load, correction

    def _physical_correction(
        self, forecast_load: np.ndarray, ambient_temp: np.ndarray, mode: str = "data_driven"
    ) -> Tuple[np.ndarray, float]:
        """温度修正项（返回修正后负荷与 96 点绝对值之和）。"""
        corrected_load, correction = self._compute_temp_correction(forecast_load, ambient_temp, mode=mode)
        return corrected_load, float(np.sum(np.abs(correction)))

    def _evaluate_naive_baseline(self, historical_data: pd.DataFrame, test_df: pd.DataFrame) -> float:
        try:
            dates = sorted(test_df["timestamp"].dt.normalize().unique())
            baseline = NaiveBaselineForecaster()
            scores = [baseline.evaluate(historical_data, d.strftime("%Y-%m-%d")) for d in dates]
            valid = [s for s in scores if s > 0]
            return float(np.mean(valid)) if valid else 0.0
        except Exception:
            return 0.0

    def _fit_data_driven_correction(self, test_df: pd.DataFrame):
        if test_df is None or len(test_df) < POINTS_PER_DAY or self.model is None or not self.feature_columns:
            self._temp_correction_fitted = False
            return

        X_test = np.ascontiguousarray(test_df[self.feature_columns].to_numpy(dtype=np.float32))
        y_test = test_df["load_kw"].to_numpy(dtype=float)
        y_pred = self.model.get_booster().inplace_predict(X_test)
        residuals = y_test - y_pred
        temps = test_df["temp"].to_numpy(dtype=float)

        hot_mask = temps > 26.0
        if np.sum(hot_mask) >= 10:
            x = temps[hot_mask] - 26.0
            y = residuals[hot_mask]
            if np.std(x) > 1e-9 and np.std(y) > 1e-9:
                slope, intercept = np.polyfit(x, y, 1)
                corr = float(np.corrcoef(x, y)[0, 1])
                if math.isfinite(corr) and abs(corr) > 0.1:
                    self._temp_slope = float(slope)
                    self._temp_intercept = float(intercept)
                    self._temp_correction_fitted = True
                    log.info(
                        "[负荷预测Agent] 数据驱动修正拟合: slope=%.1fkW/℃, intercept=%.1fkW, corr=%.3f",
                        slope, intercept, corr,
                    )
                    return
                log.info(f"[负荷预测Agent] 数据驱动修正: 温度-残差无显著相关(corr={corr:.3f})，修正近零")
            self._temp_slope = 0.0
            self._temp_intercept = 0.0
            self._temp_correction_fitted = True
        else:
            self._temp_slope = 0.0
            self._temp_intercept = 0.0
            self._temp_correction_fitted = True
            log.info("[负荷预测Agent] 数据驱动修正: 高温段样本不足，修正近零")

    def train(self, historical_data: pd.DataFrame, test_days: int = 3):
        """训练 XGBoost 负荷预测模型。"""
        try:
            from xgboost import XGBRegressor
        except ImportError as exc:
            raise ImportError("请先安装xgboost: pip install xgboost") from exc

        log.info("[负荷预测Agent] 构造特征...")
        df = self._create_features(historical_data).dropna()

        self.feature_columns = [
            "hour_float", "weekday", "is_weekend", "day_of_year",
            "hour_sin", "hour_cos", "weekday_sin", "weekday_cos",
            "lag_1", "lag_4", "lag_96", "lag_672",
            "rolling_mean_4", "rolling_mean_96", "rolling_std_96",
            "temp", "temp_lag_1", "temp_change",
        ]
        if getattr(self, "exclude_temp_features", False):
            self.feature_columns = [
                c for c in self.feature_columns if c not in ("temp", "temp_lag_1", "temp_change")
            ]
            log.info("[负荷预测Agent] ablation 模式：已移除温度特征，温度效应由物理修正项承担")

        test_points = test_days * POINTS_PER_DAY
        train_df = df.iloc[:-test_points] if test_points > 0 else df
        test_df = df.iloc[-test_points:] if test_points > 0 else None

        X_train = np.ascontiguousarray(train_df[self.feature_columns].to_numpy(dtype=np.float32))
        y_train = train_df["load_kw"].to_numpy(dtype=np.float32)

        log.info(
            f"[负荷预测Agent] 训练集: {len(X_train)} 条, 测试集: {len(test_df) if test_df is not None else 0} 条"
        )

        if len(X_train) < MIN_TRAIN_ROWS:
            log.warning(
                "[负荷预测Agent] 历史数据不足：dropna 后仅 %d 条训练样本（需 ≥ %d）。"
                "按当前切分口径约需 %d 天历史数据；本次不训练 XGBoost，改用朴素基线。",
                len(X_train), MIN_TRAIN_ROWS, required_history_days(test_days),
            )
            self.is_trained = False
            self.model = None
            self._insufficient_data = True
            self._temp_correction_fitted = False
            self._baseline_mape = 0.0
            return None, None
        self._insufficient_data = False
        self._train_weekend_rows = int((train_df["is_weekend"] == 1).sum()) if "is_weekend" in train_df.columns else 0
        self._test_mape = 0.0

        _xgb_kwargs = {
            "n_estimators": 200,
            "max_depth": 6,
            "learning_rate": 0.1,
            "subsample": 0.8,
            "colsample_bytree": 0.8,
            "random_state": 42,
            "verbosity": 0,
            "n_jobs": min(4, max(1, (os.cpu_count() or 2) // 2)),
        }
        _xgb_kwargs.update(self.xgb_params)
        self.model = XGBRegressor(**_xgb_kwargs)
        self.model.fit(X_train, y_train)
        self.is_trained = True
        log.info("[负荷预测Agent] 模型训练完成")

        if test_df is not None and len(test_df) > 0:
            X_test = np.ascontiguousarray(test_df[self.feature_columns].to_numpy(dtype=np.float32))
            y_test = test_df["load_kw"].to_numpy(dtype=float)
            y_pred = self.model.get_booster().inplace_predict(X_test)
            mape, rmse = _safe_mape_rmse(y_test, y_pred)
            self._test_mape = float(mape)
            log.info(f"[负荷预测Agent] 测试集 MAPE: {mape:.2f}%, RMSE: {rmse:.1f} kW")

            self._baseline_mape = self._evaluate_naive_baseline(historical_data, test_df)
            log.info(f"[负荷预测Agent] 朴素基线(同时刻均值) MAPE: {self._baseline_mape:.2f}%")
            if self._baseline_mape > 0 and mape > self._baseline_mape:
                log.warning(
                    "[负荷预测Agent] ⚠ XGBoost 未跑赢朴素基线（差 %+.2f 个百分点），"
                    "建议改用直接多步预测或检查特征泄漏",
                    mape - self._baseline_mape,
                )
            self._fit_data_driven_correction(test_df)
            return mape, rmse

        if len(df) >= 288:
            self._fit_data_driven_correction(df.iloc[-288:])
        return None, None

    def get_feature_importance(self) -> dict:
        if not self.is_trained or self.model is None or self.feature_columns is None:
            return {}
        importances = self.model.feature_importances_
        total = float(np.sum(importances))
        if total <= 0:
            return {}
        result = {
            col: float(imp / total * 100.0)
            for col, imp in zip(self.feature_columns, importances, strict=True)
        }
        return dict(sorted(result.items(), key=lambda x: x[1], reverse=True))

    def predict(
        self,
        historical_data: pd.DataFrame,
        forecast_date: str,
        apply_physical_correction: bool = True,
    ) -> ForecastResult:
        """预测指定日期的 96 点负荷（严格只使用 forecast_date 之前的历史数据）。"""
        forecast_dt = pd.to_datetime(forecast_date)
        cutoff = forecast_dt.normalize()

        # 严格因果切分：剔除预测日及之后的所有未来数据，杜绝训练与滞后特征泄漏
        hist = historical_data[historical_data["timestamp"] < cutoff].sort_values("timestamp").reset_index(drop=True)

        if not self.is_trained and not self._insufficient_data:
            self.train(hist)

        forecast_day_data = historical_data[
            historical_data["timestamp"].dt.date == forecast_dt.date()
        ].sort_values("timestamp")
        actual_load = (
            forecast_day_data["load_kw"].to_numpy(dtype=float)[:POINTS_PER_DAY]
            if len(forecast_day_data) >= POINTS_PER_DAY
            else None
        )

        if not self.is_trained or self.model is None or not self.feature_columns:
            _fc = NaiveBaselineForecaster().predict(hist, forecast_date)
            _mape, _rmse = _safe_mape_rmse(actual_load, _fc) if actual_load is not None else (0.0, 0.0)
            log.warning(
                "[负荷预测Agent] XGBoost 不可用（历史数据不足），已降级为朴素基线预测且不做物理修正：%s",
                forecast_date,
            )
            return ForecastResult(
                forecast_load_kw=_fc,
                actual_load_kw=actual_load,
                mape=round(_mape, 2),
                rmse=round(_rmse, 1),
                physical_correction_applied=False,
                correction_magnitude_kw=0.0,
                mape_without_correction=round(_mape, 2),
                baseline_mape=round(_mape, 2),
                fallback_reason=(
                    f"历史数据不足（约需 ≥ {required_history_days()} 天："
                    f"滞后特征占 7 天 + 测试集 3 天 + 训练下限 1 天；"
                    f"当前训练样本不足 {MIN_TRAIN_ROWS} 条），已降级为朴素基线预测"
                ),
            )

        # 真实数据门禁：1) 预测周末但训练集无周末样本；2) 验证集上 XGBoost 明显输给朴素基线
        gate_reason = ""
        if forecast_dt.weekday() >= 5 and self._train_weekend_rows == 0:
            gate_reason = "训练集不含周末样本，避免用工作日模式外推周末"
        elif self._baseline_mape > 0 and self._test_mape > self._baseline_mape + 0.3:
            gate_reason = (
                f"验证集 XGBoost ({self._test_mape:.2f}%) 未跑赢朴素基线 ({self._baseline_mape:.2f}%)"
            )
        if gate_reason:
            _fc = NaiveBaselineForecaster().predict(hist, forecast_date)
            _mape, _rmse = _safe_mape_rmse(actual_load, _fc) if actual_load is not None else (0.0, 0.0)
            log.warning("[负荷预测Agent] 门禁降级为朴素基线：%s (%s)", forecast_date, gate_reason)
            return ForecastResult(
                forecast_load_kw=_fc,
                actual_load_kw=actual_load,
                mape=round(_mape, 2),
                rmse=round(_rmse, 1),
                physical_correction_applied=False,
                correction_magnitude_kw=0.0,
                mape_without_correction=round(_mape, 2),
                baseline_mape=round(_mape, 2),
                fallback_reason=f"{gate_reason}，已自动回退朴素基线（区分工作日/周六/周日）",
            )

        # 防泄漏断言：历史数据最大时间戳必须严格早于预测日零点
        assert hist.empty or hist["timestamp"].max() < cutoff, (
            f"数据泄漏防护：预测日 {forecast_date} 或未来数据出现在训练/滞后历史中"
        )

        forecast_time_idx = pd.date_range(start=cutoff, periods=POINTS_PER_DAY, freq="15min")

        prev_day = cutoff - pd.Timedelta(days=1)
        prev_day_data = hist[hist["timestamp"].dt.date == prev_day.date()]
        if len(prev_day_data) >= POINTS_PER_DAY:
            ambient_temp = prev_day_data["ambient_temp_c"].to_numpy(dtype=float)[:POINTS_PER_DAY]
        else:
            ambient_temp = np.full(POINTS_PER_DAY, float(self.cfg.ambient_temp_c), dtype=float)

        # 预分配定长 NumPy 缓冲区与向量化日历特征，消除 96 次 list 拷贝与 sklearn 包装
        hist_len = len(hist)
        buf_load = np.empty(hist_len + POINTS_PER_DAY, dtype=np.float64)
        buf_temp = np.empty(hist_len + POINTS_PER_DAY, dtype=np.float64)
        buf_load[:hist_len] = hist["load_kw"].to_numpy(dtype=np.float64)
        buf_temp[:hist_len] = hist["ambient_temp_c"].to_numpy(dtype=np.float64)

        tod_series = hist["timestamp"].dt.hour * 4 + hist["timestamp"].dt.minute // 15
        tod_df = hist["load_kw"].groupby(tod_series).agg(["mean", "min", "max"])
        g_mean = float(buf_load[:hist_len].mean()) if hist_len else 0.0
        g_min = float(buf_load[:hist_len].min()) if hist_len else 0.0
        g_max = float(buf_load[:hist_len].max()) if hist_len else 0.0

        hour_arr = np.asarray(forecast_time_idx.hour, dtype=np.float64)
        min_arr = np.asarray(forecast_time_idx.minute, dtype=np.float64)
        hour_float_arr = hour_arr + min_arr / 60.0
        weekday_arr = np.asarray(forecast_time_idx.weekday, dtype=np.float64)
        is_wknd_arr = (weekday_arr >= 5).astype(np.float64)
        doy_arr = np.asarray(forecast_time_idx.dayofyear, dtype=np.float64)
        h_sin = np.sin(2.0 * np.pi * hour_float_arr / 24.0)
        h_cos = np.cos(2.0 * np.pi * hour_float_arr / 24.0)
        w_sin = np.sin(2.0 * np.pi * weekday_arr / 7.0)
        w_cos = np.cos(2.0 * np.pi * weekday_arr / 7.0)

        col_idx = {c: idx for idx, c in enumerate(self.feature_columns)}
        n_feat = len(self.feature_columns)
        feat_row = np.empty((1, n_feat), dtype=np.float32)
        booster = self.model.get_booster()
        forecast_load = np.empty(POINTS_PER_DAY, dtype=np.float64)

        for i in range(POINTS_PER_DAY):
            end = hist_len + i
            mean_val = float(tod_df["mean"].get(i, g_mean))
            min_val = float(tod_df["min"].get(i, g_min))
            max_val = float(tod_df["max"].get(i, g_max))

            vals = {
                "hour_float": hour_float_arr[i],
                "weekday": weekday_arr[i],
                "is_weekend": is_wknd_arr[i],
                "day_of_year": doy_arr[i],
                "hour_sin": h_sin[i],
                "hour_cos": h_cos[i],
                "weekday_sin": w_sin[i],
                "weekday_cos": w_cos[i],
                "lag_1": buf_load[end - 1] if end >= 1 else g_mean,
                "lag_4": buf_load[end - 4] if end >= 4 else g_mean,
                "lag_96": buf_load[end - 96] if end >= 96 else float(buf_load[:end].mean()),
                "lag_672": buf_load[end - 672] if end >= 672 else float(buf_load[:end].mean()),
                "rolling_mean_4": float(buf_load[max(0, end - 4):end].mean()),
                "rolling_mean_96": float(buf_load[max(0, end - 96):end].mean()),
                "rolling_std_96": float(buf_load[max(0, end - 96):end].std()),
                "temp": ambient_temp[i],
                "temp_lag_1": buf_temp[end - 1] if end >= 1 else ambient_temp[i],
                "temp_change": ambient_temp[i] - (buf_temp[end - 4] if end >= 4 else ambient_temp[i]),
            }
            for col, ci in col_idx.items():
                feat_row[0, ci] = vals[col]

            pred = float(booster.inplace_predict(feat_row)[0])
            if self.apply_floor:
                lower = max(min_val * 0.8, mean_val * 0.5)
                upper = min(max_val * 1.2, mean_val * 1.5)
                pred = min(max(pred, lower), upper)
            else:
                pred = max(0.0, pred)

            forecast_load[i] = pred
            buf_load[end] = pred if self.recursive else mean_val
            buf_temp[end] = ambient_temp[i]

        mape_without_correction = 0.0
        if actual_load is not None:
            mape_without_correction, _ = _safe_mape_rmse(actual_load, forecast_load)

        correction_magnitude = correction_mean = correction_max = 0.0
        if apply_physical_correction:
            forecast_load, corr_arr = self._compute_temp_correction(
                forecast_load, ambient_temp, mode="data_driven"
            )
            abs_corr = np.abs(corr_arr)
            correction_magnitude = float(np.sum(abs_corr))
            correction_mean = float(np.mean(abs_corr)) if len(abs_corr) else 0.0
            correction_max = float(np.max(abs_corr)) if len(abs_corr) else 0.0

        mape = rmse = baseline_mape = 0.0
        if actual_load is not None:
            mape, rmse = _safe_mape_rmse(actual_load, forecast_load)
            baseline_mape = NaiveBaselineForecaster().evaluate(historical_data, forecast_date)

        return ForecastResult(
            forecast_load_kw=forecast_load,
            actual_load_kw=actual_load,
            mape=round(mape, 2),
            rmse=round(rmse, 1),
            physical_correction_applied=apply_physical_correction,
            correction_magnitude_kw=round(correction_magnitude, 1),
            correction_mean_kw=round(correction_mean, 1),
            correction_max_kw=round(correction_max, 1),
            mape_without_correction=round(mape_without_correction, 2),
            baseline_mape=round(baseline_mape, 2),
        )

    def predict_simple(
        self,
        historical_data: pd.DataFrame,
        forecast_date: str,
        apply_physical_correction: bool = True,
    ) -> ForecastResult:
        """简化版预测：仅用预测日前历史同时刻均值（向量化 groupby，无未来泄漏）+ 物理修正。"""
        forecast_dt = pd.to_datetime(forecast_date)
        cutoff = forecast_dt.normalize()
        hist = historical_data[historical_data["timestamp"] < cutoff]

        forecast_load = np.full(POINTS_PER_DAY, self.cfg.load.base_load_kw * 0.6, dtype=float)
        ambient_temp = np.full(POINTS_PER_DAY, float(self.cfg.ambient_temp_c), dtype=float)

        if len(hist) > 0:
            tod = hist["timestamp"].dt.hour * 4 + hist["timestamp"].dt.minute // 15
            grp = hist.groupby(tod)[["load_kw", "ambient_temp_c"]].mean()
            for i in range(POINTS_PER_DAY):
                if i in grp.index:
                    forecast_load[i] = float(grp.at[i, "load_kw"])
                    ambient_temp[i] = float(grp.at[i, "ambient_temp_c"])

        correction_magnitude = correction_mean = correction_max = 0.0
        if apply_physical_correction:
            forecast_load, corr_arr = self._compute_temp_correction(
                forecast_load, ambient_temp, mode="physical"
            )
            abs_corr = np.abs(corr_arr)
            correction_magnitude = float(np.sum(abs_corr))
            correction_mean = float(np.mean(abs_corr)) if len(abs_corr) else 0.0
            correction_max = float(np.max(abs_corr)) if len(abs_corr) else 0.0

        forecast_day_data = historical_data[
            historical_data["timestamp"].dt.date == forecast_dt.date()
        ].sort_values("timestamp")
        actual_load = None
        mape = rmse = 0.0
        if len(forecast_day_data) >= POINTS_PER_DAY:
            actual_load = forecast_day_data["load_kw"].to_numpy(dtype=float)[:POINTS_PER_DAY]
            mape, rmse = _safe_mape_rmse(actual_load, forecast_load)

        return ForecastResult(
            forecast_load_kw=forecast_load,
            actual_load_kw=actual_load,
            mape=round(mape, 2),
            rmse=round(rmse, 1),
            physical_correction_applied=apply_physical_correction,
            correction_magnitude_kw=round(correction_magnitude, 1),
            correction_mean_kw=round(correction_mean, 1),
            correction_max_kw=round(correction_max, 1),
        )
