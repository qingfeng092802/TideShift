# -*- coding: utf-8 -*-
"""Phase 2.4 验收测试：RBAC 权限矩阵、StateStore 与对话派生数字验算守卫。"""
from __future__ import annotations

from types import SimpleNamespace

import numpy as np

from src.agents.llm_explainer import build_digest, check_grounding_with_derived
from src.services.rbac import has_permission
from src.services.state_store import InMemoryStateStore


def _digest():
    net = np.zeros(96)
    net[0:24] = -1000.0
    net[72:88] = 800.0
    price = np.ones(96) * 0.65
    price[0:24] = 0.32
    price[72:88] = 1.05
    sched = SimpleNamespace(
        net_power_kw=net,
        battery_temp_c=np.linspace(30.0, 44.0, 96),
        soc=np.full(97, 0.5),
        charge_energy_kwh=2400.0,
        discharge_energy_kwh=1600.0,
        equivalent_cycles=1.2345,
        terminal_soc=0.5,
        energy_balance_error_kwh=0.0,
        soc_violation_steps=0,
        solver_status="Optimal",
    )
    report = SimpleNamespace(
        date="2024-07-30",
        arbitrage_revenue_yuan=1753.46,
        dr_subsidy_yuan=0.0,
        degradation_cost_yuan=508.16,
        net_revenue_yuan=1245.30,
        forecast_mape=3.14,
        alerts=[],
    )
    return build_digest(report, sched, price)


def test_rbac_fail_closed_and_role_hierarchy():
    assert has_permission("viewer", "read_dashboard") is True
    assert has_permission("viewer", "trigger_solve") is False
    assert has_permission("operator", "trigger_solve") is True
    assert has_permission("operator", "toggle_ems_write") is False
    assert has_permission("admin", "toggle_ems_write") is True
    assert has_permission("unknown_role", "read_dashboard") is False


def test_in_memory_state_store_ttl_and_window_counter():
    st = InMemoryStateStore()
    st.set("k", "v", ttl_s=60)
    assert st.get("k") == "v"
    st.delete("k")
    assert st.get("k") is None
    assert st.incr_with_window("rl:u1", window_s=60) == 1
    assert st.incr_with_window("rl:u1", window_s=60) == 2


def test_derived_grounding_accepts_verified_math_and_blocks_fabrication():
    d = _digest()
    # 合法派生：2400.0 - 1600.0 = 800.0（操作数均来自摘要且结果准确）
    ok_rep = check_grounding_with_derived("充放电损耗为 2400.0 - 1600.0 = 800.0 kWh。", d)
    assert ok_rep.unknown == []

    # 凭空编造：999.0 - 100.0 = 899.0（操作数不在摘要中）→ 必须继续拦截
    bad_rep = check_grounding_with_derived("额外收益 999.0 - 100.0 = 899.0 元。", d)
    assert any("899.0" in u for u in bad_rep.unknown)
    assert bad_rep.ratio < 1.0
