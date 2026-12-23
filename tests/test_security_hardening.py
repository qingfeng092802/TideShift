# -*- coding: utf-8 -*-
"""Phase A 安全加固、脱敏异常与智能体异常收敛回归测试。"""
import json
import os
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"
))

import auth as auth_mod  # noqa: E402
import errors as errors_mod  # noqa: E402
import server  # noqa: E402

from src.agents.langgraph_coordinator import LangGraphCoordinator  # noqa: E402


@pytest.fixture()
def client():
    server.AUTH.set_password("test-password-123")
    yield TestClient(server.app)
    server.AUTH.set_password("test-password-123")


def _login(client, username="admin", password="test-password-123"):
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def test_jwt_revocation_on_password_change(client):
    old_pwd = "test-password-123"
    new_pwd = "new-strong-pwd-456"
    tok = _login(client, "admin", old_pwd)
    assert client.get("/api/bootstrap", headers={"Authorization": f"Bearer {tok}"}).status_code == 200

    r = client.post(
        "/api/auth/change-password",
        headers={"Authorization": f"Bearer {tok}"},
        json={"old_password": old_pwd, "new_password": new_pwd},
    )
    assert r.status_code == 200, r.text
    # 改密后旧 JWT 必须立即返回 401
    assert client.get("/api/bootstrap", headers={"Authorization": f"Bearer {tok}"}).status_code == 401


def test_jwt_revocation_on_logout(client):
    tok = _login(client)
    assert client.get("/api/bootstrap", headers={"Authorization": f"Bearer {tok}"}).status_code == 200
    r = client.post("/api/auth/logout", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 200
    assert client.get("/api/bootstrap", headers={"Authorization": f"Bearer {tok}"}).status_code == 401


def test_jwt_revocation_on_user_delete(client):
    admin_tok = _login(client)
    hdr = {"Authorization": f"Bearer {admin_tok}"}
    r = client.post(
        "/api/auth/users",
        headers=hdr,
        json={"username": "temp_viewer", "password": "viewer-password-1", "role": "viewer"},
    )
    assert r.status_code == 200, r.text
    user_tok = _login(client, "temp_viewer", "viewer-password-1")
    assert client.get("/api/bootstrap", headers={"Authorization": f"Bearer {user_tok}"}).status_code == 200

    assert client.delete("/api/auth/users/temp_viewer", headers=hdr).status_code == 200
    assert client.get("/api/bootstrap", headers={"Authorization": f"Bearer {user_tok}"}).status_code == 401


def test_auth_store_concurrent_writes_no_corruption(tmp_path, monkeypatch):
    monkeypatch.setenv("ENERGY_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("ADMIN_INITIAL_PASSWORD", raising=False)
    monkeypatch.setattr(auth_mod, "_config_dir", lambda: str(tmp_path))
    store = auth_mod.AuthStore(auto_create=True)
    errs = []

    def worker(i: int):
        try:
            store.upsert_user(f"u{i}", f"password-{i:04d}-xx", "viewer")
            store.bump_token_version(f"u{i}")
        except Exception as exc:
            errs.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errs
    data = json.loads(Path(store.path).read_text(encoding="utf-8"))
    assert len(data.get("users", {})) == 10
    assert not list(tmp_path.glob("*.tmp"))


def test_solve_error_payload_hides_traceback_by_default(monkeypatch):
    monkeypatch.delenv("ENERGY_DEBUG", raising=False)
    try:
        raise RuntimeError("secret-internal-path-/etc/passwd")
    except RuntimeError as exc:
        p = errors_mod.solve_error_payload(exc)
    assert "trace" not in p
    assert p["error_code"] == "SOLVE_FAILED"
    assert "secret-internal" not in p["error"]
    assert errors_mod.public_error_message(errors_mod.DomainValidationError("缺少 load_kw 列")) == "缺少 load_kw 列"

    monkeypatch.setenv("ENERGY_DEBUG", "1")
    try:
        raise RuntimeError("debug-only-detail")
    except RuntimeError as exc:
        p_dbg = errors_mod.solve_error_payload(exc)
    assert "trace" in p_dbg and "debug-only-detail" in p_dbg["error"]


def test_langgraph_stream_business_error_not_swallowed_or_rerun():
    coord = LangGraphCoordinator.__new__(LangGraphCoordinator)
    fake_graph = MagicMock()
    fake_graph.stream.side_effect = RuntimeError("business boom")
    coord.graph = fake_graph

    with pytest.raises(RuntimeError, match="business boom"):
        coord.run_daily_scheduling(
            date="2024-07-01",
            historical_data=None,
            progress_cb=lambda _n: None,
        )
    fake_graph.invoke.assert_not_called()
    assert fake_graph.stream.call_args.kwargs["config"]["recursion_limit"] == 25

    fake_graph.stream.side_effect = NotImplementedError("no stream")
    fake_graph.invoke.return_value = {"report": "ok"}
    out = coord.run_daily_scheduling(
        date="2024-07-01",
        historical_data=None,
        progress_cb=lambda _n: None,
    )
    assert out == "ok"
    fake_graph.invoke.assert_called_once()
