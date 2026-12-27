"""
储能优化调度Agent（项目核心）

基于混合整数线性规划（MILP）的充放电优化调度
目标：最大化净收益 = 峰谷套利收益 + 需求响应补贴 - 电池衰减成本

核心优化与工程设计：
1. 热约束（0 二进制，与原 SOS2 弦上逼近 100% 数学等价）：
   产热 Q(P) = k·P² 为凸函数，分段弦折线 chord(P) = max_j L_j(P)。
   Q_t 仅以正系数进入温度上界递推约束、不在目标中出现，因此用连续上镜图
   Q_t >= L_j(P_ch + P_dis) 替代 96×6 个 SOS2 二进制，约束保守性完全不变。
2. 寿命衰减（精确分段积分，无 big-M，目标与后验严格同源）：
   将 SOC 拆解为有序区间分量 x[t,k]（嵌套二进制 b[t,j] <= b[t,j-1]），
   对 |x[t+1,k] - x[t,k]| 按区间系数加权计费，消除中点阶跃与边界作弊。
3. 按需互斥约束：
   仅在 DR 窗口、负电价或关闭衰减成本时启用单步二进制 u[t] 禁止同时充放，
   彻底封死“DR 高补贴同时充放骗补贴”漏洞。
4. 求解引擎：
   优先直连 highspy + scipy.sparse CSC 批量建模（threads=1，将物理核并发
   交给上层线程池，单次 96 点实测 ~180ms）；highspy 缺失时回退 PuLP/CBC，
   回退路径复用同一套数学模型。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pulp
from scipy import sparse

from src.models.battery_degradation_model import (
    BatteryDegradationModel,
    soc_degradation_segments,
)
from src.models.battery_thermal_model import BatteryThermalModel
from src.models.pv_model import normalize_pv_profile
from src.utils.config import DeferrableLoadConfig, active_config, heat_pwl_breakpoints
from src.utils.demand_charge import check_backfeed_violation, effective_contract_kw, incremental_demand_charge
from src.utils.logger import get_logger

_log = get_logger("storage_optimization")

# 产热曲线分段线性化的段数
HEAT_PWL_SEGMENTS = 6

highspy: Any = None
try:
    import highspy as _highspy  # type: ignore[import-untyped]
    highspy = _highspy
except ImportError:  # pragma: no cover
    pass


@dataclass
class ScheduleResult:
    """调度结果"""
    charge_power_kw: np.ndarray       # 充电功率 kW（电网侧）
    discharge_power_kw: np.ndarray    # 放电功率 kW（电网侧）
    net_power_kw: np.ndarray          # 净功率（放电为正）kW
    soc: np.ndarray                   # SOC轨迹（含初始值，长度 n+1）
    battery_temp_c: np.ndarray        # 电池温度曲线（后验仿真）
    arbitrage_revenue_yuan: float     # 套利收益 元
    degradation_cost_yuan: float      # 衰减成本 元（后验精确分段积分）
    net_revenue_yuan: float           # 净收益 元
    charge_energy_kwh: float          # 总充电量 kWh（电网侧）
    discharge_energy_kwh: float       # 总放电量 kWh（电网侧）
    max_battery_temp_c: float         # 最高电池温度
    equivalent_cycles: float          # 等效循环次数
    solver_status: str                # 求解器状态

    terminal_soc: float = 0.0              # 终值SOC（稳态口径下 = 初始SOC）
    energy_balance_error_kwh: float = 0.0  # 能量守恒残差 kWh（应≈0）
    dr_revenue_yuan: float = 0.0           # 需求响应补贴 元
    soc_violation_steps: int = 0           # SOC越界步数（正确实现下应为0）
    degradation_in_objective_yuan: float = 0.0  # 优化目标中实际计入的衰减成本
    # 求解质量字段（透传到前端显著标注，杜绝"静默垃圾解"）
    time_limit_hit: bool = False           # 是否命中求解时限（得到的是次优解）
    mip_gap_pct: float = 0.0               # 求解时的相对最优间隙容差（%）
    # 需量侧口径（未启用需量上限时 grid_peak_kw = 0.0，表示"没算过"而不是"峰值为 0"）
    grid_peak_kw: float = 0.0              # 电网侧取电峰值 kW（负荷 + 充电 − 放电）
    demand_cap_kw: float = 0.0             # 本次求解施加的需量上限 kW（未启用为 0.0）
    # Phase 2.0：月度最大需量联合优化输出
    demand_charge_delta_yuan: float = 0.0  # 因今日峰值推高本月峰值而新增的基本电费（元）
    new_month_peak_kw: float = 0.0         # 执行今日调度后的本月新最大需量（kW）
    # Phase 3.1：光储充一体化与可平移负荷输出（未启用时保持零/None）
    pv_used_kwh: float = 0.0
    pv_curtailed_kwh: float = 0.0
    self_consumption_rate: float = 0.0
    deferrable_unserved_kwh: float = 0.0
    backfeed_violation_steps: int = 0
    microgrid_bill_yuan: float = 0.0       # 含光伏/可平移负荷后的电网净电费账单（元，正为支出）
    grid_import_kw: Optional[np.ndarray] = None
    grid_export_kw: Optional[np.ndarray] = None
    deferrable_schedule_kw: Optional[np.ndarray] = None
    # Phase 3.3：辅助服务收益叠加、现货偏差考核与碳感知输出（默认关闭）
    ancillary_revenue_yuan: float = 0.0
    expected_reg_deg_yuan: float = 0.0
    deviation_penalty_yuan: float = 0.0
    carbon_cost_yuan: float = 0.0
    carbon_emission_kg: float = 0.0
    reserve_up_kw: Optional[np.ndarray] = None
    reserve_down_kw: Optional[np.ndarray] = None
    reserve_reg_kw: Optional[np.ndarray] = None
    hvac_included_in_grid: bool = False


@dataclass
class _SolveExtras:
    """Phase 3.1/3.3 附加解（未启用时全部为 None）。"""
    grid_import_kw: Optional[np.ndarray] = None
    grid_export_kw: Optional[np.ndarray] = None
    pv_curtail_kw: Optional[np.ndarray] = None
    deferrable_kw: Optional[np.ndarray] = None
    deferrable_unserved_kwh: float = 0.0
    r_up_kw: Optional[np.ndarray] = None
    r_dn_kw: Optional[np.ndarray] = None
    r_reg_kw: Optional[np.ndarray] = None
    dev_exc_kw: Optional[np.ndarray] = None


@dataclass
class _ProblemInputs:
    """校验并归一化后的求解输入。"""
    price: np.ndarray
    ambient: np.ndarray
    initial_soc: float
    terminal_soc: Optional[float]
    load_arr: Optional[np.ndarray]
    demand_cap_kw: Optional[float]
    dr_start: int
    dr_end: int
    dr_req_kw: float
    dr_subsidy: float
    dr_type: str  # "peak_shaving" | "valley_filling" | ""
    has_dr: bool
    dr_baseline_kw: Optional[np.ndarray] = None  # 提供时按增量 max(0, P_net - base) 计 DR 补贴
    mutex_steps: List[int] = field(default_factory=list)
    segments: List[Tuple[float, float, float]] = field(default_factory=list)
    optimize_demand: bool = False
    month_to_date_peak_kw: float = 0.0
    demand_mode: str = "none"
    demand_price: float = 0.0
    demand_band_kw: float = 0.0
    demand_over_mult: float = 1.0
    demand_weight: float = 1.0
    initial_temp_c: Optional[float] = None
    # Phase 3.1：光储充与可平移负荷（全默认关闭，确保 v2.2 零回归）
    use_microgrid: bool = False
    pv_arr: Optional[np.ndarray] = None
    export_price_arr: Optional[np.ndarray] = None
    deferrable_loads: Tuple[DeferrableLoadConfig, ...] = ()
    transformer_limit_kw: Optional[float] = None
    allow_export: bool = False
    export_limit_kw: float = 0.0
    curtail_penalty: float = 0.0
    grid_mutex_steps: Tuple[int, ...] = ()
    # Phase 3.3：收益叠加、偏差考核与碳感知
    use_ancillary: bool = False
    anc_up_price: Optional[np.ndarray] = None
    anc_dn_price: Optional[np.ndarray] = None
    anc_reg_price: Optional[np.ndarray] = None
    reserve_duration_h: float = 0.5
    reg_throughput_alpha: float = 0.5
    reg_expected_deg_factor: float = 0.15
    use_deviation: bool = False
    da_commitment_kw: Optional[np.ndarray] = None
    deviation_deadband_ratio: float = 0.05
    deviation_penalty_yuan_per_kwh: float = 0.0
    carbon_intensity: Optional[np.ndarray] = None
    carbon_price_yuan_per_kg: float = 0.0
    hvac_arr: Optional[np.ndarray] = None


def _fixed_soc_decomp(
    soc_val: float,
    segments: List[Tuple[float, float, float]],
) -> Tuple[List[float], List[int]]:
    """把已知 SOC 值分解为分段分量 x_k 与嵌套二进制 b_j（用于常量折叠）。"""
    rem = soc_val - segments[0][0]
    xs: List[float] = []
    for lo, hi, _ in segments:
        width = hi - lo
        fill = min(max(rem, 0.0), width)
        xs.append(fill)
        rem -= fill
    bs: List[int] = []
    for j in range(len(segments) - 1):
        # 只要后续段有正填充（或本段已满且后续需激活），b_j=1；固定 SOC 处仅需保证约束自洽
        bs.append(1 if xs[j + 1] > 1e-12 else 0)
    return xs, bs


def _heat_chord_lines(cfg, num_segments: int = HEAT_PWL_SEGMENTS) -> Tuple[np.ndarray, np.ndarray]:
    """返回产热曲线各段弦线 ``Q >= slope_j * P + intercept_j`` 的 (slopes, intercepts)。"""
    p_pts, q_pts = heat_pwl_breakpoints(cfg, num_segments)
    slopes = np.diff(q_pts) / np.diff(p_pts)
    intercepts = q_pts[:-1] - slopes * p_pts[:-1]
    return slopes, intercepts


class StorageOptimizationAgent:
    """储能优化调度Agent"""

    def __init__(self, config=None):
        self.cfg = config or active_config()
        self.battery_cfg = self.cfg.battery
        self.thermal_model = BatteryThermalModel(self.battery_cfg)
        self.degradation_model = BatteryDegradationModel(self.battery_cfg)

    # ------------------------------------------------------------------ #
    #  主优化入口
    # ------------------------------------------------------------------ #
    def optimize(
        self,
        price_profile: np.ndarray,
        ambient_temp_profile: Optional[np.ndarray] = None,
        initial_soc: float = 0.5,
        include_thermal_constraint: bool = True,
        include_degradation_cost: bool = True,
        dr_signal: Optional[Dict] = None,
        terminal_soc: Optional[float] | str = "cyclic",
        soc_weighted_degradation: bool = True,
        time_limit_s: int = 120,
        mip_gap: Optional[float] = None,
        *,
        load_profile_kw: Optional[np.ndarray] = None,
        demand_cap_kw: Optional[float] = None,
        month_to_date_peak_kw: Optional[float] = None,
        optimize_demand: Optional[bool] = None,
        initial_temp_c: Optional[float] = None,
        pv_profile_kw: Optional[np.ndarray] = None,
        deferrable_loads: Optional[Sequence[DeferrableLoadConfig]] = None,
        export_price_profile: Optional[np.ndarray] = None,
        transformer_limit_kw: Optional[float] = None,
        allow_export: Optional[bool] = None,
        export_limit_kw: Optional[float] = None,
        curtail_penalty_yuan_per_kwh: Optional[float] = None,
        enable_ancillary: Optional[bool] = None,
        ancillary_prices: Optional[Dict[str, np.ndarray]] = None,
        da_commitment_kw: Optional[np.ndarray] = None,
        deviation_penalty_yuan_per_kwh: Optional[float] = None,
        deviation_deadband_ratio: Optional[float] = None,
        carbon_intensity_profile: Optional[np.ndarray] = None,
        carbon_price_yuan_per_kg: Optional[float] = None,
        dr_baseline_kw: Optional[np.ndarray] = None,
        hvac_kw: Optional[np.ndarray] = None,
    ) -> ScheduleResult:
        """执行储能日优化调度，返回 ScheduleResult。"""
        inp = self._prepare_inputs(
            price_profile=price_profile,
            ambient_temp_profile=ambient_temp_profile,
            initial_soc=initial_soc,
            terminal_soc=terminal_soc,
            include_degradation_cost=include_degradation_cost,
            dr_signal=dr_signal,
            load_profile_kw=load_profile_kw,
            demand_cap_kw=demand_cap_kw,
            month_to_date_peak_kw=month_to_date_peak_kw,
            optimize_demand=optimize_demand,
            initial_temp_c=initial_temp_c,
            pv_profile_kw=pv_profile_kw,
            deferrable_loads=deferrable_loads,
            export_price_profile=export_price_profile,
            transformer_limit_kw=transformer_limit_kw,
            allow_export=allow_export,
            export_limit_kw=export_limit_kw,
            curtail_penalty_yuan_per_kwh=curtail_penalty_yuan_per_kwh,
            enable_ancillary=enable_ancillary,
            ancillary_prices=ancillary_prices,
            da_commitment_kw=da_commitment_kw,
            deviation_penalty_yuan_per_kwh=deviation_penalty_yuan_per_kwh,
            deviation_deadband_ratio=deviation_deadband_ratio,
            carbon_intensity_profile=carbon_intensity_profile,
            carbon_price_yuan_per_kg=carbon_price_yuan_per_kg,
            dr_baseline_kw=dr_baseline_kw,
            hvac_kw=hvac_kw,
            time_limit_s=time_limit_s,
            mip_gap=0.01 if mip_gap is None else float(mip_gap),
        )
        if mip_gap is not None:
            eff_gap = float(mip_gap)
        elif inp.use_microgrid and inp.load_arr is not None:
            base_bill = float(np.sum(np.abs(inp.load_arr) * np.abs(inp.price) * self.battery_cfg.time_step_hours))
            eff_gap = min(0.01, max(0.0001, 1.0 / base_bill)) if base_bill > 100.0 else 0.01
        else:
            eff_gap = 0.01

        if highspy is not None:
            charge_p, discharge_p, soc_val, deg_obj, solver_status, time_limit_hit, extras = (
                self._solve_highspy(
                    inp=inp,
                    include_thermal_constraint=include_thermal_constraint,
                    include_degradation_cost=include_degradation_cost,
                    soc_weighted_degradation=soc_weighted_degradation,
                    time_limit_s=float(time_limit_s),
                    mip_gap=eff_gap,
                )
            )
        else:  # pragma: no cover
            _log.warning("highspy 不可用，回退 PuLP/CBC（数学模型同源，但求解明显更慢）")
            charge_p, discharge_p, soc_val, deg_obj, solver_status, time_limit_hit, extras = (
                self._solve_pulp(
                    inp=inp,
                    include_thermal_constraint=include_thermal_constraint,
                    include_degradation_cost=include_degradation_cost,
                    soc_weighted_degradation=soc_weighted_degradation,
                    time_limit_s=int(time_limit_s),
                    mip_gap=eff_gap,
                )
            )

        return self._build_result(
            inp=inp,
            charge_power=charge_p,
            discharge_power=discharge_p,
            soc_values=soc_val,
            deg_obj=deg_obj,
            solver_status=solver_status,
            time_limit_hit=time_limit_hit,
            mip_gap=eff_gap,
            extras=extras,
        )

    # ------------------------------------------------------------------ #
    #  阶段 1：严格入参准备与校验
    # ------------------------------------------------------------------ #
    def _prepare_inputs(
        self,
        *,
        price_profile: np.ndarray,
        ambient_temp_profile: Optional[np.ndarray],
        initial_soc: float,
        terminal_soc: Optional[float] | str,
        include_degradation_cost: bool,
        dr_signal: Optional[Dict],
        load_profile_kw: Optional[np.ndarray],
        demand_cap_kw: Optional[float],
        month_to_date_peak_kw: Optional[float],
        optimize_demand: Optional[bool],
        initial_temp_c: Optional[float],
        pv_profile_kw: Optional[np.ndarray],
        deferrable_loads: Optional[Sequence[DeferrableLoadConfig]],
        export_price_profile: Optional[np.ndarray],
        transformer_limit_kw: Optional[float],
        allow_export: Optional[bool],
        export_limit_kw: Optional[float],
        curtail_penalty_yuan_per_kwh: Optional[float],
        enable_ancillary: Optional[bool],
        ancillary_prices: Optional[Dict[str, np.ndarray]],
        da_commitment_kw: Optional[np.ndarray],
        deviation_penalty_yuan_per_kwh: Optional[float],
        deviation_deadband_ratio: Optional[float],
        carbon_intensity_profile: Optional[np.ndarray],
        carbon_price_yuan_per_kg: Optional[float],
        dr_baseline_kw: Optional[np.ndarray] = None,
        hvac_kw: Optional[np.ndarray] = None,
        time_limit_s: int,
        mip_gap: float,
    ) -> _ProblemInputs:
        cfg = self.battery_cfg
        n = cfg.num_steps
        pmax = cfg.rated_power_kw
        soc_min, soc_max = cfg.soc_min, cfg.soc_max

        if n <= 0 or cfg.time_step_hours <= 0 or cfg.rated_capacity_kwh <= 0 or pmax <= 0:
            raise ValueError("电池基本参数（num_steps/time_step_hours/rated_capacity_kwh/rated_power_kw）须为正")
        if not (0.0 < cfg.charge_efficiency <= 1.0 and 0.0 < cfg.discharge_efficiency <= 1.0):
            raise ValueError("充放电效率须位于 (0, 1] 区间")
        if not (0.0 <= soc_min < soc_max <= 1.0):
            raise ValueError(f"SOC 区间非法：[{soc_min}, {soc_max}]")
        if time_limit_s <= 0:
            raise ValueError(f"time_limit_s 须为正数，收到 {time_limit_s!r}")
        if not (0.0 <= mip_gap < 1.0):
            raise ValueError(f"mip_gap 须位于 [0, 1) 区间，收到 {mip_gap!r}")

        price = np.asarray(price_profile, dtype=float)
        if price.ndim != 1 or price.size != n:
            raise ValueError(f"price_profile 须为长度 {n} 的一维数组，收到 shape={price.shape}")
        if not np.isfinite(price).all():
            raise ValueError("price_profile 含 NaN/Inf")

        if ambient_temp_profile is None:
            ambient = np.full(n, float(self.cfg.ambient_temp_c), dtype=float)
        else:
            ambient = np.asarray(ambient_temp_profile, dtype=float)
            if ambient.ndim != 1 or ambient.size != n:
                raise ValueError(f"ambient_temp_profile 须为长度 {n} 的一维数组，收到 shape={ambient.shape}")
            if not np.isfinite(ambient).all():
                raise ValueError("ambient_temp_profile 含 NaN/Inf")

        dem_cfg = self.cfg.demand
        opt_demand = bool(dem_cfg.optimize_demand_charge if optimize_demand is None else optimize_demand)
        if opt_demand and load_profile_kw is None:
            raise ValueError("启用 optimize_demand 时必须提供 load_profile_kw")
        if (
            not opt_demand
            and pv_profile_kw is None
            and not deferrable_loads
            and not self.cfg.deferrable_loads
            and transformer_limit_kw is None
            and not self.cfg.transformer.enable_dynamic_capacity
            and not (allow_export if allow_export is not None else self.cfg.pv.allow_export)
            and not (enable_ancillary if enable_ancillary is not None else self.cfg.ancillary.enable_ancillary)
            and carbon_intensity_profile is None
            and hvac_kw is None
            and (demand_cap_kw is None) != (load_profile_kw is None)
        ):
            raise ValueError(
                "demand_cap_kw 与 load_profile_kw 必须成对给出："
                "没有负荷曲线就无从定义电网取电，只给上限会静默退化成"
                "对电池净功率的约束（与需量计费无关），只给负荷则上限形同未启用"
            )
        cap_val: Optional[float] = None
        load_arr: Optional[np.ndarray] = None
        if load_profile_kw is not None:
            arr = np.asarray(load_profile_kw, dtype=float)
            if arr.ndim != 1 or arr.size != n:
                raise ValueError(f"load_profile_kw 长度须为 {n}，收到 {arr.size}")
            if not np.isfinite(arr).all():
                raise ValueError("load_profile_kw 含 NaN/Inf")
            load_arr = arr
        if demand_cap_kw is not None:
            raw_cap = float(demand_cap_kw)
            if not math.isfinite(raw_cap) or raw_cap <= 0.0:
                raise ValueError(f"demand_cap_kw 须为正有限数，收到 {demand_cap_kw!r}")
            cap_val = raw_cap
        mtd_peak = 0.0 if month_to_date_peak_kw is None else float(month_to_date_peak_kw)
        if not math.isfinite(mtd_peak) or mtd_peak < 0.0:
            raise ValueError(f"month_to_date_peak_kw 须为非负有限数，收到 {month_to_date_peak_kw!r}")
        if opt_demand and dem_cfg.demand_penalty_weight < 0.0:
            raise ValueError(f"demand_penalty_weight 须为非负，收到 {dem_cfg.demand_penalty_weight!r}")
        band_kw = (
            dem_cfg.over_contract_band * effective_contract_kw(dem_cfg)
            if dem_cfg.mode == "contract"
            else 0.0
        )

        init_soc = float(initial_soc)
        if not math.isfinite(init_soc) or not (soc_min - 1e-9 <= init_soc <= soc_max + 1e-9):
            raise ValueError(f"initial_soc={initial_soc!r} 超出允许区间 [{soc_min}, {soc_max}]")
        init_soc = min(max(init_soc, soc_min), soc_max)

        resolved_term: Optional[float]
        if terminal_soc == "cyclic":
            resolved_term = init_soc
        elif terminal_soc is None:
            resolved_term = None
        elif isinstance(terminal_soc, bool):
            raise ValueError(f"terminal_soc 不能是布尔值，收到 {terminal_soc!r}")
        else:
            try:
                resolved_term = float(terminal_soc)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    "terminal_soc 只能是 None（不约束终值）、'cyclic'（回到初值）"
                    f"或一个数值，收到 {terminal_soc!r}"
                ) from exc
            if not math.isfinite(resolved_term) or not (soc_min - 1e-9 <= resolved_term <= soc_max + 1e-9):
                raise ValueError(f"terminal_soc={resolved_term!r} 超出允许区间 [{soc_min}, {soc_max}]")
            resolved_term = min(max(resolved_term, soc_min), soc_max)

        has_dr = dr_signal is not None
        dr_start = dr_end = 0
        dr_req_kw = 0.0
        dr_subsidy = 0.0
        dr_type = ""
        if dr_signal is not None:
            raw_s, raw_e = dr_signal["start_idx"], dr_signal["end_idx"]
            if isinstance(raw_s, bool) or isinstance(raw_e, bool):
                raise ValueError("dr_signal start_idx/end_idx 须为整数")
            dr_start, dr_end = int(raw_s), int(raw_e)
            if not (0 <= dr_start < dr_end <= n):
                raise ValueError(f"dr_signal 索引越界：[{dr_start}, {dr_end})，有效范围 [0, {n}]")
            dr_subsidy = float(dr_signal["subsidy_per_kwh"])
            if not math.isfinite(dr_subsidy) or dr_subsidy < 0.0:
                raise ValueError(f"dr_signal subsidy_per_kwh 须为非负有限数，收到 {dr_subsidy!r}")
            target_kw = float(dr_signal["target_reduction_kw"])
            if not math.isfinite(target_kw) or target_kw < 0.0:
                raise ValueError(f"dr_signal target_reduction_kw 须为非负有限数，收到 {target_kw!r}")
            raw_type = str(dr_signal.get("dr_type") or "peak_shaving")
            if raw_type not in ("peak_shaving", "valley_filling", "reserve"):
                raise ValueError(f"未知 dr_type={raw_type!r}")
            dr_type = "valley_filling" if raw_type == "valley_filling" else "peak_shaving"
            dr_req_kw = target_kw * 0.8
            if dr_req_kw > pmax * 0.999:
                _log.warning(
                    "DR目标%.0fkW×0.8超过额定功率%.0fkW，已钳制到额定值（原目标不可行）",
                    target_kw,
                    pmax,
                )
                dr_req_kw = pmax * 0.999

        dr_base_arr: Optional[np.ndarray] = None
        if dr_baseline_kw is not None:
            dr_base_arr = np.asarray(dr_baseline_kw, dtype=float)
            if dr_base_arr.shape != (n,) or not np.all(np.isfinite(dr_base_arr)):
                raise ValueError(f"dr_baseline_kw 须为长度为 {n} 的有限数值序列")

        # 按需互斥二进制：仅 DR 窗口、负电价或关闭衰减成本时需要
        if not include_degradation_cost:
            mutex_steps = list(range(n))
        else:
            mset = {t for t in range(n) if price[t] < 0.0}
            if has_dr:
                mset.update(range(dr_start, dr_end))
            mutex_steps = sorted(mset)

        segments = soc_degradation_segments(cfg, clip_to_window=True)
        init_temp: Optional[float] = None
        if initial_temp_c is not None:
            init_temp = float(initial_temp_c)
            if not math.isfinite(init_temp):
                raise ValueError(f"initial_temp_c 须为有限数，收到 {initial_temp_c!r}")

        # Phase 3.1：光储充与可平移负荷校验（默认全部关闭）
        pv_cfg = self.cfg.pv
        def_loads = tuple(deferrable_loads) if deferrable_loads is not None else tuple(self.cfg.deferrable_loads)
        for dl in def_loads:
            if not (0 <= int(dl.start_idx) < int(dl.end_idx) <= n):
                raise ValueError(f"可平移负荷 {dl.name!r} 时间窗越界：[{dl.start_idx}, {dl.end_idx})")
            if dl.max_power_kw < 0.0 or dl.energy_kwh < 0.0:
                raise ValueError(f"可平移负荷 {dl.name!r} 功率/电量须非负")
            max_e = dl.max_power_kw * (dl.end_idx - dl.start_idx) * cfg.time_step_hours
            if not dl.flexible and dl.energy_kwh > max_e + 1e-6:
                raise ValueError(f"刚性可平移负荷 {dl.name!r} 需求电量超出窗口最大可供电量")

        pv_arr: Optional[np.ndarray] = None
        if pv_profile_kw is not None:
            pv_arr = normalize_pv_profile(pv_profile_kw, n)

        xfmr_lim: Optional[float] = None
        if transformer_limit_kw is not None:
            xfmr_lim = float(transformer_limit_kw)
            if not math.isfinite(xfmr_lim) or xfmr_lim <= 0.0:
                raise ValueError(f"transformer_limit_kw 须为正有限数，收到 {transformer_limit_kw!r}")
        elif self.cfg.transformer.enable_dynamic_capacity:
            xfmr_lim = float(dem_cfg.transformer_kva * self.cfg.transformer.power_factor)

        eff_allow_exp = bool(pv_cfg.allow_export if allow_export is None else allow_export)
        if export_limit_kw is not None:
            eff_exp_lim = float(export_limit_kw)
            if not math.isfinite(eff_exp_lim) or eff_exp_lim < 0.0:
                raise ValueError(f"export_limit_kw 须为非负有限数，收到 {export_limit_kw!r}")
        else:
            eff_exp_lim = float(pv_cfg.export_limit_kw) if eff_allow_exp else 0.0
        if not eff_allow_exp:
            eff_exp_lim = 0.0

        curt_pen = float(
            pv_cfg.curtail_penalty_yuan_per_kwh
            if curtail_penalty_yuan_per_kwh is None
            else curtail_penalty_yuan_per_kwh
        )
        if not math.isfinite(curt_pen) or curt_pen < 0.0:
            raise ValueError(f"curtail_penalty_yuan_per_kwh 须非负，收到 {curt_pen!r}")

        hvac_arr: Optional[np.ndarray] = None
        if hvac_kw is not None:
            ha = np.asarray(hvac_kw, dtype=float)
            if ha.ndim != 1 or ha.size != n:
                raise ValueError(f"hvac_kw 长度须为 {n}，收到 {ha.size}")
            if not np.isfinite(ha).all() or np.any(ha < 0.0):
                raise ValueError("hvac_kw 须为非负有限数组")
            hvac_arr = ha

        use_mg = (
            pv_arr is not None
            or bool(def_loads)
            or xfmr_lim is not None
            or hvac_arr is not None
            or (eff_allow_exp and eff_exp_lim > 0.0)
        )
        exp_price_arr: Optional[np.ndarray] = None
        grid_mutex: Tuple[int, ...] = ()
        if use_mg:
            if export_price_profile is not None:
                ea = np.asarray(export_price_profile, dtype=float)
                if ea.ndim != 1 or ea.size != n or not np.isfinite(ea).all():
                    raise ValueError(f"export_price_profile 须为长度 {n} 的有限一维数组")
                exp_price_arr = ea
            else:
                exp_price_arr = np.full(n, float(pv_cfg.feed_in_tariff_yuan_per_kwh), dtype=float)
            if eff_exp_lim > 0.0:
                grid_mutex = tuple(
                    t for t in range(n) if exp_price_arr[t] >= price[t] - 1e-9 or price[t] < 0.0
                )

        # Phase 3.3：辅助服务、现货偏差考核与碳感知校验
        anc_cfg = self.cfg.ancillary
        use_anc = bool(anc_cfg.enable_ancillary if enable_ancillary is None else enable_ancillary)
        anc_up = anc_dn = anc_reg = None
        if use_anc:
            def _norm_anc(key: str, default_val: float) -> np.ndarray:
                raw = ancillary_prices.get(key) if ancillary_prices is not None else None
                if raw is None:
                    return np.full(n, float(default_val), dtype=float)
                a = np.asarray(raw, dtype=float)
                if a.ndim != 1 or a.size != n or not np.isfinite(a).all() or np.any(a < 0.0):
                    raise ValueError(f"ancillary_prices[{key!r}] 须为长度 {n} 的非负有限数组")
                return a

            anc_up = _norm_anc("up", anc_cfg.up_reserve_price_yuan_per_kw_h)
            anc_dn = _norm_anc("down", anc_cfg.down_reserve_price_yuan_per_kw_h)
            anc_reg = _norm_anc("reg", anc_cfg.reg_price_yuan_per_kw_h)

        dev_pen = float(
            anc_cfg.deviation_penalty_yuan_per_kwh
            if deviation_penalty_yuan_per_kwh is None
            else deviation_penalty_yuan_per_kwh
        )
        dev_db = float(
            anc_cfg.deviation_deadband_ratio
            if deviation_deadband_ratio is None
            else deviation_deadband_ratio
        )
        if not math.isfinite(dev_pen) or dev_pen < 0.0:
            raise ValueError(f"deviation_penalty_yuan_per_kwh 须非负，收到 {dev_pen!r}")
        if not math.isfinite(dev_db) or dev_db < 0.0:
            raise ValueError(f"deviation_deadband_ratio 须非负，收到 {dev_db!r}")
        da_arr: Optional[np.ndarray] = None
        use_dev = False
        if da_commitment_kw is not None:
            da_tmp = np.asarray(da_commitment_kw, dtype=float)
            if da_tmp.ndim != 1 or da_tmp.size != n or not np.isfinite(da_tmp).all():
                raise ValueError(f"da_commitment_kw 须为长度 {n} 的有限一维数组")
            if dev_pen > 0.0:
                da_arr = da_tmp
                use_dev = True

        c_cfg = self.cfg.carbon
        c_price = float(
            c_cfg.carbon_price_yuan_per_kg
            if carbon_price_yuan_per_kg is None
            else carbon_price_yuan_per_kg
        )
        if not math.isfinite(c_price) or c_price < 0.0:
            raise ValueError(f"carbon_price_yuan_per_kg 须非负，收到 {c_price!r}")
        c_int: Optional[np.ndarray] = None
        if carbon_intensity_profile is not None:
            ci = np.asarray(carbon_intensity_profile, dtype=float)
            if ci.ndim != 1 or ci.size != n or not np.isfinite(ci).all() or np.any(ci < 0.0):
                raise ValueError(f"carbon_intensity_profile 须为长度 {n} 的非负有限一维数组")
            c_int = ci

        return _ProblemInputs(
            price=price,
            ambient=ambient,
            initial_soc=init_soc,
            terminal_soc=resolved_term,
            load_arr=load_arr,
            demand_cap_kw=cap_val,
            dr_start=dr_start,
            dr_end=dr_end,
            dr_req_kw=dr_req_kw,
            dr_subsidy=dr_subsidy,
            dr_type=dr_type,
            has_dr=has_dr,
            dr_baseline_kw=dr_base_arr,
            mutex_steps=mutex_steps,
            segments=segments,
            optimize_demand=opt_demand,
            month_to_date_peak_kw=mtd_peak,
            demand_mode=dem_cfg.mode,
            demand_price=float(dem_cfg.demand_price_yuan_per_kw_month),
            demand_band_kw=float(band_kw),
            demand_over_mult=float(dem_cfg.over_band_price_multiplier),
            demand_weight=float(dem_cfg.demand_penalty_weight),
            initial_temp_c=init_temp,
            use_microgrid=use_mg,
            pv_arr=pv_arr,
            export_price_arr=exp_price_arr,
            deferrable_loads=def_loads,
            transformer_limit_kw=xfmr_lim,
            allow_export=eff_allow_exp,
            export_limit_kw=eff_exp_lim,
            curtail_penalty=curt_pen,
            grid_mutex_steps=grid_mutex,
            use_ancillary=use_anc,
            anc_up_price=anc_up,
            anc_dn_price=anc_dn,
            anc_reg_price=anc_reg,
            reserve_duration_h=float(anc_cfg.reserve_duration_h),
            reg_throughput_alpha=float(anc_cfg.reg_throughput_alpha),
            reg_expected_deg_factor=float(anc_cfg.reg_expected_deg_factor),
            use_deviation=use_dev,
            da_commitment_kw=da_arr,
            deviation_deadband_ratio=dev_db,
            deviation_penalty_yuan_per_kwh=dev_pen,
            carbon_intensity=c_int,
            carbon_price_yuan_per_kg=c_price,
            hvac_arr=hvac_arr,
        )

    # ------------------------------------------------------------------ #
    #  阶段 2A：直连 HiGHS + CSC 批量建模（主力路径）
    # ------------------------------------------------------------------ #
    def _solve_highspy(
        self,
        *,
        inp: _ProblemInputs,
        include_thermal_constraint: bool,
        include_degradation_cost: bool,
        soc_weighted_degradation: bool,
        time_limit_s: float,
        mip_gap: float,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, float, str, bool, _SolveExtras]:
        cfg = self.battery_cfg
        n = cfg.num_steps
        dt = cfg.time_step_hours
        cap = cfg.rated_capacity_kwh
        pmax = cfg.rated_power_kw
        eta_c = cfg.charge_efficiency
        eta_d = cfg.discharge_efficiency
        unit_cost = cfg.total_battery_cost / (2.0 * cap * cfg.cycle_life)
        inf = highspy.kHighsInf

        # -------- 变量索引分配 --------
        off = 0
        idx_pc = list(range(off, off + n))
        off += n
        idx_pd = list(range(off, off + n))
        off += n
        idx_soc = list(range(off, off + n + 1))
        off += n + 1

        idx_t_batt: List[int] = []
        idx_q: List[int] = []
        if include_thermal_constraint:
            idx_t_batt = list(range(off, off + n + 1))
            off += n + 1
            idx_q = list(range(off, off + n))
            off += n

        use_seg_deg = include_degradation_cost and soc_weighted_degradation
        segs = inp.segments
        k_cnt = len(segs)
        widths = [hi - lo for lo, hi, _ in segs]
        coeffs = [c for _, _, c in segs]

        idx_x: List[List[int]] = []
        idx_b: List[List[int]] = []
        idx_dxp: List[List[int]] = []
        idx_dxm: List[List[int]] = []
        if use_seg_deg:
            idx_x = [[off + k_cnt * t + k for k in range(k_cnt)] for t in range(n + 1)]
            off += k_cnt * (n + 1)
            # 常量折叠：t=0 固定，若 terminal_soc 非空则 t=n 也固定
            if k_cnt >= 2:
                idx_b = []
                for t in range(n + 1):
                    if t == 0 or (t == n and inp.terminal_soc is not None):
                        idx_b.append([])
                    else:
                        idx_b.append(list(range(off, off + (k_cnt - 1))))
                        off += k_cnt - 1
            idx_dxp = [[off + k_cnt * t + k for k in range(k_cnt)] for t in range(n)]
            off += k_cnt * n
            idx_dxm = [[off + k_cnt * t + k for k in range(k_cnt)] for t in range(n)]
            off += k_cnt * n

        idx_u: Dict[int, int] = {}
        for t in inp.mutex_steps:
            idx_u[t] = off
            off += 1

        use_dem_epigraph = (
            inp.optimize_demand
            and inp.load_arr is not None
            and inp.demand_mode in ("actual", "contract")
        )
        idx_d_new: Optional[int] = None
        idx_o_new: Optional[int] = None
        if use_dem_epigraph:
            idx_d_new = off
            off += 1
            if inp.demand_mode == "contract":
                idx_o_new = off
                off += 1

        # Phase 3.1：光储充与可平移负荷变量（仅启用微网时分配，零回归）
        idx_g_imp: List[int] = []
        idx_g_exp: List[int] = []
        idx_p_curt: List[int] = []
        idx_p_def: List[Dict[int, int]] = []
        idx_s_def: List[Optional[int]] = []
        idx_z_grid: Dict[int, int] = {}
        if inp.use_microgrid:
            idx_g_imp = list(range(off, off + n))
            off += n
            idx_g_exp = list(range(off, off + n))
            off += n
            idx_p_curt = list(range(off, off + n))
            off += n
            for dl in inp.deferrable_loads:
                dmap = {}
                for t in range(int(dl.start_idx), int(dl.end_idx)):
                    dmap[t] = off
                    off += 1
                idx_p_def.append(dmap)
                if dl.flexible:
                    idx_s_def.append(off)
                    off += 1
                else:
                    idx_s_def.append(None)
            for t in inp.grid_mutex_steps:
                idx_z_grid[t] = off
                off += 1

        # Phase 3.3：辅助服务备用变量与现货偏差 epigraph 变量（均连续，0 新增二进制）
        idx_r_up: List[int] = []
        idx_r_dn: List[int] = []
        idx_r_reg: List[int] = []
        if inp.use_ancillary:
            idx_r_up = list(range(off, off + n))
            off += n
            idx_r_dn = list(range(off, off + n))
            off += n
            idx_r_reg = list(range(off, off + n))
            off += n
        idx_dev_exc: List[int] = []
        if inp.use_deviation:
            idx_dev_exc = list(range(off, off + n))
            off += n

        # 增量 DR 补贴模式变量（仅 has_dr 且提供 dr_baseline_kw 时分配）
        use_dr_inc = inp.has_dr and inp.dr_baseline_kw is not None
        idx_dr_inc: Dict[int, int] = {}
        idx_dr_w: Dict[int, int] = {}
        if use_dr_inc:
            for t in range(inp.dr_start, inp.dr_end):
                idx_dr_inc[t] = off
                off += 1
                idx_dr_w[t] = off
                off += 1

        nvar = off
        col_lb = np.zeros(nvar, dtype=float)
        col_ub = np.full(nvar, inf, dtype=float)
        col_cost = np.zeros(nvar, dtype=float)
        integrality = [highspy.HighsVarType.kContinuous] * nvar

        # -------- 变量边界与目标系数 --------
        col_ub[idx_pc] = pmax
        col_ub[idx_pd] = pmax
        if inp.use_microgrid:
            pv_avail = np.zeros(n, dtype=float) if inp.pv_arr is None else inp.pv_arr
            exp_price = np.zeros(n, dtype=float) if inp.export_price_arr is None else inp.export_price_arr
            col_cost[idx_g_imp] = -inp.price * dt
            col_cost[idx_g_exp] = exp_price * dt
            col_ub[idx_g_exp] = inp.export_limit_kw if inp.allow_export else 0.0
            if inp.transformer_limit_kw is not None:
                col_ub[idx_g_imp] = inp.transformer_limit_kw
            col_ub[idx_p_curt] = pv_avail
            col_cost[idx_p_curt] = -inp.curtail_penalty * dt
            for k, dl in enumerate(inp.deferrable_loads):
                for _t, c_col in idx_p_def[k].items():
                    col_ub[c_col] = float(dl.max_power_kw)
                sc = idx_s_def[k]
                if sc is not None:
                    col_ub[sc] = float(dl.energy_kwh)
                    col_cost[sc] = -float(dl.unserved_penalty_yuan_per_kwh)
            for z_col in idx_z_grid.values():
                col_ub[z_col] = 1.0
                integrality[z_col] = highspy.HighsVarType.kInteger
        else:
            col_cost[idx_pc] = -inp.price * dt
            col_cost[idx_pd] = inp.price * dt

        if inp.has_dr:
            # 无基线默认保持总功率补贴口径；传入 dr_baseline_kw 时按增量 max(0, delta) 计补贴
            for t in range(inp.dr_start, inp.dr_end):
                if inp.dr_type == "valley_filling":
                    col_lb[idx_pc[t]] = inp.dr_req_kw
                    if not use_dr_inc:
                        col_cost[idx_pc[t]] += inp.dr_subsidy * dt
                else:
                    col_lb[idx_pd[t]] = inp.dr_req_kw
                    if not use_dr_inc:
                        col_cost[idx_pd[t]] += inp.dr_subsidy * dt
                if use_dr_inc and inp.dr_baseline_kw is not None:
                    base_t = float(inp.dr_baseline_kw[t])
                    ub_inc = pmax + max(base_t if inp.dr_type == "valley_filling" else -base_t, 0.0)
                    col_ub[idx_dr_inc[t]] = ub_inc
                    col_cost[idx_dr_inc[t]] = inp.dr_subsidy * dt
                    col_ub[idx_dr_w[t]] = 1.0
                    integrality[idx_dr_w[t]] = highspy.HighsVarType.kInteger

        if include_degradation_cost and not soc_weighted_degradation:
            avg_coeff = float(np.mean(list(cfg.degradation_coeff.values())))
            col_cost[idx_pc] -= dt * eta_c * avg_coeff * unit_cost
            col_cost[idx_pd] -= (dt / eta_d) * avg_coeff * unit_cost

        # Phase 3.3：辅助服务目标、现货偏差惩罚与碳感知成本
        avg_deg_coeff = float(np.mean(list(cfg.degradation_coeff.values())))
        reg_deg_per_kw = (
            inp.reg_expected_deg_factor * dt * avg_deg_coeff * unit_cost
            if include_degradation_cost
            else 0.0
        )
        if inp.use_ancillary:
            col_ub[idx_r_up] = pmax
            col_ub[idx_r_dn] = pmax
            col_ub[idx_r_reg] = pmax
            if inp.anc_up_price is not None:
                col_cost[idx_r_up] = inp.anc_up_price * dt
            if inp.anc_dn_price is not None:
                col_cost[idx_r_dn] = inp.anc_dn_price * dt
            if inp.anc_reg_price is not None:
                col_cost[idx_r_reg] = inp.anc_reg_price * dt - reg_deg_per_kw
        if inp.use_deviation:
            col_cost[idx_dev_exc] = -inp.deviation_penalty_yuan_per_kwh * dt
        if inp.carbon_price_yuan_per_kg > 0.0 and inp.carbon_intensity is not None:
            c_term = inp.carbon_price_yuan_per_kg * inp.carbon_intensity * dt
            if inp.use_microgrid:
                col_cost[idx_g_imp] -= c_term
            else:
                col_cost[idx_pc] -= c_term
                col_cost[idx_pd] += c_term

        col_lb[idx_soc] = cfg.soc_min
        col_ub[idx_soc] = cfg.soc_max
        col_lb[idx_soc[0]] = col_ub[idx_soc[0]] = inp.initial_soc
        if inp.terminal_soc is not None:
            col_lb[idx_soc[n]] = col_ub[idx_soc[n]] = inp.terminal_soc

        if include_thermal_constraint:
            t_lb = min(-60.0, float(np.min(inp.ambient)) - 10.0)
            col_lb[idx_t_batt] = t_lb
            col_ub[idx_t_batt] = cfg.temp_normal_max
            # 起始温度若已超正常上限，交由求解器统一判 Infeasible（此处若强改边界会被 clamp）
            t_start = float(inp.ambient[0] if inp.initial_temp_c is None else inp.initial_temp_c)
            if t_start > cfg.temp_normal_max + 1e-9:
                raise ValueError(
                    f"MILP 求解结果不可行（Infeasible）：初始电池温度 {t_start:.2f}℃ "
                    f"已超过正常上限 {cfg.temp_normal_max:.2f}℃"
                )
            col_lb[idx_t_batt[0]] = col_ub[idx_t_batt[0]] = t_start

        if use_seg_deg:
            x0, _ = _fixed_soc_decomp(inp.initial_soc, segs)
            xn = _fixed_soc_decomp(inp.terminal_soc, segs)[0] if inp.terminal_soc is not None else None
            for t in range(n + 1):
                for k in range(k_cnt):
                    col_ub[idx_x[t][k]] = widths[k]
                if t == 0:
                    for k in range(k_cnt):
                        col_lb[idx_x[0][k]] = col_ub[idx_x[0][k]] = x0[k]
                elif t == n and xn is not None:
                    for k in range(k_cnt):
                        col_lb[idx_x[n][k]] = col_ub[idx_x[n][k]] = xn[k]
                elif k_cnt >= 2:
                    for j in range(k_cnt - 1):
                        col_ub[idx_b[t][j]] = 1.0
                        integrality[idx_b[t][j]] = highspy.HighsVarType.kInteger
            for t in range(n):
                for k in range(k_cnt):
                    col_ub[idx_dxp[t][k]] = widths[k]
                    col_ub[idx_dxm[t][k]] = widths[k]
                    c_deg = -float(cap * coeffs[k] * unit_cost)
                    col_cost[idx_dxp[t][k]] = c_deg
                    col_cost[idx_dxm[t][k]] = c_deg

        for u_col in idx_u.values():
            col_ub[u_col] = 1.0
            integrality[u_col] = highspy.HighsVarType.kInteger

        if use_dem_epigraph and idx_d_new is not None:
            col_lb[idx_d_new] = inp.month_to_date_peak_kw
            if inp.demand_mode == "actual":
                col_cost[idx_d_new] = -inp.demand_weight * inp.demand_price
            elif idx_o_new is not None:
                col_lb[idx_o_new] = 0.0
                col_cost[idx_o_new] = -inp.demand_weight * inp.demand_over_mult * inp.demand_price

        # -------- 稀疏约束矩阵装配 --------
        rows: List[int] = []
        cols: List[int] = []
        vals: List[float] = []
        row_lb: List[float] = []
        row_ub: List[float] = []
        r = 0

        def add_row(lb: float, ub: float, c_list: List[int], v_list: List[float]) -> None:
            nonlocal r
            rows.extend([r] * len(c_list))
            cols.extend(c_list)
            vals.extend(v_list)
            row_lb.append(lb)
            row_ub.append(ub)
            r += 1

        c_chg = -dt * eta_c / cap
        c_dis = dt / (eta_d * cap)

        if include_thermal_constraint:
            slopes, intercepts = _heat_chord_lines(cfg, HEAT_PWL_SEGMENTS)
            c_j = cfg.thermal_capacity_kj_k * 1000.0
            heat_coeff = dt * 3600.0 / c_j
            diss_coeff = dt * 3600.0 / (cfg.thermal_resistance_k_w * c_j)
        else:
            slopes = intercepts = np.empty(0)
            heat_coeff = diss_coeff = 0.0

        for t in range(n):
            # SOC 动态方程
            add_row(0.0, 0.0, [idx_soc[t + 1], idx_soc[t], idx_pc[t], idx_pd[t]], [1.0, -1.0, c_chg, c_dis])
            # 功率上限
            add_row(-inf, pmax, [idx_pc[t], idx_pd[t]], [1.0, 1.0])
            # 按需互斥二进制（DR / 负电价 / 无衰减）
            if t in idx_u:
                u_col = idx_u[t]
                add_row(-inf, pmax, [idx_pc[t], u_col], [1.0, pmax])
                add_row(-inf, 0.0, [idx_pd[t], u_col], [1.0, -pmax])
            # 热约束（弦上连续上镜图）
            if include_thermal_constraint:
                for j in range(len(slopes)):
                    s_j = float(slopes[j])
                    add_row(float(intercepts[j]), inf, [idx_q[t], idx_pc[t], idx_pd[t]], [1.0, -s_j, -s_j])
                add_row(
                    float(diss_coeff * inp.ambient[t]),
                    float(diss_coeff * inp.ambient[t]),
                    [idx_t_batt[t + 1], idx_t_batt[t], idx_q[t]],
                    [1.0, -(1.0 - diss_coeff), -heat_coeff],
                )
            # 分段积分吞吐方程
            if use_seg_deg:
                for k in range(k_cnt):
                    add_row(
                        0.0,
                        0.0,
                        [idx_x[t + 1][k], idx_x[t][k], idx_dxp[t][k], idx_dxm[t][k]],
                        [1.0, -1.0, -1.0, 1.0],
                    )
            # 需量上限与月度最大需量 epigraph
            if inp.use_microgrid:
                pv_t = 0.0 if inp.pv_arr is None else float(inp.pv_arr[t])
                ld_t = 0.0 if inp.load_arr is None else float(inp.load_arr[t])
                hv_t = 0.0 if inp.hvac_arr is None else float(inp.hvac_arr[t])
                c_bal = [idx_g_imp[t], idx_g_exp[t], idx_pc[t], idx_pd[t], idx_p_curt[t]]
                v_bal = [1.0, -1.0, -1.0, 1.0, -1.0]
                for k in range(len(inp.deferrable_loads)):
                    dc = idx_p_def[k].get(t)
                    if dc is not None:
                        c_bal.append(dc)
                        v_bal.append(-1.0)
                add_row(ld_t + hv_t - pv_t, ld_t + hv_t - pv_t, c_bal, v_bal)
                if t in idx_z_grid:
                    big_m_imp = (
                        float(inp.transformer_limit_kw)
                        if inp.transformer_limit_kw is not None
                        else max(1e5, float(ld_t + pmax + 1e4))
                    )
                    big_m_exp = min(
                        float(inp.export_limit_kw),
                        max(1e5, float(pv_t + pmax + 1e4)),
                    )
                    zc = idx_z_grid[t]
                    add_row(-inf, big_m_imp, [idx_g_imp[t], zc], [1.0, big_m_imp])
                    add_row(-inf, 0.0, [idx_g_exp[t], zc], [1.0, -big_m_exp])
                if inp.demand_cap_kw is not None:
                    add_row(-inf, float(inp.demand_cap_kw), [idx_g_imp[t]], [1.0])
                if use_dem_epigraph and idx_d_new is not None:
                    add_row(0.0, inf, [idx_d_new, idx_g_imp[t]], [1.0, -1.0])
            else:
                if inp.demand_cap_kw is not None and inp.load_arr is not None:
                    add_row(-inf, float(inp.demand_cap_kw - inp.load_arr[t]), [idx_pc[t], idx_pd[t]], [1.0, -1.0])
                # 月度最大需量联合优化 epigraph：d_new - pc[t] + pd[t] >= load[t]
                if use_dem_epigraph and idx_d_new is not None and inp.load_arr is not None:
                    add_row(float(inp.load_arr[t]), inf, [idx_d_new, idx_pc[t], idx_pd[t]], [1.0, -1.0, 1.0])

            # Phase 3.3：辅助服务功率包络与 SOC 余量硬耦合（步首与步末均不得越界）
            if inp.use_ancillary:
                c_up = inp.reserve_duration_h / (eta_d * cap)
                c_dn = inp.reserve_duration_h * eta_c / cap
                alpha = inp.reg_throughput_alpha
                add_row(-inf, pmax, [idx_pd[t], idx_pc[t], idx_r_up[t], idx_r_reg[t]], [1.0, -1.0, 1.0, 1.0])
                add_row(-inf, pmax, [idx_pc[t], idx_pd[t], idx_r_dn[t], idx_r_reg[t]], [1.0, -1.0, 1.0, 1.0])
                add_row(cfg.soc_min, inf, [idx_soc[t], idx_r_up[t], idx_r_reg[t]], [1.0, -c_up, -c_up * alpha])
                add_row(-inf, cfg.soc_max, [idx_soc[t], idx_r_dn[t], idx_r_reg[t]], [1.0, c_dn, c_dn * alpha])
                add_row(cfg.soc_min, inf, [idx_soc[t + 1], idx_r_up[t], idx_r_reg[t]], [1.0, -c_up, -c_up * alpha])
                add_row(-inf, cfg.soc_max, [idx_soc[t + 1], idx_r_dn[t], idx_r_reg[t]], [1.0, c_dn, c_dn * alpha])
            # 增量 DR 补贴精确线性化：dr_inc = max(0, delta)
            if use_dr_inc and t in idx_dr_inc and inp.dr_baseline_kw is not None:
                base_t = float(inp.dr_baseline_kw[t])
                big_m = pmax + abs(base_t)
                di_c = idx_dr_inc[t]
                dw_c = idx_dr_w[t]
                if inp.dr_type == "valley_filling":
                    ub_inc = pmax + max(base_t, 0.0)
                    add_row(-inf, 0.0, [di_c, dw_c], [1.0, -ub_inc])
                    add_row(-inf, big_m + base_t, [di_c, idx_pc[t], idx_pd[t], dw_c], [1.0, -1.0, 1.0, big_m])
                else:
                    ub_inc = pmax + max(-base_t, 0.0)
                    add_row(-inf, 0.0, [di_c, dw_c], [1.0, -ub_inc])
                    add_row(-inf, big_m - base_t, [di_c, idx_pd[t], idx_pc[t], dw_c], [1.0, -1.0, 1.0, big_m])
            # Phase 3.3：现货日前/实时偏差考核死区 epigraph
            if inp.use_deviation and inp.da_commitment_kw is not None:
                da_t = float(inp.da_commitment_kw[t])
                db_t = inp.deviation_deadband_ratio * abs(da_t)
                add_row(-inf, da_t + db_t, [idx_pd[t], idx_pc[t], idx_dev_exc[t]], [1.0, -1.0, -1.0])
                add_row(-inf, -da_t + db_t, [idx_pc[t], idx_pd[t], idx_dev_exc[t]], [1.0, -1.0, -1.0])

        if inp.use_microgrid:
            for k, dl in enumerate(inp.deferrable_loads):
                c_dl = list(idx_p_def[k].values())
                v_dl = [dt] * len(c_dl)
                sc = idx_s_def[k]
                if sc is not None:
                    c_dl.append(sc)
                    v_dl.append(1.0)
                add_row(float(dl.energy_kwh), float(dl.energy_kwh), c_dl, v_dl)

        if use_dem_epigraph and idx_d_new is not None and idx_o_new is not None:
            # 合同制超额部分：o_new - d_new >= -band_kw
            add_row(-inp.demand_band_kw, inf, [idx_o_new, idx_d_new], [1.0, -1.0])

        if use_seg_deg:
            soc_base = segs[0][0]
            for t in range(n + 1):
                if t == 0 or (t == n and inp.terminal_soc is not None):
                    continue
                add_row(soc_base, soc_base, [idx_soc[t]] + idx_x[t], [1.0] + [-1.0] * k_cnt)
                for j in range(k_cnt - 1):
                    bj = idx_b[t][j]
                    add_row(0.0, inf, [idx_x[t][j], bj], [1.0, -widths[j]])
                    add_row(-inf, 0.0, [idx_x[t][j + 1], bj], [1.0, -widths[j + 1]])
                    if j >= 1:
                        add_row(-inf, 0.0, [bj, idx_b[t][j - 1]], [1.0, -1.0])

        mat = sparse.csc_matrix((np.asarray(vals, dtype=float), (rows, cols)), shape=(r, nvar))
        lp = highspy.HighsLp()
        lp.num_col_ = nvar
        lp.num_row_ = r
        lp.sense_ = highspy.ObjSense.kMaximize
        lp.col_cost_ = col_cost
        lp.col_lower_ = col_lb
        lp.col_upper_ = col_ub
        lp.row_lower_ = np.asarray(row_lb, dtype=float)
        lp.row_upper_ = np.asarray(row_ub, dtype=float)
        lp.integrality_ = integrality
        lp.a_matrix_.format_ = highspy.MatrixFormat.kColwise
        lp.a_matrix_.start_ = mat.indptr
        lp.a_matrix_.index_ = mat.indices
        lp.a_matrix_.value_ = mat.data

        h = highspy.Highs()
        h.setOptionValue("output_flag", False)
        h.setOptionValue("mip_rel_gap", mip_gap)
        h.setOptionValue("time_limit", time_limit_s)
        # threads=1：由上层 ThreadPoolExecutor 精确控制物理核并发，避免线程过度订阅
        h.setOptionValue("threads", 1)
        h.setOptionValue("random_seed", 42)
        h.passModel(lp)
        h.run()

        ms = h.getModelStatus()
        info = h.getInfo()
        primal_ok = info.primal_solution_status == highspy.SolutionStatus.kSolutionStatusFeasible
        time_limit_hit = False

        if ms == highspy.HighsModelStatus.kOptimal:
            status_str = "Optimal"
        elif ms == highspy.HighsModelStatus.kInfeasible:
            raise ValueError(
                "MILP 求解结果不可行（Infeasible）：请检查 DR 目标功率是否超过额定功率、"
                "SOC 区间/终值约束是否自洽、热约束是否过严、"
                "需量上限是否低于负荷峰值减去可放电能力"
            )
        elif ms == highspy.HighsModelStatus.kTimeLimit:
            if not primal_ok:
                raise ValueError(
                    f"MILP 未能求出任何可行解（状态: TimeLimit）：时限 {time_limit_s}s 内未找到可行解"
                )
            _log.warning("MILP 命中时限（%.1fs），使用可行次优解并标注", time_limit_s)
            status_str = "Stopped (time limit, feasible incumbent)"
            time_limit_hit = True
        else:
            if not primal_ok:
                raise ValueError(f"MILP 未能求出任何可行解（状态: {ms.name}）")
            _log.warning("MILP 非最优解：status=%s，使用可行次优解并标注", ms.name)
            status_str = ms.name
            time_limit_hit = True

        sol = np.asarray(h.getSolution().col_value, dtype=float)
        charge_p = np.maximum(sol[idx_pc], 0.0)
        discharge_p = np.maximum(sol[idx_pd], 0.0)
        soc_val = np.clip(sol[idx_soc], 0.0, 1.0)

        deg_obj = 0.0
        if use_seg_deg:
            for t in range(n):
                for k in range(k_cnt):
                    deg_obj += (sol[idx_dxp[t][k]] + sol[idx_dxm[t][k]]) * cap * coeffs[k] * unit_cost
        elif include_degradation_cost:
            avg_coeff = float(np.mean(list(cfg.degradation_coeff.values())))
            deg_obj = float(np.sum(charge_p * dt * eta_c + discharge_p * dt / eta_d) * avg_coeff * unit_cost)

        extras = _SolveExtras()
        if inp.use_microgrid:
            def_kw = np.zeros(n, dtype=float)
            unserved = 0.0
            for k in range(len(inp.deferrable_loads)):
                for t, c_col in idx_p_def[k].items():
                    def_kw[t] += max(0.0, float(sol[c_col]))
                sc = idx_s_def[k]
                if sc is not None:
                    unserved += max(0.0, float(sol[sc]))
            extras = _SolveExtras(
                grid_import_kw=np.maximum(sol[idx_g_imp], 0.0),
                grid_export_kw=np.maximum(sol[idx_g_exp], 0.0),
                pv_curtail_kw=np.maximum(sol[idx_p_curt], 0.0),
                deferrable_kw=def_kw,
                deferrable_unserved_kwh=float(unserved),
            )
        if inp.use_ancillary:
            extras.r_up_kw = np.maximum(sol[idx_r_up], 0.0)
            extras.r_dn_kw = np.maximum(sol[idx_r_dn], 0.0)
            extras.r_reg_kw = np.maximum(sol[idx_r_reg], 0.0)
        if inp.use_deviation:
            extras.dev_exc_kw = np.maximum(sol[idx_dev_exc], 0.0)
        return charge_p, discharge_p, soc_val, float(deg_obj), status_str, time_limit_hit, extras

    # ------------------------------------------------------------------ #
    #  阶段 2B：PuLP 回退路径（与 highspy 路径数学模型完全同源）
    # ------------------------------------------------------------------ #
    def _solve_pulp(
        self,
        *,
        inp: _ProblemInputs,
        include_thermal_constraint: bool,
        include_degradation_cost: bool,
        soc_weighted_degradation: bool,
        time_limit_s: int,
        mip_gap: float,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, float, str, bool, _SolveExtras]:  # pragma: no cover
        cfg = self.battery_cfg
        n = cfg.num_steps
        dt = cfg.time_step_hours
        cap = cfg.rated_capacity_kwh
        pmax = cfg.rated_power_kw
        eta_c = cfg.charge_efficiency
        eta_d = cfg.discharge_efficiency
        unit_cost = cfg.total_battery_cost / (2.0 * cap * cfg.cycle_life)

        prob = pulp.LpProblem("EnergyStorageScheduling", pulp.LpMaximize)
        P_charge = [pulp.LpVariable(f"P_charge_{t}", lowBound=0, upBound=pmax) for t in range(n)]
        P_discharge = [pulp.LpVariable(f"P_discharge_{t}", lowBound=0, upBound=pmax) for t in range(n)]
        SOC = [pulp.LpVariable(f"SOC_{t}", lowBound=cfg.soc_min, upBound=cfg.soc_max) for t in range(n + 1)]

        mg_g_imp: List[Any] = []
        mg_g_exp: List[Any] = []
        mg_curt: List[Any] = []
        mg_def: List[Dict[int, Any]] = []
        mg_slack: List[Optional[Any]] = []
        if inp.use_microgrid:
            pv_avail = np.zeros(n, dtype=float) if inp.pv_arr is None else inp.pv_arr
            exp_price = np.zeros(n, dtype=float) if inp.export_price_arr is None else inp.export_price_arr
            exp_ub = float(inp.export_limit_kw) if inp.allow_export else 0.0
            mg_g_imp = [
                pulp.LpVariable(f"g_imp_{t}", lowBound=0, upBound=inp.transformer_limit_kw)
                for t in range(n)
            ]
            mg_g_exp = [pulp.LpVariable(f"g_exp_{t}", lowBound=0, upBound=exp_ub) for t in range(n)]
            mg_curt = [pulp.LpVariable(f"p_curt_{t}", lowBound=0, upBound=float(pv_avail[t])) for t in range(n)]
            unserved_terms = []
            for k, dl in enumerate(inp.deferrable_loads):
                dmap = {
                    t: pulp.LpVariable(f"p_def_{k}_{t}", lowBound=0, upBound=float(dl.max_power_kw))
                    for t in range(int(dl.start_idx), int(dl.end_idx))
                }
                mg_def.append(dmap)
                if dl.flexible:
                    sv = pulp.LpVariable(f"s_def_{k}", lowBound=0, upBound=float(dl.energy_kwh))
                    mg_slack.append(sv)
                    unserved_terms.append(sv * float(dl.unserved_penalty_yuan_per_kwh))
                    prob += pulp.lpSum(list(dmap.values())) * dt + sv == float(dl.energy_kwh)
                else:
                    mg_slack.append(None)
                    prob += pulp.lpSum(list(dmap.values())) * dt == float(dl.energy_kwh)
            arb_expr = pulp.lpSum([
                (mg_g_exp[t] * float(exp_price[t]) - mg_g_imp[t] * float(inp.price[t])
                 - mg_curt[t] * float(inp.curtail_penalty)) * dt
                for t in range(n)
            ]) - (pulp.lpSum(unserved_terms) if unserved_terms else 0)
        else:
            arb_expr = pulp.lpSum([(P_discharge[t] - P_charge[t]) * float(inp.price[t]) * dt for t in range(n)])
        dr_expr: object = 0
        if inp.has_dr:
            # 无基线默认保持总功率补贴口径；传入 dr_baseline_kw 时按增量 max(0, delta) 计补贴
            if inp.dr_baseline_kw is not None:
                dr_terms = []
                for t in range(inp.dr_start, inp.dr_end):
                    base_t = float(inp.dr_baseline_kw[t])
                    big_m = pmax + abs(base_t)
                    is_val = inp.dr_type == "valley_filling"
                    ub_inc = pmax + max(base_t if is_val else -base_t, 0.0)
                    di = pulp.LpVariable(f"dr_inc_{t}", lowBound=0, upBound=ub_inc)
                    dw = pulp.LpVariable(f"dr_w_{t}", cat="Binary")
                    prob += di <= ub_inc * dw
                    if is_val:
                        prob += P_charge[t] >= inp.dr_req_kw
                        prob += di <= P_charge[t] - P_discharge[t] + base_t + big_m * (1 - dw)
                    else:
                        prob += P_discharge[t] >= inp.dr_req_kw
                        prob += di <= P_discharge[t] - P_charge[t] - base_t + big_m * (1 - dw)
                    dr_terms.append(di * inp.dr_subsidy * dt)
                dr_expr = pulp.lpSum(dr_terms)
            elif inp.dr_type == "valley_filling":
                dr_expr = pulp.lpSum([P_charge[t] * inp.dr_subsidy * dt for t in range(inp.dr_start, inp.dr_end)])
                for t in range(inp.dr_start, inp.dr_end):
                    prob += P_charge[t] >= inp.dr_req_kw
            else:
                dr_expr = pulp.lpSum([P_discharge[t] * inp.dr_subsidy * dt for t in range(inp.dr_start, inp.dr_end)])
                for t in range(inp.dr_start, inp.dr_end):
                    prob += P_discharge[t] >= inp.dr_req_kw

        deg_expr: object = 0
        if include_degradation_cost and soc_weighted_degradation:
            segs = inp.segments
            k_cnt = len(segs)
            widths = [hi - lo for lo, hi, _ in segs]
            coeffs = [c for _, _, c in segs]
            x = [[pulp.LpVariable(f"x_{t}_{k}", lowBound=0, upBound=widths[k]) for k in range(k_cnt)]
                 for t in range(n + 1)]
            dxp = [[pulp.LpVariable(f"dxp_{t}_{k}", lowBound=0, upBound=widths[k]) for k in range(k_cnt)]
                   for t in range(n)]
            dxm = [[pulp.LpVariable(f"dxm_{t}_{k}", lowBound=0, upBound=widths[k]) for k in range(k_cnt)]
                   for t in range(n)]
            x0, _ = _fixed_soc_decomp(inp.initial_soc, segs)
            xn = _fixed_soc_decomp(inp.terminal_soc, segs)[0] if inp.terminal_soc is not None else None
            for k in range(k_cnt):
                prob += x[0][k] == x0[k]
                if xn is not None:
                    prob += x[n][k] == xn[k]
            for t in range(n + 1):
                if t == 0 or (t == n and xn is not None):
                    continue
                prob += SOC[t] == segs[0][0] + pulp.lpSum(x[t])
                prev_b = None
                for j in range(k_cnt - 1):
                    bj = pulp.LpVariable(f"b_{t}_{j}", cat="Binary")
                    prob += x[t][j] >= widths[j] * bj
                    prob += x[t][j + 1] <= widths[j + 1] * bj
                    if prev_b is not None:
                        prob += bj <= prev_b
                    prev_b = bj
            terms = []
            for t in range(n):
                for k in range(k_cnt):
                    prob += x[t + 1][k] - x[t][k] == dxp[t][k] - dxm[t][k]
                    terms.append((dxp[t][k] + dxm[t][k]) * (cap * coeffs[k] * unit_cost))
            deg_expr = pulp.lpSum(terms)
        elif include_degradation_cost:
            avg_coeff = float(np.mean(list(cfg.degradation_coeff.values())))
            deg_expr = pulp.lpSum([
                (P_charge[t] * dt * eta_c + P_discharge[t] * dt / eta_d) * avg_coeff * unit_cost
                for t in range(n)
            ])

        dem_expr: object = 0
        use_dem_epigraph = (
            inp.optimize_demand
            and inp.load_arr is not None
            and inp.demand_mode in ("actual", "contract")
        )
        d_new_var = None
        if use_dem_epigraph:
            d_new_var = pulp.LpVariable("D_new", lowBound=inp.month_to_date_peak_kw)
            if inp.demand_mode == "actual":
                dem_expr = inp.demand_weight * inp.demand_price * (d_new_var - inp.month_to_date_peak_kw)
            else:
                o_new_var = pulp.LpVariable("O_new", lowBound=0.0)
                prob += o_new_var >= d_new_var - inp.demand_band_kw
                o_mtd = max(0.0, inp.month_to_date_peak_kw - inp.demand_band_kw)
                dem_expr = inp.demand_weight * inp.demand_over_mult * inp.demand_price * (o_new_var - o_mtd)

        # Phase 3.3：PuLP 同源辅助服务 / 偏差考核 / 碳感知
        anc_expr: object = 0
        R_up: List[Any] = []
        R_dn: List[Any] = []
        R_reg: List[Any] = []
        avg_deg_coeff = float(np.mean(list(cfg.degradation_coeff.values())))
        reg_deg_per_kw = (
            inp.reg_expected_deg_factor * dt * avg_deg_coeff * unit_cost
            if include_degradation_cost
            else 0.0
        )
        if inp.use_ancillary:
            R_up = [pulp.LpVariable(f"R_up_{t}", lowBound=0, upBound=pmax) for t in range(n)]
            R_dn = [pulp.LpVariable(f"R_dn_{t}", lowBound=0, upBound=pmax) for t in range(n)]
            R_reg = [pulp.LpVariable(f"R_reg_{t}", lowBound=0, upBound=pmax) for t in range(n)]
            p_up = inp.anc_up_price if inp.anc_up_price is not None else np.zeros(n)
            p_dn = inp.anc_dn_price if inp.anc_dn_price is not None else np.zeros(n)
            p_reg = inp.anc_reg_price if inp.anc_reg_price is not None else np.zeros(n)
            anc_expr = pulp.lpSum([
                R_up[t] * float(p_up[t]) * dt
                + R_dn[t] * float(p_dn[t]) * dt
                + R_reg[t] * (float(p_reg[t]) * dt - reg_deg_per_kw)
                for t in range(n)
            ])
        dev_expr: object = 0
        dev_exc: List[Any] = []
        if inp.use_deviation:
            dev_exc = [pulp.LpVariable(f"dev_exc_{t}", lowBound=0) for t in range(n)]
            dev_expr = pulp.lpSum([dev_exc[t] * inp.deviation_penalty_yuan_per_kwh * dt for t in range(n)])
        carbon_expr: object = 0
        if inp.carbon_price_yuan_per_kg > 0.0 and inp.carbon_intensity is not None:
            if inp.use_microgrid:
                carbon_expr = pulp.lpSum([
                    mg_g_imp[t] * float(inp.carbon_intensity[t]) * inp.carbon_price_yuan_per_kg * dt
                    for t in range(n)
                ])
            else:
                carbon_expr = pulp.lpSum([
                    (P_charge[t] - P_discharge[t]) * float(inp.carbon_intensity[t]) * inp.carbon_price_yuan_per_kg * dt
                    for t in range(n)
                ])

        prob += arb_expr + dr_expr + anc_expr - deg_expr - dem_expr - dev_expr - carbon_expr
        prob += SOC[0] == inp.initial_soc
        if inp.terminal_soc is not None:
            prob += SOC[n] == inp.terminal_soc

        mutex_set = set(inp.mutex_steps)
        if include_thermal_constraint:
            t_start = float(inp.ambient[0] if inp.initial_temp_c is None else inp.initial_temp_c)
            if t_start > cfg.temp_normal_max + 1e-9:
                raise ValueError(
                    f"MILP 求解结果不可行（Infeasible）：初始电池温度 {t_start:.2f}℃ "
                    f"已超过正常上限 {cfg.temp_normal_max:.2f}℃"
                )
            slopes, intercepts = _heat_chord_lines(cfg, HEAT_PWL_SEGMENTS)
            t_lb = min(-60.0, float(np.min(inp.ambient)) - 10.0)
            T_batt = [pulp.LpVariable(f"T_batt_{t}", lowBound=t_lb, upBound=cfg.temp_normal_max) for t in range(n + 1)]
            Q_var = [pulp.LpVariable(f"Q_{t}", lowBound=0) for t in range(n)]
            prob += T_batt[0] == t_start
            c_j = cfg.thermal_capacity_kj_k * 1000.0
            heat_coeff = dt * 3600.0 / c_j
            diss_coeff = dt * 3600.0 / (cfg.thermal_resistance_k_w * c_j)
        else:
            slopes = intercepts = np.empty(0)
            T_batt = Q_var = []
            heat_coeff = diss_coeff = 0.0

        for t in range(n):
            prob += SOC[t + 1] == SOC[t] + P_charge[t] * dt * eta_c / cap - P_discharge[t] * dt / (eta_d * cap)
            prob += P_charge[t] + P_discharge[t] <= pmax
            if t in mutex_set:
                u = pulp.LpVariable(f"u_{t}", cat="Binary")
                prob += P_charge[t] <= pmax * (1 - u)
                prob += P_discharge[t] <= pmax * u
            if include_thermal_constraint:
                for j in range(len(slopes)):
                    prob += Q_var[t] >= float(slopes[j]) * (P_charge[t] + P_discharge[t]) + float(intercepts[j])
                prob += T_batt[t + 1] == T_batt[t] + heat_coeff * Q_var[t] - diss_coeff * (
                    T_batt[t] - float(inp.ambient[t])
                )
            if inp.use_microgrid:
                pv_t = 0.0 if inp.pv_arr is None else float(inp.pv_arr[t])
                ld_t = 0.0 if inp.load_arr is None else float(inp.load_arr[t])
                hv_t = 0.0 if inp.hvac_arr is None else float(inp.hvac_arr[t])
                def_sum = pulp.lpSum([mg_def[k][t] for k in range(len(inp.deferrable_loads)) if t in mg_def[k]])
                prob += (
                    mg_g_imp[t] - mg_g_exp[t]
                    == ld_t + hv_t + def_sum + P_charge[t] - P_discharge[t] - (pv_t - mg_curt[t])
                )
                if t in inp.grid_mutex_steps:
                    big_m_imp = (
                        float(inp.transformer_limit_kw)
                        if inp.transformer_limit_kw is not None
                        else max(1e5, float(ld_t + pmax + 1e4))
                    )
                    big_m_exp = min(float(inp.export_limit_kw), max(1e5, float(pv_t + pmax + 1e4)))
                    z = pulp.LpVariable(f"z_grid_{t}", cat="Binary")
                    prob += mg_g_imp[t] <= big_m_imp * (1 - z)
                    prob += mg_g_exp[t] <= big_m_exp * z
                if inp.demand_cap_kw is not None:
                    prob += mg_g_imp[t] <= inp.demand_cap_kw
                if d_new_var is not None:
                    prob += d_new_var >= mg_g_imp[t]
            else:
                if inp.demand_cap_kw is not None and inp.load_arr is not None:
                    prob += float(inp.load_arr[t]) + P_charge[t] - P_discharge[t] <= inp.demand_cap_kw
                if d_new_var is not None and inp.load_arr is not None:
                    prob += d_new_var >= float(inp.load_arr[t]) + P_charge[t] - P_discharge[t]
            if inp.use_ancillary:
                c_up = inp.reserve_duration_h / (eta_d * cap)
                c_dn = inp.reserve_duration_h * eta_c / cap
                alpha = inp.reg_throughput_alpha
                prob += P_discharge[t] - P_charge[t] + R_up[t] + R_reg[t] <= pmax
                prob += P_charge[t] - P_discharge[t] + R_dn[t] + R_reg[t] <= pmax
                prob += SOC[t] - c_up * (R_up[t] + alpha * R_reg[t]) >= cfg.soc_min
                prob += SOC[t] + c_dn * (R_dn[t] + alpha * R_reg[t]) <= cfg.soc_max
                prob += SOC[t + 1] - c_up * (R_up[t] + alpha * R_reg[t]) >= cfg.soc_min
                prob += SOC[t + 1] + c_dn * (R_dn[t] + alpha * R_reg[t]) <= cfg.soc_max
            if inp.use_deviation and inp.da_commitment_kw is not None:
                da_t = float(inp.da_commitment_kw[t])
                db_t = inp.deviation_deadband_ratio * abs(da_t)
                prob += P_discharge[t] - P_charge[t] - dev_exc[t] <= da_t + db_t
                prob += P_charge[t] - P_discharge[t] - dev_exc[t] <= -da_t + db_t

        time_limit_hit = False
        try:
            status = prob.solve(pulp.PULP_CBC_CMD(msg=0, timeLimit=time_limit_s, gapRel=mip_gap))
        except TypeError:
            status = prob.solve(pulp.PULP_CBC_CMD(msg=0, timeLimit=time_limit_s))
        status_str = pulp.LpStatus[status]
        if status_str == "Infeasible":
            raise ValueError("MILP 求解结果不可行（Infeasible）")
        if status_str in ("Undefined", "Not Solved"):
            if any(pulp.value(P_charge[t]) is not None for t in range(n)):
                status_str = "Stopped (time limit, feasible incumbent)"
                time_limit_hit = True
            else:
                raise ValueError(f"MILP 未能求出任何可行解（状态: {status_str}）")
        elif status_str != "Optimal":
            time_limit_hit = True

        charge_p = np.maximum(np.array([pulp.value(P_charge[t]) or 0.0 for t in range(n)]), 0.0)
        discharge_p = np.maximum(np.array([pulp.value(P_discharge[t]) or 0.0 for t in range(n)]), 0.0)
        soc_val = np.clip(np.array([pulp.value(SOC[t]) or 0.0 for t in range(n + 1)]), 0.0, 1.0)
        deg_obj = float(pulp.value(deg_expr) or 0.0) if not isinstance(deg_expr, (int, float)) else float(deg_expr)
        extras = _SolveExtras()
        if inp.use_microgrid:
            def_kw = np.zeros(n, dtype=float)
            unserved = 0.0
            for k in range(len(inp.deferrable_loads)):
                for t, var in mg_def[k].items():
                    def_kw[t] += max(0.0, float(pulp.value(var) or 0.0))
                sv = mg_slack[k]
                if sv is not None:
                    unserved += max(0.0, float(pulp.value(sv) or 0.0))
            extras = _SolveExtras(
                grid_import_kw=np.maximum(np.array([pulp.value(mg_g_imp[t]) or 0.0 for t in range(n)]), 0.0),
                grid_export_kw=np.maximum(np.array([pulp.value(mg_g_exp[t]) or 0.0 for t in range(n)]), 0.0),
                pv_curtail_kw=np.maximum(np.array([pulp.value(mg_curt[t]) or 0.0 for t in range(n)]), 0.0),
                deferrable_kw=def_kw,
                deferrable_unserved_kwh=float(unserved),
            )
        if inp.use_ancillary:
            extras.r_up_kw = np.maximum(np.array([pulp.value(R_up[t]) or 0.0 for t in range(n)]), 0.0)
            extras.r_dn_kw = np.maximum(np.array([pulp.value(R_dn[t]) or 0.0 for t in range(n)]), 0.0)
            extras.r_reg_kw = np.maximum(np.array([pulp.value(R_reg[t]) or 0.0 for t in range(n)]), 0.0)
        if inp.use_deviation:
            extras.dev_exc_kw = np.maximum(np.array([pulp.value(dev_exc[t]) or 0.0 for t in range(n)]), 0.0)
        return charge_p, discharge_p, soc_val, deg_obj, status_str, time_limit_hit, extras

    # ------------------------------------------------------------------ #
    #  阶段 3：结果装配与后验自检
    # ------------------------------------------------------------------ #
    def _build_result(
        self,
        *,
        inp: _ProblemInputs,
        charge_power: np.ndarray,
        discharge_power: np.ndarray,
        soc_values: np.ndarray,
        deg_obj: float,
        solver_status: str,
        time_limit_hit: bool,
        mip_gap: float,
        extras: Optional[_SolveExtras] = None,
    ) -> ScheduleResult:
        dt = self.battery_cfg.time_step_hours
        cap = self.battery_cfg.rated_capacity_kwh
        net_power = discharge_power - charge_power

        charge_energy = float(np.sum(charge_power) * dt)
        discharge_energy = float(np.sum(discharge_power) * dt)
        arbitrage_rev = float(np.sum(net_power * inp.price * dt))

        thermal_result = self.thermal_model.simulate_full_day(
            net_power,
            inp.ambient,
            initial_temp=float(inp.ambient[0] if inp.initial_temp_c is None else inp.initial_temp_c),
            initial_soc=inp.initial_soc,
        )
        deg_result = self.degradation_model.compute_degradation_from_power(
            net_power, initial_soc=inp.initial_soc, time_step_hours=dt
        )
        degradation_cost_actual = float(deg_result.degradation_cost_yuan)
        equivalent_cycles = float(deg_result.equivalent_cycles)

        dr_rev = 0.0
        if inp.has_dr:
            if inp.dr_baseline_kw is not None:
                base_seg = inp.dr_baseline_kw[inp.dr_start:inp.dr_end]
                net_seg = net_power[inp.dr_start:inp.dr_end]
                raw_delta = (base_seg - net_seg) if inp.dr_type == "valley_filling" else (net_seg - base_seg)
                eff_seg = np.maximum(0.0, raw_delta)
            else:
                # 默认无基线口径：按 DR 窗内总同向功率计补贴
                eff_seg = (
                    charge_power[inp.dr_start:inp.dr_end]
                    if inp.dr_type == "valley_filling"
                    else discharge_power[inp.dr_start:inp.dr_end]
                )
            dr_rev = float(np.sum(eff_seg) * dt * inp.dr_subsidy)

        pv_used_kwh = 0.0
        pv_curtailed_kwh = 0.0
        self_cons = 0.0
        def_unserved = 0.0
        backfeed_steps = 0
        mg_bill = 0.0
        g_imp_out: Optional[np.ndarray] = None
        g_exp_out: Optional[np.ndarray] = None
        def_sched_out: Optional[np.ndarray] = None

        if inp.use_microgrid and extras is not None and extras.grid_import_kw is not None:
            g_imp_out = extras.grid_import_kw
            g_exp_out = extras.grid_export_kw if extras.grid_export_kw is not None else np.zeros_like(g_imp_out)
            def_sched_out = extras.deferrable_kw
            def_unserved = extras.deferrable_unserved_kwh
            pv_avail = np.zeros_like(g_imp_out) if inp.pv_arr is None else inp.pv_arr
            p_curt = extras.pv_curtail_kw if extras.pv_curtail_kw is not None else np.zeros_like(g_imp_out)
            pv_avail_kwh = float(np.sum(pv_avail) * dt)
            pv_curtailed_kwh = float(np.sum(p_curt) * dt)
            pv_used_kwh = max(0.0, pv_avail_kwh - pv_curtailed_kwh)
            self_cons = (pv_used_kwh / pv_avail_kwh) if pv_avail_kwh > 1e-6 else 0.0
            backfeed_steps = check_backfeed_violation(
                g_exp_out, limit_kw=inp.export_limit_kw if inp.allow_export else 0.0
            )
            exp_p = np.zeros_like(inp.price) if inp.export_price_arr is None else inp.export_price_arr
            mg_bill = float(np.sum((g_imp_out * inp.price - g_exp_out * exp_p) * dt))
            grid_peak = float(np.max(g_imp_out))
            new_month_peak = max(inp.month_to_date_peak_kw, grid_peak)
            demand_delta = (
                incremental_demand_charge(inp.month_to_date_peak_kw, new_month_peak, cfg=self.cfg.demand)
                if inp.optimize_demand
                else 0.0
            )
        else:
            grid_peak = 0.0 if inp.load_arr is None else float(np.max(inp.load_arr - net_power))
            new_month_peak = max(inp.month_to_date_peak_kw, grid_peak) if inp.load_arr is not None else 0.0
            demand_delta = (
                incremental_demand_charge(inp.month_to_date_peak_kw, new_month_peak, cfg=self.cfg.demand)
                if inp.optimize_demand and inp.load_arr is not None
                else 0.0
            )
        # Phase 3.3：辅助服务收入、偏差罚金与碳核算
        anc_rev = 0.0
        reg_deg_yuan = 0.0
        dev_pen_yuan = 0.0
        r_up_out: Optional[np.ndarray] = None
        r_dn_out: Optional[np.ndarray] = None
        r_reg_out: Optional[np.ndarray] = None
        if inp.use_ancillary and extras is not None and extras.r_up_kw is not None:
            r_up_out = extras.r_up_kw
            r_dn_out = extras.r_dn_kw if extras.r_dn_kw is not None else np.zeros_like(r_up_out)
            r_reg_out = extras.r_reg_kw if extras.r_reg_kw is not None else np.zeros_like(r_up_out)
            p_up = inp.anc_up_price if inp.anc_up_price is not None else np.zeros_like(inp.price)
            p_dn = inp.anc_dn_price if inp.anc_dn_price is not None else np.zeros_like(inp.price)
            p_reg = inp.anc_reg_price if inp.anc_reg_price is not None else np.zeros_like(inp.price)
            anc_rev = float(np.sum((r_up_out * p_up + r_dn_out * p_dn + r_reg_out * p_reg) * dt))
            unit_cost = self.battery_cfg.total_battery_cost / (2.0 * cap * self.battery_cfg.cycle_life)
            avg_c = float(np.mean(list(self.battery_cfg.degradation_coeff.values())))
            reg_deg_yuan = float(np.sum(r_reg_out) * inp.reg_expected_deg_factor * dt * avg_c * unit_cost)
        if inp.use_deviation and extras is not None and extras.dev_exc_kw is not None:
            dev_pen_yuan = float(np.sum(extras.dev_exc_kw) * inp.deviation_penalty_yuan_per_kwh * dt)
        carbon_kg = 0.0
        carbon_cost = 0.0
        if inp.carbon_intensity is not None:
            if inp.use_microgrid and g_imp_out is not None:
                carbon_kg = float(np.sum(g_imp_out * inp.carbon_intensity * dt))
            elif inp.load_arr is not None:
                carbon_kg = float(np.sum(np.maximum(0.0, inp.load_arr - net_power) * inp.carbon_intensity * dt))
            else:
                carbon_kg = float(np.sum((-net_power) * inp.carbon_intensity * dt))
            carbon_cost = carbon_kg * inp.carbon_price_yuan_per_kg

        net_rev = (
            arbitrage_rev + dr_rev + anc_rev
            - degradation_cost_actual - reg_deg_yuan
            - demand_delta - dev_pen_yuan
        )

        soc_recomputed, violations = self._replay_soc(charge_power, discharge_power, inp.initial_soc)
        balance_err = float(np.max(np.abs(soc_recomputed - soc_values)) * cap)

        return ScheduleResult(
            charge_power_kw=charge_power,
            discharge_power_kw=discharge_power,
            net_power_kw=net_power,
            soc=soc_values,
            battery_temp_c=thermal_result["temperature_c"],
            arbitrage_revenue_yuan=round(arbitrage_rev, 2),
            degradation_cost_yuan=round(degradation_cost_actual, 2),
            net_revenue_yuan=round(net_rev, 2),
            charge_energy_kwh=round(charge_energy, 2),
            discharge_energy_kwh=round(discharge_energy, 2),
            max_battery_temp_c=round(thermal_result["max_temperature_c"], 2),
            equivalent_cycles=round(equivalent_cycles, 4),
            solver_status=solver_status,
            terminal_soc=round(float(soc_values[-1]), 4),
            energy_balance_error_kwh=round(balance_err, 4),
            dr_revenue_yuan=round(dr_rev, 2),
            soc_violation_steps=int(violations),
            degradation_in_objective_yuan=round(deg_obj, 2),
            time_limit_hit=bool(time_limit_hit),
            mip_gap_pct=round(mip_gap * 100, 3),
            grid_peak_kw=grid_peak,
            demand_cap_kw=float(inp.demand_cap_kw or 0.0),
            demand_charge_delta_yuan=round(demand_delta, 2),
            new_month_peak_kw=round(new_month_peak, 2),
            pv_used_kwh=round(pv_used_kwh, 2),
            pv_curtailed_kwh=round(pv_curtailed_kwh, 2),
            self_consumption_rate=round(self_cons, 4),
            deferrable_unserved_kwh=round(def_unserved, 2),
            backfeed_violation_steps=int(backfeed_steps),
            microgrid_bill_yuan=round(mg_bill, 2),
            grid_import_kw=g_imp_out,
            grid_export_kw=g_exp_out,
            deferrable_schedule_kw=def_sched_out,
            ancillary_revenue_yuan=round(anc_rev, 2),
            expected_reg_deg_yuan=round(reg_deg_yuan, 2),
            deviation_penalty_yuan=round(dev_pen_yuan, 2),
            carbon_cost_yuan=round(carbon_cost, 2),
            carbon_emission_kg=round(carbon_kg, 2),
            reserve_up_kw=r_up_out,
            reserve_down_kw=r_dn_out,
            reserve_reg_kw=r_reg_out,
            hvac_included_in_grid=bool(inp.hvac_arr is not None and inp.use_microgrid),
        )

    # ------------------------------------------------------------------ #
    #  能量守恒自检
    # ------------------------------------------------------------------ #
    def _replay_soc(self, charge_power, discharge_power, initial_soc):
        """按充放电功率重放 SOC，返回 (轨迹, 越界步数)。正确实现下越界应为 0。"""
        cap = self.battery_cfg.rated_capacity_kwh
        dt = self.battery_cfg.time_step_hours
        eta_c = self.battery_cfg.charge_efficiency
        eta_d = self.battery_cfg.discharge_efficiency
        n = len(charge_power)
        soc = np.zeros(n + 1, dtype=float)
        soc[0] = float(initial_soc)
        violations = 0
        for t in range(n):
            soc[t + 1] = (
                soc[t]
                + float(charge_power[t]) * dt * eta_c / cap
                - float(discharge_power[t]) * dt / (eta_d * cap)
            )
            if soc[t + 1] > self.battery_cfg.soc_max + 1e-6 or soc[t + 1] < self.battery_cfg.soc_min - 1e-6:
                violations += 1
        return soc, violations

    # ------------------------------------------------------------------ #
    #  基准策略（谷充尖放，严格时间因果律 + 能量守恒）
    # ------------------------------------------------------------------ #
    def baseline_strategy(
        self,
        price_profile: np.ndarray,
        ambient_temp_profile: Optional[np.ndarray] = None,
        initial_soc: float = 0.5,
        terminal_soc: Optional[float] | str = "cyclic",
    ) -> ScheduleResult:
        """谷段充电、非谷段内按电价降序放电，严格遵循时间因果律与 SOC 边界。"""
        cfg = self.battery_cfg
        n = cfg.num_steps
        dt = cfg.time_step_hours
        cap = cfg.rated_capacity_kwh
        pmax = cfg.rated_power_kw
        eta_c = cfg.charge_efficiency
        eta_d = cfg.discharge_efficiency
        soc_min, soc_max = cfg.soc_min, cfg.soc_max

        price = np.asarray(price_profile, dtype=float)
        if price.ndim != 1 or price.size != n or not np.isfinite(price).all():
            raise ValueError(f"price_profile 须为长度 {n} 且无 NaN/Inf 的一维数组")
        if ambient_temp_profile is None:
            ambient = np.full(n, float(self.cfg.ambient_temp_c), dtype=float)
        else:
            ambient = np.asarray(ambient_temp_profile, dtype=float)
            if ambient.ndim != 1 or ambient.size != n or not np.isfinite(ambient).all():
                raise ValueError(f"ambient_temp_profile 须为长度 {n} 且无 NaN/Inf 的一维数组")

        init_soc = float(initial_soc)
        if not math.isfinite(init_soc) or not (soc_min - 1e-9 <= init_soc <= soc_max + 1e-9):
            raise ValueError(f"initial_soc={initial_soc!r} 超出允许区间 [{soc_min}, {soc_max}]")
        init_soc = min(max(init_soc, soc_min), soc_max)

        resolved_term: Optional[float]
        if terminal_soc == "cyclic":
            resolved_term = init_soc
        elif terminal_soc is None:
            resolved_term = None
        elif isinstance(terminal_soc, bool):
            raise ValueError(f"terminal_soc 不能是布尔值，收到 {terminal_soc!r}")
        else:
            resolved_term = float(terminal_soc)
            if not math.isfinite(resolved_term) or not (soc_min - 1e-9 <= resolved_term <= soc_max + 1e-9):
                raise ValueError(f"terminal_soc={resolved_term!r} 超出允许区间 [{soc_min}, {soc_max}]")
            resolved_term = min(max(resolved_term, soc_min), soc_max)

        charge_power = np.zeros(n, dtype=float)
        discharge_power = np.zeros(n, dtype=float)

        valley_price = float(np.min(price))
        is_valley = price <= valley_price + 1e-9
        # 后缀谷段最大可充电量（SOC 口径），用于保证非谷段提前放电后未来仍可充回终值
        max_chg_soc_per_step = pmax * dt * eta_c / cap
        suffix_chg_soc = np.zeros(n + 1, dtype=float)
        for t in range(n - 1, -1, -1):
            suffix_chg_soc[t] = suffix_chg_soc[t + 1] + (max_chg_soc_per_step if is_valley[t] else 0.0)

        # 按连续谷段 / 非谷段因果推进：每个连续非谷段内部无充电，可按电价降序优先尖峰放电
        soc = init_soc
        i = 0
        while i < n:
            if is_valley[i]:
                while i < n and is_valley[i]:
                    room_kwh = (soc_max - soc) * cap
                    if room_kwh > 1e-9:
                        p = min(pmax, room_kwh / (dt * eta_c))
                        if p > 1e-9:
                            charge_power[i] = p
                            soc += p * dt * eta_c / cap
                    i += 1
            else:
                seg_start = i
                while i < n and not is_valley[i]:
                    i += 1
                seg_end = i
                floor_soc = (
                    max(soc_min, resolved_term - suffix_chg_soc[seg_end])
                    if resolved_term is not None
                    else soc_min
                )
                order = sorted(range(seg_start, seg_end), key=lambda t: (-price[t], t))
                for t in order:
                    avail_kwh = (soc - floor_soc) * cap * eta_d
                    if avail_kwh <= 1e-9:
                        break
                    p = min(pmax, avail_kwh / dt)
                    if p <= 1e-9:
                        break
                    discharge_power[t] = p
                    soc -= p * dt / (eta_d * cap)

        soc_values, violations = self._replay_soc(charge_power, discharge_power, init_soc)
        net_power = discharge_power - charge_power
        charge_energy = float(np.sum(charge_power) * dt)
        discharge_energy = float(np.sum(discharge_power) * dt)
        arbitrage_rev = float(np.sum(net_power * price * dt))

        thermal_result = self.thermal_model.simulate_full_day(
            net_power, ambient, initial_temp=float(ambient[0]), initial_soc=init_soc
        )
        deg_result = self.degradation_model.compute_degradation_from_power(
            net_power, initial_soc=init_soc, time_step_hours=dt
        )
        balance_err = float(np.max(np.abs(soc_values - deg_result.soc_trajectory)) * cap)
        net_rev = arbitrage_rev - float(deg_result.degradation_cost_yuan)

        return ScheduleResult(
            charge_power_kw=charge_power,
            discharge_power_kw=discharge_power,
            net_power_kw=net_power,
            soc=soc_values,
            battery_temp_c=thermal_result["temperature_c"],
            arbitrage_revenue_yuan=round(arbitrage_rev, 2),
            degradation_cost_yuan=round(float(deg_result.degradation_cost_yuan), 2),
            net_revenue_yuan=round(net_rev, 2),
            charge_energy_kwh=round(charge_energy, 2),
            discharge_energy_kwh=round(discharge_energy, 2),
            max_battery_temp_c=round(thermal_result["max_temperature_c"], 2),
            equivalent_cycles=round(float(deg_result.equivalent_cycles), 4),
            solver_status="Baseline",
            terminal_soc=round(float(soc_values[-1]), 4),
            energy_balance_error_kwh=round(balance_err, 4),
            soc_violation_steps=int(violations),
        )


def compute_carbon_pareto(
    agent: StorageOptimizationAgent,
    *,
    price_profile: np.ndarray,
    carbon_intensity_profile: np.ndarray,
    ambient_temp_profile: Optional[np.ndarray] = None,
    load_profile_kw: Optional[np.ndarray] = None,
    lambdas: Sequence[float] = (0.0, 0.2, 0.5, 1.0, 2.0, 5.0),
    mip_gap: float = 0.0,
) -> List[Dict[str, float]]:
    """扫描内部碳价 lambda 生成「纯经济成本 vs 碳排」Pareto 前沿。"""
    pts: List[Dict[str, float]] = []
    dt = agent.battery_cfg.time_step_hours
    base_load_bill = (
        float(np.sum(np.asarray(load_profile_kw, dtype=float) * np.asarray(price_profile, dtype=float) * dt))
        if load_profile_kw is not None
        else 0.0
    )
    for lam in lambdas:
        lam_f = max(0.0, float(lam))
        res = agent.optimize(
            price_profile=price_profile,
            ambient_temp_profile=ambient_temp_profile,
            load_profile_kw=load_profile_kw,
            carbon_intensity_profile=carbon_intensity_profile,
            carbon_price_yuan_per_kg=lam_f,
            mip_gap=mip_gap,
        )
        # 纯经济成本（不含碳惩罚）随 lambda 增大非减、碳排非增
        econ_cost = base_load_bill - res.net_revenue_yuan
        pts.append({
            "lambda_carbon": round(lam_f, 4),
            "carbon_emission_kg": round(res.carbon_emission_kg, 2),
            "econ_cost_yuan": round(econ_cost, 2),
            "net_revenue_yuan": round(res.net_revenue_yuan, 2),
            "arbitrage_revenue_yuan": round(res.arbitrage_revenue_yuan, 2),
        })
    return pts
