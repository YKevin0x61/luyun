#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""幂等键（ADR 0174 / 票 04）：同一个 Idempotency-Key 只执行一次。

这一票的价值全在「重放不重新执行」和「失败后还能重试」两件事上，所以用例
不只比响应体，还数业务层被调了几次、表里落了几行：只比响应体的话，一个把
缓存写在执行之前的实现也能骗过测试。

选加班登记（POST /api/overtime/me）当被测接口：它是最短的一条写链路
（鉴权 → 校验 → 落一行），没有文件、没有外部推送，失败了也容易收拾。
"""

import asyncio
from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from fastapi import FastAPI

import api.auth as auth_module
from api.app_auth import router as app_auth_router
from api.overtime import router as overtime_router
from config import settings
from database import CHINA_TZ, DatabaseManager
from services import idempotency
from services.app_runtime import AppRuntime, set_runtime
from services.hygiene.accounts import EmployeeAccounts
from services.overtime.ledger import OvertimeLedger

PHONE = "13900139101"
PHONE_B = "13900139102"
PASSWORD = "password123"
NAME = "李四"
NAME_B = "王五"
# 加班只允许登记「今天 / 昨天」（见 OvertimeLedger），写死日期会在两天后过期。
DAY = (datetime.now(CHINA_TZ).date() - timedelta(days=1)).isoformat()


def _loop():
    try:
        return asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        return loop


def _run(coro):
    return _loop().run_until_complete(coro)


@pytest.fixture
def env(tmp_path, monkeypatch):
    old = settings.DATABASE_DIR
    settings.DATABASE_DIR = str(tmp_path)
    db = DatabaseManager()
    _run(db.connect())
    set_runtime(AppRuntime(db=db))
    accounts = EmployeeAccounts(db)
    import main as main_module

    monkeypatch.setattr(main_module, "employee_accounts", accounts)

    app = FastAPI()
    app.include_router(overtime_router)
    app.include_router(app_auth_router)
    app.include_router(auth_module.router)

    with TestClient(app) as client:
        yield client, db, accounts
    _run(db.close())
    set_runtime(None)
    settings.DATABASE_DIR = old


def _approved(accounts, phone=PHONE, name=NAME):
    employee = _run(accounts.register(phone, PASSWORD, name))
    _run(accounts.approve(employee["id"]))
    return employee


def _bearer(client, phone=PHONE):
    resp = client.post(
        "/api/app/auth/login",
        json={
            "kind": "staff",
            "identifier": phone,
            "password": PASSWORD,
            "device_name": "Pixel 8",
            "platform": "android",
            "app_version": "0.1.0",
        },
    )
    assert resp.status_code == 200, resp.text
    client.cookies.clear()
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def _count_entries(db, employee_id):
    cur = await db.table("hygiene_employees").conn.execute(
        "SELECT COUNT(*) AS total FROM overtime_entries WHERE employee_id = ?",
        (int(employee_id),),
    )
    row = await cur.fetchone()
    return int(row["total"] or 0) if row is not None else 0


def _entries(db, employee_id) -> int:
    return _run(_count_entries(db, employee_id))


async def _count_keys(db) -> int:
    cur = await db.table("hygiene_employees").conn.execute(
        "SELECT COUNT(*) AS total FROM idempotency_keys"
    )
    row = await cur.fetchone()
    return int(row["total"] or 0) if row is not None else 0


def _keys(db) -> int:
    return _run(_count_keys(db))


def _submit(client, headers, *, half_hours=2.0, reason="收尾"):
    return client.post(
        "/api/overtime/me",
        headers=headers,
        json={"entry_date": DAY, "half_hours": half_hours, "reason": reason},
    )


# ---------------------------------------------------------------------------
# 接口：同一个键只执行一次
# ---------------------------------------------------------------------------
def test_same_key_runs_once_and_replays_the_same_bytes(env, monkeypatch):
    client, db, accounts = env
    employee = _approved(accounts)
    headers = _bearer(client)

    calls = {"n": 0}
    original = OvertimeLedger.submit

    async def counted(self, *args, **kwargs):
        calls["n"] += 1
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(OvertimeLedger, "submit", counted)

    first = _submit(client, {**headers, "Idempotency-Key": "overtime-0001"})
    second = _submit(client, {**headers, "Idempotency-Key": "overtime-0001"})

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    # 业务层只跑了一次：第二次是回放，不是又写了一条。
    assert calls["n"] == 1
    assert _entries(db, employee["id"]) == 1
    # 回放逐字一致（缓存的是首次的字节，不是重新序列化）
    assert second.content == first.content
    assert second.headers["content-type"] == first.headers["content-type"]


def test_different_keys_write_two_entries(env):
    client, db, accounts = env
    employee = _approved(accounts)
    headers = _bearer(client)

    assert _submit(client, {**headers, "Idempotency-Key": "overtime-0001"}).status_code == 200
    assert _submit(client, {**headers, "Idempotency-Key": "overtime-0002"}).status_code == 200
    assert _entries(db, employee["id"]) == 2


def test_no_header_behaves_like_before(env):
    client, db, accounts = env
    employee = _approved(accounts)
    headers = _bearer(client)

    assert _submit(client, headers).status_code == 200
    assert _submit(client, headers).status_code == 200
    # 不带键就没有去重语义：两次都真的执行（与改造前逐字一致）。
    assert _entries(db, employee["id"]) == 2
    assert _keys(db) == 0


def test_same_key_is_isolated_between_employees(env):
    client, db, accounts = env
    a = _approved(accounts)
    b = _approved(accounts, PHONE_B, NAME_B)

    headers_a = _bearer(client)
    assert _submit(client, {**headers_a, "Idempotency-Key": "shared-key-01"}).status_code == 200
    headers_b = _bearer(client, PHONE_B)
    assert _submit(client, {**headers_b, "Idempotency-Key": "shared-key-01"}).status_code == 200

    assert _entries(db, a["id"]) == 1
    assert _entries(db, b["id"]) == 1


def test_key_too_short_is_rejected_without_writing(env):
    client, db, accounts = env
    employee = _approved(accounts)
    headers = _bearer(client)

    resp = _submit(client, {**headers, "Idempotency-Key": "short"})
    assert resp.status_code == 400
    assert "幂等键" in resp.json()["detail"]
    assert _entries(db, employee["id"]) == 0
    assert _keys(db) == 0


# ---------------------------------------------------------------------------
# 失败语义：5xx 删键可重试，4xx 也删键（不缓存错误）
# ---------------------------------------------------------------------------
def test_server_error_drops_the_key_so_retry_can_succeed(env, monkeypatch):
    client, db, accounts = env
    employee = _approved(accounts)
    headers = {**_bearer(client), "Idempotency-Key": "overtime-boom-01"}

    calls = {"n": 0}
    original = OvertimeLedger.submit

    async def flaky(self, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise HTTPException(status_code=500, detail="内部错误")
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(OvertimeLedger, "submit", flaky)

    first = _submit(client, headers)
    assert first.status_code == 500
    assert _keys(db) == 0

    second = _submit(client, headers)
    assert second.status_code == 200, second.text
    assert _entries(db, employee["id"]) == 1


def test_business_error_drops_the_key_and_is_not_cached(env):
    client, db, accounts = env
    employee = _approved(accounts)
    headers = {**_bearer(client), "Idempotency-Key": "overtime-bad-0001"}

    # 0.25 小时不是半小时的整数倍：服务层给中文 400。
    bad = _submit(client, headers, half_hours=0.25)
    assert bad.status_code == 400, bad.text
    assert _keys(db) == 0

    # 同一个键改用合法数值可以成功：错误响应没有被缓存成「永远失败」。
    ok = _submit(client, headers, half_hours=2.0)
    assert ok.status_code == 200, ok.text
    assert _entries(db, employee["id"]) == 1


# ---------------------------------------------------------------------------
# 并发：占位行还在时同键请求回 409，而不是双写
# ---------------------------------------------------------------------------
def test_in_flight_key_returns_409(env):
    client, db, accounts = env
    employee = _approved(accounts)
    headers = {**_bearer(client), "Idempotency-Key": "overtime-busy-01"}

    # 手工占位（模拟另一个请求正在执行）。
    assert _run(idempotency.begin(employee["id"], "overtime-busy-01")) is None

    resp = _submit(client, headers)
    assert resp.status_code == 409
    assert "正在处理" in resp.json()["detail"]
    assert _entries(db, employee["id"]) == 0


# ---------------------------------------------------------------------------
# 服务层：begin / complete / discard / purge 的契约
# ---------------------------------------------------------------------------
def test_service_round_trip(env):
    _client, db, accounts = env
    employee = _approved(accounts)

    assert _run(idempotency.begin(employee["id"], "roundtrip-01")) is None
    _run(idempotency.complete(employee["id"], "roundtrip-01", 200, '{"ok":true}'))
    replay = _run(idempotency.begin(employee["id"], "roundtrip-01"))
    assert replay is not None
    assert replay.status_code == 200
    assert replay.body == b'{"ok":true}'

    # 换个人用同一个键：互不影响。
    other = _approved(accounts, PHONE_B, NAME_B)
    assert _run(idempotency.begin(other["id"], "roundtrip-01")) is None


def test_discard_reopens_the_key(env):
    _client, db, accounts = env
    employee = _approved(accounts)

    assert _run(idempotency.begin(employee["id"], "discard-ok-01")) is None
    _run(idempotency.discard(employee["id"], "discard-ok-01"))
    assert _run(idempotency.begin(employee["id"], "discard-ok-01")) is None


def test_purge_expired_removes_old_rows_only(env):
    _client, db, accounts = env
    employee = _approved(accounts)
    assert _run(idempotency.begin(employee["id"], "purge-old-01")) is None
    assert _run(idempotency.begin(employee["id"], "purge-new-01")) is None

    async def _age() -> None:
        conn = db.table("hygiene_employees").conn
        await conn.execute(
            "UPDATE idempotency_keys SET created_at = NOW() - INTERVAL '30 days' WHERE key = ?",
            ("purge-old-01",),
        )
        await conn.commit()

    _run(_age())
    removed = _run(idempotency.purge_expired())
    assert removed == 1
    assert _keys(db) == 1
