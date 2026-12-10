#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""App 视频播放票据（票 10）。

原生播放器发不出 Authorization 头，所以视频流允许 `?mt=` 票据；这里钉住四件事：

1. 员工能领票据，管理端与匿名不行；
2. 带票据、不带任何 cookie 也能拉到视频字节；
3. 票据绑定视频：换一个视频 id 就 401；
4. 过期就失效，过期满宽限期会被清理。
"""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

import api.auth as auth_module
import api.teaching as teaching_module
import main as main_module
from api.security import verify_admin_token
from config import settings
from database import DatabaseManager
from services import app_media
from services.app_runtime import AppRuntime, set_runtime
from services.hygiene.accounts import EmployeeAccounts
from services.teaching import paths as teaching_paths
from services.teaching import transcode as teaching_transcode
from services.teaching.store import TeachingStore

PASSWORD = "password123"
ADMIN = {"username": "admin", "password": PASSWORD, "confirm_password": PASSWORD}
PHONE = "13700137001"
NAME = "王五"
BYTES = b"0123456789abcdef"


def _run(coro):
    """固定一个事件循环跑异步片段。

    每次 new_event_loop 会换任务，驱动的写事务守卫会把上一个任务未提交的事务
    当悬挂事务回滚（票 03 的教训）；这里固定复用，并在同一次调用里提交。
    """
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    return loop.run_until_complete(coro)


class _StubQueue:
    def __init__(self):
        self.enqueued = []

    def enqueue(self, version_id):
        self.enqueued.append(int(version_id))


@pytest.fixture
def media_http(tmp_path, monkeypatch):
    old_dir = settings.DATABASE_DIR
    settings.DATABASE_DIR = str(tmp_path)
    db = DatabaseManager()
    _run(db.connect())
    set_runtime(AppRuntime(db=db))
    accounts = EmployeeAccounts(db)
    monkeypatch.setattr(main_module, "employee_accounts", accounts)
    monkeypatch.setattr(teaching_transcode, "ffmpeg_available", lambda: True)
    monkeypatch.setattr(teaching_paths, "check_disk_room", lambda declared: True)
    monkeypatch.setattr(main_module, "teaching_queue", _StubQueue(), raising=False)

    app = FastAPI()
    app.include_router(auth_module.router)
    app.include_router(teaching_module.reader_router)
    app.include_router(
        teaching_module.admin_router, dependencies=[Depends(verify_admin_token)]
    )
    with TestClient(app) as client:
        assert client.post("/api/auth/init", json=ADMIN).status_code == 200
        login = client.post(
            "/api/auth/login",
            json={"username": ADMIN["username"], "password": ADMIN["password"]},
        )
        assert login.status_code == 200, login.text
        yield client, db, accounts
    _run(db.close())
    set_runtime(None)
    settings.DATABASE_DIR = old_dir


async def _expire_tickets(db, delta):
    conn = db.table("hygiene_employees").conn
    await conn.execute(
        "UPDATE app_media_tickets SET expires_at = ?",
        (datetime.now(timezone.utc) - delta,),
    )
    await conn.commit()


def _staff_cookie(client, accounts, phone=PHONE):
    employee = _run(accounts.register(phone, PASSWORD, NAME))
    _run(accounts.approve(employee["id"]))
    session_id = _run(accounts.login(phone, PASSWORD))["session_id"]
    client.cookies.clear()
    client.cookies.set(settings.STAFF_SESSION_COOKIE_NAME, session_id)
    return int(employee["id"])


def _ready_video(client, db):
    client.cookies.clear()
    assert client.post(
        "/api/auth/login",
        json={"username": ADMIN["username"], "password": ADMIN["password"]},
    ).status_code == 200
    created = client.post("/api/teaching/admin/videos", json={"title": "宫保鸡丁"})
    assert created.status_code == 200, created.text
    video_id = int(created.json()["id"])
    store = TeachingStore(db)
    version = _run(store.add_version(video_id, status="ready"))
    version_id = int(version["id"])
    directory = teaching_paths.ensure_version_dir(video_id, version_id)
    target = directory / teaching_paths.VIDEO_FILE_NAME
    target.write_bytes(BYTES)
    _run(
        store.update_version(
            version_id,
            status="ready",
            file_rel_path=teaching_paths.rel_path(target),
            size_bytes=len(BYTES),
            duration_ms=10000,
            progress=100,
        )
    )
    _run(store.set_current_version(video_id, version_id))
    return video_id, version_id


def test_staff_mints_ticket_and_streams_without_cookie(media_http):
    client, db, accounts = media_http
    video_id, version_id = _ready_video(client, db)
    _staff_cookie(client, accounts)
    ticket = client.post(f"/api/teaching/videos/{video_id}/media-ticket")
    assert ticket.status_code == 200, ticket.text
    body = ticket.json()
    assert body["expires_in"] == app_media.TICKET_TTL_SECONDS
    assert body["url"].startswith(f"/api/teaching/videos/{video_id}/stream?")
    assert f"v={version_id}" in body["url"]
    assert "mt=" in body["url"]

    client.cookies.clear()
    played = client.get(body["url"])
    assert played.status_code == 200, played.text
    assert played.content == BYTES


def test_ticket_is_bound_to_one_video_and_expires(media_http):
    client, db, accounts = media_http
    video_id, _ = _ready_video(client, db)
    other_id, _ = _ready_video(client, db)
    _staff_cookie(client, accounts)
    url = client.post(f"/api/teaching/videos/{video_id}/media-ticket").json()["url"]

    # 换一个视频 id：票据不认
    client.cookies.clear()
    swapped = url.replace(f"/videos/{video_id}/", f"/videos/{other_id}/", 1)
    assert client.get(swapped).status_code == 401

    # 过期之后同样不认
    _run(_expire_tickets(db, timedelta(minutes=5)))
    assert client.get(url).status_code == 401


def test_anonymous_and_admin_cannot_mint(media_http):
    client, db, accounts = media_http
    video_id, _ = _ready_video(client, db)
    client.cookies.clear()
    assert client.post(f"/api/teaching/videos/{video_id}/media-ticket").status_code == 401

    _staff_cookie(client, accounts)
    client.cookies.clear()
    assert client.post(
        "/api/auth/login",
        json={"username": ADMIN["username"], "password": ADMIN["password"]},
    ).status_code == 200
    denied = client.post(f"/api/teaching/videos/{video_id}/media-ticket")
    assert denied.status_code == 403


def test_purge_drops_expired_tickets_past_grace(media_http):
    client, db, accounts = media_http
    video_id, _ = _ready_video(client, db)
    _staff_cookie(client, accounts)
    client.post(f"/api/teaching/videos/{video_id}/media-ticket")
    _run(_expire_tickets(db, timedelta(days=2)))
    _run(app_media.purge_expired())
    conn = db.table("hygiene_employees").conn
    cursor = _run(conn.execute("SELECT COUNT(*) AS total FROM app_media_tickets"))
    assert _run(cursor.fetchone())["total"] == 0
