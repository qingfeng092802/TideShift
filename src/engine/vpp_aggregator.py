# -*- coding: utf-8 -*-
"""多站点虚拟电厂（VPP）聚合与 FlexEnvelope 可调能力包络线引擎（Phase 3.4）。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List


@dataclass(frozen=True)
class SiteState:
    site_id: str
    rated_power_kw: float
    rated_capacity_kwh: float
    soc: float
    soc_min: float = 0.20
    soc_max: float = 0.90
    temp_c: float = 30.0
    temp_normal_max: float = 45.0
    temp_safe_max: float = 55.0
    cell_v_diff_mv: float = 20.0
    rack_fault_bitmap: int = 0
    marginal_deg_cost_yuan_per_kwh: float = 0.25
    efficiency: float = 0.95


@dataclass
class SiteEnvelope:
    site_id: str
    up_kw: float
    down_kw: float
    up_energy_kwh: float
    down_energy_kwh: float
    derated: bool
    fault_locked: bool
    reasons: List[str] = field(default_factory=list)


@dataclass
class FlexEnvelope:
    total_up_kw: float
    total_down_kw: float
    total_up_energy_kwh: float
    total_down_energy_kwh: float
    sites: List[SiteEnvelope]


@dataclass
class VPPDispatchResult:
    target_kw: float
    allocated_kw: float
    shortfall_kw: float
    allocations: Dict[str, float]
    envelope: FlexEnvelope


def compute_site_envelope(site: SiteState, *, dt_hours: float = 0.25) -> SiteEnvelope:
    """计算单个站点当前时刻考虑热/健康/SOC 约束后的可调功率包络。"""
    reasons: List[str] = []
    if site.rack_fault_bitmap != 0 or site.temp_c >= site.temp_safe_max:
        reasons.append(f"故障或过温锁定（fault={site.rack_fault_bitmap}, temp={site.temp_c:.1f}℃）")
        return SiteEnvelope(site.site_id, 0.0, 0.0, 0.0, 0.0, True, True, reasons)

    p_lim = float(site.rated_power_kw)
    derated = False
    if site.temp_c > site.temp_normal_max:
        span = max(1e-6, site.temp_safe_max - site.temp_normal_max)
        ratio = max(0.0, min(1.0, (site.temp_safe_max - site.temp_c) / span))
        p_lim *= ratio
        derated = True
        reasons.append(f"热降额至 {ratio * 100:.0f}%")
    if site.cell_v_diff_mv > 150.0:
        p_lim = min(p_lim, float(site.rated_power_kw) * 0.50)
        derated = True
        reasons.append(f"电芯压差 {site.cell_v_diff_mv:.0f}mV 降额 50%")

    up_energy = max(0.0, (site.soc - site.soc_min) * site.rated_capacity_kwh * site.efficiency)
    down_energy = max(0.0, (site.soc_max - site.soc) * site.rated_capacity_kwh / max(site.efficiency, 0.1))
    up_kw = min(p_lim, up_energy / max(dt_hours, 1e-6))
    down_kw = min(p_lim, down_energy / max(dt_hours, 1e-6))
    return SiteEnvelope(
        site_id=site.site_id,
        up_kw=round(up_kw, 2),
        down_kw=round(down_kw, 2),
        up_energy_kwh=round(up_energy, 2),
        down_energy_kwh=round(down_energy, 2),
        derated=derated,
        fault_locked=False,
        reasons=reasons,
    )


def aggregate_envelopes(sites: List[SiteState], *, dt_hours: float = 0.25) -> FlexEnvelope:
    envs = [compute_site_envelope(s, dt_hours=dt_hours) for s in sites]
    return FlexEnvelope(
        total_up_kw=round(sum(e.up_kw for e in envs), 2),
        total_down_kw=round(sum(e.down_kw for e in envs), 2),
        total_up_energy_kwh=round(sum(e.up_energy_kwh for e in envs), 2),
        total_down_energy_kwh=round(sum(e.down_energy_kwh for e in envs), 2),
        sites=envs,
    )


def dispatch_vpp_target(
    sites: List[SiteState],
    target_kw: float,
    *,
    dt_hours: float = 0.25,
) -> VPPDispatchResult:
    """将 VPP 总调指令（正=放电上调，负=充电下调）按边际衰减成本经济分配至健康站。"""
    env = aggregate_envelopes(sites, dt_hours=dt_hours)
    env_map = {e.site_id: e for e in env.sites}
    ordered = sorted(sites, key=lambda s: (s.marginal_deg_cost_yuan_per_kwh, s.site_id))
    allocs: Dict[str, float] = {s.site_id: 0.0 for s in sites}

    remaining = float(target_kw)
    if remaining >= 0.0:
        for s in ordered:
            avail = env_map[s.site_id].up_kw
            take = min(remaining, avail)
            allocs[s.site_id] = round(take, 2)
            remaining -= take
            if remaining <= 1e-6:
                break
        allocated = float(target_kw) - max(0.0, remaining)
        shortfall = max(0.0, remaining)
    else:
        need_dn = -remaining
        for s in ordered:
            avail = env_map[s.site_id].down_kw
            take = min(need_dn, avail)
            allocs[s.site_id] = round(-take, 2)
            need_dn -= take
            if need_dn <= 1e-6:
                break
        allocated = -(abs(float(target_kw)) - max(0.0, need_dn))
        shortfall = -max(0.0, need_dn)

    return VPPDispatchResult(
        target_kw=round(float(target_kw), 2),
        allocated_kw=round(allocated, 2),
        shortfall_kw=round(shortfall, 2),
        allocations=allocs,
        envelope=env,
    )
