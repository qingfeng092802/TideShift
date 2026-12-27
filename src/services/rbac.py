# -*- coding: utf-8 -*-
"""RBAC 角色权限模型（viewer / operator / admin）。"""
from __future__ import annotations

from typing import Dict, FrozenSet, Literal

Role = Literal["viewer", "operator", "admin", "edge"]

ROLE_PERMISSIONS: Dict[str, FrozenSet[str]] = {
    "viewer": frozenset({"read_dashboard", "export_report", "ask_chat"}),
    "edge": frozenset({"read_edge_plan"}),
    "operator": frozenset({
        "read_dashboard", "export_report", "ask_chat", "read_edge_plan",
        "trigger_solve", "trigger_dr", "update_params", "upload_data", "run_search",
    }),
    "admin": frozenset({
        "read_dashboard", "export_report", "ask_chat", "read_edge_plan",
        "trigger_solve", "trigger_dr", "update_params", "upload_data", "run_search",
        "approve_search", "manage_providers", "toggle_ems_write", "manage_users",
    }),
}


def has_permission(role: str, action: str) -> bool:
    """检查给定角色是否允许执行指定动作；未知角色一律拒绝（fail-closed）。"""
    perms = ROLE_PERMISSIONS.get((role or "").strip().lower())
    return bool(perms is not None and action in perms)
