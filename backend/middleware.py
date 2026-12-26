"""认证安全常量、登录防爆破限流、ASGI 请求体限制与 RBAC 权限依赖。"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Optional
from urllib.parse import urlparse

from src.utils.config import active_config
from src.utils.logger import get_logger

_log = get_logger("server")

# /api/* 统一 JWT 认证（静态资源与登录、系统信息、存活/就绪探针豁免）
_AUTH_EXEMPT = {"/api/auth/login", "/api/system-info", "/api/healthz", "/api/readyz"}
_CSRF_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _normalize_netloc(scheme: str, netloc: str) -> str:
    n = (netloc or "").strip().lower()
    if scheme == "http" and n.endswith(":80"):
        return n[:-3]
    if scheme == "https" and n.endswith(":443"):
        return n[:-4]
    return n


def is_same_origin_request(request) -> bool:
    """校验 Cookie 写请求的 Origin / Referer 是否与当前 Host 同源（防 CSRF）。"""
    host = (request.headers.get("host") or "").strip().lower()
    if not host:
        return False
    origin = (request.headers.get("origin") or "").strip()
    if origin:
        if origin.lower() == "null":
            return False
        parsed = urlparse(origin)
        if not parsed.scheme or not parsed.netloc:
            return False
        return _normalize_netloc(parsed.scheme.lower(), parsed.netloc) == _normalize_netloc(
            parsed.scheme.lower(), host
        )
    referer = (request.headers.get("referer") or "").strip()
    if referer:
        parsed = urlparse(referer)
        if not parsed.scheme or not parsed.netloc:
            return False
        return _normalize_netloc(parsed.scheme.lower(), parsed.netloc) == _normalize_netloc(
            parsed.scheme.lower(), host
        )
    return False


def is_csrf_allowed_request(request) -> bool:
    """Cookie 写请求 CSRF 边界：有 Origin/Referer 必严校同源；无二者仅放行 TideShift 显式头。"""
    origin = (request.headers.get("origin") or "").strip()
    referer = (request.headers.get("referer") or "").strip()
    if origin or referer:
        return is_same_origin_request(request)
    return (request.headers.get("x-requested-with") or "").strip() == "TideShift"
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
_STATE_STORE_CACHE = None
_STATE_STORE_INIT_DONE = False


def _get_external_login_store():
    """仅当配置 REDIS_URL 时启用共享 StateStore，否则返回 None 走本机加固内存表。"""
    global _STATE_STORE_CACHE, _STATE_STORE_INIT_DONE
    if _STATE_STORE_INIT_DONE:
        return _STATE_STORE_CACHE
    _STATE_STORE_INIT_DONE = True
    if not os.getenv("REDIS_URL", "").strip():
        return None
    try:
        from src.services.state_store import build_state_store
        _STATE_STORE_CACHE = build_state_store()
    except Exception as exc:
        _log.warning("REDIS_URL 初始化失败，登录限流降级为进程内加固表：%s", exc)
        _STATE_STORE_CACHE = None
    return _STATE_STORE_CACHE


def _login_gate_key(ip: str, username: str) -> str:
    return f"{ip}|{username}"


def _login_rate_limited(key: str) -> Optional[int]:
    """返回剩余锁定秒数；未锁定返回 None。"""
    ext = _get_external_login_store()
    if ext is not None:
        try:
            raw_until = ext.get(f"login:lock:{key}")
            if raw_until is not None:
                until_f = float(raw_until)
                if time.time() < until_f:
                    return int(until_f - time.time()) + 1
            return None
        except Exception as exc:
            _log.warning("外部 StateStore 读取登录锁失败，回退进程内表：%s", exc)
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
    """把两个字典压回常规上限内——**只淘汰已过期的条目，绝不淘汰生效中的锁定**。"""
    for d in (_LOGIN_FAILS, _LOGIN_LOCKED_UNTIL):
        while len(d) > _LOGIN_MAX_ENTRIES:
            victim = next((k for k in d if _login_entry_evictable(k, now)), None)
            if victim is None:
                break  # 全是生效中的锁定：不淘汰（内存由硬上限 + 拒新 key 兜底）
            d.pop(victim, None)


def _login_record_fail(key: str):
    ext = _get_external_login_store()
    if ext is not None:
        try:
            fails = ext.incr_with_window(f"login:fail:{key}", window_s=_LOGIN_MAX_LOCK_S)
            if fails >= _LOGIN_MAX_FAILS:
                lock_s = min(_LOGIN_BASE_LOCK_S * (2 ** (fails - _LOGIN_MAX_FAILS)), _LOGIN_MAX_LOCK_S)
                ext.set(f"login:lock:{key}", str(time.time() + lock_s), ttl_s=lock_s)
                _log.warning("登录失败过多，已锁定 %ss（共享存储）：ip/账号=%s（第 %d 次失败）", lock_s, key, fails)
            return
        except Exception as exc:
            _log.warning("外部 StateStore 写入登录失败记录异常，回退进程内表：%s", exc)
    with _LOGIN_LOCK:
        now = time.time()
        _login_prune_over_cap(now)  # 先腾出已过期的位置
        if key not in _LOGIN_FAILS and len(_LOGIN_FAILS) >= _LOGIN_HARD_MAX_ENTRIES:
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
    ext = _get_external_login_store()
    if ext is not None:
        try:
            ext.delete(f"login:fail:{key}")
            ext.delete(f"login:lock:{key}")
        except Exception as exc:
            _log.warning("外部 StateStore 清理登录锁异常：%s", exc)
    with _LOGIN_LOCK:
        _LOGIN_FAILS.pop(key, None)
        _LOGIN_FAIL_STAMPS.pop(key, None)
        _LOGIN_LOCKED_UNTIL.pop(key, None)


def _user_must_change(username: str) -> bool:
    """占位移除，实际定义位于 server.py。"""
    raise NotImplementedError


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
            {
                "name": period["name"],
                "cls": period["cls"],
                "hours": period["hours"],
                "price": getattr(pr, period["price_field"]),
                # 窗口与生效月份一并下发：前端下载模板时要按同一张日历算价，
                # 自己内联一份时段判断等于抄第五套口径（此前 app.js 就是如此）。
                "range": [list(w) for w in period["range"]],
                "months": list(m) if (m := period.get("months")) else None,
            }
            for period in PRICE_PERIODS
        ],
    }


