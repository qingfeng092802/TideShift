# -*- coding: utf-8 -*-
"""配置化市场规则包加载器（零强依赖 PyYAML，兼容干净 CI 环境）。

核心安全红线：
- 对广东交易〔2026〕233 号文尚未经官方原件 PDF 复核的参数一律保持 null；
- 当 require_verified_dr_assessment=True 且存在 null 字段时，显式抛出 ValueError，
  严禁静默拍脑袋回退默认值。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_GD_2026_PATH = Path(__file__).resolve().parents[2] / "config" / "market_rules" / "gd_2026.yaml"

_DR_REQUIRED_FIELDS = (
    "effective_lower_bound_R1",
    "assessment_param_R2",
    "interruptible_capacity_fee_P6",
    "coeff_M1",
    "exemption_ratio_N1",
    "user_surcharge_cap_Q1",
    "holiday_discount_K",
    "baseline_workdays_D1",
    "baseline_non_workdays_D2",
    "peak_shaving_multipliers",
    "valley_filling_multipliers",
    "dispute_window_natural_days",
)


def _strip_comment(line: str) -> str:
    in_s = False
    in_d = False
    for i, ch in enumerate(line):
        if ch == "'" and not in_d:
            in_s = not in_s
        elif ch == '"' and not in_s:
            in_d = not in_d
        elif ch == "#" and not in_s and not in_d:
            return line[:i]
    return line


def _parse_scalar(raw: str) -> Any:
    s = raw.strip()
    if s in ("null", "Null", "NULL", "~", ""):
        return None
    if s == "{}":
        return {}
    if s == "[]":
        return []
    if s.lower() == "true":
        return True
    if s.lower() == "false":
        return False
    if s.startswith("[") and s.endswith("]"):
        try:
            return json.loads(s)
        except json.JSONDecodeError:
            inner = s[1:-1].strip()
            return [_parse_scalar(p) for p in inner.split(",")] if inner else []
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        return s[1:-1]
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    if re.fullmatch(r"-?\d+\.\d+", s):
        return float(s)
    return s


def _parse_yaml_subset(text: str) -> Dict[str, Any]:
    """极简安全 YAML 子集解析器（无 PyYAML 时的零依赖兜底）。"""
    root: Dict[str, Any] = {}
    stack: List[tuple[int, Any]] = [(-1, root)]
    for raw_line in text.splitlines():
        line = _strip_comment(raw_line).rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        if stripped.startswith("- "):
            val = _parse_scalar(stripped[2:])
            if isinstance(parent, list):
                parent.append(val)
            continue
        if ":" not in stripped:
            continue
        key, rest = stripped.split(":", 1)
        key = key.strip()
        rest = rest.strip()
        if rest == "":
            # 预判下一非空行是否为列表
            container: Any = {}
            next_idx = None
            all_lines = text.splitlines()
            for j, cand in enumerate(all_lines):
                if cand == raw_line:
                    next_idx = j + 1
                    break
            if next_idx is not None:
                for cand in all_lines[next_idx:]:
                    cs = _strip_comment(cand).strip()
                    if not cs:
                        continue
                    if cs.startswith("- "):
                        container = []
                    break
            if isinstance(parent, dict):
                parent[key] = container
            stack.append((indent, container))
        else:
            if isinstance(parent, dict):
                parent[key] = _parse_scalar(rest)
    return root


def _load_yaml_file(path: Path) -> Dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore[import-untyped]

        data = yaml.safe_load(text)
    except ImportError:
        data = _parse_yaml_subset(text)
    if not isinstance(data, dict):
        raise ValueError(f"市场规则包顶层必须为字典对象：{path}")
    return data


@dataclass(frozen=True)
class MarketRulePack:
    pack_id: str
    effective_date: str
    policy_refs: tuple[str, ...]
    region: Dict[str, Any]
    participation_thresholds_mw: Dict[str, float]
    dr_rules_233: Dict[str, Any]
    unverified_fields: tuple[str, ...]


def load_market_rule_pack(
    path: str | Path = DEFAULT_GD_2026_PATH,
    *,
    region_code: Optional[str] = None,
    require_verified_dr_assessment: bool = False,
) -> MarketRulePack:
    """加载广东 2026 等版本化市场规则包；启用未核实考核参数时显式抛错。"""
    p = Path(path)
    raw = _load_yaml_file(p)
    region = dict(raw.get("default_region") or {})
    overrides = raw.get("region_overrides") or {}
    if region_code and isinstance(overrides, dict) and region_code in overrides:
        region.update(dict(overrides[region_code] or {}))
        region["region_code"] = region_code

    dr = dict(raw.get("dr_rules_233") or {})
    unverified: List[str] = []
    for k in _DR_REQUIRED_FIELDS:
        if k not in dr or dr[k] is None:
            unverified.append(f"dr_rules_233.{k}")
    for k, v in dr.items():
        field_name = f"dr_rules_233.{k}"
        if v is None and field_name not in unverified:
            unverified.append(field_name)

    if require_verified_dr_assessment and unverified:
        raise ValueError(
            "启用广东 233 号文 DR 考核计算前必须先核实官方原件 PDF 并填实以下字段："
            + ", ".join(unverified)
        )

    thresholds = {k: float(v) for k, v in dict(raw.get("participation_thresholds_mw") or {}).items()}
    return MarketRulePack(
        pack_id=str(raw.get("pack_id", p.stem)),
        effective_date=str(raw.get("effective_date", "")),
        policy_refs=tuple(str(x) for x in (raw.get("policy_refs") or [])),
        region=region,
        participation_thresholds_mw=thresholds,
        dr_rules_233=dr,
        unverified_fields=tuple(unverified),
    )
