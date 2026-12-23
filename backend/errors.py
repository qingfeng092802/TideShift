"""统一脱敏异常处理与错误载荷构造。"""
import os
import traceback


class DomainValidationError(ValueError):
    """可安全展示给前端用户的业务校验异常。"""


def debug_enabled() -> bool:
    """仅当显式开启 ENERGY_DEBUG=1 时才允许向客户端返回详细堆栈/内部错误。"""
    return os.environ.get("ENERGY_DEBUG") == "1"


def public_error_message(exc: Exception, fallback: str = "服务内部错误，请查看服务端日志") -> str:
    """将异常映射为可对外展示的安全文案，默认屏蔽内部异常细节。"""
    if isinstance(exc, DomainValidationError):
        return str(exc)
    if debug_enabled():
        return f"{type(exc).__name__}: {exc}"
    return fallback


def solve_error_payload(exc: Exception) -> dict:
    """构造写入 Session.progress 的求解失败状态（默认不含 traceback）。"""
    payload = {
        "running": False,
        "done": True,
        "error_code": "SOLVE_FAILED",
        "error": public_error_message(exc, "求解失败，请检查参数或查看服务端日志"),
    }
    if debug_enabled():
        payload["trace"] = traceback.format_exc()[-1500:]
    return payload
