# -*- coding: utf-8 -*-
"""管理区向边缘区只读下发 HMAC-SHA256 签名计划的路由（Phase 2 / B2-05）。"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from src.engine.edge_store import sign_edge_plan


def build_router(srv: Any) -> APIRouter:
    router = APIRouter()

    @router.get("/api/edge/plans/latest")
    def edge_plan_latest(site_id: str = "default"):
        secret = (os.getenv("EDGE_PLAN_SIGNING_SECRET") or "").strip()
        if not secret:
            return JSONResponse(
                {"ok": False, "detail": "未配置 EDGE_PLAN_SIGNING_SECRET，拒绝签发未签名控制计划"},
                status_code=503,
            )

        store = srv._get_ts_store()
        con = sqlite3.connect(store.db_path)
        try:
            row = con.execute(
                "SELECT run_id, date, report_json, created_at FROM dispatch_runs "
                "WHERE site_id=? ORDER BY rowid DESC LIMIT 1",
                (site_id,),
            ).fetchone()
            rev_row = con.execute(
                "SELECT COUNT(*) FROM dispatch_runs WHERE site_id=?",
                (site_id,),
            ).fetchone()
        finally:
            con.close()

        if not row:
            return {"ok": True, "plan": None, "status": "NO_VALID_PLAN"}

        run_id, _date, report_json, _created_at = row
        revision = max(1, int(rev_row[0] or 1))
        report_data = json.loads(str(report_json or "{}"))
        raw_targets = report_data.get("targets_kw")
        if not isinstance(raw_targets, list) or not raw_targets:
            # 若运行摘要未附带逐槽数组，仅下发安全 0.0 kW 占位（严禁捏造未求解功率曲线）
            raw_targets = [0.0]

        now_utc = datetime.now(timezone.utc)
        plan = {
            "plan_id": str(run_id),
            "site_id": site_id,
            "revision": revision,
            "issued_at_utc": now_utc.isoformat(),
            "valid_from_utc": now_utc.isoformat(),
            "valid_to_utc": (now_utc + timedelta(minutes=15)).isoformat(),
            "targets_kw": [float(x) for x in raw_targets],
        }
        signed = sign_edge_plan(plan, secret)
        return {"ok": True, "plan": signed, "status": "ACTIVE"}

    return router
