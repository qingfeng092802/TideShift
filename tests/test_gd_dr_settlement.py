# -*- coding: utf-8 -*-
"""B4-06：广东 233 号文需求响应双轨隔离结算引擎单元测试。"""
from __future__ import annotations

import pytest

from src.engine.gd_dr_settlement import GDDRSettlementInput, settle_gd_dr_event
from src.utils.market_rules import (
    SIMULATED_RULE_STATUS,
    VERIFIED_RULE_STATUS,
    UnverifiedMarketRuleError,
    extract_dr_233_params,
    load_market_rule_pack,
)


def _sample_verified_pack(*, peak_mult: float = 1.2, valley_mult: float = 0.8, p6: float = 10.0) -> dict:
    return {
        "pack_id": "gd_2026_official_pdf_verified_mock",
        "rule_status": VERIFIED_RULE_STATUS,
        "dr_rules_233": {
            "effective_lower_bound_R1": 0.50,
            "assessment_param_R2": 0.80,
            "max_effective_ratio_R3": 1.20,
            "coeff_M1": 1.0,
            "exemption_ratio_N1": 0.20,
            "holiday_discount_K": 0.50,
            "user_surcharge_cap_Q1": 0.50,
            "interruptible_capacity_fee_P6": p6,
            "baseline_workdays_D1": 5,
            "baseline_non_workdays_D2": 3,
            "peak_shaving_multiplier": peak_mult,
            "valley_filling_multiplier": valley_mult,
            "dispute_window_natural_days": 5,
        },
    }


def test_production_pack_gd_2026_fails_closed():
    """生产包 gd_2026.yaml 含 null 未核实字段，默认调用必须抛 UnverifiedMarketRuleError。"""
    pack = load_market_rule_pack("gd_2026")
    assert len(pack.unverified_fields) == 12
    inp = GDDRSettlementInput(declared_kwh=1000.0, actual_response_kwh=1000.0, clearing_price_yuan_per_kwh=1.0)
    with pytest.raises(UnverifiedMarketRuleError) as exc_info:
        settle_gd_dr_event(inp, pack_name="gd_2026")
    msg = str(exc_info.value)
    assert "effective_lower_bound_R1" in msg
    assert "assessment_param_R2" in msg


def test_sandbox_pack_rejected_without_explicit_opt_in():
    """仿真代理包在未显式传入 allow_simulated_rules=True 时必须拒绝结算。"""
    inp = GDDRSettlementInput(declared_kwh=1000.0, actual_response_kwh=1000.0, clearing_price_yuan_per_kwh=1.0)
    with pytest.raises(UnverifiedMarketRuleError, match=SIMULATED_RULE_STATUS):
        settle_gd_dr_event(inp, pack_name="gd_dr_sandbox")


def test_sandbox_pack_opt_in_sets_watermark_and_warning():
    """显式 allow_simulated_rules=True 时允许运行，且结果强制带仿真水印与中文警示。"""
    inp = GDDRSettlementInput(declared_kwh=1000.0, actual_response_kwh=1000.0, clearing_price_yuan_per_kwh=1.0)
    res = settle_gd_dr_event(inp, pack_name="gd_dr_sandbox", allow_simulated_rules=True)
    assert res.is_simulated_rule is True
    assert res.rule_pack_id == "gd_dr_sandbox_proxy_v1"
    assert res.rule_status == SIMULATED_RULE_STATUS
    assert res.rule_warning != ""
    assert "严禁" in res.rule_warning
    d = res.to_dict()
    assert d["is_simulated_rule"] is True and d["rule_status"] == SIMULATED_RULE_STATUS


def test_band_below_r1_ineligible_with_penalty():
    """响应率 < R1（0.30）：零收益 + 产生偏差考核。"""
    inp = GDDRSettlementInput(declared_kwh=1000.0, actual_response_kwh=300.0, clearing_price_yuan_per_kwh=1.0)
    res = settle_gd_dr_event(inp, pack_name="gd_dr_sandbox", allow_simulated_rules=True)
    assert res.settlement_band == "below_R1_ineligible"
    assert res.raw_response_ratio == pytest.approx(0.30)
    assert res.effective_kwh == 0.0
    assert res.effective_response_ratio == 0.0
    assert res.gross_revenue_yuan == 0.0
    # shortfall = 1000*(1-0.20) - 300 = 500 kWh; cap = 1000*1.0*0.50 = 500 元
    assert res.deviation_penalty_yuan == pytest.approx(500.0)
    assert res.net_settlement_yuan == pytest.approx(-500.0)


def test_band_r1_to_r2_assessed_partial_revenue_and_penalty():
    """响应率位于 [R1, R2)（0.65）：计有效收益并扣减偏差考核。"""
    inp = GDDRSettlementInput(declared_kwh=1000.0, actual_response_kwh=650.0, clearing_price_yuan_per_kwh=1.0)
    res = settle_gd_dr_event(inp, pack_name="gd_dr_sandbox", allow_simulated_rules=True)
    assert res.settlement_band == "R1_to_R2_assessed"
    assert res.effective_kwh == pytest.approx(650.0)
    assert res.gross_revenue_yuan == pytest.approx(650.0)
    # shortfall = 1000*0.80 - 650 = 150 kWh -> penalty 150 元
    assert res.deviation_penalty_yuan == pytest.approx(150.0)
    assert res.net_settlement_yuan == pytest.approx(500.0)


def test_band_r2_to_r3_full_settlement():
    """响应率位于 [R2, R3]（1.00）：满额结算且零偏差考核。"""
    inp = GDDRSettlementInput(declared_kwh=1000.0, actual_response_kwh=1000.0, clearing_price_yuan_per_kwh=1.5)
    res = settle_gd_dr_event(inp, pack_name="gd_dr_sandbox", allow_simulated_rules=True)
    assert res.settlement_band == "R2_to_R3_full"
    assert res.effective_kwh == pytest.approx(1000.0)
    assert res.gross_revenue_yuan == pytest.approx(1500.0)
    assert res.deviation_penalty_yuan == 0.0
    assert res.net_settlement_yuan == pytest.approx(1500.0)


def test_band_above_r3_capped():
    """响应率 > R3（1.50）：有效电量封顶在 1.20 * declared_kwh，零考核。"""
    inp = GDDRSettlementInput(declared_kwh=1000.0, actual_response_kwh=1500.0, clearing_price_yuan_per_kwh=1.0)
    res = settle_gd_dr_event(inp, pack_name="gd_dr_sandbox", allow_simulated_rules=True)
    assert res.settlement_band == "above_R3_capped"
    assert res.raw_response_ratio == pytest.approx(1.50)
    assert res.effective_response_ratio == pytest.approx(1.20)
    assert res.effective_kwh == pytest.approx(1200.0)
    assert res.gross_revenue_yuan == pytest.approx(1200.0)
    assert res.deviation_penalty_yuan == 0.0


def test_penalty_q1_cap_applies_at_zero_response():
    """零响应时 shortfall=800 kWh，但偏差考核受 Q1=0.50 封顶为 500 元。"""
    inp = GDDRSettlementInput(declared_kwh=1000.0, actual_response_kwh=0.0, clearing_price_yuan_per_kwh=1.0)
    res = settle_gd_dr_event(inp, pack_name="gd_dr_sandbox", allow_simulated_rules=True)
    assert res.deviation_penalty_yuan == pytest.approx(500.0)
    assert res.net_settlement_yuan == pytest.approx(-500.0)


def test_holiday_discount_and_event_type_multipliers():
    """节假日折扣 K 与削峰/填谷事件乘子独立生效。"""
    pack = _sample_verified_pack(peak_mult=1.2, valley_mult=0.8, p6=10.0)
    res_peak = settle_gd_dr_event(
        GDDRSettlementInput(
            declared_kwh=1000.0,
            actual_response_kwh=1000.0,
            clearing_price_yuan_per_kwh=1.0,
            event_type="peak_shaving",
            is_holiday=False,
            capacity_kw=100.0,
        ),
        rule_pack=pack,
    )
    res_valley_hol = settle_gd_dr_event(
        GDDRSettlementInput(
            declared_kwh=1000.0,
            actual_response_kwh=1000.0,
            clearing_price_yuan_per_kwh=1.0,
            event_type="valley_filling",
            is_holiday=True,
            capacity_kw=100.0,
        ),
        rule_pack=pack,
    )
    assert res_peak.gross_revenue_yuan == pytest.approx(1200.0)
    assert res_peak.capacity_fee_yuan == pytest.approx(1000.0)
    assert res_peak.net_settlement_yuan == pytest.approx(2200.0)

    # 填谷乘子 0.8 * 节假日折扣 0.5 = 0.4；容量费同样乘 0.5
    assert res_valley_hol.gross_revenue_yuan == pytest.approx(400.0)
    assert res_valley_hol.capacity_fee_yuan == pytest.approx(500.0)
    assert res_valley_hol.net_settlement_yuan == pytest.approx(900.0)


def test_verified_official_pack_zero_code_switch():
    """自定义 VERIFIED_OFFICIAL 完整规则包无需 allow_simulated_rules 即可结算且无水印。"""
    pack = _sample_verified_pack()
    res = settle_gd_dr_event(
        GDDRSettlementInput(declared_kwh=500.0, actual_response_kwh=500.0, clearing_price_yuan_per_kwh=2.0),
        rule_pack=pack,
        allow_simulated_rules=False,
    )
    assert res.is_simulated_rule is False
    assert res.rule_status == VERIFIED_RULE_STATUS
    assert res.rule_warning == ""
    assert res.gross_revenue_yuan == pytest.approx(1200.0)


def test_invalid_inputs_and_non_monotonic_thresholds_raise():
    """declared_kwh <= 0、非法 event_type 与 R1 > R2 均必须抛 ValueError。"""
    with pytest.raises(ValueError, match="declared_kwh"):
        settle_gd_dr_event(
            GDDRSettlementInput(declared_kwh=0.0, actual_response_kwh=100.0, clearing_price_yuan_per_kwh=1.0),
            pack_name="gd_dr_sandbox",
            allow_simulated_rules=True,
        )
    with pytest.raises(ValueError, match="event_type"):
        settle_gd_dr_event(
            GDDRSettlementInput(
                declared_kwh=100.0,
                actual_response_kwh=100.0,
                clearing_price_yuan_per_kwh=1.0,
                event_type="invalid",  # type: ignore[arg-type]
            ),
            pack_name="gd_dr_sandbox",
            allow_simulated_rules=True,
        )
    bad_pack = _sample_verified_pack()
    bad_pack["dr_rules_233"]["effective_lower_bound_R1"] = 0.90
    bad_pack["dr_rules_233"]["assessment_param_R2"] = 0.80
    with pytest.raises(ValueError, match="0 < R1 <= R2 <= R3"):
        extract_dr_233_params(bad_pack)
