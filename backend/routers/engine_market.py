"""路由模块：engine_market（通过 build_router(srv) 延迟绑定服务上下文，保持零循环依赖）。"""
import json
import math
import re
import time
from dataclasses import replace
from typing import Any, Literal, Optional

import numpy as np
import pandas as pd
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field, field_validator
from schemas import validate_iso_day

from src.utils.config import CONFIG
from src.utils.logger import get_logger

_log = get_logger("server")


# ================= v3.1 容量选型与月度 Bid-to-Bill 对账 =================
class SizingRunReq(BaseModel):
    power_mw_grid: list[float] = Field(default_factory=lambda: [0.5, 1.0, 1.5, 2.0])
    duration_hours_grid: list[float] = Field(default_factory=lambda: [1.0, 2.0, 3.0])
    pv_kwp: float = Field(default=0.0, ge=0.0, le=20000.0)
    capex_per_kwh: float = Field(default=800.0, gt=0.0, le=10000.0)
    capex_per_kw: float = Field(default=400.0, ge=0.0, le=10000.0)
    pv_capex_per_kwp: float = Field(default=3200.0, ge=0.0, le=20000.0)
    discount_rate_pct: float = Field(default=6.0, ge=0.0, le=30.0)
    opex_ratio_pct: float = Field(default=1.5, ge=0.0, le=20.0)
    project_years: int = Field(default=12, ge=3, le=25)
    include_demand_saving: bool = False
    max_rep_days: int = Field(default=24, ge=2, le=31)


class BillingReconcileReq(BaseModel):
    month: Optional[str] = None
    demand_mode: Optional[Literal["none", "capacity", "contract", "actual"]] = None
    optimize_demand: bool = False
    dr_subsidy_yuan: float = Field(default=0.0, ge=0.0)
    dr_penalty_yuan: float = Field(default=0.0, ge=0.0)
    hvac_cost_yuan: float = Field(default=0.0, ge=0.0)

    @field_validator("dr_subsidy_yuan", "dr_penalty_yuan", "hvac_cost_yuan")
    @classmethod
    def _v_finite_nonneg(cls, v: float) -> float:
        if not math.isfinite(v) or v < 0.0:
            raise ValueError("金额参数须为非负有限数值")
        return v


# ================= v3.2 收益叠加与碳感知 Pareto =================
class MarketStackReq(BaseModel):
    date: Optional[str] = None
    reg_base: float = Field(default=0.12, ge=0.0, le=5.0)
    up_base: float = Field(default=0.06, ge=0.0, le=5.0)
    down_base: float = Field(default=0.04, ge=0.0, le=5.0)
    reserve_duration_h: float = Field(default=0.5, gt=0.0, le=4.0)
    enable_carbon: bool = False
    carbon_price_yuan_per_kg: float = Field(default=0.5, ge=0.0, le=50.0)

    @field_validator("date")
    @classmethod
    def _v_date(cls, v: Optional[str]) -> Optional[str]:
        return validate_iso_day(v)


class CarbonParetoReq(BaseModel):
    date: Optional[str] = None
    lambdas: list[float] = Field(default_factory=lambda: [0.0, 0.2, 0.5, 1.0, 2.0, 5.0], max_length=20)

    @field_validator("date")
    @classmethod
    def _v_date(cls, v: Optional[str]) -> Optional[str]:
        return validate_iso_day(v)

    @field_validator("lambdas")
    @classmethod
    def _v_lambdas(cls, v: list[float]) -> list[float]:
        for x in v:
            if not math.isfinite(x) or x < 0.0:
                raise ValueError("lambdas 元素须为非负有限数值")
        return v


# ================= v3.3 多站点资产与 VPP FlexEnvelope 聚合 =================
class SiteRegisterReq(BaseModel):
    site_id: str = Field(..., min_length=1, max_length=64)
    name: str = Field(..., min_length=1, max_length=128)
    config: dict = Field(default_factory=dict)

    @field_validator("config")
    @classmethod
    def _v_config(cls, v: dict) -> dict:
        if len(v) > 32:
            raise ValueError("config 键数量不得超过 32")
        if len(json.dumps(v, ensure_ascii=False)) > 4096:
            raise ValueError("config 序列化大小不得超过 4096 字符")
        return v


class VPPSiteItem(BaseModel):
    site_id: str
    rated_power_kw: float = Field(default=1000.0, gt=0.0)
    rated_capacity_kwh: float = Field(default=2000.0, gt=0.0)
    soc: float = Field(default=0.5, ge=0.0, le=1.0)
    temp_c: float = 30.0
    cell_v_diff_mv: float = 20.0
    rack_fault_bitmap: int = 0
    marginal_deg_cost_yuan_per_kwh: float = Field(default=0.25, ge=0.0)

    @field_validator(
        "rated_power_kw",
        "rated_capacity_kwh",
        "soc",
        "temp_c",
        "cell_v_diff_mv",
        "marginal_deg_cost_yuan_per_kwh",
    )
    @classmethod
    def _v_finite_site(cls, v: float) -> float:
        if not math.isfinite(v):
            raise ValueError("站点参数须为有限数值")
        return v


class VPPDispatchReq(BaseModel):
    target_kw: float
    sites: list[VPPSiteItem]
    dt_hours: float = Field(default=0.25, gt=0.0, le=4.0)

    @field_validator("target_kw", "dt_hours")
    @classmethod
    def _v_finite_vpp(cls, v: float) -> float:
        if not math.isfinite(v):
            raise ValueError("调度参数须为有限数值")
        return v



def _resolve_month_df(df: pd.DataFrame, month: Optional[str]) -> tuple[str, pd.DataFrame]:
    ts = pd.to_datetime(df["timestamp"])
    target = (month or ts.dt.strftime("%Y-%m").iloc[0]).strip()
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", target):
        raise HTTPException(422, f"month 须为 YYYY-MM 格式，收到 {target!r}")
    sub = df[ts.dt.strftime("%Y-%m") == target]
    if sub.empty:
        raise HTTPException(404, f"数据集不含月份 {target}")
    return target, sub.copy()


def build_router(srv: Any) -> APIRouter:
    router = APIRouter()

    @router.post("/api/sizing/run", dependencies=[Depends(srv.require_permission("trigger_solve"))])
    def sizing_run(req: SizingRunReq, request: Request):
        from src.engine.asset_sizing import FinancialParams, run_asset_sizing

        if not (1 <= len(req.power_mw_grid) <= 6) or not (1 <= len(req.duration_hours_grid) <= 5):
            raise HTTPException(422, "功率网格限 1~6 项，时长网格限 1~5 项")
        s = srv._sess()
        with s.lock:
            df = s.df.copy()
            p = dict(s.params)
        cfg = replace(
            CONFIG,
            battery=replace(CONFIG.battery, soc_min=p["soc_min"] / 100.0, soc_max=p["soc_max"] / 100.0),
        )
        fin = FinancialParams(
            capex_per_kwh=req.capex_per_kwh,
            capex_per_kw=req.capex_per_kw,
            pv_capex_per_kwp=req.pv_capex_per_kwp,
            opex_ratio=req.opex_ratio_pct / 100.0,
            discount_rate=req.discount_rate_pct / 100.0,
            project_years=req.project_years,
        )
        try:
            rep = run_asset_sizing(
                df,
                power_mw_grid=req.power_mw_grid,
                duration_hours_grid=req.duration_hours_grid,
                pv_kwp=req.pv_kwp,
                base_cfg=cfg,
                fin=fin,
                max_rep_days=req.max_rep_days,
                include_demand_saving=req.include_demand_saving,
                executor=srv._SOLVE_POOL,
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        srv._audit_safe(str(getattr(request.state, "user", "session")), "sizing_run", {
            "candidates": len(rep.candidates),
            "best_mw": rep.best.power_mw if rep.best else None,
            "best_npv": rep.best.npv_yuan if rep.best else None,
        })
        return {"ok": True, **rep.to_dict()}


    @router.post("/api/billing/reconcile", dependencies=[Depends(srv.require_permission("trigger_solve"))])
    def billing_reconcile(req: BillingReconcileReq):
        from src.engine.billing_reconciler import reconcile_month_bill
        from src.utils.schedule_override import apply_operator_overrides_month

        s = srv._sess()
        with s.lock:
            df = s.df.copy()
            p = dict(s.params)
        month, sub = srv._resolve_month_df(df, req.month)
        sub, applied_ov = apply_operator_overrides_month(sub, srv._get_ts_store(), month, site_id="default")
        dem_mode = req.demand_mode or CONFIG.demand.mode
        cfg = replace(
            CONFIG,
            battery=replace(
                CONFIG.battery,
                soc_min=p["soc_min"] / 100.0,
                soc_max=p["soc_max"] / 100.0,
                rated_power_kw=p["rated_power"],
            ),
            demand=replace(CONFIG.demand, mode=dem_mode, optimize_demand_charge=req.optimize_demand),
        )
        try:
            rep = reconcile_month_bill(
                sub,
                month=month,
                cfg=cfg,
                optimize_demand=req.optimize_demand,
                dr_subsidy_yuan=req.dr_subsidy_yuan,
                dr_penalty_yuan=req.dr_penalty_yuan,
                hvac_cost_yuan=req.hvac_cost_yuan,
                executor=srv._SOLVE_POOL,
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {
            "ok": True,
            **rep.to_dict(),
            "applied_operator_override_count": len(applied_ov),
            "applied_operator_override": applied_ov,
        }


    @router.get("/api/export/bill", dependencies=[Depends(srv.require_permission("trigger_solve"))])
    def export_bill(
        month: Optional[str] = None,
        demand_mode: Optional[Literal["none", "capacity", "contract", "actual"]] = None,
        optimize_demand: bool = False,
        hvac_cost_yuan: float = Query(default=0.0, ge=0.0),
        dr_subsidy_yuan: float = Query(default=0.0, ge=0.0),
        dr_penalty_yuan: float = Query(default=0.0, ge=0.0),
    ):
        from src.engine.billing_reconciler import export_bill_excel, reconcile_month_bill
        from src.utils.schedule_override import apply_operator_overrides_month

        for _k, _v in (
            ("hvac_cost_yuan", hvac_cost_yuan),
            ("dr_subsidy_yuan", dr_subsidy_yuan),
            ("dr_penalty_yuan", dr_penalty_yuan),
        ):
            if not math.isfinite(_v) or _v < 0.0:
                raise HTTPException(422, f"{_k} 须为非负有限数值")

        s = srv._sess()
        with s.lock:
            df = s.df.copy()
            p = dict(s.params)
        target, sub = srv._resolve_month_df(df, month)
        sub, _applied_ov = apply_operator_overrides_month(sub, srv._get_ts_store(), target, site_id="default")
        cfg = replace(
            CONFIG,
            battery=replace(
                CONFIG.battery,
                soc_min=p["soc_min"] / 100.0,
                soc_max=p["soc_max"] / 100.0,
                rated_power_kw=p["rated_power"],
            ),
            demand=replace(
                CONFIG.demand,
                mode=demand_mode or CONFIG.demand.mode,
                optimize_demand_charge=optimize_demand,
            ),
        )
        rep = reconcile_month_bill(
            sub,
            month=target,
            cfg=cfg,
            optimize_demand=optimize_demand,
            dr_subsidy_yuan=dr_subsidy_yuan,
            dr_penalty_yuan=dr_penalty_yuan,
            hvac_cost_yuan=hvac_cost_yuan,
        )
        xlsx = export_bill_excel(rep)
        return Response(
            content=xlsx,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="tideshift-bill-{target}.xlsx"'},
        )


    @router.post("/api/market/stack", dependencies=[Depends(srv.require_permission("trigger_solve"))])
    def market_stack(req: MarketStackReq, request: Request):
        from src.agents.storage_optimization_agent import StorageOptimizationAgent
        from src.models.market_profiles import generate_ancillary_prices, generate_carbon_intensity_profile

        s = srv._sess()
        with s.lock:
            date = req.date or s.selected_date or s.default_date()
            df = s.df.copy()
            p = dict(s.params)
        target_date = pd.to_datetime(date).date()
        day = df[df["timestamp"].dt.date == target_date].sort_values("timestamp")
        if len(day) < 4:
            raise HTTPException(400, f"日期 {date} 数据不足（{len(day)} 点）")

        prices = day["price_yuan_per_kwh"].to_numpy(dtype=float)
        ambients = day["ambient_temp_c"].to_numpy(dtype=float)
        loads = day["load_kw"].to_numpy(dtype=float)
        anc_prices = generate_ancillary_prices(
            day["timestamp"], reg_base=req.reg_base, up_base=req.up_base, down_base=req.down_base,
        )
        carbon_int = generate_carbon_intensity_profile(day["timestamp"])
        cfg = replace(
            CONFIG,
            battery=replace(
                CONFIG.battery,
                soc_min=p["soc_min"] / 100.0,
                soc_max=p["soc_max"] / 100.0,
                rated_power_kw=p["rated_power"],
                num_steps=len(day),
            ),
            ancillary=replace(CONFIG.ancillary, reserve_duration_h=req.reserve_duration_h),
        )
        opt = StorageOptimizationAgent(cfg)
        t0 = time.perf_counter()
        base_res = opt.optimize(
            price_profile=prices, ambient_temp_profile=ambients, load_profile_kw=loads,
            carbon_intensity_profile=carbon_int,
        )
        stack_res = opt.optimize(
            price_profile=prices,
            ambient_temp_profile=ambients,
            load_profile_kw=loads,
            enable_ancillary=True,
            ancillary_prices=anc_prices,
            carbon_intensity_profile=carbon_int,
            carbon_price_yuan_per_kg=req.carbon_price_yuan_per_kg if req.enable_carbon else 0.0,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        dt = cfg.battery.time_step_hours
        r_up = stack_res.reserve_up_kw if stack_res.reserve_up_kw is not None else np.zeros(len(day))
        r_dn = stack_res.reserve_down_kw if stack_res.reserve_down_kw is not None else np.zeros(len(day))
        r_reg = stack_res.reserve_reg_kw if stack_res.reserve_reg_kw is not None else np.zeros(len(day))
        reg_rev = float(np.sum(r_reg * anc_prices["reg"] * dt))
        up_rev = float(np.sum(r_up * anc_prices["up"] * dt))
        dn_rev = float(np.sum(r_dn * anc_prices["down"] * dt))
        srv._audit_safe(str(getattr(request.state, "user", "session")), "market_stack", {
            "date": date, "net_gain": round(stack_res.net_revenue_yuan - base_res.net_revenue_yuan, 2),
        })
        return {
            "ok": True,
            "date": date,
            "solve_ms": round(elapsed_ms, 1),
            "base_net_yuan": base_res.net_revenue_yuan,
            "stacked_net_yuan": stack_res.net_revenue_yuan,
            "uplift_yuan": round(stack_res.net_revenue_yuan - base_res.net_revenue_yuan, 2),
            "arbitrage_yuan": stack_res.arbitrage_revenue_yuan,
            "ancillary_yuan": stack_res.ancillary_revenue_yuan,
            "reg_rev_yuan": round(reg_rev, 2),
            "up_rev_yuan": round(up_rev, 2),
            "down_rev_yuan": round(dn_rev, 2),
            "degradation_yuan": stack_res.degradation_cost_yuan,
            "reg_deg_yuan": stack_res.expected_reg_deg_yuan,
            "carbon_emission_kg": stack_res.carbon_emission_kg,
            "base_carbon_kg": base_res.carbon_emission_kg,
            "net_power_kw": [round(float(x), 1) for x in stack_res.net_power_kw],
            "reserve_up_kw": [round(float(x), 1) for x in r_up],
            "reserve_down_kw": [round(float(x), 1) for x in r_dn],
            "reserve_reg_kw": [round(float(x), 1) for x in r_reg],
        }


    @router.post("/api/carbon/pareto", dependencies=[Depends(srv.require_permission("trigger_solve"))])
    def carbon_pareto(req: CarbonParetoReq):
        from src.agents.storage_optimization_agent import StorageOptimizationAgent, compute_carbon_pareto
        from src.models.market_profiles import generate_carbon_intensity_profile

        if not (2 <= len(req.lambdas) <= 10):
            raise HTTPException(422, "lambdas 长度须在 2~10 之间")
        s = srv._sess()
        with s.lock:
            date = req.date or s.selected_date or s.default_date()
            df = s.df.copy()
            p = dict(s.params)
        target_date = pd.to_datetime(date).date()
        day = df[df["timestamp"].dt.date == target_date].sort_values("timestamp")
        if len(day) < 4:
            raise HTTPException(400, f"日期 {date} 数据不足（{len(day)} 点）")

        cfg = replace(
            CONFIG,
            battery=replace(
                CONFIG.battery,
                soc_min=p["soc_min"] / 100.0,
                soc_max=p["soc_max"] / 100.0,
                rated_power_kw=p["rated_power"],
                num_steps=len(day),
            ),
        )
        opt = StorageOptimizationAgent(cfg)
        pts = compute_carbon_pareto(
            opt,
            price_profile=day["price_yuan_per_kwh"].to_numpy(dtype=float),
            carbon_intensity_profile=generate_carbon_intensity_profile(day["timestamp"]),
            ambient_temp_profile=day["ambient_temp_c"].to_numpy(dtype=float),
            load_profile_kw=day["load_kw"].to_numpy(dtype=float),
            lambdas=req.lambdas,
            mip_gap=0.005,
        )
        return {"ok": True, "date": date, "points": pts}


    @router.get("/api/sites", dependencies=[Depends(srv.require_permission("read_dashboard"))])
    def list_sites_api():
        return {"ok": True, "sites": srv._get_ts_store().list_sites()}


    @router.post("/api/sites", dependencies=[Depends(srv.require_permission("update_params"))])
    def register_site_api(req: SiteRegisterReq, request: Request):
        srv._get_ts_store().register_site(req.site_id, req.name, config=req.config)
        srv._audit_safe(str(getattr(request.state, "user", "session")), "register_site", {"site_id": req.site_id})
        return {"ok": True, "site_id": req.site_id}


    @router.post("/api/vpp/dispatch", dependencies=[Depends(srv.require_permission("trigger_solve"))])
    def vpp_dispatch_api(req: VPPDispatchReq):
        from dataclasses import asdict

        from src.engine.vpp_aggregator import SiteState, dispatch_vpp_target

        if not req.sites:
            raise HTTPException(422, "sites 不能为空")
        states = [SiteState(**s.model_dump()) for s in req.sites]
        res = dispatch_vpp_target(states, req.target_kw, dt_hours=req.dt_hours)
        return {"ok": True, **asdict(res)}



    return router
