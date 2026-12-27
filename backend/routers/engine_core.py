"""路由模块：engine_core（通过 build_router(srv) 延迟绑定服务上下文，保持零循环依赖）。"""
import math
import os
import time
import uuid
from dataclasses import asdict, replace
from typing import Any, Callable, Dict, List, Literal, Optional

import numpy as np
import pandas as pd
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator
from schemas import validate_iso_day

from src.data import upload_adapter as _upload_adapter
from src.utils.config import CONFIG
from src.utils.logger import get_logger

_log = get_logger("server")


class MPCBacktestReq(BaseModel):
    date: Optional[str] = None
    days: int = Field(default=1, ge=1, le=7)
    horizon_steps: int = Field(default=24, ge=4, le=192)
    compute_attribution: bool = False
    optimize_demand: bool = False
    oracle_mode: bool = False
    include_records: bool = False
    include_strategies: bool = False
    dr_events: Optional[List[Dict[str, Any]]] = None

    @field_validator("date")
    @classmethod
    def _v_date(cls, v: Optional[str]) -> Optional[str]:
        return validate_iso_day(v)


class QuantileForecastReq(BaseModel):
    date: Optional[str] = None
    val_days: int = Field(default=3, ge=1, le=7)

    @field_validator("date")
    @classmethod
    def _v_date(cls, v: Optional[str]) -> Optional[str]:
        return validate_iso_day(v)


# ================= v3.0 物理对比 / 参数寻优 / 光储充微网 =================
class PhysicsCompareReq(BaseModel):
    date: Optional[str] = None
    hvac_cop: float = Field(default=3.0, ge=0.5, le=8.0)
    hvac_setpoint_c: float = Field(default=28.0, ge=15.0, le=42.0)
    q_hvac_max_kw: float = Field(default=35.0, ge=0.0, le=200.0)
    enable_temp_aging: bool = True
    enable_calendar_aging: bool = True
    enable_self_discharge: bool = False

    @field_validator("date")
    @classmethod
    def _v_date(cls, v: Optional[str]) -> Optional[str]:
        return validate_iso_day(v)


class SearchRunReq(BaseModel):
    date: Optional[str] = None
    max_steps: int = Field(default=4, ge=1, le=8)
    search_steps: Literal[24, 48, 96] = 24
    verify_steps: Literal[24, 48, 96] = 96
    deadline_s: float = Field(default=60.0, ge=5.0, le=120.0)

    @field_validator("date")
    @classmethod
    def _v_date(cls, v: Optional[str]) -> Optional[str]:
        return validate_iso_day(v)


class SearchApproveReq(BaseModel):
    params: dict


class DeferrableLoadItem(BaseModel):
    name: str = Field(default="EV超充", max_length=32)
    start_hour: float = Field(default=8.0, ge=0.0, lt=24.0)
    end_hour: float = Field(default=20.0, gt=0.0, le=24.0)
    max_power_kw: float = Field(default=300.0, ge=0.0, le=5000.0)
    energy_kwh: float = Field(default=600.0, ge=0.0, le=20000.0)
    flexible: bool = True


class MicrogridSimReq(BaseModel):
    date: Optional[str] = None
    pv_capacity_kwp: float = Field(default=800.0, ge=0.0, le=10000.0)
    cloud_factor: float = Field(default=1.0, ge=0.0, le=1.2)
    allow_export: bool = False
    export_limit_kw: float = Field(default=0.0, ge=0.0, le=10000.0)
    feed_in_tariff: float = Field(default=0.38, ge=0.0, le=5.0)
    enable_dynamic_capacity: bool = False
    transformer_limit_kw: Optional[float] = Field(default=None, gt=0.0, le=50000.0)
    optimize_demand: bool = False
    deferrable_loads: list[DeferrableLoadItem] = Field(default_factory=list)

    @field_validator("date")
    @classmethod
    def _v_date(cls, v: Optional[str]) -> Optional[str]:
        return validate_iso_day(v)



def build_router(srv: Any) -> APIRouter:
    router = APIRouter()

    @router.post("/api/mpc/backtest", dependencies=[Depends(srv.require_permission("trigger_solve"))])
    def mpc_backtest(req: MPCBacktestReq, request: Request):
        from src.engine.mpc_runner import MPCConfig, MPCRunner, compare_five_strategies

        s = srv._sess()
        with s.lock:
            date = req.date or s.selected_date or s.default_date()
            df = s.df.copy()
            p = dict(s.params)
        target_date = pd.to_datetime(date).date()
        all_dates = sorted(d for d in df["timestamp"].dt.date.unique() if d >= target_date)
        selected_dates = all_dates[: int(req.days)]
        day = df[df["timestamp"].dt.date.isin(selected_dates)].sort_values("timestamp")
        if len(day) < 4:
            raise HTTPException(400, f"日期 {date} 数据不足（{len(day)} 点）")

        cfg = replace(
            CONFIG,
            battery=replace(
                CONFIG.battery,
                soc_min=p["soc_min"] / 100.0,
                soc_max=p["soc_max"] / 100.0,
                rated_power_kw=p["rated_power"],
            ),
            demand=replace(CONFIG.demand, optimize_demand_charge=bool(req.optimize_demand)),
        )
        runner = MPCRunner(
            cfg,
            MPCConfig(
                horizon_steps=int(req.horizon_steps),
                optimize_demand=bool(req.optimize_demand),
                mode="shadow",
            ),
        )
        summary = runner.run_backtest(
            timestamps=pd.DatetimeIndex(day["timestamp"]).to_pydatetime().tolist(),
            prices=day["price_yuan_per_kwh"].to_numpy(dtype=float),
            ambients=day["ambient_temp_c"].to_numpy(dtype=float),
            actual_loads=day["load_kw"].to_numpy(dtype=float),
            oracle_mode=bool(req.oracle_mode),
            initial_soc=float(cfg.battery.soc_initial),
            initial_mtd_peak_kw=float(p.get("month_to_date_peak_kw", 0.0)),
            dr_events=req.dr_events,
            compute_attribution=bool(req.compute_attribution),
        )
        actor = str(getattr(request.state, "user", "session"))
        run_id = f"mpc-{date}-{uuid.uuid4().hex[:8]}"
        shadow_rows = [asdict(r) for r in summary.records]
        persisted = True
        persist_error: Optional[str] = None
        try:
            # 每拍按真实决策时刻 belief_time = ts[t] 写入前瞻预测（event_time = ts[t+j]），source 带 run_id 防覆写
            belief_entries = []
            recs = summary.records
            for i, r in enumerate(recs):
                bt_iso = r.timestamp
                if i + 1 < len(recs):
                    belief_entries.append((
                        recs[i + 1].timestamp,
                        bt_iso,
                        f"mpc_forecast:{run_id}",
                        float(recs[i + 1].forecast_load_kw),
                    ))
            srv._persist_site_day(
                site_id="default",
                day_df=day,
                run_id=run_id,
                date=date,
                params=p,
                report_summary={
                    "actor": actor,
                    "mode": "shadow",
                    "steps": summary.steps,
                    "actual_net_yuan": summary.actual_net_yuan,
                    "actual_arb_yuan": summary.actual_arb_yuan,
                    "actual_deg_yuan": summary.actual_deg_yuan,
                    "fallback_steps": summary.fallback_steps,
                },
                source="mpc_backtest",
                belief_entries=belief_entries,
                shadow_records=shadow_rows,
            )
        except Exception as exc:
            persisted = False
            persist_error = str(exc)[:200]
            _log.warning("MPC 回测结果落库失败: %s", exc)
            if (os.getenv("ENERGY_REQUIRE_PERSISTENCE") or "").strip().lower() in ("1", "true", "yes", "on"):
                raise HTTPException(503, f"持久化失败且已开启 ENERGY_REQUIRE_PERSISTENCE：{persist_error}") from exc
        srv._audit_safe(
            actor, "mpc_backtest",
            {
                "date": date,
                "steps": summary.steps,
                "net": summary.actual_net_yuan,
                "run_id": run_id,
                "persisted": persisted,
            },
        )
        return {
            "ok": True,
            "persisted": persisted,
            "persist_error": persist_error,
            "run_id": run_id,
            "date": date,
            "days": len(selected_dates),
            "oracle_mode": bool(req.oracle_mode),
            "mode": "shadow",
            "steps": summary.steps,
            "actual_net_yuan": summary.actual_net_yuan,
            "actual_arb_yuan": summary.actual_arb_yuan,
            "actual_deg_yuan": summary.actual_deg_yuan,
            "actual_demand_delta_yuan": summary.actual_demand_delta_yuan,
            "max_temp_c": summary.max_temp_c,
            "new_month_peak_kw": summary.new_month_peak_kw,
            "fallback_steps": summary.fallback_steps,
            "avg_solve_ms": summary.avg_solve_ms,
            "max_solve_ms": summary.max_solve_ms,
            "delta_total_yuan": summary.delta_total_yuan,
            "delta_forecast_yuan": summary.delta_forecast_yuan,
            "delta_bms_clamp_yuan": summary.delta_bms_clamp_yuan,
            "delta_residual_yuan": summary.delta_residual_yuan,
            **(
                {"records": shadow_rows}
                if req.include_records
                else {}
            ),
            **(
                {
                    "strategies": compare_five_strategies(
                        cfg=cfg,
                        timestamps=pd.DatetimeIndex(day["timestamp"]).to_pydatetime().tolist(),
                        prices=day["price_yuan_per_kwh"].to_numpy(dtype=float),
                        ambients=day["ambient_temp_c"].to_numpy(dtype=float),
                        actual_loads=day["load_kw"].to_numpy(dtype=float),
                        horizon_steps=int(req.horizon_steps),
                        initial_soc=float(cfg.battery.soc_initial),
                        initial_mtd_peak_kw=float(p.get("month_to_date_peak_kw", 0.0)),
                        optimize_demand=bool(req.optimize_demand),
                    )
                }
                if req.include_strategies
                else {}
            ),
        }


    @router.post("/api/forecast/quantile", dependencies=[Depends(srv.require_permission("trigger_solve"))])
    def forecast_quantile(req: QuantileForecastReq):
        from src.models.quantile_forecaster import DirectQuantileForecaster

        s = srv._sess()
        with s.lock:
            date = req.date or s.selected_date or s.default_date()
            df = s.df.copy()
        quality = _upload_adapter.validate_load_dataset(df)
        forecaster = DirectQuantileForecaster(
            val_days=int(req.val_days),
            xgb_params={"n_estimators": 40, "max_depth": 4, "learning_rate": 0.08},
        )
        res = forecaster.predict(df, date)
        return {
            "ok": True,
            "date": date,
            "model_used": res.model_used,
            "gate_reason": res.gate_reason,
            "val_ml_mape": res.val_ml_mape,
            "val_naive_mape": res.val_naive_mape,
            "test_mape": res.test_mape,
            "test_rmse": res.test_rmse,
            "cv_folds": res.cv_folds,
            "p10_load_kw": [round(float(x), 1) for x in res.p10_load_kw],
            "p50_load_kw": [round(float(x), 1) for x in res.p50_load_kw],
            "p90_load_kw": [round(float(x), 1) for x in res.p90_load_kw],
            "dataset_quality": quality,
        }


    @router.get("/api/audit/verify", dependencies=[Depends(srv.require_permission("read_dashboard"))])
    def audit_verify():
        ok, count = srv._get_ts_store().verify_audit_chain()
        return {"ok": ok, "count": count}


    @router.post("/api/physics/compare", dependencies=[Depends(srv.require_permission("read_dashboard"))])
    def physics_compare(req: PhysicsCompareReq):
        from src.agents.storage_optimization_agent import StorageOptimizationAgent
        from src.models.battery_degradation_model import BatteryDegradationModel, compute_degradation_extended
        from src.models.battery_thermal_model import BatteryThermalModel, TwoRCHVACThermalModel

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
        prices = day["price_yuan_per_kwh"].to_numpy(dtype=float)
        ambients = day["ambient_temp_c"].to_numpy(dtype=float)
        opt = StorageOptimizationAgent(cfg)
        sched = opt.optimize(
            price_profile=prices,
            ambient_temp_profile=ambients,
            initial_soc=float(cfg.battery.soc_initial),
            include_thermal_constraint=True,
            include_degradation_cost=True,
        )
        p_net = sched.net_power_kw
        dt = cfg.battery.time_step_hours

        th1 = BatteryThermalModel(cfg.battery).simulate_full_day(
            p_net, ambients, initial_temp=float(ambients[0]), initial_soc=float(cfg.battery.soc_initial),
        )
        th2 = TwoRCHVACThermalModel(
            cfg.battery,
            q_hvac_max_w=req.q_hvac_max_kw * 1000.0,
            hvac_cop=req.hvac_cop,
            hvac_setpoint_c=req.hvac_setpoint_c,
        ).simulate(p_net, ambients, initial_temp=float(ambients[0]))

        deg_model = BatteryDegradationModel(cfg.battery)
        deg_base = deg_model.compute_degradation_from_power(
            p_net, initial_soc=float(cfg.battery.soc_initial), time_step_hours=dt,
        )
        deg_ext = compute_degradation_extended(
            deg_model,
            p_net,
            np.asarray(th2["t_core_c"], dtype=float),
            initial_soc=float(cfg.battery.soc_initial),
            time_step_hours=dt,
            enable_temp_aging=req.enable_temp_aging,
            enable_calendar_aging=req.enable_calendar_aging,
            enable_self_discharge=req.enable_self_discharge,
        )
        hvac_p = np.asarray(th2["hvac_power_kw"], dtype=float)
        hvac_kwh = float(np.sum(hvac_p) * dt)
        hvac_cost = float(np.sum(hvac_p * prices) * dt)
        ext_net = float(sched.arbitrage_revenue_yuan - deg_ext["total_degradation_yuan"] - hvac_cost)
        return {
            "ok": True,
            "date": date,
            "rc1": {
                "max_temp_c": round(float(th1["max_temperature_c"]), 2),
                "temp_c": [round(float(x), 2) for x in th1["temperature_c"]],
            },
            "rc2": {
                "max_core_temp_c": round(float(th2["max_core_temp_c"]), 2),
                "max_surf_temp_c": round(float(np.max(th2["t_surf_c"])), 2),
                "core_temp_c": [round(float(x), 2) for x in th2["t_core_c"]],
                "surf_temp_c": [round(float(x), 2) for x in th2["t_surf_c"]],
                "hvac_power_kw": [round(float(x), 2) for x in hvac_p],
                "hvac_energy_kwh": round(hvac_kwh, 2),
                "hvac_cost_yuan": round(hvac_cost, 2),
            },
            "degradation": {
                "base_yuan": round(float(deg_base.degradation_cost_yuan), 2),
                "cycle_ext_yuan": deg_ext["cycle_degradation_yuan"],
                "calendar_ext_yuan": deg_ext["calendar_degradation_yuan"],
                "total_ext_yuan": deg_ext["total_degradation_yuan"],
                "base_net_yuan": round(float(sched.arbitrage_revenue_yuan - deg_base.degradation_cost_yuan), 2),
                "ext_net_yuan": round(ext_net, 2),
                "arbitrage_yuan": sched.arbitrage_revenue_yuan,
            },
        }


    @router.post("/api/search/run", dependencies=[Depends(srv.require_permission("run_search"))])
    def search_run(req: SearchRunReq, request: Request):
        from src.agents.parameter_search_agent import ParameterSearchAgent

        s = srv._sess()
        with s.lock:
            date = req.date or s.selected_date or s.default_date()
            df = s.df.copy()
        agent = ParameterSearchAgent(
            config=CONFIG,
            max_steps=int(req.max_steps),
            search_steps=int(req.search_steps),
            verify_steps=int(req.verify_steps),
            deadline_s=float(req.deadline_s),
        )
        rep = agent.run(date=date, historical_data=df)
        srv._audit_safe(str(getattr(request.state, "user", "session")), "search_run", {
            "date": date, "used_steps": rep.used_steps, "stopped_by": rep.stopped_by,
        })
        cands = []
        for c in rep.candidates:
            cands.append({
                "source": c.source,
                "stage": c.stage,
                "params": c.params,
                "net_revenue_yuan": round(float(c.net_revenue_yuan), 2),
                "max_temp_c": round(float(c.max_temp_c), 2),
                "feasible": bool(c.feasible),
                "safe": bool(c.safe),
                "reason": "; ".join(c.reject_reasons),
            })
        winner = rep.verified_winner or rep.winner
        return {
            "ok": True,
            "approved": False,
            "agent_won": bool(rep.agent_won),
            "improvement_yuan": round(float(rep.improvement_yuan), 2),
            "improvement_pct": round(float(rep.improvement_pct), 2),
            "date": date,
            "verdict": rep.verdict,
            "stopped_by": rep.stopped_by,
            "used_steps": rep.used_steps,
            "elapsed_s": round(float(rep.elapsed_s), 2),
            "candidates": cands,
            "winner_params": dict(winner.params) if winner is not None and winner.safe and winner.feasible else {},
        }


    @router.post("/api/search/approve", dependencies=[Depends(srv.require_permission("approve_search"))])
    def search_approve(req: SearchApproveReq, request: Request):
        allowed_map: dict[str, tuple[str, Callable[[Any], float]]] = {
            "soc_min": ("soc_min", lambda v: float(v) * 100.0 if float(v) <= 1.0 else float(v)),
            "soc_max": ("soc_max", lambda v: float(v) * 100.0 if float(v) <= 1.0 else float(v)),
            "rated_power_kw": ("rated_power", float),
            "rated_power": ("rated_power", float),
        }
        applied: dict[str, float] = {}
        s = srv._sess()
        with s.lock:
            for k, v in (req.params or {}).items():
                if k in allowed_map:
                    if isinstance(v, bool):
                        raise HTTPException(422, f"采纳参数 {k} 不能为布尔值")
                    try:
                        raw_num = float(v)
                    except (TypeError, ValueError) as exc:
                        raise HTTPException(422, f"采纳参数 {k} 须为有效数值") from exc
                    if not math.isfinite(raw_num):
                        raise HTTPException(422, f"采纳参数 {k} 须为有限数值")
                    pk, conv = allowed_map[k]
                    val = conv(raw_num)
                    if pk == "rated_power" and not (50.0 <= val <= 10000.0):
                        raise HTTPException(422, f"采纳参数 rated_power 须位于 [50, 10000] kW，收到 {val}")
                    applied[pk] = val
            merged_min = applied.get("soc_min", s.params["soc_min"])
            merged_max = applied.get("soc_max", s.params["soc_max"])
            if not (0.0 <= merged_min < merged_max <= 100.0):
                raise HTTPException(422, f"采纳参数 SOC 区间非法：[{merged_min}, {merged_max}]")
            s.params.update(applied)
            s.viz = None
        srv._audit_safe(str(getattr(request.state, "user", "admin")), "approve_search", {"applied": applied})
        return {"ok": True, "applied": applied}


    @router.post("/api/microgrid/simulate", dependencies=[Depends(srv.require_permission("trigger_solve"))])
    def microgrid_simulate(req: MicrogridSimReq, request: Request):
        from src.agents.storage_optimization_agent import StorageOptimizationAgent
        from src.models.pv_model import generate_pv_profile
        from src.utils.config import DeferrableLoadConfig

        s = srv._sess()
        with s.lock:
            date = req.date or s.selected_date or s.default_date()
            df = s.df.copy()
            p = dict(s.params)
        target_date = pd.to_datetime(date).date()
        day = df[df["timestamp"].dt.date == target_date].sort_values("timestamp")
        if len(day) < 4:
            raise HTTPException(400, f"日期 {date} 数据不足（{len(day)} 点）")

        n = len(day)
        dt = float(CONFIG.battery.time_step_hours)
        loads = day["load_kw"].to_numpy(dtype=float)
        prices = day["price_yuan_per_kwh"].to_numpy(dtype=float)
        ambients = day["ambient_temp_c"].to_numpy(dtype=float)
        pv_kw = (
            day["pv_kw"].to_numpy(dtype=float)
            if "pv_kw" in day.columns and req.pv_capacity_kwp <= 0
            else generate_pv_profile(day["timestamp"], capacity_kwp=req.pv_capacity_kwp, cloud_factor=req.cloud_factor)
        )

        dl_cfgs = []
        for item in req.deferrable_loads:
            if item.end_hour <= item.start_hour:
                raise HTTPException(422, f"可平移负荷 {item.name} 结束时间须晚于开始时间")
            s_idx = max(0, min(n - 1, int(round(item.start_hour / dt))))
            e_idx = max(s_idx + 1, min(n, int(round(item.end_hour / dt))))
            dl_cfgs.append(DeferrableLoadConfig(
                name=item.name,
                start_idx=s_idx,
                end_idx=e_idx,
                max_power_kw=item.max_power_kw,
                energy_kwh=item.energy_kwh,
                flexible=item.flexible,
            ))

        xfmr_lim = req.transformer_limit_kw
        if xfmr_lim is None and req.enable_dynamic_capacity:
            xfmr_lim = float(CONFIG.demand.transformer_kva * CONFIG.transformer.power_factor)

        cfg = replace(
            CONFIG,
            battery=replace(
                CONFIG.battery,
                soc_min=p["soc_min"] / 100.0,
                soc_max=p["soc_max"] / 100.0,
                rated_power_kw=p["rated_power"],
                num_steps=n,
            ),
            pv=replace(
                CONFIG.pv,
                capacity_kwp=req.pv_capacity_kwp,
                allow_export=req.allow_export,
                export_limit_kw=req.export_limit_kw,
                feed_in_tariff_yuan_per_kwh=req.feed_in_tariff,
            ),
            demand=replace(CONFIG.demand, optimize_demand_charge=req.optimize_demand),
        )

        t0 = time.perf_counter()
        try:
            res = StorageOptimizationAgent(cfg).optimize(
                price_profile=prices,
                ambient_temp_profile=ambients,
                initial_soc=float(cfg.battery.soc_initial),
                load_profile_kw=loads,
                month_to_date_peak_kw=float(p.get("month_to_date_peak_kw", 0.0)),
                optimize_demand=req.optimize_demand,
                pv_profile_kw=pv_kw,
                deferrable_loads=dl_cfgs,
                transformer_limit_kw=xfmr_lim,
                allow_export=req.allow_export,
                export_limit_kw=req.export_limit_kw,
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        # 无光伏、无储能基线电费对比（含刚性可平移负荷能量均摊按平均电价仅供量级对照）
        base_bill = float(np.sum(loads * prices * dt))
        srv._audit_safe(str(getattr(request.state, "user", "session")), "microgrid_simulate", {
            "date": date, "pv_kwp": req.pv_capacity_kwp, "solve_ms": round(elapsed_ms, 1),
        })
        def_arr = res.deferrable_schedule_kw if res.deferrable_schedule_kw is not None else np.zeros(n)
        g_imp_arr = res.grid_import_kw if res.grid_import_kw is not None else np.zeros(n)
        g_exp_arr = res.grid_export_kw if res.grid_export_kw is not None else np.zeros(n)
        return {
            "ok": True,
            "date": date,
            "solve_ms": round(elapsed_ms, 1),
            "solver_status": res.solver_status,
            "pv_used_kwh": res.pv_used_kwh,
            "pv_curtailed_kwh": res.pv_curtailed_kwh,
            "self_consumption_rate": res.self_consumption_rate,
            "deferrable_unserved_kwh": res.deferrable_unserved_kwh,
            "backfeed_violation_steps": res.backfeed_violation_steps,
            "grid_peak_kw": round(res.grid_peak_kw, 1),
            "transformer_limit_kw": round(xfmr_lim, 1) if xfmr_lim is not None else None,
            "microgrid_bill_yuan": res.microgrid_bill_yuan,
            "base_load_bill_yuan": round(base_bill, 2),
            "bill_saving_yuan": round(base_bill - res.microgrid_bill_yuan, 2),
            "arbitrage_revenue_yuan": res.arbitrage_revenue_yuan,
            "degradation_cost_yuan": res.degradation_cost_yuan,
            "max_battery_temp_c": res.max_battery_temp_c,
            "load_kw": [round(float(x), 1) for x in loads],
            "pv_kw": [round(float(x), 1) for x in pv_kw],
            "deferrable_kw": [round(float(x), 1) for x in def_arr],
            "grid_import_kw": [round(float(x), 1) for x in g_imp_arr],
            "grid_export_kw": [round(float(x), 1) for x in g_exp_arr],
            "storage_net_kw": [round(float(x), 1) for x in res.net_power_kw],
        }



    return router
