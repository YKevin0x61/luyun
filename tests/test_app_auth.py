#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""App 会话令牌（ADR 0172）：登录、轮换、撤销，以及四道门的主体隔离。

这里刻意把「员工令牌打管理端」「超管令牌打员工端」写成两条独立用例：那是整张
ADR 里最容易在后续重构中被悄悄放宽的一条 —— 只测「能登录」不会发现它。
"""

import asyncio
from datetime import datetime, timedelta

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

import api.auth as auth_module
import api.hygiene as hygiene_module
from api.app_auth import router as app_auth_router
from api.security import (
    IDENTITY_STAFF,
    WsIdentity,
    identify_ws,
    require_session,
    require_staff_identity,
    verify_admin_token,
)
from config import settings
from database import CHINA_TZ, DatabaseManager
from services import app_auth
from services import app_auth as app_auth_pkg
from services import auth_service
from services.app_auth import service as app_auth_service
from services.app_runtime import AppRuntime, set_runtime
from services.hygiene.accounts import EmployeeAccounts

PHONE = "13900139000"
PASSWORD = "password123"
NAME = "李四"
ADMIN = "admin"
ADMIN_PASSWORD = "password123"

FIXED_NOW = datetime(2026, 9, 13, 10, 0, tzinfo=CHINA_TZ)


def _loop():
    try:
        return asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        return loop


def _run(coro):
    return _loop().run_until_complete(coro)


class _FakeWebSocket:
    """identify_ws 只读这三个属性；用最小对象就能覆盖两条 app_token 分支。"""

    def __init__(self, query, cookies=None):
        self.query_params = query
        self.cookies = cookies or {}


@pytest.fixture
def env(tmp_path):
    old = settings.DATABASE_DIR
    settings.DATABASE_DIR = str(tmp_path)
    db = DatabaseManager()
    _run(db.connect())
    set_runtime(AppRuntime(db=db))
    accounts = EmployeeAccounts(db)

    app = FastAPI()
    app.include_router(app_auth_router)
    app.include_router(auth_module.router)
    app.include_router(hygiene_module.router)
    app.dependency_overrides[hygiene_module._get_accounts] = lambda: accounts

    @app.get("/api/_probe/admin")
    async def admin_probe(_ok: bool = Depends(verify_admin_token)):
        return {"ok": True}

    @app.get("/api/_probe/session")
    async def session_probe(session_id: str = Depends(require_session)):
        return {"session_id": session_id}

    @app.get("/api/_probe/staff")
    async def staff_probe(identity=Depends(require_staff_identity)):
        return {
            "kind": identity.kind,
            "employee_id": identity.employee_id,
            "session_id": identity.session_id,
        }

    with TestClient(app) as client:
        yield client, db, accounts
    _run(db.close())
    set_runtime(None)
    settings.DATABASE_DIR = old


def _staff_login(client, phone=PHONE, password=PASSWORD):
    return client.post(
        "/api/app/auth/login",
        json={
            "kind": "staff",
            "identifier": phone,
            "password": password,
            "device_name": "Pixel 8",
            "platform": "android",
            "app_version": "0.1.0",
        },
    )


def _admin_login(client):
    return client.post(
        "/api/app/auth/login",
        json={"kind": "admin", "identifier": ADMIN, "password": ADMIN_PASSWORD},
    )


def _bearer(client, token):
    """清掉 TestClient 里可能残留的 cookie：这些用例测的是 Bearer 那一条路。"""
    client.cookies.clear()
    return {"Authorization": f"Bearer {token}"}


def _approved_employee(accounts):
    employee = _run(accounts.register(PHONE, PASSWORD, NAME))
    _run(accounts.approve(employee["id"]))
    return employee


def _seed_today_duty(db, employee_id, business_date):
    """给某人排今天的白班（区 1），班次行带 `duty_slot='day'`。"""

    async def run():
        now = FIXED_NOW.isoformat()
        await db._conn.execute(
            """INSERT INTO staff_shifts (tenant_id, id, name, sort_order, is_active, duty_slot, created_at, updated_at)
               VALUES (1, 1, '白班', 10, 1, 'day', ?, ?) ON CONFLICT DO NOTHING""",
            (now, now),
        )
        await db._conn.execute(
            """INSERT INTO hygiene_zones (tenant_id, id, name, day_shift, night_shift, created_at, updated_at)
               VALUES (1, 1, '案板', 1, 1, ?, ?) ON CONFLICT DO NOTHING""",
            (now, now),
        )
        await db._conn.execute(
            """INSERT INTO staff_assignments
                   (tenant_id, employee_id, business_date, shift_id, zone_id, source, created_at, updated_at)
               VALUES (1, ?, ?, 1, 1, 'manual', ?, ?)
               ON CONFLICT (tenant_id, employee_id, business_date)
               DO UPDATE SET shift_id = EXCLUDED.shift_id, zone_id = EXCLUDED.zone_id""",
            (int(employee_id), str(business_date), now, now),
        )
        await db._conn.commit()

    _run(run())


def _init_admin(client):
    resp = client.post("/api/auth/init", json={
        "username": ADMIN,
        "password": ADMIN_PASSWORD,
        "confirm_password": ADMIN_PASSWORD,
    })
    assert resp.status_code == 200, resp.text
    client.cookies.clear()


def test_staff_login_me_and_logout(env):
    client, _db, accounts = env
    _approved_employee(accounts)

    login = _staff_login(client)
    assert login.status_code == 200, login.text
    payload = login.json()
    assert payload["token_type"] == "bearer"
    assert payload["identity"]["kind"] == "staff"
    assert payload["identity"]["employee"]["name"] == NAME
    assert payload["access_token"] != payload["refresh_token"]

    headers = _bearer(client, payload["access_token"])
    me = client.get("/api/app/auth/me", headers=headers)
    assert me.status_code == 200, me.text
    assert me.json()["identity"]["employee"]["phone"] == PHONE
    assert me.json()["session"]["device_name"] == "Pixel 8"

    sessions = client.get("/api/app/auth/sessions", headers=headers)
    assert sessions.status_code == 200
    assert len(sessions.json()["sessions"]) == 1
    assert sessions.json()["sessions"][0]["current"] is True

    assert client.post("/api/app/auth/logout", headers=headers).status_code == 200
    assert client.get("/api/app/auth/me", headers=headers).status_code == 401


def test_staff_identity_carries_todays_duty(env):
    """App 员工身份要跟 cookie 会话同形：带上今天的班次与工作区。

    少了这两个字段，卫生的 `_inbox_filter` 会判成「今天没有日常可交」，
    员工端卫生清单在 App 里空着、在网页里正常 —— 只在一种客户端复现。
    """
    client, db, accounts = env
    employee = _approved_employee(accounts)
    business_date = accounts._business_date()
    _seed_today_duty(db, employee["id"], business_date)

    login = _staff_login(client)
    assert login.status_code == 200, login.text
    headers = _bearer(client, login.json()["access_token"])
    me = client.get("/api/app/auth/me", headers=headers)
    assert me.status_code == 200, me.text
    identity = me.json()["identity"]["employee"]
    assert identity["business_date"] == business_date
    assert identity["shift"] == "白班"
    assert (identity["zone_id"], identity["zone_name"]) == (1, "案板")


def test_staff_token_cannot_reach_admin_doors(env):
    client, _db, accounts = env
    _approved_employee(accounts)
    _init_admin(client)
    token = _staff_login(client).json()["access_token"]
    headers = _bearer(client, token)

    assert client.get("/api/_probe/admin", headers=headers).status_code == 401
    assert client.get("/api/_probe/session", headers=headers).status_code == 401
    # 员工门自己那一侧必须放行，否则「隔离」就成了「全拒」。
    staff = client.get("/api/_probe/staff", headers=headers)
    assert staff.status_code == 200, staff.text
    assert staff.json()["kind"] == "staff"
    assert staff.json()["session_id"].startswith("app:")


def test_admin_token_cannot_reach_staff_door(env):
    client, _db, _accounts = env
    _init_admin(client)
    payload = _admin_login(client).json()
    headers = _bearer(client, payload["access_token"])

    assert client.get("/api/_probe/admin", headers=headers).status_code == 200
    assert client.get("/api/_probe/session", headers=headers).status_code == 200
    assert client.get("/api/_probe/staff", headers=headers).status_code == 401


def test_refresh_rotates_and_old_pair_dies(env):
    client, _db, accounts = env
    _approved_employee(accounts)
    first = _staff_login(client).json()

    rotated = client.post(
        "/api/app/auth/refresh", json={"refresh_token": first["refresh_token"]}
    )
    assert rotated.status_code == 200, rotated.text
    second = rotated.json()
    assert second["access_token"] != first["access_token"]
    assert second["refresh_token"] != first["refresh_token"]

    # 旧 refresh 单次有效；旧 access 也因为同一行哈希被覆盖而失效。
    replay = client.post(
        "/api/app/auth/refresh", json={"refresh_token": first["refresh_token"]}
    )
    assert replay.status_code == 401
    assert client.get(
        "/api/app/auth/me", headers=_bearer(client, first["access_token"])
    ).status_code == 401
    assert client.get(
        "/api/app/auth/me", headers=_bearer(client, second["access_token"])
    ).status_code == 200


def test_expired_access_is_rejected(env, monkeypatch):
    client, _db, accounts = env
    _approved_employee(accounts)
    token = _staff_login(client).json()["access_token"]

    # 令牌是按真实时钟签发的，这里必须从真实「现在」往后跳，不能拿 FIXED_NOW
    # （那是卫生夹具的排班时刻，早于签发时间，跳过去反而还没过期）。
    monkeypatch.setattr(
        app_auth_service, "_now", lambda: datetime.now(CHINA_TZ) + timedelta(hours=3)
    )
    assert _run(app_auth.resolve_access(token)) is None


def test_revoke_all_kills_every_device(env):
    client, _db, accounts = env
    employee = _approved_employee(accounts)
    one = _staff_login(client).json()
    two = _staff_login(client).json()

    revoked = _run(app_auth.revoke_all(app_auth.SUBJECT_STAFF, employee["id"]))
    assert revoked == 2
    assert _run(app_auth.resolve_access(one["access_token"])) is None
    assert _run(app_auth.resolve_access(two["access_token"])) is None
    assert client.post(
        "/api/app/auth/refresh", json={"refresh_token": one["refresh_token"]}
    ).status_code == 401


def test_password_change_revokes_app_sessions(env):
    client, _db, accounts = env
    _approved_employee(accounts)
    token = _staff_login(client).json()["access_token"]

    changed = client.patch(
        "/api/hygiene/staff/password",
        headers=_bearer(client, token),
        json={
            "current_password": PASSWORD,
            "new_password": "password456",
            "confirm_password": "password456",
        },
    )
    assert changed.status_code == 200, changed.text
    assert client.get(
        "/api/app/auth/me", headers=_bearer(client, token)
    ).status_code == 401


def test_ws_accepts_app_token_for_matching_subject(env):
    client, _db, accounts = env
    _approved_employee(accounts)
    payload = _staff_login(client).json()

    identity = _run(identify_ws(_FakeWebSocket(
        {"identity": IDENTITY_STAFF, "app_token": payload["access_token"]}
    )))
    assert isinstance(identity, WsIdentity)
    assert identity.auth == "staff"
    assert identity.employee_id is not None

    # 员工令牌走管理端声明：必须拒绝，不能回落。
    assert _run(identify_ws(_FakeWebSocket(
        {"identity": "admin", "app_token": payload["access_token"]}
    ))) is None


def test_login_rejects_bad_password_and_unknown_kind(env):
    client, _db, accounts = env
    _approved_employee(accounts)

    assert _staff_login(client, password="wrong-password").status_code == 401
    assert client.post(
        "/api/app/auth/login",
        json={"kind": "robot", "identifier": PHONE, "password": PASSWORD},
    ).status_code == 400
