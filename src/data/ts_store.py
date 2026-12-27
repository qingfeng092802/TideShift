# -*- coding: utf-8 -*-
"""SQLite WAL 时序存储与链式哈希防篡改审计日志（零外部依赖）。

用于逐步替代全量 CSV 驻留内存与无序日志：
- meter_series：按 (site_id, ts) 主键增量写入与 O(log N) 区间查询；
- dispatch_runs：留存每次调度的口径版本、参数与报表 JSON；
- mpc_shadow_log：留存滚动 MPC 每拍规划/实发/状态快照；
- audit_log：链式 SHA-256 哈希，篡改任一行即可被 verify_audit_chain() 检出。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

import pandas as pd

_SCHEMA_VERSION = "2"
_MIGRATION_COLUMNS: Dict[str, tuple[tuple[str, str], ...]] = {
    "meter_series": (
        ("p_pcc_kw", "REAL"),
        ("p_pcs_kw", "REAL"),
        ("p_hvac_kw", "REAL"),
        ("soc", "REAL"),
        ("max_cell_temp_c", "REAL"),
        ("quality_flag", "TEXT DEFAULT 'GOOD'"),
        ("source_mode", "TEXT DEFAULT 'SIMULATED'"),
    ),
    "dispatch_runs": (
        ("horizon_hours", "REAL"),
        ("solver_status", "TEXT"),
        ("solve_ms", "REAL"),
        ("input_hash", "TEXT"),
        ("actor", "TEXT"),
    ),
    "mpc_shadow_log": (
        ("site_id", "TEXT DEFAULT 'default'"),
        ("mode", "TEXT DEFAULT 'shadow'"),
        ("clamped_kw", "REAL"),
        ("clamp_reason", "TEXT"),
        ("idempotency_key", "TEXT"),
        ("cmd_status", "TEXT DEFAULT 'SHADOW_ONLY'"),
        ("source_type", "TEXT DEFAULT 'simulated'"),
    ),
    "beliefs": (
        ("meta_json", "TEXT DEFAULT '{}'"),
    ),
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meter_series (
    site_id TEXT NOT NULL,
    ts TEXT NOT NULL,
    load_kw REAL NOT NULL,
    price_yuan_per_kwh REAL NOT NULL,
    ambient_temp_c REAL NOT NULL,
    source TEXT DEFAULT 'csv',
    PRIMARY KEY (site_id, ts)
);
CREATE TABLE IF NOT EXISTS dispatch_runs (
    run_id TEXT PRIMARY KEY,
    site_id TEXT NOT NULL,
    date TEXT NOT NULL,
    caliber_version INTEGER NOT NULL,
    params_json TEXT NOT NULL,
    report_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mpc_shadow_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    ts TEXT NOT NULL,
    planned_kw REAL NOT NULL,
    executed_kw REAL NOT NULL,
    soc REAL NOT NULL,
    temp_c REAL NOT NULL,
    grid_kw REAL NOT NULL,
    fallback_used INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mpc_run_ts ON mpc_shadow_log (run_id, ts);
CREATE TABLE IF NOT EXISTS audit_log (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    entry_hash TEXT NOT NULL,
    detail_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sites (
    site_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    config_json TEXT NOT NULL,
    timezone TEXT DEFAULT 'Asia/Shanghai',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sensors (
    sensor_id TEXT PRIMARY KEY,
    site_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    unit TEXT NOT NULL,
    resolution_min INTEGER DEFAULT 15,
    meta_json TEXT DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS beliefs (
    sensor_id TEXT NOT NULL,
    event_time TEXT NOT NULL,
    belief_time TEXT NOT NULL,
    horizon_s INTEGER NOT NULL,
    source TEXT NOT NULL,
    quantile REAL NOT NULL DEFAULT 0.5,
    value REAL NOT NULL,
    PRIMARY KEY (sensor_id, event_time, belief_time, source, quantile)
);
CREATE INDEX IF NOT EXISTS idx_beliefs_asof ON beliefs (sensor_id, event_time, belief_time);
"""


class TSStore:
    """线程安全的本地 SQLite WAL 时序与审计仓库。"""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        parent = os.path.dirname(os.path.abspath(db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False, timeout=30.0)
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.executescript(_SCHEMA)
        self._run_migrations()
        self._conn.commit()

    def _run_migrations(self) -> None:
        """幂等补齐 v2 扩展列并更新 schema_meta.schema_version（老库无损升迁）。"""
        for table, cols in _MIGRATION_COLUMNS.items():
            existing = {
                str(r[1]) for r in self._conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            for col_name, col_ddl in cols:
                if col_name not in existing:
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_ddl}")
        self._conn.execute(
            "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('schema_version', ?)",
            (_SCHEMA_VERSION,),
        )

    def schema_version(self) -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'schema_version'"
            ).fetchone()
        return str(row[0]) if row else "1"

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def upsert_meter_df(self, site_id: str, df: pd.DataFrame, *, source: str = "csv") -> int:
        required = {"timestamp", "load_kw", "price_yuan_per_kwh", "ambient_temp_c"}
        if not required.issubset(df.columns):
            raise ValueError(f"缺少必需列：{sorted(required - set(df.columns))}")
        rows = [
            (
                site_id,
                pd.Timestamp(t).isoformat(),
                float(lk),
                float(pr),
                float(at),
                source,
            )
            for t, lk, pr, at in zip(
                df["timestamp"],
                df["load_kw"],
                df["price_yuan_per_kwh"],
                df["ambient_temp_c"],
                strict=False,
            )
        ]
        with self._lock:
            self._conn.executemany(
                """
                INSERT INTO meter_series (site_id, ts, load_kw, price_yuan_per_kwh, ambient_temp_c, source)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(site_id, ts) DO UPDATE SET
                    load_kw=excluded.load_kw,
                    price_yuan_per_kwh=excluded.price_yuan_per_kwh,
                    ambient_temp_c=excluded.ambient_temp_c,
                    source=excluded.source
                """,
                rows,
            )
            self._conn.commit()
        return len(rows)

    def query_meter_df(
        self,
        site_id: str,
        start_ts: Optional[str] = None,
        end_ts: Optional[str] = None,
    ) -> pd.DataFrame:
        sql = "SELECT ts, load_kw, price_yuan_per_kwh, ambient_temp_c FROM meter_series WHERE site_id=?"
        params: List[Any] = [site_id]
        if start_ts is not None:
            sql += " AND ts >= ?"
            params.append(pd.Timestamp(start_ts).isoformat())
        if end_ts is not None:
            sql += " AND ts <= ?"
            params.append(pd.Timestamp(end_ts).isoformat())
        sql += " ORDER BY ts ASC"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        if not rows:
            return pd.DataFrame(columns=["timestamp", "load_kw", "price_yuan_per_kwh", "ambient_temp_c"])
        out = pd.DataFrame(rows, columns=["timestamp", "load_kw", "price_yuan_per_kwh", "ambient_temp_c"])
        out["timestamp"] = pd.to_datetime(out["timestamp"])
        return out

    def record_dispatch_run(
        self,
        *,
        run_id: str,
        site_id: str,
        date: str,
        caliber_version: int,
        params: Dict[str, Any],
        report: Dict[str, Any],
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO dispatch_runs
                    (run_id, site_id, date, caliber_version, params_json, report_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    site_id,
                    date,
                    int(caliber_version),
                    json.dumps(params, ensure_ascii=False, sort_keys=True),
                    json.dumps(report, ensure_ascii=False, sort_keys=True),
                    now,
                ),
            )
            meta_key = f"edge_plan_rev:{site_id}"
            rev_row = self._conn.execute(
                "SELECT value FROM schema_meta WHERE key = ?",
                (meta_key,),
            ).fetchone()
            nxt_rev = (int(rev_row[0]) if rev_row else 0) + 1
            self._conn.execute(
                "INSERT OR REPLACE INTO schema_meta (key, value) VALUES (?, ?)",
                (meta_key, str(nxt_rev)),
            )
            self._conn.commit()

    def append_shadow_rows(self, run_id: str, records: Sequence[Dict[str, Any]]) -> int:
        rows = [
            (
                run_id,
                str(r["timestamp"]),
                float(r["planned_p_kw"]),
                float(r["executed_p_kw"]),
                float(r.get("soc_after", r.get("soc", 0.0))),
                float(r.get("temp_after_c", r.get("temp_c", 0.0))),
                float(r.get("actual_grid_kw", r.get("grid_kw", 0.0))),
                1 if r.get("fallback_used") else 0,
            )
            for r in records
        ]
        with self._lock:
            self._conn.executemany(
                """
                INSERT INTO mpc_shadow_log
                    (run_id, ts, planned_kw, executed_kw, soc, temp_c, grid_kw, fallback_used)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            self._conn.commit()
        return len(rows)

    def append_audit(self, actor: str, action: str, detail: Dict[str, Any]) -> str:
        ts = datetime.now(timezone.utc).isoformat()
        detail_json = json.dumps(detail, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        payload_hash = hashlib.sha256(detail_json.encode("utf-8")).hexdigest()
        with self._lock:
            row = self._conn.execute("SELECT entry_hash FROM audit_log ORDER BY seq DESC LIMIT 1").fetchone()
            prev_hash = str(row[0]) if row else "0" * 64
            body = f"{prev_hash}|{ts}|{actor}|{action}|{payload_hash}"
            entry_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
            self._conn.execute(
                """
                INSERT INTO audit_log (ts, actor, action, payload_hash, prev_hash, entry_hash, detail_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (ts, actor, action, payload_hash, prev_hash, entry_hash, detail_json),
            )
            self._conn.commit()
        return entry_hash

    def latest_dispatch_run(self, site_id: str = "default") -> Optional[Dict[str, Any]]:
        """读取指定站点最近一次调度运行记录。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT run_id, date, report_json, created_at FROM dispatch_runs "
                "WHERE site_id=? ORDER BY rowid DESC LIMIT 1",
                (site_id,),
            ).fetchone()
        if not row:
            return None
        return {
            "run_id": str(row[0]),
            "date": str(row[1]),
            "report_json": str(row[2] or "{}"),
            "created_at": str(row[3] or ""),
        }

    def current_edge_plan_revision(self, site_id: str = "default") -> int:
        """只读读取当前边缘计划 revision（幂等零写入，仅在新 dispatch_run 入库时递增）。"""
        meta_key = f"edge_plan_rev:{site_id}"
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM schema_meta WHERE key = ?",
                (meta_key,),
            ).fetchone()
        return max(1, int(row[0])) if row else 1

    def verify_audit_chain(self) -> tuple[bool, int]:
        """校验整条链式审计哈希，返回 (是否完整, 记录条数)。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT ts, actor, action, payload_hash, prev_hash, entry_hash, detail_json "
                "FROM audit_log ORDER BY seq ASC"
            ).fetchall()
        expected_prev = "0" * 64
        for ts, actor, action, payload_hash, prev_hash, entry_hash, detail_json in rows:
            if prev_hash != expected_prev:
                return False, len(rows)
            if hashlib.sha256(detail_json.encode("utf-8")).hexdigest() != payload_hash:
                return False, len(rows)
            body = f"{prev_hash}|{ts}|{actor}|{action}|{payload_hash}"
            if hashlib.sha256(body.encode("utf-8")).hexdigest() != entry_hash:
                return False, len(rows)
            expected_prev = entry_hash
        return True, len(rows)

    # ---------------- Phase 3.4：多站资产与 Sensor/Belief 版本化模型 ----------------
    def register_site(
        self,
        site_id: str,
        name: str,
        *,
        config: Optional[Dict[str, Any]] = None,
        timezone_str: str = "Asia/Shanghai",
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO sites (site_id, name, config_json, timezone, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (site_id, name, json.dumps(config or {}, ensure_ascii=False, sort_keys=True), timezone_str, now),
            )
            self._conn.commit()

    def list_sites(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT site_id, name, config_json, timezone, created_at FROM sites ORDER BY site_id ASC"
            ).fetchall()
        return [
            {
                "site_id": str(r[0]),
                "name": str(r[1]),
                "config": json.loads(r[2] or "{}"),
                "timezone": str(r[3]),
                "created_at": str(r[4]),
            }
            for r in rows
        ]

    def register_sensor(
        self,
        sensor_id: str,
        site_id: str,
        kind: str,
        unit: str,
        *,
        resolution_min: int = 15,
        meta: Optional[Dict[str, Any]] = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO sensors (sensor_id, site_id, kind, unit, resolution_min, meta_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (sensor_id, site_id, kind, unit, int(resolution_min), json.dumps(meta or {}, ensure_ascii=False)),
            )
            self._conn.commit()

    def write_belief(
        self,
        sensor_id: str,
        event_time: str,
        belief_time: str,
        value: float,
        *,
        source: str = "forecaster",
        quantile: float = 0.5,
    ) -> None:
        et = pd.Timestamp(event_time)
        bt = pd.Timestamp(belief_time)
        horizon_s = int(round((et - bt).total_seconds()))
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO beliefs
                    (sensor_id, event_time, belief_time, horizon_s, source, quantile, value)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (sensor_id, et.isoformat(), bt.isoformat(), horizon_s, source, float(quantile), float(value)),
            )
            self._conn.commit()

    def query_beliefs_as_of(
        self,
        sensor_id: str,
        *,
        as_of: str,
        source: Optional[str] = None,
        quantile: float = 0.5,
    ) -> List[Dict[str, Any]]:
        """严格防未来泄漏查询：仅返回 belief_time <= as_of 时已知的最新预测版本。"""
        cutoff = pd.Timestamp(as_of).isoformat()
        sql = """
            SELECT event_time, belief_time, horizon_s, source, quantile, value
            FROM beliefs
            WHERE sensor_id = ? AND belief_time <= ? AND ABS(quantile - ?) < 1e-6
        """
        params: List[Any] = [sensor_id, cutoff, float(quantile)]
        if source is not None:
            sql += " AND source = ?"
            params.append(source)
        sql += " ORDER BY event_time ASC, belief_time ASC"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        # 每个 event_time 取不超过 as_of 的最晚 belief_time 版本
        latest: Dict[str, Dict[str, Any]] = {}
        for et, bt, hs, src, q, val in rows:
            latest[str(et)] = {
                "event_time": str(et),
                "belief_time": str(bt),
                "horizon_s": int(hs),
                "source": str(src),
                "quantile": float(q),
                "value": float(val),
            }
        return [latest[k] for k in sorted(latest)]
