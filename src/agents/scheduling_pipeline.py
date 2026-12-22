"""调度流水线共享核心（单一事实来源，供 CoordinatorAgent 与 LangGraphCoordinator 复用）。

消除双编排器之间的逻辑分叉：
- 数据读取与校验（排序、检查重复/长度、配置默认值）；
- DR 事件按时间排序、每次以最新 final_power 实时重放 SOC/温度状态；
- 最终 SOC 物理裁剪、补贴联动扣减、精确衰减核算与告警分级（含 temp_critical）。
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from src.agents.demand_response_agent import DemandResponseAgent, DRResponse, DRSignal
from src.agents.storage_optimization_agent import ScheduleResult
from src.models.battery_degradation_model import BatteryDegradationModel
from src.models.battery_thermal_model import BatteryThermalModel
from src.utils.config import SystemConfig
from src.utils.logger import get_logger

log = get_logger(__name__)


@dataclass
class DailyReport:
    """日能效报表"""
    date: str
    arbitrage_revenue_yuan: float
    dr_subsidy_yuan: float
    degradation_cost_yuan: float
    net_revenue_yuan: float
    charge_energy_kwh: float
    discharge_energy_kwh: float
    max_battery_temp_c: float
    equivalent_cycles: float
    forecast_mape: float
    dr_events_count: int
    alerts: List[str]
    explanation: str = ""
    explanation_source: str = "none"   # llm / rule / none
    demand_charge_delta_yuan: float = 0.0
    dr_penalty_yuan: float = 0.0

    def to_dict(self) -> dict:
        return {
            "日期": self.date,
            "峰谷套利收益(元)": round(self.arbitrage_revenue_yuan, 2),
            "需求响应补贴(元)": round(self.dr_subsidy_yuan, 2),
            "电池衰减成本(元)": round(self.degradation_cost_yuan, 2),
            "净收益(元)": round(self.net_revenue_yuan, 2),
            "充电量(kWh)": round(self.charge_energy_kwh, 1),
            "放电量(kWh)": round(self.discharge_energy_kwh, 1),
            "最高电池温度(℃)": round(self.max_battery_temp_c, 1),
            "等效循环次数": round(self.equivalent_cycles, 4),
            "负荷预测MAPE(%)": round(self.forecast_mape, 2),
            "DR响应次数": self.dr_events_count,
            "告警信息": "; ".join(self.alerts) if self.alerts else "无",
        }


def prepare_day_inputs(
    historical_data: pd.DataFrame,
    date: str,
    cfg: SystemConfig,
) -> Tuple[np.ndarray, np.ndarray, Optional[np.ndarray], pd.DatetimeIndex]:
    """提取并校验指定调度日的 (price, ambient, load, time_index)。"""
    n = cfg.battery.num_steps
    target_date = pd.to_datetime(date).date()
    day_data = (
        historical_data[historical_data["timestamp"].dt.date == target_date]
        .sort_values("timestamp")
        .reset_index(drop=True)
    )
    if len(day_data) == 0:
        from src.data.data_generator import generate_price_profile

        freq_min = max(1, int(round(cfg.battery.time_step_hours * 60)))
        tidx = pd.date_range(start=date, periods=n, freq=f"{freq_min}min")
        price_profile = np.asarray(generate_price_profile(tidx), dtype=float)
        ambient_temp_profile = np.full(n, float(cfg.ambient_temp_c), dtype=float)
        return price_profile, ambient_temp_profile, None, tidx

    if day_data["timestamp"].duplicated().any():
        raise ValueError(f"调度日 {date} 存在重复时间戳，无法构建调度模型")
    if len(day_data) != n:
        raise ValueError(f"调度日 {date} 数据点数量为 {len(day_data)}，预期 {n}（请检查数据完整性）")

    price_profile = day_data["price_yuan_per_kwh"].to_numpy(dtype=float)
    ambient_temp_profile = day_data["ambient_temp_c"].to_numpy(dtype=float)
    load_profile = day_data["load_kw"].to_numpy(dtype=float)
    time_index = pd.DatetimeIndex(pd.to_datetime(day_data["timestamp"]))
    return price_profile, ambient_temp_profile, load_profile, time_index


def sort_dr_signals(dr_signals: Optional[Sequence[DRSignal]]) -> List[DRSignal]:
    """按 (start_time, end_time) 稳定排序并深拷贝，避免调用方对象被原地修改。"""
    if not dr_signals:
        return []
    return sorted(
        (copy.deepcopy(s) for s in dr_signals),
        key=lambda s: (pd.to_datetime(s.start_time), pd.to_datetime(s.end_time)),
    )


def _replay_soc_and_temp(
    power_kw: np.ndarray,
    ambient_temp_profile: np.ndarray,
    cfg: SystemConfig,
) -> Tuple[np.ndarray, np.ndarray]:
    """按当前功率曲线从 t=0 重放 (soc[0..n], temp[0..n-1])，供串联 DR 读取最新状态。"""
    bat = cfg.battery
    dt = bat.time_step_hours
    cap = bat.rated_capacity_kwh
    eta_c = bat.charge_efficiency
    eta_d = bat.discharge_efficiency
    n = len(power_kw)
    soc = np.zeros(n + 1, dtype=float)
    soc[0] = float(bat.soc_initial)
    for i in range(n):
        p = float(power_kw[i])
        if p < 0.0:
            soc[i + 1] = soc[i] + (-p) * dt * eta_c / cap
        else:
            soc[i + 1] = soc[i] - p * dt / (eta_d * cap)
        soc[i + 1] = float(np.clip(soc[i + 1], bat.soc_min, bat.soc_max))

    thermal = BatteryThermalModel(bat)
    t_res = thermal.simulate_full_day(
        power_kw,
        ambient_temp_profile,
        initial_temp=float(ambient_temp_profile[0]),
        initial_soc=float(bat.soc_initial),
    )
    return soc, t_res["temperature_c"]


def process_single_dr_event(
    *,
    dr_signal: DRSignal,
    final_power: np.ndarray,
    ambient_temp_profile: np.ndarray,
    load_profile: np.ndarray,
    time_index: pd.DatetimeIndex,
    cfg: SystemConfig,
    dr_agent: Optional[DemandResponseAgent] = None,
    historical_data: Optional[pd.DataFrame] = None,
) -> DRResponse:
    """用**当前最新 final_power** 重放温/SOC 后处理单个 DR 事件。"""
    sig = copy.deepcopy(dr_signal)
    agent = dr_agent or DemandResponseAgent(cfg)
    tidx = pd.DatetimeIndex(pd.to_datetime(time_index))
    soc_traj, temp_traj = _replay_soc_and_temp(final_power, ambient_temp_profile, cfg)

    start_dt = pd.to_datetime(sig.start_time)
    mask = tidx >= start_dt
    if mask.any():
        start_idx = int(np.argmax(mask))
        init_temp = float(temp_traj[start_idx]) if start_idx < len(temp_traj) else float(ambient_temp_profile[0])
        init_soc = float(soc_traj[start_idx]) if start_idx < len(soc_traj) else float(cfg.battery.soc_initial)
    else:
        init_temp = float(ambient_temp_profile[0])
        init_soc = float(cfg.battery.soc_initial)

    return agent.evaluate_and_respond(
        dr_signal=sig,
        base_schedule_power=final_power,
        current_soc=init_soc,
        current_battery_temp=init_temp,
        ambient_temp_profile=ambient_temp_profile,
        load_profile=load_profile,
        time_index=tidx,
        historical_data=historical_data,
    )


def finalize_schedule_and_report(
    *,
    date: str,
    cfg: SystemConfig,
    base_schedule: ScheduleResult,
    final_power: np.ndarray,
    price_profile: np.ndarray,
    ambient_temp_profile: np.ndarray,
    load_profile: Optional[np.ndarray],
    time_index: pd.DatetimeIndex,
    dr_signals: Sequence[DRSignal],
    dr_responses: Sequence[DRResponse],
    forecast_mape: float,
    alerts: Sequence[str],
    solver_status_label: str,
) -> Tuple[ScheduleResult, DailyReport]:
    """执行 SOC 物理裁剪、DR 补贴联动扣减、热/衰减重算与报表装配。"""
    bat = cfg.battery
    dt = bat.time_step_hours
    cap = bat.rated_capacity_kwh
    eta_c = bat.charge_efficiency
    eta_d = bat.discharge_efficiency
    raw_power = np.asarray(final_power, dtype=float).copy()
    clipped_power = raw_power.copy()

    soc = float(bat.soc_initial)
    soc_violation_steps = 0
    clipped_energy_kwh = 0.0
    for i in range(len(clipped_power)):
        power = float(clipped_power[i])
        if power > 0.0:
            max_discharge = (soc - bat.soc_min) * cap / dt * eta_d
            new_power = min(power, max(0.0, max_discharge))
            clipped_energy_kwh += abs(power - new_power) * dt
            clipped_power[i] = new_power
            soc -= new_power * dt / (eta_d * cap)
        elif power < 0.0:
            max_charge = (bat.soc_max - soc) * cap / dt / eta_c
            new_power = max(power, -max(0.0, max_charge))
            clipped_energy_kwh += abs(power - new_power) * dt
            clipped_power[i] = new_power
            soc += (-new_power) * dt * eta_c / cap
        if soc > bat.soc_max + 1e-6 or soc < bat.soc_min - 1e-6:
            soc_violation_steps += 1
        soc = float(np.clip(soc, bat.soc_min, bat.soc_max))

    # 若发生 SOC 裁剪，按真实执行差分重新核算各被接受 DR 事件的补贴（防止未放电照领补贴）
    tidx = pd.DatetimeIndex(pd.to_datetime(time_index))
    total_dr_subsidy = 0.0
    dr_count = 0
    # 回放裁剪前串联基准以计算每个被接受事件实际存活的增量
    running_raw = np.asarray(base_schedule.net_power_kw, dtype=float).copy()
    for sig, resp in zip(dr_signals, dr_responses, strict=False):
        if not resp.accepted:
            continue
        dr_count += 1
        if clipped_energy_kwh > 1e-6:
            mask = (tidx >= pd.to_datetime(sig.start_time)) & (tidx < pd.to_datetime(sig.end_time))
            idxs = np.where(mask)[0]
            if len(idxs):
                is_valley = sig.dr_type == "valley_filling"
                planned_delta = (
                    (running_raw[idxs] - resp.adjusted_power_kw[idxs])
                    if is_valley
                    else (resp.adjusted_power_kw[idxs] - running_raw[idxs])
                )
                actual_delta = (
                    (running_raw[idxs] - clipped_power[idxs])
                    if is_valley
                    else (clipped_power[idxs] - running_raw[idxs])
                )
                eff_kw = np.minimum(np.maximum(0.0, planned_delta), np.maximum(0.0, actual_delta))
                total_dr_subsidy += float(np.sum(eff_kw) * dt * sig.subsidy_per_kwh)
            running_raw = np.asarray(resp.adjusted_power_kw, dtype=float).copy()
        else:
            total_dr_subsidy += float(resp.subsidy_revenue_yuan)

    charge_power = np.where(clipped_power < 0.0, -clipped_power, 0.0)
    discharge_power = np.where(clipped_power > 0.0, clipped_power, 0.0)
    charge_energy = float(np.sum(charge_power) * dt)
    discharge_energy = float(np.sum(discharge_power) * dt)
    arbitrage_rev = float(np.sum(clipped_power * price_profile * dt))

    thermal_model = BatteryThermalModel(bat)
    thermal_result = thermal_model.simulate_full_day(
        clipped_power,
        ambient_temp_profile,
        initial_temp=float(ambient_temp_profile[0]),
        initial_soc=float(bat.soc_initial),
    )
    deg_model = BatteryDegradationModel(bat)
    deg_result = deg_model.compute_degradation_from_power(
        clipped_power, initial_soc=float(bat.soc_initial), time_step_hours=dt
    )
    max_temp = float(thermal_result["max_temperature_c"])
    deg_cost = float(deg_result.degradation_cost_yuan)
    total_dr_penalty = float(sum(float(getattr(r, "penalty_yuan", 0.0)) for r in dr_responses if r.accepted))
    demand_delta = float(getattr(base_schedule, "demand_charge_delta_yuan", 0.0))
    net_revenue = arbitrage_rev + total_dr_subsidy - total_dr_penalty - deg_cost - demand_delta

    all_alerts = list(alerts)
    if max_temp >= bat.temp_critical:
        msg = f"电池温度达到危险阈值（{max_temp:.1f}℃ ≥ {bat.temp_critical:.0f}℃），需立即硬停机"
        if msg not in all_alerts:
            all_alerts.append(msg)
    elif max_temp > bat.temp_normal_max:
        msg = f"电池温度超过正常上限（{max_temp:.1f}℃），已触发降额"
        if not any("超过正常上限" in a for a in all_alerts):
            all_alerts.append(msg)
    if clipped_energy_kwh > 1e-3:
        all_alerts.append(f"DR 后 SOC 物理裁剪共钳制 {clipped_energy_kwh:.2f} kWh，已按实发量重算补贴")

    grid_peak = (
        float(np.max(np.asarray(load_profile, dtype=float) - clipped_power))
        if load_profile is not None and len(load_profile) == len(clipped_power)
        else 0.0
    )

    final_schedule = ScheduleResult(
        charge_power_kw=charge_power,
        discharge_power_kw=discharge_power,
        net_power_kw=clipped_power,
        soc=deg_result.soc_trajectory,
        battery_temp_c=thermal_result["temperature_c"],
        arbitrage_revenue_yuan=round(arbitrage_rev, 2),
        degradation_cost_yuan=round(deg_cost, 2),
        net_revenue_yuan=round(net_revenue, 2),
        charge_energy_kwh=round(charge_energy, 2),
        discharge_energy_kwh=round(discharge_energy, 2),
        max_battery_temp_c=round(max_temp, 2),
        equivalent_cycles=round(float(deg_result.equivalent_cycles), 4),
        solver_status=solver_status_label,
        terminal_soc=round(float(soc), 4),
        energy_balance_error_kwh=round(float(clipped_energy_kwh), 4),
        dr_revenue_yuan=round(total_dr_subsidy, 2),
        soc_violation_steps=int(soc_violation_steps),
        degradation_in_objective_yuan=base_schedule.degradation_in_objective_yuan,
        time_limit_hit=base_schedule.time_limit_hit,
        mip_gap_pct=base_schedule.mip_gap_pct,
        grid_peak_kw=round(grid_peak, 2),
        demand_cap_kw=base_schedule.demand_cap_kw,
    )

    report = DailyReport(
        date=date,
        arbitrage_revenue_yuan=arbitrage_rev,
        dr_subsidy_yuan=total_dr_subsidy,
        degradation_cost_yuan=deg_cost,
        net_revenue_yuan=net_revenue,
        charge_energy_kwh=charge_energy,
        discharge_energy_kwh=discharge_energy,
        max_battery_temp_c=max_temp,
        equivalent_cycles=float(deg_result.equivalent_cycles),
        forecast_mape=float(forecast_mape),
        dr_events_count=dr_count,
        alerts=all_alerts,
        demand_charge_delta_yuan=demand_delta,
        dr_penalty_yuan=total_dr_penalty,
    )
    return final_schedule, report


def build_visualization_payload(
    *,
    time_index,
    price_profile: np.ndarray,
    load_profile: np.ndarray,
    forecast_result,
    base_schedule: ScheduleResult,
    final_schedule: ScheduleResult,
    ambient_temp_profile: np.ndarray,
    dr_responses: Sequence[DRResponse],
    feature_importance: Dict,
    explanation: str = "",
    explanation_source: str = "none",
) -> Dict:
    """统一组装 Web 看板可视化字典（双编排完全同构）。"""
    return {
        "time_index": time_index,
        "price": price_profile,
        "load_forecast": load_profile,
        "load_actual": forecast_result.actual_load_kw if forecast_result else None,
        "charge_power": final_schedule.charge_power_kw,
        "discharge_power": final_schedule.discharge_power_kw,
        "net_power": final_schedule.net_power_kw,
        "soc": final_schedule.soc,
        "battery_temp": final_schedule.battery_temp_c,
        "ambient_temp": ambient_temp_profile,
        "base_schedule": base_schedule,
        "final_schedule": final_schedule,
        "dr_responses": list(dr_responses),
        "feature_importance": feature_importance,
        "forecast_mape_raw": (
            forecast_result.mape_without_correction if forecast_result else 0.0
        ),
        "explanation": explanation,
        "explanation_source": explanation_source,
    }
