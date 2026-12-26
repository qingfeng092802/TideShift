"""全局有界线程池、AppState 会话容器与求解阶段单一事实来源。"""
from __future__ import annotations

import contextvars
import hashlib
import json
import os
import tempfile
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Optional

import numpy as np
import pandas as pd
from schemas import ParamsReq

from src.data import upload_adapter as _upload_adapter
from src.data.data_loader import load_load_data
from src.services import model_config_service
from src.utils.config import CONFIG, SystemConfig
from src.utils.logger import get_logger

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


def _user_config_path(sub: str = "") -> str:
    """按 ENERGY_CONFIG_DIR 与用户 sub 隔离参数持久化路径（admin/空 sub 沿用 user_config.json）。"""
    override = (os.environ.get("ENERGY_CONFIG_DIR") or "").strip()
    cfg_dir = override if override else os.path.join(ROOT, "config")
    if not sub or sub == "admin":
        return os.path.join(cfg_dir, "user_config.json")
    h = hashlib.sha256(sub.encode("utf-8")).hexdigest()[:12]
    return os.path.join(cfg_dir, f"user_config_{h}.json")


def _save_persisted_user_config(cfg: dict, sub: str = "") -> str:
    """使用同目录临时文件 + os.replace() 原子写入用户参数配置。"""
    path = _user_config_path(sub)
    cfg_dir = os.path.dirname(os.path.abspath(path))
    os.makedirs(cfg_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".user_config.", suffix=".tmp", dir=cfg_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
    return path


def _load_persisted_user_config(sub: str = "") -> dict:
    """加载并校验持久化用户配置（按 ENERGY_CONFIG_DIR 与 sub 隔离）。"""
    path = _user_config_path(sub)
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
        self._base_df: pd.DataFrame = pd.DataFrame()
        self.custom_data: Optional[pd.DataFrame] = None
        self._custom_fp: Optional[str] = None
        self._weekday_profile_cache: Optional[tuple[str, dict]] = None
        self.selected_date = ""
        self.manual_dr_signals: list = []
        # --- 求解结果与竞态世代号 ---
        self.solve_epoch: int = 0
        self.solve_cfg: Optional[SystemConfig] = None
        self.coordinator: Any = None
        self.report: Any = None
        self.baseline: Any = None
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
        self._progress_lock = threading.Lock()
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

    def update_progress(self, **kwargs):
        with self._progress_lock:
            self.progress.update(kwargs)

    def get_progress_snapshot(self) -> dict:
        with self._progress_lock:
            out = dict(self.progress)
        out["solved"] = self.viz is not None
        out.pop("trace", None)
        return out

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
                oldest = min(_SESSION_STAMPS, key=lambda k: float(_SESSION_STAMPS[k]))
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




def _apply_persisted_user_config(s: AppState) -> None:
    saved = _load_persisted_user_config(s.user_sub)
    if saved:
        with s.lock:
            s.params.update(saved)


_apply_persisted_user_config(_DEFAULT_SESSION)
