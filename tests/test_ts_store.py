# -*- coding: utf-8 -*-
"""Phase 2.4 验收测试：SQLite WAL 时序存储与链式哈希审计日志。"""
from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd

from src.data.ts_store import TSStore


def _sample_df(n: int = 96) -> pd.DataFrame:
    ts = pd.date_range("2024-07-15", periods=n, freq="15min")
    return pd.DataFrame({
        "timestamp": ts,
        "load_kw": np.linspace(1000.0, 1500.0, n),
        "price_yuan_per_kwh": np.full(n, 0.8),
        "ambient_temp_c": np.full(n, 28.0),
    })


def test_ts_store_upsert_query_and_audit_tamper_detection(tmp_path):
    db = str(tmp_path / "tideshift.sqlite")
    store = TSStore(db)
    try:
        df = _sample_df(96)
        assert store.upsert_meter_df("site-a", df) == 96
        # 幂等 upsert 不产生重复行
        assert store.upsert_meter_df("site-a", df) == 96
        out = store.query_meter_df("site-a", "2024-07-15 00:00", "2024-07-15 23:45")
        assert len(out) == 96

        store.record_dispatch_run(
            run_id="r1", site_id="site-a", date="2024-07-15",
            caliber_version=2, params={"soc_min": 20}, report={"net": 1336.51},
        )
        store.append_shadow_rows("r1", [{
            "timestamp": "2024-07-15T00:00:00", "planned_p_kw": 100.0, "executed_p_kw": 90.0,
            "soc_after": 0.5, "temp_after_c": 29.0, "actual_grid_kw": 1200.0, "fallback_used": False,
        }])

        # 多线程并发追加审计日志后哈希链必须完好
        with ThreadPoolExecutor(max_workers=4) as ex:
            list(ex.map(lambda i: store.append_audit("admin", "op", {"i": i}), range(16)))
        ok, cnt = store.verify_audit_chain()
        assert ok is True and cnt == 16

        # 篡改任一行 detail_json → 链式校验必须立刻检出
        conn = sqlite3.connect(db)
        conn.execute("UPDATE audit_log SET detail_json=? WHERE seq=5", ('{"i":9999}',))
        conn.commit()
        conn.close()
        ok_after, _ = store.verify_audit_chain()
        assert ok_after is False
    finally:
        store.close()


def test_ts_store_v1_to_v2_lossless_migration(tmp_path):
    """B4-01：旧版 7 表 SQLite 打开后无损升迁至 schema_version=2，历史数据完好。"""
    db = str(tmp_path / "legacy_v1.sqlite")
    legacy_ddl = """
    CREATE TABLE meter_series (
        site_id TEXT NOT NULL,
        ts TEXT NOT NULL,
        load_kw REAL NOT NULL,
        price_yuan_per_kwh REAL NOT NULL,
        ambient_temp_c REAL NOT NULL,
        source TEXT DEFAULT 'csv',
        PRIMARY KEY (site_id, ts)
    );
    CREATE TABLE dispatch_runs (
        run_id TEXT PRIMARY KEY,
        site_id TEXT NOT NULL,
        date TEXT NOT NULL,
        caliber_version INTEGER NOT NULL,
        params_json TEXT NOT NULL,
        report_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE TABLE mpc_shadow_log (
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
    CREATE TABLE audit_log (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        actor TEXT NOT NULL,
        action TEXT NOT NULL,
        payload_hash TEXT NOT NULL,
        prev_hash TEXT NOT NULL,
        entry_hash TEXT NOT NULL,
        detail_json TEXT NOT NULL
    );
    CREATE TABLE sites (
        site_id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        config_json TEXT NOT NULL,
        timezone TEXT DEFAULT 'Asia/Shanghai',
        created_at TEXT NOT NULL
    );
    CREATE TABLE sensors (
        sensor_id TEXT PRIMARY KEY,
        site_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        unit TEXT NOT NULL,
        resolution_min INTEGER DEFAULT 15,
        meta_json TEXT DEFAULT '{}'
    );
    CREATE TABLE beliefs (
        sensor_id TEXT NOT NULL,
        event_time TEXT NOT NULL,
        belief_time TEXT NOT NULL,
        horizon_s INTEGER NOT NULL,
        source TEXT NOT NULL,
        quantile REAL NOT NULL DEFAULT 0.5,
        value REAL NOT NULL,
        PRIMARY KEY (sensor_id, event_time, belief_time, source, quantile)
    );
    """
    con = sqlite3.connect(db)
    con.executescript(legacy_ddl)
    con.execute(
        "INSERT INTO meter_series VALUES ('legacy', '2024-07-15T00:00:00', 888.5, 0.42, 26.0, 'csv')"
    )
    con.execute(
        "INSERT INTO dispatch_runs VALUES ('run-v1', 'legacy', '2024-07-15', 1, '{}', '{}', '2024-07-15T00:00:00Z')"
    )
    con.execute(
        "INSERT INTO mpc_shadow_log (run_id, ts, planned_kw, executed_kw, soc, temp_c, grid_kw, fallback_used) "
        "VALUES ('run-v1', '2024-07-15T00:00:00', 100.0, 95.0, 0.55, 29.0, 793.5, 0)"
    )
    con.execute(
        "INSERT INTO beliefs VALUES ('legacy:load_kw', '2024-07-15T01:00:00', '2024-07-15T00:00:00', "
        "3600, 'forecaster', 0.5, 900.0)"
    )
    con.commit()
    con.close()

    store = TSStore(db)
    try:
        assert store.schema_version() == "2"
        # 幂等再次打开不报错
        store2 = TSStore(db)
        try:
            assert store2.schema_version() == "2"
        finally:
            store2.close()

        check = sqlite3.connect(db)
        try:
            expected_cols = {
                "meter_series": {
                    "p_pcc_kw", "p_pcs_kw", "p_hvac_kw", "soc",
                    "max_cell_temp_c", "quality_flag", "source_mode",
                },
                "dispatch_runs": {"horizon_hours", "solver_status", "solve_ms", "input_hash", "actor"},
                "mpc_shadow_log": {
                    "site_id", "mode", "clamped_kw", "clamp_reason",
                    "idempotency_key", "cmd_status", "source_type",
                },
                "beliefs": {"meta_json"},
            }
            for tbl, req_cols in expected_cols.items():
                actual = {r[1] for r in check.execute(f"PRAGMA table_info({tbl})").fetchall()}
                assert req_cols.issubset(actual), f"{tbl} missing {req_cols - actual}"
            m = check.execute("SELECT load_kw, quality_flag, source_mode FROM meter_series").fetchone()
            assert m == (888.5, "GOOD", "SIMULATED")
            d = check.execute("SELECT run_id, date FROM dispatch_runs").fetchone()
            assert d == ("run-v1", "2024-07-15")
            s = check.execute("SELECT planned_kw, cmd_status, source_type FROM mpc_shadow_log").fetchone()
            assert s == (100.0, "SHADOW_ONLY", "simulated")
            b = check.execute("SELECT value, meta_json FROM beliefs").fetchone()
            assert b == (900.0, "{}")
        finally:
            check.close()
    finally:
        store.close()
