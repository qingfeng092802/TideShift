# -*- coding: utf-8 -*-
"""Phase 3.4 Sensor / Belief 版本化时序模型防泄漏测试。"""
from __future__ import annotations

from src.data.ts_store import TSStore


def test_sites_sensors_and_belief_as_of_prevents_leakage(tmp_path):
    store = TSStore(str(tmp_path / "beliefs.sqlite"))
    try:
        store.register_site("park-a", "园区 A", config={"rated_kw": 1000})
        sites = store.list_sites()
        assert len(sites) == 1 and sites[0]["site_id"] == "park-a"

        store.register_sensor("park-a-load", "park-a", "load_kw", "kW")
        # 同一 event_time 写入两次不同发布时刻的预测
        store.write_belief("park-a-load", "2024-07-15T12:00:00", "2024-07-15T08:00:00", 1500.0, quantile=0.5)
        store.write_belief("park-a-load", "2024-07-15T12:00:00", "2024-07-15T10:00:00", 1680.0, quantile=0.5)
        store.write_belief("park-a-load", "2024-07-15T12:00:00", "2024-07-15T10:00:00", 1800.0, quantile=0.9)

        # as_of=09:00 绝不能看到 10:00 的修正版
        r9 = store.query_beliefs_as_of("park-a-load", as_of="2024-07-15T09:00:00", quantile=0.5)
        assert len(r9) == 1 and r9[0]["value"] == 1500.0

        # as_of=11:00 可看到最新 10:00 版
        r11 = store.query_beliefs_as_of("park-a-load", as_of="2024-07-15T11:00:00", quantile=0.5)
        assert len(r11) == 1 and r11[0]["value"] == 1680.0

        # P90 分位查询隔离
        r90 = store.query_beliefs_as_of("park-a-load", as_of="2024-07-15T11:00:00", quantile=0.9)
        assert len(r90) == 1 and r90[0]["value"] == 1800.0
    finally:
        store.close()
