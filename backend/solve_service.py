"""求解缓存、调度编排与视图数据结构构建服务。"""
from __future__ import annotations

import hashlib
import os
import threading
import time
from dataclasses import replace
from typing import Any, Optional

import errors as errors_mod
import numpy as np
import pandas as pd
from state import (
    _CURRENT_SESSION,
    _SOLVE_POOL,
    MODEL_CALIBER_VERSION,
    PRICE_RULE_VERSION,
    STAGE_MAP,
    AppState,
    _sess,
)

from src.agents.coordinator_agent import CoordinatorAgent
from src.agents.demand_response_agent import DRSignal
from src.agents.langgraph_coordinator import LangGraphCoordinator
from src.agents.storage_optimization_agent import StorageOptimizationAgent
from src.data import upload_adapter as _upload_adapter
from src.utils import cache_security, trace
from src.utils.config import CONFIG, use_config
from src.utils.logger import get_logger

_log = get_logger("server")
log = get_logger(__name__)
_LRU_WRITE_COUNTER = 0
_LRU_COUNTER_LOCK = threading.Lock()
_PERSIST_SITE_DAY = None
_AUDIT_SAFE = None
_GET_TS_STORE = None


def set_persist_hooks(*, persist_site_day=None, audit_safe=None, get_ts_store=None) -> None:
    """由 server.py 注入唯一 TSStore 持久化、审计与查询钩子，避免循环依赖。"""
    global _PERSIST_SITE_DAY, _AUDIT_SAFE, _GET_TS_STORE
    _PERSIST_SITE_DAY = persist_site_day
    _AUDIT_SAFE = audit_safe
    _GET_TS_STORE = get_ts_store


def _require_persistence_enabled() -> bool:
    return (os.getenv("ENERGY_REQUIRE_PERSISTENCE") or "").strip().lower() in ("1", "true", "yes", "on")


def _persist_solve_result(
    s: "AppState",
    report: Any,
    viz: Any,
    cache_key: str,
    *,
    actor: str = "session",
    cache_hit: bool = False,
) -> tuple[bool, Optional[str]]:
    date = str(s.selected_date or "")
    if not date:
        return True, None
    run_id = f"solve-{date}-{cache_key[:12]}"
    persisted = True
    persist_error: Optional[str] = None
    if _PERSIST_SITE_DAY is not None:
        try:
            df = s.df
            target_d = pd.to_datetime(date).date()
            day_df = df[df["timestamp"].dt.date == target_d] if not df.empty else df
            fc = None
            if isinstance(viz, dict) and viz.get("load_forecast") is not None:
                fc = (f"forecast:{run_id}", [float(x) for x in viz["load_forecast"]])
            applied_ov = viz.get("applied_operator_override", []) if isinstance(viz, dict) else []
            targets_kw = None
            if isinstance(viz, dict) and viz.get("charge_power") is not None and viz.get("discharge_power") is not None:
                ch_arr = list(viz["charge_power"])[:96]
                dis_arr = list(viz["discharge_power"])[:96]
                if len(ch_arr) == len(dis_arr) and len(ch_arr) > 0:
                    targets_kw = [round(float(d) - float(c), 3) for d, c in zip(dis_arr, ch_arr, strict=True)]
            summary = {
                "actor": actor,
                "cache_hit": bool(cache_hit),
                "net_revenue_yuan": float(getattr(report, "net_revenue_yuan", 0.0)),
                "arbitrage_revenue_yuan": float(getattr(report, "arbitrage_revenue_yuan", 0.0)),
                "degradation_cost_yuan": float(getattr(report, "degradation_cost_yuan", 0.0)),
                "max_battery_temp_c": float(getattr(report, "max_battery_temp_c", 0.0)),
                "equivalent_cycles": float(getattr(report, "equivalent_cycles", 0.0)),
                "applied_operator_override": applied_ov,
            }
            if targets_kw is not None:
                summary["targets_kw"] = targets_kw
            _PERSIST_SITE_DAY(
                site_id="default",
                day_df=day_df,
                run_id=run_id,
                date=date,
                params=dict(s.params),
                report_summary=summary,
                source="solve",
                belief_forecast=fc,
            )
        except Exception as exc:
            persisted = False
            persist_error = str(exc)[:200]
            _log.warning("求解结果落库失败: %s", exc)
    if _AUDIT_SAFE is not None:
        _AUDIT_SAFE(
            actor,
            "solve",
            {"date": date, "cache_hit": bool(cache_hit), "run_id": run_id, "persisted": persisted},
        )
    return persisted, persist_error

def _active_manual_dr_for_date(s: "AppState", date: str) -> list:
    """仅返回匹配指定调度日的手动 DR 信号，防止切换日期后旧信号残留。"""
    prefix = f"{date} "
    return [sig for sig in s.manual_dr_signals if str(sig.start_time).startswith(prefix)]


def _cache_key_payload(s: "AppState", *, include_degradation: Optional[bool] = None,
                       include_thermal: Optional[bool] = None) -> str:
    p = s.params
    inc_deg = p["include_degradation"] if include_degradation is None else include_degradation
    inc_th = p["include_thermal"] if include_thermal is None else include_thermal
    dr: list[tuple[Any, ...]] = []
    if p["enable_dr"]:
        dr.append(("default",))
    for sig in _active_manual_dr_for_date(s, s.selected_date):
        dr.append((str(sig.start_time), str(sig.end_time), getattr(sig, "target_reduction_kw", 0),
                   getattr(sig, "subsidy_per_kwh", 0), getattr(sig, "dr_type", "")))
    from src.utils.schedule_override import operator_override_digest

    bat = CONFIG.battery
    ovr_store = _GET_TS_STORE() if _GET_TS_STORE is not None else None
    ovr_sig = operator_override_digest(ovr_store, str(s.selected_date), site_id="default")
    return "|".join([
        str(s.selected_date),
        f"pv{PRICE_RULE_VERSION}",
        f"mv{MODEL_CALIBER_VERSION}",
        str(p["orchestrator"]),
        f"{p['soc_min']}", f"{p['soc_max']}", f"{p['rated_power']}",
        f"{bat.rated_capacity_kwh}|{bat.cycle_life}|{bat.total_battery_cost}|{bat.temp_normal_max}",
        ",".join(str(x) for x in (p["price_peak"], p["price_high"], p["price_flat"], p["price_valley"])),
        "1" if p["enable_dr"] else "0", repr(dr),
        "1" if p["use_ml_forecast"] else "0",
        "1" if inc_th else "0",
        "1" if inc_deg else "0",
        f"{p['xgb_max_depth']}", f"{p['xgb_lr']}", f"{p['xgb_n_est']}",
        "1" if p.get("xgb_temp_corr", True) else "0",
        "1" if p.get("xgb_floor", True) else "0",
        "1" if p.get("xgb_recursive", True) else "0",
        "1" if p.get("optimize_demand_charge", False) else "0",
        f"{p.get('month_to_date_peak_kw', 0.0)}",
        str(p.get("dr_settlement_mode", "delta_power")),
        f"ovr{ovr_sig}",
        s.data_fingerprint(),
    ])


def current_cache_key() -> str:
    raw = _cache_key_payload(_sess())
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _load_disk(cache_key):
    """修复：缓存文件带 HMAC-SHA256 签名，篡改/投毒文件验签失败按未命中处理。
    缓存值从裸 tuple 改为带版本号的 dict（v2），兼容读取旧版 4-tuple。

    载荷格式：v1.2.3 及更早为 pickle（`.pkl`），现为纯 JSON（`.json`）。
    旧文件因魔数不同一律按未命中处理——保留 pickle 读取路径等于保留 RCE 原语。

    viz 完整性校验：缓存命中路径同样要过一遍，否则残缺的 viz 会一路流到前端。
    真实故障：_save_disk 落盘的 viz 恒为 None（解包错位），若不加校验，
    start_solve 会把 s.viz=None 当 cache_hit 返回 → /api/page/* 永远 409、
    前端"多次自动重跑失败"（Web 端白屏）。
    """
    try:
        obj = cache_security.load_signed(_sess()._SOLVE_DISK_DIR,
                                         cache_key + cache_security.CACHE_SUFFIX)
        if isinstance(obj, dict) and obj.get("v") == 2:
            cand = (obj["report"], obj["baseline"], obj["dr"], obj["viz"])
        elif isinstance(obj, tuple) and len(obj) == 4:
            cand = obj  # 旧版格式兼容
        else:
            return None
        _report, _baseline, _dr, _viz = cand
        if not (isinstance(_viz, dict) and _viz.get("time_index") is not None):
            _log.warning("磁盘缓存 viz 缺 time_index（坏条目），按未命中处理 key=%s", cache_key[:8])
            return None
        return cand
    except Exception:
        _log.warning("磁盘缓存读取失败 key=%s", cache_key[:8], exc_info=True)
    return None


def _save_disk(cache_key, obj):
    global _LRU_WRITE_COUNTER
    report, baseline, dr, viz = obj
    cache_security.save_signed(_sess()._SOLVE_DISK_DIR,
                               cache_key + cache_security.CACHE_SUFFIX,
                               {"v": 2, "report": report, "baseline": baseline,
                                "dr": dr, "viz": viz})
    # LRU 节流：每 10 次写入执行一次目录扫描（避免高并发写盘重复 listdir + stat）
    with _LRU_COUNTER_LOCK:
        _LRU_WRITE_COUNTER += 1
        should_prune = (_LRU_WRITE_COUNTER == 1) or (_LRU_WRITE_COUNTER % 10 == 0)
    if should_prune:
        cache_security.enforce_disk_lru(_sess()._SOLVE_DISK_DIR, max_files=50, max_total_mb=1024.0)


def _cap_solved_keys(s: "AppState", max_keys: int = 64):
    """内存缓存键集合加上限，超限按插入序淘汰（防反复调参撑爆内存）。"""
    if len(s._SOLVED_KEYS) > max_keys:
        for k in sorted(s._SOLVED_KEYS)[:len(s._SOLVED_KEYS) - max_keys]:
            s._SOLVED_KEYS.discard(k)


def cache_available(cache_key) -> bool:
    return (cache_key in _sess()._SOLVED_KEYS) or (_load_disk(cache_key) is not None)


class _CachedCoordinator:
    """磁盘缓存重建用的最小协调器：只把已缓存的 viz 交出去，不重跑 MILP。"""
    def __init__(self, viz):
        self._viz = viz
    def get_visualization_data(self):
        return self._viz


def _do_solve(cache_key: str):
    """同步执行求解（应在线程中调用）。"""
    from src.utils.market_rules import load_market_rule_pack
    from src.utils.schedule_override import apply_operator_overrides

    p = dict(_sess().params)
    _df = _sess().df.copy()
    _date = _sess().selected_date
    _rule_pack = load_market_rule_pack()
    _store = _GET_TS_STORE() if _GET_TS_STORE is not None else None
    _df, applied_override = apply_operator_overrides(_df, _store, _date, site_id="default")
    # CONFIG frozen 不可变——本线程内注入配置快照，不污染全局，用户间互不干扰
    _solve_cfg = replace(
        CONFIG,
        battery=replace(
            CONFIG.battery,
            soc_min=p["soc_min"] / 100,
            soc_max=p["soc_max"] / 100,
            rated_power_kw=p["rated_power"],
        ),
        demand=replace(
            CONFIG.demand,
            optimize_demand_charge=bool(p.get("optimize_demand_charge", False)),
            min_contract_capacity_ratio=float(
                _rule_pack.region.get("demand_contract_min_ratio", CONFIG.demand.min_contract_capacity_ratio)
            ),
            over_contract_band=float(
                _rule_pack.region.get("demand_over_penalty_threshold", CONFIG.demand.over_contract_band)
            ),
            high_load_factor_kwh_per_kva=float(
                _rule_pack.region.get("high_load_factor_kwh_per_kva", CONFIG.demand.high_load_factor_kwh_per_kva)
            ),
            high_load_factor_discount=float(
                _rule_pack.region.get("high_load_factor_discount", CONFIG.demand.high_load_factor_discount)
            ),
        ),
    )

    price_custom = {"peak": p["price_peak"], "high": p["price_high"],
                    "flat": p["price_flat"], "valley": p["price_valley"]}
    # 默认值从 CONFIG.price 取，不再抄一份字面量：抄的这份会跟着前端设置页走，
    # 而电价口径一改（如 331 号文重推四个价）就会静默判定"用户自定义了电价"，
    # 让每次求解都走一遍"替换价格"分支并覆盖内置数据的价格列。
    price_defaults = {"peak": CONFIG.price.spike_price, "high": CONFIG.price.peak_price,
                      "flat": CONFIG.price.flat_price, "valley": CONFIG.price.valley_price}
    if any(abs(price_custom[k] - price_defaults[k]) > 1e-6 for k in price_defaults):
        # 时段划分仍走 PRICE_PERIODS（SSOT），只替换价格值——此前这里又内联了一份
        #    时段划分，与内置数据使用的分段不一致。
        from dataclasses import replace as _dc_replace
        _custom_price_cfg = _dc_replace(
            CONFIG.price,
            spike_price=price_custom["peak"], peak_price=price_custom["high"],
            flat_price=price_custom["flat"], valley_price=price_custom["valley"])
        _df = _df.copy()
        _df["price_yuan_per_kwh"] = _upload_adapter.vectorized_default_prices(
            _df["timestamp"], price_cfg=_custom_price_cfg)

    dr_list: list[tuple[Any, ...]] = []
    if p["enable_dr"]:
        dr_list.append(("default",))
    for s in _active_manual_dr_for_date(_sess(), _date):
        dr_list.append((str(s.start_time), str(s.end_time), getattr(s, "target_reduction_kw", 0),
                        getattr(s, "subsidy_per_kwh", 0), getattr(s, "dr_type", "")))
    dr_signals = []
    _dr_mode = str(p.get("dr_settlement_mode", "delta_power"))
    for d in dr_list:
        if d[0] == "default":
            dr_signals.append(DRSignal(start_time=f"{_date} 15:00", end_time=f"{_date} 17:00",
                                       target_reduction_kw=400.0, subsidy_per_kwh=0.8,
                                       dr_type="peak_shaving", settlement_mode=_dr_mode))
            # 第二个事件曾在 19:30-20:30：那是按旧日历的"尖峰 19-21"选的。
            # 331 号文下 19 点后是平段，削峰事件落在平段语义不成立，改到 11-12（尖峰/高峰重叠）。
            dr_signals.append(DRSignal(start_time=f"{_date} 11:00", end_time=f"{_date} 12:00",
                                       target_reduction_kw=500.0, subsidy_per_kwh=1.0,
                                       dr_type="peak_shaving", settlement_mode=_dr_mode))
        else:
            dr_signals.append(DRSignal(start_time=d[0], end_time=d[1], target_reduction_kw=d[2],
                                       subsidy_per_kwh=d[3], dr_type=d[4], settlement_mode=_dr_mode))
    overlap_warning = ""
    if len(dr_signals) > 1:
        sorted_dr = sorted(dr_signals, key=lambda s: str(s.start_time))
        for i in range(len(sorted_dr) - 1):
            if str(sorted_dr[i].end_time) > str(sorted_dr[i + 1].start_time):
                overlap_warning = (f"⚠️ DR事件时间重叠：{sorted_dr[i].start_time}~{sorted_dr[i].end_time} 与 "
                                   f"{sorted_dr[i+1].start_time}~{sorted_dr[i+1].end_time}，可能导致响应量重复计算")
                break

    xgb_params = {"max_depth": int(p["xgb_max_depth"]), "learning_rate": float(p["xgb_lr"]),
                  "n_estimators": int(p["xgb_n_est"])}
    day_data = _df[_df["timestamp"].dt.date == pd.to_datetime(_date).date()]
    price = day_data["price_yuan_per_kwh"].values
    ambient = day_data["ambient_temp_c"].values
    baseline = StorageOptimizationAgent(_solve_cfg).baseline_strategy(price, ambient)

    key, base_url, model, _ = _sess().active_llm()
    llm_creds = (key, base_url, model) if key else None
    # use_config 包住求解全程：LangGraph 节点函数内 active_config() 读到本线程快照
    with use_config(_solve_cfg):
        coordinator: Any
        if p["orchestrator"] == "LangGraph":
            coordinator = LangGraphCoordinator(_solve_cfg)
            report = coordinator.run_daily_scheduling(
                date=_date, historical_data=_df, dr_signals=dr_signals,
                use_ml_forecast=p["use_ml_forecast"], include_thermal=p["include_thermal"],
                include_degradation=p["include_degradation"], xgb_params=xgb_params,
                xgb_temp_corr=bool(p.get("xgb_temp_corr", True)),
                xgb_floor=bool(p.get("xgb_floor", True)),
                xgb_recursive=bool(p.get("xgb_recursive", True)),
                baseline=baseline, progress_cb=lambda node: _on_stage(node),
                llm_credentials=llm_creds)
        else:
            coordinator = CoordinatorAgent(
                config=_solve_cfg,
                xgb_params=xgb_params,
                xgb_floor=bool(p.get("xgb_floor", True)),
                xgb_recursive=bool(p.get("xgb_recursive", True)),
            )
            report = coordinator.run_daily_scheduling(
                date=_date, historical_data=_df, dr_signals=dr_signals,
                use_ml_forecast=p["use_ml_forecast"], include_thermal=p["include_thermal"],
                include_degradation=p["include_degradation"],
                xgb_temp_corr=bool(p.get("xgb_temp_corr", True)))
    viz = coordinator.get_visualization_data()
    if isinstance(viz, dict):
        viz["applied_operator_override"] = applied_override
        viz["market_rule_pack"] = _rule_pack.pack_id
    _save_disk(cache_key, (report, baseline, dr_signals, viz))
    return coordinator, report, baseline, dr_signals, viz, overlap_warning, _solve_cfg


def _on_stage(node):
    label, frac = STAGE_MAP.get(node, (node, None))
    if label and frac:
        _sess().update_progress(percent=frac, label=label)


def start_solve(force_recompute: bool = False, *, actor: str = "session"):
    """提交求解任务至物理核有界池；命中缓存则同步装载（含世代号防竞态覆盖）。"""
    s = _sess()
    with s.lock:
        if s.progress.get("running"):
            return {"action": "already_running"}
        ck = current_cache_key()
        disk = _load_disk(ck)
        if disk is not None and not force_recompute:
            report, baseline, dr, viz = disk
            p = s.params
            s.solve_cfg = replace(CONFIG, battery=replace(
                CONFIG.battery, soc_min=p["soc_min"] / 100, soc_max=p["soc_max"] / 100,
                rated_power_kw=p["rated_power"]))
            s.coordinator = _CachedCoordinator(viz)
            s.report, s.baseline, s.dr_signals, s.viz = report, baseline, dr, viz
            s.engine = p["orchestrator"]
            s._SOLVED_KEYS.add(ck)
            persisted, persist_error = _persist_solve_result(s, report, viz, ck, actor=actor, cache_hit=True)
            if not persisted and _require_persistence_enabled():
                from fastapi import HTTPException

                raise HTTPException(503, f"持久化失败且已开启 ENERGY_REQUIRE_PERSISTENCE：{persist_error}")
            return {"action": "cache_hit", "persisted": persisted, "persist_error": persist_error}
        if force_recompute:
            s._SOLVED_KEYS.discard(ck)
        epoch = s.solve_epoch
        s.update_progress(running=True, percent=3, label="准备调度引擎…",
                          cache_hit=False, done=False, error="", warning="")

    @trace.traced("solve")
    def _worker():
        token = _CURRENT_SESSION.set(s)
        t0 = time.time()
        try:
            coordinator, report, baseline, dr, viz, warn, solve_cfg = _do_solve(ck)
            with s.lock:
                if s.solve_epoch != epoch:
                    _log.info("求解结果已过期（epoch %d != %d），丢弃不覆写", epoch, s.solve_epoch)
                    if s.progress.get("running"):
                        s.update_progress(running=False, done=True)
                    return
                s.solve_cfg = solve_cfg
                s.coordinator, s.report, s.baseline = coordinator, report, baseline
                s.dr_signals, s.viz = dr, viz
                s.engine = s.params["orchestrator"]
                s.dr_overlap_warning = warn
                s._SOLVED_KEYS.add(ck)
                _cap_solved_keys(s)
                persisted, persist_error = _persist_solve_result(s, report, viz, ck, actor=actor, cache_hit=False)
                if not persisted:
                    s.update_progress(
                        running=False,
                        percent=0,
                        label="结果持久化失败",
                        done=False,
                        persisted=False,
                        persist_error=persist_error,
                        error=f"结果持久化失败：{persist_error}",
                        warning=warn,
                    )
                else:
                    s.update_progress(
                        running=False,
                        percent=100,
                        label="全部智能体执行完毕",
                        done=True,
                        persisted=True,
                        persist_error=None,
                        warning=warn,
                    )
            _log.info("求解完成 key=%s 用时=%.2fs", ck[:8], time.time() - t0)
        except Exception as e:
            _log.error("求解失败 key=%s: %s", ck[:8], e, exc_info=True)
            with s.lock:
                if s.solve_epoch == epoch:
                    s.update_progress(**errors_mod.solve_error_payload(e))
                elif s.progress.get("running"):
                    s.update_progress(running=False, done=True)
        finally:
            _CURRENT_SESSION.reset(token)

    s.solve_future = _SOLVE_POOL.submit(_worker)
    return {"action": "started", "cache_key": ck}


def ensure_solved():
    """页面数据接口守卫：未就绪时自动触发求解。"""
    s = _sess()
    if s.viz is None and not s.progress["running"]:
        start_solve()
    return s.viz is not None


# ================= 序列化工具 =================
def hours_of(viz):
    t = pd.to_datetime(pd.Series(viz["time_index"]))
    return (t.dt.hour + t.dt.minute / 60.0).round(4).tolist()


def report_dict(r) -> dict:
    # solver_status/time_limit_hit 透传前端——用户永远知道看到的是最优解还是次优解
    return {
        "net_revenue_yuan": float(r.net_revenue_yuan),
        "arbitrage_revenue_yuan": float(r.arbitrage_revenue_yuan),
        "dr_subsidy_yuan": float(getattr(r, "dr_subsidy_yuan", 0.0) or 0.0),
        "degradation_cost_yuan": float(r.degradation_cost_yuan),
        "max_battery_temp_c": float(r.max_battery_temp_c),
        "equivalent_cycles": float(r.equivalent_cycles),
        "forecast_mape": float(getattr(r, "forecast_mape", 0.0) or 0.0),
        "solver_status": str(getattr(r, "solver_status", "")),
        "time_limit_hit": bool(getattr(r, "time_limit_hit", False)),
        "mip_gap_pct": float(getattr(r, "mip_gap_pct", 0.0) or 0.0),
        "soc_violation_steps": int(getattr(r, "soc_violation_steps", 0) or 0),
        "energy_balance_error_kwh": float(getattr(r, "energy_balance_error_kwh", 0.0) or 0.0),
        "explanation": str(getattr(r, "explanation", "") or ""),
        "explanation_source": str(getattr(r, "explanation_source", "none") or "none"),
        # 此前 alerts 只生成不消费，负荷预测降级等告警在 Web 端完全看不到。
        #    现透传给前端，由总览页以警示条呈现。
        "alerts": [str(a) for a in (getattr(r, "alerts", None) or [])],
    }


def viz_series(viz) -> dict:
    soc = [round(float(s) * 100, 2) for s in viz["soc"][:96]]
    return {
        "time": [str(t) for t in viz["time_index"]][:96],
        "hours": hours_of(viz)[:96],
        "charge_power": [round(float(x), 1) for x in viz["charge_power"]][:96],
        "discharge_power": [round(float(x), 1) for x in viz["discharge_power"]][:96],
        "soc": soc,
        "battery_temp": [round(float(x), 2) for x in viz["battery_temp"]][:96],
        "price": [round(float(x), 3) for x in viz["price"]][:96],
        "load_forecast": [round(float(x), 1) for x in viz["load_forecast"]][:96],
        "load_actual": ([round(float(x), 1) for x in viz["load_actual"]][:96]
                        if viz.get("load_actual") is not None else None),
        "ambient_temp": [round(float(x), 2) for x in viz["ambient_temp"]][:96],
    }


def dr_windows() -> list:
    out = []
    for dr in _sess().dr_signals:
        sh = pd.to_datetime(dr.start_time)
        eh = pd.to_datetime(dr.end_time)
        out.append({"start": sh.hour + sh.minute / 60.0, "end": eh.hour + eh.minute / 60.0,
                    "label": f"{sh.strftime('%H:%M')}-{eh.strftime('%H:%M')}"})
    return out


def demand_block() -> dict:
    """「基本电费（需量）」卡片的数据，口径全部来自 config.DemandTariffConfig。

    只报**算得出来**的量：当日电网取电峰值（用今天这条调度）+ 整月负荷月峰（用数据集）。
    储能对**月**峰的影响必须整月逐日求解才成立，这里刻意不做"每天都是今天这条调度"的
    外推——那个数由命令行给：`python -m src.utils.demand_charge --demand-cap 2500`。
    把外推值当实测值显示，是这个仓库最不能接受的错误类型。
    """
    from src.utils.demand_charge import basic_charge, effective_contract_kw, grid_import_kw, with_mode

    s = _sess()
    viz = s.viz or {}
    # 卡片的先决条件：有当日调度、有选中日期、有整月数据可数。
    # 缺任何一样都返回 available=False 让前端不渲染——这张卡宁可不出现，
    # 也不能出现一半（月峰用了别的地方的数，就是"把外推值当实测值"）。
    if (viz.get("charge_power") is None or not getattr(s, "selected_date", "")
            or getattr(s, "df", None) is None):
        return {"available": False}
    if viz.get("load_actual") is not None:
        load, load_src = viz["load_actual"], "实际负荷"
    else:
        load, load_src = viz.get("load_forecast"), "预测负荷"
    if load is None:
        return {"available": False}

    grid = grid_import_kw(load, viz["charge_power"], viz["discharge_power"])
    month = str(s.selected_date)[:7]
    month_rows = s.df[s.df["timestamp"].dt.strftime("%Y-%m") == month]
    month_load_peak = (float(month_rows["load_kw"].max()) if len(month_rows)
                       else float(np.max(load)))
    cfg = CONFIG.demand
    monthly_kwh = float(month_rows["load_kw"].sum() * CONFIG.battery.time_step_hours) if len(month_rows) else None
    bills = {
        m: round(basic_charge(month_load_peak, cfg=with_mode(cfg, m), monthly_energy_kwh=monthly_kwh).charge_yuan, 2)
        for m in ("capacity", "contract", "actual")
    }
    r_c = basic_charge(month_load_peak, cfg=with_mode(cfg, "contract"), monthly_energy_kwh=monthly_kwh)
    headroom = round(r_c.band_kw - month_load_peak, 1)
    return {
        "available": True,
        "mode": cfg.mode,
        "price_demand": cfg.demand_price_yuan_per_kw_month,
        "price_capacity": cfg.capacity_price_yuan_per_kva_month,
        "transformer_kva": cfg.transformer_kva,
        "contract_kw": round(effective_contract_kw(cfg), 1),
        "band_kw": round(r_c.band_kw, 1),
        "month": month,
        "month_days_in_dataset": int(pd.to_datetime(month_rows["timestamp"]).dt.date.nunique()),
        "month_load_peak_kw": round(month_load_peak, 1),
        "day_peak_no_storage_kw": round(float(np.max(load)), 1),
        "day_peak_schedule_kw": round(float(np.max(grid)), 1),
        "load_source": load_src,
        "bills": bills,
        # 合同需量制的关键判据：月峰离 105% 阈值还有多少余量。
        # 余量为正 = 现在削峰省不下一分钱基本电费（1583号"未超过按核定值收取"）。
        "headroom_kw": headroom,
        "over_band_kw": round(r_c.over_band_kw, 1),
    }




def _compute_pure_econ():
    """thermal 页纯经济口径（每会话独立 single-flight 锁 + 完整 sha256 键 + 世代号防覆盖）。"""
    s = _sess()
    with s.lock:
        p = dict(s.params)
        date = s.selected_date
        df = s.df
        epoch = s.solve_epoch
        dr_sigs = list(s.dr_signals)
        key_raw = _cache_key_payload(s, include_degradation=False, include_thermal=False)
        ck = "pe_" + hashlib.sha256(key_raw.encode("utf-8")).hexdigest()[:24]
    with s.pe_lock:
        if s.pe_cache_key == ck and s.pe_report is not None:
            return
        try:
            disk_obj = cache_security.load_signed(s._SOLVE_DISK_DIR, ck + cache_security.CACHE_SUFFIX)
            if isinstance(disk_obj, dict) and disk_obj.get("v") == 2:
                with s.lock:
                    if s.solve_epoch == epoch:
                        s.pe_report = disk_obj["pe_report"]
                        s.pe_viz = disk_obj["pe_viz"]
                        s.pe_cache_key = ck
                log.info("thermal pe 磁盘缓存命中: %s", ck)
                return
        except Exception:
            log.warning("thermal pe 磁盘缓存读取失败，走重算", exc_info=True)
        _pe_cfg = replace(CONFIG, battery=replace(
            CONFIG.battery, soc_min=p["soc_min"] / 100, soc_max=p["soc_max"] / 100,
            rated_power_kw=p["rated_power"]))
        pe_df = df
        price_defaults = {"peak": CONFIG.price.spike_price, "high": CONFIG.price.peak_price,
                          "flat": CONFIG.price.flat_price, "valley": CONFIG.price.valley_price}
        price_custom = {"peak": p["price_peak"], "high": p["price_high"],
                        "flat": p["price_flat"], "valley": p["price_valley"]}
        if any(abs(price_custom[k] - price_defaults[k]) > 1e-6 for k in price_defaults):
            _c_price = replace(
                CONFIG.price,
                spike_price=price_custom["peak"], peak_price=price_custom["high"],
                flat_price=price_custom["flat"], valley_price=price_custom["valley"],
            )
            pe_df = df.copy()
            from src.data.upload_adapter import vectorized_default_prices
            pe_df["price_yuan_per_kwh"] = vectorized_default_prices(pe_df["timestamp"], price_cfg=_c_price)
        with use_config(_pe_cfg):
            if p["orchestrator"] == "LangGraph":
                coord = LangGraphCoordinator(_pe_cfg)
                pe_report = coord.run_daily_scheduling(
                    date=date, historical_data=pe_df, dr_signals=dr_sigs,
                    use_ml_forecast=p["use_ml_forecast"], include_thermal=False,
                    include_degradation=False, enable_explanation=False)
            else:
                coord = CoordinatorAgent(config=_pe_cfg)
                pe_report = coord.run_daily_scheduling(
                    date=date, historical_data=pe_df, dr_signals=dr_sigs,
                    use_ml_forecast=p["use_ml_forecast"], include_thermal=False,
                    include_degradation=False)
        pe_viz = coord.get_visualization_data()
        with s.lock:
            if s.solve_epoch == epoch:
                s.pe_report = pe_report
                s.pe_viz = pe_viz
                s.pe_cache_key = ck
        try:
            cache_security.save_signed(s._SOLVE_DISK_DIR, ck + cache_security.CACHE_SUFFIX,
                                       {"v": 2, "pe_report": pe_report, "pe_viz": pe_viz})
        except Exception:
            log.warning("thermal pe 磁盘缓存写入失败", exc_info=True)

