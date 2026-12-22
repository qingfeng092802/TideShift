# -*- coding: utf-8 -*-
"""Phase 3.2 规划期容量选型与财务模型单测。"""
from __future__ import annotations

import numpy as np
import pytest

from src.data.data_loader import load_load_data
from src.engine.asset_sizing import (
    FinancialParams,
    compute_irr,
    compute_lcos,
    compute_npv,
    compute_payback_years,
    run_asset_sizing,
    select_representative_days,
)
from src.models.battery_degradation_model import capacity_fade_curve, effective_life_years
from src.utils.config import WarrantyConfig


def test_financial_primitives_accuracy():
    # 零收益工况：NPV 严格等于 -CAPEX，IRR/回收期为 None
    cfs_zero = [-1000.0, 0.0, 0.0, 0.0]
    assert compute_npv(cfs_zero, 0.06) == pytest.approx(-1000.0, abs=1e-9)
    assert compute_irr(cfs_zero) is None
    assert compute_payback_years(cfs_zero, 0.0) is None

    # 常规正收益：牛顿/二分 IRR 代回 NPV 误差 < 1e-6
    cfs = [-1000.0, 350.0, 350.0, 350.0, 350.0]
    irr = compute_irr(cfs)
    assert irr is not None and 0.14 < irr < 0.16
    assert abs(compute_npv(cfs, irr)) < 1e-5

    spb = compute_payback_years(cfs, 0.0)
    dpb = compute_payback_years(cfs, 0.06)
    assert spb is not None and dpb is not None and spb < dpb
    assert abs(spb - (1000.0 / 350.0)) < 1e-6

    lcos = compute_lcos(1000.0, [20.0, 20.0], [500.0, 500.0], 0.05)
    assert lcos is not None and lcos > 1.0


def test_warranty_life_cap_and_fade_curve():
    w = WarrantyConfig(warranty_cycles=6000.0, calendar_life_years=15.0, eol_soh_ratio=0.80)
    life_low, cap_low = effective_life_years(300.0, warranty=w)
    assert cap_low is False and life_low == 15.0

    life_hi, cap_hi = effective_life_years(600.0, warranty=w)
    assert cap_hi is True and life_hi == 10.0

    fade = capacity_fade_curve(11, eol_soh_ratio=0.80, life_years=10.0)
    assert fade[0] == pytest.approx(1.0)
    assert fade[-1] == pytest.approx(0.80)
    assert np.all(np.diff(fade) <= 1e-9)


def test_representative_days_and_sizing_grid_end_to_end():
    df = load_load_data()
    reps, total_days = select_representative_days(df, max_days=24)
    assert total_days >= 20
    assert abs(sum(w for _, w in reps) - 365.0) < 1e-6

    rep = run_asset_sizing(
        df,
        power_mw_grid=(0.5, 1.0),
        duration_hours_grid=(2.0,),
        fin=FinancialParams(capex_per_kwh=800.0, capex_per_kw=400.0, project_years=12),
        max_rep_days=4,
    )
    assert len(rep.candidates) == 2
    assert rep.best is not None
    assert rep.candidates[0].npv_yuan >= rep.candidates[1].npv_yuan
    assert len(rep.best.cashflows) == 13
    assert len(rep.sensitivity_matrix["npv_grid"]) == 3
    assert rep.elapsed_s < 10.0
