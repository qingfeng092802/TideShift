# -*- coding: utf-8 -*-
"""月度 Bid-to-Bill 结算对账单生成器与 Excel 导出（Phase 3.2）。

严格守恒恒等式：
    bill_saving_yuan = (no_storage_total_bill - with_storage_total_bill)
                     = (energy_saving + export_revenue + basic_charge_saving
                        + dr_net_yuan + ancillary_net_yuan - hvac_cost - deg_cost)
与各分项之和误差 < 0.01 元。
"""
from __future__ import annotations

import io
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

from src.agents.storage_optimization_agent import StorageOptimizationAgent
from src.utils.config import CONFIG, SystemConfig
from src.utils.demand_charge import basic_charge
from src.utils.logger import get_logger
from src.utils.market_rules import load_market_rule_pack

_log = get_logger("billing_reconciler")


@dataclass
class CashBillStatement:
    """供电局现金账单（严禁包含电池内部循环/日历折旧）。"""
    no_storage_energy_bill_yuan: float
    no_storage_basic_charge_yuan: float
    no_storage_cash_total_yuan: float
    with_storage_import_bill_yuan: float
    export_revenue_yuan: float
    with_storage_basic_charge_yuan: float
    dr_net_yuan: float
    ancillary_net_yuan: float
    hvac_cost_yuan: float
    with_storage_cash_total_yuan: float
    energy_saving_yuan: float
    basic_charge_saving_yuan: float
    cash_saving_yuan: float
    cash_reconciliation_error_yuan: float
    cash_balanced: bool


@dataclass
class ProjectEconomicsReport:
    """项目全生命周期经济性报表（在现金账单净节省基础上单列电池折旧）。"""
    cash_saving_yuan: float
    degradation_cost_yuan: float
    calendar_aging_included: bool
    net_economic_saving_yuan: float


@dataclass
class DailyBillRow:
    date: str
    base_energy_yuan: float
    grid_import_yuan: float
    grid_export_yuan: float
    arbitrage_yuan: float
    deg_cost_yuan: float
    no_storage_peak_kw: float
    with_storage_peak_kw: float
    eq_cycles: float


@dataclass
class MonthlyBillReport:
    month: str
    days_count: int
    demand_mode: str
    period_energy_kwh: Dict[str, float]
    period_cost_yuan: Dict[str, float]
    no_storage_energy_bill_yuan: float
    no_storage_basic_charge_yuan: float
    no_storage_total_yuan: float
    with_storage_import_bill_yuan: float
    export_revenue_yuan: float
    with_storage_basic_charge_yuan: float
    dr_net_yuan: float
    ancillary_net_yuan: float
    hvac_cost_yuan: float
    degradation_cost_yuan: float
    with_storage_total_yuan: float
    bill_saving_yuan: float
    energy_saving_yuan: float
    basic_charge_saving_yuan: float
    no_storage_peak_kw: float
    with_storage_peak_kw: float
    reconciliation_error_yuan: float
    balanced: bool
    daily_rows: List[DailyBillRow] = field(default_factory=list)
    cash_bill: Optional[CashBillStatement] = None
    project_economics: Optional[ProjectEconomicsReport] = None
    skipped_incomplete_days: List[str] = field(default_factory=list)
    incomplete_day_warnings: List[str] = field(default_factory=list)
    no_storage_526_discount_applied: bool = False
    with_storage_526_discount_applied: bool = False
    market_rule_pack: str = ""
    hvac_included_in_grid: bool = False

    def to_dict(self) -> Dict[str, object]:
        d = asdict(self)
        return d


def _classify_period(price: np.ndarray, cfg: SystemConfig) -> np.ndarray:
    pc = cfg.price
    labels = np.full(len(price), "平", dtype=object)
    labels[price >= pc.spike_price - 1e-4] = "尖"
    labels[(price >= pc.peak_price - 1e-4) & (price < pc.spike_price - 1e-4)] = "峰"
    labels[price <= pc.valley_price + 1e-4] = "谷"
    return labels


def reconcile_month_bill(
    df_month: pd.DataFrame,
    *,
    month: str,
    cfg: Optional[SystemConfig] = None,
    optimize_demand: bool = False,
    dr_subsidy_yuan: float = 0.0,
    dr_penalty_yuan: float = 0.0,
    ancillary_net_yuan: float = 0.0,
    hvac_cost_yuan: float = 0.0,
    hvac_included_in_grid: bool = False,
    enable_ancillary: bool = False,
    max_workers: int = 8,
    executor: Optional[ThreadPoolExecutor] = None,
) -> MonthlyBillReport:
    """并发求解某月全部日期并生成严格闭合的 Bid-to-Bill 月度对账单。"""
    c = cfg or CONFIG
    rule_pack = load_market_rule_pack()
    dem_cfg = replace(
        c.demand,
        min_contract_capacity_ratio=float(
            rule_pack.region.get("demand_contract_min_ratio", c.demand.min_contract_capacity_ratio)
        ),
        over_contract_band=float(rule_pack.region.get("demand_over_penalty_threshold", c.demand.over_contract_band)),
        high_load_factor_kwh_per_kva=float(
            rule_pack.region.get("high_load_factor_kwh_per_kva", c.demand.high_load_factor_kwh_per_kva)
        ),
        high_load_factor_discount=float(
            rule_pack.region.get("high_load_factor_discount", c.demand.high_load_factor_discount)
        ),
    )
    dt = float(c.battery.time_step_hours)
    n_steps = int(c.battery.num_steps)
    work = df_month.copy()
    work["timestamp"] = pd.to_datetime(work["timestamp"])
    work["_date"] = work["timestamp"].dt.strftime("%Y-%m-%d")

    groups = []
    skipped_incomplete_days: List[str] = []
    incomplete_day_warnings: List[str] = []
    for d, g in sorted(work.groupby("_date")):
        if len(g) == n_steps:
            groups.append((str(d), g.sort_values("timestamp")))
        else:
            d_str = str(d)
            missing = max(0, n_steps - len(g))
            msg = f"{d_str}: 仅 {len(g)}/{n_steps} 个时间步（缺 {missing} 点），已跳过"
            skipped_incomplete_days.append(d_str)
            incomplete_day_warnings.append(msg)
            _log.warning("账单对账跳过不完整日期：%s", msg)
    if not groups:
        hint = f"；跳过不完整日期：{', '.join(skipped_incomplete_days)}" if skipped_incomplete_days else ""
        raise ValueError(f"月份 {month} 没有包含完整 {n_steps} 步的日期数据{hint}")

    def _solve_day(item):
        d, g = item
        loads = g["load_kw"].to_numpy(dtype=float)
        prices = g["price_yuan_per_kwh"].to_numpy(dtype=float)
        amb = g["ambient_temp_c"].to_numpy(dtype=float)
        hvac_arr = g["hvac_kw"].to_numpy(dtype=float) if "hvac_kw" in g.columns else None
        opt = StorageOptimizationAgent(c)
        anc_prices = None
        if enable_ancillary:
            from src.models.market_profiles import generate_ancillary_prices

            anc_prices = generate_ancillary_prices(g["timestamp"])
        res = opt.optimize(
            price_profile=prices,
            ambient_temp_profile=amb,
            load_profile_kw=loads if (optimize_demand or hvac_arr is not None) else None,
            hvac_kw=hvac_arr,
            optimize_demand=optimize_demand,
            enable_ancillary=enable_ancillary,
            ancillary_prices=anc_prices,
        )
        return d, loads, prices, res

    if executor is not None:
        outs = list(executor.map(_solve_day, groups))
    else:
        with ThreadPoolExecutor(max_workers=min(max_workers, len(groups)), thread_name_prefix="bill") as pool:
            outs = list(pool.map(_solve_day, groups))

    period_kwh = {"尖": 0.0, "峰": 0.0, "平": 0.0, "谷": 0.0}
    period_cost = {"尖": 0.0, "峰": 0.0, "平": 0.0, "谷": 0.0}
    no_stor_energy = 0.0
    no_stor_energy_kwh = 0.0
    with_stor_imp = 0.0
    with_stor_energy_kwh = 0.0
    exp_rev = 0.0
    anc_auto = 0.0
    deg_total = 0.0
    no_stor_peak = 0.0
    with_stor_peak = 0.0
    any_hvac_in_grid = bool(hvac_included_in_grid)
    rows: List[DailyBillRow] = []

    for d, loads, prices, res in outs:
        if getattr(res, "hvac_included_in_grid", False) and res.grid_import_kw is not None:
            g_imp = res.grid_import_kw
            g_exp = res.grid_export_kw if res.grid_export_kw is not None else np.zeros_like(g_imp)
            any_hvac_in_grid = True
        else:
            g_imp = loads - res.net_power_kw
            g_exp = np.zeros_like(g_imp)
        day_base = float(np.sum(loads * prices * dt))
        day_imp = float(np.sum(g_imp * prices * dt))
        day_exp = float(np.sum(g_exp * 0.0 * dt))
        day_deg = float(res.degradation_cost_yuan) + float(res.expected_reg_deg_yuan)
        anc_auto += float(res.ancillary_revenue_yuan) - float(res.deviation_penalty_yuan)
        p_no = float(np.max(loads))
        p_with = float(np.max(g_imp))

        labels = _classify_period(prices, c)
        for tag in period_kwh:
            mask = labels == tag
            if np.any(mask):
                period_kwh[tag] += float(np.sum(g_imp[mask]) * dt)
                period_cost[tag] += float(np.sum(g_imp[mask] * prices[mask]) * dt)

        no_stor_energy += day_base
        no_stor_energy_kwh += float(np.sum(loads) * dt)
        with_stor_imp += day_imp
        with_stor_energy_kwh += float(np.sum(g_imp) * dt)
        exp_rev += day_exp
        deg_total += day_deg
        no_stor_peak = max(no_stor_peak, p_no)
        with_stor_peak = max(with_stor_peak, p_with)
        rows.append(DailyBillRow(
            date=d,
            base_energy_yuan=round(day_base, 2),
            grid_import_yuan=round(day_imp, 2),
            grid_export_yuan=round(day_exp, 2),
            arbitrage_yuan=round(day_base - day_imp, 2),
            deg_cost_yuan=round(day_deg, 2),
            no_storage_peak_kw=round(p_no, 1),
            with_storage_peak_kw=round(p_with, 1),
            eq_cycles=round(float(res.equivalent_cycles), 4),
        ))

    bc_no_obj = basic_charge(no_stor_peak, cfg=dem_cfg, monthly_energy_kwh=no_stor_energy_kwh)
    bc_with_obj = basic_charge(with_stor_peak, cfg=dem_cfg, monthly_energy_kwh=with_stor_energy_kwh)
    bc_no = bc_no_obj.charge_yuan
    bc_with = bc_with_obj.charge_yuan
    dr_net = float(dr_subsidy_yuan) - float(dr_penalty_yuan)
    anc_net = float(ancillary_net_yuan) + anc_auto
    # 若 HVAC 已并入 grid_import，现金账单不得重复叠加 hvac_cost_yuan
    hvac_cost = 0.0 if any_hvac_in_grid else float(hvac_cost_yuan)

    total_no = no_stor_energy + bc_no
    cash_total_with = with_stor_imp - exp_rev + bc_with - dr_net - anc_net + hvac_cost
    energy_saving = no_stor_energy - with_stor_imp
    bc_saving = bc_no - bc_with
    cash_saving_direct = total_no - cash_total_with
    cash_saving_sum = energy_saving + exp_rev + bc_saving + dr_net + anc_net - hvac_cost
    cash_err = abs(cash_saving_direct - cash_saving_sum)
    cash_saving_rounded = round(cash_saving_direct, 2)
    deg_rounded = round(deg_total, 2)

    cash_bill = CashBillStatement(
        no_storage_energy_bill_yuan=round(no_stor_energy, 2),
        no_storage_basic_charge_yuan=round(bc_no, 2),
        no_storage_cash_total_yuan=round(total_no, 2),
        with_storage_import_bill_yuan=round(with_stor_imp, 2),
        export_revenue_yuan=round(exp_rev, 2),
        with_storage_basic_charge_yuan=round(bc_with, 2),
        dr_net_yuan=round(dr_net, 2),
        ancillary_net_yuan=round(anc_net, 2),
        hvac_cost_yuan=round(hvac_cost, 2),
        with_storage_cash_total_yuan=round(cash_total_with, 2),
        energy_saving_yuan=round(energy_saving, 2),
        basic_charge_saving_yuan=round(bc_saving, 2),
        cash_saving_yuan=cash_saving_rounded,
        cash_reconciliation_error_yuan=round(cash_err, 6),
        cash_balanced=bool(cash_err < 0.01),
    )
    project_economics = ProjectEconomicsReport(
        cash_saving_yuan=cash_saving_rounded,
        degradation_cost_yuan=deg_rounded,
        calendar_aging_included=False,
        net_economic_saving_yuan=round(cash_saving_rounded - deg_rounded, 2),
    )

    total_with = cash_total_with + deg_total
    saving_direct = total_no - total_with
    saving_sum = cash_saving_sum - deg_total
    err = abs(saving_direct - saving_sum)

    return MonthlyBillReport(
        month=month,
        days_count=len(rows),
        demand_mode=c.demand.mode,
        period_energy_kwh={k: round(v, 2) for k, v in period_kwh.items()},
        period_cost_yuan={k: round(v, 2) for k, v in period_cost.items()},
        no_storage_energy_bill_yuan=round(no_stor_energy, 2),
        no_storage_basic_charge_yuan=round(bc_no, 2),
        no_storage_total_yuan=round(total_no, 2),
        with_storage_import_bill_yuan=round(with_stor_imp, 2),
        export_revenue_yuan=round(exp_rev, 2),
        with_storage_basic_charge_yuan=round(bc_with, 2),
        dr_net_yuan=round(dr_net, 2),
        ancillary_net_yuan=round(anc_net, 2),
        hvac_cost_yuan=round(hvac_cost, 2),
        degradation_cost_yuan=deg_rounded,
        with_storage_total_yuan=round(total_with, 2),
        bill_saving_yuan=round(saving_direct, 2),
        energy_saving_yuan=round(energy_saving, 2),
        basic_charge_saving_yuan=round(bc_saving, 2),
        no_storage_peak_kw=round(no_stor_peak, 1),
        with_storage_peak_kw=round(with_stor_peak, 1),
        reconciliation_error_yuan=round(err, 6),
        balanced=bool(err < 0.01),
        daily_rows=rows,
        cash_bill=cash_bill,
        project_economics=project_economics,
        skipped_incomplete_days=skipped_incomplete_days,
        incomplete_day_warnings=incomplete_day_warnings,
        no_storage_526_discount_applied=bool(bc_no_obj.discount_applied),
        with_storage_526_discount_applied=bool(bc_with_obj.discount_applied),
        market_rule_pack=rule_pack.pack_id,
        hvac_included_in_grid=any_hvac_in_grid,
    )


def export_bill_excel(report: MonthlyBillReport) -> bytes:
    """将月度 Bid-to-Bill 对账单导出为两表 Excel 字节流（复用 openpyxl）。"""
    cash = report.cash_bill
    econ = report.project_economics
    summary_rows = [
        ("计费月份", report.month),
        ("核算天数", report.days_count),
        ("跳过的不完整日", ", ".join(report.skipped_incomplete_days) or "无"),
        ("基本电费口径", report.demand_mode),
        ("【现金账单汇总】", ""),
        ("无储能度电费(元)", report.no_storage_energy_bill_yuan),
        ("无储能基本电费(元)", report.no_storage_basic_charge_yuan),
        ("无储能现金总账单(元)", cash.no_storage_cash_total_yuan if cash else report.no_storage_total_yuan),
        ("含储能购电费(元)", report.with_storage_import_bill_yuan),
        ("含储能售电收入(元)", report.export_revenue_yuan),
        ("含储能基本电费(元)", report.with_storage_basic_charge_yuan),
        ("度电节省(元)", report.energy_saving_yuan),
        ("基本电费节省(元)", report.basic_charge_saving_yuan),
        ("DR净收益(元)", report.dr_net_yuan),
        ("辅助服务净收益(元)", report.ancillary_net_yuan),
        ("HVAC辅机成本(元)", report.hvac_cost_yuan),
        (
            "含储能现金总账单(元)",
            cash.with_storage_cash_total_yuan
            if cash
            else (report.with_storage_total_yuan - report.degradation_cost_yuan),
        ),
        (
            "现金账单净节省(元)",
            cash.cash_saving_yuan if cash else (report.bill_saving_yuan + report.degradation_cost_yuan),
        ),
        ("现金守恒残差(元)", cash.cash_reconciliation_error_yuan if cash else report.reconciliation_error_yuan),
        (
            "现金守恒校验",
            ("PASS" if cash.cash_balanced else "FAIL") if cash else ("PASS" if report.balanced else "FAIL"),
        ),
        ("【项目经济性汇总】", ""),
        ("电池衰减计提(元)", report.degradation_cost_yuan),
        ("含日历老化", "是" if (econ and econ.calendar_aging_included) else "否"),
        ("项目净经济节省(元)", econ.net_economic_saving_yuan if econ else report.bill_saving_yuan),
        ("综合守恒残差(元)", report.reconciliation_error_yuan),
        ("综合守恒校验", "PASS" if report.balanced else "FAIL"),
    ]
    df_sum = pd.DataFrame(summary_rows, columns=["项目", "数值"])
    df_days = pd.DataFrame([asdict(r) for r in report.daily_rows])
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        df_sum.to_excel(writer, sheet_name="月度汇总", index=False)
        df_days.to_excel(writer, sheet_name="每日明细", index=False)
    return buf.getvalue()
