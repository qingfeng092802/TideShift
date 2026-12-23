# -*- coding: utf-8 -*-
"""零依赖 WCAG 2.1 双主题对比度校验工具（替代外部 contrast.mjs）。

用法：
    python tools/check_contrast.py
退出码 0 表示亮/暗两套 Apple HIG 核心令牌全部满足 WCAG AA (≥ 4.5:1)。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

CSS_PATH = Path(__file__).resolve().parents[1] / "web" / "css" / "app.css"


def _parse_block(css: str, selector_marker: str) -> dict[str, str]:
    idx = css.find(selector_marker)
    if idx < 0:
        raise ValueError(f"未找到选择器块：{selector_marker}")
    start = css.index("{", idx) + 1
    end = css.index("}", start)
    block = css[start:end]
    return {
        k.strip(): v.strip().lower()
        for k, v in re.findall(r"(--[a-z0-9-]+)\s*:\s*(#[0-9a-fA-F]{6})", block)
    }


def _luminance(hex_color: str) -> float:
    h = hex_color.lstrip("#")
    rgb = [int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def contrast_ratio(fg: str, bg: str) -> float:
    l1, l2 = sorted((_luminance(fg), _luminance(bg)), reverse=True)
    return (l1 + 0.05) / (l2 + 0.05)


PAIRS = [
    ("--label-primary", "--surface-canvas", 4.5),
    ("--label-primary", "--surface-content", 4.5),
    ("--label-secondary", "--surface-canvas", 4.5),
    ("--label-secondary", "--surface-content", 4.5),
    ("--label-tertiary", "--surface-content", 4.5),
    ("--energy-accent", "--surface-content", 4.5),
    ("--energy-charge", "--surface-content", 4.5),
    ("--energy-discharge", "--surface-content", 4.5),
    ("--energy-thermal", "--surface-content", 4.5),
]


def main() -> int:
    css = CSS_PATH.read_text(encoding="utf-8")
    dark = _parse_block(css, ':root, html[data-theme="dark"]')
    light = _parse_block(css, 'html[data-theme="light"]')
    failures = []
    for name, tokens in (("dark", dark), ("light", light)):
        for fg_k, bg_k, threshold in PAIRS:
            fg, bg = tokens[fg_k], tokens[bg_k]
            ratio = contrast_ratio(fg, bg)
            status = "PASS" if ratio >= threshold else "FAIL"
            print(f"[{status}] {name:5s} {fg_k} ({fg}) on {bg_k} ({bg}) = {ratio:.2f}:1 (>= {threshold})")
            if ratio < threshold:
                failures.append((name, fg_k, bg_k, ratio))
    if failures:
        print(f"\n对比度校验失败：{len(failures)} 项未达 WCAG AA", file=sys.stderr)
        return 1
    print("\nALL CONTRAST CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
