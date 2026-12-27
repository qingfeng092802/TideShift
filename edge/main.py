# -*- coding: utf-8 -*-
"""独立边缘控制进程（1s IPO 循环，零 FastAPI / Web UI / LLM 依赖）。

运行边界：
- 仅使用标准库 http.server 暴露轻量 /healthz 与 Prometheus 文本格式 /metrics；
- 默认绑定 EDGE_METRICS_HOST=127.0.0.1；降级 manual 或连续通信失败时 /healthz 返回 503；
- 双重启用门控：必须同时满足 EDGE_CONTROL_ENABLED=true 与 control_mode == "auto" 才下发写寄存器；
- 复用 EdgeStore（独立 edge_buffer.sqlite WAL）读取签名 L2 计划与记录真实通信可用率。
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Optional

from src.adapters.sunspec_modbus import SunSpecModbusAdapter, SunSpecTickResult
from src.engine.edge_control_loop import (
    ControlMode,
    EdgeSnapshot,
    PriorityDecision,
    arbitrate_priority_stack,
    edge_control_enabled_from_env,
)
from src.engine.edge_store import EdgeStore


@dataclass
class EdgeMetrics:
    cycles_total: int = 0
    writes_total: int = 0
    verify_failures_total: int = 0
    comm_consecutive_failures: int = 0
    last_cycle_ms: float = 0.0
    last_target_kw: float = 0.0
    last_active_layer: str = "P4"
    last_verify_status: str = "idle"
    last_plan_status: str = "NO_VALID_PLAN"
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
        edge_store: Optional[EdgeStore] = None,
        site_id: str = "default",
    ) -> None:
        self.adapter = adapter
        self.control_mode: ControlMode = control_mode
        self.env_enabled = edge_control_enabled_from_env() if env_enabled is None else bool(env_enabled)
        self.watchdog_timeout_s = float(watchdog_timeout_s)
        self.export_limit_kw = float(export_limit_kw)
        self.allow_backfeed = bool(allow_backfeed)
        self.demand_cap_kw = demand_cap_kw
        self.edge_store = edge_store
        self.site_id = site_id
        if self.edge_store is not None and self.adapter._comm_recorder is None:
            self.adapter._comm_recorder = self.edge_store.record_comm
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
        allowed_charge_kw: Optional[float] = None,
        allowed_discharge_kw: Optional[float] = None,
        fault_bitmap: int = 0,
        estop_active: bool = False,
        active_dr_kw: Optional[float] = None,
        l2_plan_kw: Optional[float] = None,
        telemetry_age_s: Optional[float] = None,
        soc_override: Optional[float] = None,
        demand_15m_avg_kw: float = 0.0,
        now_utc: Optional[datetime] = None,
    ) -> tuple[PriorityDecision, SunSpecTickResult]:
        """执行单拍 1s IPO：INPUT -> PROCESS_IMAGE -> CONTROLLER(P0-P4) -> OUTPUT(非阻塞写/回读)。"""
        t0 = time.perf_counter()
        # Phase 1: INPUT
        soc = 0.5
        w_max_kw = 0.0
        age_s = telemetry_age_s
        read_failed = False
        try:
            st = self.adapter.read_storage_state()
            soc = float(st["soc"]) if soc_override is None else float(soc_override)
            w_max_kw = float(st["w_cha_max_kw"])
            if age_s is None:
                age_s = max(0.0, time.monotonic() - self.adapter.last_good_hb)
            self.metrics.comm_consecutive_failures = 0
        except Exception:
            read_failed = True
            self.metrics.comm_consecutive_failures += 1
            soc = 0.5 if soc_override is None else float(soc_override)
            age_s = max(self.watchdog_timeout_s + 1.0, time.monotonic() - self.adapter.last_good_hb)

        eff_chg_kw = w_max_kw if allowed_charge_kw is None else float(allowed_charge_kw)
        eff_dis_kw = w_max_kw if allowed_discharge_kw is None else float(allowed_discharge_kw)

        if l2_plan_kw is not None:
            eff_l2_kw = float(l2_plan_kw)
            plan_status = "EXTERNAL_OVERRIDE"
        elif self.edge_store is not None:
            slot_kw, plan_status = self.edge_store.get_active_plan_target(self.site_id, now_utc=now_utc)
            eff_l2_kw = float(slot_kw) if slot_kw is not None else 0.0
        else:
            eff_l2_kw = 0.0
            plan_status = "NO_VALID_PLAN"

        # Phase 2: PROCESS_IMAGE (冻结不可变快照)
        snap = EdgeSnapshot(
            ts_utc=(now_utc or datetime.now(timezone.utc)).isoformat(),
            telemetry_age_s=float(age_s),
            p_load_kw=float(p_load_kw),
            soc=soc,
            allowed_charge_kw=eff_chg_kw,
            allowed_discharge_kw=eff_dis_kw,
            fault_bitmap=int(fault_bitmap),
            estop_active=bool(estop_active),
            active_dr_kw=active_dr_kw,
            l2_plan_kw=eff_l2_kw,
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
            self.metrics.last_plan_status = plan_status
            self.metrics.degraded_to_manual = self.adapter.degraded_to_manual
            if self.adapter.degraded_to_manual:
                self.control_mode = "manual"
        return decision, res

    def is_healthy(self) -> bool:
        with self._lock:
            return (not self.metrics.degraded_to_manual) and (self.metrics.comm_consecutive_failures < 3)

    def health_payload(self) -> dict:
        with self._lock:
            healthy = (not self.metrics.degraded_to_manual) and (self.metrics.comm_consecutive_failures < 3)
            comm = self.edge_store.comm_summary() if self.edge_store is not None else None
            return {
                "ok": healthy,
                "mode": self.control_mode,
                "env_enabled": self.env_enabled,
                "can_write_hardware": self.can_write_hardware,
                "cycles_total": self.metrics.cycles_total,
                "comm_consecutive_failures": self.metrics.comm_consecutive_failures,
                "last_cycle_ms": self.metrics.last_cycle_ms,
                "last_active_layer": self.metrics.last_active_layer,
                "last_verify_status": self.metrics.last_verify_status,
                "last_plan_status": self.metrics.last_plan_status,
                "degraded_to_manual": self.metrics.degraded_to_manual,
                "comm_stats": comm,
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
                "# HELP tideshift_edge_comm_consecutive_failures Consecutive telemetry read failures.",
                "# TYPE tideshift_edge_comm_consecutive_failures gauge",
                f"tideshift_edge_comm_consecutive_failures {m.comm_consecutive_failures}",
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


def create_status_server(
    runtime: EdgeRuntime,
    *,
    host: Optional[str] = None,
    port: int = 9108,
) -> ThreadingHTTPServer:
    """使用标准库 http.server 暴露 /healthz（失健康返回 503）与 /metrics（零 FastAPI 依赖）。"""
    bind_host = host if host is not None else os.getenv("EDGE_METRICS_HOST", "127.0.0.1")

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path.startswith("/healthz"):
                payload = runtime.health_payload()
                code = 200 if payload["ok"] else 503
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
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

    return ThreadingHTTPServer((bind_host, int(port)), _Handler)


def pull_latest_edge_plan(
    api_base_url: str,
    *,
    edge_token: str,
    signing_secret: str,
    edge_store: EdgeStore,
    site_id: str = "default",
    timeout_s: float = 5.0,
) -> tuple[bool, str]:
    """从管理区只读拉取最新 HMAC-SHA256 签名计划并验签写入 EdgeStore。"""
    base = str(api_base_url or "").strip().rstrip("/")
    if not base or not signing_secret:
        return False, "缺少 api_base_url 或 signing_secret"
    qs = urllib.parse.urlencode({"site_id": site_id})
    url = f"{base}/api/edge/plans/latest?{qs}"
    headers = {"Accept": "application/json"}
    if edge_token:
        headers["X-Edge-Token"] = edge_token
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=float(timeout_s)) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    plan = data.get("plan")
    if not plan:
        return False, str(data.get("status") or "NO_VALID_PLAN")
    return edge_store.ingest_signed_plan(plan, signing_secret)


def run_edge_loop(
    runtime: EdgeRuntime,
    *,
    stop_event: Optional[threading.Event] = None,
    interval_s: float = 1.0,
    load_provider: Optional[Callable[[], float]] = None,
) -> None:
    """驱动 1s IPO 主循环：从适配器/本地遥测与 EdgeStore 签名计划取数，无全 0 硬编码。"""
    stopper = stop_event or threading.Event()
    default_load_kw = float(os.getenv("EDGE_DEFAULT_LOAD_KW", "0.0"))
    while not stopper.is_set():
        t0 = time.monotonic()
        p_load = float(load_provider()) if load_provider is not None else default_load_kw
        runtime.run_cycle(p_load_kw=p_load)
        rem = max(0.0, float(interval_s) - (time.monotonic() - t0))
        stopper.wait(rem)


def main() -> None:  # pragma: no cover
    """独立边缘控制进程入口（需安装 requirements-hil.txt 连接真实或 HIL TCP 端口）。"""
    try:
        from pymodbus.client import ModbusTcpClient  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError("运行边缘进程需要可选依赖 pymodbus：pip install -r requirements-hil.txt") from exc

    host = os.getenv("EDGE_MODBUS_HOST", "127.0.0.1")
    port = int(os.getenv("EDGE_MODBUS_PORT", "5020"))
    unit_id = int(os.getenv("EDGE_MODBUS_UNIT_ID", "1"))
    mode_raw = os.getenv("EDGE_CONTROL_MODE", "shadow").strip().lower()
    mode: ControlMode = mode_raw if mode_raw in ("manual", "shadow", "auto") else "shadow"  # type: ignore[assignment]
    watchdog_s = float(os.getenv("EDGE_WATCHDOG_TIMEOUT_S", "5.0"))
    metrics_port = int(os.getenv("EDGE_METRICS_PORT", "9108"))
    edge_db = os.getenv("EDGE_BUFFER_DB_PATH", "edge_buffer.sqlite")

    store = EdgeStore(edge_db)
    cli = ModbusTcpClient(host=host, port=port)
    cli.connect()
    env_en = edge_control_enabled_from_env()
    adapter = SunSpecModbusAdapter(
        cli, unit_id=unit_id, write_enabled=(env_en and mode == "auto"), comm_recorder=store.record_comm
    )
    runtime = EdgeRuntime(
        adapter,
        control_mode=mode,
        env_enabled=env_en,
        watchdog_timeout_s=watchdog_s,
        edge_store=store,
        site_id=os.getenv("EDGE_SITE_ID", "default"),
    )

    srv = create_status_server(runtime, port=metrics_port)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    stop_ev = threading.Event()
    plan_url = (os.getenv("EDGE_PLAN_API_URL") or "").strip()
    plan_tok = (os.getenv("EDGE_PLAN_API_TOKEN") or "").strip()
    plan_sec = (os.getenv("EDGE_PLAN_SIGNING_SECRET") or "").strip()
    if plan_url and plan_sec:
        poll_s = max(5.0, float(os.getenv("EDGE_PLAN_POLL_INTERVAL_S", "30.0")))
        site_id = os.getenv("EDGE_SITE_ID", "default")

        def _plan_poll_loop() -> None:
            while not stop_ev.is_set():
                try:
                    pull_latest_edge_plan(
                        plan_url,
                        edge_token=plan_tok,
                        signing_secret=plan_sec,
                        edge_store=store,
                        site_id=site_id,
                    )
                except Exception:
                    pass
                stop_ev.wait(poll_s)

        threading.Thread(target=_plan_poll_loop, daemon=True, name="edge-plan-poller").start()
    try:
        run_edge_loop(runtime, stop_event=stop_ev)
    except KeyboardInterrupt:
        stop_ev.set()
        try:
            adapter.release_control()
        finally:
            srv.shutdown()
            cli.close()
            store.close()


if __name__ == "__main__":  # pragma: no cover
    main()
