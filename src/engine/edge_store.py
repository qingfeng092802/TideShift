# -*- coding: utf-8 -*-
"""边缘进程独立 SQLite WAL 持久化存储与跨区 HMAC-SHA256 计划签名/验签。

与管理区 tideshift_ts.sqlite 物理隔离（单写主原则）：
- edge_active_plans：签名有效 L2 计划与单调递增 revision 防重放；
- edge_command_outbox：持久化 idempotency_key 与执行状态（重启不丢幂等）；
- edge_comm_stats：记录真实 Modbus 读写 ok/latency_ms，供计算通信可用率。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

_EDGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS edge_active_plans (
    plan_id TEXT PRIMARY KEY,
    site_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    issued_at_utc TEXT NOT NULL,
    valid_from_utc TEXT NOT NULL,
    valid_to_utc TEXT NOT NULL,
    targets_json TEXT NOT NULL,
    signature TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    created_at_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_edge_plans_rev ON edge_active_plans (site_id, revision DESC);

CREATE TABLE IF NOT EXISTS edge_command_outbox (
    idempotency_key TEXT PRIMARY KEY,
    plan_id TEXT NOT NULL,
    site_id TEXT NOT NULL,
    mode TEXT NOT NULL,
    ts_utc TEXT NOT NULL,
    planned_kw REAL NOT NULL,
    clamped_kw REAL NOT NULL,
    applied_kw REAL NOT NULL,
    measured_kw REAL,
    status TEXT NOT NULL,
    tracking_error_kw REAL NOT NULL DEFAULT 0.0,
    tracking_alarm INTEGER NOT NULL DEFAULT 0,
    reasons_json TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS edge_comm_stats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_utc TEXT NOT NULL,
    ok INTEGER NOT NULL,
    latency_ms REAL NOT NULL
);
"""


def _parse_utc(ts_str: str) -> datetime:
    s = str(ts_str).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _canonical_plan_payload(plan: Dict[str, Any]) -> bytes:
    core = {
        "plan_id": str(plan["plan_id"]),
        "site_id": str(plan["site_id"]),
        "revision": int(plan["revision"]),
        "issued_at_utc": str(plan["issued_at_utc"]),
        "valid_from_utc": str(plan["valid_from_utc"]),
        "valid_to_utc": str(plan["valid_to_utc"]),
        "targets_kw": [float(x) for x in plan["targets_kw"]],
    }
    return json.dumps(core, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sign_edge_plan(plan: Dict[str, Any], secret: str) -> Dict[str, Any]:
    """使用 HMAC-SHA256 对 L2 下发计划签名并返回带 signature 的副本。"""
    if not secret:
        raise ValueError("签名密钥不能为空")
    payload = _canonical_plan_payload(plan)
    sig = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    out = dict(plan)
    out["signature"] = sig
    return out


def verify_edge_plan(
    plan: Dict[str, Any],
    secret: str,
    *,
    now_utc: Optional[datetime] = None,
    last_revision: int = 0,
    max_clock_skew_s: float = 5.0,
) -> Tuple[bool, str]:
    """校验计划签名、revision 单调递增、时钟漂移 <= 5s 与当前时间有效窗。"""
    if not secret:
        return False, "缺少验签密钥"
    try:
        sig_given = str(plan.get("signature", ""))
        payload = _canonical_plan_payload(plan)
        sig_expect = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig_given.encode("utf-8"), sig_expect.encode("utf-8")):
            return False, "HMAC 签名校验失败"
        rev = int(plan["revision"])
        if rev <= int(last_revision):
            return False, f"revision 非严格递增（{rev} <= {last_revision}），疑似重放"
        now = now_utc.astimezone(timezone.utc) if now_utc is not None else datetime.now(timezone.utc)
        issued = _parse_utc(str(plan["issued_at_utc"]))
        valid_from = _parse_utc(str(plan["valid_from_utc"]))
        valid_to = _parse_utc(str(plan["valid_to_utc"]))
        if abs((now - issued).total_seconds()) > float(max_clock_skew_s):
            return False, f"时钟漂移超限（|now - issued| > {max_clock_skew_s}s）"
        if not (valid_from <= now <= valid_to):
            return False, "计划不在有效时间窗 [valid_from_utc, valid_to_utc] 内"
        if not plan.get("targets_kw"):
            return False, "targets_kw 为空"
        return True, "ok"
    except (KeyError, TypeError, ValueError) as exc:
        return False, f"计划格式非法：{exc}"


class EdgeStore:
    """边缘侧独立 SQLite WAL 持久化仓库（单写主）。"""

    def __init__(self, db_path: str = "edge_buffer.sqlite") -> None:
        self.db_path = db_path
        parent = os.path.dirname(os.path.abspath(db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False, timeout=30.0)
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.executescript(_EDGE_SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def latest_revision(self, site_id: str = "default") -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT MAX(revision) FROM edge_active_plans WHERE site_id=?",
                (site_id,),
            ).fetchone()
        return int(row[0]) if row and row[0] is not None else 0

    def ingest_signed_plan(
        self,
        plan: Dict[str, Any],
        secret: str,
        *,
        now_utc: Optional[datetime] = None,
        max_clock_skew_s: float = 5.0,
    ) -> Tuple[bool, str]:
        site_id = str(plan.get("site_id", "default"))
        ok, reason = verify_edge_plan(
            plan,
            secret,
            now_utc=now_utc,
            last_revision=self.latest_revision(site_id),
            max_clock_skew_s=max_clock_skew_s,
        )
        if not ok:
            return False, reason
        now_iso = (now_utc or datetime.now(timezone.utc)).isoformat()
        with self._lock:
            self._conn.execute(
                "UPDATE edge_active_plans SET status='SUPERSEDED' WHERE site_id=? AND status='ACTIVE'",
                (site_id,),
            )
            self._conn.execute(
                """
                INSERT INTO edge_active_plans
                    (plan_id, site_id, revision, issued_at_utc, valid_from_utc, valid_to_utc,
                     targets_json, signature, status, created_at_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?)
                """,
                (
                    str(plan["plan_id"]),
                    site_id,
                    int(plan["revision"]),
                    str(plan["issued_at_utc"]),
                    str(plan["valid_from_utc"]),
                    str(plan["valid_to_utc"]),
                    json.dumps([float(x) for x in plan["targets_kw"]]),
                    str(plan["signature"]),
                    now_iso,
                ),
            )
            self._conn.commit()
        return True, "ok"

    def get_active_plan_target(
        self,
        site_id: str = "default",
        *,
        now_utc: Optional[datetime] = None,
        slot_seconds: int = 900,
    ) -> Tuple[Optional[float], str]:
        """读取当前时刻有效的 L2 槽位功率；无有效计划返回 (None, 'NO_VALID_PLAN')。"""
        now = now_utc.astimezone(timezone.utc) if now_utc is not None else datetime.now(timezone.utc)
        with self._lock:
            row = self._conn.execute(
                "SELECT plan_id, valid_from_utc, valid_to_utc, targets_json "
                "FROM edge_active_plans WHERE site_id=? AND status='ACTIVE' ORDER BY revision DESC LIMIT 1",
                (site_id,),
            ).fetchone()
        if not row:
            return None, "NO_VALID_PLAN"
        _plan_id, vf_str, vt_str, targets_json = row
        vf = _parse_utc(str(vf_str))
        vt = _parse_utc(str(vt_str))
        if not (vf <= now <= vt):
            return None, "NO_VALID_PLAN"
        targets = [float(x) for x in json.loads(str(targets_json))]
        if not targets:
            return None, "NO_VALID_PLAN"
        idx = int((now - vf).total_seconds() // max(1, int(slot_seconds)))
        idx = max(0, min(len(targets) - 1, idx))
        return targets[idx], "ACTIVE"

    def has_idempotency_key(self, key: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM edge_command_outbox WHERE idempotency_key=? LIMIT 1",
                (key,),
            ).fetchone()
        return row is not None

    def record_outbox(
        self,
        *,
        idempotency_key: str,
        plan_id: str,
        site_id: str,
        mode: str,
        ts_utc: str,
        planned_kw: float,
        clamped_kw: float,
        applied_kw: float,
        measured_kw: Optional[float],
        status: str,
        tracking_error_kw: float = 0.0,
        tracking_alarm: bool = False,
        reasons: Optional[List[str]] = None,
        consume_key: bool = True,
    ) -> None:
        if not consume_key:
            return
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO edge_command_outbox
                    (idempotency_key, plan_id, site_id, mode, ts_utc, planned_kw, clamped_kw,
                     applied_kw, measured_kw, status, tracking_error_kw, tracking_alarm, reasons_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    idempotency_key,
                    plan_id,
                    site_id,
                    mode,
                    ts_utc,
                    float(planned_kw),
                    float(clamped_kw),
                    float(applied_kw),
                    None if measured_kw is None else float(measured_kw),
                    status,
                    float(tracking_error_kw),
                    1 if tracking_alarm else 0,
                    json.dumps(list(reasons or []), ensure_ascii=False),
                ),
            )
            self._conn.commit()

    def record_comm(self, ok: bool, latency_ms: float) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self._conn.execute(
                "INSERT INTO edge_comm_stats (ts_utc, ok, latency_ms) VALUES (?, ?, ?)",
                (now_iso, 1 if ok else 0, float(latency_ms)),
            )
            self._conn.commit()

    def comm_summary(self) -> Dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*), SUM(ok) FROM edge_comm_stats"
            ).fetchone()
            recent = self._conn.execute(
                "SELECT ok FROM edge_comm_stats ORDER BY id DESC LIMIT 20"
            ).fetchall()
        total = int(row[0] or 0)
        ok_cnt = int(row[1] or 0)
        consec_fail = 0
        for (ok_flag,) in recent:
            if int(ok_flag) == 0:
                consec_fail += 1
            else:
                break
        avail = (ok_cnt / total) * 100.0 if total > 0 else 0.0
        return {
            "total": total,
            "ok_count": ok_cnt,
            "availability_pct": round(avail, 2),
            "consecutive_failures": consec_fail,
        }
