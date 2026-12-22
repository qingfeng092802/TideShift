# -*- coding: utf-8 -*-
"""Phase 3.0 RBAC 路由级强制鉴权与多用户兼容测试。"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from backend import auth as auth_mod
from backend import server


@pytest.fixture()
def rbac_client(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "auth"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ENERGY_TS_DB_PATH", str(tmp_path / "rbac_ts.sqlite"))
    monkeypatch.setattr(server, "_TS_STORE_INSTANCE", None)
    monkeypatch.setattr(auth_mod, "_config_dir", lambda: str(cfg_dir))
    monkeypatch.setenv("ENERGY_AUTH_MODE", "persistent")
    monkeypatch.setenv("ADMIN_INITIAL_PASSWORD", "AdminPass123!")
    store = auth_mod.AuthStore()
    monkeypatch.setattr(server, "AUTH", store)
    return TestClient(server.app), store, cfg_dir


def _login(client: TestClient, username: str, password: str) -> dict:
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    body = r.json()
    return {"Authorization": f"Bearer {body['token']}", "role": body["role"]}


def test_legacy_auth_json_without_users_is_admin(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "legacy"
    cfg_dir.mkdir()
    salt = b"\x01" * 16
    legacy_doc = {
        "username": "admin",
        "salt": salt.hex(),
        "hash": auth_mod._hash_password("LegacyPass9!", salt),
        "must_change": False,
    }
    (cfg_dir / "auth.json").write_text(json.dumps(legacy_doc), encoding="utf-8")
    monkeypatch.setattr(auth_mod, "_config_dir", lambda: str(cfg_dir))
    monkeypatch.setenv("ENERGY_AUTH_MODE", "persistent")
    monkeypatch.delenv("ADMIN_INITIAL_PASSWORD", raising=False)
    store = auth_mod.AuthStore()
    assert store.verify("admin", "LegacyPass9!") is True
    assert store.role_of("admin") == "admin"
    assert store.role_of("ghost") == ""


def test_rbac_role_matrix_and_audit_trail(rbac_client):
    client, store, _cfg_dir = rbac_client
    adm = _login(client, "admin", "AdminPass123!")
    assert adm["role"] == "admin"
    adm_hdr = {"Authorization": adm["Authorization"]}

    # 创建 viewer 与 operator
    r_v = client.post(
        "/api/auth/users",
        headers=adm_hdr,
        json={"username": "alice_v", "password": "ViewerPass1!", "role": "viewer"},
    )
    assert r_v.status_code == 200, r_v.text
    r_o = client.post(
        "/api/auth/users",
        headers=adm_hdr,
        json={"username": "bob_o", "password": "OperatorPass1!", "role": "operator"},
    )
    assert r_o.status_code == 200, r_o.text

    # list_users 不得泄露 salt / hash
    ul = client.get("/api/auth/users", headers=adm_hdr)
    assert ul.status_code == 200
    for u in ul.json()["users"]:
        assert "hash" not in u and "salt" not in u

    # viewer 仅可读取
    v_login = _login(client, "alice_v", "ViewerPass1!")
    assert v_login["role"] == "viewer"
    v_hdr = {"Authorization": v_login["Authorization"]}
    assert client.get("/api/bootstrap", headers=v_hdr).json()["role"] == "viewer"
    assert client.post("/api/solve", headers=v_hdr, json={}).status_code == 403
    assert client.post("/api/params", headers=v_hdr, json={"rated_power": 900}).status_code == 403
    assert client.post("/api/settings/save", headers=v_hdr).status_code == 403
    assert client.get("/api/providers", headers=v_hdr).status_code == 403
    assert client.post("/api/search/run", headers=v_hdr, json={}).status_code == 403
    assert client.post("/api/microgrid/simulate", headers=v_hdr, json={}).status_code == 403

    # operator 可调参/微网，但不可管供应商/用户/采纳参数
    o_login = _login(client, "bob_o", "OperatorPass1!")
    assert o_login["role"] == "operator"
    o_hdr = {"Authorization": o_login["Authorization"]}
    assert client.post("/api/params", headers=o_hdr, json={"rated_power": 1000}).status_code == 200
    assert client.get("/api/providers", headers=o_hdr).status_code == 403
    assert client.get("/api/auth/users", headers=o_hdr).status_code == 403
    assert client.post("/api/search/approve", headers=o_hdr, json={"params": {}}).status_code == 403

    # 禁止删除主管理员，可删除子账号
    assert client.delete("/api/auth/users/admin", headers=adm_hdr).status_code == 400
    assert client.delete("/api/auth/users/alice_v", headers=adm_hdr).status_code == 200
    assert store.role_of("alice_v") == ""

    # 越权记录须写入链式哈希审计日志且链完整
    av = client.get("/api/audit/verify", headers=adm_hdr)
    assert av.status_code == 200
    assert av.json()["ok"] is True and av.json()["count"] >= 5
