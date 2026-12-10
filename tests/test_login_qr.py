#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""扫码登录票据（ADR 0173）：状态机、身份互斥、一次性、会话落地。

单独成例的两条，都是这个功能「看起来做了、实际没做到」时最容易漏的地方：

* **重放拿不到第二条会话。** 票一次性不是靠前端不再轮询，而是
  confirmed → consumed 那条带条件的 UPDATE；第二次轮询只会看到 consumed。
* **员工扫超管的码时票原样留在 pending。** 不是「拒了就拒了」：真超管还能接着扫。

服务层用例直接调 services.login_qr，HTTP 用例只补那些服务层证明不了的关节
（开关、Set-Cookie 落在展示端、错误码）。
"""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import api.auth as auth_module
import api.login_qr as qr_api
from config import settings
from database import DatabaseManager
from services import auth_service
from services import login_qr
from services.app_runtime import AppRuntime, set_runtime
from services.hygiene.accounts import EmployeeAccounts

PHONE = "13900139001"
PASSWORD = "password123"
NAME = "张三"

ADMIN_ACTOR = {"kind": "admin", "ref": "1", "name": "admin", "session_id": "s-admin"}
STAFF_ACTOR = {"kind": "staff", "ref": "101", "name": NAME, "session_id": "s-staff"}


def _run(coro):
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    return loop.run_until_complete(coro)


@pytest.fixture
def env(monkeypatch):
    db = DatabaseManager()
    _run(db.connect())
    set_runtime(AppRuntime(db=db))
    accounts = EmployeeAccounts(db)
    # api 层从 main.employee_accounts 拿单例；这里换成夹具里的那一份。
    monkeypatch.setattr(qr_api, "_get_accounts", lambda: accounts)

    app = FastAPI()
    app.include_router(auth_module.router)
    app.include_router(qr_api.router)

    with TestClient(app) as client:
        yield client, db, accounts
    _run(db.close())
    set_runtime(None)


# ── 小工具 ──────────────────────────────────────────────────────────────────


def _new(purpose, **kwargs):
    return _run(login_qr.new_ticket(purpose, **kwargs))


def _row(db, ticket_id):
    """直接读库：用来区分「惰性判出来」和「真写回了」。"""

    async def run():
        cursor = await db._conn.execute(
            "SELECT status, close_reason FROM login_qr_tickets WHERE ticket_id = ?",
            (ticket_id,),
        )
        row = await cursor.fetchone()
        await db._conn.commit()
        return dict(row) if row is not None else None

    return _run(run())


def _expire(db, ticket_id):
    """把票挪到过去 —— 过期是惰性判定的，不用等 120 秒。"""
    when = datetime.now(timezone.utc) - timedelta(seconds=5)

    async def run():
        await db._conn.execute(
            "UPDATE login_qr_tickets SET expires_at = ? WHERE ticket_id = ?",
            (when, ticket_id),
        )
        await db._conn.commit()

    _run(run())


def _issue_recorder():
    calls = []

    async def issue(kind, ref, remember):
        calls.append((kind, ref, remember))
        return {"kind": kind, "session_id": f"sess-{len(calls)}", "persistent": remember}

    return calls, issue


def _approved_employee(accounts):
    employee = _run(accounts.register(PHONE, PASSWORD, NAME))
    _run(accounts.approve(employee["id"]))
    return employee


# ── 状态机（服务层）────────────────────────────────────────────────────────


def test_happy_path_pending_scanned_confirmed_consumed(env):
    ticket = _new("admin")
    ticket_id = ticket["ticket_id"]

    assert _run(login_qr.peek(ticket_id))["status"] == login_qr.STATUS_PENDING

    scanned = _run(login_qr.claim(ticket_id, ADMIN_ACTOR))
    assert scanned["status"] == login_qr.STATUS_SCANNED
    assert scanned["scanned_by"] == {"kind": "admin", "name": "admin"}

    confirmed = _run(login_qr.confirm(ticket_id, ADMIN_ACTOR))
    assert confirmed["status"] == login_qr.STATUS_CONFIRMED

    calls, issue = _issue_recorder()
    done = _run(login_qr.poll(ticket_id, ticket["claim_secret"], issue=issue))
    assert done["status"] == login_qr.STATUS_CONSUMED
    assert done["session"]["session_id"] == "sess-1"
    assert calls == [("admin", "1", False)]


def test_replay_gets_no_second_session(env):
    ticket = _new("admin")
    _run(login_qr.claim(ticket["ticket_id"], ADMIN_ACTOR))
    _run(login_qr.confirm(ticket["ticket_id"], ADMIN_ACTOR))

    calls, issue = _issue_recorder()
    first = _run(login_qr.poll(ticket["ticket_id"], ticket["claim_secret"], issue=issue))
    second = _run(login_qr.poll(ticket["ticket_id"], ticket["claim_secret"], issue=issue))

    assert first["session"] is not None
    assert second["status"] == login_qr.STATUS_CONSUMED
    assert second["session"] is None
    # 这是整条链路的验收点：签发只发生一次，重放连 issue 都进不去。
    assert len(calls) == 1


def test_poll_requires_the_right_secret(env):
    ticket = _new("admin")
    with pytest.raises(login_qr.LoginQrError) as excinfo:
        _run(login_qr.poll(ticket["ticket_id"], "not-the-secret", issue=_issue_recorder()[1]))
    # 与「这张票不存在」同码：不让人用穷举分辨两者。
    assert excinfo.value.code == "not_found"
    assert _run(login_qr.peek(ticket["ticket_id"]))["status"] == login_qr.STATUS_PENDING


def test_staff_scanning_admin_ticket_leaves_it_pending(env):
    ticket = _new("admin")
    with pytest.raises(login_qr.LoginQrError) as excinfo:
        _run(login_qr.claim(ticket["ticket_id"], STAFF_ACTOR))
    assert excinfo.value.code == "identity_mismatch"

    view = _run(login_qr.peek(ticket["ticket_id"]))
    assert view["status"] == login_qr.STATUS_PENDING
    assert view["scanned_by"] is None
    # 真超管还能接着扫 —— 这就是「先判身份再动票」的意义。
    assert _run(login_qr.claim(ticket["ticket_id"], ADMIN_ACTOR))["status"] == login_qr.STATUS_SCANNED


def test_ticket_locks_to_one_identity(env):
    ticket = _new("staff")
    _run(login_qr.claim(ticket["ticket_id"], STAFF_ACTOR))

    other = dict(STAFF_ACTOR, ref="202", name="李四")
    with pytest.raises(login_qr.LoginQrError) as excinfo:
        _run(login_qr.claim(ticket["ticket_id"], other))
    # 不是「二维码坏了」，是「同事先扫到了」—— 前端要为这两种情况说不同的话。
    assert excinfo.value.code == "taken"

    # 同一个人再进来（确认页刷新）是幂等的，不报错。
    assert _run(login_qr.claim(ticket["ticket_id"], STAFF_ACTOR))["status"] == login_qr.STATUS_SCANNED


def test_second_staff_confirming_gets_taken(env):
    """票锁在 A 名下时，B 连确认/拒绝都不行，且票不会被 B 动掉。"""
    ticket = _new("staff")
    _run(login_qr.claim(ticket["ticket_id"], STAFF_ACTOR))
    other = dict(STAFF_ACTOR, ref="202", name="李四")

    for call in (login_qr.confirm, login_qr.reject):
        with pytest.raises(login_qr.LoginQrError) as excinfo:
            _run(call(ticket["ticket_id"], other))
        assert excinfo.value.code == "taken"

    # A 仍然是唯一能推进这张票的人。
    assert _run(login_qr.confirm(ticket["ticket_id"], STAFF_ACTOR))["status"] == login_qr.STATUS_CONFIRMED


def test_peek_by_me_compares_ref_not_just_kind(env):
    """`by_me` 必须按 kind + ref 算：两名员工都是 staff，只比 kind 会认错人。"""
    ticket = _new("staff")
    _run(login_qr.claim(ticket["ticket_id"], STAFF_ACTOR))
    other = dict(STAFF_ACTOR, ref="202", name="李四")

    assert _run(login_qr.peek(ticket["ticket_id"], {"staff": STAFF_ACTOR}))["by_me"] is True
    assert _run(login_qr.peek(ticket["ticket_id"], {"staff": other}))["by_me"] is False
    # 没登录也读得到票，只是不知道是谁的。
    assert _run(login_qr.peek(ticket["ticket_id"]))["by_me"] is False


def test_confirm_before_scan_is_closed(env):
    ticket = _new("admin")
    with pytest.raises(login_qr.LoginQrError) as excinfo:
        _run(login_qr.confirm(ticket["ticket_id"], ADMIN_ACTOR))
    assert excinfo.value.code == "closed"


def test_confirm_extends_the_claim_window(env):
    ticket = _new("admin", ttl_seconds=30)
    _run(login_qr.claim(ticket["ticket_id"], ADMIN_ACTOR))
    confirmed = _run(login_qr.confirm(ticket["ticket_id"], ADMIN_ACTOR))

    expires_at = datetime.fromisoformat(confirmed["expires_at"])
    window = int(settings.QR_LOGIN_CLAIM_WINDOW_SECONDS)
    # 确认之后不再受扫码时限约束：原 ttl 剩得再少，也还有一整个领取窗口。
    assert expires_at >= datetime.now(timezone.utc) + timedelta(seconds=window - 5)


def test_expired_ticket_is_closed_lazily(env):
    ticket = _new("admin")
    _expire(env[1], ticket["ticket_id"])

    # 轮询是 200 + status=expired（电脑端要据此显示「已过期，点击刷新」），不是抛错。
    polled = _run(login_qr.poll(ticket["ticket_id"], ticket["claim_secret"], issue=_issue_recorder()[1]))
    assert polled["status"] == login_qr.STATUS_EXPIRED
    assert polled["session"] is None
    assert _row(env[1], ticket["ticket_id"])["status"] == login_qr.STATUS_EXPIRED

    # 扫码端那侧是硬拒绝（410），票不能因为过期就又能被推进。
    with pytest.raises(login_qr.LoginQrError) as excinfo:
        _run(login_qr.claim(ticket["ticket_id"], ADMIN_ACTOR))
    assert excinfo.value.code == "expired"


def test_reject_closes_the_ticket(env):
    ticket = _new("staff")
    _run(login_qr.claim(ticket["ticket_id"], STAFF_ACTOR))
    rejected = _run(login_qr.reject(ticket["ticket_id"], STAFF_ACTOR))
    assert rejected["status"] == login_qr.STATUS_CANCELLED
    assert _row(env[1], ticket["ticket_id"])["close_reason"] == "rejected"

    # 取消之后再轮询：closed 是「已收尾」，不重开。
    assert _run(login_qr.poll(ticket["ticket_id"], ticket["claim_secret"], issue=_issue_recorder()[1]))["status"] == (
        login_qr.STATUS_CANCELLED
    )


def test_abort_requires_the_secret(env):
    ticket = _new("admin")
    with pytest.raises(login_qr.LoginQrError) as excinfo:
        _run(login_qr.abort(ticket["ticket_id"], "someone-elses-secret"))
    assert excinfo.value.code == "not_found"

    aborted = _run(login_qr.abort(ticket["ticket_id"], ticket["claim_secret"]))
    assert aborted["status"] == login_qr.STATUS_CANCELLED

    with pytest.raises(login_qr.LoginQrError) as excinfo:
        _run(login_qr.abort(ticket["ticket_id"], ticket["claim_secret"]))
    assert excinfo.value.code == "closed"


def test_peek_never_leaks_secret_or_employee_id(env):
    ticket = _new("staff")
    _run(login_qr.claim(ticket["ticket_id"], STAFF_ACTOR))
    view = _run(login_qr.peek(ticket["ticket_id"], {"staff": STAFF_ACTOR}))

    assert view["by_me"] is True
    assert view["scanned_by"] == {"kind": "staff", "name": NAME}
    # 投影里不能出现钥匙哈希，也不能出现别人的工号。
    assert "claim_hash" not in view
    assert "scanned_by_ref" not in view
    assert "101" not in str(view)


def test_purge_only_touches_long_expired_tickets(env):
    old = _new("admin")
    fresh = _new("admin")
    _expire(env[1], old["ticket_id"])

    assert _run(login_qr.purge_expired(grace_seconds=0)) >= 1
    assert _row(env[1], old["ticket_id"]) is None
    assert _row(env[1], fresh["ticket_id"]) is not None


# ── HTTP 面 ────────────────────────────────────────────────────────────────


def test_config_reports_switch_and_ttl(env):
    client = env[0]
    payload = client.get("/api/login-qr/config").json()
    assert payload["enabled"] is bool(settings.QR_LOGIN_ENABLED)
    assert payload["ttl_seconds"] == int(settings.QR_LOGIN_TTL_SECONDS)
    assert payload["claim_window_seconds"] == int(settings.QR_LOGIN_CLAIM_WINDOW_SECONDS)
    assert payload["base_url"] == (settings.ADMIN_BASE_URL or "").rstrip("/")


def test_create_ticket_returns_confirm_path(env):
    client = env[0]
    resp = client.post("/api/login-qr/tickets", json={"purpose": "staff"})
    assert resp.status_code == 201, resp.text
    payload = resp.json()
    assert payload["purpose"] == "staff"
    assert payload["claim_secret"]
    assert payload["confirm_path"] == f"/qr-confirm?t={payload['ticket_id']}&p=staff"


def test_create_ticket_rate_limit_says_how_long(env, monkeypatch):
    """限流要给出「还要等几秒」：前端据此倒计时并到点重试，而不是对着「请稍后再试」狂点。"""
    client = env[0]
    monkeypatch.setattr(qr_api, "QR_CREATE_MAX_PER_IP", 2)
    qr_api.qr_create_events.clear()
    try:
        for _ in range(2):
            assert client.post("/api/login-qr/tickets", json={"purpose": "staff"}).status_code == 201
        resp = client.post("/api/login-qr/tickets", json={"purpose": "staff"})
        assert resp.status_code == 429
        retry_after = int(resp.headers["retry-after"])
        assert 0 < retry_after <= qr_api.QR_CREATE_WINDOW_SECONDS
        assert f"请 {retry_after} 秒后再试" in resp.json()["detail"]
    finally:
        qr_api.qr_create_events.clear()


def test_disabled_switch_blocks_ticket_creation(env, monkeypatch):
    client = env[0]
    monkeypatch.setattr(settings, "QR_LOGIN_ENABLED", False)
    assert client.get("/api/login-qr/config").json()["enabled"] is False
    assert client.post("/api/login-qr/tickets", json={"purpose": "admin"}).status_code == 403


def test_poll_sets_cookie_on_show_device(env):
    """会话落在电脑上：cookie 由**展示端自己**那次轮询的响应下发。"""
    client = env[0]
    ticket = _new("admin")
    _run(login_qr.claim(ticket["ticket_id"], ADMIN_ACTOR))
    _run(login_qr.confirm(ticket["ticket_id"], ADMIN_ACTOR))

    resp = client.post(
        f"/api/login-qr/tickets/{ticket['ticket_id']}/status",
        json={"claim_secret": ticket["claim_secret"], "remember": False},
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["status"] == login_qr.STATUS_CONSUMED
    assert payload["session_issued"] is True

    session_id = resp.cookies.get(settings.SESSION_COOKIE_NAME)
    assert session_id
    # 与密码登录等价：同一张 sessions 表、同一套校验。
    assert _run(auth_service.validate_session_id(session_id)) is True

    # 重放：同一个钥匙再问一次，拿不到会话、也拿不到第二条 cookie。
    again = client.post(
        f"/api/login-qr/tickets/{ticket['ticket_id']}/status",
        json={"claim_secret": ticket["claim_secret"], "remember": False},
    )
    assert again.json()["session_issued"] is False
    assert again.cookies.get(settings.SESSION_COOKIE_NAME) is None


def test_poll_remember_uses_persistent_cookie(env):
    client = env[0]
    ticket = _new("admin")
    _run(login_qr.claim(ticket["ticket_id"], ADMIN_ACTOR))
    _run(login_qr.confirm(ticket["ticket_id"], ADMIN_ACTOR))

    resp = client.post(
        f"/api/login-qr/tickets/{ticket['ticket_id']}/status",
        json={"claim_secret": ticket["claim_secret"], "remember": True},
    )
    cookie_header = " ".join(resp.headers.get_list("set-cookie"))
    assert f"Max-Age={400 * 86400}" in cookie_header


def test_staff_cookie_cannot_scan_admin_ticket(env):
    client, db, accounts = env
    _approved_employee(accounts)
    login = _run(accounts.login(PHONE, PASSWORD))
    client.cookies.set(settings.STAFF_SESSION_COOKIE_NAME, login["session_id"])

    ticket = _new("admin")
    resp = client.post(f"/api/login-qr/tickets/{ticket['ticket_id']}/scan")
    # 手机上只有员工身份，而这张票要超管 —— 401，且票一个字节都不动。
    assert resp.status_code == 401, resp.text
    assert _row(db, ticket["ticket_id"])["status"] == login_qr.STATUS_PENDING

def test_peek_reports_by_me_over_http(env):
    """确认页靠 `by_me` 决定给不给「确认登录」按钮 —— 这一项必须从接口出来。"""
    client, db, accounts = env
    _approved_employee(accounts)
    login = _run(accounts.login(PHONE, PASSWORD))
    client.cookies.set(settings.STAFF_SESSION_COOKIE_NAME, login["session_id"])

    ticket = _new("staff")
    assert client.post(f"/api/login-qr/tickets/{ticket['ticket_id']}/scan").status_code == 200

    view = client.get(f"/api/login-qr/tickets/{ticket['ticket_id']}/peek").json()
    assert view["status"] == login_qr.STATUS_SCANNED
    assert view["by_me"] is True
    assert view["identity"]["name"] == NAME


def test_second_staff_scanning_gets_taken_over_http(env):
    """同事的账号先扫到：409 + 一句能照着做的话，而不是「二维码坏了」。"""
    client, db, accounts = env
    _approved_employee(accounts)
    ticket = _new("staff")

    first = _run(accounts.login(PHONE, PASSWORD))
    client.cookies.set(settings.STAFF_SESSION_COOKIE_NAME, first["session_id"])
    assert client.post(f"/api/login-qr/tickets/{ticket['ticket_id']}/scan").status_code == 200

    other = _run(accounts.register("13900139002", PASSWORD, "李四"))
    _run(accounts.approve(other["id"]))
    second = _run(accounts.login("13900139002", PASSWORD))
    client.cookies.set(settings.STAFF_SESSION_COOKIE_NAME, second["session_id"])

    resp = client.post(f"/api/login-qr/tickets/{ticket['ticket_id']}/scan")
    assert resp.status_code == 409, resp.text
    assert "另一个账号" in resp.json()["detail"]
    # 票还锁在张三名下，李四这一下什么都没改。
    row = _row(db, ticket["ticket_id"])
    assert row["status"] == login_qr.STATUS_SCANNED


def test_retention_hook_runs_the_ticket_purge(env, monkeypatch):
    """过期票据的清理挂在日志维护节拍上（见 main.py 的 hook 注册）。"""
    import inspect

    import main as main_module

    calls = []

    async def fake_purge(**kwargs):
        calls.append(kwargs)
        return 0

    monkeypatch.setattr(login_qr, "purge_expired", fake_purge)
    _run(main_module._login_qr_retention_maintenance())
    assert calls == [{}]
    # 真正的风险是「函数写好了但没人调用」—— 钩子必须真的挂上去。
    assert "add_maintenance_hook(_login_qr_retention_maintenance)" in inspect.getsource(main_module)


# ── 总开关（设置页）──────────────────────────────────────────────────────


def test_switch_defaults_to_on_when_never_touched(env):
    db = env[1]
    assert _run(login_qr.stored_switch(db)) is None
    assert _run(login_qr.is_enabled(db)) is True

    _run(login_qr.set_enabled(db, False))
    assert _run(login_qr.stored_switch(db)) is False
    assert _run(login_qr.is_enabled(db)) is False

    _run(login_qr.set_enabled(db, True))
    assert _run(login_qr.is_enabled(db)) is True


@pytest.fixture
def admin_api_key(monkeypatch):
    """给设置面一个能用的一次性管理员凭据（本机还没初始化超管时也能调）。"""
    monkeypatch.setattr(settings, "ADMIN_API_KEY", "test-admin-key")
    return {"X-Admin-Token": "test-admin-key"}


def test_settings_requires_admin_auth(env):
    client = env[0]
    assert client.get("/api/login-qr/settings").status_code == 401
    assert client.put("/api/login-qr/settings", json={"enabled": False}).status_code == 401


def test_runtime_switch_gates_the_whole_feature(env, admin_api_key):
    """设置页关掉之后：登录页入口消失、建票 403、正在看的票也 403。"""
    client, db, _accounts = env
    ticket = _new("admin")

    off = client.put("/api/login-qr/settings", json={"enabled": False}, headers=admin_api_key)
    assert off.status_code == 200, off.text
    body = off.json()
    assert body["enabled"] is False
    assert body["runtime_enabled"] is False
    assert body["deploy_enabled"] is True

    assert client.get("/api/login-qr/config").json()["enabled"] is False
    assert client.post("/api/login-qr/tickets", json={"purpose": "admin"}).status_code == 403
    assert client.get(f"/api/login-qr/tickets/{ticket['ticket_id']}/peek").status_code == 403
    # 已出的票不会因此被作废：拨回来还能用。
    assert _row(db, ticket["ticket_id"])["status"] == login_qr.STATUS_PENDING

    on = client.put("/api/login-qr/settings", json={"enabled": True}, headers=admin_api_key)
    assert on.status_code == 200, on.text
    assert on.json()["enabled"] is True
    assert client.get("/api/login-qr/config").json()["enabled"] is True
    assert client.post("/api/login-qr/tickets", json={"purpose": "admin"}).status_code == 201


def test_settings_reads_switch_even_when_off(env, admin_api_key):
    """设置页要能把开关拨回来 —— 关掉时 GET 必须照回 200。"""
    client, db, _accounts = env
    _run(login_qr.set_enabled(db, False))

    resp = client.get("/api/login-qr/settings", headers=admin_api_key)
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["enabled"] is False
    assert payload["runtime_enabled"] is False
    assert payload["deploy_enabled"] is True
    assert payload["updated_at"]


def test_deploy_switch_is_a_hard_gate(env, admin_api_key, monkeypatch):
    """部署配置关着时，界面上拨不回来 —— 写进去也不会生效，不如直接拒绝。"""
    client = env[0]
    monkeypatch.setattr(settings, "QR_LOGIN_ENABLED", False)

    settings_view = client.get("/api/login-qr/settings", headers=admin_api_key).json()
    assert settings_view["deploy_enabled"] is False
    assert settings_view["enabled"] is False

    resp = client.put("/api/login-qr/settings", json={"enabled": True}, headers=admin_api_key)
    assert resp.status_code == 409, resp.text
    assert "QR_LOGIN_ENABLED" in resp.json()["detail"]
    # 被拒绝的写不能留下任何痕迹：库里的运行期开关仍是「没设过」。
    assert _run(login_qr.stored_switch(env[1])) is None
