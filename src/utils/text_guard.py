# -*- coding: utf-8 -*-
"""AI 文本输出净化与确定性符号反转校验器（纯标准库，零外部依赖）。"""
from __future__ import annotations

import html
import re

_HTML_DOC_RE = re.compile(r"<!doctype\b|<html\b|<head\b|<body\b|<script\b|<style\b", re.IGNORECASE)
_DANGEROUS_HTML_RE = re.compile(
    r"<\s*(?:img|svg|iframe|object|embed|link|meta|form|video|audio|a)\b[^>]*>|"
    r"\bon[a-z]+\s*=|"
    r"javascript\s*:",
    re.IGNORECASE,
)
_DROP_BLOCK_RE = re.compile(r"<(script|style|iframe|object)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_JS_SCHEME_RE = re.compile(r"javascript\s*:", re.IGNORECASE)
_TAG_RE = re.compile(r"<(?:[^\"'>]|\"[^\"]*\"|'[^']*')*>")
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
    """AI 回复出口护栏：迭代剥离 HTML/危险标签与协议并修正确定性符号反转。"""
    out = str(text or "")
    if _HTML_DOC_RE.search(out) or _DANGEROUS_HTML_RE.search(out):
        for _ in range(3):
            nxt = strip_html_tags(out, max_len=max_html_stripped_len)
            nxt = _JS_SCHEME_RE.sub("", nxt).strip()
            if nxt == out:
                break
            out = nxt
    return fix_sign_contradictions(out)


_POTENTIAL_TAG_START_RE = re.compile(r"^<(?:!|/?[a-zA-Z])")
_NESTED_PREFIX_RE = re.compile(r"^<[a-zA-Z!/<]*$")
_DROP_OPEN_TAG_RE = re.compile(r"^<\s*(script|style)\b", re.IGNORECASE)
_SELF_CLOSE_RE = re.compile(r"/\s*>$")


def _find_tag_bounds(buf: str) -> tuple[int, int]:
    """查找引号外闭合 '>' 位置与最后一个内层标签起始 '<' 位置。"""
    quote = ""
    last_inner_lt = -1
    for i in range(1, len(buf)):
        ch = buf[i]
        if quote:
            if ch == quote:
                quote = ""
        elif ch in ('"', "'"):
            quote = ch
        elif ch == "<" and _POTENTIAL_TAG_START_RE.match(buf[i:]):
            last_inner_lt = i
        elif ch == ">":
            return i, last_inner_lt
    return -1, last_inner_lt


class StreamingHtmlSanitizer:
    """流式 SSE 增量 HTML/脚本过滤器（防跨 chunk 截断、引号内 '>' 与嵌套标签穿透）。"""

    def __init__(self) -> None:
        self._buf: str = ""
        self._drop_tag: str = ""

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""
        self._buf += str(chunk)
        out: list[str] = []
        while self._buf:
            if self._drop_tag:
                close_pat = re.compile(rf"</\s*{self._drop_tag}\s*>", re.IGNORECASE)
                m = close_pat.search(self._buf)
                if m is None:
                    keep = len(f"</{self._drop_tag}>") + 4
                    self._buf = self._buf[-keep:] if len(self._buf) > keep else self._buf
                    break
                self._buf = self._buf[m.end():]
                self._drop_tag = ""
                continue

            lt = self._buf.find("<")
            if lt < 0:
                out.append(self._buf)
                self._buf = ""
                break
            if lt > 0:
                out.append(self._buf[:lt])
                self._buf = self._buf[lt:]

            # 区分普通数学小于号（如 "< 45"）与潜在 HTML/脚本标签前缀
            if len(self._buf) >= 2 and not _POTENTIAL_TAG_START_RE.match(self._buf):
                out.append("<")
                self._buf = self._buf[1:]
                continue

            gt, inner_lt = _find_tag_bounds(self._buf)
            if gt < 0:
                # 标签尚未闭合，暂存缓冲等待后续 chunk
                break

            if inner_lt > 0:
                if _NESTED_PREFIX_RE.match(self._buf[:inner_lt]):
                    # 嵌套攻击（如 <scr<script>ipt>）：原地剥离内层标签，下轮复检合并结果
                    self._buf = self._buf[:inner_lt] + self._buf[gt + 1 :]
                else:
                    # 前缀含空白/非标签字符（如 "<b and <script>"），按文本吐出前缀
                    out.append(self._buf[:inner_lt])
                    self._buf = self._buf[inner_lt:]
                continue

            tag = self._buf[: gt + 1]
            self._buf = self._buf[gt + 1 :]
            m_open = _DROP_OPEN_TAG_RE.match(tag)
            if m_open and not _SELF_CLOSE_RE.search(tag):
                self._drop_tag = m_open.group(1).lower()
        return "".join(out)

    def flush(self) -> str:
        if self._drop_tag:
            self._buf = ""
            self._drop_tag = ""
            return ""
        rem = self._buf
        self._buf = ""
        if rem and (rem == "<" or _POTENTIAL_TAG_START_RE.match(rem)):
            return ""
        return rem
