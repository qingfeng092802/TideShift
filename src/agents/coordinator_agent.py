"""
调度协调Agent（纯 Python 编排，核心逻辑统一委托 scheduling_pipeline）
"""
from dataclasses import dataclass, field
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

from src.agents.demand_response_agent import DemandResponseAgent, DRResponse, DRSignal
from src.agents.load_forecast_agent import ForecastResult, LoadForecastAgent
from src.agents.scheduling_pipeline import (
    DailyReport,
    build_visualization_payload,
    finalize_schedule_and_report,
    prepare_day_inputs,
    process_single_dr_event,
    sort_dr_signals,
)
from src.agents.storage_optimization_agent import ScheduleResult, StorageOptimizationAgent
from src.utils import trace
from src.utils.config import active_config
from src.utils.logger import get_logger

log = get_logger(__name__)

__all__ = ["SystemState", "DailyReport", "CoordinatorAgent"]


@dataclass
class SystemState:
    """系统状态（在各Agent间传递）"""
    date: str = ""
    historical_data: Optional[pd.DataFrame] = None
    price_profile: Optional[np.ndarray] = None
    ambient_temp_profile: Optional[np.ndarray] = None
    load_profile: Optional[np.ndarray] = None
    time_index: Optional[pd.DatetimeIndex] = None

    forecast_result: Optional[ForecastResult] = None
    base_schedule: Optional[ScheduleResult] = None
    dr_signals: List[DRSignal] = field(default_factory=list)
    dr_responses: List[DRResponse] = field(default_factory=list)
    final_schedule: Optional[ScheduleResult] = None

    current_soc: float = 0.5
    current_battery_temp: float = 25.0
    alerts: List[str] = field(default_factory=list)


class CoordinatorAgent:
    """调度协调Agent（纯 Python 编排，与 LangGraphCoordinator 共用 scheduling_pipeline）"""

    def __init__(self, config=None, xgb_params=None, *, xgb_floor: bool = True, xgb_recursive: bool = True):
        self.cfg = config or active_config()
        self.load_agent = LoadForecastAgent(
            self.cfg, xgb_params=xgb_params, apply_floor=xgb_floor, recursive=xgb_recursive
        )
        self.storage_agent = StorageOptimizationAgent(self.cfg)
        self.dr_agent = DemandResponseAgent(self.cfg)
        self.state = SystemState()

    def run_daily_scheduling(
        self,
        date: str,
        historical_data: pd.DataFrame,
        dr_signals: Optional[List[DRSignal]] = None,
        use_ml_forecast: bool = True,
        include_thermal: bool = True,
        include_degradation: bool = True,
        xgb_temp_corr: bool = True,
    ) -> DailyReport:
        """执行日调度全流程（预测 → MILP 调度 → 串联 DR → 汇总）。"""
        log.info(f"\n{'='*60}\n[调度协调Agent] 开始日调度：{date}\n{'='*60}")
        sorted_drs = sort_dr_signals(dr_signals)
        bat = self.cfg.battery
        init_soc = min(max(float(bat.soc_initial), bat.soc_min), bat.soc_max)
        if abs(init_soc - bat.soc_initial) > 1e-9:
            log.warning("soc_initial=%.2f 越界，已钳制到 [%.2f, %.2f] -> %.2f",
                        bat.soc_initial, bat.soc_min, bat.soc_max, init_soc)

        price, ambient, day_load, time_idx = prepare_day_inputs(historical_data, date, self.cfg)
        self.state = SystemState(
            date=date,
            historical_data=historical_data,
            price_profile=price,
            ambient_temp_profile=ambient,
            load_profile=day_load,
            time_index=time_idx,
            dr_signals=sorted_drs,
            current_soc=init_soc,
            current_battery_temp=float(ambient[0]),
        )

        # 阶段 1：负荷预测
        try:
            with trace.span("forecast", ml=use_ml_forecast):
                forecast = (
                    self.load_agent.predict(historical_data, date, apply_physical_correction=bool(xgb_temp_corr))
                    if use_ml_forecast
                    else self.load_agent.predict_simple(
                        historical_data, date, apply_physical_correction=bool(xgb_temp_corr)
                    )
                )
            self.state.forecast_result = forecast
            self.state.load_profile = forecast.forecast_load_kw
            if forecast.mape > 15:
                self.state.alerts.append(f"负荷预测偏差过大（MAPE={forecast.mape}%），建议增加实时修正频率")
            if getattr(forecast, "fallback_reason", ""):
                self.state.alerts.append(f"负荷预测已降级：{forecast.fallback_reason}")
        except Exception as e:
            log.warning(f"  [警告] 负荷预测失败({e})，使用历史均值替代")
            forecast = self.load_agent.predict_simple(historical_data, date)
            self.state.forecast_result = forecast
            self.state.load_profile = forecast.forecast_load_kw
            self.state.alerts.append(f"负荷预测异常，已降级为历史均值预测（{type(e).__name__}）：{str(e)[:120]}")

        # 阶段 2：储能优化调度
        with trace.span("milp_optimize"):
            base_schedule = self.storage_agent.optimize(
                price_profile=price,
                ambient_temp_profile=ambient,
                initial_soc=init_soc,
                include_thermal_constraint=include_thermal,
                include_degradation_cost=include_degradation,
            )
        self.state.base_schedule = base_schedule

        # 阶段 3：需求响应（按时间有序串联，每步实时重放最新 SOC/温度）
        final_power = base_schedule.net_power_kw.copy()
        load_for_dr = (
            self.state.load_profile
            if self.state.load_profile is not None
            else np.full(bat.num_steps, float(self.cfg.load.base_load_kw), dtype=float)
        )
        for sig in sorted_drs:
            resp = process_single_dr_event(
                dr_signal=sig,
                final_power=final_power,
                ambient_temp_profile=ambient,
                load_profile=load_for_dr,
                time_index=time_idx,
                cfg=self.cfg,
                dr_agent=self.dr_agent,
                historical_data=historical_data,
            )
            self.state.dr_responses.append(resp)
            if resp.accepted:
                final_power = resp.adjusted_power_kw
                log.info(
                    f"    ✓ 接受响应，补贴{resp.subsidy_revenue_yuan:.2f}元，实际响应{resp.response_power_kw:.0f}kW"
                )
            else:
                log.warning(f"    ✗ 拒绝响应：{resp.reason}")

        # 阶段 4：统一汇总（SOC 裁剪 + 补贴联动扣减 + 精确衰减 + 告警分级）
        final_schedule, report = finalize_schedule_and_report(
            date=date,
            cfg=self.cfg,
            base_schedule=base_schedule,
            final_power=final_power,
            price_profile=price,
            ambient_temp_profile=ambient,
            load_profile=self.state.load_profile,
            time_index=time_idx,
            dr_signals=sorted_drs,
            dr_responses=self.state.dr_responses,
            forecast_mape=forecast.mape if forecast else 0.0,
            alerts=self.state.alerts,
            solver_status_label="Final_DR_Adjusted",
        )
        self.state.final_schedule = final_schedule
        self.state.alerts = list(report.alerts)
        return report

    def _generate_price_profile(self, date: str) -> np.ndarray:
        """生成典型日电价曲线"""
        from src.data.data_generator import generate_price_profile

        n = self.cfg.battery.num_steps
        freq_min = max(1, int(round(self.cfg.battery.time_step_hours * 60)))
        time_idx = pd.date_range(start=date, periods=n, freq=f"{freq_min}min")
        return generate_price_profile(time_idx)

    def get_visualization_data(self) -> Dict:
        """获取可视化数据（与 LangGraphCoordinator 完全同构）"""
        if (
            self.state.final_schedule is None
            or self.state.base_schedule is None
            or self.state.price_profile is None
            or self.state.ambient_temp_profile is None
            or self.state.load_profile is None
        ):
            return {}
        return build_visualization_payload(
            time_index=self.state.time_index,
            price_profile=self.state.price_profile,
            load_profile=self.state.load_profile,
            forecast_result=self.state.forecast_result,
            base_schedule=self.state.base_schedule,
            final_schedule=self.state.final_schedule,
            ambient_temp_profile=self.state.ambient_temp_profile,
            dr_responses=self.state.dr_responses,
            feature_importance=self.load_agent.get_feature_importance(),
        )
