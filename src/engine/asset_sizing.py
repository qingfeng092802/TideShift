# -*- coding: utf-8 -*-
"""规划期储能容量选型与全生命周期财务评估引擎（Phase 3.2，零外部新增依赖）。

利用 HiGHS 单次 ~150 ms 与 GIL 释放特性，在物理核线程池上并发评估
(MW, MWh, 可选 PV kWp) 候选网格，耦合电芯保修循环寿命与 SOH 容量衰减曲线，
输出 NPV / IRR / 静态与动态回收期 / LCOS 与 3×3 敏感度矩阵。
"""
from __future__ import annotations

import math
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from src.agents.storage_optimization_agent import StorageOptimizationAgent
from src.models.battery_degradation_model import capacity_fade_curve, effective_life_years
from src.models.pv_model import generate_pv_profile
from src.utils.config import CONFIG, SystemConfig
from src.utils.demand_charge import demand_saving_yuan


@dataclass(frozen=True)
class FinancialParams:
    """财务评估假设（所有金额单位：元）。"""
    capex_per_kwh: float = 800.0
    capex_per_kw: float = 400.0
    pv_capex_per_kwp: float = 3200.0
    opex_ratio: float = 0.015
    discount_rate: float = 0.06
    price_escalation_pct: float = 0.0
    salvage_ratio: float = 0.05
    project_years: int = 12
    annual_hvac_opex_yuan: float = 0.0


@dataclass
class SizingCandidate:
    """单个容量候选方案的运行与财务结果。"""
    power_mw: float
    duration_h: float
    energy_mwh: float
    pv_kwp: float
    capex_yuan: float
    year1_arbitrage_yuan: float
    year1_pv_saving_yuan: float
    year1_demand_saving_yuan: float
    year1_opex_yuan: float
    year1_net_cashflow_yuan: float
    annual_eq_cycles: float
    annual_discharge_kwh: float
    effective_life_years: float
    warranty_capped: bool
    npv_yuan: float
    irr_pct: Optional[float]
    static_payback_years: Optional[float]
    dynamic_payback_years: Optional[float]
    lcos_yuan_per_kwh: Optional[float]
    cashflows: List[float] = field(default_factory=list)


@dataclass
class SizingReport:
    """容量选型完整报告（含最优方案与 3×3 敏感度矩阵）。"""
    annualized_from_days: int
    rep_days_used: int
    candidates: List[SizingCandidate]
    best: Optional[SizingCandidate]
    sensitivity_matrix: Dict[str, object]
    elapsed_s: float

    def to_dict(self) -> Dict[str, object]:
        return {
            "annualized_from_days": self.annualized_from_days,
            "rep_days_used": self.rep_days_used,
            "elapsed_s": round(self.elapsed_s, 2),
            "best": asdict(self.best) if self.best is not None else None,
            "candidates": [asdict(c) for c in self.candidates],
            "sensitivity_matrix": self.sensitivity_matrix,
        }


def compute_npv(cashflows: Sequence[float], discount_rate: float) -> float:
    """计算净现值（t=0 为初始投资现金流，通常为负）。"""
    r = float(discount_rate)
    if r <= -1.0:
        raise ValueError(f"discount_rate 须大于 -1，收到 {discount_rate!r}")
    return float(sum(float(cf) / ((1.0 + r) ** t) for t, cf in enumerate(cashflows)))


def compute_irr(cashflows: Sequence[float], *, tol: float = 1e-8, max_iter: int = 120) -> Optional[float]:
    """计算内部收益率（小数形式，如 0.12 表示 12%）；无唯一变号实根时返回 None。"""
    cfs = [float(x) for x in cashflows]
    if len(cfs) < 2:
        return None
    if not (any(c < 0 for c in cfs) and any(c > 0 for c in cfs)):
        return None

    def _f(r: float) -> float:
        return sum(c / ((1.0 + r) ** t) for t, c in enumerate(cfs))

    lo, hi = -0.90, 5.0
    f_lo, f_hi = _f(lo), _f(hi)
    if not (math.isfinite(f_lo) and math.isfinite(f_hi)):
        return None
    if f_lo * f_hi > 0:
        return None
    for _ in range(max_iter):
        mid = 0.5 * (lo + hi)
        f_mid = _f(mid)
        if abs(f_mid) < tol or abs(hi - lo) < tol:
            return mid
        if f_lo * f_mid <= 0:
            hi, f_hi = mid, f_mid
        else:
            lo, f_lo = mid, f_mid
    return 0.5 * (lo + hi)


def compute_payback_years(cashflows: Sequence[float], discount_rate: float = 0.0) -> Optional[float]:
    """计算静态（discount_rate=0）或动态回收期（年）；项目期内未回本返回 None。"""
    cum = 0.0
    for t, cf in enumerate(cashflows):
        pv = float(cf) / ((1.0 + float(discount_rate)) ** t)
        prev = cum
        cum += pv
        if t > 0 and cum >= 0.0 and pv > 0.0:
            return float((t - 1) + (-prev) / pv)
    return None


def compute_lcos(
    capex_yuan: float,
    annual_opex: Sequence[float],
    annual_discharge_kwh: Sequence[float],
    discount_rate: float,
    *,
    salvage_yuan: float = 0.0,
) -> Optional[float]:
    """计算平准化度电储能成本 LCOS（元/kWh）。"""
    n = min(len(annual_opex), len(annual_discharge_kwh))
    if n <= 0:
        return None
    r = float(discount_rate)
    pv_cost = float(capex_yuan)
    pv_energy = 0.0
    for t in range(1, n + 1):
        disc = (1.0 + r) ** t
        pv_cost += float(annual_opex[t - 1]) / disc
        pv_energy += float(annual_discharge_kwh[t - 1]) / disc
    pv_cost -= float(salvage_yuan) / ((1.0 + r) ** n)
    if pv_energy <= 1e-6:
        return None
    return float(pv_cost / pv_energy)


def select_representative_days(
    df: pd.DataFrame,
    *,
    max_days: int = 24,
    expected_steps: int = 96,
) -> Tuple[List[Tuple[pd.DataFrame, float]], int]:
    """按 (month, is_weekend) 提取中位典型日，并将权重总和严格归一化至 365 天。"""
    if df.empty:
        raise ValueError("输入负荷数据集为空，无法提取典型日")
    work = df.copy()
    work["timestamp"] = pd.to_datetime(work["timestamp"])
    work["_date"] = work["timestamp"].dt.date
    work["_month"] = work["timestamp"].dt.month
    work["_wknd"] = (work["timestamp"].dt.dayofweek >= 5).astype(int)

    day_meta = []
    for d, g in work.groupby("_date"):
        if len(g) != expected_steps:
            continue
        day_meta.append((d, int(g["_month"].iloc[0]), int(g["_wknd"].iloc[0]), float(g["load_kw"].mean()), g))
    total_days = len(day_meta)
    if total_days == 0:
        raise ValueError(f"数据集没有包含完整 {expected_steps} 步的日期")

    buckets: Dict[Tuple[int, int], list] = {}
    for item in day_meta:
        buckets.setdefault((item[1], item[2]), []).append(item)

    chosen: List[Tuple[pd.DataFrame, float]] = []
    for _key, items in sorted(buckets.items()):
        items_sorted = sorted(items, key=lambda x: x[3])
        rep = items_sorted[len(items_sorted) // 2][4].sort_values("timestamp")
        weight = len(items) * 365.0 / total_days
        chosen.append((rep[["timestamp", "load_kw", "price_yuan_per_kwh", "ambient_temp_c"]].copy(), weight))

    if len(chosen) > max_days:
        chosen = chosen[:max_days]
        scale = 365.0 / sum(w for _, w in chosen)
        chosen = [(d, w * scale) for d, w in chosen]
    return chosen, total_days


def _build_cashflows(
    *,
    capex: float,
    year1_gross_saving: float,
    year1_opex: float,
    annual_discharge_kwh: float,
    eff_life: float,
    fin: FinancialParams,
    eol_soh_ratio: float,
) -> Tuple[List[float], List[float], List[float]]:
    years = max(1, int(fin.project_years))
    fade = capacity_fade_curve(years, eol_soh_ratio=eol_soh_ratio, life_years=eff_life)
    esc = float(fin.price_escalation_pct) / 100.0
    cfs = [-capex]
    opex_list: List[float] = []
    dis_list: List[float] = []
    for y in range(years):
        # 超出有效寿命后需考虑残值与容量折损，简化按 EOL 系数折算
        factor = float(fade[y]) if y < eff_life else float(eol_soh_ratio)
        gross_y = year1_gross_saving * factor * ((1.0 + esc) ** y)
        opex_y = year1_opex
        cf_y = gross_y - opex_y
        if y == years - 1:
            cf_y += capex * float(fin.salvage_ratio)
        cfs.append(cf_y)
        opex_list.append(opex_y)
        dis_list.append(annual_discharge_kwh * factor)
    return cfs, opex_list, dis_list


def _sensitivity_matrix(
    best: Optional[SizingCandidate],
    fin: FinancialParams,
    eol_soh_ratio: float,
) -> Dict[str, object]:
    if best is None:
        return {"capex_scales": [], "spread_scales": [], "npv_grid": []}
    capex_scales = [0.85, 1.0, 1.15]
    spread_scales = [0.85, 1.0, 1.15]
    y1_gross = best.year1_arbitrage_yuan + best.year1_pv_saving_yuan + best.year1_demand_saving_yuan
    grid = []
    for cs in capex_scales:
        row = []
        capex_s = best.capex_yuan * cs
        for ss in spread_scales:
            cfs, _, _ = _build_cashflows(
                capex=capex_s,
                year1_gross_saving=y1_gross * ss,
                year1_opex=best.year1_opex_yuan,
                annual_discharge_kwh=best.annual_discharge_kwh,
                eff_life=best.effective_life_years,
                fin=fin,
                eol_soh_ratio=eol_soh_ratio,
            )
            row.append(round(compute_npv(cfs, fin.discount_rate), 0))
        grid.append(row)
    return {"capex_scales": capex_scales, "spread_scales": spread_scales, "npv_grid": grid}


def run_asset_sizing(
    df: pd.DataFrame,
    *,
    power_mw_grid: Sequence[float] = (0.5, 1.0, 1.5, 2.0),
    duration_hours_grid: Sequence[float] = (1.0, 2.0, 3.0),
    pv_kwp: float = 0.0,
    base_cfg: Optional[SystemConfig] = None,
    fin: Optional[FinancialParams] = None,
    max_rep_days: int = 24,
    include_demand_saving: bool = False,
    max_workers: Optional[int] = None,
    executor: Optional[ThreadPoolExecutor] = None,
) -> SizingReport:
    """并发运行容量选型网格并按 NPV 降序返回方案排名。"""
    import time

    t0 = time.perf_counter()
    cfg0 = base_cfg or CONFIG
    fp = fin or FinancialParams()
    rep_days, total_days = select_representative_days(
        df, max_days=max_rep_days, expected_steps=int(cfg0.battery.num_steps),
    )
    dt = float(cfg0.battery.time_step_hours)
    workers = max_workers or min(8, max(1, (os.cpu_count() or 2) // 2))

    # 预处理典型日数组与基线峰值（避免线程重复 slice DataFrame）
    day_inputs = []
    no_stor_peak = 0.0
    for day_df, w in rep_days:
        loads = day_df["load_kw"].to_numpy(dtype=float)
        prices = day_df["price_yuan_per_kwh"].to_numpy(dtype=float)
        amb = day_df["ambient_temp_c"].to_numpy(dtype=float)
        pv = generate_pv_profile(day_df["timestamp"], capacity_kwp=pv_kwp, cfg=cfg0.pv) if pv_kwp > 0 else None
        no_stor_peak = max(no_stor_peak, float(np.max(loads)))
        day_inputs.append((loads, prices, amb, pv, float(w)))

    candidates: List[SizingCandidate] = []
    for p_mw in power_mw_grid:
        p_kw = float(p_mw) * 1000.0
        if p_kw <= 0:
            raise ValueError(f"power_mw_grid 须全为正数，收到 {p_mw!r}")
        for dur_h in duration_hours_grid:
            dur = float(dur_h)
            if dur <= 0:
                raise ValueError(f"duration_hours_grid 须全为正数，收到 {dur_h!r}")
            cap_kwh = p_kw * dur
            # 按等比例放大集装箱热容与缩小热阻/内阻以维持合理 C-rate 温升特性
            cap_scale = max(0.1, cap_kwh / CONFIG.battery.rated_capacity_kwh)
            p_scale = max(0.1, p_kw / CONFIG.battery.rated_power_kw)
            cand_batt = replace(
                cfg0.battery,
                rated_power_kw=p_kw,
                rated_capacity_kwh=cap_kwh,
                total_battery_cost=cap_kwh * fp.capex_per_kwh,
                battery_cost_per_kwh=fp.capex_per_kwh,
                thermal_capacity_kj_k=cfg0.battery.thermal_capacity_kj_k * cap_scale,
                thermal_resistance_k_w=cfg0.battery.thermal_resistance_k_w / p_scale,
                internal_resistance_ohm=cfg0.battery.internal_resistance_ohm / p_scale,
            )
            cand_cfg = replace(
                cfg0,
                battery=cand_batt,
                demand=replace(cfg0.demand, optimize_demand_charge=include_demand_saving),
            )

            def _solve_one(item, _cfg=cand_cfg):
                loads, prices, amb, pv, w = item
                opt = StorageOptimizationAgent(_cfg)
                res = opt.optimize(
                    price_profile=prices,
                    ambient_temp_profile=amb,
                    load_profile_kw=loads if (include_demand_saving or pv is not None) else None,
                    optimize_demand=include_demand_saving,
                    pv_profile_kw=pv,
                    allow_export=False if pv is not None else None,
                )
                return res, w, loads, prices

            if executor is not None:
                outs = list(executor.map(_solve_one, day_inputs))
            else:
                with ThreadPoolExecutor(
                    max_workers=min(workers, len(day_inputs)), thread_name_prefix="sizing"
                ) as pool:
                    outs = list(pool.map(_solve_one, day_inputs))

            y1_arb = 0.0
            y1_pv = 0.0
            y1_cyc = 0.0
            y1_dis = 0.0
            with_stor_peak = 0.0
            for res, w, loads, prices in outs:
                y1_arb += float(res.arbitrage_revenue_yuan) * w
                y1_dis += float(res.discharge_energy_kwh) * w
                y1_cyc += float(res.equivalent_cycles) * w
                if pv_kwp > 0 and res.grid_import_kw is not None:
                    base_bill = float(np.sum(loads * prices * dt))
                    # 分离光伏贡献 = (基线电费 - 微网电费) - 储能纯套利收益
                    y1_pv += max(0.0, (base_bill - res.microgrid_bill_yuan) - res.arbitrage_revenue_yuan) * w
                    with_stor_peak = max(with_stor_peak, float(np.max(res.grid_import_kw)))
                else:
                    with_stor_peak = max(with_stor_peak, float(np.max(loads - res.net_power_kw)))

            y1_dem = (
                max(0.0, demand_saving_yuan(no_stor_peak, with_stor_peak, cfg=cand_cfg.demand) * 12.0)
                if include_demand_saving
                else 0.0
            )
            eff_life, capped = effective_life_years(y1_cyc, warranty=cfg0.warranty)
            capex = cap_kwh * fp.capex_per_kwh + p_kw * fp.capex_per_kw + max(0.0, pv_kwp) * fp.pv_capex_per_kwp
            y1_opex = capex * fp.opex_ratio + fp.annual_hvac_opex_yuan
            y1_gross = y1_arb + y1_pv + y1_dem
            cfs, opex_list, dis_list = _build_cashflows(
                capex=capex,
                year1_gross_saving=y1_gross,
                year1_opex=y1_opex,
                annual_discharge_kwh=y1_dis,
                eff_life=eff_life,
                fin=fp,
                eol_soh_ratio=cfg0.warranty.eol_soh_ratio,
            )
            irr = compute_irr(cfs)
            spb = compute_payback_years(cfs, 0.0)
            dpb = compute_payback_years(cfs, fp.discount_rate)
            lcos = compute_lcos(
                capex, opex_list, dis_list, fp.discount_rate, salvage_yuan=capex * fp.salvage_ratio,
            )
            candidates.append(SizingCandidate(
                power_mw=round(float(p_mw), 3),
                duration_h=round(dur, 2),
                energy_mwh=round(cap_kwh / 1000.0, 3),
                pv_kwp=round(float(pv_kwp), 1),
                capex_yuan=round(capex, 2),
                year1_arbitrage_yuan=round(y1_arb, 2),
                year1_pv_saving_yuan=round(y1_pv, 2),
                year1_demand_saving_yuan=round(y1_dem, 2),
                year1_opex_yuan=round(y1_opex, 2),
                year1_net_cashflow_yuan=round(y1_gross - y1_opex, 2),
                annual_eq_cycles=round(y1_cyc, 2),
                annual_discharge_kwh=round(y1_dis, 1),
                effective_life_years=eff_life,
                warranty_capped=capped,
                npv_yuan=round(compute_npv(cfs, fp.discount_rate), 2),
                irr_pct=round(irr * 100.0, 2) if irr is not None else None,
                static_payback_years=round(spb, 2) if spb is not None else None,
                dynamic_payback_years=round(dpb, 2) if dpb is not None else None,
                lcos_yuan_per_kwh=round(lcos, 4) if lcos is not None else None,
                cashflows=[round(x, 2) for x in cfs],
            ))

    candidates.sort(key=lambda c: c.npv_yuan, reverse=True)
    best = candidates[0] if candidates else None
    sens = _sensitivity_matrix(best, fp, cfg0.warranty.eol_soh_ratio)
    return SizingReport(
        annualized_from_days=total_days,
        rep_days_used=len(day_inputs),
        candidates=candidates,
        best=best,
        sensitivity_matrix=sens,
        elapsed_s=time.perf_counter() - t0,
    )
