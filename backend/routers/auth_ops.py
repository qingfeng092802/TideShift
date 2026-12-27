"""路由模块：auth_ops（通过 build_router(srv) 延迟绑定服务上下文，保持零循环依赖）。"""
import sys
from typing import Any, Literal

import auth as auth_mod
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from src import __version__
from src.utils import trace
from src.utils.logger import get_logger

_log = get_logger("server")


# ---------------- 认证 ----------------
class LoginReq(BaseModel):
    username: str
    password: str


class ChangePwdReq(BaseModel):
    old_password: str
    new_password: str


class UpsertUserReq(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=8, max_length=128)
    role: Literal["viewer", "operator", "admin"] = "viewer"
    must_change: bool = False



def build_router(srv: Any) -> APIRouter:
    router = APIRouter()

    @router.post("/api/auth/login")
    def auth_login(req: LoginReq, request: Request):
        # IP+账号维度限流与指数退避锁定
        ip = request.client.host if request.client else "unknown"
        gate_key = srv._login_gate_key(ip, req.username[:64])
        remaining = srv._login_rate_limited(gate_key)
        if remaining is not None:
            _log.warning("登录被限流：ip=%s 账号=%s（剩余 %ss）", ip, req.username[:32], remaining)
            return JSONResponse(
                {"ok": False, "detail": f"尝试过于频繁，请 {remaining} 秒后重试"},
                status_code=429, headers={"Retry-After": str(remaining)})
        if not srv._AUTH_SEM.acquire(timeout=2.0):
            return JSONResponse({"ok": False, "detail": "登录服务繁忙，请稍后重试"},
                                status_code=429, headers={"Retry-After": "2"})
        try:
            verified = srv.AUTH.verify(req.username, req.password)
        finally:
            srv._AUTH_SEM.release()
        if not verified:
            srv._login_record_fail(gate_key)
            return JSONResponse({"ok": False, "detail": "用户名或密码错误"}, status_code=401)
        srv._login_record_success(gate_key)
        role = srv.AUTH.role_of(req.username) or "viewer"
        # token 绑定 User-Agent 指纹与 token_version（登出/改密/删改账户后立即失效）
        token = srv.auth_mod.jwt_encode({
            "sub": req.username,
            "role": role,
            "tv": srv.AUTH.token_version_of(req.username) or 1,
            "ua_fp": srv.auth_mod.ua_fingerprint(request.headers.get("user-agent", "")),
        })
        auth_mode = (request.headers.get("x-auth-mode") or "").strip().lower()
        body = {
            "ok": True,
            "expires_in": 12 * 3600,
            "must_change": srv._user_must_change(req.username),
            "username": req.username,
            "role": role,
        }
        if auth_mode != "cookie":
            body["token"] = token
        resp = JSONResponse(body)
        resp.set_cookie(
            key=srv.auth_mod.SESSION_COOKIE_NAME,
            value=token,
            max_age=12 * 3600,
            httponly=True,
            samesite="lax",
            secure=srv.auth_mod.cookie_secure_from_env(),
            path="/",
        )
        return resp


    @router.post("/api/auth/logout")
    def auth_logout(request: Request):
        """主动登出：递增当前用户 token_version 并清理会话 Cookie。"""
        target_user = str(getattr(request.state, "user", "") or srv.AUTH.username)
        srv.AUTH.bump_token_version(target_user)
        resp = JSONResponse({"ok": True, "msg": "已退出登录"})
        resp.delete_cookie(
            key=srv.auth_mod.SESSION_COOKIE_NAME,
            path="/",
            samesite="lax",
            httponly=True,
            secure=srv.auth_mod.cookie_secure_from_env(),
        )
        return resp


    @router.post("/api/auth/change-password")
    def auth_change_password(req: ChangePwdReq, request: Request):
        target_user = str(getattr(request.state, "user", "") or srv.AUTH.username)
        if not srv._AUTH_SEM.acquire(timeout=2.0):
            raise HTTPException(429, "认证服务繁忙，请稍后重试")
        try:
            verified = srv.AUTH.verify(target_user, req.old_password)
        finally:
            srv._AUTH_SEM.release()
        if not verified:
            raise HTTPException(400, "原口令错误")
        if len(req.new_password) < 8:
            raise HTTPException(400, "新口令至少 8 位")
        try:
            srv.AUTH.set_password(req.new_password, username=target_user)
        except auth_mod.AuthModeError as e:
            # env 模式下口令由环境变量托管，应用内改密无意义——给出可执行的改法而不是 500
            # from e：保留原始异常链，排障时能看到是"哪种认证模式不支持改密"。
            raise HTTPException(400, str(e)) from e
        except Exception as e:
            _log.error("修改口令失败: %s", e, exc_info=True)
            raise HTTPException(500, srv.errors_mod.public_error_message(e, "修改口令失败，请查看服务端日志")) from e
        return {"ok": True, "msg": "口令已更新，请使用新口令重新登录"}


    @router.get("/api/auth/users", dependencies=[Depends(srv.require_permission("manage_users"))])
    def auth_list_users():
        return {
            "ok": True,
            "mode": srv.AUTH.mode,
            "users": srv.AUTH.list_users(),
        }


    @router.post("/api/auth/users", dependencies=[Depends(srv.require_permission("manage_users"))])
    def auth_upsert_user(req: UpsertUserReq, request: Request):
        try:
            user = srv.AUTH.upsert_user(req.username, req.password, req.role, must_change=req.must_change)
        except (srv.auth_mod.AuthModeError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        srv._audit_safe(str(getattr(request.state, "user", "admin")), "upsert_user", {
            "target_user": user["username"], "role": user["role"],
        })
        return {"ok": True, "user": user}


    @router.delete("/api/auth/users/{username}", dependencies=[Depends(srv.require_permission("manage_users"))])
    def auth_delete_user(username: str, request: Request):
        try:
            deleted = srv.AUTH.delete_user(username)
        except (srv.auth_mod.AuthModeError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        if not deleted:
            raise HTTPException(404, f"用户不存在：{username}")
        srv._audit_safe(str(getattr(request.state, "user", "admin")), "delete_user", {"target_user": username})
        return {"ok": True, "deleted": username}


    @router.get("/api/traces", dependencies=[Depends(srv.require_permission("read_dashboard"))])
    def traces(limit: int = 20):
        """最近若干次运行的追溯摘要（只读、进程内环形）。

        连 `meta` 一起返回：追溯页要按当前脱敏级别解释"为什么这里看不到问题原文"，
        级别与环形容量都由环境变量决定，不能在前端另写一份默认值。
        """
        return {"runs": trace.recent(max(1, min(int(limit or 20), 64))),
                "meta": trace.status()}


    @router.get("/api/traces/{run_id}", dependencies=[Depends(srv.require_permission("read_dashboard"))])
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


    @router.get("/api/system-info")
    def system_info():
        try:
            from importlib.metadata import version as pv
            lg_ver = pv("langgraph")
        except Exception:
            lg_ver = "N/A"
        return {"version": __version__, "py": f"{sys.version_info.major}.{sys.version_info.minor}", "langgraph": lg_ver}


    @router.get("/api/healthz")
    def healthz():
        return {"ok": True, "version": __version__}


    @router.get("/api/readyz")
    def readyz():
        try:
            ok, audit_count = srv._get_ts_store().verify_audit_chain()
            df, _ = srv._shared_base_data()
            ready = bool(ok and len(df) > 0)
            return JSONResponse(
                {"ok": ready, "version": __version__, "audit_chain_ok": ok, "audit_count": audit_count},
                status_code=200 if ready else 503,
            )
        except Exception as exc:
            _log.warning("readyz 检查失败: %s", exc)
            return JSONResponse(
                {
                    "ok": False,
                    "version": __version__,
                    "error": srv.errors_mod.public_error_message(exc, "服务尚未就绪"),
                },
                status_code=503,
            )



    return router
