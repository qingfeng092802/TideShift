"""
需求响应Agent

功能：接收电网削峰/填谷需求响应（DR）信号，动态调整充放电策略
在满足电网要求的同时最大化补贴收益，同时保证电池安全

三重校验：
1. 热安全校验：从 DR 起点仿真至日末（含热惯性过冲），支持削峰/填谷方向与二分降额复核
2. 用能底线校验：削峰按真实净负荷（load - base_power）校验工艺最低负荷
3. 收益校验：以与 MILP 目标函数完全同源的精确分段积分衰减模型做轨迹差分
"""
import copy
import math
from dataclasses import dataclass
from typing import Any, Dict, Optional

import numpy as np
import pandas as pd

from src.models.battery_degradation_model import BatteryDegradationModel
from src.models.battery_thermal_model import BatteryThermalModel
from src.models.dr_cbl import compute_cbl, settle_dr_cbl
from src.utils.config import active_config
from src.utils.logger import get_logger

log = get_logger(__name__)

_VALID_DR_TYPES = ("peak_shaving", "valley_filling", "reserve")


@dataclass
class DRSignal:
    """需求响应信号"""
    start_time: str                  # 开始时间 "YYYY-MM-DD HH:MM"
    end_time: str                    # 结束时间
    target_reduction_kw: float       # 目标削减/填谷功率 kW
    subsidy_per_kwh: float           # 补贴单价 元/kWh
    dr_type: str = "peak_shaving"    # 类型：peak_shaving削峰 / valley_filling填谷 / reserve备用
    settlement_mode: str = "delta_power"  # "delta_power" | "cbl"
    penalty_per_kwh: float = 0.0     # CBL 欠发考核罚金单价（元/kWh）


@dataclass
class DRResponse:
    """需求响应结果"""
    accepted: bool                   # 是否接受响应
    reason: str                      # 决策原因
    adjusted_power_kw: np.ndarray    # 调整后的充放电功率（正放电，负充电）
    response_power_kw: float         # 实际响应功率 kW（统一为正值幅度）
    response_energy_kwh: float       # 实际响应电量 kWh（统一为正值幅度）
    subsidy_revenue_yuan: float      # 补贴收益 元
    degradation_cost_yuan: float     # 额外衰减成本 元
    net_dr_revenue_yuan: float       # DR净收益 元
    max_temp_during_dr_c: float      # DR期间最高温度
    feasibility_check: Dict          # 可行性校验结果
    penalty_yuan: float = 0.0        # CBL 欠发考核罚金 元
    delivery_ratio: float = 0.0      # CBL 履约达标率
    cbl_kw: Optional[np.ndarray] = None  # CBL 基线曲线（仅 cbl 模式）


class DemandResponseAgent:
    """需求响应Agent"""

    def __init__(self, config=None):
        self.cfg = config or active_config()
        self.battery_cfg = self.cfg.battery
        self.thermal_model = BatteryThermalModel(self.battery_cfg)
        self.degradation_model = BatteryDegradationModel(self.battery_cfg)

    @staticmethod
    def _reject(
        reason: str,
        base_power: np.ndarray,
        max_temp: float,
        feasibility: Dict,
    ) -> DRResponse:
        return DRResponse(
            accepted=False,
            reason=reason,
            adjusted_power_kw=base_power.copy(),
            response_power_kw=0.0,
            response_energy_kwh=0.0,
            subsidy_revenue_yuan=0.0,
            degradation_cost_yuan=0.0,
            net_dr_revenue_yuan=0.0,
            max_temp_during_dr_c=round(float(max_temp), 1),
            feasibility_check=feasibility,
        )

    def _compute_soc_power_limit(
        self,
        dr_indices: np.ndarray,
        base_power: np.ndarray,
        current_soc: float,
        dr_type: str,
    ) -> Dict:
        """从 DR 起点推演至日末，闭式计算不导致后续任一步 SOC 越界的最大额外响应功率。"""
        cfg = self.battery_cfg
        dt = cfg.time_step_hours
        cap = cfg.rated_capacity_kwh
        eta_c = cfg.charge_efficiency
        eta_d = cfg.discharge_efficiency
        soc_min, soc_max = cfg.soc_min, cfg.soc_max
        pmax = cfg.rated_power_kw

        start_idx = int(dr_indices[0])
        dr_set = set(dr_indices.tolist())
        is_valley = dr_type == "valley_filling"

        soc = float(current_soc)
        dr_steps_seen = 0
        max_extra = pmax
        base_discharge_during_dr = 0.0

        for i in range(start_idx, len(base_power)):
            bp = float(base_power[i])
            if i in dr_set:
                dr_steps_seen += 1
                if bp > 0:
                    base_discharge_during_dr += bp * dt
                # 功率上限限制当前步额外增量
                headroom_p = (pmax + bp) if is_valley else (pmax - bp)
                max_extra = min(max_extra, max(0.0, headroom_p))
            if bp < 0:
                soc += (-bp) * dt * eta_c / cap
            else:
                soc -= bp * dt / (eta_d * cap)

            if dr_steps_seen > 0:
                if is_valley:
                    margin_soc = max(0.0, soc_max - soc)
                    limit_p = margin_soc * cap / (dr_steps_seen * dt * eta_c)
                else:
                    margin_soc = max(0.0, soc - soc_min)
                    limit_p = margin_soc * cap * eta_d / (dr_steps_seen * dt)
                max_extra = min(max_extra, max(0.0, limit_p))

        avail_kwh = (
            max(0.0, (soc_max - current_soc) * cap)
            if is_valley
            else max(0.0, (current_soc - soc_min) * cap - base_discharge_during_dr / eta_d)
        )
        return {
            "current_soc": round(float(current_soc), 3),
            "base_discharge_during_dr_kwh": round(base_discharge_during_dr, 1),
            "available_energy_kwh": round(avail_kwh, 1),
            "max_soc_power_kw": round(float(max(0.0, max_extra)), 1),
            "feasible": bool(max_extra >= self._min_response_kw()),
        }

    def _min_response_kw(self) -> float:
        return float(self.cfg.price.dr_min_response_kw)

    def _simulate_from(
        self,
        start_idx: int,
        power_profile: np.ndarray,
        current_soc: float,
        current_temp: float,
        ambient_temp: np.ndarray,
        base_temp_profile: Optional[np.ndarray] = None,
        return_final_temp: bool = False,
    ):
        """从 ``start_idx`` 向前仿真电池温度至日末，覆盖热惯性过冲。

        保持返回 ``temp_profile`` 长度为 ``n`` 以兼容外部调用约定；
        ``return_final_temp=True`` 时额外返回末步执行完成后的电池温度。
        """
        dt = self.battery_cfg.time_step_hours
        cap = self.battery_cfg.rated_capacity_kwh
        eta_c = self.battery_cfg.charge_efficiency
        eta_d = self.battery_cfg.discharge_efficiency
        n = len(power_profile)

        temp_profile = (
            np.asarray(base_temp_profile, dtype=float).copy()
            if base_temp_profile is not None and len(base_temp_profile) == n
            else np.full(n, float(current_temp), dtype=float)
        )
        self.thermal_model.reset(float(current_temp))
        soc = float(current_soc)
        for i in range(start_idx, n):
            temp_profile[i] = self.thermal_model.state.temperature_c
            p = float(power_profile[i])
            self.thermal_model.step(p, float(ambient_temp[i]), dt, soc)
            if p < 0:
                soc += (-p) * dt * eta_c / cap
            else:
                soc -= p * dt / (eta_d * cap)
            soc = float(np.clip(soc, 0.0, 1.0))
        final_temp = float(self.thermal_model.state.temperature_c)
        if return_final_temp:
            return temp_profile, final_temp
        return temp_profile

    def _apply_dr_power(
        self,
        base_power: np.ndarray,
        dr_indices: np.ndarray,
        extra_kw: float,
        dr_type: str,
    ) -> np.ndarray:
        adjusted = base_power.copy()
        pmax = self.battery_cfg.rated_power_kw
        if dr_type == "valley_filling":
            adjusted[dr_indices] = np.maximum(adjusted[dr_indices] - extra_kw, -pmax)
        else:
            adjusted[dr_indices] = np.minimum(adjusted[dr_indices] + extra_kw, pmax)
        return adjusted

    def evaluate_and_respond(
        self,
        dr_signal: DRSignal,
        base_schedule_power: np.ndarray,
        current_soc: float,
        current_battery_temp: float,
        ambient_temp_profile: np.ndarray,
        load_profile: np.ndarray,
        time_index: pd.DatetimeIndex,
        historical_data: Optional[pd.DataFrame] = None,
    ) -> DRResponse:
        """评估并响应需求响应信号（三重校验：热安全 → 用能底线 → SOC/功率 → 收益）。"""
        dr_signal = copy.deepcopy(dr_signal)
        if dr_signal.dr_type not in _VALID_DR_TYPES:
            return self._reject(
                f"未知 DR 类型：{dr_signal.dr_type}", base_schedule_power,
                current_battery_temp, {"error": "非法dr_type"},
            )
        if not math.isfinite(dr_signal.target_reduction_kw) or dr_signal.target_reduction_kw <= 0:
            return self._reject(
                f"DR 目标功率须为正有限数（收到 {dr_signal.target_reduction_kw}）",
                base_schedule_power, current_battery_temp, {"error": "非法目标功率"},
            )
        if not math.isfinite(dr_signal.subsidy_per_kwh) or dr_signal.subsidy_per_kwh < 0:
            return self._reject(
                f"DR 补贴单价须为非负有限数（收到 {dr_signal.subsidy_per_kwh}）",
                base_schedule_power, current_battery_temp, {"error": "非法补贴单价"},
            )

        base_arr = np.asarray(base_schedule_power, dtype=float)
        amb_arr = np.asarray(ambient_temp_profile, dtype=float)
        load_arr = np.asarray(load_profile, dtype=float)
        if not (len(base_arr) == len(amb_arr) == len(load_arr) == len(time_index)):
            raise ValueError(
                f"DR 输入长度不一致：base={len(base_arr)}, amb={len(amb_arr)}, "
                f"load={len(load_arr)}, time={len(time_index)}"
            )
        if not (np.isfinite(base_arr).all() and np.isfinite(amb_arr).all() and np.isfinite(load_arr).all()):
            raise ValueError("DR 输入数组含 NaN/Inf")

        # 1. 解析并校验 DR 时段（兼容 tz-aware / naive 一致性）
        tidx = pd.DatetimeIndex(pd.to_datetime(time_index))
        start_dt = pd.to_datetime(dr_signal.start_time)
        end_dt = pd.to_datetime(dr_signal.end_time)
        if (tidx.tz is not None) != (start_dt.tzinfo is not None):
            raise ValueError("DR 信号时间与 time_index 时区属性不一致")
        if start_dt >= end_dt:
            return self._reject(
                "DR 开始时间必须早于结束时间", base_arr,
                current_battery_temp, {"error": "时段顺序非法"},
            )

        dr_mask = (tidx >= start_dt) & (tidx < end_dt)
        dr_indices = np.where(dr_mask)[0]
        if len(dr_indices) == 0:
            return self._reject(
                "DR时段不在调度范围内", base_arr,
                current_battery_temp, {"error": "时段不匹配"},
            )

        feasibility: Dict = {}
        is_valley = dr_signal.dr_type == "valley_filling"

        # 2. 热安全校验（含窗口后热惯性过冲 + 二分安全降额复核）
        thermal_check = self._check_thermal_safety(
            dr_indices, base_arr, current_soc,
            current_battery_temp, amb_arr,
            dr_signal.target_reduction_kw,
            dr_type=dr_signal.dr_type,
        )
        feasibility["thermal_safety"] = thermal_check

        min_kw = self._min_response_kw()
        if not thermal_check["safe"]:
            safe_power = float(thermal_check["max_safe_power"])
            if safe_power >= min_kw:
                original_target = dr_signal.target_reduction_kw
                dr_signal.target_reduction_kw = safe_power
                feasibility["thermal_safety"]["note"] = (
                    f"目标功率{original_target:.0f}kW会导致超温，自动降额至{safe_power:.0f}kW"
                )
                log.info(f"    [热安全] 自动降额：{original_target:.0f}kW → {safe_power:.0f}kW")
            else:
                return self._reject(
                    f"热安全校验失败：预计温度{thermal_check['estimated_max_temp']:.1f}℃超过阈值，且安全响应功率不足",
                    base_arr, thermal_check["estimated_max_temp"], feasibility,
                )

        # 3. 用能底线校验（削峰按真实净负荷 load - base_power）
        energy_check = self._check_energy_floor(
            dr_indices, base_arr, load_arr,
            dr_signal.target_reduction_kw,
            dr_type=dr_signal.dr_type,
        )
        feasibility["energy_floor"] = energy_check

        if not energy_check["feasible"]:
            adjusted_target = float(energy_check["max_feasible_reduction"])
            if adjusted_target < min_kw:
                return self._reject(
                    f"用能底线校验失败：净负荷将跌破工艺最低负荷 {energy_check['min_process_load']:.0f}kW",
                    base_arr, thermal_check["estimated_max_temp"], feasibility,
                )
            dr_signal.target_reduction_kw = adjusted_target
            feasibility["energy_floor"]["note"] = f"目标削减功率过高，调整为{adjusted_target:.0f}kW"

        # 4. SOC 与功率约束校验（从 DR 起点推演至日末，确保无后续越界）
        soc_check = self._compute_soc_power_limit(dr_indices, base_arr, current_soc, dr_signal.dr_type)
        feasibility["soc_constraint"] = soc_check

        pmax = float(self.battery_cfg.rated_power_kw)
        max_soc_power = float(soc_check["max_soc_power_kw"])
        max_response_power = min(
            float(thermal_check["max_safe_power"]),
            float(dr_signal.target_reduction_kw),
            pmax,
            max_soc_power,
        )
        feasibility["power_constraint"] = {
            "rated_power_kw": pmax,
            "requested_kw": round(float(dr_signal.target_reduction_kw), 1),
            "feasible_kw": round(float(max(0.0, max_response_power)), 1),
            "feasible": bool(max_response_power >= min_kw),
        }

        if max_response_power < min_kw:
            dr_powers = base_arr[dr_indices]
            if is_valley:
                raw_headroom = float(np.min(pmax + dr_powers))
            else:
                raw_headroom = float(np.min(pmax - dr_powers))
            if raw_headroom < min_kw:
                msg = (
                    f"功率裕度不足：基础调度已占用额定功率，"
                    f"剩余可响应功率 {max(0.0, raw_headroom):.0f}kW 低于最小阈值"
                )
            else:
                msg = f"SOC不足：当前SOC={current_soc:.1%}，可用能量不足以支持有效响应"
            return self._reject(msg, base_arr, current_battery_temp, feasibility)

        # 5. 生成调整后的功率曲线
        adjusted_power = self._apply_dr_power(base_arr, dr_indices, max_response_power, dr_signal.dr_type)

        # 6. 用实际执行功率重新核验温度（纳入末步结束温度，修复“降额后仍报降额前温度”）
        final_temp_profile, end_temp = self._simulate_from(
            int(dr_indices[0]), adjusted_power, current_soc, current_battery_temp, amb_arr,
            return_final_temp=True,
        )
        dr_temps = final_temp_profile[dr_indices]
        max_temp_dr = float(np.max(dr_temps)) if len(dr_temps) > 0 else float(current_battery_temp)
        post_max_temp = max(float(np.max(final_temp_profile[int(dr_indices[0]):])), end_temp)
        thermal_check["final_max_temp"] = round(post_max_temp, 1)
        thermal_check["window_max_temp"] = round(max_temp_dr, 1)

        # 7. 收益校验（默认增量功率口径；settlement_mode="cbl" 时走严格因果 CBL 基线结算）
        cbl_curve: Optional[np.ndarray] = None
        revenue_check: Dict[str, Any]
        if dr_signal.settlement_mode == "cbl" and historical_data is not None:
            price_cfg = self.cfg.price
            cbl_res = compute_cbl(
                historical_data=historical_data,
                dr_indices=dr_indices,
                time_index=tidx,
                day_load_kw=load_arr,
                top_k=price_cfg.cbl_top_k,
                window_days=price_cfg.cbl_window_days,
                adj_clip=price_cfg.cbl_adj_clip,
            )
            cbl_curve = cbl_res.cbl_kw
            cbl_settle = settle_dr_cbl(
                cbl_kw=cbl_res.cbl_kw,
                load_kw=load_arr,
                adjusted_power_kw=adjusted_power,
                dr_indices=dr_indices,
                target_reduction_kw=max_response_power,
                subsidy_per_kwh=dr_signal.subsidy_per_kwh,
                dt_hours=self.battery_cfg.time_step_hours,
                dr_type=dr_signal.dr_type,
                min_delivery_ratio=price_cfg.dr_min_delivery_ratio,
                penalty_per_kwh=dr_signal.penalty_per_kwh,
            )
            # 从 DR 起始时刻切片，使功率序列与 current_soc 严格对齐
            start_idx = int(dr_indices[0])
            base_deg = self.degradation_model.compute_degradation_from_power(
                base_arr[start_idx:], initial_soc=current_soc, time_step_hours=self.battery_cfg.time_step_hours
            )
            adj_deg = self.degradation_model.compute_degradation_from_power(
                adjusted_power[start_idx:], initial_soc=current_soc, time_step_hours=self.battery_cfg.time_step_hours
            )
            deg_diff = float(adj_deg.degradation_cost_yuan - base_deg.degradation_cost_yuan)
            net_rev = cbl_settle.net_dr_settlement_yuan - deg_diff
            revenue_check = {
                "profitable": bool(net_rev > 0.0 and cbl_settle.passed_delivery_floor),
                "estimated_subsidy": round(cbl_settle.subsidy_yuan, 2),
                "estimated_degradation": round(deg_diff, 2),
                "penalty_yuan": round(cbl_settle.penalty_yuan, 2),
                "delivery_ratio": round(cbl_settle.delivery_ratio, 4),
                "net_revenue": round(net_rev, 2),
                "response_power_kw": round(cbl_settle.response_power_kw, 1),
                "response_energy_kwh": round(cbl_settle.response_energy_kwh, 1),
                "settlement_mode": "cbl",
                "cbl_method": cbl_res.method,
                "cbl_adj_factor": cbl_res.adj_factor,
                "cbl_selected_days": cbl_res.selected_days,
            }
        else:
            revenue_check = self._check_dr_revenue(
                dr_indices, dr_signal, base_arr, adjusted_power, current_soc,
            )
        feasibility["revenue"] = revenue_check

        if not revenue_check["profitable"]:
            return self._reject(
                f"收益校验失败：DR净收益为负（{revenue_check['net_revenue']:.2f}元）",
                base_arr, post_max_temp, feasibility,
            )

        return DRResponse(
            accepted=True,
            reason="填谷响应成功" if is_valley else "响应成功",
            adjusted_power_kw=adjusted_power,
            response_power_kw=revenue_check["response_power_kw"],
            response_energy_kwh=revenue_check["response_energy_kwh"],
            subsidy_revenue_yuan=revenue_check["estimated_subsidy"],
            degradation_cost_yuan=revenue_check["estimated_degradation"],
            net_dr_revenue_yuan=revenue_check["net_revenue"],
            max_temp_during_dr_c=round(max_temp_dr, 1),
            feasibility_check=feasibility,
            penalty_yuan=float(revenue_check.get("penalty_yuan", 0.0)),
            delivery_ratio=float(revenue_check.get("delivery_ratio", 0.0)),
            cbl_kw=cbl_curve,
        )

    def _check_thermal_safety(
        self, dr_indices, base_power, current_soc, current_temp,
        ambient_temp, target_reduction,
        *,
        dr_type: str = "peak_shaving",
    ) -> Dict:
        """热安全校验：从 DR 起点仿真至日末，超温时用二分法求最大安全响应功率。"""
        base_arr = np.asarray(base_power, dtype=float)
        amb_arr = np.asarray(ambient_temp, dtype=float)
        idx_arr = np.asarray(dr_indices, dtype=int)
        start_idx = int(idx_arr[0]) if len(idx_arr) > 0 else 0
        t_limit = float(self.battery_cfg.temp_normal_max)

        cand_power = self._apply_dr_power(base_arr, idx_arr, float(target_reduction), dr_type)
        temp_profile, end_temp = self._simulate_from(
            start_idx, cand_power, current_soc, current_temp, amb_arr, return_final_temp=True,
        )

        tail_temps = temp_profile[start_idx:]
        window_max_temp = float(np.max(temp_profile[idx_arr])) if len(idx_arr) > 0 else float(current_temp)
        max_temp = (
            max(float(np.max(tail_temps)), end_temp)
            if len(tail_temps) > 0
            else max(float(current_temp), end_temp)
        )
        overshoot_note = ""
        if max_temp > window_max_temp + 0.5:
            tail_ext = np.append(tail_temps, end_temp)
            peak_rel = int(np.argmax(tail_ext))
            peak_i = start_idx + peak_rel
            overshoot_note = (
                f"DR窗口后热惯性过冲：全天最高{max_temp:.1f}℃（窗口内{window_max_temp:.1f}℃），"
                f"峰值出现在第{peak_i}个时段（窗口外）"
            )

        safe = max_temp < t_limit
        max_safe_power = float(self.battery_cfg.rated_power_kw)
        if not safe:
            # 先确认 0 响应本身是否已超温；若未超温则二分求精确安全上限（12 次迭代 <0.3ms）
            zero_prof, zero_end = self._simulate_from(
                start_idx, base_arr, current_soc, current_temp, amb_arr, return_final_temp=True,
            )
            if max(float(np.max(zero_prof[start_idx:])), zero_end) >= t_limit:
                max_safe_power = 0.0
            else:
                lo, hi = 0.0, float(target_reduction)
                for _ in range(12):
                    mid = 0.5 * (lo + hi)
                    mp = self._apply_dr_power(base_arr, idx_arr, mid, dr_type)
                    mt, mt_end = self._simulate_from(
                        start_idx, mp, current_soc, current_temp, amb_arr, return_final_temp=True,
                    )
                    if max(float(np.max(mt[start_idx:])), mt_end) < t_limit:
                        lo = mid
                    else:
                        hi = mid
                max_safe_power = lo

        return {
            "safe": bool(safe),
            "estimated_max_temp": round(max_temp, 1),
            "window_max_temp": round(window_max_temp, 1),
            "overshoot_note": overshoot_note,
            "threshold": t_limit,
            "max_safe_power": round(max_safe_power, 1),
            "temp_profile": temp_profile,
        }

    def _check_energy_floor(
        self, dr_indices, base_power, load_profile, target_reduction,
        *,
        dr_type: str = "peak_shaving",
    ) -> Dict:
        """用能底线校验：削峰后真实净负荷（load - base_power - delta）不得低于工艺最低负荷。"""
        min_load = float(self.cfg.load.min_process_load_kw)
        base_arr = np.asarray(base_power, dtype=float)
        load_arr = np.asarray(load_profile, dtype=float)
        idx_arr = np.asarray(dr_indices, dtype=int)

        current_net_load = load_arr[idx_arr] - base_arr[idx_arr]
        if dr_type == "valley_filling":
            net_load_after = current_net_load + float(target_reduction)
            return {
                "feasible": True,
                "min_net_load_after": round(float(np.min(net_load_after)), 1),
                "min_process_load": min_load,
                "max_feasible_reduction": round(float(self.battery_cfg.rated_power_kw), 1),
            }

        net_load_after = current_net_load - float(target_reduction)
        min_net_load = float(np.min(net_load_after))
        feasible = bool(min_net_load >= min_load)
        max_feasible = float(np.min(current_net_load - min_load))
        return {
            "feasible": feasible,
            "min_net_load_after": round(min_net_load, 1),
            "min_process_load": min_load,
            "max_feasible_reduction": round(max(max_feasible, 0.0), 1),
        }

    def _check_dr_revenue(
        self, dr_indices, dr_signal, base_power, adjusted_power, current_soc,
    ) -> Dict:
        """收益校验：DR 补贴收益 > 额外衰减成本（与 MILP/报表严格同源）。"""
        dt = self.battery_cfg.time_step_hours
        idx_arr = np.asarray(dr_indices, dtype=int)
        base_arr = np.asarray(base_power, dtype=float)
        adj_arr = np.asarray(adjusted_power, dtype=float)

        is_valley = getattr(dr_signal, "dr_type", "peak_shaving") == "valley_filling"
        raw_delta = (base_arr[idx_arr] - adj_arr[idx_arr]) if is_valley else (adj_arr[idx_arr] - base_arr[idx_arr])
        eff_delta = np.maximum(0.0, raw_delta)

        response_power = float(np.mean(eff_delta)) if len(eff_delta) else 0.0
        response_energy = float(np.sum(eff_delta) * dt)
        subsidy_revenue = response_energy * float(dr_signal.subsidy_per_kwh)

        # 从 DR 起始时刻切片，使功率序列与 current_soc 严格对齐
        start_idx = int(idx_arr[0]) if len(idx_arr) > 0 else 0
        base_deg = self.degradation_model.compute_degradation_from_power(
            base_arr[start_idx:], initial_soc=current_soc, time_step_hours=dt
        )
        adj_deg = self.degradation_model.compute_degradation_from_power(
            adj_arr[start_idx:], initial_soc=current_soc, time_step_hours=dt
        )
        degradation_cost = float(adj_deg.degradation_cost_yuan - base_deg.degradation_cost_yuan)

        net_revenue = subsidy_revenue - degradation_cost
        profitable = bool(net_revenue > 0.0)

        return {
            "profitable": profitable,
            "estimated_subsidy": round(subsidy_revenue, 2),
            "estimated_degradation": round(degradation_cost, 2),
            "net_revenue": round(net_revenue, 2),
            "response_power_kw": round(response_power, 1),
            "response_energy_kwh": round(response_energy, 1),
        }
