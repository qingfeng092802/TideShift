# -*- coding: utf-8 -*-
"""15 分钟滚动 MPC 引擎与影子模式（Shadow Mode）偏差归因回测。

依托单次 96 点 ~150 ms 求解速度，每 15 分钟读取最新 SOC、电芯温度、实时负荷、
本月已发生最大需量与临时 DR 邀约，重新求解未来 H 步视界，仅执行当前第 1 步。

安全设计：
- 默认 mode="shadow"（仅记录规划与模拟执行，不下发外部设备）；
- 求解超时或不可行时按优先级兜底：① 移位后的上一步计划经安全钳制；② 0 kW 待机；
- 输出严格闭合的收益归因报告：total_delta == forecast + bms_clamp + dr_penalty + residual。
"""
from __future__ import annotations

import json
import math
import time
from dataclasses import asdict, dataclass, replace
from typing import Callable, List, Literal, Optional, Sequence

import numpy as np
import pandas as pd

from src.agents.demand_response_agent import DRSignal
from src.agents.storage_optimization_agent import StorageOptimizationAgent
from src.models.battery_degradation_model import BatteryDegradationModel
from src.models.battery_thermal_model import BatteryThermalModel
from src.utils.config import CONFIG, SystemConfig
from src.utils.demand_charge import incremental_demand_charge
from src.utils.logger import get_logger

log = get_logger("mpc_runner")


def causal_horizon_forecast(
    history_loads: Sequence[float] | np.ndarray,
    *,
    t: int,
    horizon_len: int,
    slots_per_day: int = 96,
    history_days: int = 7,
    lookback_steps: int = 4,
) -> np.ndarray:
    """严格因果在线预测器：仅读取索引 <= t 的实测负荷，绝不访问未来值。"""
    hist = np.asarray(history_loads, dtype=float)
    max_idx = min(int(t), len(hist) - 1)
    if max_idx < 0:
        return np.zeros(horizon_len, dtype=float)
    out = np.empty(horizon_len, dtype=float)
    out[0] = float(hist[max_idx])
    recent_start = max(0, max_idx - max(1, int(lookback_steps)) + 1)
    recent_mean = float(np.mean(hist[recent_start : max_idx + 1]))
    for j in range(1, horizon_len):
        tau = t + j
        lags = []
        for d in range(1, max(1, int(history_days)) + 1):
            idx = tau - d * int(slots_per_day)
            if 0 <= idx <= max_idx:
                lags.append(float(hist[idx]))
        out[j] = float(np.mean(lags)) if lags else recent_mean
    return out


def causal_baseline_forecast(
    actual_loads: Sequence[float] | np.ndarray,
    *,
    slots_per_day: int = 96,
    history_days: int = 7,
    lookback_steps: int = 4,
) -> np.ndarray:
    """严格因果单步基线预测（每个时刻 t 仅使用索引 < t 的历史负荷）。"""
    arr = np.asarray(actual_loads, dtype=float)
    n = len(arr)
    if n == 0:
        return np.zeros(0, dtype=float)
    out = np.empty(n, dtype=float)
    out[0] = float(arr[0])
    for t in range(1, n):
        lags = []
        for d in range(1, max(1, int(history_days)) + 1):
            idx = t - d * int(slots_per_day)
            if 0 <= idx < t:
                lags.append(float(arr[idx]))
        if lags:
            out[t] = float(np.mean(lags))
        else:
            start = max(0, t - max(1, int(lookback_steps)))
            out[t] = float(np.mean(arr[start:t]))
    return out


@dataclass(frozen=True)
class TelemetrySnapshot:
    """单拍实时遥测快照（电表 + BMS + 环境 + 临时 DR）。"""
    timestamp: pd.Timestamp
    soc: float
    battery_temp_c: float
    ambient_temp_c: float
    measured_load_kw: float
    month_to_date_peak_kw: float
    active_dr: Optional[DRSignal] = None


@dataclass(frozen=True)
class MPCConfig:
    """滚动 MPC 运行参数。"""
    horizon_steps: int = 96
    terminal_soc_mode: Literal["cyclic", "target", "free"] = "target"
    target_soc: float = 0.50
    max_solve_s: float = 5.0
    mip_gap: float = 0.01
    include_thermal: bool = True
    include_degradation: bool = True
    optimize_demand: bool = False
    mode: Literal["shadow", "advisory", "closed_loop"] = "shadow"


@dataclass(frozen=True)
class ShadowRecord:
    """单步影子运行留痕记录。"""
    step: int
    timestamp: str
    planned_p_kw: float
    executed_p_kw: float
    soc_before: float
    soc_after: float
    temp_before_c: float
    temp_after_c: float
    actual_load_kw: float
    forecast_load_kw: float
    actual_grid_kw: float
    price_yuan_per_kwh: float
    solve_ms: float
    fallback_used: bool
    bms_clamped_kw: float


@dataclass
class ShadowSummary:
    """滚动回测/影子运行汇总与收益偏差归因。"""
    steps: int
    actual_net_yuan: float
    actual_arb_yuan: float
    actual_deg_yuan: float
    actual_demand_delta_yuan: float
    actual_dr_penalty_yuan: float
    max_temp_c: float
    new_month_peak_kw: float
    fallback_steps: int
    avg_solve_ms: float
    max_solve_ms: float
    perfect_foresight_net_yuan: float = 0.0
    delta_total_yuan: float = 0.0
    delta_forecast_yuan: float = 0.0
    delta_bms_clamp_yuan: float = 0.0
    delta_dr_penalty_yuan: float = 0.0
    delta_residual_yuan: float = 0.0
    records: List[ShadowRecord] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.records is None:
            self.records = []

    def to_jsonl(self, path: str) -> None:
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            for r in self.records:
                fh.write(json.dumps(asdict(r), ensure_ascii=False) + "\n")


class MPCRunner:
    """15 分钟滚动 MPC 调度控制器（兼容在线单拍 step() 与离线回测 run_backtest()）。"""

    def __init__(
        self,
        cfg: SystemConfig = CONFIG,
        mpc_cfg: Optional[MPCConfig] = None,
        *,
        optimizer_factory: Optional[Callable[[SystemConfig], StorageOptimizationAgent]] = None,
    ) -> None:
        self.cfg = cfg
        self.mpc_cfg = mpc_cfg or MPCConfig()
        self._optimizer_factory = optimizer_factory or (lambda c: StorageOptimizationAgent(c))
        self.prev_plan_kw: Optional[np.ndarray] = None
        self.last_fallback_strategy: str = ""
        self.thermal_model = BatteryThermalModel(cfg.battery)
        self.deg_model = BatteryDegradationModel(cfg.battery)

    def reset(self) -> None:
        self.prev_plan_kw = None
        self.last_fallback_strategy = ""

    def _clamp_by_safety(
        self,
        power_kw: float,
        soc: float,
        temp_c: float,
    ) -> float:
        """BMS / SOC / 温度线性降额硬联锁（正为放电，负为充电）。"""
        bat = self.cfg.battery
        dt = bat.time_step_hours
        cap = bat.rated_capacity_kwh
        ratio = self.thermal_model.get_power_limit(temp_c)
        p_lim = bat.rated_power_kw * ratio
        p = float(np.clip(power_kw, -p_lim, p_lim))
        if p > 0.0:
            max_dis = max(0.0, (soc - bat.soc_min) * cap * bat.discharge_efficiency / dt)
            p = min(p, max_dis)
        elif p < 0.0:
            max_chg = max(0.0, (bat.soc_max - soc) * cap / (dt * bat.charge_efficiency))
            p = max(p, -max_chg)
        return p

    def _term_soc(self, current_soc: float) -> Optional[float] | str:
        mode = self.mpc_cfg.terminal_soc_mode
        if mode == "cyclic":
            return "cyclic"
        if mode == "free":
            return None
        bat = self.cfg.battery
        return float(np.clip(self.mpc_cfg.target_soc, bat.soc_min, bat.soc_max))

    def step(
        self,
        snapshot: TelemetrySnapshot,
        price_horizon: np.ndarray,
        ambient_horizon: np.ndarray,
        load_horizon: np.ndarray,
        *,
        dr_signal_dict: Optional[dict] = None,
        enable_bms_clamp: bool = True,
    ) -> tuple[float, float, float, bool]:
        """执行单拍滚动求解，返回 (planned_kw, executed_kw, solve_ms, fallback_used)。"""
        h = len(price_horizon)
        if h <= 0 or len(ambient_horizon) != h or len(load_horizon) != h:
            raise ValueError("MPC 视界长度须一致且为正")

        bat_h = replace(self.cfg.battery, num_steps=h)
        cfg_h = replace(self.cfg, battery=bat_h)
        init_soc = float(np.clip(snapshot.soc, bat_h.soc_min, bat_h.soc_max))
        # 若当前电池温度已越过 normal_max，先触发安全降额而不是让求解器硬失败丢计划
        init_temp = float(snapshot.battery_temp_c)
        fallback_used = False

        t0 = time.perf_counter()
        try:
            opt = self._optimizer_factory(cfg_h)
            res = opt.optimize(
                price_profile=np.asarray(price_horizon, dtype=float),
                ambient_temp_profile=np.asarray(ambient_horizon, dtype=float),
                initial_soc=init_soc,
                initial_temp_c=min(init_temp, bat_h.temp_normal_max) if self.mpc_cfg.include_thermal else None,
                include_thermal_constraint=self.mpc_cfg.include_thermal,
                include_degradation_cost=self.mpc_cfg.include_degradation,
                dr_signal=dr_signal_dict,
                terminal_soc=self._term_soc(init_soc),
                time_limit_s=max(1, int(math.ceil(self.mpc_cfg.max_solve_s))),
                mip_gap=self.mpc_cfg.mip_gap,
                load_profile_kw=np.asarray(load_horizon, dtype=float) if self.mpc_cfg.optimize_demand else None,
                month_to_date_peak_kw=snapshot.month_to_date_peak_kw if self.mpc_cfg.optimize_demand else None,
                optimize_demand=self.mpc_cfg.optimize_demand,
            )
            plan = res.net_power_kw.copy()
            planned_kw = float(plan[0])
            self.prev_plan_kw = plan
        except Exception as exc:
            fallback_used = True
            if self.prev_plan_kw is not None and len(self.prev_plan_kw) > 1:
                self.prev_plan_kw = np.concatenate([self.prev_plan_kw[1:], [0.0]])
                planned_kw = float(self.prev_plan_kw[0])
                self.last_fallback_strategy = "prev_plan_shift"
            else:
                target_peak = (
                    float(snapshot.month_to_date_peak_kw)
                    if snapshot.month_to_date_peak_kw > 0.0
                    else float(snapshot.measured_load_kw) * 1.05
                )
                planned_kw = float(
                    _rule_peak_shave_powers(
                        replace(self.cfg, battery=replace(self.cfg.battery, num_steps=1)),
                        np.asarray([float(price_horizon[0])], dtype=float),
                        np.asarray([float(snapshot.measured_load_kw)], dtype=float),
                        initial_soc=init_soc,
                        target_peak_kw=target_peak,
                    )[0]
                )
                self.prev_plan_kw = None
                self.last_fallback_strategy = "Rule-PeakShave"
            log.warning(
                "MPC 第 %s 拍求解失败（%s），fallback_used=True strategy=%s planned=%.2fkW",
                snapshot.timestamp,
                exc,
                self.last_fallback_strategy,
                planned_kw,
            )
        solve_ms = (time.perf_counter() - t0) * 1000.0

        executed_kw = (
            self._clamp_by_safety(planned_kw, snapshot.soc, init_temp)
            if enable_bms_clamp
            else planned_kw
        )
        return planned_kw, executed_kw, solve_ms, fallback_used

    def _simulate_sequence(
        self,
        *,
        timestamps: Sequence[pd.Timestamp],
        prices: np.ndarray,
        ambients: np.ndarray,
        actual_loads: np.ndarray,
        forecast_loads: Optional[np.ndarray],
        initial_soc: float,
        initial_temp_c: float,
        initial_mtd_peak_kw: float,
        dr_events: Optional[Sequence[dict]] = None,
        enable_bms_clamp: bool = True,
        slots_per_day: int = 96,
    ) -> ShadowSummary:
        self.reset()
        bat = self.cfg.battery
        dt = bat.time_step_hours
        cap = bat.rated_capacity_kwh
        n = len(actual_loads)
        h_cfg = self.mpc_cfg.horizon_steps

        soc = float(initial_soc)
        temp_c = float(initial_temp_c)
        mtd_peak = float(initial_mtd_peak_kw)
        exec_powers = np.zeros(n, dtype=float)
        soc_traj = np.zeros(n + 1, dtype=float)
        soc_traj[0] = soc
        records: List[ShadowRecord] = []
        fallback_steps = 0
        solve_times: List[float] = []

        for t in range(n):
            end = min(n, t + h_cfg)
            p_win = prices[t:end]
            a_win = ambients[t:end]
            # 当前步已实测，未来步使用给定预测或严格因果在线预测（绝不访问 > t 真实负荷）
            if forecast_loads is not None:
                l_win = forecast_loads[t:end].copy()
                l_win[0] = actual_loads[t]
                rec_fc_load = float(forecast_loads[t])
            else:
                l_win = causal_horizon_forecast(
                    actual_loads[: t + 1],
                    t=t,
                    horizon_len=end - t,
                    slots_per_day=slots_per_day,
                )
                if t == 0:
                    rec_fc_load = float(actual_loads[0])
                else:
                    rec_fc_load = float(
                        causal_horizon_forecast(
                            actual_loads[:t],
                            t=t - 1,
                            horizon_len=2,
                            slots_per_day=slots_per_day,
                        )[1]
                    )

            dr_dict = None
            if dr_events:
                for ev in dr_events:
                    s_idx, e_idx = int(ev["start_idx"]), int(ev["end_idx"])
                    if e_idx > t and s_idx < end:
                        rel_s = max(0, s_idx - t)
                        rel_e = min(end - t, e_idx - t)
                        if rel_s < rel_e:
                            dr_dict = {
                                **ev,
                                "start_idx": rel_s,
                                "end_idx": rel_e,
                            }
                            break

            snap = TelemetrySnapshot(
                timestamp=pd.Timestamp(timestamps[t]),
                soc=soc,
                battery_temp_c=temp_c,
                ambient_temp_c=float(ambients[t]),
                measured_load_kw=float(actual_loads[t]),
                month_to_date_peak_kw=mtd_peak,
            )
            planned_kw, executed_kw, solve_ms, fb = self.step(
                snap, p_win, a_win, l_win, dr_signal_dict=dr_dict, enable_bms_clamp=enable_bms_clamp
            )
            if fb:
                fallback_steps += 1
            solve_times.append(solve_ms)

            # 植物模型推进（真实物理状态）
            self.thermal_model.reset(temp_c)
            temp_after = self.thermal_model.step(executed_kw, float(ambients[t]), dt, soc)
            if executed_kw < 0.0:
                soc_after = soc + (-executed_kw) * dt * bat.charge_efficiency / cap
            else:
                soc_after = soc - executed_kw * dt / (bat.discharge_efficiency * cap)
            soc_after = float(np.clip(soc_after, bat.soc_min, bat.soc_max))

            grid_kw = float(actual_loads[t]) - executed_kw
            mtd_peak = max(mtd_peak, grid_kw)
            exec_powers[t] = executed_kw
            soc_traj[t + 1] = soc_after

            records.append(ShadowRecord(
                step=t,
                timestamp=pd.Timestamp(timestamps[t]).isoformat(),
                planned_p_kw=round(planned_kw, 3),
                executed_p_kw=round(executed_kw, 3),
                soc_before=round(soc, 4),
                soc_after=round(soc_after, 4),
                temp_before_c=round(temp_c, 2),
                temp_after_c=round(temp_after, 2),
                actual_load_kw=round(float(actual_loads[t]), 2),
                forecast_load_kw=round(rec_fc_load, 2),
                actual_grid_kw=round(grid_kw, 2),
                price_yuan_per_kwh=round(float(prices[t]), 5),
                solve_ms=round(solve_ms, 2),
                fallback_used=fb,
                bms_clamped_kw=round(abs(planned_kw - executed_kw), 3),
            ))
            soc, temp_c = soc_after, temp_after

        arb = float(np.sum(exec_powers * prices * dt))
        deg = float(
            self.deg_model.compute_degradation_from_power(
                exec_powers, initial_soc=initial_soc, time_step_hours=dt
            ).degradation_cost_yuan
        )
        dem_delta = (
            incremental_demand_charge(initial_mtd_peak_kw, mtd_peak, cfg=self.cfg.demand)
            if self.mpc_cfg.optimize_demand
            else 0.0
        )
        net = arb - deg - dem_delta
        return ShadowSummary(
            steps=n,
            actual_net_yuan=round(net, 2),
            actual_arb_yuan=round(arb, 2),
            actual_deg_yuan=round(deg, 2),
            actual_demand_delta_yuan=round(dem_delta, 2),
            actual_dr_penalty_yuan=0.0,
            max_temp_c=round(max((r.temp_after_c for r in records), default=initial_temp_c), 2),
            new_month_peak_kw=round(mtd_peak, 2),
            fallback_steps=fallback_steps,
            avg_solve_ms=round(float(np.mean(solve_times)) if solve_times else 0.0, 2),
            max_solve_ms=round(float(np.max(solve_times)) if solve_times else 0.0, 2),
            records=records,
        )

    def run_backtest(
        self,
        *,
        timestamps: Sequence[pd.Timestamp],
        prices: np.ndarray,
        ambients: np.ndarray,
        actual_loads: np.ndarray,
        forecast_loads: Optional[np.ndarray] = None,
        oracle_mode: bool = False,
        initial_soc: float = 0.50,
        initial_temp_c: Optional[float] = None,
        initial_mtd_peak_kw: float = 0.0,
        dr_events: Optional[Sequence[dict]] = None,
        compute_attribution: bool = True,
    ) -> ShadowSummary:
        """离线回测/影子运行（默认严格因果预测；oracle_mode=True 仅作理论天花板对照）。"""
        p_arr = np.asarray(prices, dtype=float)
        a_arr = np.asarray(ambients, dtype=float)
        l_act = np.asarray(actual_loads, dtype=float)
        if forecast_loads is not None:
            l_fc: Optional[np.ndarray] = np.asarray(forecast_loads, dtype=float)
        elif oracle_mode:
            l_fc = l_act.copy()
        else:
            l_fc = None
        t0 = float(a_arr[0]) if initial_temp_c is None else float(initial_temp_c)

        actual_res = self._simulate_sequence(
            timestamps=timestamps, prices=p_arr, ambients=a_arr,
            actual_loads=l_act, forecast_loads=l_fc,
            initial_soc=initial_soc, initial_temp_c=t0,
            initial_mtd_peak_kw=initial_mtd_peak_kw, dr_events=dr_events,
            enable_bms_clamp=True,
        )
        if not compute_attribution:
            return actual_res

        perfect_res = self._simulate_sequence(
            timestamps=timestamps, prices=p_arr, ambients=a_arr,
            actual_loads=l_act, forecast_loads=l_act,
            initial_soc=initial_soc, initial_temp_c=t0,
            initial_mtd_peak_kw=initial_mtd_peak_kw, dr_events=dr_events,
            enable_bms_clamp=False,
        )
        unclamped_res = self._simulate_sequence(
            timestamps=timestamps, prices=p_arr, ambients=a_arr,
            actual_loads=l_act, forecast_loads=l_fc,
            initial_soc=initial_soc, initial_temp_c=t0,
            initial_mtd_peak_kw=initial_mtd_peak_kw, dr_events=dr_events,
            enable_bms_clamp=False,
        )
        delta_total = actual_res.actual_net_yuan - perfect_res.actual_net_yuan
        delta_forecast = unclamped_res.actual_net_yuan - perfect_res.actual_net_yuan
        delta_bms = actual_res.actual_net_yuan - unclamped_res.actual_net_yuan
        delta_dr_pen = -actual_res.actual_dr_penalty_yuan
        residual = delta_total - (delta_forecast + delta_bms + delta_dr_pen)

        actual_res.perfect_foresight_net_yuan = perfect_res.actual_net_yuan
        actual_res.delta_total_yuan = round(delta_total, 2)
        actual_res.delta_forecast_yuan = round(delta_forecast, 2)
        actual_res.delta_bms_clamp_yuan = round(delta_bms, 2)
        actual_res.delta_dr_penalty_yuan = round(delta_dr_pen, 2)
        actual_res.delta_residual_yuan = round(residual, 2)
        return actual_res


def _eval_power_series(
    cfg: SystemConfig,
    powers: np.ndarray,
    prices: np.ndarray,
    ambients: np.ndarray,
    loads: np.ndarray,
    *,
    initial_soc: float,
    initial_mtd_peak_kw: float,
    optimize_demand: bool,
) -> dict[str, float]:
    dt = cfg.battery.time_step_hours
    th = BatteryThermalModel(cfg.battery)
    deg_m = BatteryDegradationModel(cfg.battery)
    t_res = th.simulate_full_day(powers, ambients, initial_temp=float(ambients[0]), initial_soc=initial_soc)
    max_temp = float(t_res["max_temperature_c"])
    arb = float(np.sum(powers * prices * dt))
    deg = float(
        deg_m.compute_degradation_from_power(powers, initial_soc=initial_soc, time_step_hours=dt).degradation_cost_yuan
    )
    peak_grid = float(np.max(loads - powers)) if len(loads) else 0.0
    dem_delta = (
        incremental_demand_charge(initial_mtd_peak_kw, peak_grid, cfg=cfg.demand) if optimize_demand else 0.0
    )
    return {
        "arbitrage_yuan": round(arb, 2),
        "degradation_yuan": round(deg, 2),
        "demand_delta_yuan": round(dem_delta, 2),
        "net_yuan": round(arb - deg - dem_delta, 2),
        "peak_grid_kw": round(peak_grid, 2),
        "max_temp_c": round(max_temp, 2),
    }


def _rule_peak_shave_powers(
    cfg: SystemConfig,
    prices: np.ndarray,
    loads: np.ndarray,
    *,
    initial_soc: float,
    target_peak_kw: float,
) -> np.ndarray:
    """确定性削峰规则：高负荷时放电削峰，低电价谷段充电补电（严格逐拍因果）。"""
    bat = cfg.battery
    dt = bat.time_step_hours
    cap = bat.rated_capacity_kwh
    n = len(loads)
    powers = np.zeros(n, dtype=float)
    soc = float(initial_soc)
    valley_thr = float(cfg.price.valley_price) * 1.15
    for t in range(n):
        load_t = float(loads[t])
        p = 0.0
        if load_t > target_peak_kw:
            need = min(bat.rated_power_kw, load_t - target_peak_kw)
            max_dis = max(0.0, (soc - bat.soc_min) * cap * bat.discharge_efficiency / dt)
            p = min(need, max_dis)
        elif float(prices[t]) <= valley_thr and soc < bat.soc_max:
            room_kw = max(0.0, (bat.soc_max - soc) * cap / (dt * bat.charge_efficiency))
            p = -min(bat.rated_power_kw, room_kw)
        powers[t] = p
        if p < 0.0:
            soc += (-p) * dt * bat.charge_efficiency / cap
        else:
            soc -= p * dt / (bat.discharge_efficiency * cap)
        soc = float(np.clip(soc, bat.soc_min, bat.soc_max))
    return powers


def compare_five_strategies(
    *,
    cfg: SystemConfig = CONFIG,
    timestamps: Sequence[pd.Timestamp],
    prices: np.ndarray,
    ambients: np.ndarray,
    actual_loads: np.ndarray,
    horizon_steps: int = 24,
    initial_soc: float = 0.50,
    initial_mtd_peak_kw: float = 0.0,
    optimize_demand: bool = False,
) -> dict[str, dict[str, float]]:
    """5 策略同台对照：No-BESS、Rule-TOU、Rule-PeakShave、MPC-Forecast、MPC-Oracle。"""
    p_arr = np.asarray(prices, dtype=float)
    a_arr = np.asarray(ambients, dtype=float)
    l_arr = np.asarray(actual_loads, dtype=float)
    n = len(l_arr)
    cfg_n = replace(cfg, battery=replace(cfg.battery, num_steps=n))

    no_bess = _eval_power_series(
        cfg_n, np.zeros(n, dtype=float), p_arr, a_arr, l_arr,
        initial_soc=initial_soc, initial_mtd_peak_kw=initial_mtd_peak_kw, optimize_demand=optimize_demand,
    )
    tou_res = StorageOptimizationAgent(cfg_n).baseline_strategy(p_arr, a_arr, initial_soc=initial_soc)
    rule_tou = _eval_power_series(
        cfg_n, tou_res.net_power_kw, p_arr, a_arr, l_arr,
        initial_soc=initial_soc, initial_mtd_peak_kw=initial_mtd_peak_kw, optimize_demand=optimize_demand,
    )
    target_peak = float(initial_mtd_peak_kw) if initial_mtd_peak_kw > 0 else float(l_arr[0]) * 1.05
    ps_powers = _rule_peak_shave_powers(
        cfg_n, p_arr, l_arr, initial_soc=initial_soc, target_peak_kw=target_peak
    )
    rule_ps = _eval_power_series(
        cfg_n, ps_powers, p_arr, a_arr, l_arr,
        initial_soc=initial_soc, initial_mtd_peak_kw=initial_mtd_peak_kw, optimize_demand=optimize_demand,
    )
    mpc_cfg = MPCConfig(horizon_steps=int(horizon_steps), optimize_demand=optimize_demand, mode="shadow")
    fc_sum = MPCRunner(cfg, mpc_cfg).run_backtest(
        timestamps=timestamps, prices=p_arr, ambients=a_arr, actual_loads=l_arr,
        oracle_mode=False, initial_soc=initial_soc, initial_mtd_peak_kw=initial_mtd_peak_kw,
        compute_attribution=False,
    )
    or_sum = MPCRunner(cfg, mpc_cfg).run_backtest(
        timestamps=timestamps, prices=p_arr, ambients=a_arr, actual_loads=l_arr,
        oracle_mode=True, initial_soc=initial_soc, initial_mtd_peak_kw=initial_mtd_peak_kw,
        compute_attribution=False,
    )
    return {
        "No-BESS": no_bess,
        "Rule-TOU": rule_tou,
        "Rule-PeakShave": rule_ps,
        "MPC-Forecast": {
            "arbitrage_yuan": fc_sum.actual_arb_yuan,
            "degradation_yuan": fc_sum.actual_deg_yuan,
            "demand_delta_yuan": fc_sum.actual_demand_delta_yuan,
            "net_yuan": fc_sum.actual_net_yuan,
            "peak_grid_kw": fc_sum.new_month_peak_kw,
            "max_temp_c": fc_sum.max_temp_c,
        },
        "MPC-Oracle": {
            "arbitrage_yuan": or_sum.actual_arb_yuan,
            "degradation_yuan": or_sum.actual_deg_yuan,
            "demand_delta_yuan": or_sum.actual_demand_delta_yuan,
            "net_yuan": or_sum.actual_net_yuan,
            "peak_grid_kw": or_sum.new_month_peak_kw,
            "max_temp_c": or_sum.max_temp_c,
        },
    }
