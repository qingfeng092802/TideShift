"""
LangGraph 版本调度协调器

用 LangGraph 有向图编排调度流水线：
  init → load_forecast → storage_optimization → dr_handler ⇄ dr_handler → finalize → explanation → END
核心计算逻辑统一委托 src/agents/scheduling_pipeline.py，与 CoordinatorAgent 完全同源零分叉。
"""
import operator
from typing import Annotated, Callable, Dict, List, Optional, Tuple, TypedDict

import numpy as np
import pandas as pd
from langgraph.graph import END, StateGraph

from src.agents.demand_response_agent import DemandResponseAgent, DRResponse, DRSignal
from src.agents.load_forecast_agent import ForecastResult, LoadForecastAgent
from src.agents.scheduling_pipeline import (
    DailyReport,
    build_visualization_payload,
    finalize_schedule_and_report,
    prepare_day_inputs,
    process_single_dr_event,
    sort_dr_signals,
)
from src.agents.storage_optimization_agent import ScheduleResult, StorageOptimizationAgent
from src.utils import trace
from src.utils.config import active_config
from src.utils.logger import get_logger

log = get_logger(__name__)


class SchedulingState(TypedDict, total=False):
    """LangGraph 调度状态（节点只返回需要更新的字段）。"""
    date: str
    historical_data: pd.DataFrame
    dr_signals: List[DRSignal]
    use_ml_forecast: bool
    include_thermal: bool
    include_degradation: bool
    xgb_temp_corr: Optional[bool]
    xgb_floor: Optional[bool]
    xgb_recursive: Optional[bool]

    price_profile: np.ndarray
    ambient_temp_profile: np.ndarray
    load_profile: np.ndarray
    time_index: pd.DatetimeIndex

    forecast_result: ForecastResult
    feature_importance: Dict
    base_schedule: ScheduleResult
    dr_responses: Annotated[List[DRResponse], operator.add]
    final_power: np.ndarray
    final_schedule: ScheduleResult

    dr_index: int
    total_dr_subsidy: float
    dr_count: int

    current_soc: float
    current_battery_temp: float
    alerts: Annotated[List[str], operator.add]

    report: DailyReport
    digest: object
    explanation: str
    explanation_source: str
    baseline_result: object

    xgb_params: Optional[Dict]
    enable_explanation: bool
    llm_credentials: Optional[Tuple[str, str, str]]


def init_node(state: SchedulingState) -> Dict:
    """节点1：初始化状态，加载并校验当日电价/温度/时间数据。"""
    cfg = active_config()
    bat = cfg.battery
    date = state["date"]
    log.info("\n[LangGraph] ▶ init_node：加载当日数据")

    price, ambient, load_profile, time_index = prepare_day_inputs(state["historical_data"], date, cfg)
    sorted_drs = sort_dr_signals(state.get("dr_signals", []))
    init_soc = min(max(float(bat.soc_initial), bat.soc_min), bat.soc_max)
    if abs(init_soc - bat.soc_initial) > 1e-9:
        log.warning("soc_initial=%.2f 越界，已钳制到 [%.2f, %.2f] -> %.2f",
                    bat.soc_initial, bat.soc_min, bat.soc_max, init_soc)

    return {
        "dr_signals": sorted_drs,
        "price_profile": price,
        "ambient_temp_profile": ambient,
        "load_profile": load_profile,
        "time_index": time_index,
        "dr_index": 0,
        "total_dr_subsidy": 0.0,
        "dr_count": 0,
        "current_soc": init_soc,
        "current_battery_temp": float(ambient[0]),
    }


def load_forecast_node(state: SchedulingState) -> Dict:
    """节点2：负荷预测Agent（XGBoost + 物理修正）。"""
    log.info("\n[LangGraph] ▶ load_forecast_node：负荷预测Agent")
    use_temp_corr = bool(state.get("xgb_temp_corr", True))
    use_floor = bool(state.get("xgb_floor", True))
    use_recursive = bool(state.get("xgb_recursive", True))
    agent = LoadForecastAgent(
        active_config(),
        xgb_params=state.get("xgb_params"),
        apply_floor=use_floor,
        recursive=use_recursive,
    )
    date = state["date"]
    historical_data = state["historical_data"]
    use_ml = state.get("use_ml_forecast", True)

    try:
        with trace.span("forecast", ml=use_ml):
            forecast = (
                agent.predict(historical_data, date, apply_physical_correction=use_temp_corr)
                if use_ml
                else agent.predict_simple(historical_data, date, apply_physical_correction=use_temp_corr)
            )
        alerts: List[str] = []
        if forecast.mape > 15:
            alerts.append(f"负荷预测偏差过大（MAPE={forecast.mape}%），建议增加实时修正频率")
        if getattr(forecast, "fallback_reason", ""):
            alerts.append(f"负荷预测已降级：{forecast.fallback_reason}")
        return {
            "forecast_result": forecast,
            "load_profile": forecast.forecast_load_kw,
            "alerts": alerts,
            "feature_importance": agent.get_feature_importance(),
        }
    except Exception as e:
        log.warning(f"  [警告] 负荷预测失败({e})，使用历史均值替代")
        forecast = agent.predict_simple(historical_data, date)
        return {
            "forecast_result": forecast,
            "load_profile": forecast.forecast_load_kw,
            "feature_importance": {},
            "alerts": [f"负荷预测异常，已降级为历史均值预测（{type(e).__name__}）：{str(e)[:120]}"],
        }


def storage_optimization_node(state: SchedulingState) -> Dict:
    """节点3：储能优化调度Agent（direct HiGHS + 弦上热约束 + 精确积分衰减）。"""
    log.info("\n[LangGraph] ▶ storage_optimization_node：储能优化调度Agent")
    cfg = active_config()
    agent = StorageOptimizationAgent(cfg)
    with trace.span("milp_optimize"):
        schedule = agent.optimize(
            price_profile=state["price_profile"],
            ambient_temp_profile=state["ambient_temp_profile"],
            initial_soc=state.get("current_soc", cfg.battery.soc_initial),
            include_thermal_constraint=state.get("include_thermal", True),
            include_degradation_cost=state.get("include_degradation", True),
        )
    return {
        "base_schedule": schedule,
        "final_power": schedule.net_power_kw.copy(),
        "alerts": [],
    }


def dr_handler_node(state: SchedulingState) -> Dict:
    """节点4：需求响应Agent（循环处理单个 DR 事件，基于最新 final_power 实时重放状态）。"""
    dr_signals = state.get("dr_signals", [])
    dr_index = state.get("dr_index", 0)
    if dr_index >= len(dr_signals):
        return {}

    cfg = active_config()
    dr_signal = dr_signals[dr_index]
    log.info(f"\n[LangGraph] ▶ dr_handler_node：处理DR事件 {dr_index+1}/{len(dr_signals)}")

    load_for_dr = state.get("load_profile")
    if load_for_dr is None:
        load_for_dr = np.full(cfg.battery.num_steps, float(cfg.load.base_load_kw), dtype=float)

    dr_response = process_single_dr_event(
        dr_signal=dr_signal,
        final_power=state["final_power"],
        ambient_temp_profile=state["ambient_temp_profile"],
        load_profile=load_for_dr,
        time_index=state["time_index"],
        cfg=cfg,
        dr_agent=DemandResponseAgent(cfg),
        historical_data=state.get("historical_data"),
    )

    updates: Dict = {
        "dr_responses": [dr_response],
        "dr_index": dr_index + 1,
    }
    if dr_response.accepted:
        updates["final_power"] = dr_response.adjusted_power_kw
        updates["total_dr_subsidy"] = state.get("total_dr_subsidy", 0.0) + dr_response.subsidy_revenue_yuan
        updates["dr_count"] = state.get("dr_count", 0) + 1
        log.info(
            f"  ✓ 接受响应，补贴{dr_response.subsidy_revenue_yuan:.2f}元，"
            f"实际响应{dr_response.response_power_kw:.0f}kW"
        )
    else:
        log.warning(f"  ✗ 拒绝响应：{dr_response.reason}")
    return updates


def should_continue_dr(state: SchedulingState) -> str:
    dr_signals = state.get("dr_signals", [])
    dr_index = state.get("dr_index", 0)
    return "dr_handler" if dr_index < len(dr_signals) else "finalize"


def finalize_node(state: SchedulingState) -> Dict:
    """节点5：结果汇总（复用 scheduling_pipeline.finalize_schedule_and_report）。"""
    log.info("\n[LangGraph] ▶ finalize_node：汇总最终结果")
    cfg = active_config()
    forecast_result = state.get("forecast_result")
    final_schedule, report = finalize_schedule_and_report(
        date=state["date"],
        cfg=cfg,
        base_schedule=state["base_schedule"],
        final_power=state["final_power"],
        price_profile=state["price_profile"],
        ambient_temp_profile=state["ambient_temp_profile"],
        load_profile=state.get("load_profile"),
        time_index=state["time_index"],
        dr_signals=state.get("dr_signals", []),
        dr_responses=state.get("dr_responses", []),
        forecast_mape=forecast_result.mape if forecast_result else 0.0,
        alerts=state.get("alerts", []),
        solver_status_label="Final_LangGraph_DR_Adjusted",
    )
    return {
        "final_schedule": final_schedule,
        "report": report,
    }


def explanation_node(state: SchedulingState) -> Dict:
    """节点6：LLM 决策解释层（无 Key / 失败自动降级规则模板）。"""
    if state.get("enable_explanation", True) is False:
        return {"explanation": "", "explanation_source": "none"}

    try:
        from src.agents.llm_explainer import LLMExplainer, build_digest

        report = state["report"]
        schedule = state["final_schedule"]
        price = state["price_profile"]
        baseline = state.get("baseline_result")
        if baseline is None:
            try:
                baseline = StorageOptimizationAgent(active_config()).baseline_strategy(
                    price, state["ambient_temp_profile"]
                )
            except Exception:
                baseline = None

        digest = build_digest(
            report=report,
            schedule=schedule,
            price_profile=price,
            baseline=baseline,
            dr_responses=state.get("dr_responses", []),
            ambient_temp=state.get("ambient_temp_profile"),
        )
        creds = state.get("llm_credentials")
        if creds is not None:
            api_key, base_url, model = creds
            explainer = LLMExplainer(api_key=api_key, base_url=base_url, model=model)
        else:
            explainer = LLMExplainer()

        result = explainer.explain(digest)
        report.explanation = result.text
        report.explanation_source = result.source
        return {
            "digest": digest,
            "explanation": result.text,
            "explanation_source": result.source,
            "report": report,
        }
    except Exception as e:
        log.warning(f"  [警告] 解释层异常，已跳过：{type(e).__name__}: {str(e)[:120]}")
        return {"explanation": "", "explanation_source": "none"}


def build_scheduling_graph():
    """构建 LangGraph 调度图。"""
    workflow = StateGraph(SchedulingState)
    workflow.add_node("init", init_node)
    workflow.add_node("load_forecast", load_forecast_node)
    workflow.add_node("storage_optimization", storage_optimization_node)
    workflow.add_node("dr_handler", dr_handler_node)
    workflow.add_node("finalize", finalize_node)
    workflow.add_node("explanation", explanation_node)

    workflow.set_entry_point("init")
    workflow.add_edge("init", "load_forecast")
    workflow.add_edge("load_forecast", "storage_optimization")
    workflow.add_edge("storage_optimization", "dr_handler")
    workflow.add_conditional_edges(
        "dr_handler",
        should_continue_dr,
        {"dr_handler": "dr_handler", "finalize": "finalize"},
    )
    workflow.add_edge("finalize", "explanation")
    workflow.add_edge("explanation", END)
    return workflow.compile()


class LangGraphCoordinator:
    """LangGraph 版本调度协调器（与 CoordinatorAgent 接口及口径完全一致）。"""

    def __init__(self, config=None):
        self.cfg = config or active_config()
        self.graph = build_scheduling_graph()
        self._last_state = None

    def run_daily_scheduling(
        self,
        date: str,
        historical_data: pd.DataFrame,
        dr_signals: Optional[List[DRSignal]] = None,
        use_ml_forecast: bool = True,
        include_thermal: bool = True,
        include_degradation: bool = True,
        xgb_params: Optional[Dict] = None,
        xgb_temp_corr: bool = True,
        xgb_floor: bool = True,
        xgb_recursive: bool = True,
        baseline: Optional[object] = None,
        enable_explanation: bool = True,
        progress_cb: Optional[Callable[..., None]] = None,
        llm_credentials: Optional[Tuple[str, str, str]] = None,
    ) -> DailyReport:
        initial_state: SchedulingState = {
            "date": date,
            "historical_data": historical_data,
            "dr_signals": dr_signals or [],
            "use_ml_forecast": use_ml_forecast,
            "include_thermal": include_thermal,
            "include_degradation": include_degradation,
            "xgb_params": xgb_params,
            "xgb_temp_corr": bool(xgb_temp_corr),
            "xgb_floor": bool(xgb_floor),
            "xgb_recursive": bool(xgb_recursive),
            "baseline_result": baseline,
            "enable_explanation": enable_explanation,
            "llm_credentials": llm_credentials,
        }
        run_cfg = {"recursion_limit": 25}
        if progress_cb is None:
            final_state = self.graph.invoke(initial_state, config=run_cfg)
        else:
            final_state = None
            try:
                for mode, payload in self.graph.stream(
                    initial_state, config=run_cfg, stream_mode=["updates", "values"]
                ):
                    if mode == "updates":
                        for _node in (payload or {}):
                            if _node == "__end__":
                                continue
                            try:
                                progress_cb(_node)
                            except Exception as _cb_err:
                                log.debug("progress_cb 异常（已忽略）: %s", _cb_err)
                    else:
                        final_state = payload
            except (TypeError, NotImplementedError) as _stream_err:
                # 仅在图运行时不支持 stream 模式时回退 invoke，业务异常直接透传避免静默重跑
                log.debug("graph.stream 不支持，回退 invoke: %s", _stream_err)
                final_state = self.graph.invoke(initial_state, config=run_cfg)
            if final_state is None:
                final_state = self.graph.invoke(initial_state, config=run_cfg)
        self._last_state = final_state
        return final_state["report"]

    def get_visualization_data(self) -> Dict:
        if self._last_state is None or "final_schedule" not in self._last_state:
            return {}
        state = self._last_state
        return build_visualization_payload(
            time_index=state["time_index"],
            price_profile=state["price_profile"],
            load_profile=state["load_profile"],
            forecast_result=state.get("forecast_result"),
            base_schedule=state["base_schedule"],
            final_schedule=state["final_schedule"],
            ambient_temp_profile=state["ambient_temp_profile"],
            dr_responses=state.get("dr_responses", []),
            feature_importance=state.get("feature_importance", {}),
            explanation=state.get("explanation", ""),
            explanation_source=state.get("explanation_source", "none"),
        )

    def print_graph_structure(self):
        log.info("LangGraph 调度图结构：")
        log.info("  init → load_forecast → storage_optimization → dr_handler ⇄ finalize → explanation → END")
