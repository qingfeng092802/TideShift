# -*- coding: utf-8 -*-
"""上传数据适配（前后端共享的单一事实来源）。"""
import numpy as np
import pandas as pd

from src.data.data_generator import price_by_hour

UPLOAD_COL_ALIASES = {
    "timestamp": ("timestamp", "time", "datetime", "date_time", "时间", "日期", "时刻"),
    "load_kw": ("load_kw", "load", "power_kw", "负荷", "用电负荷", "负荷功率"),
    "price_yuan_per_kwh": ("price_yuan_per_kwh", "price", "price_cny_per_kwh",
                           "电价", "分时电价", "电费"),
    "ambient_temp_c": ("ambient_temp_c", "ambient_temp", "temperature", "temp",
                       "温度", "环境温度", "气温"),
    "pv_kw": ("pv_kw", "pv", "solar_kw", "pv_power_kw", "光伏", "光伏出力"),
    "ev_load_kw": ("ev_load_kw", "ev_kw", "charging_kw", "充电负荷", "充电桩功率"),
    "export_price": ("export_price", "feed_in_tariff", "sell_price", "上网电价"),
}

_MONTH_BASE_TEMP = {1: 5, 2: 8, 3: 14, 4: 20, 5: 25, 6: 29,
                    7: 32, 8: 31, 9: 27, 10: 21, 11: 14, 12: 7}


def build_price_lut(price_cfg=None) -> np.ndarray:
    """构建 12×96（月×15分钟槽）默认分时电价查找表（派生自 PRICE_PERIODS 单一来源）。"""
    lut = np.empty((12, 96), dtype=float)
    for m in range(1, 13):
        for slot in range(96):
            lut[m - 1, slot] = price_by_hour(slot / 4.0, month=m, price_cfg=price_cfg)
    return lut


def vectorized_default_prices(timestamps: pd.Series | pd.DatetimeIndex, price_cfg=None) -> np.ndarray:
    """向量化计算默认分时电价（非 15min 整刻处自动回退精确 price_by_hour）。"""
    ts = pd.to_datetime(timestamps)
    if isinstance(ts, pd.DatetimeIndex):
        ts = pd.Series(ts)
    lut = build_price_lut(price_cfg)
    months = ts.dt.month.to_numpy(dtype=int) - 1
    hours = ts.dt.hour.to_numpy(dtype=int)
    minutes = ts.dt.minute.to_numpy(dtype=int)
    seconds = ts.dt.second.to_numpy(dtype=int)
    slots = hours * 4 + minutes // 15
    prices = lut[months, slots].copy()
    irregular = ((minutes % 15) != 0) | (seconds != 0)
    if np.any(irregular):
        for i in np.where(irregular)[0]:
            t = ts.iloc[int(i)]
            prices[i] = price_by_hour(
                t.hour + t.minute / 60.0 + t.second / 3600.0,
                month=t.month,
                price_cfg=price_cfg,
            )
    return prices


def default_price_by_hour(timestamp) -> float:
    """默认分时电价（元/kWh）——统一委托 PRICE_PERIODS 单一事实来源。"""
    ts = pd.Timestamp(timestamp)
    return price_by_hour(ts.hour + ts.minute / 60.0, month=ts.month)


def _synthesize_ambient_temp(timestamp: pd.Series) -> pd.Series:
    """按「月度基准 + 日变化正弦」合成环境温度（℃）。"""
    month, hour = timestamp.dt.month, timestamp.dt.hour
    return (month.map(_MONTH_BASE_TEMP)
            + 3 * np.sin((hour - 6) * np.pi / 12)).round(1)


def _infer_dt_hours(timestamps: pd.Series, default: float = 0.25) -> float:
    """按排序后的正时间差中位数推算采样步长（小时），异常或单点时回退 default。"""
    if len(timestamps) < 2:
        return default
    diffs_s = timestamps.sort_values().diff().dt.total_seconds()
    pos_diffs = diffs_s[diffs_s > 0]
    if pos_diffs.empty:
        return default
    dt_h = float(pos_diffs.median()) / 3600.0
    if not np.isfinite(dt_h) or dt_h <= 0.0:
        return default
    return dt_h


def _clean_timeseries(
    df: pd.DataFrame, numeric_cols: list[str], interp_limit: int = 4
) -> pd.DataFrame:
    """按时间戳排序去重、强转数值列并对短缺口做线性插值。"""
    out = df.sort_values("timestamp").drop_duplicates(subset=["timestamp"], keep="last").reset_index(drop=True)
    for col in numeric_cols:
        if col in out.columns:
            ser = pd.to_numeric(out[col], errors="coerce")
            if ser.notna().sum() >= 2 and ser.isna().any():
                ser = ser.interpolate(method="linear", limit=interp_limit, limit_area="inside")
            out[col] = ser
    return out


def adapt_uploaded_data(raw_df: pd.DataFrame) -> pd.DataFrame:
    """把三种支持的上传格式统一为: timestamp, load_kw, price_yuan_per_kwh, ambient_temp_c。"""
    raw_df = raw_df.rename(columns={str(c).strip(): c for c in raw_df.columns})

    # ---- 1. 中国工业负荷：consumption(Wh/step) -> load_kw ----
    if "consumption" in raw_df.columns and "load_kw" not in raw_df.columns:
        result = pd.DataFrame()
        ts = pd.to_datetime(raw_df["timestamp"], utc=True, errors="coerce")
        valid = ts.notna()
        result["timestamp"] = ts[valid].dt.tz_convert("Asia/Shanghai").dt.tz_localize(None)
        result["load_kw"] = pd.to_numeric(raw_df.loc[valid, "consumption"], errors="coerce")
        result = _clean_timeseries(result, ["load_kw"])
        dt_h = _infer_dt_hours(result["timestamp"])
        result["load_kw"] = (result["load_kw"] / 1000.0 / dt_h).round(1)
        result["price_yuan_per_kwh"] = vectorized_default_prices(result["timestamp"])
        result["ambient_temp_c"] = _synthesize_ambient_temp(result["timestamp"])
        return result.reset_index(drop=True)

    # ---- 2. NREL ComStock：kWh/step -> kW（按 models_used 归一化到单栋建筑）----
    if "out.electricity.total.energy_consumption.kwh" in raw_df.columns:
        result = pd.DataFrame()
        ts = pd.to_datetime(raw_df["timestamp"], errors="coerce")
        valid = ts.notna()
        result["timestamp"] = ts[valid]
        raw_models = (
            raw_df.loc[valid, "models_used"]
            if "models_used" in raw_df.columns
            else pd.Series(1.0, index=result.index)
        )
        models = pd.to_numeric(raw_models, errors="coerce")
        if (models < 0).any() or models.isna().any():
            raise ValueError("NREL ComStock 数据中 models_used 含负值或非数值")
        models = models.replace(0, 1.0)
        energy = pd.to_numeric(raw_df.loc[valid, "out.electricity.total.energy_consumption.kwh"], errors="coerce")
        result["_energy_norm"] = energy / models
        result = _clean_timeseries(result, ["_energy_norm"])
        dt_h = _infer_dt_hours(result["timestamp"])
        result["load_kw"] = (result.pop("_energy_norm") / dt_h).round(1)
        result["price_yuan_per_kwh"] = vectorized_default_prices(result["timestamp"])
        result["ambient_temp_c"] = _synthesize_ambient_temp(result["timestamp"])
        return result.reset_index(drop=True)

    # ---- 3. 标准格式：列名归一化 + 清洗 + 按需补全 ----
    _lookup = {str(c).strip().lower(): c for c in raw_df.columns}
    _renames = {}
    for _target, _alias in UPLOAD_COL_ALIASES.items():
        if _target in raw_df.columns:
            continue
        for _a in _alias:
            if _a in _lookup:
                _renames[_lookup[_a]] = _target
                break
    result = raw_df.rename(columns=_renames).copy()
    if "timestamp" not in result.columns:
        return result

    result["timestamp"] = pd.to_datetime(result["timestamp"], errors="coerce")
    result = result.dropna(subset=["timestamp"]).reset_index(drop=True)
    numeric_cols = [c for c in UPLOAD_COL_ALIASES if c != "timestamp"]
    result = _clean_timeseries(result, numeric_cols)

    if "price_yuan_per_kwh" not in result.columns:
        result["price_yuan_per_kwh"] = vectorized_default_prices(result["timestamp"])
    if "ambient_temp_c" not in result.columns:
        result["ambient_temp_c"] = _synthesize_ambient_temp(result["timestamp"])
    return result


def synthesized_columns(raw_df: pd.DataFrame) -> list:
    """返回本次上传中被自动补全的列（用于向用户显式披露），中文可读名。"""
    cols = {str(c).strip().lower() for c in raw_df.columns}
    out = []
    if not ({"price", "price_yuan_per_kwh", "price_cny_per_kwh"} & cols):
        out.append("电价（广东工商业分时）")
    if not ({"temp", "temperature", "ambient_temp_c", "ambient_temp"} & cols):
        out.append("环境温度（季节模型）")
    return out


def validate_load_dataset(df: pd.DataFrame, *, expected_step_min: int = 15) -> dict:
    """数据集质量体检报告（供公开真数据 NREL ComStock / 园区 CSV 导入前门禁）。"""
    if df.empty or "timestamp" not in df.columns or "load_kw" not in df.columns:
        return {
            "ok": False,
            "rows": int(len(df)),
            "issues": ["缺少必需列 timestamp 或 load_kw，或数据集为空"],
        }
    ts = pd.to_datetime(df["timestamp"], errors="coerce")
    load = pd.to_numeric(df["load_kw"], errors="coerce")
    invalid_ts = int(ts.isna().sum())
    dup_ts = int(ts.dropna().duplicated().sum())
    missing_load = int(load.isna().sum())
    negative_load = int((load < 0).sum())
    zero_load = int((load == 0).sum())

    ts_sorted = ts.dropna().sort_values().drop_duplicates()
    diffs = ts_sorted.diff().dropna().dt.total_seconds() / 60.0
    median_step = float(diffs.median()) if len(diffs) else 0.0
    irregular_steps = int((np.abs(diffs - expected_step_min) > 1e-6).sum()) if len(diffs) else 0

    valid_load = load.dropna()
    spike_ratio = 0.0
    if len(valid_load) > 10:
        mu = float(valid_load.mean())
        sd = float(valid_load.std(ddof=0))
        if sd > 1e-9:
            spike_ratio = float((np.abs(valid_load - mu) > 3.0 * sd).mean())

    issues = []
    if invalid_ts > 0:
        issues.append(f"存在 {invalid_ts} 个非法时间戳")
    if dup_ts > 0:
        issues.append(f"存在 {dup_ts} 个重复时间戳")
    if missing_load > 0:
        issues.append(f"存在 {missing_load} 个缺失负荷值")
    if negative_load > 0:
        issues.append(f"存在 {negative_load} 个负负荷值")
    if median_step > 0 and abs(median_step - expected_step_min) > 1e-3:
        issues.append(f"中位采样步长为 {median_step:.1f} min，预期 {expected_step_min} min")

    negative_pv = 0
    if "pv_kw" in df.columns:
        pv_vals = pd.to_numeric(df["pv_kw"], errors="coerce")
        negative_pv = int((pv_vals < 0).sum())
        if negative_pv > 0:
            issues.append(f"存在 {negative_pv} 个负光伏出力值")

    return {
        "ok": len(issues) == 0,
        "rows": int(len(df)),
        "invalid_timestamps": invalid_ts,
        "duplicate_timestamps": dup_ts,
        "missing_load_ratio": round(missing_load / max(1, len(df)), 4),
        "negative_load_rows": negative_load,
        "negative_pv_rows": negative_pv,
        "has_pv_col": "pv_kw" in df.columns,
        "zero_load_rows": zero_load,
        "median_step_min": round(median_step, 2),
        "irregular_step_count": irregular_steps,
        "spike_3sigma_ratio": round(spike_ratio, 4),
        "issues": issues,
    }
