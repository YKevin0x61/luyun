#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""数据管理页的单表 CSV 导出：敏感列服务端剔除、认证/推送域整表拒绝、超限 400。"""

from contextlib import asynccontextmanager, contextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import api.admin as admin_api
from api.admin import router as admin_router
from api.security import verify_admin_token
from config import settings
from database import DatabaseManager, get_db


def _make_app(seed=None) -> FastAPI:
    """连接、种子与请求都跑在 TestClient 的同一个事件循环里（asyncpg 连接与 loop 绑定）。"""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db = DatabaseManager()
        assert await db.connect()
        app.state.db = db
        try:
            if seed is not None:
                await seed(db)
            yield
        finally:
            await db.close()

    app = FastAPI(lifespan=lifespan)
    app.include_router(admin_router)
    app.dependency_overrides[get_db] = lambda: app.state.db
    app.dependency_overrides[verify_admin_token] = lambda: True
    return app


@contextmanager
def _client(tmp_path, seed=None):
    old_dir = settings.DATABASE_DIR
    settings.DATABASE_DIR = str(tmp_path)
    app = _make_app(seed)
    try:
        with TestClient(app) as client:
            yield client, app.state.db
    finally:
        app.dependency_overrides.clear()
        settings.DATABASE_DIR = old_dir


async def _seed(db):
    conn = db._conn
    await conn.execute(
        """INSERT INTO report_dishes (tenant_id, id, dish_name, display_order, notes, created_at)
           VALUES (1, 101, '艇仔粥', 3, '', '2026-10-05 08:30:00')""",
    )
    await conn.execute(
        """INSERT INTO report_dishes (tenant_id, id, dish_name, display_order, notes, created_at)
           VALUES (1, 102, '肠粉', 1, '', '2026-10-05 08:40:00')""",
    )
    await conn.execute(
        """INSERT INTO hygiene_employees
           (tenant_id, phone, password_hash, job_title, permission, created_at, updated_at, name)
           VALUES (1, '13800000000', 'hash-secret', '服务员', '普通员工',
                   '2026-10-05 08:00:00', '2026-10-05 08:00:00', '张三')""",
    )
    await conn.commit()


@pytest.fixture
def admin_client(tmp_path):
    with _client(tmp_path, seed=_seed) as (client, db):
        yield client, db


def test_export_streams_filtered_csv(admin_client):
    client, _ = admin_client
    res = client.get(
        "/api/admin/tables/report_dishes/export.csv"
        "?search_field=dish_name&search_value=粥"
    )
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/csv")
    assert res.content.startswith(b"\xef\xbb\xbf"), "Excel 需要 BOM 才不会把中文读成乱码"
    body = res.content.decode("utf-8-sig")
    header = body.splitlines()[0]
    assert "dish_name" in header
    assert "艇仔粥" in body
    assert "肠粉" not in body
    assert 'filename="report_dishes-' in res.headers["content-disposition"]


def test_sensitive_columns_are_dropped_server_side(admin_client):
    client, _ = admin_client
    res = client.get("/api/admin/tables/hygiene_employees/export.csv")
    assert res.status_code == 200
    body = res.content.decode("utf-8-sig")
    header = body.splitlines()[0].split(",")
    assert "phone" not in header
    assert "password_hash" not in header
    assert "13800000000" not in body
    assert "hash-secret" not in body
    assert "张三" in body


def test_auth_and_push_tables_are_not_exportable(admin_client):
    client, _ = admin_client
    for table in ("admin_user", "sessions", "api_tokens", "wecom_push_logs"):
        res = client.get(f"/api/admin/tables/{table}/export.csv")
        assert res.status_code == 403, table


def test_over_row_limit_points_to_full_backup(admin_client, monkeypatch):
    client, _ = admin_client
    monkeypatch.setattr(admin_api, "CSV_EXPORT_MAX_ROWS", 1)
    res = client.get("/api/admin/tables/report_dishes/export.csv")
    assert res.status_code == 400
    assert "整库备份" in res.json()["detail"]


def test_export_db_requires_auth_columns_ack(admin_client, monkeypatch):
    """整库导出含管理员密码哈希与会话：不带确认参数 400，带了才真导出。"""
    client, _ = admin_client
    res = client.get("/api/admin/export/db")
    assert res.status_code == 400
    assert "管理员密码哈希" in res.json()["detail"]

    async def fake_pg_dump(path):
        with open(path, "wb") as fh:
            fh.write(b"PGDMP-CONTENT")

    monkeypatch.setattr(admin_api, "export_pg_dump_to_file", fake_pg_dump)
    ok = client.get("/api/admin/export/db?acknowledge_auth_columns=true")
    assert ok.status_code == 200
    assert ok.content == b"PGDMP-CONTENT"
    assert "luyun-export-" in ok.headers["content-disposition"]
