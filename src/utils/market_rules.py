# -*- coding: utf-8 -*-
"""配置化市场规则包加载器（零强依赖 PyYAML，兼容干净 CI 环境）。

核心安全红线：
- 对广东交易〔2026〕233 号文尚未经官方原件 PDF 复核的参数一律保持 null；
- 生产规则包存在未核实字段时显式抛出 UnverifiedMarketRuleError（fail-closed）；
- 仿真代理规则包必须显式声明 allow_simulated_rules=True 才允许用于演练与单测。
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

RULES_DIR = Path(__file__).resolve().parents[2] / "config" / "market_rules"
DEFAULT_GD_2026_PATH = RULES_DIR / "gd_2026.yaml"
SIMULATED_RULE_STATUS = "SIMULATED_PROXY_NOT_FOR_BILLING"
VERIFIED_RULE_STATUS = "VERIFIED_OFFICIAL"
UNVERIFIED_RULE_STATUS = "UNVERIFIED_REQUIRES_OFFICIAL_PDF_CHECK"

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

_DR_SETTLEMENT_NUMERIC_FIELDS = (
    "effective_lower_bound_R1",
    "assessment_param_R2",
    "max_effective_ratio_R3",
    "coeff_M1",
    "exemption_ratio_N1",
    "holiday_discount_K",
    "user_surcharge_cap_Q1",
)


class UnverifiedMarketRuleError(ValueError):
    """市场规则包缺失官方核实参数，或未显式授权使用仿真代理参数包时抛出。"""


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
    all_lines = text.splitlines()
    for idx, raw_line in enumerate(all_lines):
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
            container: Any = {}
            for cand in all_lines[idx + 1 :]:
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


def resolve_rule_pack_path(path_or_name: str | Path) -> Path:
    """支持传完整 YAML 路径或规则包短名（如 gd_2026 / gd_dr_sandbox）。"""
    p = Path(path_or_name)
    if p.is_file() or p.suffix.lower() in (".yaml", ".yml"):
        return p
    raw = str(path_or_name).strip()
    if raw and "/" not in raw and "\\" not in raw:
        candidate = RULES_DIR / f"{raw}.yaml"
        if candidate.is_file():
            return candidate
    return p


@dataclass(frozen=True)
class MarketRulePack:
    pack_id: str
    effective_date: str
    policy_refs: tuple[str, ...]
    region: Dict[str, Any]
    participation_thresholds_mw: Dict[str, float]
    dr_rules_233: Dict[str, Any]
    unverified_fields: tuple[str, ...]
    rule_status: str = UNVERIFIED_RULE_STATUS


def load_market_rule_pack(
    path: str | Path = DEFAULT_GD_2026_PATH,
    *,
    region_code: Optional[str] = None,
    require_verified_dr_assessment: bool = False,
) -> MarketRulePack:
    """加载广东 2026 / 仿真代理等版本化市场规则包；启用未核实考核参数时显式抛错。"""
    p = resolve_rule_pack_path(path)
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

    raw_status = str(raw.get("rule_status") or "").strip()
    if not raw_status:
        raw_status = UNVERIFIED_RULE_STATUS if unverified else VERIFIED_RULE_STATUS

    if require_verified_dr_assessment and unverified:
        raise UnverifiedMarketRuleError(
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
        rule_status=raw_status,
    )


def _extract_multiplier(dr: Dict[str, Any], singular: str, plural: str) -> float:
    raw = dr.get(singular)
    if raw is None:
        raw = dr.get(plural)
    if raw is None:
        return 1.0
    if isinstance(raw, dict):
        if "default" in raw and raw["default"] is not None:
            return float(raw["default"])
        if "base" in raw and raw["base"] is not None:
            return float(raw["base"])
        vals = [float(v) for v in raw.values() if v is not None]
        if vals:
            return vals[0]
        return 1.0
    return float(raw)


def extract_dr_233_params(
    pack: MarketRulePack | Dict[str, Any],
    *,
    allow_simulated_rules: bool = False,
) -> Dict[str, Any]:
    """校验并提取广东 233 号文 DR 结算所需参数（生产包 fail-closed，仿真包须显式 opt-in）。"""
    if isinstance(pack, MarketRulePack):
        pack_id = pack.pack_id
        rule_status = pack.rule_status
        dr = dict(pack.dr_rules_233 or {})
    elif isinstance(pack, dict):
        pack_id = str(pack.get("pack_id") or "custom_pack")
        dr = dict(pack.get("dr_rules_233") or {})
        rule_status = str(pack.get("rule_status") or "").strip()
    else:
        raise TypeError(f"pack 必须为 MarketRulePack 或 dict，收到 {type(pack).__name__}")

    if rule_status == SIMULATED_RULE_STATUS and not allow_simulated_rules:
        raise UnverifiedMarketRuleError(
            f"规则包 {pack_id!r} 为仿真代理参数（{SIMULATED_RULE_STATUS}），严禁用于正式结算；"
            "离线演练或单元测试请显式传入 allow_simulated_rules=True。"
        )

    missing = [k for k in _DR_SETTLEMENT_NUMERIC_FIELDS if dr.get(k) is None]
    if missing:
        raise UnverifiedMarketRuleError(
            f"规则包 {pack_id!r} 含未核实/缺失的广东 233 号文参数，拒绝回退默认值："
            + ", ".join(missing)
        )

    if not rule_status:
        rule_status = VERIFIED_RULE_STATUS

    r1 = float(dr["effective_lower_bound_R1"])
    r2 = float(dr["assessment_param_R2"])
    r3 = float(dr["max_effective_ratio_R3"])
    m1 = float(dr["coeff_M1"])
    n1 = float(dr["exemption_ratio_N1"])
    k = float(dr["holiday_discount_K"])
    q1 = float(dr["user_surcharge_cap_Q1"])
    p6_raw = dr.get("interruptible_capacity_fee_P6")
    p6 = 0.0 if p6_raw is None else float(p6_raw)
    peak_mult = _extract_multiplier(dr, "peak_shaving_multiplier", "peak_shaving_multipliers")
    valley_mult = _extract_multiplier(dr, "valley_filling_multiplier", "valley_filling_multipliers")

    for name, val in (
        ("effective_lower_bound_R1", r1),
        ("assessment_param_R2", r2),
        ("max_effective_ratio_R3", r3),
        ("coeff_M1", m1),
        ("exemption_ratio_N1", n1),
        ("holiday_discount_K", k),
        ("user_surcharge_cap_Q1", q1),
        ("interruptible_capacity_fee_P6", p6),
        ("peak_shaving_multiplier", peak_mult),
        ("valley_filling_multiplier", valley_mult),
    ):
        if not math.isfinite(val):
            raise ValueError(f"参数 {name} 须为有限数值，收到 {val!r}")

    if not (0.0 < r1 <= r2 <= r3):
        raise ValueError(f"响应率阈值须满足 0 < R1 <= R2 <= R3，收到 R1={r1}, R2={r2}, R3={r3}")
    if not (0.0 <= n1 <= 1.0):
        raise ValueError(f"exemption_ratio_N1 须位于 [0, 1]，收到 {n1}")
    if not (0.0 < k <= 1.0):
        raise ValueError(f"holiday_discount_K 须位于 (0, 1]，收到 {k}")
    if m1 < 0.0:
        raise ValueError(f"coeff_M1 须 >= 0，收到 {m1}")
    if q1 < 0.0:
        raise ValueError(f"user_surcharge_cap_Q1 须 >= 0，收到 {q1}")
    if p6 < 0.0:
        raise ValueError(f"interruptible_capacity_fee_P6 须 >= 0，收到 {p6}")

    return {
        "rule_pack_id": pack_id,
        "rule_status": rule_status,
        "is_simulated_rule": rule_status == SIMULATED_RULE_STATUS,
        "R1": r1,
        "R2": r2,
        "R3": r3,
        "M1": m1,
        "N1": n1,
        "K": k,
        "Q1": q1,
        "P6": p6,
        "peak_shaving_multiplier": peak_mult,
        "valley_filling_multiplier": valley_mult,
    }
