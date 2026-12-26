# -*- coding: utf-8 -*-
"""运维排班/检修语义确认路由（Phase 3 / P3-2）。"""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from src.utils.schedule_override import (
    ScheduleOverrideDraft,
    parse_operator_override,
    persist_operator_override,
)


class OverrideParseReq(BaseModel):
    text: str = Field(..., min_length=1, max_length=500)
    default_date: Optional[str] = None


class OverrideConfirmReq(BaseModel):
    date: str
    start_hour: int = Field(..., ge=0, le=23)
    end_hour: int = Field(..., ge=1, le=24)
    load_scale: float = Field(..., ge=0.0, le=2.5)
    reason: str = "operator_schedule"
    raw_text: str = ""
    site_id: str = "default"


def build_router(srv: Any) -> APIRouter:
    router = APIRouter()

    @router.post(
        "/api/schedule-override/parse",
        dependencies=[Depends(srv.require_permission("trigger_solve"))],
    )
    def schedule_override_parse(req: OverrideParseReq):
        try:
            draft = parse_operator_override(req.text, default_date=req.default_date)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"ok": True, "persisted": False, "draft": draft.to_dict()}

    @router.post(
        "/api/schedule-override/confirm",
        dependencies=[Depends(srv.require_permission("trigger_solve"))],
    )
    def schedule_override_confirm(req: OverrideConfirmReq, request: Request):
        if req.end_hour <= req.start_hour:
            raise HTTPException(400, "end_hour 必须大于 start_hour")
        actor = str(getattr(request.state, "user", "session") or "session")
        draft = ScheduleOverrideDraft(
            date=req.date,
            start_hour=req.start_hour,
            end_hour=req.end_hour,
            load_scale=req.load_scale,
            reason=req.reason,
            raw_text=req.raw_text,
            requires_confirmation=False,
        )
        store = srv._get_ts_store()
        return persist_operator_override(store, draft, site_id=req.site_id, actor=actor)

    return router
