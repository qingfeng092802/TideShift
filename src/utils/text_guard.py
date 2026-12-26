# -*- coding: utf-8 -*-
"""AI 文本输出净化与确定性符号反转校验器（纯标准库，零外部依赖）。"""
from __future__ import annotations

import html
import re

_HTML_DOC_RE = re.compile(r"<!doctype\b|<html\b|<head\b|<body\b|<script\b|<style\b", re.IGNORECASE)
_DROP_BLOCK_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")

_DEC_WORDS = ("降低", "下降", "减少", "缩减", "削减")
_SAV_WORDS = ("节省", "节约")
_INC_WORDS = ("上升", "增长", "增加", "提高")
_UNITS = r"(?:%|万元|元|kWh|MWh|kW|MW)"

_SIGN_RE = re.compile(
    rf"(?P<verb>{'|'.join(_DEC_WORDS + _SAV_WORDS + _INC_WORDS)})\s*[-−]\s*(?P<num>\d+(?:\.\d+)?)\s*(?P<unit>{_UNITS})"
)


def strip_html_tags(text: str, *, max_len: int = 300) -> str:
    """剥离 HTML/脚本标签并压缩空白，限制最大长度。"""
    cleaned = _DROP_BLOCK_RE.sub(" ", str(text or ""))
    cleaned = _TAG_RE.sub(" ", cleaned)
    cleaned = html.unescape(cleaned)
    cleaned = _WS_RE.sub(" ", cleaned).strip()
    if max_len > 0 and len(cleaned) > max_len:
        return cleaned[:max_len].rstrip() + "..."
    return cleaned


def sanitize_error_reply(
    err: Exception,
    *,
    fallback: str = "对话服务暂时异常，请稍后重试（详情已记录至服务端日志）。",
    max_len: int = 160,
) -> str:
    """将未捕获异常转换为安全中文提示，避免透传 HTML 错误页、路径或堆栈。"""
    del err
    return strip_html_tags(fallback, max_len=max_len) or "对话服务暂时异常，请稍后重试。"


def _replace_sign_contradiction(match: re.Match[str]) -> str:
    verb = match.group("verb")
    num = match.group("num")
    unit = match.group("unit")
    sep = "" if unit == "%" else " "
    if verb in _SAV_WORDS:
        new_verb = "增加支出" if unit in ("元", "万元") else "增加"
    elif verb in _DEC_WORDS:
        new_verb = "上升" if verb in ("降低", "下降") else "增加"
    else:
        new_verb = "下降" if unit == "%" else "减少"
    return f"{new_verb} {num}{sep}{unit}"


def fix_sign_contradictions(text: str) -> str:
    """修正“降低 -216.8%”“节省 -50 元”等负号与趋势词矛盾表述。"""
    if not text:
        return ""
    return _SIGN_RE.sub(_replace_sign_contradiction, text)


def guard_ai_output(text: str, *, max_html_stripped_len: int = 2000) -> str:
    """AI 回复出口护栏：拦截完整 HTML/脚本块并修正确定性符号反转。"""
    out = str(text or "")
    if _HTML_DOC_RE.search(out):
        out = strip_html_tags(out, max_len=max_html_stripped_len)
    return fix_sign_contradictions(out)
