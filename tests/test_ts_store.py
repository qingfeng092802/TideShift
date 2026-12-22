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
