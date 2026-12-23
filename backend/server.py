"""
FastAPI 后端 - 储能调度系统 Web 版
对外提供：
  6 页面数据 / MILP 求解（缓存+进度）/ 数据上传 / 供应商配置 / 对话 Agent / AI 解释层 / 导出
运行:
    python backend/server.py   # http://127.0.0.1:8800
"""
# sys.path 必须在 import src 之前配置。
# 原先这两行在第 23-24 行（import src 之后），导致文档与 start_web.bat 里的
# 启动命令 `python backend/server.py` 必然抛 ModuleNotFoundError: No module named 'src'
# —— Python 只把【脚本所在目录】(backend/) 加进 sys.path，不会加 CWD，
# 所以项目根下的 src 包不可见。此前没暴露，是因为开发时走 pytest（conftest 补了
# sys.path）或 IDE 运行配置；`start_web.bat` 这条"一键启动"路径从未被真正验证过。
import gc
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # 项目根
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))                  # backend/（供 import auth）

from src.utils.logger import get_logger

log = get_logger(__name__)
import asyncio
import contextvars
import copy
import hashlib
import io
import json
import math
import re
import threading
import time
import urllib.request as _ureq
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime
from typing import Literal, Optional

import auth as auth_mod  # JWT / Fernet / PBKDF2 见 backend/auth.py
import errors as errors_mod  # 统一脱敏异常见 backend/errors.py
import numpy as np
import pandas as pd
from fastapi import Depends, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator, model_validator

from src import __version__
from src.agents.chat_agent import AgentContext, SchedulingTools, create_agent
from src.agents.coordinator_agent import CoordinatorAgent
from src.agents.demand_response_agent import DRSignal
from src.agents.langgraph_coordinator import LangGraphCoordinator
from src.agents.storage_optimization_agent import StorageOptimizationAgent
from src.data import upload_adapter as _upload_adapter
from src.data.data_loader import load_load_data
from src.services import model_config_service
from src.utils import cache_security, trace
from src.utils.config import CONFIG, SystemConfig, active_config, use_config
from src.utils.logger import get_logger
from src.utils.url_guard import SSRFBlockedError, assert_safe_llm_url, normalize_llm_base_url, safe_urlopen

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_log = get_logger("server")

# 物理核有界求解池（highspy 释放 GIL 且单实例 threads=1；8C/16T 实测 8 线程达 29.3 solves/s 饱和点）
_SOLVE_WORKERS = max(1, (os.cpu_count() or 2) // 2)
_SOLVE_POOL = ThreadPoolExecutor(max_workers=_SOLVE_WORKERS, thread_name_prefix="milp-solver")
# 登录 PBKDF2 并发信号量（防未认证并发登录打满 CPU）
_AUTH_SEM = threading.BoundedSemaphore(value=min(4, _SOLVE_WORKERS))
_SHARED_BASE_DF: Optional[pd.DataFrame] = None
_SHARED_BASE_FP: str = ""
_LRU_WRITE_COUNTER = 0
_LRU_COUNTER_LOCK = threading.Lock()


def _default_params() -> dict:
    """求解参数默认值的唯一事实来源（AppState 初始化与 settings_reset 共用）。"""
    return {
        "soc_min": 20, "soc_max": 90, "rated_power": 1000,
        "include_thermal": True, "include_degradation": True,
        "use_ml_forecast": True, "enable_dr": True, "orchestrator": "LangGraph",
        "price_peak": CONFIG.price.spike_price, "price_high": CONFIG.price.peak_price,
        "price_flat": CONFIG.price.flat_price, "price_valley": CONFIG.price.valley_price,
        "xgb_max_depth": 6, "xgb_lr": 0.1, "xgb_n_est": 200,
        "xgb_temp_corr": True, "xgb_floor": True, "xgb_recursive": True,
        "optimize_demand_charge": False, "month_to_date_peak_kw": 0.0,
        "dr_settlement_mode": "delta_power",
    }


def _data_fingerprint(_df: pd.DataFrame) -> str:
    """对整表行数、列名与逐行有序哈希字节流做 SHA-256（避免 .sum() 交换/溢出碰撞）。"""
    h = hashlib.sha256()
    h.update(f"{len(_df)}|{','.join(map(str, _df.columns))}|".encode("utf-8"))
    h.update(pd.util.hash_pandas_object(_df, index=False).to_numpy(dtype=np.uint64).tobytes())
    return h.hexdigest()[:32]


def _shared_base_data() -> tuple[pd.DataFrame, str]:
    """进程级只读内置数据集与预计算指纹（避免每登录一个用户重读一遍 CSV）。"""
    global _SHARED_BASE_DF, _SHARED_BASE_FP
    if _SHARED_BASE_DF is None:
        _SHARED_BASE_DF = load_load_data()
        _SHARED_BASE_FP = _data_fingerprint(_SHARED_BASE_DF)
    return _SHARED_BASE_DF, _SHARED_BASE_FP


def _provider_config_path_for(sub: str = "") -> str:
    """管理员沿用 config/model_providers.json；其余用户按 sub 哈希分文件隔离。"""
    if not sub or sub == "admin":
        return os.path.join(ROOT, "config", "model_providers.json")
    h = hashlib.sha256(sub.encode("utf-8")).hexdigest()[:12]
    return os.path.join(ROOT, "config", f"model_providers_{h}.json")


_USER_CONFIG_KEYS = [
    "soc_min", "soc_max", "rated_power", "include_thermal", "include_degradation",
    "use_ml_forecast", "enable_dr", "orchestrator", "price_peak", "price_high",
    "price_flat", "price_valley", "xgb_max_depth", "xgb_lr", "xgb_n_est",
    "xgb_temp_corr", "xgb_floor", "xgb_recursive",
]


def _user_config_path() -> str:
    return os.path.join(ROOT, "config", "user_config.json")


def _load_persisted_user_config() -> dict:
    """加载并校验 config/user_config.json（若存在），使重启恢复名副其实。"""
    path = _user_config_path()
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            return {}
        filtered = {k: v for k, v in raw.items() if k in _USER_CONFIG_KEYS}
        validated = ParamsReq.model_validate(filtered).model_dump(exclude_none=True)
        validated.pop("clear_cache", None)
        if "soc_min" in validated and "soc_max" in validated and validated["soc_min"] >= validated["soc_max"]:
            _log.warning("user_config.json SOC 窗口非法，已忽略")
            validated.pop("soc_min", None)
            validated.pop("soc_max", None)
        return validated
    except Exception:
        _log.warning("user_config.json 读取或校验失败，使用默认参数", exc_info=True)
        return {}


# ================= 全局应用状态（按会话隔离） =================
class AppState:
    def __init__(self, user_sub: str = ""):
        self.lock = threading.RLock()
        self.pe_lock = threading.Lock()
        self.user_sub = user_sub
        self.params = _default_params()
        # 延后加载 user_config.json 到模块完成 ParamsReq 定义后，或按需调用
        self.custom_data: Optional[pd.DataFrame] = None
        self._custom_fp: Optional[str] = None
        self._weekday_profile_cache: Optional[tuple[str, dict]] = None
        self.selected_date = ""
        self.manual_dr_signals: list = []
        # --- 求解结果与竞态世代号 ---
        self.solve_epoch: int = 0
        self.solve_cfg: Optional[SystemConfig] = None
        self.coordinator = None
        self.report = None
        self.baseline = None
        self.dr_signals: list = []
        self.viz: Optional[dict] = None
        self.engine = "LangGraph"
        self.dr_overlap_warning = ""
        # --- 纯经济策略（电池页对比） ---
        self.pe_cache_key = None
        self.pe_report = None
        self.pe_viz = None
        # --- 求解缓存 ---
        self._SOLVED_KEYS: set = set()
        self._SOLVE_DISK_DIR = os.path.join(ROOT, ".solve_cache")
        self.solve_thread: Optional[threading.Thread] = None
        self.solve_future: Optional[Future] = None
        self.progress = {"running": False, "percent": 0, "label": "", "cache_hit": False,
                         "done": False, "error": "", "warning": ""}
        # --- 模型供应商配置（按会话隔离，不污染全局默认凭据） ---
        self.mp_state = self._load_model_config()
        self.mp_edit_id = self.mp_state.get("active_id")
        # --- 对话 ---
        self.chat_history = [{
            "role": "assistant",
            "content": "你好！我是储能调度助手。可以问我收益、温度、调度原因，"
                       "或让我调参重跑。输入「帮助」查看全部功能。",
        }]

    # ---------- 数据 ----------
    @property
    def df(self) -> pd.DataFrame:
        return self.custom_data if self.custom_data is not None else self._base_df

    def data_fingerprint(self) -> str:
        """O(1) 返回当前生效数据的指纹（上传时计算一次，内置数据启动计算一次）。"""
        if self.custom_data is not None:
            if self._custom_fp is None:
                self._custom_fp = _data_fingerprint(self.custom_data)
            return self._custom_fp
        return _SHARED_BASE_FP or _data_fingerprint(self._base_df)

    def available_dates(self):
        counts = self.df["timestamp"].dt.date.value_counts()
        expected = CONFIG.battery.num_steps
        full = [str(d) for d, c in counts.items() if int(c) == expected]
        return sorted(full) if full else sorted(str(d) for d in counts.index)

    def incomplete_dates(self):
        counts = self.df["timestamp"].dt.date.value_counts()
        expected = CONFIG.battery.num_steps
        return sorted(f"{d}({int(c)}点)" for d, c in counts.items() if int(c) != expected)

    def default_date(self) -> str:
        dates = self.available_dates()
        if not dates:
            return ""
        mid = len(dates) - 1 if len(dates) <= 7 else (len(dates) - 1) // 2
        if pd.to_datetime(dates[mid]).weekday() < 5:
            return dates[mid]
        # 优先取距中点最近的工作日，避免工商业办公楼默认落在周日
        wd_idx = [i for i, dt in enumerate(dates) if pd.to_datetime(dt).weekday() < 5]
        return dates[min(wd_idx, key=lambda i: abs(i - mid))] if wd_idx else dates[mid]

    # ---------- 供应商配置（按会话路径隔离） ----------
    def _model_config_path(self):
        return _provider_config_path_for(self.user_sub)

    def _load_model_config(self):
        return model_config_service.load_model_config(self._model_config_path())

    def save_model_config(self):
        model_config_service.save_model_config(self._model_config_path(), self.mp_state)

    def active_provider(self):
        act = self.mp_state.get("active_id")
        for p in self.mp_state.get("providers", []):
            if p["id"] == act:
                return p
        _fallback = [{"name": "未配置", "base_url": "", "api_key": "",
                      "models": ["deepseek-chat"]}]
        return (self.mp_state.get("providers") or _fallback)[0]

    def active_llm(self):
        p = self.active_provider()
        _default_params_llm = {"temperature": 0.3, "max_tokens": 2048, "timeout": 60, "stream": False}
        params = self.mp_state.get("llm_params", _default_params_llm)
        key = p.get("api_key") or os.getenv("DEEPSEEK_API_KEY", "") or os.getenv("OPENAI_API_KEY", "")
        model = p["models"][0] if p.get("models") else "deepseek-chat"
        return key, p.get("base_url", ""), model, params

    def clear_solve_state(self):
        # 递增世代号：让任何仍在运行的旧求解/对话线程回写时自动作废，杜绝竞态覆盖
        self.solve_epoch += 1
        self.solve_cfg = None
        self.coordinator = self.report = self.baseline = None
        self.dr_signals = []
        self.viz = None
        self.pe_cache_key = None
        self.pe_report = self.pe_viz = None


# ================= 会话隔离 =================
# 此前进程级全局单例承载全部会话状态：A 用户上传数据会改掉所有人视图、
# B 能看到 A 的聊天记录、且无法多 worker 部署。
# 现在：按 JWT sub 拆分 AppState，TTL 淘汰 + 数量上限，未认证上下文回退默认会话。
_SESSION_TTL_S = 12 * 3600       # 与 JWT 生命周期一致
_SESSION_MAX = 100               # 会话数量上限（LRU 淘汰最久未用的）

_SESSIONS: dict = {}             # sub -> AppState
_SESSION_STAMPS: dict = {}       # sub -> last_seen timestamp
_SESSIONS_LOCK = threading.Lock()
_CURRENT_SESSION: contextvars.ContextVar = contextvars.ContextVar("current_session", default=None)

# 兼容保留：未登录上下文（exempt 端点/测试直连）使用默认会话
_DEFAULT_SESSION: "AppState" = AppState()
_DEFAULT_SESSION._base_df, _ = _shared_base_data()
_DEFAULT_SESSION.selected_date = _DEFAULT_SESSION.default_date()


def _sess() -> "AppState":
    """当前请求的会话状态：中间件按 JWT sub 注入；无会话上下文回退默认实例。"""
    s = _CURRENT_SESSION.get()
    return s if s is not None else _DEFAULT_SESSION


def _get_or_create_session(sub: str) -> "AppState":
    now = time.time()
    with _SESSIONS_LOCK:
        for k in [k for k, ts in _SESSION_STAMPS.items() if now - ts > _SESSION_TTL_S]:
            _SESSIONS.pop(k, None)
            _SESSION_STAMPS.pop(k, None)
        if sub not in _SESSIONS:
            # 仅在新建会话时淘汰最久未用，防止误踢表满时的活跃用户
            if len(_SESSIONS) >= _SESSION_MAX:
                oldest = min(_SESSION_STAMPS, key=_SESSION_STAMPS.get)
                _SESSIONS.pop(oldest, None)
                _SESSION_STAMPS.pop(oldest, None)
            s = AppState(user_sub=sub)
            _apply_persisted_user_config(s)
            s._base_df, _ = _shared_base_data()
            s.selected_date = s.default_date()
            _SESSIONS[sub] = s
        _SESSION_STAMPS[sub] = now
        return _SESSIONS[sub]


def _all_sessions():
    with _SESSIONS_LOCK:
        return list(_SESSIONS.values()) + [_DEFAULT_SESSION]

# 求解阶段时间线——**唯一事实来源**。
# 前端进度浮层此前自己内联了一份 7 组（百分比 + 文案 + 说明），与这里的
# STAGE_MAP 手工对表，两边已经漂了一处：前端把"准备调度引擎"标在 3%
# （一开跑就算完成），而后端 3% 只是刚启动、25% 才是该阶段真正结束。
# 现在改成一张表：node 完成时的百分比即该阶段里程碑，前端从 /api/bootstrap
# 的 solve_stages 读取，不再有第二份。
_SOLVE_STAGE_TABLE = [
    # (协调器节点, 该阶段结束时的百分比, 时间线文案, 浮层说明)
    ("init", 25, "准备调度引擎", "加载数据与电池参数，构建优化上下文"),
    ("load_forecast", 40, "负荷预测（XGBoost）", "XGBoost 时序预测 · 96 点 15 分钟粒度"),
    ("storage_optimization", 75, "MILP 优化求解（HiGHS）", "HiGHS 求解器 · 热安全 + 寿命约束联合优化"),
    ("dr_handler", 85, "需求响应叠加", "DR 事件评估与三重校验"),
    ("finalize", 92, "日报表汇总", "收益构成与 SOC 轨迹汇总"),
    ("explanation", 99, "AI 决策解释", "规则模板 / LLM 生成决策解释"),
]

# 节点完成时的过渡文案（显示在浮层主标签上）
_STAGE_TRANSITIONS = {
    "init": "✓ 初始化完成 · 正在负荷预测（XGBoost）",
    "load_forecast": "✓ 负荷预测完成 · 正在 MILP 优化求解（最耗时，约 1 分钟）",
    "storage_optimization": "✓ MILP 求解完成 · 正在叠加需求响应",
    "dr_handler": "✓ 需求响应处理完成 · 正在汇总日报表",
    "finalize": "✓ 日报表生成完成 · 正在生成决策解释",
    "explanation": "✓ 决策解释完成",
}
STAGE_MAP = {node: (_STAGE_TRANSITIONS[node], pct)
             for node, pct, _label, _desc in _SOLVE_STAGE_TABLE}

# 下发给前端的时间线（末项是"全部完成"，不对应任何节点）
SOLVE_STAGES = ([{"percent": pct, "label": label, "desc": desc}
                 for _node, pct, label, desc in _SOLVE_STAGE_TABLE]
                + [{"percent": 100, "label": "全部完成",
                    "desc": "调度结果已生成，可查看各页看板"}])

# ================= 数据上传适配（= 原 adapt_uploaded_data） =================
# 默认分时电价曾在这里又实现一遍，与 PRICE_PERIODS 分叉：24 小时中 11 小时档位不同、
# 日均价差 23%，且该曲线含 6 小时连续同价区间使 MILP 最优解大量退化
# （实测 7.2s → 120s 撞满时限）。重复实现已删除，唯一入口是
# `src/data/upload_adapter.py::default_price_by_hour`。
def adapt_uploaded_data(raw_df: pd.DataFrame) -> pd.DataFrame:
    """把上传文件适配为内部标准格式（实现见 src/data/upload_adapter.py，双前端共用）。

    此前此处直接 `return raw_df` 原样透传，而下游校验要求内部字段名
    price_yuan_per_kwh / ambient_temp_c，文档与前端却告诉用户用 price / temp，
    按文档上传必然报「缺少必要列」。现统一做列名归一化并按需补全。
    """
    return _upload_adapter.adapt_uploaded_data(raw_df)


# ================= 缓存键与求解（= 原 _current_cache_key/_cached_solve） =================
PRICE_RULE_VERSION = 3
# v2：切换精确分段积分衰减口径 + 弦上 epigraph 热约束 + DR 按需互斥，强制旧缓存失效
MODEL_CALIBER_VERSION = 2


def _active_manual_dr_for_date(s: "AppState", date: str) -> list:
    """仅返回匹配指定调度日的手动 DR 信号，防止切换日期后旧信号残留。"""
    prefix = f"{date} "
    return [sig for sig in s.manual_dr_signals if str(sig.start_time).startswith(prefix)]


def _cache_key_payload(s: "AppState", *, include_degradation: Optional[bool] = None,
                       include_thermal: Optional[bool] = None) -> str:
    p = s.params
    inc_deg = p["include_degradation"] if include_degradation is None else include_degradation
    inc_th = p["include_thermal"] if include_thermal is None else include_thermal
    dr = []
    if p["enable_dr"]:
        dr.append(("default",))
    for sig in _active_manual_dr_for_date(s, s.selected_date):
        dr.append((str(sig.start_time), str(sig.end_time), getattr(sig, "target_reduction_kw", 0),
                   getattr(sig, "subsidy_per_kwh", 0), getattr(sig, "dr_type", "")))
    bat = CONFIG.battery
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
    p = dict(_sess().params)
    _df = _sess().df.copy()
    _date = _sess().selected_date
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

    dr_list = []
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
        if p["orchestrator"] == "LangGraph":
            coordinator = LangGraphCoordinator(_solve_cfg)
            report = coordinator.run_daily_scheduling(
                date=_date, historical_data=_df, dr_signals=dr_signals,
                use_ml_forecast=p["use_ml_forecast"], include_thermal=p["include_thermal"],
                include_degradation=p["include_degradation"], xgb_params=xgb_params,
                baseline=baseline, progress_cb=lambda node: _on_stage(node),
                llm_credentials=llm_creds)
        else:
            coordinator = CoordinatorAgent(config=_solve_cfg, xgb_params=xgb_params)
            report = coordinator.run_daily_scheduling(
                date=_date, historical_data=_df, dr_signals=dr_signals,
                use_ml_forecast=p["use_ml_forecast"], include_thermal=p["include_thermal"],
                include_degradation=p["include_degradation"])
    viz = coordinator.get_visualization_data()
    _save_disk(cache_key, (report, baseline, dr_signals, viz))
    return coordinator, report, baseline, dr_signals, viz, overlap_warning, _solve_cfg


def _on_stage(node):
    label, frac = STAGE_MAP.get(node, (node, None))
    if label and frac:
        with _sess().lock:
            _sess().progress["percent"] = frac
            _sess().progress["label"] = label


def start_solve(force_recompute: bool = False):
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
            return {"action": "cache_hit"}
        if force_recompute:
            s._SOLVED_KEYS.discard(ck)
        epoch = s.solve_epoch
        s.progress.update({"running": True, "percent": 3, "label": "准备调度引擎…",
                           "cache_hit": False, "done": False, "error": "", "warning": ""})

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
                        s.progress.update({"running": False, "done": True})
                    return
                s.solve_cfg = solve_cfg
                s.coordinator, s.report, s.baseline = coordinator, report, baseline
                s.dr_signals, s.viz = dr, viz
                s.engine = s.params["orchestrator"]
                s.dr_overlap_warning = warn
                s._SOLVED_KEYS.add(ck)
                _cap_solved_keys(s)
                s.progress.update({"running": False, "percent": 100,
                                   "label": "✅ 全部智能体执行完毕", "done": True, "warning": warn})
            _log.info("求解完成 key=%s 用时=%.2fs", ck[:8], time.time() - t0)
        except Exception as e:
            _log.error("求解失败 key=%s: %s", ck[:8], e, exc_info=True)
            with s.lock:
                if s.solve_epoch == epoch:
                    s.progress.update(errors_mod.solve_error_payload(e))
                elif s.progress.get("running"):
                    s.progress.update({"running": False, "done": True})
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
    bills = {m: round(basic_charge(month_load_peak, cfg=with_mode(cfg, m)).charge_yuan, 2)
             for m in ("capacity", "contract", "actual")}
    r_c = basic_charge(month_load_peak, cfg=with_mode(cfg, "contract"))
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


# ================= FastAPI 应用 =================
@asynccontextmanager
async def lifespan(app: FastAPI):
    # 启动登录限流记录清理线程（daemon，随进程退出）
    threading.Thread(target=_login_sweeper_loop, daemon=True, name="login-sweeper").start()
    # 启动时扫描 web 静态目录——若混入敏感文件（.json/.pkl/.py/.env 等）给出显式告警
    try:
        _web_dir = os.path.join(ROOT, "web")
        _sensitive = []
        for _root, _dirs, _files in os.walk(_web_dir):
            for _f in _files:
                if os.path.splitext(_f)[1].lower() in (".json", ".pkl", ".py", ".env", ".db", ".sqlite"):
                    _sensitive.append(os.path.relpath(os.path.join(_root, _f), ROOT))
        if _sensitive:
            _log.warning("web/ 静态目录内发现敏感类型文件（可能被静态挂载暴露）：%s", ", ".join(_sensitive))
    except Exception:
        _log.warning("web 目录安全扫描失败", exc_info=True)
    # 优雅关闭——等待进行中的求解任务收尾并释放求解池
    yield
    for s in _all_sessions():
        fut = s.solve_future
        if fut is not None and not fut.done():
            _log.info("优雅关闭：等待进行中的求解任务（最长 15s）…")
            try:
                fut.result(timeout=15)
            except Exception:
                pass
    _SOLVE_POOL.shutdown(wait=False, cancel_futures=True)


# ---------------------------------------------------------------------------
# 自动文档开关（ENERGY_ENABLE_DOCS，默认关闭）
# ---------------------------------------------------------------------------
# /docs、/redoc、/openapi.json 不在 /api/* 前缀下，此前既不经过 JWT 中间件，
# 也不在静态文件白名单里——未认证即可拿到全部 28 个端点的签名、参数与响应模型
# （内网部署时是实打实的信息泄露面）。
#
# 而且那两张页面本来就打不开：Swagger UI / ReDoc 的脚本与样式从 jsdelivr CDN 取，
# 而本项目 CSP 是 script-src 'self'，浏览器会直接拦掉 → 白屏。这同时违背了项目
# 既有的"零外部 CDN"属性（前端 ECharts 是本地 vendored + SRI）。
# 所以 README 里"服务启动后可访问 /docs 查看交互式文档"这句，在默认配置下
# 从来就不成立。
#
# 现在：默认不挂载（访问 /docs 落到静态挂载 → 404）；显式 ENERGY_ENABLE_DOCS=1
# 才挂载，且挂载后仍走 JWT 鉴权（见 _jwt_auth_middleware 的 _DOCS_PATHS 分支），
# 并只对这几个路径放宽 CSP 以允许 CDN 资源。
_ENABLE_DOCS = (os.getenv("ENERGY_ENABLE_DOCS") or "").strip().lower() in ("1", "true", "yes", "on")

app = FastAPI(
    title="储能调度系统 API",
    lifespan=lifespan,
    docs_url="/docs" if _ENABLE_DOCS else None,
    redoc_url="/redoc" if _ENABLE_DOCS else None,
    openapi_url="/openapi.json" if _ENABLE_DOCS else None,
)
try:
    AUTH = auth_mod.AuthStore()
except auth_mod.AuthConfigError as _auth_cfg_err:
    # 认证配置错误在**启动时**暴露，而不是等到用户打开登录页才发现。
    # 这里不抛堆栈：给一条可执行的提示 + 明确的退出码（2 = 配置错误）。
    print("=" * 62, file=sys.stderr)
    print("[启动失败] 认证配置不完整", file=sys.stderr)
    print("=" * 62, file=sys.stderr)
    print(str(_auth_cfg_err), file=sys.stderr)
    print("=" * 62, file=sys.stderr)
    # from None：这段提示是刻意写给用户看的，不想要 SystemExit 后面再挂一串
    # 只有开发者才读得懂的调用栈（原因本身已经逐行打印在上面了）。
    raise SystemExit(2) from None

# /api/* 统一 JWT 认证（静态资源与登录、系统信息、存活/就绪探针豁免）
_AUTH_EXEMPT = {"/api/auth/login", "/api/system-info", "/api/healthz", "/api/readyz"}
# must_change=true 期间仅放行改密接口（此前只回传标志不做拦截，默认口令可直调全部 /api/*）
_MUST_CHANGE_ALLOW = {"/api/auth/change-password", "/api/auth/logout"}
# 自动文档路径——它们不在 /api/* 前缀下，必须显式纳入鉴权判定，否则未认证
# 就能拿到全部端点签名（ENERGY_ENABLE_DOCS=1 时才真正挂载，见上面的开关）。
_DOCS_PATHS = {"/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"}

# 安全响应头（CSP/XFO/nosniff/Referrer-Policy；HTTPS/HSTS 需反代层配置）
# 补 HSTS——HTTPS 部署时强制浏览器后续走 TLS，防 SSL 降级中间人
# （纯 HTTP 本地部署时浏览器自动忽略该头，无副作用）。
_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
    # 前端只加载本站资源；内联样式/脚本为现状所需
    "Content-Security-Policy": ("default-src 'self'; img-src 'self' data:; "
                                "style-src 'self' 'unsafe-inline'; "
                                "script-src 'self' 'unsafe-inline'; "
                                "connect-src 'self'; "
                                "object-src 'none'; base-uri 'self'"),
}
# 文档页专用 CSP：Swagger UI / ReDoc 的脚本、样式与字体都在 jsdelivr 上，
# 用上面的全局策略会直接白屏（这正是 README 里 /docs 一直打不开的原因）。
# 只在 ENERGY_ENABLE_DOCS=1 且路径属于 _DOCS_PATHS 时替换，其余请求不受影响。
_DOCS_CSP = ("default-src 'self'; img-src 'self' data: https://fastapi.tiangolo.com; "
             "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com; "
             "font-src 'self' data: https://fonts.gstatic.com; "
             "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
             "connect-src 'self'; "
             "object-src 'none'; base-uri 'self'")

# 登录限流（IP+账号维度，指数退避锁定）——PBKDF2 20万迭代单次约百毫秒 CPU，
# 不限流则既可爆破又构成未认证 CPU 放大 DoS
# 两个字典此前无清理机制——攻击者用 1 个 IP + 海量不同 username 打
# /api/auth/login 可把内存灌到 GB 级（OOM DoS）。现在：
#   1) 条目数上限 _LOGIN_MAX_ENTRIES，超出**只淘汰已过期条目**；
#   2) 后台 sweeper 线程每 5 分钟清理已过期（locked_until < now）的锁定记录。
_LOGIN_FAILS: dict = {}          # key -> fail_count
_LOGIN_FAIL_STAMPS: dict = {}     # key -> last_fail timestamp（清理未满 5 次孤立失败记录）
_LOGIN_LOCKED_UNTIL: dict = {}   # key -> lock_until timestamp
_LOGIN_LOCK = threading.Lock()
_LOGIN_MAX_FAILS = 5
_LOGIN_BASE_LOCK_S = 30
_LOGIN_MAX_LOCK_S = 900
_LOGIN_MAX_ENTRIES = 10000       # 常规上限：超出时淘汰已过期条目
_LOGIN_HARD_MAX_ENTRIES = 20000  # 硬上限：全是未过期锁定时拒绝新 key，绝不淘汰锁定


def _login_gate_key(ip: str, username: str) -> str:
    return f"{ip}|{username}"


def _login_rate_limited(key: str) -> Optional[int]:
    """返回剩余锁定秒数；未锁定返回 None。"""
    with _LOGIN_LOCK:
        until = _LOGIN_LOCKED_UNTIL.get(key)
        if until and time.time() < until:
            return int(until - time.time()) + 1
        return None


def _login_entry_evictable(key: str, now: float) -> bool:
    """该 key 的锁定窗口是否已结束（=可以淘汰）。"""
    until = _LOGIN_LOCKED_UNTIL.get(key)
    return not until or until < now


def _login_prune_over_cap(now: float) -> None:
    """把两个字典压回常规上限内——**只淘汰已过期的条目，绝不淘汰生效中的锁定**。

    此前的淘汰是纯插入序 FIFO（`pop(next(iter(d)))`），存在一条真实的锁定绕过链：
    攻击者用 1 个 IP 轮换海量不同 username 打 /api/auth/login，每个 key 失败 5 次
    即写入锁定记录；灌满 10000 条后 FIFO 会把**最旧的**条目挤出去——而 admin 的
    锁定记录恰好最旧，于是"已锁定"被洗成"未锁定"，限流形同虚设（配合 PBKDF2
    的百毫秒级成本，等于把爆破重新打开）。

    锁定是安全状态，不能因为表满而被丢弃。规则改为：
      1) 先淘汰锁定窗口已结束的条目（它们本来就会被 sweeper 清掉）；
      2) 仍超限则不淘汰，由 `_login_record_fail` 拒绝为新 key 记账；
      3) `_LOGIN_HARD_MAX_ENTRIES` 是内存硬兜底，同样表现为"拒新 key"而非"丢锁定"。
    """
    for d in (_LOGIN_FAILS, _LOGIN_LOCKED_UNTIL):
        while len(d) > _LOGIN_MAX_ENTRIES:
            victim = next((k for k in d if _login_entry_evictable(k, now)), None)
            if victim is None:
                break  # 全是生效中的锁定：不淘汰（内存由硬上限 + 拒新 key 兜底）
            d.pop(victim, None)


def _login_record_fail(key: str):
    with _LOGIN_LOCK:
        now = time.time()
        _login_prune_over_cap(now)  # 先腾出已过期的位置
        if key not in _LOGIN_FAILS and len(_LOGIN_FAILS) >= _LOGIN_HARD_MAX_ENTRIES:
            # 表里全是生效中的锁定且已达硬上限：宁可不为新 key 记账，也不淘汰锁定。
            # 达到这个状态需要攻击者先制造 2 万条真实锁定（≈10 万次 PBKDF2 校验）。
            _log.warning("登录失败表已达硬上限 %d 且无可淘汰的过期条目，"
                         "本轮不为新 key 记账（锁定记录优先保留）：%s",
                         _LOGIN_HARD_MAX_ENTRIES, key)
            return
        fails = _LOGIN_FAILS.get(key, 0) + 1
        _LOGIN_FAILS[key] = fails
        _LOGIN_FAIL_STAMPS[key] = now
        if fails >= _LOGIN_MAX_FAILS:
            lock_s = min(_LOGIN_BASE_LOCK_S * (2 ** (fails - _LOGIN_MAX_FAILS)), _LOGIN_MAX_LOCK_S)
            _LOGIN_LOCKED_UNTIL[key] = now + lock_s
            _log.warning("登录失败过多，已锁定 %ss：ip/账号=%s（第 %d 次失败）", lock_s, key, fails)
        _login_prune_over_cap(now)


def _login_sweeper_loop():
    """后台线程每 5 分钟清理已过期的锁定与孤立失败计数记录。"""
    while True:
        time.sleep(300)
        now = time.time()
        with _LOGIN_LOCK:
            expired = [k for k, u in _LOGIN_LOCKED_UNTIL.items() if u < now]
            for k in expired:
                _LOGIN_LOCKED_UNTIL.pop(k, None)
                _LOGIN_FAILS.pop(k, None)
                _LOGIN_FAIL_STAMPS.pop(k, None)
            stale_fails = [
                k for k, ts in _LOGIN_FAIL_STAMPS.items()
                if k not in _LOGIN_LOCKED_UNTIL and now - ts > _LOGIN_MAX_LOCK_S
            ]
            for k in stale_fails:
                _LOGIN_FAILS.pop(k, None)
                _LOGIN_FAIL_STAMPS.pop(k, None)


def _login_record_success(key: str):
    with _LOGIN_LOCK:
        _LOGIN_FAILS.pop(key, None)
        _LOGIN_FAIL_STAMPS.pop(key, None)
        _LOGIN_LOCKED_UNTIL.pop(key, None)


def _user_must_change(username: str) -> bool:
    """兼容单测把 AUTH.must_change monkeypatch 为无参 lambda 的写法。"""
    try:
        return bool(AUTH.must_change(username))
    except TypeError:
        return bool(AUTH.must_change())


@app.middleware("http")
async def _jwt_auth_middleware(request: Request, call_next):
    path = request.url.path
    # 自动文档同样要鉴权：/docs、/redoc、/openapi.json 不在 /api/ 前缀下，
    # 只认前缀的话它们会绕过整个认证（未认证即可读到全部端点签名与模型）。
    # 注意只在 _ENABLE_DOCS 为真时才算——关闭时这些路由根本没挂载，硬套鉴权会让
    # 一个不存在的路径返回 401（等于告诉未认证访客"这里有东西"），语义不对。
    _needs_auth = ((path.startswith("/api/") and path not in _AUTH_EXEMPT)
                   or (_ENABLE_DOCS and path in _DOCS_PATHS))
    if _needs_auth:
        raw = request.headers.get("Authorization") or ""
        token = raw[7:].strip() if raw.startswith("Bearer ") else ""
        payload = auth_mod.jwt_verify(token)
        if payload is None:
            return JSONResponse({"detail": "未登录或会话已过期，请重新登录"}, status_code=401)
        # token 指纹校验——签发时绑定了 UA 指纹的 token，换浏览器环境后失效
        # （旧版无 ua_fp 字段的 token 兼容放行，自然过期淘汰）
        fp = payload.get("ua_fp")
        if fp and fp != auth_mod.ua_fingerprint(request.headers.get("user-agent", "")):
            return JSONResponse({"detail": "登录环境已变化，请重新登录"}, status_code=401)
        sub = payload.get("sub", "")
        # token_version 主动吊销校验：改密 / 登出 / 删改账户后旧 token 立即 401
        if "tv" in payload:
            cur_tv = AUTH.token_version_of(sub)
            try:
                tok_tv = int(payload["tv"])
            except (TypeError, ValueError):
                tok_tv = -1
            if cur_tv is None or tok_tv != cur_tv:
                return JSONResponse({"detail": "会话已失效，请重新登录"}, status_code=401)
        raw_role = payload.get("role")
        if raw_role:
            role = str(raw_role).strip().lower()
        elif sub == AUTH.username:
            # 兼容老版本无 role 声明的主管理员 token
            role = "admin"
        else:
            role = AUTH.role_of(sub)
        request.state.user = sub
        request.state.role = role
        # 按用户注入会话上下文（端点内 _sess() 取到本用户独立状态）
        _CURRENT_SESSION.set(_get_or_create_session(sub))
        # must_change 强制拦截——未改初始口令前只允许改密接口
        if _user_must_change(sub) and path not in _MUST_CHANGE_ALLOW:
            return JSONResponse({"detail": "首次登录请先修改初始口令", "must_change": True},
                                status_code=403)
    response = await call_next(request)
    for k, v in _SECURITY_HEADERS.items():
        response.headers.setdefault(k, v)
    # 文档页是唯一允许取 CDN 资源的例外：Swagger UI / ReDoc 的 js/css 都在 jsdelivr 上，
    # 用全局的 script-src 'self' 会让页面白屏。仅在这几个路径上放宽，其余保持默认。
    if _ENABLE_DOCS and path in _DOCS_PATHS:
        response.headers["Content-Security-Policy"] = _DOCS_CSP
    return response


# ---------------------------------------------------------------------------
# 请求体大小上限（防未认证/已认证的内存放大 DoS）
# ---------------------------------------------------------------------------
# 此前只有 /api/upload 自己判 50MB，其余 JSON 端点（/api/chat、/api/params、
# /api/providers/save、/api/auth/login…）**没有任何 body 上限**：Starlette 会把
# 整个请求体读进内存交给 pydantic 解析，一个未认证请求发 1GB JSON 就能把进程
# 打到 OOM。这里在中间件层兜住：
#   1) 有 Content-Length 时先判长度，超限直接 413，连 body 都不读；
#   2) 无 Content-Length（chunked）时包一层 receive 计数器，累计超限即中断。
#
# ⚠️ 必须是**纯 ASGI 中间件**，不能写 `@app.middleware("http")`：
#    Starlette 的 BaseHTTPMiddleware 会在 __call__ 里把**原始的** receive 捕获进
#    `_CachedRequest`，`call_next` 用的是那个捕获值。所以在 dispatch 里替换
#    `request._receive` 对下游完全无效——只有直接包 ASGI 的 receive 才拦得住。
_BODY_LIMIT_DEFAULT = 1 * 1024 * 1024        # 1MB：JSON 端点（对话/参数/供应商配置）
_BODY_LIMIT_UNLIMITED = 0                    # 0 = 交给端点自己管（见下）
# /api/upload 已有自己的一套 50MB 限制（Content-Length 预判 + 分块流式累计），
# 响应体是 {"ok": false, "msg": "文件超过 50MB 上限"} 且被测试钉住。若这里再拦一道，
# 同一份上限会出现两个所有者、两种响应形状（413 {"detail"} vs 400 {"ok","msg"}），
# 前端 upload 分支读的是 msg —— 会退化成英文 statusText。故显式豁免，单一所有者。
_BODY_LIMIT_PATHS = {"/api/upload": _BODY_LIMIT_UNLIMITED}


class _BodyTooLargeError(Exception):
    """请求体超过该路径的上限——由中间件转成 413。"""


def _body_limit_for(path: str) -> Optional[int]:
    """返回该路径的 body 上限字节数；None = 本中间件不管（端点自管）。"""
    limit = _BODY_LIMIT_PATHS.get(path, _BODY_LIMIT_DEFAULT)
    return limit if limit > 0 else None


class BodySizeLimitMiddleware:
    """纯 ASGI 中间件：按路径限制请求体字节数，超限返回 413。

    注册在鉴权中间件**之后**（`add_middleware` 后注册者在外层），因此超限请求
    在 JWT 校验之前就被拒掉——未认证的大 body 打不到 PBKDF2/JWT 逻辑。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        limit = _body_limit_for(path)
        if limit is None:
            # 该路径的上限由端点自己负责（/api/upload 的 50MB 是它自己的契约，
            # 响应形状 {"ok": false, "msg": ...} 也被前端与测试依赖）。
            await self.app(scope, receive, send)
            return
        raw_headers = scope.get("headers") or []
        _cl = next((v for k, v in raw_headers if k == b"content-length"), None)
        if _cl is not None:
            try:
                _cl_int = int(_cl)
            except (TypeError, ValueError):
                _cl_int = None
            if _cl_int is not None and _cl_int > limit:
                _log.warning("请求体超过上限被拒：%s %s Content-Length=%s limit=%d",
                             scope.get("method"), path, _cl_int, limit)
                await self._reject(send, limit)
                return

        total = 0
        response_started = False

        async def _counting_receive():
            nonlocal total
            message = await receive()
            if message.get("type") == "http.request":
                total += len(message.get("body", b"") or b"")
                if total > limit:
                    raise _BodyTooLargeError()
            return message

        async def _send(message):
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, _counting_receive, _send)
        except _BodyTooLargeError:
            _log.warning("请求体流式读取超限被中断：%s %s limit=%d",
                         scope.get("method"), path, limit)
            if not response_started:
                await self._reject(send, limit)
            # 响应已开始：无法再改状态码，只能让连接断在这里（body 已被截断，
            # 下游拿到的是半截请求，pydantic 会自己报 422/400）。

    @staticmethod
    async def _reject(send, limit: int) -> None:
        body = json.dumps(
            {"detail": f"请求体超过 {limit // (1024 * 1024)}MB 上限"},
            ensure_ascii=False).encode("utf-8")
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-type", b"application/json; charset=utf-8"),
                                (b"content-length", str(len(body)).encode("ascii"))]})
        await send({"type": "http.response.body", "body": body})


app.add_middleware(BodySizeLimitMiddleware)


def _engine_config() -> dict:
    """引擎侧真实参数：前端热参数、衰减系数与电价时段展示的唯一数据源。"""
    from src.data.data_generator import PRICE_PERIODS
    b = active_config().battery
    pr = active_config().price
    return {
        "thermal": {
            "capacity_kj_k": b.thermal_capacity_kj_k,
            "resistance_k_w": b.thermal_resistance_k_w,
            "internal_resistance_mohm": round(b.internal_resistance_ohm * 1000, 1),
            "efficiency_pct": round(b.charge_efficiency * 100),
            "temp_normal_max": b.temp_normal_max,
            "temp_safe_max": b.temp_safe_max,
        },
        # SOC 区间衰减系数：与优化器计费口径**同源**（都来自 battery.degradation_coeff）。
        # 此前热管理页那张柱状图把 [3.0, 1.5, 1.0, 1.8] 硬编码在 web/js/pages.js 里，
        # 而引擎侧 0.8-1.0 区间是 2.0 —— 用户看到 1.8，优化器按 2.0 收费。
        "degradation": {
            "soc_coeff": dict(b.degradation_coeff),
            "unit_cost_yuan_per_kwh": round(
                b.total_battery_cost / (2.0 * b.rated_capacity_kwh * b.cycle_life), 6),
        },
        "price_periods": [
            {k: period[k] for k in ("name", "cls", "hours")}
            | {"price": getattr(pr, period["price_field"]),
               # 窗口与生效月份一并下发：前端下载模板时要按同一张日历算价，
               # 自己内联一份时段判断等于抄第五套口径（此前 app.js 就是如此）。
               "range": [list(w) for w in period["range"]],
               "months": list(period["months"]) if period.get("months") else None}
            for period in PRICE_PERIODS
        ],
    }


def require_permission(action: str):
    """RBAC 路由级强制鉴权依赖（fail-closed，越权返回 403 并写入审计链）。"""
    from src.services.rbac import has_permission

    def _checker(request: Request) -> None:
        role = str(getattr(request.state, "role", "") or "").strip().lower()
        user = str(getattr(request.state, "user", "") or "unknown")
        if not has_permission(role, action):
            _audit_safe(user, "rbac_denied", {
                "path": request.url.path,
                "role": role,
                "required_action": action,
            })
            raise HTTPException(
                403,
                detail=f"权限不足：角色 {role or 'unknown'} 无权执行 {action}",
            )

    return _checker


@app.get("/api/bootstrap", dependencies=[Depends(require_permission("read_dashboard"))])
def bootstrap(request: Request):
    p = _sess().params
    # 日期候选一律来自当前生效数据，不再对内置数据硬编码 2024-07-08~28
    #    （硬编码会把数据里真实存在的 07-01~07-07 / 07-29~07-30 静默隐藏，
    #     且换数据后默认日可能落在范围外 → 空 day_data → 页面白屏）。
    dates = _sess().available_dates()
    key, base, model, _ = _sess().active_llm()
    prov = _sess().active_provider()
    with _sess().lock:
        ck = current_cache_key()
        solved = _sess().viz is not None
        return {
            "params": p,
            "selected_date": _sess().selected_date,
            "dates": dates,
            "data_info": {
                "is_custom": _sess().custom_data is not None,
                "rows": int(len(_sess().df)),
                "days": int(_sess().df["timestamp"].dt.date.nunique()),
            },
            "llm": {"provider": prov.get("name", "未配置"), "model": model,
                    "has_key": bool(key), "base_url": base},
            "solved": solved,
            "cache_available": cache_available(ck),
            "orchestrator": p["orchestrator"],
            "dr_overlap_warning": _sess().dr_overlap_warning,
            # 版本号单一事实来源——前端侧栏版本从此字段动态渲染，消除硬编码漂移
            "version": __version__,
            "username": getattr(request.state, "user", AUTH.username),
            "role": getattr(request.state, "role", "admin"),
            # -15：引擎参数唯一事实来源，前端展示一律从此读取，禁止硬编码
            "engine_config": _engine_config(),
            # 求解阶段时间线唯一事实来源（与 STAGE_MAP 同表派生）：
            # 此前前端 app.js 自己内联了 7 组百分比与文案，两边手工对表且已经漂了一处
            # ——前端把"准备调度引擎"标在 3%（一开跑就算完成），而后端 3% 只是刚启动、
            # 25% 才是该阶段真正结束。现在前端只负责渲染这张表。
            "solve_stages": SOLVE_STAGES,
        }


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


@app.post("/api/solve", dependencies=[Depends(require_permission("trigger_solve"))])
def solve(req: SolveReq):
    with _sess().lock:
        if req.date:
            _sess().selected_date = req.date
    return start_solve(force_recompute=req.force)


@app.get("/api/progress", dependencies=[Depends(require_permission("read_dashboard"))])
def get_progress():
    with _sess().lock:
        out = dict(_sess().progress)
        out["solved"] = _sess().viz is not None
        out.pop("trace", None)
        return out


@app.get("/api/page/dashboard", dependencies=[Depends(require_permission("read_dashboard"))])
def page_dashboard():
    if not ensure_solved():
        return JSONResponse({"need_solve": True}, status_code=409)
    rep, base, viz = _sess().report, _sess().baseline, _sess().viz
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
        "series": viz_series(viz),
        "dr_windows": dr_windows(),
        "demand": demand_block(),
        "soc_range": [_sess().params["soc_min"], _sess().params["soc_max"]],
        "explanation": {"text": getattr(rep, "explanation", "") or "",
                        "source": getattr(rep, "explanation_source", "none") or "none"},
    }


@app.get("/api/page/scheduling", dependencies=[Depends(require_permission("read_dashboard"))])
def page_scheduling():
    if not ensure_solved():
        return JSONResponse({"need_solve": True}, status_code=409)
    rep, base, viz = _sess().report, _sess().baseline, _sess().viz
    p = _sess().params
    charge_total = float(np.sum(viz["charge_power"])) * 0.25
    discharge_total = float(np.sum(viz["discharge_power"])) * 0.25
    soc_start = float(viz["soc"][0])
    soc_end = float(viz["soc"][-1])
    _solve_cfg = _sess().solve_cfg or CONFIG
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
        "series": viz_series(viz),
        "soc_range": [p["soc_min"], p["soc_max"]],
        "compare": {"opt": report_dict(rep), "base": report_dict(base),
                    "arb_imp": round(arb_imp, 1)},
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


@app.get("/api/page/thermal", dependencies=[Depends(require_permission("read_dashboard"))])
def page_thermal():
    if not ensure_solved():
        return JSONResponse({"need_solve": True}, status_code=409)
    _compute_pure_econ()
    rep, viz = _sess().report, _sess().viz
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
        sig = _sess().dr_signals[i] if i < len(_sess().dr_signals) else None
        time_str = pd.to_datetime(sig.start_time).strftime("%H:%M") if sig else "-"
        event_type = "削峰响应（电网指令）" if sig and sig.dr_type == "peak_shaving" else "填谷响应"
        target_kw = sig.target_reduction_kw if sig else 0
        if dr.accepted:
            log_rows.append({"time": time_str, "type": event_type,
                             "action": f"要求放电{target_kw:.0f}kW → 实际{dr.response_power_kw:.0f}kW",
                             "thermal": f"✅ 通过（温升{dr.max_temp_during_dr_c - np.mean(viz['ambient_temp']):.1f}℃）",
                             "status": "执行", "net": f"+{dr.net_dr_revenue_yuan:.0f}元"})
        else:
            log_rows.append({"time": time_str, "type": event_type,
                             "action": f"要求放电{target_kw:.0f}kW",
                             "thermal": f"❌ 驳回（预计超温{dr.max_temp_during_dr_c:.1f}℃）",
                             "status": "拒绝", "net": "0元"})
    # 删除硬编码虚构日志"15:45 削峰响应 800kW 驳回"——默认 DR 事件中
    # 并不存在该事件，此前无条件混进生产返回值且前端无标注，属于展示编造内容。
    # 热安全"预驳回"评估保留为独立字段，前端可按需展示。
    return {
        "eng": {"report": report_dict(rep), "series": viz_series(viz)},
        "pure_econ": {"report": report_dict(_sess().pe_report), "series": viz_series(_sess().pe_viz)},
        "current": {"soc": float(viz["soc"][cur_idx] * 100), "temp": float(viz["battery_temp"][cur_idx]),
                    "label": "14:30 时刻"},
        "soc_range": [_sess().params["soc_min"], _sess().params["soc_max"]],
        "ambient_mean": round(float(np.mean(viz["ambient_temp"])), 1),
        "dr_log": log_rows,
        # 热安全预评估（真实计算值，非事件日志）：800kW 持续 1h 的预估温度
        "thermal_preflight": {"power_kw": 800, "duration_hours": 1.0,
                              "estimated_temp_c": round(reject_temp, 1),
                              "threshold_c": (_sess().solve_cfg or CONFIG).battery.temp_normal_max},
    }


@app.get("/api/page/dr", dependencies=[Depends(require_permission("read_dashboard"))])
def page_dr():
    if not ensure_solved():
        return JSONResponse({"need_solve": True}, status_code=409)
    viz = _sess().viz
    dr_responses = viz.get("dr_responses", [])
    hist = []
    for i, d in enumerate(dr_responses):
        sig = _sess().dr_signals[i] if i < len(_sess().dr_signals) else None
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
        sig = _sess().dr_signals[i] if i < len(_sess().dr_signals) else None
        if not sig:
            continue
        sh = pd.to_datetime(sig.start_time)
        eh = pd.to_datetime(sig.end_time)
        details.append({"idx": i + 1, "accepted": bool(d.accepted),
                        "time": f"{sh.strftime('%H:%M')}-{eh.strftime('%H:%M')}",
                        "target": sig.target_reduction_kw, "actual": d.response_power_kw,
                        "subsidy": d.subsidy_revenue_yuan, "net": d.net_dr_revenue_yuan})
    temp_threshold = float((_sess().solve_cfg or CONFIG).battery.temp_normal_max)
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
    rated_kw = _sess().params["rated_power"]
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


@app.get("/api/page/forecast", dependencies=[Depends(require_permission("read_dashboard"))])
def page_forecast():
    if not ensure_solved():
        return JSONResponse({"need_solve": True}, status_code=409)
    rep, viz = _sess().report, _sess().viz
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
    s = _sess()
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
        "series": viz_series(viz),
        "has_actual": load_act is not None and not np.array_equal(load_act, load_fc),
        "feature_importance": fi,
        "error_hist": hist,
        "error_hist_synthetic": synthetic,  # true=无实际数据，直方图为空（前端显示"暂无数据"）
        "weekday_profile": weekday_profile,
    }


# ---------------- 上传 ----------------
_UPLOAD_LIMIT_BYTES = 50 * 1024 * 1024  # 50MB


@app.post("/api/upload", dependencies=[Depends(require_permission("upload_data"))])
async def upload(request: Request, file: UploadFile = File(...)):
    try:
        # 输入校验：50MB 上限 / 最少 96 点 / 时间连续 / 数值范围
        # 此前先 await file.read() 全量读入内存再判 50MB——Starlette 超 1MB
        # 先落盘 temp，任意大 body 可同时打爆内存与磁盘。现在：
        #   1) Content-Length 预判直接拒绝；2) 分块流式读取，累计超限即断。
        _cl = request.headers.get("content-length")
        if _cl and _cl.isdigit() and int(_cl) > _UPLOAD_LIMIT_BYTES:
            return JSONResponse({"ok": False, "msg": "文件超过 50MB 上限"}, status_code=400)
        # 分块写入临时文件 + pd.read_csv(path) 流式解析——
        # 此前 b"".join(chunks) 把 50MB 全量拼进内存（峰值 ~100MB），低配设备并发上传可 OOM。
        # 现在内存峰值只有单块 1MB 缓冲区，与文件大小无关；退出时无条件清理临时文件。
        _tmp_path = None
        _total = 0
        try:
            with tempfile.NamedTemporaryFile(prefix="up_", suffix=".csv", delete=False) as _tf:
                _tmp_path = _tf.name
                while True:
                    _chunk = await file.read(1024 * 1024)  # 1MB 分块
                    if not _chunk:
                        break
                    _total = _total + len(_chunk)
                    if _total > _UPLOAD_LIMIT_BYTES:
                        return JSONResponse({"ok": False, "msg": "文件超过 50MB 上限"}, status_code=400)
                    _tf.write(_chunk)
            raw = pd.read_csv(_tmp_path)
        finally:
            if _tmp_path:
                try:
                    os.unlink(_tmp_path)
                except OSError:
                    pass
        udf = adapt_uploaded_data(raw)
        req_cols = ["timestamp", "load_kw", "price_yuan_per_kwh", "ambient_temp_c"]
        if not all(c in udf.columns for c in req_cols):
            return JSONResponse({"ok": False, "msg": "缺少必要列: " + ", ".join(req_cols)}, status_code=400)
        udf["timestamp"] = pd.to_datetime(udf["timestamp"], errors="coerce")
        _bad_ts = int(udf["timestamp"].isna().sum())
        if _bad_ts:
            return JSONResponse({"ok": False, "msg": f"存在 {_bad_ts} 条无法解析的时间戳"}, status_code=400)
        if not udf["timestamp"].is_monotonic_increasing:
            return JSONResponse({"ok": False, "msg": "时间戳未按升序排列（要求时间连续有序）"}, status_code=400)
        if udf["timestamp"].duplicated().any():
            return JSONResponse({"ok": False, "msg": "存在重复时间戳，请先去重后上传"}, status_code=400)
        if len(udf) < 96:
            return JSONResponse(
                {"ok": False, "msg": f"数据仅 {len(udf)} 条，至少需要 96 条（一天 15min 粒度）"},
                status_code=400)
        for _col, _lo, _hi, _name in [("load_kw", 0, 5e5, "负荷"),
                                      ("price_yuan_per_kwh", 0, 20, "电价"),
                                      ("ambient_temp_c", -60, 90, "温度")]:
            _s = pd.to_numeric(udf[_col], errors="coerce")
            if _s.isna().any() or not np.isfinite(_s.fillna(0)).all():
                return JSONResponse({"ok": False, "msg": f"{_name}列存在非数值数据"}, status_code=400)
            if (_s < _lo).any() or (_s > _hi).any():
                return JSONResponse({"ok": False, "msg": f"{_name}列超出合理范围 [{_lo:g}, {_hi:g}]"}, status_code=400)
        btype = str(raw.get("in.comstock_building_type", pd.Series(["标准格式"])).iloc[0])
        with _sess().lock:
            _sess().custom_data = udf
            _sess()._custom_fp = _data_fingerprint(udf)
            _sess()._weekday_profile_cache = None
            _sess().clear_solve_state()
            _sess().selected_date = _sess().default_date()
        dates = _sess().available_dates()
        skipped = _sess().incomplete_dates()
        skip_note = f"（已跳过非完整日: {', '.join(skipped)}）" if skipped else ""
        msg = f"已加载 {len(udf)} 条数据 · {btype} · {len(dates)}个完整日{skip_note} · 请点击运行调度"
        return {"ok": True, "msg": msg,
                "rows": int(len(udf)), "days": len(dates), "dates": dates,
                "incomplete_dates": skipped,
                "default_date": _sess().selected_date}
    except HTTPException:
        raise
    except Exception as e:
        _log.warning("上传数据解析失败: %s", e, exc_info=True)
        return JSONResponse(
            {"ok": False, "msg": errors_mod.public_error_message(e, "数据解析失败，请检查 CSV 格式与字段")},
            status_code=400,
        )


@app.delete("/api/upload", dependencies=[Depends(require_permission("upload_data"))])
def clear_upload():
    with _sess().lock:
        _sess().custom_data = None
        _sess()._custom_fp = None
        _sess()._weekday_profile_cache = None
        _sess().clear_solve_state()
        _sess().selected_date = _sess().default_date()
    # 显式触发垃圾回收——pandas 大 DataFrame 引用计数归零后可能不立即归还 OS，
    # 长期运行的"上传-清除"循环会内存碎片化/缓慢增长
    gc.collect()
    return {"ok": True}


# ---------------- 导出 ----------------
@app.get("/api/export/schedule", dependencies=[Depends(require_permission("export_report"))])
def export_schedule():
    if not ensure_solved():
        raise HTTPException(409, "not solved")
    s = _sess()
    with s.lock:
        viz = s.viz
        sel_date = s.selected_date
    res = pd.DataFrame({
        "时间": [str(t) for t in viz["time_index"]][:96],
        "充电功率(kW)": viz["charge_power"][:96],
        "放电功率(kW)": viz["discharge_power"][:96],
        "SOC(%)": [round(sc * 100, 2) for sc in viz["soc"][:96]],
        "电池温度(℃)": viz["battery_temp"][:96],
        "电价(元/kWh)": viz["price"][:96],
        "预测负荷(kW)": viz["load_forecast"][:96],
    })
    buf = io.StringIO()
    res.to_csv(buf, index=False, encoding="utf-8-sig")
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=schedule_{sel_date}.csv"})


@app.get("/api/export/plan", dependencies=[Depends(require_permission("export_report"))])
def export_plan():
    if not ensure_solved():
        raise HTTPException(409, "not solved")
    s = _sess()
    with s.lock:
        viz = s.viz
    buf = io.StringIO()
    buf.write("时间,充电功率(kW),放电功率(kW),SOC(%),电池温度(℃),电价(元/kWh)\n")
    for i in range(96):
        t = str(viz["time_index"][i]) if i < len(viz["time_index"]) else f"{i//4:02d}:{(i%4)*15:02d}"
        ch = viz["charge_power"][i] if i < len(viz["charge_power"]) else 0
        dis = viz["discharge_power"][i] if i < len(viz["discharge_power"]) else 0
        soc = viz["soc"][i] * 100 if i < len(viz["soc"]) else 0
        temp = viz["battery_temp"][i] if i < len(viz["battery_temp"]) else 25
        price = viz["price"][i] if i < len(viz["price"]) else 0
        buf.write(f"{t},{ch:.1f},{dis:.1f},{soc:.1f},{temp:.1f},{price:.2f}\n")
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=energy_storage_schedule_plan.csv"})


# ---------------- 参数 / 设置 ----------------
class ParamsReq(BaseModel):
    # Pydantic 字段校验（越界/非法组合在入口即拒，返回 422）
    @field_validator("soc_min")
    @classmethod
    def _v_soc_min(cls, v):
        if v is not None and not (5 <= v <= 60):
            raise ValueError("最低SOC应在 5-60 之间")
        return v

    @field_validator("soc_max")
    @classmethod
    def _v_soc_max(cls, v):
        if v is not None and not (40 <= v <= 100):
            raise ValueError("最高SOC应在 40-100 之间")
        return v

    @field_validator("rated_power")
    @classmethod
    def _v_power(cls, v):
        if v is not None and not (50 <= v <= 10000):
            raise ValueError("额定功率应在 50-10000 kW 之间")
        return v

    @field_validator("price_peak", "price_high", "price_flat", "price_valley")
    @classmethod
    def _v_price(cls, v):
        if v is not None and (not math.isfinite(v) or not (0 < v <= 20)):
            raise ValueError("电价应在 (0, 20] 元/kWh 之间")
        return v

    @field_validator("xgb_max_depth")
    @classmethod
    def _v_depth(cls, v):
        if v is not None and not (2 <= v <= 12):
            raise ValueError("XGBoost max_depth 应在 2-12 之间")
        return v

    @field_validator("xgb_lr")
    @classmethod
    def _v_lr(cls, v):
        if v is not None and (not math.isfinite(v) or not (0.0001 <= v <= 1)):
            raise ValueError("XGBoost 学习率应在 [0.0001, 1] 之间")
        return v

    @field_validator("xgb_n_est")
    @classmethod
    def _v_nest(cls, v):
        if v is not None and not (10 <= v <= 5000):
            raise ValueError("XGBoost 树数量应在 10-5000 之间")
        return v

    @field_validator("month_to_date_peak_kw")
    @classmethod
    def _v_mtd_peak(cls, v):
        if v is not None and (not math.isfinite(v) or v < 0):
            raise ValueError("本月已发生最大需量须为非负有限数")
        return v

    @model_validator(mode="after")
    def _v_soc_order(self):
        if self.soc_min is not None and self.soc_max is not None and self.soc_min >= self.soc_max:
            raise ValueError("最低SOC必须小于最高SOC")
        return self

    soc_min: Optional[int] = None
    soc_max: Optional[int] = None
    rated_power: Optional[int] = None
    price_peak: Optional[float] = None
    price_high: Optional[float] = None
    price_flat: Optional[float] = None
    price_valley: Optional[float] = None
    include_thermal: Optional[bool] = None
    include_degradation: Optional[bool] = None
    use_ml_forecast: Optional[bool] = None
    enable_dr: Optional[bool] = None
    orchestrator: Optional[Literal["LangGraph", "Python"]] = None
    xgb_max_depth: Optional[int] = None
    xgb_lr: Optional[float] = None
    xgb_n_est: Optional[int] = None
    xgb_temp_corr: Optional[bool] = None
    xgb_floor: Optional[bool] = None
    xgb_recursive: Optional[bool] = None
    optimize_demand_charge: Optional[bool] = None
    month_to_date_peak_kw: Optional[float] = None
    dr_settlement_mode: Optional[Literal["delta_power", "cbl"]] = None
    clear_cache: bool = False


USER_CONFIG_KEYS = _USER_CONFIG_KEYS


def _apply_persisted_user_config(s: "AppState") -> None:
    persisted = _load_persisted_user_config()
    if persisted:
        with s.lock:
            s.params.update(persisted)


# 默认会话在 ParamsReq 定义就绪后应用持久化用户配置
_apply_persisted_user_config(_DEFAULT_SESSION)


@app.post("/api/params", dependencies=[Depends(require_permission("update_params"))])
def set_params(req: ParamsReq):
    s = _sess()
    updates = req.model_dump(exclude_none=True)
    clear_cache = updates.pop("clear_cache", False)
    with s.lock:
        merged_min = updates.get("soc_min", s.params["soc_min"])
        merged_max = updates.get("soc_max", s.params["soc_max"])
        if merged_min >= merged_max:
            raise HTTPException(422, f"最低SOC({merged_min})必须小于最高SOC({merged_max})")
        changed = False
        for k, v in updates.items():
            if k in s.params and s.params[k] != v:
                s.params[k] = v
                changed = True
        if clear_cache or changed:
            s.clear_solve_state()
    return {"ok": True, "params": s.params}


@app.post("/api/settings/save", dependencies=[Depends(require_permission("update_params"))])
def settings_save():
    path = _user_config_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    cfg = {k: _sess().params.get(k) for k in USER_CONFIG_KEYS}
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return {"ok": True, "msg": f"配置已保存至 config{os.sep}user_config.json（{len(cfg)}项），重启后自动恢复"}


@app.post("/api/settings/reset", dependencies=[Depends(require_permission("update_params"))])
def settings_reset():
    if os.path.exists(_user_config_path()):
        os.remove(_user_config_path())
    defaults = _default_params()
    with _sess().lock:
        _sess().params.update(defaults)
        _sess().clear_solve_state()
    return {"ok": True, "params": _sess().params}


# ---------------- DR 手动触发 ----------------
class DRReq(BaseModel):
    start: str
    end: str
    target: float
    subsidy: float
    dr_type: str  # 削峰 / 填谷 / 备用
    force: bool = False  # 与已有DR事件重叠时强制叠加


@app.post("/api/dr/trigger", dependencies=[Depends(require_permission("trigger_dr"))])
def dr_trigger(req: DRReq):
    # 严格解析 HH:MM（拒绝 24:00 / 25:61 / 99:99）
    parsed = []
    for _t in (req.start, req.end):
        if not re.fullmatch(r"\d{2}:\d{2}", _t):
            raise HTTPException(400, "时间格式应为 HH:MM（如 08:00）")
        try:
            dt_obj = datetime.strptime(_t, "%H:%M")
        except ValueError as exc:
            raise HTTPException(400, f"非法时间值：{_t}（有效范围 00:00~23:59）") from exc
        parsed.append(dt_obj.hour * 60 + dt_obj.minute)
    if parsed[0] >= parsed[1]:
        raise HTTPException(400, "开始时间必须早于结束时间")
    if not math.isfinite(req.target) or req.target <= 0 or req.target > 10000:
        raise HTTPException(400, "目标削减功率须在 (0, 10000] kW 之间")
    if not math.isfinite(req.subsidy) or not (0 <= req.subsidy <= 20):
        raise HTTPException(400, "补贴单价应在 [0, 20] 元/kWh 之间")
    if parsed[1] - parsed[0] > 480:
        raise HTTPException(400, "DR 时段长度不能超过 8 小时")
    _DR_TYPE_MAP = {"削峰": "peak_shaving", "填谷": "valley_filling", "备用": "reserve"}
    if req.dr_type not in _DR_TYPE_MAP:
        raise HTTPException(400, f"未知 DR 类型：{req.dr_type}（可选：削峰 / 填谷 / 备用）")

    def _m(t: str) -> int:
        return int(t[:2]) * 60 + int(t[3:5])

    with _sess().lock:
        _overlaps = []
        for _sig in _active_manual_dr_for_date(_sess(), _sess().selected_date):
            _d, _s0 = str(_sig.start_time).split(" ", 1)
            _d2, _e0 = str(_sig.end_time).split(" ", 1)
            if _m(_s0) < parsed[1] and parsed[0] < _m(_e0):
                _overlaps.append(f"{_s0}-{_e0}")
        if _overlaps and not req.force:
            return JSONResponse(
                {"ok": False, "overlap": True, "overlaps": _overlaps,
                 "msg": f"与已有DR事件时间重叠：{'、'.join(_overlaps)}；确需叠加请再次提交（force）"},
                status_code=409)
        sig = DRSignal(start_time=f"{_sess().selected_date} {req.start}",
                       end_time=f"{_sess().selected_date} {req.end}",
                       target_reduction_kw=float(req.target),
                       subsidy_per_kwh=float(req.subsidy),
                       dr_type=_DR_TYPE_MAP[req.dr_type])
        _sess().manual_dr_signals.append(sig)
        _sess().clear_solve_state()
    return {"ok": True, "msg": f"已触发DR事件：{req.start}-{req.end} · 目标{req.target:.0f}kW",
            "count": len(_active_manual_dr_for_date(_sess(), _sess().selected_date))}


# ---------------- 供应商管理 ----------------
@app.get("/api/providers", dependencies=[Depends(require_permission("manage_providers"))])
def get_providers():
    # API Key 不再回传明文——has_key + api_key_masked 脱敏
    safe = copy.deepcopy(_sess().mp_state)
    for _p in safe.get("providers", []):
        _k = _p.get("api_key", "")
        _p["has_key"] = bool(_k)
        _p["api_key_masked"] = auth_mod.mask_key(_k)
        _p.pop("api_key", None)
    return safe


class ProviderItem(BaseModel):
    id: str = Field(..., min_length=1, max_length=64)
    name: str = Field(default="", max_length=128)
    base_url: str = Field(default="", max_length=512)
    api_key: str = Field(default="", max_length=512)
    api_format: str = Field(default="OpenAI 兼容 (/v1/chat/completions)", max_length=128)
    models: list[str] = Field(default_factory=list, max_length=32)


class ProviderStateSchema(BaseModel):
    providers: list[ProviderItem] = Field(default_factory=list, max_length=20)
    active_id: Optional[str] = Field(default=None, max_length=64)
    llm_params: Optional[dict] = None


class ProviderSaveReq(BaseModel):
    state: ProviderStateSchema


@app.post("/api/providers/save", dependencies=[Depends(require_permission("manage_providers"))])
def save_providers(req: ProviderSaveReq):
    state_dict = req.state.model_dump()
    # 保存入口同样执行 SSRF 校验，堵住“先存内网 URL 再调 /api/explain”绕过链
    for p in state_dict.get("providers", []):
        raw_url = (p.get("base_url") or "").strip()
        if raw_url:
            norm = normalize_llm_base_url(raw_url)
            try:
                assert_safe_llm_url(norm)
            except SSRFBlockedError as e:
                raise HTTPException(400, f"供应商 {p.get('name') or p.get('id')} Base URL 被拦截：{e}") from e
            p["base_url"] = norm

    s = _sess()
    with s.lock:
        old_keys = {p.get("id"): p.get("api_key", "") for p in s.mp_state.get("providers", [])}
        for p in state_dict.get("providers", []):
            if not p.get("api_key") and p.get("id") in old_keys:
                p["api_key"] = old_keys[p["id"]]
        if state_dict.get("llm_params") is None:
            state_dict["llm_params"] = dict(s.mp_state.get("llm_params") or {
                "temperature": 0.3, "max_tokens": 2048, "timeout": 60, "stream": False
            })
        s.mp_state = state_dict
        s.save_model_config()
    return {"ok": True}


class ProviderTestReq(BaseModel):
    provider: dict


@app.post("/api/providers/test", dependencies=[Depends(require_permission("manage_providers"))])
def test_provider(req: ProviderTestReq):
    """= 原 _test_llm_connection：最小连通性测试。"""
    provider = req.provider
    stored = next((p.get("api_key", "") for p in _sess().mp_state.get("providers", [])
                   if p.get("id") == provider.get("id")), "")  # 脱敏回传时空 Key 回退存储值
    key = provider.get("api_key") or stored or os.getenv("DEEPSEEK_API_KEY", "")
    if not key:
        return {"ok": False, "msg": "未配置 API Key"}
    base = normalize_llm_base_url(provider.get("base_url") or "")
    if not base:
        return {"ok": False, "msg": "Base URL 为空"}
    try:
        assert_safe_llm_url(base)  # SSRF 防护（公共模块 src/utils/url_guard）
    except SSRFBlockedError as e:
        return {"ok": False, "msg": str(e)}
    model = provider["models"][0] if provider.get("models") else "deepseek-chat"
    t0 = time.time()
    try:
        body = json.dumps({"model": model, "max_tokens": 5,
                           "messages": [{"role": "user", "content": "ping"}]}).encode()
        if "Anthropic" in provider.get("api_format", ""):
            request = _ureq.Request(base + "/messages", data=body, method="POST",
                                    headers={"content-type": "application/json", "x-api-key": key,
                                             "anthropic-version": "2023-06-01"})
        else:
            request = _ureq.Request(base + "/chat/completions", data=body, method="POST",
                                    headers={"content-type": "application/json",
                                             "Authorization": f"Bearer {key}"})
        # safe_urlopen：把连接钉死在 assert_safe_llm_url 已校验的那个 IP 上，
        # 并拒绝跟随重定向——否则 urlopen 会二次解析域名（DNS rebinding）
        # 或 302 到内网地址，把上面那次校验整个绕过去。
        with safe_urlopen(request, timeout=15) as resp:
            resp.read()
        return {"ok": True, "msg": f"连接成功（{time.time()-t0:.1f}s · {model}）"}
    except Exception as e:
        _log.warning("供应商连通性测试失败: %s", e)
        if errors_mod.debug_enabled():
            detail = getattr(e, "read", lambda: b"")()
            try:
                detail = detail.decode("utf-8")[:160]
            except Exception:
                detail = ""
            return {"ok": False, "msg": f"失败：{e} {detail}".strip()}
        code = getattr(e, "code", None)
        if isinstance(code, int):
            return {"ok": False, "msg": f"连接失败：远端返回 HTTP {code}"}
        if isinstance(e, TimeoutError):
            return {"ok": False, "msg": "连接超时，请检查 Base URL 与网络连通性"}
        return {"ok": False, "msg": "连接失败，请检查 Base URL、API Key 与网络设置"}


# ---------------- AI 解释 ----------------
@app.post("/api/explain", dependencies=[Depends(require_permission("ask_chat"))])
@trace.traced("explain")
def explain():
    if not ensure_solved():
        raise HTTPException(409, "not solved")
    key, base, model, _ = _sess().active_llm()
    ctx = AgentContext(coordinator=_sess().coordinator, report=_sess().report, baseline=_sess().baseline,
                       viz_data=_sess().viz, dr_signals=_sess().dr_signals, historical_data=_sess().df,
                       selected_date=_sess().selected_date, engine=_sess().engine,
                       schedule=_sess().viz.get("final_schedule") if isinstance(_sess().viz, dict) else None,
                       llm_api_key=key, llm_base_url=base, llm_model=model)
    tools = SchedulingTools(ctx)
    out = tools.explain_day()
    # 透传来源（"llm" | "rule" | "none"）：调用方据此在界面上标注本次解释是
    # LLM 生成还是规则模板降级，无需解析正文前缀。
    return {"text": out, "source": tools.last_explain_source}


# ---------------- 对话 ----------------
class ChatReq(BaseModel):
    # 上限与中间件的 1MB body 上限互补：单条消息 8000 字符远够用，且能挡住
    # "一条超长消息撑爆上下文/账单"的滥用（pydantic 在解析阶段就拒绝）。
    message: str = Field(..., max_length=8000)


@app.post("/api/chat", dependencies=[Depends(require_permission("ask_chat"))])
@trace.traced("chat")
def chat(req: ChatReq):
    if not ensure_solved():
        raise HTTPException(409, "not solved")
    s = _sess()
    with s.lock:
        epoch = s.solve_epoch
        s.chat_history.append({"role": "user", "content": req.message})
    key, base, model, params = _sess().active_llm()
    ctx = AgentContext(coordinator=_sess().coordinator, report=_sess().report, baseline=_sess().baseline,
                       viz_data=_sess().viz, dr_signals=_sess().dr_signals, historical_data=_sess().df,
                       selected_date=_sess().selected_date, engine=_sess().engine,
                       schedule=_sess().viz.get("final_schedule") if isinstance(_sess().viz, dict) else None,
                       llm_api_key=key, llm_base_url=base, llm_model=model)
    agent = create_agent(ctx, api_key=key, base_url=base, model=model, params=params)
    _rt = trace.current_run()
    if _rt is not None:
        _rt.attrs.update(mode=getattr(agent, "mode", "unknown"),
                         date=_sess().selected_date,
                         question_len=len(req.message or ""))
    try:
        response = agent.respond(req.message)
    except Exception as e:
        response = f"⚠️ 对话Agent异常：{type(e).__name__}: {e}"
    # chat_history 只 append 不裁剪 → 环形上限 200 条（返回窗口仍是最近 16 条）
    # 读写都要在锁内：/api/chat 是 sync 端点，FastAPI 放线程池跑，
    # 与事件循环里的 /api/chat/stream 真的会并发改同一个 list。
    s = _sess()
    with s.lock:
        s.chat_history.append({"role": "assistant", "content": response})
        if len(s.chat_history) > 200:
            del s.chat_history[:-200]
        tail = s.chat_history[-16:]
    # 对话工具可能重跑调度：仅在世代号未过期时回写，防止覆盖新数据/参数结果
    if ctx.report is not None and ctx.report is not s.report:
        with s.lock:
            if s.solve_epoch == epoch:
                s.coordinator, s.report, s.baseline, s.viz = ctx.coordinator, ctx.report, ctx.baseline, ctx.viz_data
    return {"reply": response, "history": tail,
            "mode": getattr(agent, "mode", "unknown"),
            "notice": getattr(agent, "fallback_reason", "") or ""}


# 流式静默多久发一次心跳。取 2 s：短到能在页面上给出"还在干活"的反馈，
# 长到不会在一次正常 token 间隔之间塞满无用事件。
_SSE_IDLE_S = 2.0


async def _respond_in_thread(agent, message: str):
    """非流式回复也产出 ("content", text)，让上面的心跳循环只有一种输入。

    关键是**必须换线程**：`agent.respond` 是同步的，规则模式下它可能直接跑一次
    MILP（实测 solve p50 49.7 s）。在 `async def` 端点里原地调用它，冻住的是整个
    事件循环——看板所有接口、进度轮询一起停摆，而且心跳自己也发不出去。
    """
    yield "content", await asyncio.to_thread(agent.respond, message)


@app.post("/api/chat/stream", dependencies=[Depends(require_permission("ask_chat"))])
async def chat_stream(req: ChatReq):
    """流式对话（SSE）。

    协议（每条都是 `data: {json}\\n\\n`）：
      `{"delta": "..."}`       正文增量，进 history
      `{"reasoning": "..."}`   思维链增量，**不**进正文也不进 history，前端折叠显示
      `{"heartbeat": 4.0}`     静默秒数（工具在跑 MILP），仅用于前端提示
      `{"notice": "..."}`      降级/告警说明，一次对话最多一条
      `{"done": true, "history": [...], "mode": "..."}` 收尾
    是否真正逐字由 llm_params.stream 决定——前端只实现一套解析逻辑：
    开关关闭时服务端一次性发出整段 delta，视觉上等同「整段返回」。
    前端对未识别的键一律忽略，所以加事件种类不破坏旧页面。

    ⚠️ 追溯 run 开在 `gen()` **里面**，不能用 `@trace.traced` 包这个端点：装饰器的
    `with` 只圈到"生成器对象被创建"那一刻就退出，真正的 LLM 调用与工具执行发生在
    之后被逐块消费时。那样记出来的运行是亚毫秒、0 环节——追溯页会拿到一个看起来
    正常、其实什么都没量的数字（这个错就是这么被追溯页发现的）。
    """
    if not ensure_solved():
        raise HTTPException(409, "not solved")

    # ⚠️ contextvar（_CURRENT_SESSION）在流式生成器的执行上下文中不保证可见，
    # 因此在进入生成器之前把会话对象捕获进闭包，生成器内一律用 s。
    s = _sess()
    with s.lock:
        epoch = s.solve_epoch
        s.chat_history.append({"role": "user", "content": req.message})
    key, base, model, params = s.active_llm()
    ctx = AgentContext(coordinator=s.coordinator, report=s.report, baseline=s.baseline,
                       viz_data=s.viz, dr_signals=s.dr_signals, historical_data=s.df,
                       selected_date=s.selected_date, engine=s.engine,
                       schedule=s.viz.get("final_schedule") if isinstance(s.viz, dict) else None,
                       llm_api_key=key, llm_base_url=base, llm_model=model)
    agent = create_agent(ctx, api_key=key, base_url=base, model=model, params=params)
    use_stream = bool(params.get("stream")) and callable(getattr(agent, "astream", None))

    def _sse(obj) -> str:
        return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"

    async def gen():
        acc = []
        notice = getattr(agent, "fallback_reason", "") or ""
        with trace.run("chat_stream",
                       mode=getattr(agent, "mode", "unknown"),
                       date=s.selected_date, stream=use_stream,
                       question_len=len(req.message or "")):
            if notice:
                # 降级原因先于正文到达：前端据此在气泡上方挂横幅。
                # 只写日志等于没写——用户看到的只是"回复很机械"。
                yield _sse({"notice": notice})
            source = (agent.astream(req.message) if use_stream
                      else _respond_in_thread(agent, req.message))
            ait = source.__aiter__()
            nxt = None
            try:
                # 心跳：工具里的 MILP 单次求解实测 p50 49.7 s / max 68.2 s
                # （追溯日志 solve 口径），这段时间流上一个字节都没有。
                # 前端因此在静默超过 _SSE_IDLE_S 时收到 heartbeat，用来显示
                # "正在求解"；同时避免任何中间层按空闲超时掐连接。
                idle = 0.0
                while True:
                    if nxt is None:
                        nxt = asyncio.ensure_future(ait.__anext__())
                    try:
                        # shield：wait_for 超时默认会 cancel 掉被等的任务，
                        # 那样下一次读的就是"已被取消的 __anext__"，整条流就断了。
                        kind, piece = await asyncio.wait_for(
                            asyncio.shield(nxt), _SSE_IDLE_S)
                    except asyncio.TimeoutError:
                        idle += _SSE_IDLE_S
                        yield _sse({"heartbeat": round(idle, 1)})
                        continue
                    except StopAsyncIteration:
                        break
                    nxt = None
                    idle = 0.0
                    if kind == "reasoning":
                        # 思维链不进 acc：它不是回复正文，不该进 history、
                        # 也不该被 Markdown 渲染成正文的一部分。
                        yield _sse({"reasoning": piece})
                    else:
                        acc.append(piece)
                        yield _sse({"delta": piece})
            except Exception as e:
                msg = f"⚠️ 对话Agent异常：{type(e).__name__}: {e}"
                acc.append(msg)
                yield _sse({"delta": msg})
            finally:
                if nxt is not None:
                    nxt.cancel()
                # 回合必须闭合：客户端中途断开时，旧实现只 append 了 user 那条，
                # history 里就永久留下一句没有回复的提问，下一轮再叠上去，
                # 上下文顺序整个错位。
                response = "".join(acc) or "（空回复）"
                with s.lock:
                    s.chat_history.append({"role": "assistant", "content": response})
                    if len(s.chat_history) > 200:
                        del s.chat_history[:-200]
                    tail = s.chat_history[-16:]
            # 与 /api/chat 一致：工具可能重跑调度 → 校验世代号后同步最新结果
            if ctx.report is not None and ctx.report is not s.report:
                with s.lock:
                    if s.solve_epoch == epoch:
                        s.coordinator, s.report, s.baseline, s.viz = (
                            ctx.coordinator, ctx.report, ctx.baseline, ctx.viz_data)
            yield _sse({"done": True, "history": tail,
                        "mode": getattr(agent, "mode", "unknown")})

    return StreamingResponse(
        gen(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/chat/clear", dependencies=[Depends(require_permission("ask_chat"))])
def chat_clear():
    s = _sess()
    with s.lock:
        s.chat_history = [{"role": "assistant",
                           "content": "对话已清空。可以问我收益、温度、调度原因，或让我调参重跑。"}]
        return {"ok": True, "history": list(s.chat_history)}


@app.get("/api/chat/history", dependencies=[Depends(require_permission("read_dashboard"))])
def chat_history():
    s = _sess()
    with s.lock:
        return {"history": s.chat_history[-16:]}


# ---------------- 认证 ----------------
class LoginReq(BaseModel):
    username: str
    password: str


@app.post("/api/auth/login")
def auth_login(req: LoginReq, request: Request):
    # IP+账号维度限流与指数退避锁定
    ip = request.client.host if request.client else "unknown"
    gate_key = _login_gate_key(ip, req.username[:64])
    remaining = _login_rate_limited(gate_key)
    if remaining is not None:
        _log.warning("登录被限流：ip=%s 账号=%s（剩余 %ss）", ip, req.username[:32], remaining)
        return JSONResponse(
            {"ok": False, "detail": f"尝试过于频繁，请 {remaining} 秒后重试"},
            status_code=429, headers={"Retry-After": str(remaining)})
    if not _AUTH_SEM.acquire(timeout=2.0):
        return JSONResponse({"ok": False, "detail": "登录服务繁忙，请稍后重试"},
                            status_code=429, headers={"Retry-After": "2"})
    try:
        verified = AUTH.verify(req.username, req.password)
    finally:
        _AUTH_SEM.release()
    if not verified:
        _login_record_fail(gate_key)
        return JSONResponse({"ok": False, "detail": "用户名或密码错误"}, status_code=401)
    _login_record_success(gate_key)
    role = AUTH.role_of(req.username) or "viewer"
    # token 绑定 User-Agent 指纹与 token_version（登出/改密/删改账户后立即失效）
    token = auth_mod.jwt_encode({
        "sub": req.username,
        "role": role,
        "tv": AUTH.token_version_of(req.username) or 1,
        "ua_fp": auth_mod.ua_fingerprint(request.headers.get("user-agent", "")),
    })
    return {"ok": True, "token": token, "expires_in": 12 * 3600,
            "must_change": _user_must_change(req.username),
            "username": req.username, "role": role}


@app.post("/api/auth/logout")
def auth_logout(request: Request):
    """主动登出：递增当前用户 token_version，立即吊销此前签发的 JWT。"""
    target_user = str(getattr(request.state, "user", "") or AUTH.username)
    AUTH.bump_token_version(target_user)
    return {"ok": True, "msg": "已退出登录"}


class ChangePwdReq(BaseModel):
    old_password: str
    new_password: str


@app.post("/api/auth/change-password")
def auth_change_password(req: ChangePwdReq, request: Request):
    target_user = str(getattr(request.state, "user", "") or AUTH.username)
    if not _AUTH_SEM.acquire(timeout=2.0):
        raise HTTPException(429, "认证服务繁忙，请稍后重试")
    try:
        verified = AUTH.verify(target_user, req.old_password)
    finally:
        _AUTH_SEM.release()
    if not verified:
        raise HTTPException(400, "原口令错误")
    if len(req.new_password) < 8:
        raise HTTPException(400, "新口令至少 8 位")
    try:
        AUTH.set_password(req.new_password, username=target_user)
    except auth_mod.AuthModeError as e:
        # env 模式下口令由环境变量托管，应用内改密无意义——给出可执行的改法而不是 500
        # from e：保留原始异常链，排障时能看到是"哪种认证模式不支持改密"。
        raise HTTPException(400, str(e)) from e
    except Exception as e:
        _log.error("修改口令失败: %s", e, exc_info=True)
        raise HTTPException(500, errors_mod.public_error_message(e, "修改口令失败，请查看服务端日志")) from e
    return {"ok": True, "msg": "口令已更新，请使用新口令重新登录"}


class UpsertUserReq(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=8, max_length=128)
    role: Literal["viewer", "operator", "admin"] = "viewer"
    must_change: bool = False


@app.get("/api/auth/users", dependencies=[Depends(require_permission("manage_users"))])
def auth_list_users():
    return {
        "ok": True,
        "mode": AUTH.mode,
        "users": AUTH.list_users(),
    }


@app.post("/api/auth/users", dependencies=[Depends(require_permission("manage_users"))])
def auth_upsert_user(req: UpsertUserReq, request: Request):
    try:
        user = AUTH.upsert_user(req.username, req.password, req.role, must_change=req.must_change)
    except (auth_mod.AuthModeError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc
    _audit_safe(str(getattr(request.state, "user", "admin")), "upsert_user", {
        "target_user": user["username"], "role": user["role"],
    })
    return {"ok": True, "user": user}


@app.delete("/api/auth/users/{username}", dependencies=[Depends(require_permission("manage_users"))])
def auth_delete_user(username: str, request: Request):
    try:
        deleted = AUTH.delete_user(username)
    except (auth_mod.AuthModeError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc
    if not deleted:
        raise HTTPException(404, f"用户不存在：{username}")
    _audit_safe(str(getattr(request.state, "user", "admin")), "delete_user", {"target_user": username})
    return {"ok": True, "deleted": username}


@app.get("/api/traces", dependencies=[Depends(require_permission("read_dashboard"))])
def traces(limit: int = 20):
    """最近若干次运行的追溯摘要（只读、进程内环形）。

    连 `meta` 一起返回：追溯页要按当前脱敏级别解释"为什么这里看不到问题原文"，
    级别与环形容量都由环境变量决定，不能在前端另写一份默认值。
    """
    return {"runs": trace.recent(max(1, min(int(limit or 20), 50))),
            "meta": trace.status()}


@app.get("/api/traces/{run_id}", dependencies=[Depends(require_permission("read_dashboard"))])
def trace_detail(run_id: str):
    """按 run_id 取一次运行的完整事件序列。

    只在内存环形里查，不把 run_id 当文件名拼路径 —— 那是现成的目录穿越入口。
    历史运行请直接读 logs/traces/*.jsonl。
    """
    rt = trace.find(run_id)
    if rt is None:
        raise HTTPException(404, "trace not found (in-memory ring only; "
                                 "history lives in logs/traces/*.jsonl)")
    return rt.detail()


@app.get("/api/system-info")
def system_info():
    try:
        from importlib.metadata import version as pv
        lg_ver = pv("langgraph")
    except Exception:
        lg_ver = "N/A"
    return {"version": __version__, "py": f"{sys.version_info.major}.{sys.version_info.minor}", "langgraph": lg_ver}


# ================= v2.1 实用化接口（探针 / MPC 影子 / 分位数门禁 / 审计链） =================
_TS_STORE_LOCK = threading.Lock()
_TS_STORE_INSTANCE = None


def _get_ts_store():
    global _TS_STORE_INSTANCE
    from src.data.ts_store import TSStore

    db_path = os.getenv(
        "ENERGY_TS_DB_PATH",
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config", "tideshift_ts.sqlite"),
    )
    with _TS_STORE_LOCK:
        if _TS_STORE_INSTANCE is None or _TS_STORE_INSTANCE.db_path != db_path:
            if _TS_STORE_INSTANCE is not None:
                try:
                    _TS_STORE_INSTANCE.close()
                except Exception:
                    pass
            _TS_STORE_INSTANCE = TSStore(db_path)
        return _TS_STORE_INSTANCE


def _audit_safe(actor: str, action: str, detail: dict) -> None:
    try:
        _get_ts_store().append_audit(actor, action, detail)
    except Exception as exc:
        _log.warning("审计写入失败（不阻断主流程）: %s", exc)


@app.get("/api/healthz")
def healthz():
    return {"ok": True, "version": __version__}


@app.get("/api/readyz")
def readyz():
    try:
        ok, audit_count = _get_ts_store().verify_audit_chain()
        df, _ = _shared_base_data()
        ready = bool(ok and len(df) > 0)
        return {"ok": ready, "version": __version__, "audit_chain_ok": ok, "audit_count": audit_count}
    except Exception as exc:
        return JSONResponse({"ok": False, "version": __version__, "error": str(exc)}, status_code=503)


class MPCBacktestReq(BaseModel):
    date: Optional[str] = None
    horizon_steps: int = Field(default=24, ge=4, le=96)
    compute_attribution: bool = False
    optimize_demand: bool = False


@app.post("/api/mpc/backtest", dependencies=[Depends(require_permission("trigger_solve"))])
def mpc_backtest(req: MPCBacktestReq):
    from src.engine.mpc_runner import MPCConfig, MPCRunner

    s = _sess()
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
        initial_soc=float(cfg.battery.soc_initial),
        initial_mtd_peak_kw=float(p.get("month_to_date_peak_kw", 0.0)),
        compute_attribution=bool(req.compute_attribution),
    )
    _audit_safe("session", "mpc_backtest", {"date": date, "steps": summary.steps, "net": summary.actual_net_yuan})
    return {
        "ok": True,
        "date": date,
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
    }


class QuantileForecastReq(BaseModel):
    date: Optional[str] = None
    val_days: int = Field(default=3, ge=1, le=7)


@app.post("/api/forecast/quantile", dependencies=[Depends(require_permission("trigger_solve"))])
def forecast_quantile(req: QuantileForecastReq):
    from src.models.quantile_forecaster import DirectQuantileForecaster

    s = _sess()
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


@app.get("/api/audit/verify", dependencies=[Depends(require_permission("read_dashboard"))])
def audit_verify():
    ok, count = _get_ts_store().verify_audit_chain()
    return {"ok": ok, "count": count}


# ================= v3.0 物理对比 / 参数寻优 / 光储充微网 =================
class PhysicsCompareReq(BaseModel):
    date: Optional[str] = None
    hvac_cop: float = Field(default=3.0, ge=0.5, le=8.0)
    hvac_setpoint_c: float = Field(default=28.0, ge=15.0, le=42.0)
    q_hvac_max_kw: float = Field(default=35.0, ge=0.0, le=200.0)
    enable_temp_aging: bool = True
    enable_calendar_aging: bool = True
    enable_self_discharge: bool = False


@app.post("/api/physics/compare", dependencies=[Depends(require_permission("read_dashboard"))])
def physics_compare(req: PhysicsCompareReq):
    from src.agents.storage_optimization_agent import StorageOptimizationAgent
    from src.models.battery_degradation_model import BatteryDegradationModel, compute_degradation_extended
    from src.models.battery_thermal_model import BatteryThermalModel, TwoRCHVACThermalModel

    s = _sess()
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


class SearchRunReq(BaseModel):
    date: Optional[str] = None
    max_steps: int = Field(default=4, ge=1, le=8)
    search_steps: Literal[24, 48, 96] = 24
    verify_steps: Literal[24, 48, 96] = 96
    deadline_s: float = Field(default=60.0, ge=5.0, le=120.0)


@app.post("/api/search/run", dependencies=[Depends(require_permission("run_search"))])
def search_run(req: SearchRunReq, request: Request):
    from src.agents.parameter_search_agent import ParameterSearchAgent

    s = _sess()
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
    _audit_safe(str(getattr(request.state, "user", "session")), "search_run", {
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


class SearchApproveReq(BaseModel):
    params: dict


@app.post("/api/search/approve", dependencies=[Depends(require_permission("approve_search"))])
def search_approve(req: SearchApproveReq, request: Request):
    allowed_map = {
        "soc_min": ("soc_min", lambda v: float(v) * 100.0 if float(v) <= 1.0 else float(v)),
        "soc_max": ("soc_max", lambda v: float(v) * 100.0 if float(v) <= 1.0 else float(v)),
        "rated_power_kw": ("rated_power", float),
        "rated_power": ("rated_power", float),
    }
    applied = {}
    s = _sess()
    with s.lock:
        for k, v in (req.params or {}).items():
            if k in allowed_map:
                pk, conv = allowed_map[k]
                applied[pk] = conv(v)
        merged_min = applied.get("soc_min", s.params["soc_min"])
        merged_max = applied.get("soc_max", s.params["soc_max"])
        if not (0.0 <= merged_min < merged_max <= 100.0):
            raise HTTPException(422, f"采纳参数 SOC 区间非法：[{merged_min}, {merged_max}]")
        s.params.update(applied)
        s.viz = None
    _audit_safe(str(getattr(request.state, "user", "admin")), "approve_search", {"applied": applied})
    return {"ok": True, "applied": applied}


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


@app.post("/api/microgrid/simulate", dependencies=[Depends(require_permission("trigger_solve"))])
def microgrid_simulate(req: MicrogridSimReq, request: Request):
    from src.agents.storage_optimization_agent import StorageOptimizationAgent
    from src.models.pv_model import generate_pv_profile
    from src.utils.config import DeferrableLoadConfig

    s = _sess()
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
    _audit_safe(str(getattr(request.state, "user", "session")), "microgrid_simulate", {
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


@app.post("/api/sizing/run", dependencies=[Depends(require_permission("trigger_solve"))])
def sizing_run(req: SizingRunReq, request: Request):
    from src.engine.asset_sizing import FinancialParams, run_asset_sizing

    if not (1 <= len(req.power_mw_grid) <= 6) or not (1 <= len(req.duration_hours_grid) <= 5):
        raise HTTPException(422, "功率网格限 1~6 项，时长网格限 1~5 项")
    s = _sess()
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
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    _audit_safe(str(getattr(request.state, "user", "session")), "sizing_run", {
        "candidates": len(rep.candidates),
        "best_mw": rep.best.power_mw if rep.best else None,
        "best_npv": rep.best.npv_yuan if rep.best else None,
    })
    return {"ok": True, **rep.to_dict()}


class BillingReconcileReq(BaseModel):
    month: Optional[str] = None
    demand_mode: Optional[Literal["none", "capacity", "contract", "actual"]] = None
    optimize_demand: bool = False
    dr_subsidy_yuan: float = Field(default=0.0, ge=0.0)
    dr_penalty_yuan: float = Field(default=0.0, ge=0.0)
    hvac_cost_yuan: float = Field(default=0.0, ge=0.0)


def _resolve_month_df(df: pd.DataFrame, month: Optional[str]) -> tuple[str, pd.DataFrame]:
    ts = pd.to_datetime(df["timestamp"])
    target = (month or ts.dt.strftime("%Y-%m").iloc[0]).strip()
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", target):
        raise HTTPException(422, f"month 须为 YYYY-MM 格式，收到 {target!r}")
    sub = df[ts.dt.strftime("%Y-%m") == target]
    if sub.empty:
        raise HTTPException(404, f"数据集不含月份 {target}")
    return target, sub.copy()


@app.post("/api/billing/reconcile", dependencies=[Depends(require_permission("read_dashboard"))])
def billing_reconcile(req: BillingReconcileReq):
    from src.engine.billing_reconciler import reconcile_month_bill

    s = _sess()
    with s.lock:
        df = s.df.copy()
        p = dict(s.params)
    month, sub = _resolve_month_df(df, req.month)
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
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"ok": True, **rep.to_dict()}


@app.get("/api/export/bill", dependencies=[Depends(require_permission("export_report"))])
def export_bill(
    month: Optional[str] = None,
    demand_mode: Optional[Literal["none", "capacity", "contract", "actual"]] = None,
    optimize_demand: bool = False,
):
    from src.engine.billing_reconciler import export_bill_excel, reconcile_month_bill

    s = _sess()
    with s.lock:
        df = s.df.copy()
        p = dict(s.params)
    target, sub = _resolve_month_df(df, month)
    cfg = replace(
        CONFIG,
        battery=replace(
            CONFIG.battery,
            soc_min=p["soc_min"] / 100.0,
            soc_max=p["soc_max"] / 100.0,
            rated_power_kw=p["rated_power"],
        ),
        demand=replace(CONFIG.demand, mode=demand_mode or CONFIG.demand.mode, optimize_demand_charge=optimize_demand),
    )
    rep = reconcile_month_bill(sub, month=target, cfg=cfg, optimize_demand=optimize_demand)
    xlsx = export_bill_excel(rep)
    return Response(
        content=xlsx,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="tideshift-bill-{target}.xlsx"'},
    )


# ================= v3.2 收益叠加与碳感知 Pareto =================
class MarketStackReq(BaseModel):
    date: Optional[str] = None
    reg_base: float = Field(default=0.12, ge=0.0, le=5.0)
    up_base: float = Field(default=0.06, ge=0.0, le=5.0)
    down_base: float = Field(default=0.04, ge=0.0, le=5.0)
    reserve_duration_h: float = Field(default=0.5, gt=0.0, le=4.0)
    enable_carbon: bool = False
    carbon_price_yuan_per_kg: float = Field(default=0.5, ge=0.0, le=50.0)


@app.post("/api/market/stack", dependencies=[Depends(require_permission("trigger_solve"))])
def market_stack(req: MarketStackReq, request: Request):
    from src.agents.storage_optimization_agent import StorageOptimizationAgent
    from src.models.market_profiles import generate_ancillary_prices, generate_carbon_intensity_profile

    s = _sess()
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
    _audit_safe(str(getattr(request.state, "user", "session")), "market_stack", {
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


class CarbonParetoReq(BaseModel):
    date: Optional[str] = None
    lambdas: list[float] = Field(default_factory=lambda: [0.0, 0.2, 0.5, 1.0, 2.0, 5.0])


@app.post("/api/carbon/pareto", dependencies=[Depends(require_permission("trigger_solve"))])
def carbon_pareto(req: CarbonParetoReq):
    from src.agents.storage_optimization_agent import StorageOptimizationAgent, compute_carbon_pareto
    from src.models.market_profiles import generate_carbon_intensity_profile

    if not (2 <= len(req.lambdas) <= 10):
        raise HTTPException(422, "lambdas 长度须在 2~10 之间")
    s = _sess()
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


# ================= v3.3 多站点资产与 VPP FlexEnvelope 聚合 =================
class SiteRegisterReq(BaseModel):
    site_id: str = Field(..., min_length=1, max_length=64)
    name: str = Field(..., min_length=1, max_length=128)
    config: dict = Field(default_factory=dict)


@app.get("/api/sites", dependencies=[Depends(require_permission("read_dashboard"))])
def list_sites_api():
    return {"ok": True, "sites": _get_ts_store().list_sites()}


@app.post("/api/sites", dependencies=[Depends(require_permission("update_params"))])
def register_site_api(req: SiteRegisterReq, request: Request):
    _get_ts_store().register_site(req.site_id, req.name, config=req.config)
    _audit_safe(str(getattr(request.state, "user", "session")), "register_site", {"site_id": req.site_id})
    return {"ok": True, "site_id": req.site_id}


class VPPSiteItem(BaseModel):
    site_id: str
    rated_power_kw: float = Field(default=1000.0, gt=0.0)
    rated_capacity_kwh: float = Field(default=2000.0, gt=0.0)
    soc: float = Field(default=0.5, ge=0.0, le=1.0)
    temp_c: float = 30.0
    cell_v_diff_mv: float = 20.0
    rack_fault_bitmap: int = 0
    marginal_deg_cost_yuan_per_kwh: float = 0.25


class VPPDispatchReq(BaseModel):
    target_kw: float
    sites: list[VPPSiteItem]
    dt_hours: float = Field(default=0.25, gt=0.0, le=4.0)


@app.post("/api/vpp/dispatch", dependencies=[Depends(require_permission("trigger_solve"))])
def vpp_dispatch_api(req: VPPDispatchReq):
    from dataclasses import asdict

    from src.engine.vpp_aggregator import SiteState, dispatch_vpp_target

    if not req.sites:
        raise HTTPException(422, "sites 不能为空")
    states = [SiteState(**s.model_dump()) for s in req.sites]
    res = dispatch_vpp_target(states, req.target_kw, dt_hours=req.dt_hours)
    return {"ok": True, **asdict(res)}


# 静态前端
# 显式白名单静态文件扩展名——此前整个 web 目录无条件挂载，一旦部署时
# 误将 config/、.solve_cache/ 等敏感目录放入 web/，任意文件可被 GET 拉取。
# 现在非白名单扩展名一律 403（配合 lifespan 启动扫描告警，默认安全）。
_STATIC_ALLOWED_EXT = {".html", ".css", ".js", ".map", ".svg", ".png", ".jpg", ".ico",
                       ".woff", ".woff2", ".ttf", ".txt", ".md"}


class _GuardedStaticFiles(StaticFiles):
    """非白名单扩展名 403 + HTML 入口协商缓存。

    为什么 HTML 要 no-cache：index.html 里挂着 ?v=<version> 缓存位
    （tests/test_web_assets.py 钉住它必须等于 __version__），而 StaticFiles 默认
    只发 ETag/Last-Modified、不发 Cache-Control ⇒ 浏览器走启发式缓存。后果是
    "版本号进了，用户拿到的还是旧的 index.html，于是继续请求旧的 ?v"，整条缓存位
    机制形同不存在。真实踩过两次：新增页面后侧栏导航项不出现、改布局后页面没变，
    两次都表现为"代码对了但用户看不见"。
    no-cache 不是 no-store：文件仍留在磁盘缓存，只是每次带 If-None-Match 问一次，
    未变更时 304 只回头部（starlette 0.52 的 staticfiles 已实现该分支）。
    css/js 不给 no-cache —— 它们靠 ?v 换 URL 失效，正是要被缓存的那部分。
    """

    async def get_response(self, path: str, scope):
        ext = os.path.splitext(path)[1].lower()
        if ext and ext not in _STATIC_ALLOWED_EXT:
            return JSONResponse({"detail": "Forbidden"}, status_code=403)
        response = await super().get_response(path, scope)
        if "text/html" in response.headers.get("content-type", ""):
            response.headers["Cache-Control"] = "no-cache"
        return response


# 静态资源根 = 项目根下的 web/（backend/server.py → parents[1] = 项目根）
_WEB_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web")
app.mount("/", _GuardedStaticFiles(directory=_WEB_DIR, html=True), name="web")


def main() -> None:
    """启动开发服务器（`python backend/server.py` 与 `tideshift` 命令的共同入口）。

    抽成函数的理由：原先这段只在 `if __name__ == "__main__"` 里，于是
    pyproject.toml 的 `[project.scripts]` 指不到任何可调用对象，
    `pip install -e .` 装出来的命令行入口必然是坏的。抽出来后两条路径同一份代码。
    """
    import uvicorn
    # host/port/日志级别改环境变量覆盖，公网部署不再必须改代码
    _host = os.getenv("ENERGY_HOST", "127.0.0.1")
    _port = int(os.getenv("ENERGY_PORT", "8800"))
    _log_level = os.getenv("ENERGY_LOG_LEVEL", "info")
    log.info(f"储能调度系统 Web · http://{_host}:{_port}")
    uvicorn.run(app, host=_host, port=_port, log_level=_log_level)


if __name__ == "__main__":
    main()
