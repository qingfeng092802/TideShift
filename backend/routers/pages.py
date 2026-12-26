"""路由模块：pages（通过 build_router(srv) 延迟绑定服务上下文，保持零循环依赖）。"""
import re
from datetime import datetime
from typing import Any, Optional

import numpy as np
import pandas as pd
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, field_validator

from src import __version__
from src.utils.config import CONFIG
from src.utils.logger import get_logger

_log = get_logger("server")


class SolveReq(BaseModel):
    date: Optional[str] = None
    force: bool = False

    @field_validator("date")
    @classmethod
    def _date_must_be_plain_iso_day(cls, v: Optional[str]) -> Optional[str]:
        """调度日必须是 `YYYY-MM-DD` 这一天本身，不能夹带路径片段。

        为什么必须校验（P1.5，路径穿越）：这个值会被拼进页面级缓存的文件名
        （`ck = f"pe_{fp8}_{selected_date}_..."`），而 `pd.to_datetime` 对
        `'2024-07-15/../../..'` 是**解析成功**的——它照样给出 2024-07-15，
        于是日期看起来正常，缓存路径却跳出了 `.solve_cache`：两个普通鉴权请求
        就能在仓库树里落一个带真实签名的文件，或压到另一天的缓存条目上
        （跨条目投毒）。前端只可能传数据集里的真实日期，收紧成 ISO 日期
        不影响任何正常路径，`tests/test_price_calendar.py` 另有正则守卫。
        """
        if v is None:
            return None
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
            raise ValueError(f"date 必须是 YYYY-MM-DD 格式的调度日，收到 {v!r}")
        try:
            # 正则只保证形状，这里再确认它是一个真实存在的日期（拒绝 2024-13-45）
            datetime.strptime(v, "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError(f"date 不是有效日期: {v!r}") from exc
        return v



def build_router(srv: Any) -> APIRouter:
    router = APIRouter()

    @router.get("/api/bootstrap", dependencies=[Depends(srv.require_permission("read_dashboard"))])
    def bootstrap(request: Request):
        p = srv._sess().params
        # 日期候选一律来自当前生效数据，不再对内置数据硬编码 2024-07-08~28
        #    （硬编码会把数据里真实存在的 07-01~07-07 / 07-29~07-30 静默隐藏，
        #     且换数据后默认日可能落在范围外 → 空 day_data → 页面白屏）。
        dates = srv._sess().available_dates()
        key, base, model, _ = srv._sess().active_llm()
        prov = srv._sess().active_provider()
        with srv._sess().lock:
            if dates and srv._sess().selected_date not in dates:
                srv._sess().selected_date = srv._sess().default_date()
            ck = srv.current_cache_key()
            solved = srv._sess().viz is not None
            return {
                "params": p,
                "selected_date": srv._sess().selected_date,
                "dates": dates,
                "data_info": {
                    "is_custom": srv._sess().custom_data is not None,
                    "rows": int(len(srv._sess().df)),
                    "days": int(srv._sess().df["timestamp"].dt.date.nunique()),
                },
                "llm": {"provider": prov.get("name", "未配置"), "model": model,
                        "has_key": bool(key), "base_url": base},
                "solved": solved,
                "cache_available": srv.cache_available(ck),
                "orchestrator": p["orchestrator"],
                "dr_overlap_warning": srv._sess().dr_overlap_warning,
                # 版本号单一事实来源——前端侧栏版本从此字段动态渲染，消除硬编码漂移
                "version": __version__,
                "username": getattr(request.state, "user", srv.AUTH.username),
                "role": getattr(request.state, "role", "admin"),
                # -15：引擎参数唯一事实来源，前端展示一律从此读取，禁止硬编码
                "engine_config": srv._engine_config(),
                # 求解阶段时间线唯一事实来源（与 STAGE_MAP 同表派生）：
                # 此前前端 app.js 自己内联了 7 组百分比与文案，两边手工对表且已经漂了一处
                # ——前端把"准备调度引擎"标在 3%（一开跑就算完成），而后端 3% 只是刚启动、
                # 25% 才是该阶段真正结束。现在前端只负责渲染这张表。
                "solve_stages": srv.SOLVE_STAGES,
            }


    @router.post("/api/solve", dependencies=[Depends(srv.require_permission("trigger_solve"))])
    def solve(req: SolveReq, request: Request):
        s = srv._sess()
        with s.lock:
            if req.date:
                dates = s.available_dates()
                if dates and req.date not in dates:
                    raise HTTPException(
                        422,
                        f"当前数据集不含日期 {req.date}（可用范围 {dates[0]} ~ {dates[-1]}）",
                    )
                s.selected_date = req.date
        actor = str(getattr(request.state, "user", "session"))
        return srv.start_solve(force_recompute=req.force, actor=actor)


    @router.get("/api/progress", dependencies=[Depends(srv.require_permission("read_dashboard"))])
    def get_progress():
        return srv._sess().get_progress_snapshot()


    @router.get("/api/page/dashboard", dependencies=[Depends(srv.require_permission("read_dashboard"))])
    def page_dashboard():
        if not srv.ensure_solved():
            return JSONResponse({"need_solve": True}, status_code=409)
        rep, base, viz = srv._sess().report, srv._sess().baseline, srv._sess().viz
        b_net = base.arbitrage_revenue_yuan - base.degradation_cost_yuan
        r_net = rep.arbitrage_revenue_yuan - rep.degradation_cost_yuan
        rev_imp = (r_net - b_net) / abs(b_net) * 100 if abs(b_net) > 0.01 else 0
        # 全平电价时 base.arbitrage_revenue_yuan=0 会 ZeroDivisionError → 500（与下方 bv==0 保护不一致）
        arb_imp = ((rep.arbitrage_revenue_yuan - base.arbitrage_revenue_yuan) / base.arbitrage_revenue_yuan * 100
                   if abs(base.arbitrage_revenue_yuan) > 1e-9 else 0.0)
        comp_data = [
            ("套利收益", base.arbitrage_revenue_yuan, rep.arbitrage_revenue_yuan),
            ("衰减成本", base.degradation_cost_yuan, rep.degradation_cost_yuan),
            ("净收益", base.net_revenue_yuan, rep.net_revenue_yuan),
            ("最高温度", base.max_battery_temp_c, rep.max_battery_temp_c),
            ("等效循环", base.equivalent_cycles, rep.equivalent_cycles),
        ]
        comp_rows = []
        better_high = {"套利收益", "净收益"}
        for name, bv, ov in comp_data:
            imp = (ov - bv) / abs(bv) * 100 if bv != 0 else 0
            if bv == 0:
                status = "flat"
            elif abs(imp) < 0.05:
                status = "flat"
            else:
                good = (imp > 0) if name in better_high else (imp < 0)
                status = ("good" if good else "bad") if name in better_high else \
                         ("bad" if imp > 0 else "good-cut")
            fmt = (lambda x: f"{x:.3f}") if name == "等效循环" else \
                  (lambda x: f"{x:.1f}℃") if name == "最高温度" else (lambda x: f"{x:,.2f}")
            comp_rows.append({"name": name, "base": fmt(bv), "opt": fmt(ov),
                              "imp": round(imp, 1), "status": status})
        annual_arb = rep.arbitrage_revenue_yuan * 365 / 10000
        # DR 补贴年化系数 50 = 每周有效 DR 事件 ≈ 50 次的显式假设（原为凭空的魔法数）
        annual_dr = rep.dr_subsidy_yuan * 50 / 10000
        annual_deg = rep.degradation_cost_yuan * 365 / 10000
        return {
            "kpis": {
                "net": {"value": rep.net_revenue_yuan, "delta": round(rev_imp, 1)},
                "arb": {"value": rep.arbitrage_revenue_yuan, "delta": round(arb_imp, 1)},
                "temp": {"value": rep.max_battery_temp_c, "warn": rep.max_battery_temp_c >= 45},
                "cycles": {"value": rep.equivalent_cycles, "deg": rep.degradation_cost_yuan},
            },
            "waterfall": {
                "x": ["峰谷套利", "DR补贴", "衰减成本", "净收益"],
                "y": [rep.arbitrage_revenue_yuan, rep.dr_subsidy_yuan, -rep.degradation_cost_yuan],
                "total": rep.net_revenue_yuan,
            },
            "comp_rows": comp_rows,
            "annual": {"arb": round(annual_arb, 1), "dr": round(annual_dr, 1),
                       "deg": round(annual_deg, 1), "net": round(annual_arb + annual_dr - annual_deg, 1)},
            # 此前本端点未返回 alerts，而 web/js/pages.js 的告警警示条读的正是
            #   d.alerts —— 字段缺失导致该渲染分支恒为假，负荷预测降级 / 温度超限
            #   等告警在「数据总览」页永远不显示（渲染代码成了死代码）。
            #   现与 /api/page/thermal 的 report_dict() 保持同构透传。
            "alerts": [str(a) for a in (getattr(rep, "alerts", None) or [])],
            "series": srv.viz_series(viz),
            "dr_windows": srv.dr_windows(),
            "demand": srv.demand_block(),
            "soc_range": [srv._sess().params["soc_min"], srv._sess().params["soc_max"]],
            "explanation": {"text": getattr(rep, "explanation", "") or "",
                            "source": getattr(rep, "explanation_source", "none") or "none"},
        }


    @router.get("/api/page/scheduling", dependencies=[Depends(srv.require_permission("read_dashboard"))])
    def page_scheduling():
        if not srv.ensure_solved():
            return JSONResponse({"need_solve": True}, status_code=409)
        rep, base, viz = srv._sess().report, srv._sess().baseline, srv._sess().viz
        p = srv._sess().params
        charge_total = float(np.sum(viz["charge_power"])) * 0.25
        discharge_total = float(np.sum(viz["discharge_power"])) * 0.25
        soc_start = float(viz["soc"][0])
        soc_end = float(viz["soc"][-1])
        _solve_cfg = srv._sess().solve_cfg or CONFIG
        _rated_cap = _solve_cfg.battery.rated_capacity_kwh
        delta_soc_energy = (soc_start - soc_end) * _rated_cap
        effective_charge = charge_total + max(0, delta_soc_energy)
        rt_eff = min(discharge_total / effective_charge * 100 if effective_charge > 0 else 0, 100.0)
        # 零除保护（全平电价时 base 套利收益为 0）
        arb_imp = ((rep.arbitrage_revenue_yuan - base.arbitrage_revenue_yuan) / base.arbitrage_revenue_yuan * 100
                   if abs(base.arbitrage_revenue_yuan) > 1e-9 else 0.0)
        # 时段说明取自 PRICE_PERIODS（单一事实来源）。此前这里又抄了一份时段文字
        # （"高峰 08-10, 18-21" / "平段 07-08, 12-18" / "低谷 00-07, 21-24"），
        # 与内置数据实际计价用的划分是第三、四套口径——用户在设置页看到的时段
        # 和引擎真正按哪一档算钱，两件事对不上。
        from src.data.data_generator import PRICE_PERIODS as _PP
        _field_to_param = {"spike_price": "price_peak", "peak_price": "price_high",
                           "flat_price": "price_flat", "valley_price": "price_valley"}
        _cls_to_tone = {"st-danger": "danger", "st-warn": "warning",
                        "st-neutral": "flat", "st-ok": "ok"}
        prices = [
            {"tag": _per["name"], "range": _per["hours"], "tone": _cls_to_tone[_per["cls"]],
             "price": p[_field_to_param[_per["price_field"]]]}
            for _per in _PP
        ]
        return {
            "price_cards": prices,
            "kpis": {"arb": rep.arbitrage_revenue_yuan, "charge": charge_total,
                     "discharge": discharge_total, "rt_eff": rt_eff,
                     "rated_power": p["rated_power"],
                     "peak_discharge": float(np.max(viz["discharge_power"])),
                     "released": max(0, delta_soc_energy),
                     "effective_charge": effective_charge},
            "series": srv.viz_series(viz),
            "soc_range": [p["soc_min"], p["soc_max"]],
            "compare": {"opt": srv.report_dict(rep), "base": srv.report_dict(base),
                        "arb_imp": round(arb_imp, 1)},
        }


    @router.get("/api/page/thermal", dependencies=[Depends(srv.require_permission("read_dashboard"))])
    def page_thermal():
        if not srv.ensure_solved():
            return JSONResponse({"need_solve": True}, status_code=409)
        srv._compute_pure_econ()
        rep, viz = srv._sess().report, srv._sess().viz
        # 58 = 96 点中的 14:30 时刻（58/4=14.5h），原为无注释魔法数
        cur_idx = min(58, len(viz["soc"]) - 1)
        from src.models.battery_thermal_model import estimate_temperature_rise
        reject_temp = estimate_temperature_rise(power_kw=800, duration_hours=1.0,
                                                ambient_temp=float(np.mean(viz["ambient_temp"])),
                                                initial_temp=float(rep.max_battery_temp_c))
        # DR 事件日志
        dr_responses = viz.get("dr_responses", [])
        log_rows = []
        for i, dr in enumerate(dr_responses):
            sig = srv._sess().dr_signals[i] if i < len(srv._sess().dr_signals) else None
            time_str = pd.to_datetime(sig.start_time).strftime("%H:%M") if sig else "-"
            event_type = "削峰响应（电网指令）" if sig and sig.dr_type == "peak_shaving" else "填谷响应"
            target_kw = sig.target_reduction_kw if sig else 0
            raw_reason = str(getattr(dr, "reason", "") or "").strip()
            if dr.accepted:
                dt_rise = dr.max_temp_during_dr_c - np.mean(viz["ambient_temp"])
                log_rows.append({"time": time_str, "type": event_type,
                                 "action": f"要求放电{target_kw:.0f}kW -> 实际{dr.response_power_kw:.0f}kW",
                                 "thermal": f"通过（温升{dt_rise:.1f}℃）",
                                 "reason": raw_reason,
                                 "reject_category": None,
                                 "status": "执行", "net": f"+{dr.net_dr_revenue_yuan:.0f}元"})
            else:
                _fc = getattr(dr, "feasibility_check", None) or {}
                _thermal_fc = _fc.get("thermal_safety") if isinstance(_fc, dict) else None
                _is_thermal_rej = (
                    "热安全" in raw_reason
                    or "超温" in raw_reason
                    or (isinstance(_thermal_fc, dict) and _thermal_fc.get("safe") is False and "温度" in raw_reason)
                )
                if _is_thermal_rej:
                    rej_cat = "thermal"
                    thermal_txt = f"超温驳回（预计 {dr.max_temp_during_dr_c:.1f}℃）"
                elif "功率裕度" in raw_reason or "额定功率" in raw_reason or "剩余可响应功率" in raw_reason:
                    rej_cat = "power_margin"
                    thermal_txt = "功率裕度不足驳回"
                elif "SOC" in raw_reason.upper():
                    rej_cat = "soc"
                    thermal_txt = "SOC 不足驳回"
                else:
                    rej_cat = "other"
                    thermal_txt = f"驳回（{raw_reason}）" if raw_reason else "驳回"
                log_rows.append({"time": time_str, "type": event_type,
                                 "action": f"要求放电{target_kw:.0f}kW",
                                 "thermal": thermal_txt,
                                 "reason": raw_reason,
                                 "reject_category": rej_cat,
                                 "status": "拒绝", "net": "0元"})
        # 删除硬编码虚构日志"15:45 削峰响应 800kW 驳回"——默认 DR 事件中
        # 并不存在该事件，此前无条件混进生产返回值且前端无标注，属于展示编造内容。
        # 热安全"预驳回"评估保留为独立字段，前端可按需展示。
        return {
            "eng": {"report": srv.report_dict(rep), "series": srv.viz_series(viz)},
            "pure_econ": {
                "report": srv.report_dict(srv._sess().pe_report),
                "series": srv.viz_series(srv._sess().pe_viz),
            },
            "current": {"soc": float(viz["soc"][cur_idx] * 100), "temp": float(viz["battery_temp"][cur_idx]),
                        "label": "14:30 时刻"},
            "soc_range": [srv._sess().params["soc_min"], srv._sess().params["soc_max"]],
            "ambient_mean": round(float(np.mean(viz["ambient_temp"])), 1),
            "dr_log": log_rows,
            # 热安全预评估（真实计算值，非事件日志）：800kW 持续 1h 的预估温度
            "thermal_preflight": {"power_kw": 800, "duration_hours": 1.0,
                                  "estimated_temp_c": round(reject_temp, 1),
                                  "threshold_c": (srv._sess().solve_cfg or CONFIG).battery.temp_normal_max},
        }


    @router.get("/api/page/dr", dependencies=[Depends(srv.require_permission("read_dashboard"))])
    def page_dr():
        if not srv.ensure_solved():
            return JSONResponse({"need_solve": True}, status_code=409)
        viz = srv._sess().viz
        dr_responses = viz.get("dr_responses", [])
        hist = []
        for i, d in enumerate(dr_responses):
            sig = srv._sess().dr_signals[i] if i < len(srv._sess().dr_signals) else None
            t = (f"{pd.to_datetime(sig.start_time).strftime('%H:%M')}-{pd.to_datetime(sig.end_time).strftime('%H:%M')}"
                 if sig else "-")
            _dt_map = {"peak_shaving": "削峰", "valley_filling": "填谷"}
            dtype = _dt_map.get(sig.dr_type, "备用") if sig else "备用"
            hist.append({"time": t, "type": dtype,
                         "target": f"{sig.target_reduction_kw:.0f}" if sig else "-",
                         "energy": f"{d.response_energy_kwh:.0f}",
                         "subsidy": f"{d.subsidy_revenue_yuan:.2f}",
                         "accepted": bool(d.accepted),
                         "reason": (d.reason if not d.accepted else "-") or "-"})
        total_subsidy = sum(d.subsidy_revenue_yuan for d in dr_responses if d.accepted)
        total_energy = sum(d.response_energy_kwh for d in dr_responses if d.accepted)
        accepted = sum(1 for d in dr_responses if d.accepted)
        gantt, details = [], []
        for i, d in enumerate(dr_responses):
            sig = srv._sess().dr_signals[i] if i < len(srv._sess().dr_signals) else None
            if not sig:
                continue
            sh = pd.to_datetime(sig.start_time)
            eh = pd.to_datetime(sig.end_time)
            details.append({"idx": i + 1, "accepted": bool(d.accepted),
                            "time": f"{sh.strftime('%H:%M')}-{eh.strftime('%H:%M')}",
                            "target": sig.target_reduction_kw, "actual": d.response_power_kw,
                            "subsidy": d.subsidy_revenue_yuan, "net": d.net_dr_revenue_yuan})
        temp_threshold = float((srv._sess().solve_cfg or CONFIG).battery.temp_normal_max)
        max_temp_dr = max((d.max_temp_during_dr_c for d in dr_responses), default=0.0)
        temp_pass = bool(all(
            (d.feasibility_check or {}).get("thermal_safety", {}).get("safe", d.max_temp_during_dr_c < temp_threshold)
            for d in dr_responses
        )) if dr_responses else True
        soc_checks = [(d.feasibility_check or {}).get("soc_constraint") for d in dr_responses]
        soc_checks = [c for c in soc_checks if isinstance(c, dict)]
        soc_pass = bool(all(c.get("feasible", True) for c in soc_checks)) if soc_checks else True
        if soc_checks:
            min_avail = min(float(c.get("max_soc_power_kw", 0.0)) for c in soc_checks)
            soc_detail = f"最大可支撑 {min_avail:.0f}kW" + (" · 充足" if soc_pass else " · SOC不足")
        else:
            soc_detail = "无DR事件" if not dr_responses else "电量充足 · 可响应"
        power_checks = [(d.feasibility_check or {}).get("power_constraint") for d in dr_responses]
        power_checks = [c for c in power_checks if isinstance(c, dict)]
        power_pass = bool(all(c.get("feasible", True) for c in power_checks)) if power_checks else True
        rated_kw = srv._sess().params["rated_power"]
        if power_checks:
            max_feas = min(float(c.get("feasible_kw", rated_kw)) for c in power_checks)
            power_detail = f"可执行 {max_feas:.0f}kW / 额定 {rated_kw}kW"
        else:
            power_detail = f"≤额定功率{rated_kw}kW"
        return {
            "history": hist,
            "kpis": {"total": len(dr_responses), "subsidy": round(total_subsidy, 2),
                     "energy": round(total_energy), "rejected": len(dr_responses) - accepted},
            "gantt": gantt or None,
            "details": details,
            "feasibility": {
                "temp_pass": temp_pass,
                "max_temp": round(max_temp_dr, 1),
                "temp_threshold": temp_threshold,
                "soc_pass": soc_pass,
                "soc_detail": soc_detail,
                "power_pass": power_pass,
                "power_detail": power_detail,
                "rated_power": rated_kw,
            },
        }


    @router.get("/api/page/forecast", dependencies=[Depends(srv.require_permission("read_dashboard"))])
    def page_forecast():
        if not srv.ensure_solved():
            return JSONResponse({"need_solve": True}, status_code=409)
        rep, viz = srv._sess().report, srv._sess().viz
        load_fc = np.asarray(viz["load_forecast"], dtype=float)
        load_act = viz.get("load_actual")
        load_act = np.asarray(load_act, dtype=float) if load_act is not None else load_fc
        mape_raw = float(viz.get("forecast_mape_raw", 0.0) or 0.0)
        mape_cur = float(rep.forecast_mape or 0.0)
        phys_imp = (mape_raw - mape_cur) / mape_raw * 100 if mape_raw > 0 else 0.0
        # 特征重要性 top6
        fi_raw = viz.get("feature_importance", {}) or {}
        fi_label = {"lag_1": "滞后15min负荷", "lag_4": "滞后1h负荷", "lag_96": "滞后1天负荷",
                    "lag_672": "滞后7天负荷", "rolling_mean_4": "近1h均值", "rolling_mean_96": "近24h均值",
                    "rolling_std_96": "近24h波动", "hour_float": "小时", "weekday": "星期",
                    "is_weekend": "是否周末", "day_of_year": "年内日序", "hour_sin": "小时(周期)",
                    "hour_cos": "小时(周期)", "weekday_sin": "星期(周期)", "weekday_cos": "星期(周期)",
                    "temp": "环境温度", "temp_lag_1": "温度(滞后)", "temp_change": "温度变化"}
        fi = [{"name": fi_label.get(k, k), "value": round(float(v), 1)}
              for k, v in list(fi_raw.items())[:6]]
        # 误差直方图（20 bins, clip 0-20）
        synthetic = False
        if load_act is not None and not np.array_equal(load_act, load_fc) and np.all(load_act != 0):
            errors = np.clip(np.abs(load_fc - load_act) / load_act * 100, 0, 20)
        else:
            # 无实际负荷时不再编造"预测误差直方图"冒充真实数据——
            # 改为返回空直方图并显式标注 synthetic=true，前端打"示例数据"角标
            synthetic = True
            errors = np.zeros(96)
        counts, edges = np.histogram(errors, bins=20, range=(0, 20))
        hist = [{"mid": round((edges[i] + edges[i + 1]) / 2, 2), "count": int(counts[i])} for i in range(20)]
        # 工作日/周末平均形态按数据指纹缓存，避免每次切页全表复制与 groupby
        s = srv._sess()
        fp = s.data_fingerprint()
        if s._weekday_profile_cache is not None and s._weekday_profile_cache[0] == fp:
            weekday_profile = s._weekday_profile_cache[1]
        else:
            _df = s.df
            _hi = _df["timestamp"].dt.hour * 4 + _df["timestamp"].dt.minute // 15
            _wk = _df["timestamp"].dt.weekday >= 5
            wd = _df.loc[~_wk, "load_kw"].groupby(_hi[~_wk]).mean()
            we = _df.loc[_wk, "load_kw"].groupby(_hi[_wk]).mean()
            h96 = [round(i / 4, 3) for i in range(96)]
            wd_vals = [round(float(wd.get(i)), 1) if pd.notna(wd.get(i)) else None for i in range(96)]
            we_vals = [round(float(we.get(i)), 1) if pd.notna(we.get(i)) else None for i in range(96)]
            weekday_profile = {"hours": h96, "weekday": wd_vals, "weekend": we_vals}
            s._weekday_profile_cache = (fp, weekday_profile)
        return {
            "kpis": {"mape": mape_cur, "peak": float(np.max(load_fc)), "valley": float(np.min(load_fc)),
                     "phys_imp": round(phys_imp, 1), "mape_raw": mape_raw,
                     "is_custom": s.custom_data is not None},
            "series": srv.viz_series(viz),
            "has_actual": load_act is not None and not np.array_equal(load_act, load_fc),
            "feature_importance": fi,
            "error_hist": hist,
            "error_hist_synthetic": synthetic,  # true=无实际数据，直方图为空（前端显示"暂无数据"）
            "weekday_profile": weekday_profile,
        }



    return router
