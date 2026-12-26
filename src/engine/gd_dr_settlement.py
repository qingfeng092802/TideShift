# -*- coding: utf-8 -*-
"""广东市场化需求响应（233 号文口径）纯函数结算引擎。

双轨隔离原则：
- 生产规则包 config/market_rules/gd_2026.yaml 未经官方原件 PDF 复核的参数保持 null，
  默认调用直接抛出 UnverifiedMarketRuleError（fail-closed）；
- 仿真代理规则包 config/market_rules/gd_dr_sandbox.yaml 必须显式传入
  allow_simulated_rules=True 才允许运行，结果强制携带仿真水印与中文警示；
- 未来补齐已核实官方参数后（rule_status="VERIFIED_OFFICIAL"），零代码改动直接切换。
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any, Dict, Literal, Optional

from src.utils.market_rules import (
    SIMULATED_RULE_STATUS,
    MarketRulePack,
    extract_dr_233_params,
    load_market_rule_pack,
)

_SIMULATED_WARNING = (
    "警告：当前结算基于仿真代理参数包（SIMULATED_PROXY_NOT_FOR_BILLING），"
    "仅用于离线演练与单元测试，严禁作为广东交易〔2026〕233号正式结算依据。"
)


@dataclass(frozen=True)
class GDDRSettlementInput:
    """单次需求响应事件结算输入（电量单位 kWh，价格单位 元/kWh，容量单位 kW）。"""

    declared_kwh: float
    actual_response_kwh: float
    clearing_price_yuan_per_kwh: float
    event_type: Literal["peak_shaving", "valley_filling"] = "peak_shaving"
    is_holiday: bool = False
    capacity_kw: float = 0.0


@dataclass(frozen=True)
class GDDRSettlementResult:
    """单次需求响应事件结算输出（含强制规则来源水印）。"""

    raw_response_ratio: float
    effective_response_ratio: float
    effective_kwh: float
    settlement_band: str
    gross_revenue_yuan: float
    deviation_penalty_yuan: float
    capacity_fee_yuan: float
    net_settlement_yuan: float
    is_simulated_rule: bool
    rule_pack_id: str
    rule_status: str
    rule_warning: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _compute_capped_penalty(
    *,
    declared_kwh: float,
    actual_pos_kwh: float,
    clearing_price: float,
    m1: float,
    n1: float,
    q1: float,
) -> float:
    """按免考比例 N1 与惩罚系数 M1 计算欠发考核，并按申报货值 * Q1 封顶（Q1 > 0 时生效）。"""
    shortfall_kwh = max(0.0, declared_kwh * (1.0 - n1) - actual_pos_kwh)
    raw_penalty = shortfall_kwh * clearing_price * m1
    if q1 > 0.0:
        cap_yuan = declared_kwh * clearing_price * q1
        return min(raw_penalty, cap_yuan)
    return raw_penalty


def settle_gd_dr_event(
    inp: GDDRSettlementInput,
    *,
    rule_pack: Optional[MarketRulePack | Dict[str, Any]] = None,
    pack_name: str = "gd_2026",
    allow_simulated_rules: bool = False,
) -> GDDRSettlementResult:
    """执行四段式广东需求响应结算（零硬编码系数，强制通过规则包校验）。"""
    if rule_pack is None:
        pack_obj: MarketRulePack | Dict[str, Any] = load_market_rule_pack(pack_name)
    else:
        pack_obj = rule_pack

    params = extract_dr_233_params(pack_obj, allow_simulated_rules=allow_simulated_rules)

    declared = float(inp.declared_kwh)
    actual_pos = max(0.0, float(inp.actual_response_kwh))
    price = float(inp.clearing_price_yuan_per_kwh)
    cap_kw = float(inp.capacity_kw)

    if not math.isfinite(declared) or declared <= 0.0:
        raise ValueError(f"declared_kwh 必须为正有限数，收到 {inp.declared_kwh!r}")
    if not math.isfinite(float(inp.actual_response_kwh)):
        raise ValueError(f"actual_response_kwh 必须为有限数，收到 {inp.actual_response_kwh!r}")
    if not math.isfinite(price) or price < 0.0:
        raise ValueError(f"clearing_price_yuan_per_kwh 必须为非负有限数，收到 {inp.clearing_price_yuan_per_kwh!r}")
    if not math.isfinite(cap_kw) or cap_kw < 0.0:
        raise ValueError(f"capacity_kw 必须为非负有限数，收到 {inp.capacity_kw!r}")
    if inp.event_type not in ("peak_shaving", "valley_filling"):
        raise ValueError(f"event_type 仅支持 peak_shaving / valley_filling，收到 {inp.event_type!r}")

    r1 = float(params["R1"])
    r2 = float(params["R2"])
    r3 = float(params["R3"])
    m1 = float(params["M1"])
    n1 = float(params["N1"])
    k = float(params["K"])
    q1 = float(params["Q1"])
    p6 = float(params["P6"])
    event_mult = (
        float(params["peak_shaving_multiplier"])
        if inp.event_type == "peak_shaving"
        else float(params["valley_filling_multiplier"])
    )
    holiday_factor = k if inp.is_holiday else 1.0
    effective_price = price * event_mult * holiday_factor

    raw_ratio = actual_pos / declared
    if raw_ratio < r1:
        band = "below_R1_ineligible"
        effective_kwh = 0.0
        gross_rev = 0.0
        penalty = _compute_capped_penalty(
            declared_kwh=declared,
            actual_pos_kwh=actual_pos,
            clearing_price=price,
            m1=m1,
            n1=n1,
            q1=q1,
        )
    elif raw_ratio < r2:
        band = "R1_to_R2_assessed"
        effective_kwh = actual_pos
        gross_rev = effective_kwh * effective_price
        penalty = _compute_capped_penalty(
            declared_kwh=declared,
            actual_pos_kwh=actual_pos,
            clearing_price=price,
            m1=m1,
            n1=n1,
            q1=q1,
        )
    elif raw_ratio <= r3:
        band = "R2_to_R3_full"
        effective_kwh = actual_pos
        gross_rev = effective_kwh * effective_price
        penalty = 0.0
    else:
        band = "above_R3_capped"
        effective_kwh = declared * r3
        gross_rev = effective_kwh * effective_price
        penalty = 0.0

    effective_ratio = effective_kwh / declared
    capacity_fee = cap_kw * p6 * holiday_factor
    net_settlement = gross_rev + capacity_fee - penalty
    is_sim = bool(params["is_simulated_rule"])
    status = str(params["rule_status"])
    warning = _SIMULATED_WARNING if (is_sim or status == SIMULATED_RULE_STATUS) else ""

    return GDDRSettlementResult(
        raw_response_ratio=round(raw_ratio, 6),
        effective_response_ratio=round(effective_ratio, 6),
        effective_kwh=round(effective_kwh, 4),
        settlement_band=band,
        gross_revenue_yuan=round(gross_rev, 2),
        deviation_penalty_yuan=round(penalty, 2),
        capacity_fee_yuan=round(capacity_fee, 2),
        net_settlement_yuan=round(net_settlement, 2),
        is_simulated_rule=is_sim,
        rule_pack_id=str(params["rule_pack_id"]),
        rule_status=status,
        rule_warning=warning,
    )
