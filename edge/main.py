# -*- coding: utf-8 -*-
"""独立边缘控制进程（1s IPO 循环，零 FastAPI / Web UI / LLM 依赖）。

运行边界：
- 仅使用标准库 http.server 暴露轻量 /healthz 与 Prometheus 文本格式 /metrics；
- 双重启用门控：必须同时满足 EDGE_CONTROL_ENABLED=true 与 control_mode == "auto" 才下发写寄存器；
- 复用 src.engine.edge_control_loop.arbitrate_priority_stack 与 SunSpecModbusAdapter。
"""
from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

from src.adapters.sunspec_modbus import SunSpecModbusAdapter, SunSpecTickResult
from src.engine.edge_control_loop import (
    ControlMode,
    EdgeSnapshot,
    PriorityDecision,
    arbitrate_priority_stack,
    edge_control_enabled_from_env,
)


@dataclass
class EdgeMetrics:
    cycles_total: int = 0
    writes_total: int = 0
    verify_failures_total: int = 0
    last_cycle_ms: float = 0.0
    last_target_kw: float = 0.0
    last_active_layer: str = "P4"
    last_verify_status: str = "idle"
    degraded_to_manual: bool = False


class EdgeRuntime:
    """1s IPO 边缘控制运行时（可无 HTTP 独立单步驱动，便于 HIL 与单测闭环）。"""

    def __init__(
        self,
        adapter: SunSpecModbusAdapter,
        *,
        control_mode: ControlMode = "shadow",
        env_enabled: Optional[bool] = None,
        watchdog_timeout_s: float = 5.0,
        export_limit_kw: float = 0.0,
        allow_backfeed: bool = False,
        demand_cap_kw: Optional[float] = None,
    ) -> None:
        self.adapter = adapter
        self.control_mode: ControlMode = control_mode
        self.env_enabled = edge_control_enabled_from_env() if env_enabled is None else bool(env_enabled)
        self.watchdog_timeout_s = float(watchdog_timeout_s)
        self.export_limit_kw = float(export_limit_kw)
        self.allow_backfeed = bool(allow_backfeed)
        self.demand_cap_kw = demand_cap_kw
        self.metrics = EdgeMetrics()
        self._lock = threading.Lock()
        self.last_decision: Optional[PriorityDecision] = None
        self.last_tick_result: Optional[SunSpecTickResult] = None

    @property
    def can_write_hardware(self) -> bool:
        return bool(self.env_enabled and self.control_mode == "auto" and not self.adapter.degraded_to_manual)

    def run_cycle(
        self,
        *,
        p_load_kw: float,
        allowed_charge_kw: float,
        allowed_discharge_kw: float,
        fault_bitmap: int = 0,
        estop_active: bool = False,
        active_dr_kw: Optional[float] = None,
        l2_plan_kw: float = 0.0,
        telemetry_age_s: Optional[float] = None,
        soc_override: Optional[float] = None,
        demand_15m_avg_kw: float = 0.0,
    ) -> tuple[PriorityDecision, SunSpecTickResult]:
        """执行单拍 1s IPO：INPUT -> PROCESS_IMAGE -> CONTROLLER(P0-P4) -> OUTPUT(非阻塞写/回读)。"""
        t0 = time.perf_counter()
        # Phase 1: INPUT
        soc = 0.5
        age_s = telemetry_age_s
        read_failed = False
        try:
            st = self.adapter.read_storage_state()
            soc = float(st["soc"]) if soc_override is None else float(soc_override)
            if age_s is None:
                age_s = max(0.0, time.monotonic() - self.adapter.last_good_hb)
        except Exception:
            read_failed = True
            soc = 0.5 if soc_override is None else float(soc_override)
            age_s = max(self.watchdog_timeout_s + 1.0, time.monotonic() - self.adapter.last_good_hb)

        # Phase 2: PROCESS_IMAGE (冻结不可变快照)
        snap = EdgeSnapshot(
            ts_utc=datetime.now(timezone.utc).isoformat(),
            telemetry_age_s=float(age_s),
            p_load_kw=float(p_load_kw),
            soc=soc,
            allowed_charge_kw=float(allowed_charge_kw),
            allowed_discharge_kw=float(allowed_discharge_kw),
            fault_bitmap=int(fault_bitmap),
            estop_active=bool(estop_active),
            active_dr_kw=active_dr_kw,
            l2_plan_kw=float(l2_plan_kw),
            demand_15m_avg_kw=float(demand_15m_avg_kw),
            demand_cap_kw=self.demand_cap_kw,
            export_limit_kw=self.export_limit_kw,
            allow_backfeed=self.allow_backfeed,
            watchdog_timeout_s=self.watchdog_timeout_s,
        )

        # Phase 3: CONTROLLER (P0-P4 固定优先级仲裁)
        decision = arbitrate_priority_stack(snap)

        # Phase 4: OUTPUT (双重门控 + 非阻塞本拍写下拍回读)
        dry_run = not self.can_write_hardware
        if read_failed:
            res = SunSpecTickResult(
                requested_kw=decision.target_kw,
                written=False,
                verify_status="read_failed",
                verify_error_kw=0.0,
                consecutive_failures=self.adapter.consecutive_verify_failures,
                degraded_to_manual=self.adapter.degraded_to_manual,
                pending_verify_kw=self.adapter.pending_verify_kw,
                alarms=["遥测读取失败，跳过写入并维持失联保护"],
            )
        elif decision.release_control and not dry_run:
            self.adapter.release_control()
            res = SunSpecTickResult(
                requested_kw=0.0,
                written=True,
                verify_status="released",
                verify_error_kw=self.adapter.last_verify_error_kw,
                consecutive_failures=self.adapter.consecutive_verify_failures,
                degraded_to_manual=self.adapter.degraded_to_manual,
                pending_verify_kw=None,
                alarms=list(decision.reasons),
            )
        else:
            res = self.adapter.apply_setpoint_nonblocking(decision.target_kw, dry_run=dry_run)

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        with self._lock:
            self.last_decision = decision
            self.last_tick_result = res
            self.metrics.cycles_total += 1
            if res.written:
                self.metrics.writes_total += 1
            self.metrics.verify_failures_total = self.adapter.consecutive_verify_failures
            self.metrics.last_cycle_ms = round(elapsed_ms, 3)
            self.metrics.last_target_kw = decision.target_kw
            self.metrics.last_active_layer = decision.active_layer
            self.metrics.last_verify_status = res.verify_status
            self.metrics.degraded_to_manual = self.adapter.degraded_to_manual
            if self.adapter.degraded_to_manual:
                self.control_mode = "manual"
        return decision, res

    def health_payload(self) -> dict:
        with self._lock:
            return {
                "ok": not self.metrics.degraded_to_manual,
                "mode": self.control_mode,
                "env_enabled": self.env_enabled,
                "can_write_hardware": self.can_write_hardware,
                "cycles_total": self.metrics.cycles_total,
                "last_cycle_ms": self.metrics.last_cycle_ms,
                "last_active_layer": self.metrics.last_active_layer,
                "last_verify_status": self.metrics.last_verify_status,
                "degraded_to_manual": self.metrics.degraded_to_manual,
            }

    def prometheus_metrics(self) -> str:
        with self._lock:
            m = self.metrics
            lines = [
                "# HELP tideshift_edge_cycles_total Total 1s IPO cycles executed.",
                "# TYPE tideshift_edge_cycles_total counter",
                f"tideshift_edge_cycles_total {m.cycles_total}",
                "# HELP tideshift_edge_writes_total Total Modbus write cycles executed.",
                "# TYPE tideshift_edge_writes_total counter",
                f"tideshift_edge_writes_total {m.writes_total}",
                "# HELP tideshift_edge_verify_failures Consecutive readback verify failures.",
                "# TYPE tideshift_edge_verify_failures gauge",
                f"tideshift_edge_verify_failures {m.verify_failures_total}",
                "# HELP tideshift_edge_last_cycle_ms Duration of the latest IPO cycle in ms.",
                "# TYPE tideshift_edge_last_cycle_ms gauge",
                f"tideshift_edge_last_cycle_ms {m.last_cycle_ms}",
                "# HELP tideshift_edge_last_target_kw Latest arbitrated power target in kW.",
                "# TYPE tideshift_edge_last_target_kw gauge",
                f"tideshift_edge_last_target_kw {m.last_target_kw}",
                "# HELP tideshift_edge_degraded_to_manual 1 if degraded to manual after verify alarms.",
                "# TYPE tideshift_edge_degraded_to_manual gauge",
                f"tideshift_edge_degraded_to_manual {1 if m.degraded_to_manual else 0}",
            ]
        return "\n".join(lines) + "\n"


def create_status_server(runtime: EdgeRuntime, *, host: str = "127.0.0.1", port: int = 9108) -> ThreadingHTTPServer:
    """使用标准库 http.server 暴露 /healthz 与 /metrics（零 FastAPI 依赖）。"""

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path.startswith("/healthz"):
                body = json.dumps(runtime.health_payload(), ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path.startswith("/metrics"):
                body = runtime.prometheus_metrics().encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            del format, args

    return ThreadingHTTPServer((host, int(port)), _Handler)


def main() -> None:  # pragma: no cover
    """独立边缘控制进程入口（需安装可选依赖 pymodbus 连接真实或 HIL TCP 端口）。"""
    try:
        from pymodbus.client import ModbusTcpClient  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError("运行边缘进程需要可选依赖 pymodbus：pip install -e '.[edge]'") from exc

    host = os.getenv("EDGE_MODBUS_HOST", "127.0.0.1")
    port = int(os.getenv("EDGE_MODBUS_PORT", "5020"))
    unit_id = int(os.getenv("EDGE_MODBUS_UNIT_ID", "1"))
    mode_raw = os.getenv("EDGE_CONTROL_MODE", "shadow").strip().lower()
    mode: ControlMode = mode_raw if mode_raw in ("manual", "shadow", "auto") else "shadow"  # type: ignore[assignment]
    watchdog_s = float(os.getenv("EDGE_WATCHDOG_TIMEOUT_S", "5.0"))
    metrics_port = int(os.getenv("EDGE_METRICS_PORT", "9108"))

    cli = ModbusTcpClient(host=host, port=port)
    cli.connect()
    env_en = edge_control_enabled_from_env()
    adapter = SunSpecModbusAdapter(cli, unit_id=unit_id, write_enabled=(env_en and mode == "auto"))
    runtime = EdgeRuntime(adapter, control_mode=mode, env_enabled=env_en, watchdog_timeout_s=watchdog_s)

    srv = create_status_server(runtime, host="0.0.0.0", port=metrics_port)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        while True:
            t0 = time.monotonic()
            runtime.run_cycle(p_load_kw=0.0, allowed_charge_kw=0.0, allowed_discharge_kw=0.0, l2_plan_kw=0.0)
            sleep_s = max(0.0, 1.0 - (time.monotonic() - t0))
            time.sleep(sleep_s)
    except KeyboardInterrupt:
        try:
            adapter.release_control()
        finally:
            srv.shutdown()
            cli.close()


if __name__ == "__main__":  # pragma: no cover
    main()
