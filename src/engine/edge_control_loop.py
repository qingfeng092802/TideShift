# -*- coding: utf-8 -*-
"""边缘 L1 实时跟踪控制闭环（算控闭环 + 三态开关 + Outbox 幂等/TTL + 写后回读）。

职责边界：
- L2 计划层（MILP）产出带 `plan_id` 与有效期 `[valid_from, valid_to]` 的功率计划；
- 本模块作为 L1 确定性控制器，不依赖 LLM 或公网：
  1) 支持 `manual`（手动释放）/ `shadow`（只读影子对账，绝不写设备）/ `auto`（自动闭环）；
  2) 按 BMS 动态允许充放电包络夹紧设定值，并经 `EMSAdapter.write_power_setpoint` 过四道安全硬联锁；
  3) 基于 `idempotency_key` 去重与 TTL 过期丢弃，防止断网恢复后重放旧指令；
  4) 支持写后回读校验（Read-back Verify）与功率跟踪误差告警。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, List, Literal, Optional, Set

import pandas as pd

from src.adapters.ems_protocol import EMSAdapter, EMSCommandResult

ControlMode = Literal["manual", "shadow", "auto"]


def edge_control_enabled_from_env() -> bool:
    """双重门控第一道开关：EDGE_CONTROL_ENABLED=true 才允许边缘进程真实下发写寄存器。"""
    return os.getenv("EDGE_CONTROL_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class EdgeSnapshot:
    """1s IPO Phase 2 不可变过程映像快照。"""
    ts_utc: str
    telemetry_age_s: float
    p_load_kw: float
    soc: float
    allowed_charge_kw: float
    allowed_discharge_kw: float
    fault_bitmap: int = 0
    estop_active: bool = False
    active_dr_kw: Optional[float] = None
    l2_plan_kw: float = 0.0
    demand_15m_avg_kw: float = 0.0
    demand_cap_kw: Optional[float] = None
    export_limit_kw: float = 0.0
    allow_backfeed: bool = False
    soc_hard_min: float = 0.15
    soc_hard_max: float = 0.95
    watchdog_timeout_s: float = 5.0


@dataclass(frozen=True)
class PriorityDecision:
    """P0-P4 固定优先级仲裁结果（正=放电，负=充电）。"""
    target_kw: float
    active_layer: Literal["P0", "P1", "P2", "P3", "P4"]
    release_control: bool
    reasons: List[str] = field(default_factory=list)


def arbitrate_priority_stack(snap: EdgeSnapshot) -> PriorityDecision:
    """固定优先级仲裁栈：P0 急停/失联 -> P1 BMS/SOC -> P2 防逆流/需量 -> P3 DR -> P4 L2。"""
    reasons: List[str] = []

    # P0：急停 / 故障 / 通信失联
    if snap.estop_active or snap.fault_bitmap != 0 or snap.telemetry_age_s > snap.watchdog_timeout_s:
        if snap.estop_active:
            reasons.append("P0: 物理急停激活，强制 0 kW 并释放控制权")
        if snap.fault_bitmap != 0:
            reasons.append(f"P0: 故障位图非零 ({snap.fault_bitmap})，强制 0 kW 并释放控制权")
        if snap.telemetry_age_s > snap.watchdog_timeout_s:
            reasons.append(
                f"P0: 遥测超时 ({snap.telemetry_age_s:.1f}s > {snap.watchdog_timeout_s:.1f}s)，强制 0 kW 并释放控制权"
            )
        return PriorityDecision(target_kw=0.0, active_layer="P0", release_control=True, reasons=reasons)

    # P4：基准经济计划；P3：DR 承诺功率覆写
    if snap.active_dr_kw is not None:
        p = float(snap.active_dr_kw)
        layer: Literal["P0", "P1", "P2", "P3", "P4"] = "P3"
        reasons.append(f"P3: DR 承诺响应覆写至 {p:.1f} kW")
    else:
        p = float(snap.l2_plan_kw)
        layer = "P4"

    # P2：防逆流与 15min 滑窗需量压线
    if not snap.allow_backfeed:
        # 关口净取电 p_pcc = p_load - p（放电减少取电）；防逆流要求 p_pcc >= -export_limit_kw
        max_dis_no_export = max(0.0, snap.p_load_kw + max(0.0, snap.export_limit_kw))
        if p > max_dis_no_export + 1e-6:
            p = max_dis_no_export
            layer = "P2"
            reasons.append(f"P2: 防逆流钳制至 {p:.1f} kW")
    if snap.demand_cap_kw is not None and snap.demand_cap_kw > 0.0:
        # 抑制充电或增加放电，避免顶破需量上限
        min_p_for_demand = snap.p_load_kw - float(snap.demand_cap_kw)
        if p < min_p_for_demand - 1e-6:
            p = min_p_for_demand
            layer = "P2"
            reasons.append(f"P2: 需量压线钳制至 >= {p:.1f} kW")

    # P1：BMS 动态功率包络与 SOC 硬限（覆盖 P2-P4）
    if snap.soc <= snap.soc_hard_min and p > 0.0:
        p = 0.0
        layer = "P1"
        reasons.append(f"P1: SOC({snap.soc:.2f}) <= 硬下限({snap.soc_hard_min:.2f})，禁止放电")
    if snap.soc >= snap.soc_hard_max and p < 0.0:
        p = 0.0
        layer = "P1"
        reasons.append(f"P1: SOC({snap.soc:.2f}) >= 硬上限({snap.soc_hard_max:.2f})，禁止充电")

    dis_lim = max(0.0, float(snap.allowed_discharge_kw))
    chg_lim = max(0.0, float(snap.allowed_charge_kw))
    if p > dis_lim + 1e-6:
        p = dis_lim
        layer = "P1"
        reasons.append(f"P1: BMS 放电包络钳制至 {dis_lim:.1f} kW")
    elif p < -chg_lim - 1e-6:
        p = -chg_lim
        layer = "P1"
        reasons.append(f"P1: BMS 充电包络钳制至 -{chg_lim:.1f} kW")

    return PriorityDecision(target_kw=round(p, 3), active_layer=layer, release_control=False, reasons=reasons)


@dataclass(frozen=True)
class DispatchCommand:
    """L2 下发给 L1 的结构化调度指令（带幂等键与 TTL 有效期）。"""
    plan_id: str
    site_id: str
    idempotency_key: str
    target_kw: float
    valid_from: pd.Timestamp
    valid_to: pd.Timestamp
    bms_allowed_discharge_kw: Optional[float] = None
    bms_allowed_charge_kw: Optional[float] = None
    actor: str = "l1_edge_controller"


@dataclass(frozen=True)
class ControlOutboxRecord:
    """单次 L1 控制周期四元组留痕：计划值 -> 下发值 -> 回执状态 -> 实测功率。"""
    idempotency_key: str
    plan_id: str
    site_id: str
    mode: ControlMode
    timestamp: pd.Timestamp
    planned_kw: float
    clamped_kw: float
    applied_kw: float
    measured_kw: Optional[float]
    status: Literal[
        "applied",
        "shadow_logged",
        "manual_skipped",
        "expired_dropped",
        "duplicate_skipped",
        "rejected",
        "blocked",
        "failed",
    ]
    tracking_error_kw: float = 0.0
    tracking_alarm: bool = False
    reasons: List[str] = field(default_factory=list)


class EdgeControlLoop:
    """L1 边缘实时跟踪控制器（真实调用 `adapter.write_power_setpoint`，支持 EdgeStore 持久化幂等）。"""

    def __init__(
        self,
        adapter: EMSAdapter,
        *,
        mode: ControlMode = "shadow",
        tracking_error_threshold_kw: float = 50.0,
        tracking_error_ratio: float = 0.10,
        edge_store: Optional[Any] = None,
    ) -> None:
        self.adapter = adapter
        self.mode: ControlMode = mode
        self.tracking_error_threshold_kw = float(tracking_error_threshold_kw)
        self.tracking_error_ratio = float(tracking_error_ratio)
        self._edge_store = edge_store
        self._seen_keys: Set[str] = set()
        self.outbox: List[ControlOutboxRecord] = []

    def _is_duplicate(self, key: str) -> bool:
        if key in self._seen_keys:
            return True
        if self._edge_store is not None and self._edge_store.has_idempotency_key(key):
            self._seen_keys.add(key)
            return True
        return False

    def _consume_key(self, rec: ControlOutboxRecord) -> None:
        self._seen_keys.add(rec.idempotency_key)
        if self._edge_store is not None:
            self._edge_store.record_outbox(
                idempotency_key=rec.idempotency_key,
                plan_id=rec.plan_id,
                site_id=rec.site_id,
                mode=rec.mode,
                ts_utc=pd.Timestamp(rec.timestamp).isoformat(),
                planned_kw=rec.planned_kw,
                clamped_kw=rec.clamped_kw,
                applied_kw=rec.applied_kw,
                measured_kw=rec.measured_kw,
                status=rec.status,
                tracking_error_kw=rec.tracking_error_kw,
                tracking_alarm=rec.tracking_alarm,
                reasons=rec.reasons,
                consume_key=True,
            )

    def set_mode(self, mode: ControlMode) -> None:
        if mode not in ("manual", "shadow", "auto"):
            raise ValueError(f"不支持的控制模式：{mode!r}")
        self.mode = mode

    @staticmethod
    def _clamp_bms_envelope(cmd: DispatchCommand) -> tuple[float, List[str]]:
        p = float(cmd.target_kw)
        reasons: List[str] = []
        if p > 0.0 and cmd.bms_allowed_discharge_kw is not None:
            lim = max(0.0, float(cmd.bms_allowed_discharge_kw))
            if p > lim + 1e-6:
                p = lim
                reasons.append(f"BMS 动态放电包络夹紧至 {lim:.1f} kW")
        elif p < 0.0 and cmd.bms_allowed_charge_kw is not None:
            lim = max(0.0, float(cmd.bms_allowed_charge_kw))
            if abs(p) > lim + 1e-6:
                p = -lim
                reasons.append(f"BMS 动态充电包络夹紧至 -{lim:.1f} kW")
        return p, reasons

    def execute_tick(
        self,
        cmd: DispatchCommand,
        *,
        now: Optional[pd.Timestamp] = None,
        measured_power_kw: Optional[float] = None,
    ) -> ControlOutboxRecord:
        ts = pd.Timestamp(now) if now is not None else pd.Timestamp.now()

        # 1. 幂等去重（内存 + EdgeStore SQLite 持久化双检查）
        if self._is_duplicate(cmd.idempotency_key):
            rec = ControlOutboxRecord(
                idempotency_key=cmd.idempotency_key,
                plan_id=cmd.plan_id,
                site_id=cmd.site_id,
                mode=self.mode,
                timestamp=ts,
                planned_kw=cmd.target_kw,
                clamped_kw=0.0,
                applied_kw=0.0,
                measured_kw=measured_power_kw,
                status="duplicate_skipped",
                reasons=["重复幂等键，已跳过重放"],
            )
            self.outbox.append(rec)
            return rec

        # 2. TTL 有效期校验（断网恢复后绝不补发过期指令）
        if ts > cmd.valid_to or ts < cmd.valid_from:
            rec = ControlOutboxRecord(
                idempotency_key=cmd.idempotency_key,
                plan_id=cmd.plan_id,
                site_id=cmd.site_id,
                mode=self.mode,
                timestamp=ts,
                planned_kw=cmd.target_kw,
                clamped_kw=0.0,
                applied_kw=0.0,
                measured_kw=measured_power_kw,
                status="expired_dropped",
                reasons=[f"指令不在有效窗口 [{cmd.valid_from}, {cmd.valid_to}] 内，已丢弃"],
            )
            self.outbox.append(rec)
            return rec

        # 3. 手动模式：立即释放自动下发权
        if self.mode == "manual":
            rec = ControlOutboxRecord(
                idempotency_key=cmd.idempotency_key,
                plan_id=cmd.plan_id,
                site_id=cmd.site_id,
                mode=self.mode,
                timestamp=ts,
                planned_kw=cmd.target_kw,
                clamped_kw=0.0,
                applied_kw=0.0,
                measured_kw=measured_power_kw,
                status="manual_skipped",
                reasons=["当前为手动模式（Manual），跳过自动下发"],
            )
            self.outbox.append(rec)
            return rec

        # 4. BMS 动态包络夹紧
        clamped_kw, reasons = self._clamp_bms_envelope(cmd)
        ttl_s = max(1, int((cmd.valid_to - ts).total_seconds()))

        # 5. Shadow 模式：只走 dry_run=True 过硬联锁仿真校验，绝不写设备
        if self.mode == "shadow":
            res: EMSCommandResult = self.adapter.write_power_setpoint(
                cmd.site_id,
                clamped_kw,
                ttl_s=ttl_s,
                actor=cmd.actor,
                dry_run=True,
            )
            rec = ControlOutboxRecord(
                idempotency_key=cmd.idempotency_key,
                plan_id=cmd.plan_id,
                site_id=cmd.site_id,
                mode=self.mode,
                timestamp=ts,
                planned_kw=cmd.target_kw,
                clamped_kw=clamped_kw,
                applied_kw=0.0,
                measured_kw=measured_power_kw,
                status="shadow_logged",
                reasons=reasons + list(res.interlock_reasons),
            )
            self._consume_key(rec)
            self.outbox.append(rec)
            return rec

        # 6. Auto 模式：真实调用适配器写入并做写后回读跟踪误差校验
        try:
            res = self.adapter.write_power_setpoint(
                cmd.site_id,
                clamped_kw,
                ttl_s=ttl_s,
                actor=cmd.actor,
                dry_run=False,
            )
        except Exception as exc:
            rec = ControlOutboxRecord(
                idempotency_key=cmd.idempotency_key,
                plan_id=cmd.plan_id,
                site_id=cmd.site_id,
                mode=self.mode,
                timestamp=ts,
                planned_kw=cmd.target_kw,
                clamped_kw=clamped_kw,
                applied_kw=0.0,
                measured_kw=measured_power_kw,
                status="failed",
                reasons=reasons + [f"写入异常：{type(exc).__name__}: {exc}"],
            )
            self.outbox.append(rec)
            return rec

        all_reasons = reasons + list(res.interlock_reasons)
        if not res.written:
            joined = " ".join(all_reasons)
            st_fail: Literal["rejected", "blocked", "failed"] = (
                "blocked" if ("看门狗" in joined or "TTL" in joined or "降级" in joined) else "rejected"
            )
            rec = ControlOutboxRecord(
                idempotency_key=cmd.idempotency_key,
                plan_id=cmd.plan_id,
                site_id=cmd.site_id,
                mode=self.mode,
                timestamp=ts,
                planned_kw=cmd.target_kw,
                clamped_kw=clamped_kw,
                applied_kw=0.0,
                measured_kw=measured_power_kw,
                status=st_fail,
                reasons=all_reasons,
            )
            self.outbox.append(rec)
            return rec

        tracking_err = 0.0
        tracking_alarm = False
        if measured_power_kw is not None:
            tracking_err = abs(float(measured_power_kw) - float(res.applied_kw))
            tol = max(self.tracking_error_threshold_kw, abs(res.applied_kw) * self.tracking_error_ratio)
            if tracking_err > tol + 1e-6:
                tracking_alarm = True
                all_reasons.append(
                    f"写后回读跟踪偏差超标：下发 {res.applied_kw:.1f} kW，"
                    f"实测 {measured_power_kw:.1f} kW（误差 {tracking_err:.1f} kW）"
                )

        rec = ControlOutboxRecord(
            idempotency_key=cmd.idempotency_key,
            plan_id=cmd.plan_id,
            site_id=cmd.site_id,
            mode=self.mode,
            timestamp=ts,
            planned_kw=cmd.target_kw,
            clamped_kw=clamped_kw,
            applied_kw=res.applied_kw,
            measured_kw=measured_power_kw,
            status="applied",
            tracking_error_kw=round(tracking_err, 2),
            tracking_alarm=tracking_alarm,
            reasons=all_reasons,
        )
        self._consume_key(rec)
        self.outbox.append(rec)
        return rec
