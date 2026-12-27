"""
FastAPI 后端主入口与兼容层（已按业务域拆解至 state / solve_service / middleware / routers）。

运行:
    python backend/server.py   # http://127.0.0.1:8800
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # 项目根
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))                  # backend/

import math
import threading
import time
from contextlib import asynccontextmanager
from typing import Any

import auth as auth_mod
import errors as errors_mod
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from middleware import (
    _AUTH_EXEMPT,
    _CSRF_METHODS,
    _DOCS_CSP,
    _DOCS_PATHS,
    _LOGIN_BASE_LOCK_S,
    _LOGIN_FAIL_STAMPS,
    _LOGIN_FAILS,
    _LOGIN_HARD_MAX_ENTRIES,
    _LOGIN_LOCK,
    _LOGIN_LOCKED_UNTIL,
    _LOGIN_MAX_ENTRIES,
    _LOGIN_MAX_FAILS,
    _LOGIN_MAX_LOCK_S,
    _MUST_CHANGE_ALLOW,
    _SECURITY_HEADERS,
    BodySizeLimitMiddleware,
    _engine_config,
    _login_gate_key,
    _login_rate_limited,
    _login_record_fail,
    _login_record_success,
    _login_sweeper_loop,
    is_csrf_allowed_request,
)
from routers import auth_ops, data, dr_chat, edge_plans, engine_core, engine_market, pages, schedule_override
from routers.engine_market import _resolve_month_df
from schemas import ParamsReq
from solve_service import (
    _active_manual_dr_for_date,
    _cache_key_payload,
    _CachedCoordinator,
    _cap_solved_keys,
    _compute_pure_econ,
    _do_solve,
    _load_disk,
    _on_stage,
    _save_disk,
    cache_available,
    current_cache_key,
    demand_block,
    dr_windows,
    ensure_solved,
    hours_of,
    report_dict,
    set_persist_hooks,
    start_solve,
    viz_series,
)
from state import (
    _AUTH_SEM,
    _CURRENT_SESSION,
    _DEFAULT_SESSION,
    _SESSION_MAX,
    _SESSION_STAMPS,
    _SESSION_TTL_S,
    _SESSIONS,
    _SESSIONS_LOCK,
    _SOLVE_POOL,
    _SOLVE_WORKERS,
    _USER_CONFIG_KEYS,
    MODEL_CALIBER_VERSION,
    PRICE_RULE_VERSION,
    ROOT,
    SOLVE_STAGES,
    STAGE_MAP,
    AppState,
    _all_sessions,
    _apply_persisted_user_config,
    _data_fingerprint,
    _default_params,
    _get_or_create_session,
    _load_persisted_user_config,
    _provider_config_path_for,
    _save_persisted_user_config,
    _sess,
    _shared_base_data,
    _user_config_path,
    adapt_uploaded_data,
)

from src.agents.chat_agent import create_agent
from src.utils.logger import get_logger

_SSE_IDLE_S = 2.0

__all__ = [
    "AUTH",
    "AppState",
    "BodySizeLimitMiddleware",
    "MODEL_CALIBER_VERSION",
    "PRICE_RULE_VERSION",
    "ParamsReq",
    "ROOT",
    "SOLVE_STAGES",
    "STAGE_MAP",
    "_AUTH_EXEMPT",
    "_AUTH_SEM",
    "_CURRENT_SESSION",
    "_CachedCoordinator",
    "_DEFAULT_SESSION",
    "_DOCS_CSP",
    "_DOCS_PATHS",
    "_LOGIN_BASE_LOCK_S",
    "_LOGIN_FAILS",
    "_LOGIN_FAIL_STAMPS",
    "_LOGIN_HARD_MAX_ENTRIES",
    "_LOGIN_LOCK",
    "_LOGIN_LOCKED_UNTIL",
    "_LOGIN_MAX_ENTRIES",
    "_LOGIN_MAX_FAILS",
    "_LOGIN_MAX_LOCK_S",
    "_MUST_CHANGE_ALLOW",
    "_SECURITY_HEADERS",
    "_SESSIONS",
    "_SESSIONS_LOCK",
    "_SESSION_MAX",
    "_SESSION_STAMPS",
    "_SESSION_TTL_S",
    "_SOLVE_POOL",
    "_SOLVE_WORKERS",
    "_SSE_IDLE_S",
    "_TS_STORE_INSTANCE",
    "_USER_CONFIG_KEYS",
    "_active_manual_dr_for_date",
    "_all_sessions",
    "_apply_persisted_user_config",
    "_audit_safe",
    "_cache_key_payload",
    "_cap_solved_keys",
    "_compute_pure_econ",
    "_data_fingerprint",
    "_default_params",
    "_do_solve",
    "_engine_config",
    "_get_or_create_session",
    "_get_ts_store",
    "_load_disk",
    "_load_persisted_user_config",
    "_login_gate_key",
    "_login_rate_limited",
    "_login_record_fail",
    "_login_record_success",
    "_login_sweeper_loop",
    "_on_stage",
    "_persist_site_day",
    "_provider_config_path_for",
    "_resolve_month_df",
    "_save_disk",
    "_save_persisted_user_config",
    "_sess",
    "_shared_base_data",
    "_user_config_path",
    "_user_must_change",
    "adapt_uploaded_data",
    "app",
    "auth_mod",
    "cache_available",
    "create_agent",
    "current_cache_key",
    "demand_block",
    "dr_windows",
    "ensure_solved",
    "errors_mod",
    "hours_of",
    "main",
    "report_dict",
    "require_permission",
    "start_solve",
    "time",
    "viz_series",
]

log = get_logger(__name__)
_log = get_logger("server")

# 可由测试置 None 以重置的时序库单例
_TS_STORE_LOCK = threading.Lock()
_TS_STORE_INSTANCE: Any = None


def _get_ts_store():
    """惰性创建/复用时序审计存储（保留在 server 兼容层以便测试 reset 单例）。"""
    global _TS_STORE_INSTANCE
    from src.data.ts_store import TSStore

    db_path = (os.getenv("ENERGY_TS_DB_PATH") or "").strip()
    if not db_path:
        cfg_dir = (os.getenv("ENERGY_CONFIG_DIR") or "").strip()
        if cfg_dir:
            db_path = os.path.join(cfg_dir, "tideshift_ts.sqlite")
        else:
            db_path = os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                "config",
                "tideshift_ts.sqlite",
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


def _persist_site_day(
    *,
    site_id: str = "default",
    day_df,
    run_id: str,
    date: str,
    params: dict,
    report_summary: dict,
    source: str = "solve",
    belief_forecast=None,
    belief_entries=None,
    shadow_records=None,
) -> None:
    """单写主复用 TSStore（SQLite WAL）幂等落库站点、传感器、遥测、双时间轴与运行记录。

    纪律：实测值仅写入 meter_series，绝不向 beliefs 混写 source='meter' 行；
    预测信念保留真实 belief_time 与带 run_id 的 source 版本，防止覆盖历史版本。
    """
    import pandas as pd

    store = _get_ts_store()
    store.register_site(
        site_id,
        "默认储能站点" if site_id == "default" else site_id,
        config={
            "rated_power_kw": params.get("rated_power"),
            "soc_min": params.get("soc_min"),
            "soc_max": params.get("soc_max"),
        },
    )
    for kind, unit in (
        ("load_kw", "kW"),
        ("price_yuan_per_kwh", "yuan/kWh"),
        ("ambient_temp_c", "C"),
    ):
        store.register_sensor(f"{site_id}:{kind}", site_id, kind, unit, resolution_min=15)
    if day_df is not None and not day_df.empty:
        sorted_day = day_df.sort_values("timestamp")
        store.upsert_meter_df(site_id, sorted_day, source=source)
        ts_list = [pd.Timestamp(t).isoformat() for t in sorted_day["timestamp"]]
        if belief_entries:
            for et_iso, bt_iso, b_src, val in belief_entries:
                store.write_belief(f"{site_id}:load_kw", et_iso, bt_iso, float(val), source=b_src)
        elif belief_forecast is not None and ts_list:
            fc_source, fc_vals = belief_forecast
            versioned_src = fc_source if ":" in fc_source else f"{fc_source}:{run_id}"
            decision_bt = pd.Timestamp.now().isoformat()
            for ts_iso, val in zip(ts_list, fc_vals, strict=False):
                store.write_belief(f"{site_id}:load_kw", ts_iso, decision_bt, float(val), source=versioned_src)
    store.record_dispatch_run(
        run_id=run_id,
        site_id=site_id,
        date=date,
        caliber_version=MODEL_CALIBER_VERSION,
        params=dict(params),
        report=dict(report_summary),
    )
    if shadow_records:
        store.append_shadow_rows(run_id, shadow_records)


def _audit_safe(actor: str, action: str, detail: dict) -> None:
    try:
        _get_ts_store().append_audit(actor, action, detail)
    except Exception as exc:
        _log.warning("审计写入失败（不阻断主流程）: %s", exc)


set_persist_hooks(persist_site_day=_persist_site_day, audit_safe=_audit_safe, get_ts_store=_get_ts_store)


try:
    AUTH = auth_mod.AuthStore()
except auth_mod.AuthConfigError as _auth_cfg_err:
    print("=" * 62, file=sys.stderr)
    print("[启动失败] 认证配置不完整", file=sys.stderr)
    print("=" * 62, file=sys.stderr)
    print(str(_auth_cfg_err), file=sys.stderr)
    print("=" * 62, file=sys.stderr)
    raise SystemExit(2) from None


def _user_must_change(username: str) -> bool:
    """兼容单测把 AUTH.must_change monkeypatch 为无参 lambda 的写法。"""
    try:
        return bool(AUTH.must_change(username))
    except TypeError:
        return bool(AUTH.must_change())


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


@asynccontextmanager
async def lifespan(app: FastAPI):
    threading.Thread(target=_login_sweeper_loop, daemon=True, name="login-sweeper").start()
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


_ENABLE_DOCS = (os.getenv("ENERGY_ENABLE_DOCS") or "").strip().lower() in ("1", "true", "yes", "on")

app = FastAPI(
    title="储能调度系统 API",
    lifespan=lifespan,
    docs_url="/docs" if _ENABLE_DOCS else None,
    redoc_url="/redoc" if _ENABLE_DOCS else None,
    openapi_url="/openapi.json" if _ENABLE_DOCS else None,
)


def _json_safe(val: Any) -> Any:
    if isinstance(val, float) and not math.isfinite(val):
        return str(val)
    if isinstance(val, dict):
        return {k: _json_safe(v) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [_json_safe(v) for v in val]
    if isinstance(val, Exception):
        return str(val)
    return val


@app.exception_handler(RequestValidationError)
async def _safe_validation_error_handler(_request: Request, exc: RequestValidationError):
    return JSONResponse(status_code=422, content={"detail": _json_safe(exc.errors())})


@app.middleware("http")
async def _jwt_auth_middleware(request: Request, call_next):
    path = request.url.path
    _needs_auth = ((path.startswith("/api/") and path not in _AUTH_EXEMPT)
                   or (_ENABLE_DOCS and path in _DOCS_PATHS))
    if _needs_auth:
        edge_tok_cfg = (os.getenv("EDGE_PLAN_API_TOKEN") or "").strip()
        edge_tok_hdr = (request.headers.get("X-Edge-Token") or "").strip()
        if (
            path == "/api/edge/plans/latest"
            and edge_tok_cfg
            and edge_tok_hdr
            and auth_mod.hmac.compare_digest(edge_tok_hdr.encode("utf-8"), edge_tok_cfg.encode("utf-8"))
        ):
            request.state.user = "edge-machine"
            request.state.role = "edge"
            response = await call_next(request)
            for k, v in _SECURITY_HEADERS.items():
                response.headers.setdefault(k, v)
            return response
        raw = request.headers.get("Authorization") or ""
        if raw.startswith("Bearer "):
            token = raw[7:].strip()
            auth_source = "bearer"
        else:
            token = (request.cookies.get(auth_mod.SESSION_COOKIE_NAME) or "").strip()
            auth_source = "cookie" if token else ""
        payload = auth_mod.jwt_verify(token)
        if payload is None:
            return JSONResponse({"detail": "未登录或会话已过期，请重新登录"}, status_code=401)
        if (
            auth_source == "cookie"
            and request.method.upper() in _CSRF_METHODS
            and path != "/api/auth/login"
            and not is_csrf_allowed_request(request)
        ):
            return JSONResponse({"detail": "跨站请求被拦截（CSRF 校验失败）"}, status_code=403)
        fp = payload.get("ua_fp")
        if fp and fp != auth_mod.ua_fingerprint(request.headers.get("user-agent", "")):
            return JSONResponse({"detail": "登录环境已变化，请重新登录"}, status_code=401)
        sub = payload.get("sub", "")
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
            role = "admin"
        else:
            role = AUTH.role_of(sub)
        request.state.user = sub
        request.state.role = role
        _CURRENT_SESSION.set(_get_or_create_session(sub))
        if _user_must_change(sub) and path not in _MUST_CHANGE_ALLOW:
            return JSONResponse({"detail": "首次登录请先修改初始口令", "must_change": True},
                                status_code=403)
    response = await call_next(request)
    for k, v in _SECURITY_HEADERS.items():
        response.headers.setdefault(k, v)
    if _ENABLE_DOCS and path in _DOCS_PATHS:
        response.headers["Content-Security-Policy"] = _DOCS_CSP
    return response


app.add_middleware(BodySizeLimitMiddleware)

_self = sys.modules[__name__]
for _rmod in (pages, data, dr_chat, auth_ops, engine_core, engine_market, schedule_override, edge_plans):
    app.include_router(_rmod.build_router(_self))

_STATIC_ALLOWED_EXT = {
    ".html", ".css", ".js", ".map", ".svg", ".png", ".jpg", ".ico",
    ".woff", ".woff2", ".ttf", ".txt", ".md",
}


class _GuardedStaticFiles(StaticFiles):
    """非白名单扩展名 403 + HTML 入口协商缓存。"""

    async def get_response(self, path: str, scope):
        ext = os.path.splitext(path)[1].lower()
        if ext and ext not in _STATIC_ALLOWED_EXT:
            return JSONResponse({"detail": "Forbidden"}, status_code=403)
        response = await super().get_response(path, scope)
        if "text/html" in response.headers.get("content-type", ""):
            response.headers["Cache-Control"] = "no-cache"
        return response


_WEB_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web")
app.mount("/", _GuardedStaticFiles(directory=_WEB_DIR, html=True), name="web")


def main() -> None:
    """启动开发服务器（`python backend/server.py` 与 `tideshift` 命令的共同入口）。"""
    import uvicorn

    _host = os.getenv("ENERGY_HOST", "127.0.0.1")
    _port = int(os.getenv("ENERGY_PORT", "8800"))
    _log_level = os.getenv("ENERGY_LOG_LEVEL", "info")
    uvicorn.run(app, host=_host, port=_port, log_level=_log_level)


if __name__ == "__main__":
    main()
