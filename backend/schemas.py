"""跨模块共享的 Pydantic 请求模型。"""
from __future__ import annotations

import math
import re
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, field_validator, model_validator


def validate_iso_day(v: Optional[str]) -> Optional[str]:
    """校验调度日为纯 YYYY-MM-DD 格式且为真实存在日期。"""
    if v is None:
        return None
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        raise ValueError(f"date 必须是 YYYY-MM-DD 格式的调度日，收到 {v!r}")
    try:
        datetime.strptime(v, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"date 不是有效日期: {v!r}") from exc
    return v


class ParamsReq(BaseModel):
    # Pydantic 字段校验（越界/非法组合在入口即拒，返回 422）
    @field_validator("soc_min")
    @classmethod
    def _v_soc_min(cls, v):
        if v is not None and not (5 <= v <= 60):
            raise ValueError("最低SOC应在 5-60 之间")
        return v

    @field_validator("soc_max")
    @classmethod
    def _v_soc_max(cls, v):
        if v is not None and not (40 <= v <= 100):
            raise ValueError("最高SOC应在 40-100 之间")
        return v

    @field_validator("rated_power")
    @classmethod
    def _v_power(cls, v):
        if v is not None and not (50 <= v <= 10000):
            raise ValueError("额定功率应在 50-10000 kW 之间")
        return v

    @field_validator("price_peak", "price_high", "price_flat", "price_valley")
    @classmethod
    def _v_price(cls, v):
        if v is not None and (not math.isfinite(v) or not (0 < v <= 20)):
            raise ValueError("电价应在 (0, 20] 元/kWh 之间")
        return v

    @field_validator("xgb_max_depth")
    @classmethod
    def _v_depth(cls, v):
        if v is not None and not (2 <= v <= 12):
            raise ValueError("XGBoost max_depth 应在 2-12 之间")
        return v

    @field_validator("xgb_lr")
    @classmethod
    def _v_lr(cls, v):
        if v is not None and (not math.isfinite(v) or not (0.0001 <= v <= 1)):
            raise ValueError("XGBoost 学习率应在 [0.0001, 1] 之间")
        return v

    @field_validator("xgb_n_est")
    @classmethod
    def _v_nest(cls, v):
        if v is not None and not (10 <= v <= 5000):
            raise ValueError("XGBoost 树数量应在 10-5000 之间")
        return v

    @field_validator("month_to_date_peak_kw")
    @classmethod
    def _v_mtd_peak(cls, v):
        if v is not None and (not math.isfinite(v) or v < 0):
            raise ValueError("本月已发生最大需量须为非负有限数")
        return v

    @model_validator(mode="after")
    def _v_soc_order(self):
        if self.soc_min is not None and self.soc_max is not None and self.soc_min >= self.soc_max:
            raise ValueError("最低SOC必须小于最高SOC")
        return self

    soc_min: Optional[int] = None
    soc_max: Optional[int] = None
    rated_power: Optional[int] = None
    price_peak: Optional[float] = None
    price_high: Optional[float] = None
    price_flat: Optional[float] = None
    price_valley: Optional[float] = None
    include_thermal: Optional[bool] = None
    include_degradation: Optional[bool] = None
    use_ml_forecast: Optional[bool] = None
    enable_dr: Optional[bool] = None
    orchestrator: Optional[Literal["LangGraph", "Python"]] = None
    xgb_max_depth: Optional[int] = None
    xgb_lr: Optional[float] = None
    xgb_n_est: Optional[int] = None
    xgb_temp_corr: Optional[bool] = None
    xgb_floor: Optional[bool] = None
    xgb_recursive: Optional[bool] = None
    optimize_demand_charge: Optional[bool] = None
    month_to_date_peak_kw: Optional[float] = None
    dr_settlement_mode: Optional[Literal["delta_power", "cbl"]] = None
    clear_cache: bool = False

