#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""排班 HTTP 面（薄缝）：一条真实请求链路，铺排班的服务层测试不用重跑。

薄缝只回答「谁能打、打进去会怎样」：管理端会话能配规则并立刻在月历上看见；
匿名两边都不行。票 05 起有两扇门 —— 店长那几条只认管理端会话，员工那几条
（`/me`、`/me/month`、票 08 的 `/me/requests`、票 09 的 `/me/colleagues` 与
`/me/swaps`）只认手机端 cookie（票 02 时这里断言的是「一条员工路由都没有」）。
"""

import asyncio
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import api.auth as auth_module
import api.scheduling as scheduling_module
import services.realtime.workbench as workbench_module
from config import settings
from database import CHINA_TZ, DatabaseManager
from services.app_runtime import AppRuntime, set_runtime
from services.business_day import current_workbench_date
from services.hygiene.accounts import EmployeeAccounts
from services.scheduling.store import (
    BACKFILL_DAYS,
    MAX_BATCH_CELLS,
    MAX_REQUEST_NOTE,
    SchedulingError,
    SchedulingStore,
)

PASSWORD = "password123"
ADMIN = {"username": "admin", "password": PASSWORD, "confirm_password": PASSWORD}
PHONE = "13800138000"
NAME = "张三"
FIXED_NOW = datetime(2026, 9, 24, 10, 0, tzinfo=CHINA_TZ)
TODAY = "2026-09-24"


def _get_loop():
    try:
        return asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        return loop


def _run(coro):
    return _get_loop().run_until_complete(coro)


@pytest.fixture
def scheduling_http(tmp_path, monkeypatch):
    """一条真实请求链路，钟钉在 `FIXED_NOW` 上。

    路由里现造的 `SchedulingStore(db)` 用的是默认时钟（真实时间），而这份文件里的
    断言全是围着 2026-09-24 写的（今天、往后四天、月历那个月、换班能到的那一天）。
    真钟一走过 06:00 那个切日点，写死的日子就整片错位 —— 一次性的注入比在每个
    用例里现算相对日期更不容易再腐（`tests/test_scheduling.py` 也是注入时钟的）。
    """
    real_init = SchedulingStore.__init__

    def _pinned_init(self, *args, **kwargs):
        # 不抄真实签名：将来 `__init__` 多一个参数，抄下来的那份会以 `TypeError`
        # 打死这一整个文件；`setdefault` 也让显式传 `now=` 的调用方照旧说了算。
        kwargs.setdefault("now", lambda: FIXED_NOW)
        return real_init(self, *args, **kwargs)

    monkeypatch.setattr(SchedulingStore, "__init__", _pinned_init)

    old = settings.DATABASE_DIR
    settings.DATABASE_DIR = str(tmp_path)
    db = DatabaseManager()
    _run(db.connect())
    set_runtime(AppRuntime(db=db))
    accounts = EmployeeAccounts(db, now=lambda: FIXED_NOW)
    _run(SchedulingStore(db, now=lambda: FIXED_NOW).prepare())

    app = FastAPI()
    app.include_router(auth_module.router)
    app.include_router(scheduling_module.router)
    with TestClient(app) as client:
        assert client.post("/api/auth/init", json=ADMIN).status_code == 200
        login = client.post(
            "/api/auth/login",
            json={"username": ADMIN["username"], "password": PASSWORD},
        )
        assert login.status_code == 200, login.text
        yield client, db, accounts
    _run(db.close())
    set_runtime(None)
    settings.DATABASE_DIR = old


class _FakeConnection:
    """`SchedulingStore` 只要求一个带 `_conn` 的对象 —— 哨兵用例不碰库，只要那个形状。"""

    _conn = object()


def test_the_default_clock_is_still_the_wall_clock():
    """上面那个夹具把默认钟钉在 `FIXED_NOW` 上；这一条把「产品代码的默认钟还是真实时间」钉回来。

    没有它的话，全仓再没有一处用 `SchedulingStore(...)` 的默认时钟（其余调用点都显式
    传 `now=`）—— 哪天默认值被写死、或者传参漏了，日期相关的用例会一起安静地测同一件事。
    """
    store = SchedulingStore(_FakeConnection())
    assert store.today() == current_workbench_date(datetime.now(CHINA_TZ))


def _employee_id(accounts, phone=PHONE, name=NAME):
    employee = _run(accounts.register(phone, PASSWORD, name))
    _run(accounts.approve(employee["id"]))
    return employee["id"]


def _zone(db, name="案板"):
    """在卫生那张区表里建一个区（`hygiene_zones`）—— 排班这边不建自己的名单。"""

    async def _insert():
        now = FIXED_NOW.isoformat()
        cur = await db._conn.execute(
            """INSERT INTO hygiene_zones (name, day_shift, night_shift, created_at, updated_at)
               VALUES (?, 1, 1, ?, ?)""",
            (name, now, now),
        )
        await db._conn.commit()
        return int(cur.lastrowid)

    return _run(_insert())


def test_scheduling_routes_need_a_session_or_the_schedule_cap(scheduling_http, monkeypatch):
    """匿名 401；员工会话有效但没有「人事管理」能力 → 403（不是 404、也不再是 401）。

    2026-10-14 用户裁定：排班那一面不再只认管理端会话 —— 花名册上勾了「人事管理」
    （`schedule`）的员工用**员工会话**也能改全店排班；2026-10-31 起考勤表并进同一项，
    显示名随之从「排班管理」改成「人事管理」。判定见 `api/scheduling.py` 的
    `_schedule_edit`：管理端会话直接放行，员工会话要那一项能力，被拒是 403
    （「你没这个权限」）而不是 401（「你没登录」）—— 后者会把「权限不够」说成「会话没了」。
    """
    client, db, accounts = scheduling_http
    client.cookies.clear()

    assert client.get("/api/scheduling/shifts").status_code == 401
    assert client.get("/api/scheduling/calendar", params={"month": "2026-09"}).status_code == 401
    # 票 A 的周表也在这扇门后面（只读也是店长的动作）。
    assert client.get("/api/scheduling/week").status_code == 401
    assert client.get("/api/scheduling/roster").status_code == 401
    assert client.put("/api/scheduling/rules/1", json={"cycle": [1]}).status_code == 401
    assert client.put(
        "/api/scheduling/zone-defaults/1", json={"shift_id": 1, "zone_id": 1}
    ).status_code == 401
    # 票 07 的两条单日覆盖也挂同一扇门（读写都算店长的动作）；票 14 的批量落笔同理。
    assert client.put("/api/scheduling/overrides/1/2026-09-25", json={}).status_code == 401
    assert client.delete("/api/scheduling/overrides/1/2026-09-25").status_code == 401
    assert client.post(
        "/api/scheduling/overrides/batch", json={"action": "rest", "items": []}
    ).status_code == 401
    # 票 08 的待办三条同理：批 / 驳是店长的动作。
    assert client.get("/api/scheduling/inbox").status_code == 401
    assert client.post("/api/scheduling/inbox/1/approve").status_code == 401
    assert client.post("/api/scheduling/inbox/1/reject").status_code == 401
    # 票 11 的班次表编辑：加、改、删、调顺序，连编辑页读的全表都只认店长。
    assert client.get("/api/scheduling/shifts/manage").status_code == 401
    assert client.post("/api/scheduling/shifts", json={"name": "中班"}).status_code == 401
    assert client.put("/api/scheduling/shifts/order", json={"ids": [1, 2]}).status_code == 401
    assert client.put("/api/scheduling/shifts/1", json={"name": "早班"}).status_code == 401
    assert client.delete("/api/scheduling/shifts/1").status_code == 401

    # 员工会话本身不是店长那一档：没勾「人事管理」时一律 403（会话在、权限不在）。
    _employee_id(accounts)
    _wire_staff_accounts(monkeypatch, accounts)
    login = _run(accounts.login(PHONE, PASSWORD))
    client.cookies.clear()
    client.cookies.set(settings.STAFF_SESSION_COOKIE_NAME, login["session_id"])
    denied = client.get("/api/scheduling/calendar", params={"month": "2026-09"})
    assert denied.status_code == 403, denied.text
    assert "人事管理" in denied.json()["detail"]


def test_admin_can_configure_and_see_it_on_the_calendar(scheduling_http):
    client, _db, accounts = scheduling_http
    employee_id = _employee_id(accounts)

    shifts = client.get("/api/scheduling/shifts").json()["shifts"]
    assert [shift["name"] for shift in shifts] == ["白班", "夜班"]
    day_id = shifts[0]["id"]

    # 一进来月历是空的（没人配规则）。
    empty = client.get("/api/scheduling/calendar", params={"month": "2026-09"}).json()
    assert empty["today"] == TODAY
    assert all(day["total"] == 0 for day in empty["days"])

    saved = client.put(f"/api/scheduling/rules/{employee_id}", json={"cycle": [day_id]})
    assert saved.status_code == 200, saved.text
    assert saved.json()["cycle"] == [day_id]

    calendar = client.get("/api/scheduling/calendar", params={"month": "2026-09"}).json()
    cells = {day["business_date"]: day for day in calendar["days"]}
    assert cells[TODAY]["counts"][str(day_id)] == 1
    assert cells[TODAY]["is_today"] is True

    detail = client.get("/api/scheduling/day", params={"date": TODAY}).json()
    assert detail["total"] == 1
    assert [person["name"] for person in detail["groups"][0]["people"]] == [NAME]

    roster = client.get("/api/scheduling/roster").json()
    listed = [row for row in roster["employees"] if row["id"] == employee_id][0]
    assert listed["rule"]["cycle"] == [day_id]

    assert client.delete(f"/api/scheduling/rules/{employee_id}").status_code == 200
    after = client.get("/api/scheduling/calendar", params={"month": "2026-09"}).json()
    assert all(day["total"] == 0 for day in after["days"])


def test_cycle_editor_round_trip(scheduling_http):
    """票 04：店长编一条「白白夜休」的周期，月历按周期走，写错要说清第几格。"""
    client, _db, accounts = scheduling_http
    employee_id = _employee_id(accounts)
    shifts = client.get("/api/scheduling/shifts").json()["shifts"]
    day_id, night_id = shifts[0]["id"], shifts[1]["id"]

    # 规则编辑页的天数上限跟服务端常量一起下来，前端不写死一份。
    roster = client.get("/api/scheduling/roster").json()
    assert roster["max_cycle_days"] >= 7

    cycle = [day_id, day_id, night_id, None]
    saved = client.put(
        f"/api/scheduling/rules/{employee_id}",
        json={"cycle": cycle, "anchor_date": TODAY},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["anchor_date"] == TODAY

    calendar = client.get("/api/scheduling/calendar", params={"month": "2026-09"}).json()
    cells = {item["business_date"]: item for item in calendar["days"]}
    assert cells["2026-09-24"]["counts"][str(day_id)] == 1  # 周期第 1 格
    assert cells["2026-09-26"]["counts"][str(night_id)] == 1  # 第 3 格
    assert cells["2026-09-27"]["total"] == 0  # 第 4 格 = 休
    assert cells["2026-09-28"]["counts"][str(day_id)] == 1  # 第 5 天回到第 1 格

    rest = client.get("/api/scheduling/day", params={"date": "2026-09-27"}).json()
    assert rest["total"] == 0
    assert rest["off_count"] == 1

    bad = client.put(
        f"/api/scheduling/rules/{employee_id}",
        json={"cycle": [day_id, 999999, day_id]},
    )
    assert bad.status_code == 400, bad.text
    assert "第 2 格" in bad.json()["detail"]


def test_admin_can_pin_a_fixed_zone_per_shift(scheduling_http):
    """票 03：配了固定区之后，当天名单上就写着「谁 · 在哪个区」。"""
    client, db, accounts = scheduling_http
    employee_id = _employee_id(accounts)
    day_id = client.get("/api/scheduling/shifts").json()["shifts"][0]["id"]
    zone_id = _zone(db, "案板")

    roster = client.get("/api/scheduling/roster").json()
    # 名单只有一份，是卫生那条线建的（排班经公共层读出来）；两个班次开关跟着一起出。
    assert roster["zones"] == [
        {"id": zone_id, "name": "案板", "day_shift": 1, "night_shift": 1}
    ]
    assert roster["employees"][0]["zone_defaults"] == {}

    saved = client.put(
        f"/api/scheduling/zone-defaults/{employee_id}",
        json={"shift_id": day_id, "zone_id": zone_id},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json() == {
        "employee_id": employee_id,
        "shift_id": day_id,
        "zone_id": zone_id,
    }

    assert (
        client.put(f"/api/scheduling/rules/{employee_id}", json={"cycle": [day_id]}).status_code
        == 200
    )
    detail = client.get("/api/scheduling/day", params={"date": TODAY}).json()
    # `overridden`/`zone_id` 是票 07 加的：这一行是规则铺的，不是店长手改的；
    # 区按 id 也给一份，编辑器要按 id 预填下拉（名字没有唯一约束）。
    # `leave` 是票 08 加的：请假批下来之后那天没有班次，但和「本来就休」分得开。
    assert detail["groups"][0]["people"] == [
        {
            "id": employee_id,
            "name": NAME,
            "zone": "案板",
            "zone_id": zone_id,
            "overridden": False,
            # 票 07：这一行不是「休半天」（那天上整天）。
            "half_rest": False,
            "leave": False,
            # 销假（2026-11-29）：不在请假里就没有可销的申请。
            "leave_request": None,
        }
    ]

    # 挑了一个不存在的区：说得出「工作区不存在」，不是一句「参数不合法」。
    bad = client.put(
        f"/api/scheduling/zone-defaults/{employee_id}",
        json={"shift_id": day_id, "zone_id": 987654},
    )
    assert bad.status_code == 400
    assert bad.json()["detail"] == "工作区不存在：请先在卫生的工作区页面新建，或刷新本页"

    # 清掉 = 回到「未配区」，人还留在那天的名单上（票 03 的验收项）。
    cleared = client.put(
        f"/api/scheduling/zone-defaults/{employee_id}",
        json={"shift_id": day_id, "zone_id": None},
    )
    assert cleared.status_code == 200
    assert cleared.json()["zone_id"] is None
    detail = client.get("/api/scheduling/day", params={"date": TODAY}).json()
    assert detail["groups"][0]["people"][0]["zone"] is None


def test_bad_input_is_a_400_and_unknown_employee_is_a_404(scheduling_http):
    client, _db, accounts = scheduling_http
    employee_id = _employee_id(accounts)

    # 每种错各有各的话：店长要能看出是月份写错了还是班次挑错了，
    # 「排班参数不合法」一句糊过去等于没说。
    month = client.get("/api/scheduling/calendar", params={"month": "2026-9"})
    assert month.status_code == 400
    assert month.json()["detail"] == "月份格式应该是 YYYY-MM"
    assert month.headers["x-error-code"] == "invalid_month"
    day = client.get("/api/scheduling/day", params={"date": "24/09/2026"})
    assert day.status_code == 400
    assert day.json()["detail"] == "日期格式应该是 YYYY-MM-DD"
    assert day.headers["x-error-code"] == "invalid_business_date"
    # 空周期在请求形状这一层就被挡下（pydantic），所以是 422 而不是 400。
    assert client.put(f"/api/scheduling/rules/{employee_id}", json={"cycle": []}).status_code == 422
    shift = client.put(f"/api/scheduling/rules/{employee_id}", json={"cycle": [999]})
    assert shift.status_code == 400
    # 票 04 起这句话带格号：规则编辑页要能指出错在哪一天。
    assert shift.json()["detail"] == "轮转周期第 1 格引用的班次不存在或已停用：请重新选那一天的班次"
    assert shift.headers["x-error-code"] == "unknown_shift_in_cycle"
    missing = client.put("/api/scheduling/rules/9999", json={"cycle": [1]})
    assert missing.status_code == 404
    assert missing.json()["detail"] == "员工不存在"
    assert missing.headers["x-error-code"] == "unknown_employee"


def test_missing_table_is_a_503_with_instructions():
    """0005 还没应用时，页面拿到的是「去数据库迁移面板」，不是一个 500。"""
    from api.scheduling import _SCHEDULING_ERRORS
    from services.scheduling import SchedulingError

    exc = _SCHEDULING_ERRORS.http(
        SchedulingError("not_migrated", "UndefinedTableError: staff_shifts")
    )
    assert exc.status_code == 503
    assert "0005_scheduling.sql" in exc.detail
    # 错误码仍随响应头出去（前端靠它换呈现，不靠文案匹配）。
    assert exc.headers["X-Error-Code"] == "not_migrated"


def test_dirty_rule_data_skips_that_person_instead_of_a_400(scheduling_http):
    """人工改库把起点写成垃圾：接口照常 200（那个人被跳过），不是一个 500。

    缺陷 1 之前这里断言的是 400 —— 那条 400 会把**全店**的月历、当天、待办和名单一起
    带下去，而名单面板是唯一能重配周期的入口（店长等于自锁，只能进库改）。现在脏规则
    只影响它自己那一个人：别人照常排，名单面板把那条标成「读不出来」让店长重配。
    """
    client, db, accounts = scheduling_http
    employee_id = _employee_id(accounts)
    day_id = client.get("/api/scheduling/shifts").json()["shifts"][0]["id"]
    saved = client.put(f"/api/scheduling/rules/{employee_id}", json={"cycle": [day_id]})
    assert saved.status_code == 200, saved.text

    async def _dirty():
        await db._conn.execute(
            "UPDATE scheduling_rules SET anchor_date = ? WHERE employee_id = ?",
            ("昨天", employee_id),
        )
        await db._conn.commit()

    _run(_dirty())
    calendar = client.get("/api/scheduling/calendar", params={"month": "2026-09"})
    assert calendar.status_code == 200, calendar.text
    # 配规则那天铺下的行还在（脏规则只是不再往下铺，不删已经写好的行）。
    cells = {item["business_date"]: item for item in calendar.json()["days"]}
    assert cells[TODAY]["total"] == 1
    # 名单面板照常打开，并且**把那条坏规则标出来** —— 店长就是靠这一页重配的。
    roster = client.get("/api/scheduling/roster")
    assert roster.status_code == 200, roster.text
    rule = [
        item for item in roster.json()["employees"] if item["id"] == employee_id
    ][0]["rule"]
    assert rule == {"cycle": None, "anchor_date": None, "invalid": True}


def test_error_details_never_leak_the_placeholder():
    """`{}` 是给「说清哪里错」用的：缺细节时不能把字面 `{}` 端给店长看。"""
    from api.scheduling import _ERROR_DETAILS, _SCHEDULING_ERRORS
    from services.scheduling import SchedulingError

    for code in _ERROR_DETAILS:
        exc = _SCHEDULING_ERRORS.http(SchedulingError(code))
        assert "{}" not in exc.detail, code
        # 每条拒绝都带稳定错误码，文案怎么改都不影响前端认这一条。
        assert exc.headers["X-Error-Code"] == code, code
    formatted = _SCHEDULING_ERRORS.http(SchedulingError("unknown_shift_in_cycle", "3")).detail
    assert "第 3 格" in formatted


def test_half_migrated_store_still_serves_the_calendar(scheduling_http):
    """0005 应用了、0006 还没应用：月历照常，只有名单面板给 503 和该跑哪个脚本。

    门店顺序是「先更新代码、再在 Admin 应用迁移」，这段窗口真的会出现；`/roster`
    在票 03 之后要读 `scheduling_zone_defaults`，所以它是第一个撞上的。
    """
    client, db, _accounts = scheduling_http

    async def _rename(source, target):
        await db._conn.execute(f"ALTER TABLE {source} RENAME TO {target}")
        await db._conn.commit()

    _run(_rename("scheduling_zone_defaults", "scheduling_zone_defaults_tmp"))
    try:
        roster = client.get("/api/scheduling/roster")
        assert roster.status_code == 503, roster.text
        assert "0006_scheduling_zone_defaults.sql" in roster.json()["detail"]
        # 不读那张表的两个入口照旧能用（否则整页都打不开，店长连月历都看不了）。
        assert client.get("/api/scheduling/calendar", params={"month": "2026-09"}).status_code == 200
        assert client.get("/api/scheduling/shifts").status_code == 200
    finally:
        _run(_rename("scheduling_zone_defaults_tmp", "scheduling_zone_defaults"))


def test_missing_overrides_table_is_a_503_that_names_it(scheduling_http):
    """0007 还没应用：单日覆盖整条给 503，并且点名该跑哪个脚本。

    这是票 07 引入的新耦合 —— 展开（`_expand_rows`）现在要读覆盖表，所以
    「配轮转规则」也跟着一起 503。**不说清楚的话，店长只会看到「保存失败」**：
    文案里三个脚本都点名（0005/0006/0007），照着跑哪个都对。
    """
    client, db, accounts = scheduling_http
    employee_id = _employee_id(accounts)
    day_id = client.get("/api/scheduling/shifts").json()["shifts"][0]["id"]

    async def _rename(source, target):
        await db._conn.execute(f"ALTER TABLE {source} RENAME TO {target}")
        await db._conn.commit()

    _run(_rename("scheduling_overrides", "scheduling_overrides_tmp"))
    try:
        saved = client.put("/api/scheduling/overrides/1/2026-09-25", json={"is_rest": True})
        assert saved.status_code == 503, saved.text
        assert "0007_scheduling_overrides.sql" in saved.json()["detail"]
        # 展开要读覆盖表 → 配规则也撞同一堵墙（读月历/当日不读它，照旧 200）。
        rule = client.put(f"/api/scheduling/rules/{employee_id}", json={"cycle": [day_id]})
        assert rule.status_code == 503, rule.text
        assert client.get("/api/scheduling/calendar", params={"month": "2026-09"}).status_code == 200
        assert client.get("/api/scheduling/day", params={"date": TODAY}).status_code == 200
    finally:
        _run(_rename("scheduling_overrides_tmp", "scheduling_overrides"))


# ── 票 05：员工那条门 ────────────────────────────────────────────────────


def _wire_staff_accounts(monkeypatch, accounts):
    """把员工账号挂到 `main.employee_accounts` 上：员工会话的查找口在那里。"""
    import main

    monkeypatch.setattr(main, "employee_accounts", accounts)


def _staff_cookie(client, accounts, phone=PHONE):
    """换员工那个 cookie（跟管理端是两个名字），登录用的是同一套账号。"""
    session_id = _run(accounts.login(phone, PASSWORD))["session_id"]
    client.cookies.clear()
    client.cookies.set(settings.STAFF_SESSION_COOKIE_NAME, session_id)
    return session_id


def _admin_cookie(client):
    """先把管理端会话记下来：`_staff_cookie` 会清掉所有 cookie，往返两边时要把它换回来。"""
    return client.cookies.get(settings.SESSION_COOKIE_NAME)


def _as_manager(client, session_id):
    client.cookies.clear()
    client.cookies.set(settings.SESSION_COOKIE_NAME, session_id)


def test_staff_me_returns_their_own_next_days(scheduling_http, monkeypatch):
    """验收 2/3/5/7：员工拿手机端那个 cookie 读到自己的班，跟店长配的是同一件事。"""
    client, db, accounts = scheduling_http
    employee_id = _employee_id(accounts)
    day_id = client.get("/api/scheduling/shifts").json()["shifts"][0]["id"]
    zone_id = _zone(db, "案板")
    assert (
        client.put(
            f"/api/scheduling/zone-defaults/{employee_id}",
            json={"shift_id": day_id, "zone_id": zone_id},
        ).status_code
        == 200
    )
    assert (
        client.put(f"/api/scheduling/rules/{employee_id}", json={"cycle": [day_id]}).status_code
        == 200
    )

    _wire_staff_accounts(monkeypatch, accounts)
    _staff_cookie(client, accounts)

    me = client.get("/api/scheduling/me")
    assert me.status_code == 200, me.text
    body = me.json()
    assert body["employee"] == {"id": employee_id, "name": NAME}
    # 「今天」是排班自己那个 06:00 切日的今天，跟月历同一个日期。
    assert body["today"] == TODAY
    assert [item["business_date"] for item in body["days"]] == [
        "2026-09-24",
        "2026-09-25",
        "2026-09-26",
        "2026-09-27",
    ]
    first = body["days"][0]
    assert (first["is_today"], first["shift_name"], first["zone_name"]) == (
        True,
        "白班",
        "案板",
    )
    assert all(item["is_today"] is False for item in body["days"][1:])


def test_a_rest_day_still_has_its_own_row(scheduling_http, monkeypatch):
    """验收 3：休那天有行（`scheduled` 为真、班次为空）——

    「今天休」和「今天没你的班」在员工页上是两句话，判据得从服务端下来。
    """
    client, _db, accounts = scheduling_http
    employee_id = _employee_id(accounts)
    day_id = client.get("/api/scheduling/shifts").json()["shifts"][0]["id"]
    # 店长配一条「上一天、休一天」：休那天也得有一行下来。
    assert (
        client.put(
            f"/api/scheduling/rules/{employee_id}", json={"cycle": [day_id, None]}
        ).status_code
        == 200
    )

    _wire_staff_accounts(monkeypatch, accounts)
    _staff_cookie(client, accounts)
    body = client.get("/api/scheduling/me").json()

    assert [item["scheduled"] for item in body["days"]] == [True] * 4
    assert [item["shift_name"] for item in body["days"]] == ["白班", None, "白班", None]


def test_staff_without_any_rule_sees_no_shift_not_an_error(scheduling_http, monkeypatch):
    """验收 6：一条规则都没配的人 —— 四天都占着行、都标着「还没排」。"""
    client, _db, accounts = scheduling_http
    _employee_id(accounts)
    _wire_staff_accounts(monkeypatch, accounts)
    _staff_cookie(client, accounts)

    body = client.get("/api/scheduling/me").json()

    assert [item["scheduled"] for item in body["days"]] == [False] * 4
    assert [item["shift_name"] for item in body["days"]] == [None] * 4
    assert [item["business_date"] for item in body["days"]] == [
        "2026-09-24",
        "2026-09-25",
        "2026-09-26",
        "2026-09-27",
    ]


def test_the_two_doors_do_not_open_each_other(scheduling_http, monkeypatch):
    """验收 7：同一套员工账号、同一个 cookie；两扇门看的是两个 cookie 名。"""
    client, _db, accounts = scheduling_http
    _employee_id(accounts)
    _wire_staff_accounts(monkeypatch, accounts)

    # 管理端会话打不开员工的门（薄缝里这会儿挂着的就是管理端会话）。
    denied = client.get("/api/scheduling/me")
    assert denied.status_code == 401
    assert denied.json()["detail"] == "需要员工登录"
    # 票 08：请假申请那三条也是员工门 —— 店长的会话读不到、也提不了。
    assert client.get("/api/scheduling/me/requests").status_code == 401
    assert client.post(
        "/api/scheduling/me/requests", json={"start_date": "2026-09-28"}
    ).status_code == 401
    # 票 09 的换班四条同理：能找谁换、提一条、替对方点头 / 摇头，都只认员工自己的 cookie。
    assert client.get("/api/scheduling/me/colleagues").status_code == 401
    assert client.post(
        "/api/scheduling/me/swaps", json={"peer_employee_id": 2, "business_date": "2026-09-28"}
    ).status_code == 401
    assert client.post("/api/scheduling/me/swaps/1/accept").status_code == 401
    assert client.post("/api/scheduling/me/swaps/1/reject").status_code == 401
    # 票 11 给店长那扇门加了班次表的编辑：读含停用的全表、加、改、删、调顺序都在这儿。
    assert client.get("/api/scheduling/shifts/manage").status_code == 200

    _staff_cookie(client, accounts)
    assert client.get("/api/scheduling/me").status_code == 200
    assert client.get("/api/scheduling/me/requests").status_code == 200
    assert client.get("/api/scheduling/me/colleagues").status_code == 200
    # 反过来也一样：员工会话读不到店长的任何一条（周表、待办、班次表的编辑都在里面）。
    # 被拒是 403（会话在、权限不在）—— 2026-10-14 起店长那一面也认「员工会话 + 人事管理」，
    # 所以「没登录」那句 401 不再是这里的答案。
    assert client.get("/api/scheduling/roster").status_code == 403
    assert client.get("/api/scheduling/calendar", params={"month": "2026-09"}).status_code == 403
    assert client.get("/api/scheduling/week").status_code == 403
    assert client.get("/api/scheduling/inbox").status_code == 403
    assert client.post("/api/scheduling/inbox/1/approve").status_code == 403
    assert client.get("/api/scheduling/shifts/manage").status_code == 403
    assert client.post("/api/scheduling/shifts", json={"name": "中班"}).status_code == 403
    assert client.put("/api/scheduling/shifts/order", json={"ids": [1, 2]}).status_code == 403
    assert client.put("/api/scheduling/shifts/1", json={"name": "早班"}).status_code == 403
    assert client.delete("/api/scheduling/shifts/1").status_code == 403

    client.cookies.clear()
    assert client.get("/api/scheduling/me").status_code == 401
    assert client.get("/api/scheduling/roster").status_code == 401
    assert client.get("/api/scheduling/inbox").status_code == 401


def test_staff_door_says_503_while_the_account_service_is_not_ready(
    scheduling_http, monkeypatch
):
    """服务刚起的那几秒 `main.employee_accounts` 还是 None：503（稍后再试）不是 500。

    这是员工手机上第一条请求最可能撞上的那一支（`api/security.py:_staff_accounts`），
    所以它得真测 —— 不能只留在注释里。
    """
    import main

    client, _db, _accounts = scheduling_http
    monkeypatch.setattr(main, "employee_accounts", None)

    resp = client.get("/api/scheduling/me")
    assert resp.status_code == 503
    assert resp.json()["detail"] == "员工账号服务未就绪（服务正在启动）"
    # 店长那几条不受影响：它们不查员工账号。
    assert client.get("/api/scheduling/shifts").status_code == 200


def test_staff_month_returns_their_own_calendar(scheduling_http, monkeypatch):
    """票 06 验收 1/2/5：员工拿自己的 cookie 读整月，格子里是班别（休是空班名）。"""
    client, _db, accounts = scheduling_http
    employee_id = _employee_id(accounts)
    day_id = client.get("/api/scheduling/shifts").json()["shifts"][0]["id"]
    night_id = client.get("/api/scheduling/shifts").json()["shifts"][1]["id"]
    assert client.put(
        f"/api/scheduling/rules/{employee_id}",
        json={"cycle": [day_id, night_id, None]},
    ).status_code == 200
    _wire_staff_accounts(monkeypatch, accounts)
    _staff_cookie(client, accounts)

    resp = client.get("/api/scheduling/me/month", params={"month": "2026-09"})

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["employee"]["id"] == employee_id
    assert body["month"] == "2026-09"
    assert body["today"] == TODAY
    assert [item["day"] for item in body["days"]] == list(range(1, 31))
    assert body["lead"] == 1  # 2026-09-01 是周二，表头周一开头
    around_today = [item for item in body["days"] if item["day"] >= 24][:3]
    assert [(item["shift_name"], item["scheduled"]) for item in around_today] == [
        ("白班", True),
        ("夜班", True),
        (None, True),  # 休：行在、班次是空的
    ]
    assert [item["day"] for item in body["days"] if item["is_today"]] == [24]
    # 只读自己：这条门没有 employee_id 参数，换个人读也只能读到自己。
    other = _employee_id(accounts, phone="13800138001", name="李四")
    assert other != employee_id
    assert client.get("/api/scheduling/me/month").json()["employee"]["id"] == employee_id
    # 换成李四的 cookie：读到的就是他（没配规则 → 整月都还没排），张三那几行一个字不露。
    _staff_cookie(client, accounts, phone="13800138001")
    theirs = client.get("/api/scheduling/me/month", params={"month": "2026-09"}).json()
    assert theirs["employee"]["id"] == other
    assert {item["shift_name"] for item in theirs["days"] if item["scheduled"]} == set()


def test_half_rest_reaches_the_staff_pages_and_the_manager_views(scheduling_http, monkeypatch):
    """票 07 验收 2/3：半天休在员工端与店长那两版视图上都读得到，**只能读不能设**。

    写实现是排班域唯一的那扇写口（`SchedulingStore.set_half_rest`，ADR 0143）；鉴权与
    拒绝理由的 HTTP 用例在 `tests/test_attendance_api.py`。这里验排班这一侧的四个读口都把
    它带出来，且与「还没排 / 休 / 上班」分得开：

    * `/me`（员工「今天上什么班」）：`half_rest=True` 且**仍然** `scheduled=True`、有班次；
    * `/me/month`（员工整月）：那天的格子也带着它；
    * `/week`（店长周表）与 `/day`（月历点开那天）：只读地显示，人数口径不变。
    """
    client, db, accounts = scheduling_http
    employee_id = _employee_id(accounts)
    ids = _shift_ids(client)
    zone_id = _zone(db, "案板")
    assert (
        client.put(
            f"/api/scheduling/zone-defaults/{employee_id}",
            json={"shift_id": ids["白班"], "zone_id": zone_id},
        ).status_code
        == 200
    )
    # 「白班 / 休」两天一轮：9-24 上班、9-25 休、9-26 上班（那天标半天休）。
    assert (
        client.put(
            f"/api/scheduling/rules/{employee_id}", json={"cycle": [ids["白班"], None]}
        ).status_code
        == 200
    )
    _run(SchedulingStore(db).set_half_rest(employee_id, "2026-09-26", True))

    admin = _admin_cookie(client)
    _wire_staff_accounts(monkeypatch, accounts)
    _staff_cookie(client, accounts)
    me = client.get("/api/scheduling/me").json()
    rows = {item["business_date"]: item for item in me["days"]}
    assert (rows["2026-09-24"]["half_rest"], rows["2026-09-26"]["half_rest"]) == (False, True)
    assert (rows["2026-09-25"]["scheduled"], rows["2026-09-25"]["shift_id"]) == (True, None)
    # 半天休仍然是**上班**那一态：有班次、有区 —— 员工页才能说「上半天」而不是「休」。
    assert (rows["2026-09-26"]["scheduled"], rows["2026-09-26"]["shift_id"]) == (
        True,
        ids["白班"],
    )
    assert rows["2026-09-26"]["zone_name"] == "案板"

    month = client.get("/api/scheduling/me/month", params={"month": "2026-09"}).json()
    month_rows = {item["business_date"]: item for item in month["days"]}
    assert month_rows["2026-09-26"]["half_rest"] is True
    assert month_rows["2026-09-24"]["half_rest"] is False

    # 店长那两版：周表那格带着它；月历点开那天，这个人在**白班那一组**里带着它。
    _as_manager(client, admin)
    week = client.get("/api/scheduling/week", params={"start": "2026-09-21"}).json()
    assert week["employees"][0]["cells"]["2026-09-26"]["half_rest"] is True
    assert week["employees"][0]["cells"]["2026-09-24"]["half_rest"] is False
    day = client.get("/api/scheduling/day", params={"date": "2026-09-26"}).json()
    assert [
        (item["name"], item["half_rest"]) for item in day["groups"][0]["people"]
    ] == [(NAME, True)]
    # 人数口径没变：半天休的人照旧算进那天上班的人数（他确实上了半天）。
    assert day["total"] == 1
    calendar = client.get("/api/scheduling/calendar", params={"month": "2026-09"}).json()
    calendar_days = {item["business_date"]: item for item in calendar["days"]}
    assert (calendar_days["2026-09-26"]["half_rest"], calendar_days["2026-09-26"]["total"]) == (1, 1)
    assert calendar_days["2026-09-24"]["half_rest"] == 0


def test_staff_month_is_still_the_staff_door(scheduling_http, monkeypatch):
    """同一扇门：管理端会话打不开它，匿名也打不开（验收 4 的另一半）。"""
    client, _db, accounts = scheduling_http
    _employee_id(accounts)
    _wire_staff_accounts(monkeypatch, accounts)

    denied = client.get("/api/scheduling/me/month", params={"month": "2026-09"})
    assert denied.status_code == 401
    assert denied.json()["detail"] == "需要员工登录"

    _staff_cookie(client, accounts)
    assert client.get("/api/scheduling/me/month").status_code == 200
    client.cookies.clear()
    assert client.get("/api/scheduling/me/month").status_code == 401


def test_a_bad_month_is_a_400_not_a_500(scheduling_http, monkeypatch):
    """月份写错是输入错误：400 + 一句给员工看的话（不是 500，也不是空白月）。"""
    client, _db, accounts = scheduling_http
    _employee_id(accounts)
    _wire_staff_accounts(monkeypatch, accounts)
    _staff_cookie(client, accounts)

    resp = client.get("/api/scheduling/me/month", params={"month": "2026-9"})

    assert resp.status_code == 400
    assert resp.json()["detail"] == "月份格式应该是 YYYY-MM"


# ── 票 13：员工点开某一天看全店名单 ─────────────────────────────────────


def test_staff_day_lists_the_whole_store_to_a_staff_cookie(scheduling_http, monkeypatch):
    """验收 2/3：员工点开某天 —— 上班的是谁、在哪个区，以及谁休 / 谁请假。

    门仍然是员工那扇（`staff_actor`），路径上没有任何 `employee_id`：全店名单
    是贴在墙上那张排班表上的东西，不是「谁都能查谁」的口子。
    """
    client, db, accounts = scheduling_http
    mine = _employee_id(accounts)
    peer = _employee_id(accounts, phone="13800138001", name="李四")
    ids = _shift_ids(client)
    board = _zone(db, "案板")
    steamer = _zone(db, "蒸柜")
    assert client.put(
        f"/api/scheduling/zone-defaults/{mine}",
        json={"shift_id": ids["白班"], "zone_id": board},
    ).status_code == 200
    assert client.put(
        f"/api/scheduling/zone-defaults/{peer}",
        json={"shift_id": ids["夜班"], "zone_id": steamer},
    ).status_code == 200
    assert client.put(
        f"/api/scheduling/rules/{mine}", json={"cycle": [ids["白班"]]}
    ).status_code == 200
    assert client.put(
        f"/api/scheduling/rules/{peer}", json={"cycle": [ids["夜班"], None]}
    ).status_code == 200

    _wire_staff_accounts(monkeypatch, accounts)
    _staff_cookie(client, accounts)

    resp = client.get("/api/scheduling/me/day", params={"date": TODAY})

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["employee"] == {"id": mine, "name": NAME}
    assert body["business_date"] == TODAY
    assert body["total"] == 2
    assert [
        (group["shift_name"], [p["name"] for p in group["people"]])
        for group in body["groups"]
    ] == [("白班", [NAME]), ("夜班", ["李四"])]
    assert [p["zone"] for group in body["groups"] for p in group["people"]] == ["案板", "蒸柜"]
    # 店长那几个字段一个都不出去（逐键比对，不是「看着像没给」）。
    # 多两项是 2026-10-29 的申请规矩（22:00 之后次日提不了、2 天以上的假提前 7 天）：
    # 它们是「现在几点」这种状态，不是店长的管理字段 —— 逐键比对，别多出别的。
    assert set(body) == {
        "employee", "business_date", "today", "groups", "total", "off_count", "off_people",
        "next_day_locked", "leave_lead_days",
    }
    for group in body["groups"]:
        assert set(group) == {"shift_id", "shift_name", "count", "people"}
        for person in group["people"]:
            assert set(person) == {"id", "name", "zone"}
    # 第二天：李四休 —— 名字进休假名单，`leave` 假（排班给的休，不是批过的假）。
    tomorrow = client.get("/api/scheduling/me/day", params={"date": "2026-09-25"}).json()
    assert tomorrow["total"] == 1
    assert [(p["name"], p["leave"]) for p in tomorrow["off_people"]] == [("李四", False)]


def test_staff_month_carries_the_store_wide_headcount(scheduling_http, monkeypatch):
    """验收 1：月历每天多一个「全店几个人上班」，我的班别照旧只有我自己的。"""
    client, _db, accounts = scheduling_http
    mine = _employee_id(accounts)
    peer = _employee_id(accounts, phone="13800138001", name="李四")
    ids = _shift_ids(client)
    assert client.put(
        f"/api/scheduling/rules/{mine}", json={"cycle": [ids["白班"]]}
    ).status_code == 200
    assert client.put(
        f"/api/scheduling/rules/{peer}", json={"cycle": [ids["夜班"], None]}
    ).status_code == 200

    _wire_staff_accounts(monkeypatch, accounts)
    _staff_cookie(client, accounts)

    body = client.get("/api/scheduling/me/month", params={"month": "2026-09"}).json()
    cells = {day["business_date"]: day for day in body["days"]}

    assert cells[TODAY]["staff_count"] == 2
    # 9/25 李四休：人数 1（休不算上班），我的格子还是「白班」。
    assert (cells["2026-09-25"]["staff_count"], cells["2026-09-25"]["shift_name"]) == (1, "白班")
    # 别人的班次名不进我的月历（人数是人数、我的班是我的班）。
    assert {day["shift_name"] for day in body["days"] if day["scheduled"]} == {"白班"}


def test_staff_day_is_still_the_staff_door(scheduling_http, monkeypatch):
    """同一扇门：管理端会话打不开它，匿名也打不开；日期写错是 400 不是 500。"""
    client, _db, accounts = scheduling_http
    _employee_id(accounts)
    _wire_staff_accounts(monkeypatch, accounts)

    denied = client.get("/api/scheduling/me/day", params={"date": TODAY})
    assert denied.status_code == 401
    assert denied.json()["detail"] == "需要员工登录"

    _staff_cookie(client, accounts)
    assert client.get("/api/scheduling/me/day", params={"date": TODAY}).status_code == 200
    bad = client.get("/api/scheduling/me/day", params={"date": "2026-9-24"})
    assert bad.status_code == 400
    assert bad.json()["detail"] == "日期格式应该是 YYYY-MM-DD"
    client.cookies.clear()
    assert client.get("/api/scheduling/me/day", params={"date": TODAY}).status_code == 401


# ── 票 0：周起点统一到周一 ─────────────────────────────────────────────────


def test_both_month_calendars_start_on_monday(scheduling_http, monkeypatch):
    """验收 14：两版月历共用 `_month_frame` —— 同一个 `lead`，改一处两边都变。

    2026-09-01 是周二：表头周一开头时前面只空 1 格。只看店长那一版会漏掉「只改了一半」，
    所以两边都读。
    """
    client, _db, accounts = scheduling_http
    employee_id = _employee_id(accounts)
    day_id = client.get("/api/scheduling/shifts").json()["shifts"][0]["id"]
    assert client.put(
        f"/api/scheduling/rules/{employee_id}", json={"cycle": [day_id]}
    ).status_code == 200

    calendar = client.get("/api/scheduling/calendar", params={"month": "2026-09"}).json()
    assert (calendar["first_date"], calendar["lead"]) == ("2026-09-01", 1)

    _wire_staff_accounts(monkeypatch, accounts)
    _staff_cookie(client, accounts)
    mine = client.get("/api/scheduling/me/month", params={"month": "2026-09"}).json()
    assert (mine["employee"]["id"], mine["first_date"], mine["lead"]) == (
        employee_id,
        "2026-09-01",
        1,
    )


# ── 票 A：「员工 × 周」矩阵 ──────────────────────────────────────────────


def test_manager_reads_the_week_grid(scheduling_http):
    """验收 1/8：店长读一周 —— 归一到周一、恰好 7 天、契约字段一个不少。"""
    client, _db, accounts = scheduling_http
    employee_id = _employee_id(accounts)
    _run(accounts.set_job_title(employee_id, "炒锅"))
    ids = _shift_ids(client)
    assert client.put(
        f"/api/scheduling/rules/{employee_id}", json={"cycle": [ids["白班"]]}
    ).status_code == 200

    resp = client.get("/api/scheduling/week", params={"start": "2026-09-24"})  # 周四

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["start"], body["end"]) == ("2026-09-21", "2026-09-27")
    assert (body["today"], body["window_end"]) == (TODAY, "2026-12-22")
    assert body["spans_months"] is False
    assert [item["business_date"] for item in body["days"]] == [
        "2026-09-21",
        "2026-09-22",
        "2026-09-23",
        "2026-09-24",
        "2026-09-25",
        "2026-09-26",
        "2026-09-27",
    ]
    assert [item["weekday"] for item in body["days"]] == list(range(7))
    assert [item["is_today"] for item in body["days"]] == [False] * 3 + [True] + [False] * 3
    # 启用的班次一个不少：抽屉拿这份当班次选择列表。
    assert [shift["name"] for shift in body["shifts"]] == ["白班", "夜班"]
    assert body["excluded"] == {"resigned": 0, "pending": 0}
    # 票 01：周表自己的回应带区名单与每人每班次的固定区（这里都还没配 → 空）。
    assert body["zones"] == []
    assert len(body["employees"]) == 1
    row = body["employees"][0]
    assert row["zone_defaults"] == []
    assert (row["id"], row["name"], row["job_title"], row["has_rule"]) == (
        employee_id,
        NAME,
        "炒锅",
        True,
    )
    # 七个日期键都在，今天那格是白班、没有覆盖标记。
    assert set(row["cells"]) == {item["business_date"] for item in body["days"]}
    assert row["cells"][TODAY] == {
        "scheduled": True,
        "shift_id": ids["白班"],
        "shift_name": "白班",
        "zone_id": None,
        "zone_name": None,
        "overridden": False,
        # 票 07：那天不是「休半天」（这个字段只在考勤表页设得上）。
        "half_rest": False,
        "leave": False,
    }
    # 昨天那格还没有行（展开只往今天以后铺）：`scheduled=False` 但键在。
    assert row["cells"]["2026-09-21"]["scheduled"] is False
    assert [item["row_count"] for item in body["days"]] == [0, 0, 0, 1, 1, 1, 1]
    # `start` 缺省 = 今天所在那周（同一个周一）。
    assert client.get("/api/scheduling/week").json()["start"] == "2026-09-21"


def test_the_week_grid_spans_months_in_one_table(scheduling_http):
    """验收 2：跨月周照常 7 天 —— 9 月 3 天 + 10 月 4 天都在，`spans_months=True`。"""
    client, _db, accounts = scheduling_http
    employee_id = _employee_id(accounts)
    day_id = _shift_ids(client)["白班"]
    assert client.put(
        f"/api/scheduling/rules/{employee_id}", json={"cycle": [day_id]}
    ).status_code == 200

    body = client.get("/api/scheduling/week", params={"start": "2026-09-30"}).json()

    assert (body["start"], body["end"]) == ("2026-09-28", "2026-10-04")
    assert [item["month"] for item in body["days"]] == [9, 9, 9, 10, 10, 10, 10]
    assert [item["day"] for item in body["days"]] == [28, 29, 30, 1, 2, 3, 4]
    assert body["spans_months"] is True
    # 跨到 10 月的那几天照常有格子（不因为换了月份就少一天）。
    assert body["employees"][0]["cells"]["2026-10-04"]["shift_name"] == "白班"


def test_a_bad_week_start_is_a_400_not_a_500(scheduling_http):
    """日期写错是输入错误：400 + 月历那句现成的话，不是 500，也不是空白表。"""
    client, _db, accounts = scheduling_http
    _employee_id(accounts)

    for wrong in ("2026-9-24", "2026-13-01", "not-a-date"):
        resp = client.get("/api/scheduling/week", params={"start": wrong})
        assert resp.status_code == 400, (wrong, resp.text)
        assert resp.json()["detail"] == "日期格式应该是 YYYY-MM-DD"


# ── 单日覆盖（票 07）───────────────────────────────────────────────────────


def test_manager_changes_one_day_and_undoes_it(scheduling_http):
    """验收 1/4/5 的 HTTP 面：改一天 → 月历上有标记 → 撤掉回到规则。"""
    client, _db, accounts = scheduling_http
    employee_id = _employee_id(accounts)
    shifts = client.get("/api/scheduling/shifts").json()["shifts"]
    day_id, night_id = shifts[0]["id"], shifts[1]["id"]
    assert client.put(f"/api/scheduling/rules/{employee_id}", json={"cycle": [day_id]}).status_code == 200

    changed = client.put(
        f"/api/scheduling/overrides/{employee_id}/2026-09-25",
        json={"shift_id": night_id},
    )

    assert changed.status_code == 200, changed.text
    assert changed.json() == {
        "employee_id": employee_id,
        "business_date": "2026-09-25",
        "shift_id": night_id,
        "zone_id": None,
        "is_rest": False,
    }
    # 只动那一天：月历上 9/24 与 9/26 还是白班，9/25 是夜班 + 一个覆盖标记。
    calendar = client.get("/api/scheduling/calendar", params={"month": "2026-09"}).json()
    cells = {day["business_date"]: day for day in calendar["days"]}
    assert cells["2026-09-24"]["counts"] == {str(day_id): 1, str(night_id): 0}
    assert cells["2026-09-25"]["counts"] == {str(day_id): 0, str(night_id): 1}
    assert cells["2026-09-26"]["counts"] == {str(day_id): 1, str(night_id): 0}
    assert [cells[day]["overridden"] for day in ("2026-09-24", "2026-09-25", "2026-09-26")] == [
        0,
        1,
        0,
    ]
    detail = client.get("/api/scheduling/day", params={"date": "2026-09-25"}).json()
    # 那天两组都在（启用的班次各占一组，没人那组 count=0）：人从白班挪到了夜班。
    groups = {group["shift"]["name"]: group for group in detail["groups"]}
    assert (groups["白班"]["count"], groups["夜班"]["count"]) == (0, 1)
    assert groups["夜班"]["people"][0]["overridden"] is True

    undone = client.delete(f"/api/scheduling/overrides/{employee_id}/2026-09-25")

    assert undone.status_code == 200, undone.text
    assert undone.json() == {"employee_id": employee_id, "business_date": "2026-09-25"}
    back = client.get("/api/scheduling/day", params={"date": "2026-09-25"}).json()
    groups = {group["shift"]["name"]: group for group in back["groups"]}
    assert (groups["白班"]["count"], groups["夜班"]["count"]) == (1, 0)
    assert groups["白班"]["people"][0]["overridden"] is False
    calendar = client.get("/api/scheduling/calendar", params={"month": "2026-09"}).json()
    cells = {day["business_date"]: day for day in calendar["days"]}
    assert cells["2026-09-25"]["overridden"] == 0


def test_rest_override_leaves_the_headcount_and_keeps_its_mark(scheduling_http):
    """验收 2 + 4：改成休 —— 白班人数少一个，格子上仍留一个「这天被改过」。"""
    client, _db, accounts = scheduling_http
    employee_id = _employee_id(accounts)
    day_id = client.get("/api/scheduling/shifts").json()["shifts"][0]["id"]
    assert client.put(f"/api/scheduling/rules/{employee_id}", json={"cycle": [day_id]}).status_code == 200

    rest = client.put(
        f"/api/scheduling/overrides/{employee_id}/2026-09-25",
        json={"is_rest": True},
    )

    assert rest.status_code == 200, rest.text
    assert rest.json()["shift_id"] is None and rest.json()["is_rest"] is True
    calendar = client.get("/api/scheduling/calendar", params={"month": "2026-09"}).json()
    cells = {day["business_date"]: day for day in calendar["days"]}
    assert cells["2026-09-25"]["counts"][str(day_id)] == 0
    assert cells["2026-09-25"]["overridden"] == 1
    detail = client.get("/api/scheduling/day", params={"date": "2026-09-25"}).json()
    assert (detail["total"], detail["off_count"]) == (0, 1)


def test_override_errors_are_readable_400s(scheduling_http):
    """改不了的几种情形各说各的 —— 不是一个「参数不合法」打包（票 07 的验收 7）。"""
    client, _db, accounts = scheduling_http
    employee_id = _employee_id(accounts)
    shifts = client.get("/api/scheduling/shifts").json()["shifts"]
    day_id = shifts[0]["id"]
    base = f"/api/scheduling/overrides/{employee_id}"

    # 票 14 起过去 30 天内可以补记，所以这一条要挑**超出可补记窗口**的那一天。
    # 报的是真实的可补记窗口第一天（`{}` 由服务层填），不是把「30 天」写死在文案里。
    floor = (datetime.fromisoformat(TODAY) - timedelta(days=BACKFILL_DAYS)).date().isoformat()
    past = client.put(f"{base}/2026-08-01", json={"shift_id": day_id})
    assert past.status_code == 400
    assert past.json()["detail"] == f"超出可补记窗口：{floor} 之前的日子不再改写"

    beyond = client.put(f"{base}/2026-12-23", json={"shift_id": day_id})
    assert beyond.status_code == 400
    # 报的是**真实的窗口末日**（`{}` 由服务层填），不是把「90 天」写死在文案里。
    assert beyond.json()["detail"] == (
        "这天还没排到：排班只铺到 2026-12-22，等它进窗口再改"
    )

    both = client.put(f"{base}/2026-09-25", json={"is_rest": True, "shift_id": day_id})
    assert both.status_code == 400
    assert both.json()["detail"] == "「改成休」的那天不能再带班次或工作区：请把这两项留空"

    blank = client.put(f"{base}/2026-09-25", json={})
    assert blank.status_code == 400
    assert blank.json()["detail"] == "要改班次就得给一个班次；班次留空表示那天休，请用「改成休」"

    gone = client.put(f"{base}/2026-09-25", json={"shift_id": 987654, "zone_id": 987654})
    assert gone.status_code == 400
    assert gone.json()["detail"] == "班次不存在或已停用"

    missing_person = client.put("/api/scheduling/overrides/9999/2026-09-25", json={"shift_id": day_id})
    assert missing_person.status_code == 404
    assert missing_person.json()["detail"] == "员工不存在"

    bad_date = client.put(f"{base}/9-25", json={"shift_id": day_id})
    assert bad_date.status_code == 400
    assert bad_date.json()["detail"] == "日期格式应该是 YYYY-MM-DD"

    # 撤销也过同一道日期校验（这条原来被一句「现在不会抛」的 pragma 盖住了）。
    undo_bad_date = client.delete(f"{base}/9-25")
    assert undo_bad_date.status_code == 400
    assert undo_bad_date.json()["detail"] == "日期格式应该是 YYYY-MM-DD"


def test_single_day_override_refuses_an_approved_leave(scheduling_http):
    """那天有已批的假：PUT 单日覆盖 / DELETE 撤销都整笔 400（与批量端点的 `leave_approved` 同判据）。

    请假批下来就是那条覆盖记录；改班 / 改成休 / 把它删掉都会把那条假换掉，所以三种都拒 ——
    先销掉那天的假再改（见 `revoke_leave_day`，2026-11-29 起才有这个口子）。
    """
    client, db, accounts = scheduling_http
    employee_id = _employee_id(accounts)
    store = SchedulingStore(db)
    request = _run(store.submit_leave(employee_id, "2026-09-25"))
    _run(store.approve_request(request["id"]))
    base = f"/api/scheduling/overrides/{employee_id}/2026-09-25"
    day_id = client.get("/api/scheduling/shifts").json()["shifts"][0]["id"]

    for payload in ({"shift_id": day_id}, {"is_rest": True}):
        response = client.put(base, json=payload)
        assert response.status_code == 400, (payload, response.text)
        assert response.json()["detail"] == "这天有已批准的假：先销掉这天的假再改班"

    # 撤销也过同一道闸：删覆盖记录同样等于把那条假抹掉（单格清除以前漏了这条判据）。
    undo = client.delete(base)
    assert undo.status_code == 400, undo.text
    assert undo.json()["detail"] == "这天有已批准的假：先销掉这天的假再改班"

    # 那天仍是批过的假：整笔请求什么都没写。
    day = client.get("/api/scheduling/day", params={"date": "2026-09-25"}).json()
    leavers = [person for person in day["off_people"] if person["id"] == employee_id]
    assert [person["leave"] for person in leavers] == [True]


def _person_on(client, day, employee_id):
    """当天详情里这个人（班次组或「休」组）—— 销假之后那天可能两边都不在。"""
    body = client.get("/api/scheduling/day", params={"date": day}).json()
    people = [person for group in body.get("groups", []) for person in group.get("people", [])]
    people += body.get("off_people", [])
    return next((person for person in people if person["id"] == employee_id), None)


def test_revoke_a_day_from_an_approved_leave(scheduling_http):
    """销掉已批请假里的某一天：只动那天，其余几天照旧请假；那天从此可以排班。

    这是「批了假，后来又跟人说好那天来上班」唯一的正路 —— 排班写口在 paint_gate 里
    一律被 leave_approved 拦下，只能从审批这一侧先销掉那天的假（2026-11-29）。
    """
    client, db, accounts = scheduling_http
    employee_id = _employee_id(accounts)
    store = SchedulingStore(db)
    request = _run(store.submit_leave(employee_id, "2026-10-05", "2026-10-07"))
    _run(store.approve_request(request["id"]))

    response = client.post(
        f"/api/scheduling/requests/{request['id']}/revoke",
        json={"business_date": "2026-10-06"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    # 只销一天 → 申请仍是 approved（另外两天还在请），不是整条撤回。
    assert body["status"] == "approved"
    assert body["remaining_days"] == ["2026-10-05", "2026-10-07"]
    assert body["revoked_days"] == ["2026-10-06"]
    # 相邻两天仍带着申请 id：月历点开卡片据此显示「销假」入口。
    for day in ("2026-10-05", "2026-10-07"):
        person = _person_on(client, day, employee_id)
        assert person is not None, day
        assert person["leave"] is True, day
        assert person["leave_request"]["id"] == request["id"], day
    # 销掉的那天不再是假，而且**写口通了** —— 整个动作要的正是这一条。
    gone = _person_on(client, "2026-10-06", employee_id)
    assert gone is None or gone["leave"] is False
    painted = client.put(
        f"/api/scheduling/overrides/{employee_id}/2026-10-06",
        json={"shift_id": _shift_ids(client)["白班"]},
    )
    assert painted.status_code == 200, painted.text


def test_revoke_with_a_shift_and_the_employee_can_reapply(scheduling_http, monkeypatch):
    """销假时顺手排一个班；销过的那天也不再挡着员工重新提假（2026-11-29）。"""
    client, db, accounts = scheduling_http
    admin = _admin_cookie(client)
    employee_id = _employee_id(accounts)
    store = SchedulingStore(db)
    ids = _shift_ids(client)
    assert client.put(
        f"/api/scheduling/rules/{employee_id}", json={"cycle": [ids["白班"]]}
    ).status_code == 200
    request = _run(store.submit_leave(employee_id, "2026-10-05", "2026-10-07"))
    _run(store.approve_request(request["id"]))

    revoked = client.post(
        f"/api/scheduling/requests/{request['id']}/revoke",
        json={"business_date": "2026-10-06", "shift_id": ids["夜班"]},
    )
    assert revoked.status_code == 200, revoked.text
    # 销假顺手选的班次落成那天的手改覆盖（不是规则回填出来的那个）。
    day = client.get("/api/scheduling/day", params={"date": "2026-10-06"}).json()
    night = next(group for group in day["groups"] if group["shift"]["name"] == "夜班")
    assert employee_id in [person["id"] for person in night["people"]]

    # 同一天再销一次：唯一键拦在写之前，不会把第二天的假也顺手销掉。
    again = client.post(
        f"/api/scheduling/requests/{request['id']}/revoke",
        json={"business_date": "2026-10-06"},
    )
    assert again.status_code == 400, again.text
    assert again.json()["detail"] == "这一天已经销过假了：刷新看看现在的排班"

    # 员工那边：那条申请带着 revoked_days（他看得出哪天被销了）。
    _wire_staff_accounts(monkeypatch, accounts)
    _staff_cookie(client, accounts)
    mine = client.get("/api/scheduling/me/requests").json()["requests"]
    row = next(item for item in mine if item["id"] == request["id"])
    assert row["revoked_days"] == ["2026-10-06"]
    # 销过的那天可以重新提假：自己那条已批的假不再挡着（_claimed_leave_days 扣掉了它）。
    reapplied = client.post(
        "/api/scheduling/me/requests", json={"start_date": "2026-10-06"}
    )
    assert reapplied.status_code == 200, reapplied.text
    _as_manager(client, admin)


def test_revoke_leave_refuses_bad_days_and_pending_requests(scheduling_http):
    """销假的门槛：没批的不销、区间外的不销、理由太长不悄悄截断、过去的日子不改写。"""
    client, db, accounts = scheduling_http
    employee_id = _employee_id(accounts)
    store = SchedulingStore(db)
    request = _run(store.submit_leave(employee_id, "2026-10-05", "2026-10-07"))
    base = f"/api/scheduling/requests/{request['id']}/revoke"

    pending = client.post(base, json={"business_date": "2026-10-06"})
    assert pending.status_code == 400
    assert pending.json()["detail"] == "这条申请还没批下来（或已经撤过）：只有已批准的假才需要销假"

    _run(store.approve_request(request["id"]))
    outside = client.post(base, json={"business_date": "2026-10-08"})
    assert outside.status_code == 400
    assert outside.json()["detail"] == "这一天不在这条请假里：请挑请假区间内的一天"

    too_long = client.post(
        base,
        json={"business_date": "2026-10-06", "reason": "很" * (MAX_REQUEST_NOTE + 1)},
    )
    assert too_long.status_code == 400
    assert too_long.json()["detail"] == f"销假原因最多 {MAX_REQUEST_NOTE} 个字：请缩短一点"

    # 过去的日子：把钟拨到请假结束之后（现实里「批完过些天再想销」就是这条）。
    later = SchedulingStore(db, now=lambda: FIXED_NOW + timedelta(days=14))
    with pytest.raises(SchedulingError) as excinfo:
        _run(later.revoke_leave_day(request["id"], "2026-10-05"))
    assert excinfo.value.code == "past_leave_day"


# ── 票 14：选区批量落笔（批量端点 + 行序 + 近 30 天可补记）──────────────────


def _batch(client, action, items, shift_id=None, zone_id=None, half_rest=None):
    """打一次批量端点。`shift_id` / `zone_id` / `half_rest` 不给就是不放进请求体。"""
    payload = {"action": action, "items": items}
    if shift_id is not None:
        payload["shift_id"] = shift_id
    if zone_id is not None:
        payload["zone_id"] = zone_id
    if half_rest is not None:
        payload["half_rest"] = half_rest
    return client.post("/api/scheduling/overrides/batch", json=payload)


def _backfill_floor():
    """可补记窗口的第一天（第 30 天，含）—— 夹具的钟钉在 `TODAY` 上。"""
    return (datetime.fromisoformat(TODAY) - timedelta(days=BACKFILL_DAYS)).date().isoformat()


def _week_cells(client, start="2026-09-21"):
    body = client.get("/api/scheduling/week", params={"start": start}).json()
    return {row["name"]: row["cells"] for row in body["employees"]}


def test_batch_paints_a_region_with_each_action(scheduling_http):
    """验收 1：`shift` / `rest` / `clear` 三种动作各自写对 —— 一次请求写一片。"""
    client, _db, accounts = scheduling_http
    first = _employee_id(accounts, "13800138001", "李四")
    second = _employee_id(accounts, "13800138002", "王五")
    ids = _shift_ids(client)
    zone = _zone(_db, "案板")
    # 第一个人的夜班有固定区：批量刷夜班时他应该跟过去，第二个人没配 → 没有区。
    assert client.put(
        f"/api/scheduling/zone-defaults/{first}",
        json={"shift_id": ids["夜班"], "zone_id": zone},
    ).status_code == 200
    for employee_id in (first, second):
        assert client.put(
            f"/api/scheduling/rules/{employee_id}", json={"cycle": [ids["白班"]]}
        ).status_code == 200

    painted = _batch(
        client,
        "shift",
        [
            {"employee_id": first, "business_date": "2026-09-25"},
            {"employee_id": first, "business_date": "2026-09-26"},
            {"employee_id": second, "business_date": "2026-09-25"},
            {"employee_id": second, "business_date": "2026-09-26"},
        ],
        shift_id=ids["夜班"],
    )

    assert painted.status_code == 200, painted.text
    # 契约就是这三个键（`employee_ids` 是给广播用的，不出响应）。
    assert painted.json() == {"applied": 4, "skipped": [], "reminders": []}
    cells = _week_cells(client)
    for name in ("李四", "王五"):
        assert (
            cells[name]["2026-09-25"]["shift_id"],
            cells[name]["2026-09-25"]["overridden"],
        ) == (ids["夜班"], True)
        assert cells[name]["2026-09-26"]["shift_id"] == ids["夜班"]
    # 没点名要哪个区 → 各自跟自己在**这个班次**上的固定区（跟单格 PUT 同一条口径）。
    assert (cells["李四"]["2026-09-25"]["zone_id"], cells["李四"]["2026-09-25"]["zone_name"]) == (
        zone,
        "案板",
    )
    assert cells["王五"]["2026-09-25"]["zone_id"] is None
    # 没选中的那天没被碰：规则铺的白班、没有覆盖标记。
    assert (
        cells["李四"]["2026-09-24"]["shift_id"],
        cells["李四"]["2026-09-24"]["overridden"],
    ) == (ids["白班"], False)

    rested = _batch(
        client,
        "rest",
        [
            {"employee_id": first, "business_date": "2026-09-25"},
            {"employee_id": second, "business_date": "2026-09-25"},
        ],
    )

    assert rested.status_code == 200, rested.text
    assert rested.json()["applied"] == 2
    cells = _week_cells(client)
    assert cells["李四"]["2026-09-25"] == {
        "scheduled": True,
        "shift_id": None,
        "shift_name": None,
        "zone_id": None,
        "zone_name": None,
        "overridden": True,
        # 票 07：刷成「休」的那天不会留着「休半天」（排班这条写路径会把它清掉）。
        "half_rest": False,
        "leave": False,
    }

    cleared = _batch(
        client,
        "clear",
        [
            {"employee_id": first, "business_date": "2026-09-25"},
            {"employee_id": second, "business_date": "2026-09-25"},
        ],
    )

    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["applied"] == 2
    cells = _week_cells(client)
    for name in ("李四", "王五"):
        # 清除 = 退回轮转规则（不是「那天休」）：班次回到白班、覆盖标记消失。
        assert (
            cells[name]["2026-09-25"]["shift_id"],
            cells[name]["2026-09-25"]["overridden"],
        ) == (ids["白班"], False)
    # 只动选中的那格：前一天刷的夜班还在。
    assert cells["李四"]["2026-09-26"]["shift_id"] == ids["夜班"]


def test_batch_can_void_a_day_and_mark_half_rest(scheduling_http):
    """2026-10-29 契约：`void` 清空一天、`half_rest` 标 / 取消半天休、`restore` 退回规则。

    读取端一个字没改：清空后的那天就是「没有结果行」—— 周表读到空白、月历不算人数。
    API 这层只确认词表接住了、请求体字段透传到了、回执是那三个键。
    """
    client, _db, accounts = scheduling_http
    employee_id = _employee_id(accounts)
    ids = _shift_ids(client)
    assert client.put(
        f"/api/scheduling/rules/{employee_id}", json={"cycle": [ids["白班"]]}
    ).status_code == 200
    cell = {"employee_id": employee_id, "business_date": "2026-09-26"}

    # 有班次的天：标上 / 取消「休半天」——班次与「跟规则一样」都不变。
    marked = _batch(client, "half_rest", [cell], half_rest=True)
    assert marked.status_code == 200, marked.text
    assert marked.json() == {"applied": 1, "skipped": [], "reminders": []}
    assert (
        _week_cells(client)[NAME]["2026-09-26"]["shift_id"],
        _week_cells(client)[NAME]["2026-09-26"]["half_rest"],
        _week_cells(client)[NAME]["2026-09-26"]["overridden"],
    ) == (ids["白班"], True, False)
    assert _batch(client, "half_rest", [cell], half_rest=False).json()["applied"] == 1
    assert _week_cells(client)[NAME]["2026-09-26"]["half_rest"] is False

    # 清空这一天：周表空白（不是休）、月历那天 0 人 0 个覆盖点。
    voided = _batch(client, "void", [cell])
    assert voided.status_code == 200, voided.text
    assert voided.json() == {"applied": 1, "skipped": [], "reminders": []}
    assert _week_cells(client)[NAME]["2026-09-26"] == {
        "scheduled": False,
        "shift_id": None,
        "shift_name": None,
        "zone_id": None,
        "zone_name": None,
        "overridden": False,
        "half_rest": False,
        "leave": False,
    }
    assert client.get("/api/scheduling/day", params={"date": "2026-09-26"}).json()["total"] == 0
    month = client.get("/api/scheduling/calendar", params={"month": "2026-09"}).json()
    target = next(day for day in month["days"] if day["business_date"] == "2026-09-26")
    assert (target["total"], target["overridden"]) == (0, 0)

    # 清空的天没有班次：标不上半天休，逐格点名（部分成功语义：200，不是整批 400）。
    denied = _batch(client, "half_rest", [cell], half_rest=True)
    assert denied.status_code == 200, denied.text
    assert denied.json() == {
        "applied": 0,
        "skipped": [
            {
                "employee_id": employee_id,
                "business_date": "2026-09-26",
                "reason": "half_rest_needs_shift",
            }
        ],
        "reminders": [],
    }

    # 退回规则：白班回来了（不是留在空白里）。
    restored = _batch(client, "restore", [cell])
    assert restored.status_code == 200, restored.text
    assert restored.json() == {"applied": 1, "skipped": [], "reminders": []}
    assert (
        _week_cells(client)[NAME]["2026-09-26"]["shift_id"],
        _week_cells(client)[NAME]["2026-09-26"]["overridden"],
    ) == (ids["白班"], False)

    # `action=half_rest` 没说标上还是取消：整批 400（服务端不猜）。
    missing = _batch(client, "half_rest", [cell])
    assert missing.status_code == 400
    assert missing.json()["detail"] == "「休半天」得说清是标上还是取消：请刷新页面重新点一次"


def test_batch_skips_what_it_cannot_paint_and_names_every_reason(scheduling_http):
    """验收 2/7：不能刷的一格一格跳过并点名（词表定死），其余照写 —— **部分成功**。"""
    client, db, accounts = scheduling_http
    employee_id = _employee_id(accounts)
    leaver = _employee_id(accounts, "13800138002", "王五")
    stopped = _employee_id(accounts, "13800138003", "赵六")
    ids = _shift_ids(client)
    store = SchedulingStore(db)
    # 王五 9/25 那天有**已批的假**（覆盖记录就是那条假，谁都不许动它）。
    request = _run(store.submit_leave(leaver, "2026-09-25"))
    _run(store.approve_request(request["id"]))
    _run(accounts.resign(stopped, "2026-09-10"))

    resp = _batch(
        client,
        "shift",
        [
            {"employee_id": employee_id, "business_date": "2026-09-25"},
            {"employee_id": employee_id, "business_date": "2026-08-01"},  # 第 31 天之外
            {"employee_id": employee_id, "business_date": "2026-12-23"},  # 未来窗口之外
            {"employee_id": leaver, "business_date": "2026-09-25"},
            {"employee_id": stopped, "business_date": "2026-09-25"},
            {"employee_id": 987654, "business_date": "2026-09-25"},  # 查无此人
        ],
        shift_id=ids["夜班"],
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["applied"] == 1  # 一格刷不了不拖累别人
    assert [
        (item["employee_id"], item["business_date"], item["reason"])
        for item in body["skipped"]
    ] == [
        (employee_id, "2026-08-01", "past_day"),
        (employee_id, "2026-12-23", "beyond_window"),
        (leaver, "2026-09-25", "leave_approved"),
        # 离职与「查无此人」现在说得清了：批量口也按「离职日及以前可补记」判
        # （paint_gate），离职日之后的那天给 resigned_employee，不再混在 out_of_roster 里。
        (stopped, "2026-09-25", "resigned_employee"),
        (987654, "2026-09-25", "out_of_roster"),
    ]
    # 能写的那一格真写下去了。
    row = [
        item
        for item in client.get(
            "/api/scheduling/week", params={"start": "2026-09-21"}
        ).json()["employees"]
        if item["id"] == employee_id
    ][0]
    assert (
        row["cells"]["2026-09-25"]["shift_id"],
        row["cells"]["2026-09-25"]["overridden"],
    ) == (ids["夜班"], True)

    # 同一片换成 clear：2026-10-18 起过去的日子也能清（放开 ADR 0108 决策 6），
    # 只剩可补记窗口这一条下界。两格都在窗口内，但**只有 9/25 那格真被处理了** ——
    # 它上面才刚写了夜班覆盖。9/10 那格既没有覆盖、也从没铺过（展开只往今天以后补，
    # 过去的日子不回头），「清除」对它是 no-op：不计 applied，也不进 skipped（它不是
    # 「刷不了」，是没有东西可清，更不该顺手补一行上班）。
    cleared = _batch(
        client,
        "clear",
        [
            {"employee_id": employee_id, "business_date": "2026-09-10"},  # 14 天前，从没铺过
            {"employee_id": employee_id, "business_date": "2026-09-25"},
        ],
    )

    assert cleared.status_code == 200, cleared.text
    assert (cleared.json()["applied"], cleared.json()["skipped"]) == (1, [])
    after = [
        item
        for item in client.get(
            "/api/scheduling/week", params={"start": "2026-09-21"}
        ).json()["employees"]
        if item["id"] == employee_id
    ][0]
    # 9/25 的夜班覆盖被摘掉、按规则重算（这条规则是白班），青点也没了。
    assert after["cells"]["2026-09-25"]["overridden"] is False
    # 9/10 没有被这次「清除」补写出一行上班（清除不是补记；补记走 set_override）。
    assert client.get("/api/scheduling/day", params={"date": "2026-09-10"}).json()["total"] == 0


def test_batch_can_backfill_a_resigned_employee_up_to_the_last_day(scheduling_http):
    """离职口径只有一条：**离职日及以前可补记，之后不再排班**（落笔闸统一后的行为）。

    统一之前批量口用「在册」整块拒，于是离职的人连最后一天都补不了；单格口早就允许。
    现在两口同一道门：9/10 是他最后一天 → 能写；9/11 起 → `resigned_employee`。
    """
    client, db, accounts = scheduling_http
    employee_id = _employee_id(accounts)
    leaver = _employee_id(accounts, "13800138002", "王五")
    ids = _shift_ids(client)
    _run(accounts.resign(leaver, "2026-09-10"))

    resp = _batch(
        client,
        "shift",
        [
            {"employee_id": leaver, "business_date": "2026-09-10"},  # 最后一天：可补记
            {"employee_id": leaver, "business_date": "2026-09-11"},  # 之后：不再排
        ],
        shift_id=ids["夜班"],
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["applied"] == 1
    assert body["skipped"] == [
        {"employee_id": leaver, "business_date": "2026-09-11", "reason": "resigned_employee"}
    ]
    # 「最后一天」真写下去了；9/11 那格没被顺手写上。周表只出在册的人（离职的人整块
    # 不进 employees），所以这里直接看结果行。
    cur = _run(
        db._conn.execute(
            "SELECT business_date, shift_id FROM staff_assignments"
            " WHERE employee_id = ? AND business_date >= ? AND business_date <= ?",
            (leaver, "2026-09-10", "2026-09-11"),
        )
    )
    rows = {dict(row)["business_date"]: dict(row)["shift_id"] for row in _run(cur.fetchall())}
    assert rows == {"2026-09-10": ids["夜班"]}


def test_batch_reminds_about_pending_requests_but_still_paints(scheduling_http):
    """验收 3：那天有等着批的申请人被点名提醒，但**照刷**（提醒不阻断写入）。"""
    client, db, accounts = scheduling_http
    employee_id = _employee_id(accounts)
    ids = _shift_ids(client)
    # 2 天以上的假要提前 7 天（2026-10-29 用户裁定）：从 10/1 起请，离 9/24 正好 7 天。
    _run(SchedulingStore(db).submit_leave(employee_id, "2026-10-01", "2026-10-02"))

    resp = _batch(
        client,
        "shift",
        [
            {"employee_id": employee_id, "business_date": "2026-10-01"},
            {"employee_id": employee_id, "business_date": "2026-10-02"},
            {"employee_id": employee_id, "business_date": "2026-10-03"},  # 没申请：不提醒
        ],
        shift_id=ids["夜班"],
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["applied"] == 3  # 有待批的申请照样刷下去
    assert body["skipped"] == []
    assert body["reminders"] == [
        {"employee_id": employee_id, "business_date": "2026-10-01", "kind": "pending_request"},
        {"employee_id": employee_id, "business_date": "2026-10-02", "kind": "pending_request"},
    ]
    # 刷下去是真的：那两天现在是夜班（覆盖记录 kind=manual）。
    cells = _week_cells(client, "2026-09-28")
    assert cells[NAME]["2026-10-01"]["shift_id"] == ids["夜班"]


def test_batch_refuses_more_than_two_hundred_cells(scheduling_http):
    """验收 4：一次最多 200 格 —— 超限**整批拒绝**（400 + 一句中文），不是跳过。"""
    client, _db, accounts = scheduling_http
    employee_id = _employee_id(accounts)
    ids = _shift_ids(client)
    cell = {"employee_id": employee_id, "business_date": "2026-09-25"}

    too_many = _batch(
        client, "shift", [cell] * (MAX_BATCH_CELLS + 1), shift_id=ids["白班"]
    )

    assert too_many.status_code == 400
    assert too_many.json()["detail"] == f"一次最多刷 {MAX_BATCH_CELLS} 格：请缩小选区再试"
    # 刚好 200 格照收（上限是含的）。
    full = _batch(client, "shift", [cell] * MAX_BATCH_CELLS, shift_id=ids["白班"])
    assert full.status_code == 200, full.text
    assert full.json() == {"applied": MAX_BATCH_CELLS, "skipped": [], "reminders": []}


def test_batch_rejects_bad_requests_and_needs_a_manager_session(scheduling_http):
    """验收 4/7：请求本身不成立的那几种都有一句中文 400；没会话 401。"""
    client, _db, accounts = scheduling_http
    employee_id = _employee_id(accounts)
    ids = _shift_ids(client)
    cell = {"employee_id": employee_id, "business_date": "2026-09-25"}

    bad_action = _batch(client, "paint", [cell])
    assert bad_action.status_code == 400
    assert bad_action.json()["detail"] == (
        "这条批量动作不认识：只能是选一个班次、改成休、清空这一天、退回规则，或标休半天"
    )

    no_shift = _batch(client, "shift", [cell])
    assert no_shift.status_code == 400
    assert no_shift.json()["detail"] == (
        "要改班次就得给一个班次；班次留空表示那天休，请用「改成休」"
    )

    unknown_shift = _batch(client, "shift", [cell], shift_id=987654)
    assert unknown_shift.status_code == 400
    assert unknown_shift.json()["detail"] == "班次不存在或已停用"

    unknown_zone = _batch(client, "shift", [cell], shift_id=ids["白班"], zone_id=987654)
    assert unknown_zone.status_code == 400
    assert unknown_zone.json()["detail"] == (
        "工作区不存在：请先在卫生的工作区页面新建，或刷新本页"
    )

    no_person = _batch(client, "rest", [{"business_date": "2026-09-25"}])
    assert no_person.status_code == 400
    assert no_person.json()["detail"] == "格子里的员工编号不合法：请刷新页面重新选一次"

    bad_date = _batch(client, "rest", [{"employee_id": employee_id, "business_date": "9/25"}])
    assert bad_date.status_code == 400
    assert bad_date.json()["detail"] == "日期格式应该是 YYYY-MM-DD"

    client.cookies.clear()
    anonymous = client.post(
        "/api/scheduling/overrides/batch", json={"action": "rest", "items": [cell]}
    )
    assert anonymous.status_code == 401


def test_a_batch_broadcasts_one_nudge_per_painted_person(scheduling_http, monkeypatch):
    """验收 9：写完只播一次，**一人一条**（同一个人两格还是一条），跳过的那些人一条都不播。"""
    client, _db, accounts = scheduling_http
    first = _employee_id(accounts, "13800138001", "李四")
    second = _employee_id(accounts, "13800138002", "王五")
    ids = _shift_ids(client)

    seen = []

    async def _record(topic, scope=None):
        seen.append((topic, scope))

    monkeypatch.setattr(workbench_module.realtime_hub, "broadcast_nudge", _record)

    resp = _batch(
        client,
        "shift",
        [
            {"employee_id": first, "business_date": "2026-09-25"},
            {"employee_id": first, "business_date": "2026-09-26"},
            {"employee_id": second, "business_date": "2026-09-25"},
            {"employee_id": 987654, "business_date": "2026-09-25"},  # 跳过的：不播
        ],
        shift_id=ids["白班"],
    )

    assert resp.status_code == 200, resp.text
    assert sorted(seen, key=lambda item: item[1]["employee_id"]) == [
        ("scheduling", {"reason": "overrides_batched", "employee_id": first}),
        ("scheduling", {"reason": "overrides_batched", "employee_id": second}),
    ]


def test_single_day_editor_can_backfill_within_thirty_days(scheduling_http):
    """验收 5/6：月历那页的单格编辑器（同一条 PUT）也放开过去 —— 第 30 天可改、第 31 天拒。"""
    client, _db, accounts = scheduling_http
    employee_id = _employee_id(accounts)
    ids = _shift_ids(client)
    floor = _backfill_floor()
    older = (datetime.fromisoformat(floor) - timedelta(days=1)).date().isoformat()
    base = f"/api/scheduling/overrides/{employee_id}"

    saved = client.put(f"{base}/{floor}", json={"shift_id": ids["夜班"]})

    assert saved.status_code == 200, saved.text
    assert client.put(f"{base}/{older}", json={"shift_id": ids["夜班"]}).status_code == 400
    refused = client.put(f"{base}/{older}", json={"shift_id": ids["夜班"]})
    assert refused.json()["detail"] == f"超出可补记窗口：{floor} 之前的日子不再改写"
    # 补记那天真的能读出来（月历点开那天看到的名单）。
    detail = client.get("/api/scheduling/day", params={"date": floor}).json()
    groups = {group["shift"]["name"]: group for group in detail["groups"]}
    assert (groups["白班"]["count"], groups["夜班"]["count"]) == (0, 1)
    assert groups["夜班"]["people"][0]["overridden"] is True


def test_undoing_a_past_override_is_allowed(scheduling_http):
    """2026-10-18 用户裁定：过去的日子也能撤（放开 ADR 0108 决策 6）。

    窗口内的日子清掉覆盖、按规则重算；超出可补记窗口仍是 `past_day`。
    """
    client, _db, accounts = scheduling_http
    employee_id = _employee_id(accounts)
    ids = _shift_ids(client)
    floor = _backfill_floor()
    base = f"/api/scheduling/overrides/{employee_id}"
    assert client.put(
        f"/api/scheduling/rules/{employee_id}", json={"cycle": [ids["白班"]]}
    ).status_code == 200
    assert client.put(f"{base}/{floor}", json={"shift_id": ids["夜班"]}).status_code == 200

    ok = client.delete(f"{base}/{floor}")

    assert ok.status_code == 200, ok.text
    # 覆盖摘掉了，那天按规则重算回白班；青点消失、撤销按钮还在（窗口内）。
    detail = client.get("/api/scheduling/day", params={"date": floor}).json()
    groups = {group["shift"]["name"]: group for group in detail["groups"]}
    assert (groups["白班"]["count"], groups["夜班"]["count"]) == (1, 0)
    assert groups["白班"]["people"][0]["overridden"] is False
    assert detail["undoable"] is True

    # 超出可补记窗口的日子还是撤不了（窗口是数据保留口径）。
    older = (datetime.fromisoformat(floor) - timedelta(days=1)).date().isoformat()
    refused = client.delete(f"{base}/{older}")
    assert refused.status_code == 400
    assert "超出可补记窗口" in refused.json()["detail"]

    # 今天以后照旧撤得掉（这条口径没被一起改坏）。
    assert client.put(f"{base}/2026-09-25", json={"is_rest": True}).status_code == 200
    assert client.delete(f"{base}/2026-09-25").status_code == 200


def test_the_week_grid_orders_rows_by_lead_shift_then_management(scheduling_http):
    """验收 5：行序 —— 有规则的人按**规则起点班次**分片（片序用班次表的排序字段）、
    片内管理层置顶、没规则（含整轮全休、规则读不出来）整块沉底。

    注册先后故意与目标顺序处处相反：管理层最后注册、整轮全休那位最先注册。
    """
    client, _db, accounts = scheduling_http
    rest_only = _employee_id(accounts, "13800138001", "李四")   # id 2，整轮全休
    day_person = _employee_id(accounts, "13800138002", "王五")  # id 3，白班片
    manager = _employee_id(accounts, "13800138003", "赵六")     # id 4，白班片 + 管理层
    night_person = _employee_id(accounts, "13800138004", "钱七")  # id 5，夜班片（起点是休）
    ruleless = _employee_id(accounts, "13800138005", "孙八")    # id 6，没配规则
    ids = _shift_ids(client)
    for employee_id, cycle in (
        (rest_only, [None, None]),
        (day_person, [ids["白班"]]),
        (manager, [ids["白班"], ids["夜班"]]),
        (night_person, [None, ids["夜班"]]),  # 起点是「休」→ 往后找第一个非休
    ):
        assert client.put(
            f"/api/scheduling/rules/{employee_id}", json={"cycle": cycle}
        ).status_code == 200
    _run(accounts.set_admin_caps(manager, ["roster"]))

    body = client.get("/api/scheduling/week", params={"start": "2026-09-21"}).json()

    assert [(row["name"], row["has_rule"]) for row in body["employees"]] == [
        ("赵六", True),   # 白班片：管理层置顶
        ("王五", True),   # 白班片：注册在先的员工
        ("钱七", True),   # 夜班片：起点是休，往后找到夜班
        ("李四", True),   # 整轮全休 = 当没规则 → 沉底
        ("孙八", False),  # 没配规则 → 沉底
    ]
    # 片的先后就是班次表的显示顺序（票 11 的「上移 / 下移」）：把夜班调到前面，
    # 两个片整块换位（不是按班次 id、也不是按注册先后）。
    all_ids = [
        shift["id"]
        for shift in client.get("/api/scheduling/shifts/manage").json()["shifts"]
    ]
    assert client.put(
        "/api/scheduling/shifts/order", json={"ids": list(reversed(all_ids))}
    ).status_code == 200
    body = client.get("/api/scheduling/week", params={"start": "2026-09-21"}).json()
    assert [row["name"] for row in body["employees"]] == [
        "钱七",
        "赵六",
        "王五",
        "李四",
        "孙八",
    ]


def test_a_broken_rule_sinks_to_the_bottom_without_breaking_the_week(scheduling_http):
    """坏数据降级：`cycle` 读不出来的人当「没规则」沉底，周表照常 200。

    `scheduling_rules` 是人工 SQL 也会碰的表（`expand()` 对坏规则是跳过这个人、
    名单面板是标成 `invalid`）—— 一条脏规则不该把整张周表变成 400。
    """
    client, db, accounts = scheduling_http
    broken = _employee_id(accounts, "13800138001", "李四")
    configured = _employee_id(accounts, "13800138002", "王五")
    ids = _shift_ids(client)
    assert client.put(
        f"/api/scheduling/rules/{configured}", json={"cycle": [ids["白班"]]}
    ).status_code == 200

    async def _write_broken():
        now = FIXED_NOW.isoformat()
        await db._conn.execute(
            """INSERT INTO scheduling_rules (employee_id, cycle, anchor_date, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?)""",
            (broken, "{不是 JSON", TODAY, now, now),
        )
        await db._conn.commit()

    _run(_write_broken())

    resp = client.get("/api/scheduling/week", params={"start": "2026-09-21"})

    assert resp.status_code == 200, resp.text
    assert [row["name"] for row in resp.json()["employees"]] == ["王五", "李四"]


# ── 请假申请（票 08）───────────────────────────────────────────────────────


def _leave_scene(client, accounts, monkeypatch, people=((PHONE, NAME),)):
    """建人 + 配「每天都白班」，然后切到第一个人的员工 cookie。

    返回 `(管理端会话, [员工 id...], 白班 id)`。店长与员工是两扇门，来回走要换 cookie
    （`_as_manager` 换回去），所以管理端会话先在切换之前存下来。
    """
    day_id = client.get("/api/scheduling/shifts").json()["shifts"][0]["id"]
    employee_ids = []
    for phone, name in people:
        employee_id = _employee_id(accounts, phone=phone, name=name)
        saved = client.put(f"/api/scheduling/rules/{employee_id}", json={"cycle": [day_id]})
        assert saved.status_code == 200, saved.text
        employee_ids.append(employee_id)
    admin = _admin_cookie(client)
    _wire_staff_accounts(monkeypatch, accounts)
    _staff_cookie(client, accounts, phone=people[0][0])
    return admin, employee_ids, day_id


def _skip_lead_time_rule(monkeypatch):
    """让开「2 天以上的假要提前 7 天」这一道闸（2026-10-29 用户裁定）。

    只给那些**日期写死在 9 月**的链路用例用：它们的观测量是「提了之后界面 / 待办长什么样」，
    提前量那条规则有自己的专门用例（`test_a_multi_day_leave_must_be_asked_seven_days_ahead`）。
    把钟往前拨一周来满足它，会把这几个用例里每一处 9 月日期一起挪走 —— 代价比让开这道闸大。
    """
    monkeypatch.setattr(SchedulingStore, "_check_apply_window", lambda *args, **kwargs: None)


def test_staff_asks_for_leave_and_takes_it_back(scheduling_http, monkeypatch):
    """验收 1：提一天或一段、看得见状态、批之前能撤回；提的时候排班一个字不改。"""
    client, _db, accounts = scheduling_http
    _admin, (employee_id,), _day_id = _leave_scene(client, accounts, monkeypatch)
    # 这一条测的是「提 → 看状态 → 撤回」整条链，日期全写死在 9 月；「2 天以上提前 7 天」
    # （2026-10-29 用户裁定）另有专门用例，而把钟往前拨一周会让这一页的日期整片错位。
    _skip_lead_time_rule(monkeypatch)

    submitted = client.post(
        "/api/scheduling/me/requests",
        json={"start_date": "2026-09-25", "end_date": "2026-09-26", "note": "家里有事"},
    )

    assert submitted.status_code == 200, submitted.text
    body = submitted.json()
    assert body["employee"] == {"id": employee_id, "name": NAME}
    assert body["request"]["kind"] == "leave"
    assert body["request"]["status"] == "pending_manager"
    assert body["request"]["decided_at"] is None
    assert (body["request"]["start_date"], body["request"]["end_date"]) == (
        "2026-09-25",
        "2026-09-26",
    )
    request_id = body["request"]["id"]

    # 还没批：我那几天照旧（申请本身不碰排班）。
    days = client.get("/api/scheduling/me").json()["days"]
    assert [(day["business_date"], day["shift_name"], day["leave"]) for day in days[:2]] == [
        ("2026-09-24", "白班", False),
        ("2026-09-25", "白班", False),
    ]
    mine = client.get("/api/scheduling/me/requests")
    assert mine.status_code == 200, mine.text
    assert mine.json()["employee"] == {"id": employee_id, "name": NAME}
    assert mine.json()["today"] == TODAY
    assert [(row["id"], row["status"]) for row in mine.json()["requests"]] == [
        (request_id, "pending_manager")
    ]

    cancelled = client.delete(f"/api/scheduling/me/requests/{request_id}")

    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "cancelled"
    assert [row["status"] for row in client.get("/api/scheduling/me/requests").json()["requests"]] == [
        "cancelled"
    ]
    # 撤回过的不能再撤：状态机只往前走。
    again = client.delete(f"/api/scheduling/me/requests/{request_id}")
    assert again.status_code == 400
    assert again.json()["detail"] == "这条申请已经处理过了：刷新看看它现在到哪一步"


def test_submitting_a_leave_also_tells_the_work_group(scheduling_http, monkeypatch):
    """提了请假 → 顺手把一条群通知交给统一出站（订阅了「请假申请」的群才发）。

    这里挡掉真正的出站：测的是「业务提交点接上了没有、带没带上员工名与那条申请」，
    文案与入队本身在 `tests/test_wecom_request_notice.py` 里各测各的。
    """
    client, _db, accounts = scheduling_http
    _admin, (employee_id,), _day_id = _leave_scene(client, accounts, monkeypatch)

    calls = []

    async def _record(db, request, *, employee_name="", base_url=None, outbox=None):
        calls.append({"request": request, "employee_name": employee_name})

    monkeypatch.setattr(scheduling_module, "notify_leave_request", _record)

    submitted = client.post(
        "/api/scheduling/me/requests", json={"start_date": "2026-09-25", "note": "家里有事"}
    )

    assert submitted.status_code == 200, submitted.text
    (call,) = calls
    # 员工名给群里看，id 给去重用：两者都得是这一条申请自己的。
    assert call["employee_name"] == NAME
    assert call["request"]["id"] == submitted.json()["request"]["id"]
    assert call["request"]["start_date"] == "2026-09-25"


def test_a_leave_that_cannot_be_saved_tells_nobody(scheduling_http, monkeypatch):
    """提交被拒（这里是「同一天已经提过」）不该往群里发一条不存在的申请。"""
    client, _db, accounts = scheduling_http
    _admin, (employee_id,), _day_id = _leave_scene(client, accounts, monkeypatch)

    calls = []

    async def _record(db, request, *, employee_name="", base_url=None, outbox=None):
        calls.append(request)

    monkeypatch.setattr(scheduling_module, "notify_leave_request", _record)

    first = client.post("/api/scheduling/me/requests", json={"start_date": "2026-09-25"})
    assert first.status_code == 200, first.text
    calls.clear()

    rejected = client.post("/api/scheduling/me/requests", json={"start_date": "2026-09-25"})

    assert rejected.status_code == 400
    assert calls == []


def test_manager_inbox_previews_the_headcount_after_approval(scheduling_http, monkeypatch):
    """验收 2：卡片上直接写着「批了之后那天每个班次还剩几个人」，还有没配规则的新人。"""
    client, _db, accounts = scheduling_http
    admin, (leaver, _stayer), day_id = _leave_scene(
        client, accounts, monkeypatch, people=((PHONE, NAME), ("13800138001", "李四"))
    )
    # 一个还没配规则的新人（名单里有、规则里没有）——待办要把他列出来。
    _employee_id(accounts, phone="13800138002", name="赵六")

    request_id = client.post(
        "/api/scheduling/me/requests", json={"start_date": "2026-09-25", "note": "家里有事"}
    ).json()["request"]["id"]

    _as_manager(client, admin)
    inbox = client.get("/api/scheduling/inbox")

    assert inbox.status_code == 200, inbox.text
    body = inbox.json()
    assert body["today"] == TODAY
    assert [(row["name"], row["approved"], row["resigned"]) for row in body["without_rule"]] == [
        ("赵六", True, False)
    ]
    card = body["requests"][0]
    assert (card["id"], card["employee_id"], card["employee_name"]) == (request_id, leaver, NAME)
    assert (card["kind"], card["note"]) == ("leave", "家里有事")
    assert [day["business_date"] for day in card["days"]] == ["2026-09-25"]
    preview = card["days"][0]
    assert (preview["past"], preview["scheduled"], preview["current_shift_name"]) == (
        False,
        True,
        "白班",
    )
    # 那天本来两个人在白班：批了她（她走）就只剩一个 —— 数字摊开，不拦。
    assert preview["after"] == [{"shift_id": day_id, "shift_name": "白班", "count": 1}]


def test_approving_a_leave_turns_those_days_into_leave(scheduling_http, monkeypatch):
    """验收 3 + 5：批了那几天就变成请假 —— 店长的当日分工与员工那一页都看得出来。"""
    client, _db, accounts = scheduling_http
    admin, (leaver, stayer), day_id = _leave_scene(
        client, accounts, monkeypatch, people=((PHONE, NAME), ("13800138001", "李四"))
    )
    # 同上：这一条测「批了之后那两天变成请假」，日期写死在 9 月；提前量那条另有专门用例。
    _skip_lead_time_rule(monkeypatch)

    _as_manager(client, admin)
    before = client.get("/api/scheduling/day", params={"date": "2026-09-25"}).json()
    assert (before["total"], before["off_count"]) == (2, 0)

    _staff_cookie(client, accounts)
    request_id = client.post(
        "/api/scheduling/me/requests", json={"start_date": "2026-09-25", "end_date": "2026-09-26"}
    ).json()["request"]["id"]

    _as_manager(client, admin)
    approved = client.post(f"/api/scheduling/inbox/{request_id}/approve")

    assert approved.status_code == 200, approved.text
    result = approved.json()
    assert (result["id"], result["employee_id"], result["status"]) == (
        request_id,
        leaver,
        "approved",
    )
    assert result["applied_days"] == ["2026-09-25", "2026-09-26"]
    assert result["skipped_days"] == []
    assert result["decided_at"]

    after = client.get("/api/scheduling/day", params={"date": "2026-09-25"}).json()
    groups = {group["shift"]["name"]: group for group in after["groups"]}
    assert (after["total"], after["off_count"], groups["白班"]["count"]) == (1, 1, 1)
    assert [person["name"] for person in groups["白班"]["people"]] == ["李四"]
    # 「请假」和「本来就休」都是没有班次，`off_people` 里分得开（票面的验收 5）。
    leave = [person for person in after["off_people"] if person["name"] == NAME][0]
    assert (leave["leave"], leave["overridden"]) == (True, True)
    assert [person["name"] for person in after["off_people"]] == [NAME]
    # 月历上那两天留着「被改过」：批出来的一天也是手改过的一天。
    cells = {
        day["business_date"]: day
        for day in client.get("/api/scheduling/calendar", params={"month": "2026-09"}).json()["days"]
    }
    assert (cells["2026-09-25"]["counts"][str(day_id)], cells["2026-09-25"]["overridden"]) == (1, 1)
    # 待办清空了：这条不再是「等店长批」。
    assert client.get("/api/scheduling/inbox").json()["requests"] == []

    # 员工那一页：那两天显示请假（不是「休」），申请也变成批了。
    _staff_cookie(client, accounts)
    days = {day["business_date"]: day for day in client.get("/api/scheduling/me").json()["days"]}
    assert (days["2026-09-25"]["shift_name"], days["2026-09-25"]["leave"]) == (None, True)
    assert (days["2026-09-26"]["shift_name"], days["2026-09-26"]["leave"]) == (None, True)
    assert (days["2026-09-27"]["shift_name"], days["2026-09-27"]["leave"]) == ("白班", False)
    requests = client.get("/api/scheduling/me/requests").json()["requests"]
    assert [(row["status"], bool(row["decided_at"])) for row in requests] == [("approved", True)]
    assert stayer != leaver


def test_rejecting_a_leave_leaves_the_roster_untouched(scheduling_http, monkeypatch):
    """验收 6：驳回只改申请的状态 —— 月历与当日分工一个字不变。"""
    client, _db, accounts = scheduling_http
    admin, _ids, _day_id = _leave_scene(client, accounts, monkeypatch)

    _as_manager(client, admin)
    before_calendar = client.get("/api/scheduling/calendar", params={"month": "2026-09"}).json()
    before_day = client.get("/api/scheduling/day", params={"date": "2026-09-25"}).json()

    _staff_cookie(client, accounts)
    request_id = client.post(
        "/api/scheduling/me/requests", json={"start_date": "2026-09-25"}
    ).json()["request"]["id"]

    _as_manager(client, admin)
    rejected = client.post(f"/api/scheduling/inbox/{request_id}/reject")

    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["status"] == "rejected"
    assert bool(rejected.json()["decided_at"])
    assert client.get("/api/scheduling/calendar", params={"month": "2026-09"}).json() == before_calendar
    assert client.get("/api/scheduling/day", params={"date": "2026-09-25"}).json() == before_day
    assert client.get("/api/scheduling/inbox").json()["requests"] == []
    # 驳过的不再回到待办：再批一次是 400 一句人话，不是 500。
    again = client.post(f"/api/scheduling/inbox/{request_id}/approve")
    assert again.status_code == 400
    assert again.json()["detail"] == "这条申请已经处理过了：刷新看看它现在到哪一步"


def test_leave_errors_are_readable_400s(scheduling_http, monkeypatch):
    """提不了的几种情形各说各的 —— 不是一个「参数不合法」打包（跟票 07 一样的口径）。"""
    client, _db, accounts = scheduling_http
    _leave_scene(client, accounts, monkeypatch)
    base = "/api/scheduling/me/requests"

    backwards = client.post(base, json={"start_date": "2026-09-26", "end_date": "2026-09-25"})
    assert backwards.status_code == 400
    assert backwards.json()["detail"] == "结束日期不能早于开始日期：请重新选一遍这几天"

    past = client.post(base, json={"start_date": "2026-09-23"})
    assert past.status_code == 400
    # 员工读到的是「请不了假」：请假只能从今天起（这个 30 天回溯窗口只管店长手改的排班，
    # 不是给员工补提申请的）。
    assert past.json()["detail"] == "已经过去的日子请不了假：请从今天起选"

    beyond = client.post(base, json={"start_date": "2026-12-23"})
    assert beyond.status_code == 400
    assert beyond.json()["detail"] == "排班还没铺到那么远：最多请到 2026-12-22"

    long_note = client.post(base, json={"start_date": "2026-09-25", "note": "家" * 51})
    assert long_note.status_code == 400
    assert long_note.json()["detail"] == "事由最多 50 个字：请缩短一点再提交"

    bad_date = client.post(base, json={"start_date": "9-25"})
    assert bad_date.status_code == 400
    assert bad_date.json()["detail"] == "日期格式应该是 YYYY-MM-DD"

    # 日期没给：缺字段、空串、显式 `null` 都落到服务层那道闸上，400 一句中文 ——
    # 而不是 pydantic 的 422（那个 `detail` 是一串英文的字段错误）。
    for payload in ({}, {"start_date": ""}, {"start_date": None}):
        missing = client.post(base, json=payload)
        assert missing.status_code == 400
        assert missing.json()["detail"] == "请先选一个开始日期：请假从哪天开始"

    gone = client.delete(f"{base}/987654")
    assert gone.status_code == 404
    assert gone.json()["detail"] == "这条申请不存在：可能已经被撤回，刷新看看"

    # 别人的申请也是同一个 404：接口不区分「不存在」与「不是你的」。
    _employee_id(accounts, phone="13800138001", name="李四")
    _staff_cookie(client, accounts, phone="13800138001")
    theirs = client.post(base, json={"start_date": "2026-09-26"}).json()["request"]["id"]
    _staff_cookie(client, accounts)
    not_mine = client.delete(f"{base}/{theirs}")
    assert not_mine.status_code == 404
    assert not_mine.json()["detail"] == "这条申请不存在：可能已经被撤回，刷新看看"
    # 提不成的申请一行都没留下（李四那条是别人撤不掉的，不是没提成）。
    assert [row["id"] for row in client.get(base).json()["requests"]] == []


def test_missing_requests_table_is_a_503_that_names_it(scheduling_http, monkeypatch):
    """0008 还没应用：请假那几条 503 并点名脚本；排班本身照常 —— 它不读新表。"""
    client, db, accounts = scheduling_http
    admin, _ids, _day_id = _leave_scene(client, accounts, monkeypatch)

    async def _rename(source, target):
        await db._conn.execute(f"ALTER TABLE {source} RENAME TO {target}")
        await db._conn.commit()

    _run(_rename("scheduling_requests", "scheduling_requests_tmp"))
    try:
        posted = client.post("/api/scheduling/me/requests", json={"start_date": "2026-09-25"})
        assert posted.status_code == 503, posted.text
        assert "0008_scheduling_requests.sql" in posted.json()["detail"]
        assert client.get("/api/scheduling/me/requests").status_code == 503
        # 员工「今天」那页与店长那几页都不读申请表：照常 200。
        assert client.get("/api/scheduling/me").status_code == 200
        _as_manager(client, admin)
        assert client.get("/api/scheduling/inbox").status_code == 503
        assert client.get("/api/scheduling/calendar", params={"month": "2026-09"}).status_code == 200
        assert client.get("/api/scheduling/day", params={"date": "2026-09-25"}).status_code == 200
        assert client.get("/api/scheduling/roster").status_code == 200
    finally:
        _run(_rename("scheduling_requests_tmp", "scheduling_requests"))


# ── 换班申请（票 09）───────────────────────────────────────────────────────


def _swap_scene(client, accounts, monkeypatch):
    """两个人：张三白班、李四夜班（都从今天起每天），然后切到张三的员工 cookie。

    返回 `(管理端会话, 张三 id, 李四 id, 白班 id, 夜班 id)`。
    """
    shifts = {
        shift["name"]: shift["id"]
        for shift in client.get("/api/scheduling/shifts").json()["shifts"]
    }
    day_id, night_id = shifts["白班"], shifts["夜班"]
    first = _employee_id(accounts, phone=PHONE, name=NAME)
    second = _employee_id(accounts, phone="13800138001", name="李四")
    for employee_id, shift_id in ((first, day_id), (second, night_id)):
        saved = client.put(f"/api/scheduling/rules/{employee_id}", json={"cycle": [shift_id]})
        assert saved.status_code == 200, saved.text
    admin = _admin_cookie(client)
    _wire_staff_accounts(monkeypatch, accounts)
    _staff_cookie(client, accounts, phone=PHONE)
    return admin, first, second, day_id, night_id


def test_staff_proposes_a_swap_and_the_peer_answers(scheduling_http, monkeypatch):
    """验收 1/2/3/7：提一条 → 只有对方看得见 → 对方点头才进店长待办。"""
    client, _db, accounts = scheduling_http
    admin, me, peer, day_id, night_id = _swap_scene(client, accounts, monkeypatch)

    # 能找谁换：名单里在上班的别人，只给 id / 姓名 / 职位（岗位 + 职级两列，供显示回退）。
    people = client.get("/api/scheduling/me/colleagues")
    assert people.status_code == 200, people.text
    assert people.json()["employee"] == {"id": me, "name": NAME}
    assert people.json()["colleagues"] == [
        {
            "id": peer,
            "name": "李四",
            "job_title": people.json()["colleagues"][0]["job_title"],
            "job_rank": people.json()["colleagues"][0]["job_rank"],
        }
    ]
    assert "13800138001" not in people.text

    proposed = client.post(
        "/api/scheduling/me/swaps",
        json={"peer_employee_id": peer, "business_date": "2026-09-25", "note": "想换个班"},
    )

    assert proposed.status_code == 200, proposed.text
    body = proposed.json()
    assert body["employee"] == {"id": me, "name": NAME}
    request = body["request"]
    assert (request["kind"], request["status"], request["peer_employee_id"]) == (
        "swap",
        "pending_peer",
        peer,
    )
    assert (request["start_date"], request["end_date"]) == ("2026-09-25", "2026-09-25")
    assert request["decided_at"] is None
    request_id = request["id"]

    # 验收 7：申请人自己看得到「卡在谁那里」，也还撤得回。
    mine = client.get("/api/scheduling/me/requests").json()
    assert mine["incoming"] == []
    assert [(row["id"], row["status"], row["peer_name"]) for row in mine["requests"]] == [
        (request_id, "pending_peer", "李四")
    ]

    # 验收 3：对方还没点，店长的待办里看不到这条（排班也一个字没改）。
    _as_manager(client, admin)
    assert client.get("/api/scheduling/inbox").json()["requests"] == []

    # 验收 2：对方看到的是一张卡片 —— 他那天白班、我那天夜班。
    _staff_cookie(client, accounts, phone="13800138001")
    incoming = client.get("/api/scheduling/me/requests").json()
    assert incoming["requests"] == []
    assert [
        (
            card["id"],
            card["employee_name"],
            card["their_shift_name"],
            card["my_shift_name"],
            card["note"],
        )
        for card in incoming["incoming"]
    ] == [(request_id, NAME, "白班", "夜班", "想换个班")]

    agreed = client.post(f"/api/scheduling/me/swaps/{request_id}/accept")

    assert agreed.status_code == 200, agreed.text
    assert agreed.json()["status"] == "pending_manager"
    assert client.get("/api/scheduling/me/requests").json()["incoming"] == []

    # 两边都点过头了：这才轮到店长，卡片上摊开两个人那天的班。
    _as_manager(client, admin)
    cards = client.get("/api/scheduling/inbox").json()["requests"]
    assert len(cards) == 1
    card = cards[0]
    assert (card["id"], card["kind"], card["employee_name"], card["peer_name"]) == (
        request_id,
        "swap",
        NAME,
        "李四",
    )
    assert card["days"] == [
        {
            "business_date": "2026-09-25",
            "past": False,
            "scheduled": True,
            "current_shift_id": day_id,
            "current_shift_name": "白班",
            "peer_scheduled": True,
            "peer_shift_id": night_id,
            "peer_shift_name": "夜班",
        }
    ]


def test_a_refusal_ends_it_without_the_manager(scheduling_http, monkeypatch):
    """验收 2/6：对方拒绝 → 这件事到此为止，店长看不到，排班一个字不改。"""
    client, _db, accounts = scheduling_http
    admin, _me, _peer, _day_id, _night_id = _swap_scene(client, accounts, monkeypatch)

    _as_manager(client, admin)
    before_calendar = client.get("/api/scheduling/calendar", params={"month": "2026-09"}).json()
    before_day = client.get("/api/scheduling/day", params={"date": "2026-09-25"}).json()

    _staff_cookie(client, accounts)
    request_id = client.post(
        "/api/scheduling/me/swaps",
        json={"peer_employee_id": _peer, "business_date": "2026-09-25"},
    ).json()["request"]["id"]

    _staff_cookie(client, accounts, phone="13800138001")
    refused = client.post(f"/api/scheduling/me/swaps/{request_id}/reject")

    assert refused.status_code == 200, refused.text
    assert refused.json()["status"] == "rejected"
    assert refused.json()["decided_at"]
    # 回过的不能再回，申请人自己去「同意」也不行。
    again = client.post(f"/api/scheduling/me/swaps/{request_id}/accept")
    assert again.status_code == 400
    assert again.json()["detail"] == "这条申请已经处理过了：刷新看看它现在到哪一步"
    _staff_cookie(client, accounts)
    stranger = client.post(f"/api/scheduling/me/swaps/{request_id}/accept")
    assert stranger.status_code == 404
    assert stranger.json()["detail"] == "这条申请不存在：可能已经被撤回，刷新看看"

    _as_manager(client, admin)
    assert client.get("/api/scheduling/inbox").json()["requests"] == []
    assert client.get("/api/scheduling/calendar", params={"month": "2026-09"}).json() == before_calendar
    assert client.get("/api/scheduling/day", params={"date": "2026-09-25"}).json() == before_day
    # 店长也批不动它：它从来没进过待批那一档。
    denied = client.post(f"/api/scheduling/inbox/{request_id}/approve")
    assert denied.status_code == 400
    assert denied.json()["detail"] == "这条申请已经处理过了：刷新看看它现在到哪一步"


def test_approving_a_swap_swaps_the_two_days(scheduling_http, monkeypatch):
    """验收 4/5：批了两个人那天的班对调，工作区跟着各自的新班次走。"""
    client, db, accounts = scheduling_http
    admin, me, peer, day_id, night_id = _swap_scene(client, accounts, monkeypatch)
    board = _zone(db, "案板")
    cold = _zone(db, "凉菜")
    pastry = _zone(db, "面点")
    # 配固定区是店长那扇门的事：先换回管理端 cookie（场景末尾停在员工的 cookie 上）。
    _as_manager(client, admin)
    for employee_id, shift_id, zone_id in (
        (me, day_id, board),
        (me, night_id, cold),
        (peer, day_id, pastry),
        (peer, night_id, board),
    ):
        pinned = client.put(
            f"/api/scheduling/zone-defaults/{employee_id}",
            json={"shift_id": shift_id, "zone_id": zone_id},
        )
        assert pinned.status_code == 200, pinned.text

    _staff_cookie(client, accounts)
    request_id = client.post(
        "/api/scheduling/me/swaps",
        json={"peer_employee_id": peer, "business_date": "2026-09-25"},
    ).json()["request"]["id"]
    _staff_cookie(client, accounts, phone="13800138001")
    assert client.post(f"/api/scheduling/me/swaps/{request_id}/accept").status_code == 200

    _as_manager(client, admin)
    approved = client.post(f"/api/scheduling/inbox/{request_id}/approve")

    assert approved.status_code == 200, approved.text
    assert approved.json()["applied_days"] == ["2026-09-25"]
    assert approved.json()["skipped_days"] == []
    assert client.get("/api/scheduling/inbox").json()["requests"] == []

    # 那天白班上的是李四（在他白班那个区），夜班上是张三（在他夜班那个区）。
    after = client.get("/api/scheduling/day", params={"date": "2026-09-25"}).json()
    groups = {group["shift"]["name"]: group for group in after["groups"]}
    assert [
        (person["name"], person["zone"]) for person in groups["白班"]["people"]
    ] == [("李四", "面点")]
    assert [
        (person["name"], person["zone"]) for person in groups["夜班"]["people"]
    ] == [("张三", "凉菜")]
    assert (groups["白班"]["count"], groups["夜班"]["count"]) == (1, 1)
    # 月历上那天留着「被改过」的手改痕迹：对调是两个人的两行，标记数是 2。
    cells = {
        day["business_date"]: day
        for day in client.get("/api/scheduling/calendar", params={"month": "2026-09"}).json()["days"]
    }
    assert cells["2026-09-25"]["overridden"] == 2

    # 员工各看各的：张三那天换成夜班，李四那天换成白班；前后两天照旧。
    _staff_cookie(client, accounts)
    days = {day["business_date"]: day for day in client.get("/api/scheduling/me").json()["days"]}
    assert (days["2026-09-24"]["shift_name"], days["2026-09-25"]["shift_name"]) == ("白班", "夜班")
    _staff_cookie(client, accounts, phone="13800138001")
    days = {day["business_date"]: day for day in client.get("/api/scheduling/me").json()["days"]}
    assert (days["2026-09-24"]["shift_name"], days["2026-09-25"]["shift_name"]) == ("夜班", "白班")


def test_swap_errors_are_readable_400s(scheduling_http, monkeypatch):
    """提不了、回不了的几种情形各说各的 —— 不是一个「参数不合法」打包。"""
    client, _db, accounts = scheduling_http
    _admin, me, peer, _day_id, _night_id = _swap_scene(client, accounts, monkeypatch)
    base = "/api/scheduling/me/swaps"

    cases = [
        (
            {"peer_employee_id": me, "business_date": "2026-09-25"},
            "换班得找别人：不能跟自己换",
        ),
        ({"business_date": "2026-09-25"}, "请先选一位同事：换班得跟人说好"),
        ({"peer_employee_id": None, "business_date": "2026-09-25"}, "请先选一位同事：换班得跟人说好"),
        ({"peer_employee_id": 987654, "business_date": "2026-09-25"}, "找不到这位同事：刷新一下名单再选"),
        ({"peer_employee_id": peer, "business_date": ""}, "请先选换哪一天"),
        ({"peer_employee_id": peer}, "请先选换哪一天"),
        ({"peer_employee_id": peer, "business_date": "9-25"}, "日期格式应该是 YYYY-MM-DD"),
        (
            {"peer_employee_id": peer, "business_date": "2026-09-23"},
            "已经过去的日子换不了班：请从今天起选",
        ),
        (
            {"peer_employee_id": peer, "business_date": "2026-12-23"},
            "排班还没铺到那么远：最多换到 2026-12-22",
        ),
        (
            {"peer_employee_id": peer, "business_date": "2026-09-25", "note": "换" * 51},
            "事由最多 50 个字：请缩短一点再提交",
        ),
    ]
    for payload, detail in cases:
        with_payload = client.post(base, json=payload)
        assert with_payload.status_code == 400, payload
        assert with_payload.json()["detail"] == detail, payload

    # 还没批准的同事不能选（停用的同理：都不在排班名单里）。
    pending = _run(accounts.register("13800138002", PASSWORD, "赵六"))
    waiting = client.post(
        base, json={"peer_employee_id": pending["id"], "business_date": "2026-09-25"}
    )
    assert waiting.status_code == 400
    assert waiting.json()["detail"] == "这位同事现在不在排班名单里（已停用或还没批准）：换个人吧"

    # 那天自己手上没班：先让店长配规则，而不是提一条换不成的。
    ruleless = _employee_id(accounts, phone="13800138003", name="王五")
    _staff_cookie(client, accounts, phone="13800138003")
    empty = client.post(
        base, json={"peer_employee_id": peer, "business_date": "2026-09-25"}
    )
    assert empty.status_code == 400
    assert empty.json()["detail"] == "那天你手上没有班可换：先让管理员给你配上轮转规则"
    assert ruleless != peer

    # 同一天同一个人只挂一条：对方手机上不该出现两条一样的请求。
    _staff_cookie(client, accounts)
    first = client.post(base, json={"peer_employee_id": peer, "business_date": "2026-09-25"})
    assert first.status_code == 200, first.text
    twice = client.post(base, json={"peer_employee_id": peer, "business_date": "2026-09-25"})
    assert twice.status_code == 400
    assert twice.json()["detail"] == "你刚跟这位同事提过这一天的换班：等对方回应，或先撤回那条"

    # 回一条不存在的：跟请假那条一样是 404 一句人话。
    gone = client.post(f"{base}/987654/accept")
    assert gone.status_code == 404
    assert gone.json()["detail"] == "这条申请不存在：可能已经被撤回，刷新看看"
    # 提不成的都没落库（列表里只剩刚提成的那一条）。
    assert [row["status"] for row in client.get("/api/scheduling/me/requests").json()["requests"]] == [
        "pending_peer"
    ]


def test_a_third_person_is_told_who_is_already_swapping(scheduling_http, monkeypatch):
    """A 与 B 那天还挂着换班时，C 来插一脚要说清「谁 和 谁、到哪一步」（2026-10-29 用户裁定）。

    前端拿 `detail` 那句话弹窗（页面上不是一行小字，是弹出来让人看清的一件事），
    稳定的判据是响应头 `X-Error-Code`：文案会改字，码不会。
    """
    client, _db, accounts = scheduling_http
    admin, me, peer, day_id, _night_id = _swap_scene(client, accounts, monkeypatch)
    # 第三个人：跟张三同一个班，那天手上有班（不然先被 `nothing_to_swap` 挡住）。
    third = _employee_id(accounts, phone="13800138006", name="王五")
    client.cookies.clear()
    client.cookies.set(settings.SESSION_COOKIE_NAME, admin)
    assert client.put(f"/api/scheduling/rules/{third}", json={"cycle": [day_id]}).status_code == 200

    # 张三 ⇄ 李四：一条还等着李四点头的换班。
    _staff_cookie(client, accounts, phone=PHONE)
    asked = client.post(
        "/api/scheduling/me/swaps", json={"peer_employee_id": peer, "business_date": "2026-09-25"}
    )
    assert asked.status_code == 200, asked.text

    # 王五去找张三 / 李四：都不成立，并且说清是张三和李四在换、还在等对方同意。
    _staff_cookie(client, accounts, phone="13800138006")
    for target in (me, peer):
        refused = client.post(
            "/api/scheduling/me/swaps",
            json={"peer_employee_id": target, "business_date": "2026-09-25"},
        )
        assert refused.status_code == 400
        assert refused.headers["x-error-code"] == "peer_in_swap"
        detail = refused.json()["detail"]
        assert "张三" in detail and "李四" in detail and "还在等对方同意" in detail

    # 文案本身是给员工看的那一句（模板不是把 `{}` 端出去）。
    assert detail == "那天张三 和 李四（还在等对方同意）已经在换班了，这次换不了：换个日子，或者等他们那边落定"
    # 被挡下的没落库：库里只有张三那一条。
    _staff_cookie(client, accounts, phone=PHONE)
    assert [row["status"] for row in client.get("/api/scheduling/me/requests").json()["requests"]] == [
        "pending_peer"
    ]


def test_after_ten_pm_tomorrow_is_closed_over_http(scheduling_http, monkeypatch):
    """22:00 之后次日提不了（2026-10-29 用户裁定）：中文一句 + 稳定错误码，月历那侧也带状态。

    钟推到 22:30 —— 同一个营业日（9/24），只换时刻，且**只推排班那个 store**：
    员工会话那一侧照旧停在 10:00（登录与校验用同一个时刻，别自己给自己造一个 401）。
    """
    client, _db, accounts = scheduling_http
    _admin, _me, peer, _day_id, _night_id = _swap_scene(client, accounts, monkeypatch)
    # 只把**排班那个 store** 的钟推到 22:30（同一个营业日，只换时刻）：员工会话那侧不动，
    # 免得把「登录发行」与「校验」放到两个时刻上。
    _late_clock_for_scheduling(monkeypatch)

    refused = client.post("/api/scheduling/me/requests", json={"start_date": "2026-09-25"})
    assert refused.status_code == 400, refused.text
    assert refused.headers["x-error-code"] == "next_day_locked"
    assert refused.json()["detail"] == "晚上 10 点之后不能再提次日的请假或换班：最早只能提 2026-09-26"

    swapped = client.post(
        "/api/scheduling/me/swaps",
        json={"peer_employee_id": peer, "business_date": "2026-09-25"},
    )
    assert swapped.status_code == 400
    assert swapped.headers["x-error-code"] == "next_day_locked"

    # 月历那条响应把「现在锁没锁」与「提前几天」一起带下去，前端才好把控件先挡上。
    month = client.get("/api/scheduling/me/month").json()
    assert month["next_day_locked"] is True
    assert month["leave_lead_days"] == 7
    # 后天起照常；2 天的假提前 7 天也照常（10/1 正好是 +7）。
    assert client.post(
        "/api/scheduling/me/requests", json={"start_date": "2026-09-26"}
    ).status_code == 200
    assert client.post(
        "/api/scheduling/me/requests",
        json={"start_date": "2026-10-01", "end_date": "2026-10-02"},
    ).status_code == 200


def _late_clock_for_scheduling(monkeypatch, moment=None):
    """把路由里现造的 `SchedulingStore` 钉到 22:30（默认 9/24）。"""
    at = moment or datetime(2026, 9, 24, 22, 30, tzinfo=CHINA_TZ)
    real_init = SchedulingStore.__init__

    def _init(self, *args, **kwargs):
        kwargs["now"] = lambda: at
        return real_init(self, *args, **kwargs)

    monkeypatch.setattr(SchedulingStore, "__init__", _init)


# 撤掉 0009 那一列的用例，跑完必须原样补回来 —— **索引也要补**：`DROP COLUMN` 会把
# `idx_scheduling_requests_peer` 和 `idx_scheduling_requests_swap_once` 一起带走，
# 而后面还有用例靠那条唯一索引挡住重复提交（补列不补索引 = 悄悄少一道闸）。
_RESTORE_PEER_COLUMN = (
    "ALTER TABLE scheduling_requests ADD COLUMN IF NOT EXISTS peer_employee_id BIGINT",
    "CREATE INDEX IF NOT EXISTS idx_scheduling_requests_peer "
    "ON scheduling_requests (peer_employee_id, status)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_scheduling_requests_swap_once "
    "ON scheduling_requests (employee_id, peer_employee_id, start_date) "
    "WHERE kind = 'swap' AND status IN ('pending_peer', 'pending_manager')",
)


def _restore_peer_column(db):
    async def _restore():
        for statement in _RESTORE_PEER_COLUMN:
            await db._conn.execute(statement)
        await db._conn.commit()

    _run(_restore())


def test_missing_peer_column_is_a_503_that_names_it(scheduling_http, monkeypatch):
    """0009 还没应用：换班提不了（503 点名脚本），请假照常提、照常读。"""
    client, db, accounts = scheduling_http
    admin, me, peer, _day_id, _night_id = _swap_scene(client, accounts, monkeypatch)

    async def _drop(statement):
        await db._conn.execute(statement)
        await db._conn.commit()

    _run(_drop("ALTER TABLE scheduling_requests DROP COLUMN peer_employee_id"))
    try:
        proposed = client.post(
            "/api/scheduling/me/swaps",
            json={"peer_employee_id": peer, "business_date": "2026-09-25"},
        )
        assert proposed.status_code == 503, proposed.text
        assert "0009_scheduling_swap.sql" in proposed.json()["detail"]
        # 「等我回应」与「我提的」都照常读得到（那条读路径退回没有换班的写法）。
        mine = client.get("/api/scheduling/me/requests")
        assert mine.status_code == 200
        assert mine.json()["incoming"] == []
        # 请假完全不靠这一列：提得成、读得到。
        leave = client.post("/api/scheduling/me/requests", json={"start_date": "2026-09-25"})
        assert leave.status_code == 200, leave.text
        assert leave.json()["request"]["status"] == "pending_manager"
        assert [
            row["kind"] for row in client.get("/api/scheduling/me/requests").json()["requests"]
        ] == ["leave"]
        # 店长那边的待办与日历也不受影响（请假那条照常出）。
        _as_manager(client, admin)
        cards = client.get("/api/scheduling/inbox").json()["requests"]
        assert [(card["kind"], card["employee_name"]) for card in cards] == [("leave", NAME)]
        assert client.get("/api/scheduling/day", params={"date": "2026-09-25"}).status_code == 200
        assert me != peer
    finally:
        _restore_peer_column(db)


def test_a_queued_swap_is_unrenderable_without_the_column(scheduling_http, monkeypatch):
    """0009 被撤掉时，**已经排上队**的换班不是「看不见」而是「办不了」：待办与批准都 503
    点名这个脚本，而不是印一张假的卡、也不是批准时抛成 500。"""
    client, db, accounts = scheduling_http
    admin, _me, peer, _day_id, _night_id = _swap_scene(client, accounts, monkeypatch)
    proposed = client.post(
        "/api/scheduling/me/swaps",
        json={"peer_employee_id": peer, "business_date": "2026-09-25", "note": "想换个班"},
    )
    assert proposed.status_code == 200, proposed.text
    request_id = proposed.json()["request"]["id"]
    # 对方点头，这条才进店长待办（挡板在渲染那一步）。
    _staff_cookie(client, accounts, phone="13800138001")
    answered = client.post(f"/api/scheduling/me/swaps/{request_id}/accept")
    assert answered.status_code == 200, answered.text
    # 两条回应路由直接回那条申请本身（没有 `{"request": …}` 这层包装）。
    assert answered.json()["status"] == "pending_manager"

    # 同一队列里再压一条请假（李四提的）：它不靠 0009 那一列，等下用来证明
    # 「一张换班残骸不该把整页待办拖下水」。
    leave = client.post(
        "/api/scheduling/me/requests", json={"start_date": "2026-09-26", "note": "家里有事"}
    )
    assert leave.status_code == 200, leave.text
    leave_id = leave.json()["request"]["id"]

    async def _drop(statement):
        await db._conn.execute(statement)
        await db._conn.commit()

    _run(_drop("ALTER TABLE scheduling_requests DROP COLUMN peer_employee_id"))
    try:
        _as_manager(client, admin)
        inbox = client.get("/api/scheduling/inbox")
        assert inbox.status_code == 503, inbox.text
        assert "0009_scheduling_swap.sql" in inbox.json()["detail"]
        approved = client.post(f"/api/scheduling/inbox/{request_id}/approve")
        assert approved.status_code == 503, approved.text
        assert "0009_scheduling_swap.sql" in approved.json()["detail"]
    finally:
        _restore_peer_column(db)
        # 补列不等于把值补回来（`DROP COLUMN` 连对方一起丢了）：那条已经成了残骸，
        # 摆不上桌、也批不了 —— 但它**不该把整页待办拖下水**：同一队列里李四的请假
        # 还等着批，所以这一页照常开，只是少了那张换班卡。
        _as_manager(client, admin)
        healed = client.get("/api/scheduling/inbox")
        assert healed.status_code == 200, healed.text
        assert [(card["id"], card["kind"]) for card in healed.json()["requests"]] == [
            (leave_id, "leave")
        ]
        # 迁移补回来之后，新提的一条换班照常走完全程（不是「一次坏掉，永远 503」）。
        _staff_cookie(client, accounts, phone=PHONE)
        again = client.post(
            "/api/scheduling/me/swaps",
            json={"peer_employee_id": peer, "business_date": "2026-09-25", "note": None},
        )
        assert again.status_code == 200, again.text
        second_id = again.json()["request"]["id"]
        _staff_cookie(client, accounts, phone="13800138001")
        assert client.post(f"/api/scheduling/me/swaps/{second_id}/accept").status_code == 200
        _as_manager(client, admin)
        approved = client.post(f"/api/scheduling/inbox/{second_id}/approve")
        assert approved.status_code == 200, approved.text
        # 批准这条路由也直接回结果本身（`applied_days` 在顶层）。
        assert approved.json()["applied_days"] == ["2026-09-25"]


# ── 班次表的编辑（票 11）───────────────────────────────────────────────────


def _shift_ids(client):
    """管理端的班次清单（默认只出启用的）：`{名字: id}`。"""
    body = client.get("/api/scheduling/shifts").json()
    return {shift["name"]: shift["id"] for shift in body["shifts"]}


def _manage(client):
    """编辑页读的那一条：连停用的全表 + 每条的用量 + 名字上限。"""
    response = client.get("/api/scheduling/shifts/manage")
    assert response.status_code == 200, response.text
    return response.json()


def _past_row(db, employee_id, day, shift_id):
    """手写一行「历史」：展开窗口从今天起，走 API 跑不出过去的日子。

    停用那条验收说的是「**已经写下的**行照旧显示」，所以这里直接落一行 ——
    它跟三个月前展开出来的那行在数据上长得一样（`source='rule'`）。
    """
    async def _insert():
        stamp = FIXED_NOW.isoformat()
        await db._conn.execute(
            """INSERT INTO staff_assignments
                   (employee_id, business_date, shift_id, zone_id, source, created_at, updated_at)
               VALUES (?, ?, ?, NULL, 'rule', ?, ?)""",
            (employee_id, day, shift_id, stamp, stamp),
        )
        await db._conn.commit()

    _run(_insert())


def test_manager_edits_the_shift_table(scheduling_http):
    """验收 1、5：改名、调顺序、加一条、把建错的删掉 —— 都走店长那扇门。"""
    client, _db, _accounts = scheduling_http
    ids = _shift_ids(client)
    day_id, night_id = ids["白班"], ids["夜班"]

    manage = _manage(client)
    assert [(shift["name"], shift["sort_order"], shift["is_active"]) for shift in manage["shifts"]] == [
        ("白班", 10, True),
        ("夜班", 20, True),
    ]
    # 名字的上限跟着响应下去（跟 /roster 的 max_cycle_days 一个路子），前端不写死；
    # `active_count` 让页面把「删除最后一条在用的」按钮灰掉（服务端还会再判一次）。
    assert (manage["max_name"], manage["active_count"]) == (12, 2)
    assert [(shift["people"], shift["days"]) for shift in manage["shifts"]] == [(0, 0), (0, 0)]

    # 加一条：不给顺序就排在最后。
    created = client.post("/api/scheduling/shifts", json={"name": "中班"})
    assert created.status_code == 200, created.text
    middle = created.json()["shift"]
    assert (middle["name"], middle["sort_order"], middle["is_active"]) == ("中班", 30, True)

    # 改名：只动那一行（别处引用的都是 id）。
    renamed = client.put(f"/api/scheduling/shifts/{day_id}", json={"name": "早班"})
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["shift"]["name"] == "早班"
    assert [shift["name"] for shift in _manage(client)["shifts"]] == ["早班", "夜班", "中班"]

    # 调显示顺序：一次给全，重铺成 10、20、30…（`/shifts/order` 得排在 `{shift_id}` 前）。
    ordered = client.put(
        "/api/scheduling/shifts/order", json={"ids": [middle["id"], day_id, night_id]}
    )
    assert ordered.status_code == 200, ordered.text
    assert [(shift["name"], shift["sort_order"]) for shift in ordered.json()["shifts"]] == [
        ("中班", 10),
        ("早班", 20),
        ("夜班", 30),
    ]
    assert [shift["name"] for shift in _manage(client)["shifts"]] == ["中班", "早班", "夜班"]
    # 配规则的下拉读的是只出启用的那一条 —— 顺序跟着变。
    assert [shift["name"] for shift in client.get("/api/scheduling/shifts").json()["shifts"]] == [
        "中班",
        "早班",
        "夜班",
    ]

    # 建错的删得掉（一天班都没排过）。
    removed = client.delete(f"/api/scheduling/shifts/{middle['id']}")
    assert removed.status_code == 200, removed.text
    assert removed.json()["shift"]["name"] == "中班"
    assert [shift["name"] for shift in _manage(client)["shifts"]] == ["早班", "夜班"]


def test_disabling_a_shift_says_how_many_people_are_on_it(scheduling_http):
    """验收 2、3、6：还有人排着它就不给停用（说清人数）；停用不等于抹掉历史；
    停用再启用，之前那些行一个字都没动。"""
    client, db, accounts = scheduling_http
    employee_id = _employee_id(accounts)
    ids = _shift_ids(client)
    day_id, night_id = ids["白班"], ids["夜班"]
    assert (
        client.put(f"/api/scheduling/rules/{employee_id}", json={"cycle": [day_id]}).status_code
        == 200
    )

    manage = {shift["id"]: shift for shift in _manage(client)["shifts"]}
    assert (manage[day_id]["people"], manage[day_id]["days"]) == (1, 90)

    blocked = client.put(f"/api/scheduling/shifts/{day_id}", json={"is_active": False})
    assert blocked.status_code == 400, blocked.text
    assert blocked.json()["detail"] == (
        "还有 1 个人的轮转规则里排着这个班次：先改掉他们的规则，再停用"
    )
    # 被拦下来 = 什么都没做。
    assert _manage(client)["shifts"][0]["is_active"] is True

    # 规则挪到夜班：白班没人上了 —— 这时才给停用。
    assert (
        client.put(f"/api/scheduling/rules/{employee_id}", json={"cycle": [night_id]}).status_code
        == 200
    )
    _past_row(db, employee_id, "2026-09-23", day_id)

    def _white_on_the_23rd():
        """9/23 那天的白班名单（按 id 找那一组：停用的班次排在启用的后面）。"""
        body = client.get("/api/scheduling/day", params={"date": "2026-09-23"}).json()
        group = next(item for item in body["groups"] if item["shift"]["id"] == day_id)
        return [person["name"] for person in group["people"]]

    before = _white_on_the_23rd()
    assert before == [NAME]

    stopped = client.put(f"/api/scheduling/shifts/{day_id}", json={"is_active": False})
    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["shift"]["is_active"] is False
    # 配规则挑不到它了，编辑页里还在（要能给它改名、重新启用）。
    assert [shift["name"] for shift in client.get("/api/scheduling/shifts").json()["shifts"]] == [
        "夜班"
    ]
    assert [shift["name"] for shift in _manage(client)["shifts"]] == ["白班", "夜班"]
    # 历史照旧显示：9/23 那行还是白班（月历上那一格的人数、当天名单里那个人）。
    calendar = client.get("/api/scheduling/calendar", params={"month": "2026-09"}).json()
    assert [shift["name"] for shift in calendar["shifts"]] == ["夜班", "白班"]
    cells = {day["business_date"]: day for day in calendar["days"]}
    assert cells["2026-09-23"]["counts"][str(day_id)] == 1
    assert cells[TODAY]["counts"][str(day_id)] == 0
    assert _white_on_the_23rd() == before

    # 重新启用：那行历史还在，班次表回到原样。
    back = client.put(f"/api/scheduling/shifts/{day_id}", json={"is_active": True})
    assert back.status_code == 200, back.text
    assert back.json()["shift"]["is_active"] is True
    assert _white_on_the_23rd() == before
    assert [shift["name"] for shift in _manage(client)["shifts"]] == ["白班", "夜班"]


def test_shift_errors_are_readable_400s(scheduling_http):
    """每条错都回一句中文：名字空 / 太长 / 重名、顺序对不上、找不到、用过、最后一个。"""
    client, _db, accounts = scheduling_http
    employee_id = _employee_id(accounts)
    ids = _shift_ids(client)
    day_id, night_id = ids["白班"], ids["夜班"]

    # 恰好到上限（12 个字）要收：前端的 `maxlength` 就让它敲得出来。
    boundary = client.post("/api/scheduling/shifts", json={"name": "一二三四五六七八九十一二"})
    assert boundary.status_code == 200, boundary.text
    assert client.delete(f"/api/scheduling/shifts/{boundary.json()['shift']['id']}").status_code == 200

    for payload, expected in (
        ({"name": ""}, "请先给班次起个名字"),
        ({"name": "   "}, "请先给班次起个名字"),
        ({"name": None}, "请先给班次起个名字"),
        ({"name": "早班早班早班早班早班早班早"}, "班次名最多 12 个字：它要出现在月历和当天名单上，短一点"),
        ({"name": "白班"}, "已经有一个同名的班次了：换个名字，或者把那一条改掉"),
        ({"name": " 白班 "}, "已经有一个同名的班次了：换个名字，或者把那一条改掉"),
        # 「休」这一族留给「那天休息」（月历的周期编辑先认班次名、认不出才当休息）。
        ({"name": "休"}, "「休」这个词留给「那天休息」：周期里写它表示不上班，换个名字"),
        ({"name": " 休息 "}, "「休息」这个词留给「那天休息」：周期里写它表示不上班，换个名字"),
    ):
        response = client.post("/api/scheduling/shifts", json=payload)
        assert response.status_code == 400, (payload, response.text)
        assert response.json()["detail"] == expected

    created = client.post("/api/scheduling/shifts", json={"name": "中班"})
    middle = created.json()["shift"]
    # 改名撞现有的名字也是重名。
    clash = client.put(f"/api/scheduling/shifts/{middle['id']}", json={"name": "白班"})
    assert clash.status_code == 400
    assert clash.json()["detail"].startswith("已经有一个同名的班次了")
    # 改名也不许用保留词（同一条闸）。
    reserved = client.put(f"/api/scheduling/shifts/{middle['id']}", json={"name": "休"})
    assert reserved.status_code == 400
    assert reserved.json()["detail"] == "「休」这个词留给「那天休息」：周期里写它表示不上班，换个名字"
    # 顺序对不上（少给、多给、重复、给个没有的）：刷新一下再调，不猜剩下的排哪儿。
    for payload in (
        {"ids": [day_id, night_id]},
        {"ids": [day_id, night_id, middle["id"], 999]},
        {"ids": [day_id, day_id, night_id]},
        {"ids": []},
    ):
        response = client.put("/api/scheduling/shifts/order", json=payload)
        assert response.status_code == 400, (payload, response.text)
        assert response.json()["detail"] == (
            "班次顺序对不上（可能刚有人加过或删过班次）：刷新一下再调"
        )
    # 找不到的那一条：404（跟员工、申请一样是「找不到的那一行」）。
    assert client.put("/api/scheduling/shifts/987654", json={"name": "没有这个班次"}).status_code == 404
    missing = client.delete("/api/scheduling/shifts/987654")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "找不到这个班次：可能已经被删了，刷新看看"

    # 排过班的删不掉：那句话里说清「用过」是什么（排了多少天）。
    assert (
        client.put(f"/api/scheduling/rules/{employee_id}", json={"cycle": [day_id]}).status_code
        == 200
    )
    used = client.delete(f"/api/scheduling/shifts/{day_id}")
    assert used.status_code == 400, used.text
    # 两个理由一起说：排了多少天 + 还有几个人排着它。
    assert used.json()["detail"] == (
        "这个班次已经用过了（已经排过 90 天班，还有 1 个人的轮转里排着它），"
        "删不掉：停用它就行，历史排班照旧显示"
    )
    # 只在别人的轮转里排着、一天班都还没排的，也是「用过」：理由说的是人不是天数。
    assert (
        client.put(f"/api/scheduling/rules/{employee_id}", json={"cycle": [night_id]}).status_code
        == 200
    )
    other = _employee_id(accounts, phone="13800138001", name="李四")
    assert (
        client.put(f"/api/scheduling/rules/{other}", json={"cycle": [night_id]}).status_code == 200
    )
    assert client.delete(f"/api/scheduling/shifts/{night_id}").status_code == 400

    # 最后一个班次不许停、也不许删：不然谁都没班可排。
    # 先把两个人的规则撤掉、把前面建的「中班」删掉 —— 不然先撞上的是「还有人在上」
    # 和「白班还能停」（它们在的时候，夜班确实不是最后一个）。
    for employee in (employee_id, other):
        assert client.delete(f"/api/scheduling/rules/{employee}").status_code == 200
    assert client.delete(f"/api/scheduling/shifts/{middle['id']}").status_code == 200
    assert client.put(f"/api/scheduling/shifts/{day_id}", json={"is_active": False}).status_code == 200
    assert client.delete(f"/api/scheduling/shifts/{day_id}").status_code == 200
    last = client.put(f"/api/scheduling/shifts/{night_id}", json={"is_active": False})
    assert last.status_code == 400, last.text
    assert last.json()["detail"] == "至少得留一个能用的班次：不然谁都没班可排"
    removed = client.delete(f"/api/scheduling/shifts/{night_id}")
    assert removed.status_code == 400
    assert removed.json()["detail"] == "至少得留一个能用的班次：不然谁都没班可排"
    assert [shift["name"] for shift in _manage(client)["shifts"]] == ["夜班"]


def test_deleting_the_only_active_shift_is_refused(scheduling_http):
    """停用一条、再删掉唯一在用的那条也不许：删完一条能用的班次都不剩（谁都没班可排）。

    两道闸得同一个口径 —— 删的那条自己「没人用过」，但它是最后一个在用的。
    """
    client, _db, _accounts = scheduling_http
    ids = _shift_ids(client)
    day_id, night_id = ids["白班"], ids["夜班"]

    assert client.put(f"/api/scheduling/shifts/{night_id}", json={"is_active": False}).status_code == 200
    blocked = client.delete(f"/api/scheduling/shifts/{day_id}")
    assert blocked.status_code == 400, blocked.text
    assert blocked.json()["detail"] == "至少得留一个能用的班次：不然谁都没班可排"
    # 被拦下 = 两条原样都在（一在用、一停用）。
    assert _manage(client)["active_count"] == 1
    assert [(shift["name"], shift["is_active"]) for shift in _manage(client)["shifts"]] == [
        ("白班", True),
        ("夜班", False),
    ]
    # 停用的那条删得掉：删它不影响「还有没有人能排班」。
    assert client.delete(f"/api/scheduling/shifts/{night_id}").status_code == 200
    assert [shift["name"] for shift in _manage(client)["shifts"]] == ["白班"]


def test_a_third_shift_flows_through_calendar_and_staff_card(scheduling_http, monkeypatch):
    """验收 4：加第三个班次之后，月历图例与员工端卡片自动多出一种班别（前端不改代码）。"""
    client, _db, accounts = scheduling_http
    employee_id = _employee_id(accounts)
    day_id = _shift_ids(client)["白班"]
    middle = client.post("/api/scheduling/shifts", json={"name": "中班"}).json()["shift"]
    assert (
        client.put(
            f"/api/scheduling/rules/{employee_id}", json={"cycle": [middle["id"]]}
        ).status_code
        == 200
    )

    calendar = client.get("/api/scheduling/calendar", params={"month": "2026-09"}).json()
    assert [shift["name"] for shift in calendar["shifts"]] == ["白班", "夜班", "中班"]
    cells = {day["business_date"]: day for day in calendar["days"]}
    assert (cells[TODAY]["counts"][str(middle["id"])], cells[TODAY]["counts"][str(day_id)]) == (1, 0)
    # 当天名单：新班别自己一组，人在里面。
    day = client.get("/api/scheduling/day", params={"date": TODAY}).json()
    assert [(group["shift"]["name"], group["count"]) for group in day["groups"] if group["count"]] == [
        ("中班", 1)
    ]

    _wire_staff_accounts(monkeypatch, accounts)
    _staff_cookie(client, accounts)
    me = client.get("/api/scheduling/me")
    assert me.status_code == 200, me.text
    assert me.json()["days"][0]["shift_name"] == "中班"


def test_submitting_a_request_broadcasts_a_scoped_nudge(scheduling_http, monkeypatch):
    """提申请要叫醒**相关的人**，而且只说自己的事（scope 带 employee_id）。

    这条 nudge 是员工侧唯一能知道「有人找我换班 / 店长批了 / 店长改了我的班」的途径。
    scope 里不带 id 就成了全店广播（同事的动作时序全泄出去 —— hub 的 `_staff_owns_scope`
    刚把那条路封上），带错了 id 则谁都收不到、页面永远不刷新。
    """
    client, _db, accounts = scheduling_http
    _admin, (employee_id,), _day_id = _leave_scene(client, accounts, monkeypatch)

    seen = []

    async def _record(topic, scope=None):
        seen.append((topic, scope))

    monkeypatch.setattr(workbench_module.realtime_hub, "broadcast_nudge", _record)

    submitted = client.post(
        "/api/scheduling/me/requests",
        json={"start_date": "2026-09-25"},
    )

    assert submitted.status_code == 200, submitted.text
    assert seen == [
        ("scheduling", {"reason": "leave_submitted", "employee_id": employee_id}),
    ]


def test_my_requests_carries_the_note_limit(scheduling_http, monkeypatch):
    """事由的长度上限随 `/me/requests` 下发（同 `/roster` 的 `max_cycle_days`、
    `/shifts/manage` 的 `max_name`）：前端照它设 `maxlength` 与那句「最多 N 字」，
    不再写死第二份 —— 服务端一改就两边不一致，而这种不一致没人会立刻发现。
    """
    client, _db, accounts = scheduling_http
    _admin, (_employee_id,), _day_id = _leave_scene(client, accounts, monkeypatch)

    body = client.get("/api/scheduling/me/requests")

    assert body.status_code == 200, body.text
    assert body.json()["max_request_note"] == MAX_REQUEST_NOTE


def test_staff_with_schedule_cap_can_manage_the_whole_shop(scheduling_http, monkeypatch):
    """勾了「人事管理」（`schedule`）的员工用员工会话就能改全店排班（2026-10-14 用户裁定）。

    2026-10-31 起考勤表也归这一项，显示名从「排班管理」改成「人事管理」（键名不变）。

    判据只在 `admin_caps` 那一列、每次请求现读：勾上就当场生效，收回就当场 403。
    **`roster`（花名册）是另一个键**：能改排班不等于能看花名册（身份证号与底薪不下发
    员工端，见 `docs/adr/0098`），但排班这一面本身要读 `/roster` 那份「人 + 规则」名单
    —— 那一份只带姓名 / 职位 / 状态 / 规则；手机号按调用方身份投影，员工会话拿不到
    （见 `test_schedule_cap_does_not_leak_colleagues_phone_numbers`）。
    """
    client, _db, accounts = scheduling_http
    employee_id = _employee_id(accounts)
    _wire_staff_accounts(monkeypatch, accounts)
    _staff_cookie(client, accounts)

    # 没勾之前：会话在、权限不在 → 403。
    assert client.get(
        "/api/scheduling/calendar", params={"month": "2026-09"}
    ).status_code == 403
    assert client.put(
        f"/api/scheduling/rules/{employee_id}", json={"cycle": [1]}
    ).status_code == 403

    _run(accounts.set_admin_caps(employee_id, ["schedule"]))

    # 月历、名单、班次表：读得到。
    shifts = client.get("/api/scheduling/shifts").json()["shifts"]
    assert [shift["name"] for shift in shifts] == ["白班", "夜班"]
    day_id = shifts[0]["id"]
    assert client.get("/api/scheduling/roster").status_code == 200
    assert client.get("/api/scheduling/week").status_code == 200

    # 改排班（轮转规则 + 班次表 + 待办队列）：写得进去。
    saved = client.put(f"/api/scheduling/rules/{employee_id}", json={"cycle": [day_id]})
    assert saved.status_code == 200, saved.text
    calendar = client.get("/api/scheduling/calendar", params={"month": "2026-09"}).json()
    cells = {day["business_date"]: day for day in calendar["days"]}
    assert cells[TODAY]["counts"][str(day_id)] == 1
    created = client.post("/api/scheduling/shifts", json={"name": "中班"})
    assert created.status_code == 200, created.text
    assert client.get("/api/scheduling/inbox").status_code == 200

    # 收回能力：下一次请求就 403，规则也不再可写。
    _run(accounts.set_admin_caps(employee_id, []))
    assert client.get(
        "/api/scheduling/calendar", params={"month": "2026-09"}
    ).status_code == 403
    assert client.put(
        f"/api/scheduling/rules/{employee_id}", json={"cycle": [day_id]}
    ).status_code == 403


def test_schedule_cap_does_not_leak_colleagues_phone_numbers(scheduling_http, monkeypatch):
    """「人事管理」能力拿到的是排班需要的名单，**不是全店同事的手机号**。

    `GET /api/scheduling/roster` 挂在 `schedule_edit` 后面，而 2026-10-14 起
    「员工会话 + `schedule`」也进得来 —— 手机号是同事的私人联系方式、排班用不到，
    与 `GET /api/scheduling/me/colleagues`「不给手机号」同一口径（`docs/adr/0098`）。
    管理端花名册页读的是 `/api/hygiene/admin/roster`（那份照旧带手机号），所以投影在
    这条读口上按调用方身份分两档，管理端会话不受影响 —— 这一条把两档都钉住。
    """
    client, _db, accounts = scheduling_http
    admin_session = _admin_cookie(client)  # 夹具已经用管理端账号登录过
    employee_id = _employee_id(accounts)  # 张三
    colleague = _employee_id(accounts, "13800138001", "李四")
    _wire_staff_accounts(monkeypatch, accounts)

    # 没勾能力：这扇门关着（403 —— 会话在、权限不在）。
    _staff_cookie(client, accounts)
    assert client.get("/api/scheduling/roster").status_code == 403

    _run(accounts.set_admin_caps(employee_id, ["schedule"]))
    _staff_cookie(client, accounts)
    resp = client.get("/api/scheduling/roster")
    assert resp.status_code == 200, resp.text
    employees = {row["id"]: row for row in resp.json()["employees"]}
    # 名单本身读得到（要排班），只是不带手机号。
    assert set(employees) == {employee_id, colleague}
    assert all(row.get("name") for row in employees.values())
    assert [row for row in employees.values() if "phone" in row] == []

    # 管理端会话读同一个端点：照旧带手机号（月历面板拿它当姓名缺失时的兜底显示）。
    _as_manager(client, admin_session)
    admin_resp = client.get("/api/scheduling/roster")
    assert admin_resp.status_code == 200, admin_resp.text
    assert all(row.get("phone") for row in admin_resp.json()["employees"])


def test_own_leave_cannot_be_approved_by_its_owner(scheduling_http, monkeypatch):
    """自己的假自己批不了（2026-11-02 请假审批全链路审查的发现 1）。

    店里不止一个能批假的人（勾了「人事管理」的员工 + 管理后台），所以「谁批的」不能瞎猜：
    申请人自己那条在待办里**照样列出来**（不然会以为没提上来），但按钮不给、接口也拦。
    管理后台（没有员工身份，`decided_by` 是 NULL）照常能批 —— 这道闸不该让店长永远请不了假。
    """
    client, _db, accounts = scheduling_http
    admin, (leaver,), _day_id = _leave_scene(client, accounts, monkeypatch)

    request_id = client.post(
        "/api/scheduling/me/requests", json={"start_date": "2026-09-25", "note": "家里有事"}
    ).json()["request"]["id"]

    # 申请人自己勾上「人事管理」：待办进得去，自己那条标成 is_own。
    _run(accounts.set_admin_caps(leaver, ["schedule"]))
    _staff_cookie(client, accounts)
    inbox = client.get("/api/scheduling/inbox")
    assert inbox.status_code == 200, inbox.text
    assert len(inbox.json()["requests"]) == 1
    assert inbox.json()["requests"][0]["is_own"] is True

    own = client.post(f"/api/scheduling/inbox/{request_id}/approve")
    assert own.status_code == 400
    assert own.json()["detail"] == (
        "这是你自己的申请：请另一位开了「人事管理」的人批，或到电脑上的管理后台批"
    )
    # 驳回也一样：自批自驳都是「自己给自己判」。
    own_reject = client.post(f"/api/scheduling/inbox/{request_id}/reject", json={"reason": "不批"})
    assert own_reject.status_code == 400
    assert own_reject.json()["detail"] == (
        "这是你自己的申请：请另一位开了「人事管理」的人批，或到电脑上的管理后台批"
    )
    # 拦下来之后那条还停在待批，没有半截写入。
    statuses = [row["status"] for row in client.get("/api/scheduling/me/requests").json()["requests"]]
    assert statuses == ["pending_manager"]

    # 管理后台照常能批：没有员工身份，decided_by 记 NULL。
    _as_manager(client, admin)
    ok = client.post(f"/api/scheduling/inbox/{request_id}/approve")
    assert ok.status_code == 200, ok.text
    assert ok.json()["status"] == "approved"
    assert ok.json()["decided_by"] is None


def test_decisions_record_who_decided_and_why(scheduling_http, monkeypatch):
    """0044：批 / 驳都记下是谁做的，驳回还记下那句原因（2026-11-02 审查的发现 3 / 4）。

    判据在数据面（`decided_by` / `decision_note`）与员工端的读口（`my_requests` 带回
    `decided_by_name`）。管理后台没有员工身份 → `decided_by` 是 NULL，这时**不编一个
    名字出来**（0044 之前的历史行也长这样）。
    """
    client, _db, accounts = scheduling_http
    admin, (leaver, decider), _day_id = _leave_scene(
        client, accounts, monkeypatch, people=((PHONE, NAME), ("13800138001", "李四"))
    )

    # 张三提两条假：一条要被驳回（带原因），一条要被批准。
    for day in ("2026-09-29", "2026-09-30"):
        client.post("/api/scheduling/me/requests", json={"start_date": day})
    rows = client.get("/api/scheduling/me/requests").json()["requests"]
    by_day = {row["start_date"]: row["id"] for row in rows}

    # 管理后台驳 9/29：原因要留住，审批人记 NULL。
    _as_manager(client, admin)
    rejected = client.post(
        f"/api/scheduling/inbox/{by_day['2026-09-29']}/reject",
        json={"reason": "那天早上有两桌预订，人手不够"},
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["decision_note"] == "那天早上有两桌预订，人手不够"
    assert rejected.json()["decided_by"] is None

    # 李四（勾了人事管理的员工）批 9/30：员工会话的 id 记进 decided_by。
    _run(accounts.set_admin_caps(decider, ["schedule"]))
    _staff_cookie(client, accounts, phone="13800138001")
    approved = client.post(f"/api/scheduling/inbox/{by_day['2026-09-30']}/approve")
    assert approved.status_code == 200, approved.text
    assert approved.json()["decided_by"] == decider

    # 申请人自己读回来：驳回那句原因 + 谁批的都看得到。
    _staff_cookie(client, accounts)
    mine = {
        row["start_date"]: row
        for row in client.get("/api/scheduling/me/requests").json()["requests"]
    }
    assert mine["2026-09-29"]["decision_note"] == "那天早上有两桌预订，人手不够"
    assert mine["2026-09-29"]["decided_by_name"] is None
    assert mine["2026-09-30"]["decided_by"] == decider
    assert mine["2026-09-30"]["decided_by_name"] == "李四"


def test_reject_reason_is_optional_and_bounded(scheduling_http, monkeypatch):
    """驳回理由选填：不写照样驳得掉；太长按 400 拦（不悄悄截断，员工会看到半句话）。"""
    client, _db, accounts = scheduling_http
    admin, _ids, _day_id = _leave_scene(client, accounts, monkeypatch)

    request_id = client.post(
        "/api/scheduling/me/requests", json={"start_date": "2026-09-25"}
    ).json()["request"]["id"]

    _as_manager(client, admin)
    too_long = client.post(
        f"/api/scheduling/inbox/{request_id}/reject", json={"reason": "太" * 51}
    )
    assert too_long.status_code == 400
    assert too_long.json()["detail"] == "驳回理由最多 50 个字：请缩短一点"
    # 长度那句没拦住的话，状态也不该被提前改掉。
    _staff_cookie(client, accounts)
    assert [
        row["status"] for row in client.get("/api/scheduling/me/requests").json()["requests"]
    ] == ["pending_manager"]
    _as_manager(client, admin)

    bare = client.post(f"/api/scheduling/inbox/{request_id}/reject")
    assert bare.status_code == 200, bare.text
    assert bare.json()["decision_note"] is None


def test_the_same_day_cannot_be_requested_twice(scheduling_http, monkeypatch):
    """同一天不重复提（2026-11-02 用户要求）。

    判据是**那一天**，不是「开始日期相同」：一条 9/25–9/26 的假再提 9/26 也算重。
    在等批的与已经批下来的都算占着；驳回 / 撤回的不算 —— 那两条不挡，否则被驳一次
    就永远请不了那一天。
    """
    client, _db, accounts = scheduling_http
    admin, (leaver, other), _day_id = _leave_scene(
        client, accounts, monkeypatch, people=((PHONE, NAME), ("13800138001", "李四"))
    )
    _skip_lead_time_rule(monkeypatch)

    _staff_cookie(client, accounts)
    first = client.post("/api/scheduling/me/requests", json={"start_date": "2026-09-25"})
    assert first.status_code == 200, first.text

    # 1) 同一天再来一条：拒绝，并且点名是哪一天重了。
    again = client.post("/api/scheduling/me/requests", json={"start_date": "2026-09-25"})
    assert again.status_code == 400, again.text
    assert again.headers["X-Error-Code"] == "leave_already_requested"
    assert "2026-09-25" in again.json()["detail"]
    assert "已经有你的请假在办了" in again.json()["detail"]

    # 2) 跨日重叠同样算重：另一条 9/24–9/26 与 9/25 相撞。
    overlap = client.post(
        "/api/scheduling/me/requests", json={"start_date": "2026-09-24", "end_date": "2026-09-26"}
    )
    assert overlap.status_code == 400, overlap.text
    assert "2026-09-25" in overlap.json()["detail"]
    # 只有相撞的那天被点名，没撞的 9/24 不出现（文案只说真重了的那几天）。
    assert "2026-09-24" not in overlap.json()["detail"]

    # 3) 别人同一天照样能提：重复只按本人算。
    _staff_cookie(client, accounts, phone="13800138001")
    others = client.post("/api/scheduling/me/requests", json={"start_date": "2026-09-25"})
    assert others.status_code == 200, others.text

    # 4) 批下来之后仍然占着那天。
    _as_manager(client, admin)
    approved = client.post(f"/api/scheduling/inbox/{first.json()['request']['id']}/approve")
    assert approved.status_code == 200, approved.text
    _staff_cookie(client, accounts)
    after_approve = client.post("/api/scheduling/me/requests", json={"start_date": "2026-09-25"})
    assert after_approve.status_code == 400, after_approve.text
    assert after_approve.headers["X-Error-Code"] == "leave_already_requested"


def test_a_rejected_leave_frees_that_day_again(scheduling_http, monkeypatch):
    """被驳回 / 自己撤回的那天可以重新提 —— 「已经有你的请假在办了」说的只是还没了结的。"""
    client, _db, accounts = scheduling_http
    admin, _ids, _day_id = _leave_scene(client, accounts, monkeypatch)
    _skip_lead_time_rule(monkeypatch)

    _staff_cookie(client, accounts)
    request_id = client.post(
        "/api/scheduling/me/requests", json={"start_date": "2026-09-25"}
    ).json()["request"]["id"]

    _as_manager(client, admin)
    assert client.post(f"/api/scheduling/inbox/{request_id}/reject").status_code == 200

    _staff_cookie(client, accounts)
    again = client.post("/api/scheduling/me/requests", json={"start_date": "2026-09-25"})
    assert again.status_code == 200, again.text

    # 撤回也一样放开：撤回自己那条之后又能提。
    second = again.json()["request"]["id"]
    assert client.delete(f"/api/scheduling/me/requests/{second}").status_code == 200
    third = client.post("/api/scheduling/me/requests", json={"start_date": "2026-09-25"})
    assert third.status_code == 200, third.text


# ── 审批结果也进群（2026-11-02）──────────────────────────────────────────────
#
# 提交那次的通知测在 `test_submitting_a_leave_also_tells_the_work_group`；这里测
# **批与驳**：勾了「请假申请」订阅的群，批完 / 驳完也该知道结果 —— 不然群里只有
# 「张三请了假」，没有下文，店长以为还挂着。文案在
# `tests/test_wecom_request_notice.py` 里各测各的，这里只看接线有没有断。


def test_approving_a_leave_also_tells_the_work_group(scheduling_http, monkeypatch):
    client, _db, accounts = scheduling_http
    admin, _ids, _day_id = _leave_scene(client, accounts, monkeypatch)

    request_id = client.post(
        "/api/scheduling/me/requests", json={"start_date": "2026-09-25"}
    ).json()["request"]["id"]

    calls = []

    async def _record(db, request, *, approved, employee_name="", note="", **kwargs):
        calls.append({"request": request, "approved": approved, "note": note})

    monkeypatch.setattr(scheduling_module, "notify_leave_decision", _record)

    _as_manager(client, admin)
    approved = client.post(f"/api/scheduling/inbox/{request_id}/approve")

    assert approved.status_code == 200, approved.text
    (call,) = calls
    assert call["approved"] is True
    # 群里要能对上「批的是谁的哪一条」：名字与申请 id 都得是这一条的。
    assert call["request"]["id"] == request_id
    assert call["request"]["employee_name"] == NAME
    assert call["request"]["kind"] == "leave"


def test_rejecting_a_leave_carries_the_reason_to_the_group(scheduling_http, monkeypatch):
    """驳回要带店长写的那句原因 —— 群里只说「没批」，员工只能来问人。"""
    client, _db, accounts = scheduling_http
    admin, _ids, _day_id = _leave_scene(client, accounts, monkeypatch)

    request_id = client.post(
        "/api/scheduling/me/requests", json={"start_date": "2026-09-25"}
    ).json()["request"]["id"]

    calls = []

    async def _record(db, request, *, approved, employee_name="", note="", **kwargs):
        calls.append({"request": request, "approved": approved, "note": note})

    monkeypatch.setattr(scheduling_module, "notify_leave_decision", _record)

    _as_manager(client, admin)
    rejected = client.post(
        f"/api/scheduling/inbox/{request_id}/reject", json={"reason": "这周人手不够"}
    )

    assert rejected.status_code == 200, rejected.text
    (call,) = calls
    assert call["approved"] is False
    assert call["note"] == "这周人手不够"
    assert call["request"]["id"] == request_id


def test_approving_a_swap_does_not_speak_as_a_leave(scheduling_http, monkeypatch):
    """换班批了不是「请假被批」：群通知只发请假那一条，换班不能借这条文案出门。"""
    client, _db, accounts = scheduling_http
    admin, ids, _day_id = _leave_scene(
        client, accounts, monkeypatch, people=((PHONE, NAME), ("13800138001", "李四"))
    )
    leaver, peer = ids

    # 员工 A 指 B 换他那天的班；B 点头之后才进店长待办。
    request_id = client.post(
        "/api/scheduling/me/swaps",
        json={"business_date": "2026-09-25", "peer_employee_id": peer},
    ).json()["request"]["id"]
    _staff_cookie(client, accounts, phone="13800138001")
    assert client.post(f"/api/scheduling/me/swaps/{request_id}/accept").status_code == 200

    calls = []

    async def _record(db, request, *, approved, employee_name="", note="", **kwargs):
        calls.append(request)

    monkeypatch.setattr(scheduling_module, "notify_leave_decision", _record)

    _as_manager(client, admin)
    approved = client.post(f"/api/scheduling/inbox/{request_id}/approve")

    assert approved.status_code == 200, approved.text
    assert approved.json()["kind"] == "swap"
    assert calls == []


# ── 票 06：29 条路由接到工作台边界的动作门 ────────────────────────────────
#
# 这一组只问两件事：**哪一扇门**（401 / 403 的文案与头）与**进去之后还是不是原来
# 那条业务路径**（状态码与既有错误码不变）。管理面 19 条逐条过四个身份（管理员 /
# 有「人事管理」的员工 / 无该能力的员工 / 匿名）；`/me` 那 10 条没有能力这一维，
# 过员工 / 管理端 / 匿名三个身份。

SCHEDULE_EDIT_DENIED = (
    "只有开了「人事管理」权限的人能改排班与考勤：请找超级管理员在花名册里开通"
)


def _management_calls(client, employee_id, counter):
    """19 条管理面各一条「同一身份连跑两遍也不撞」的请求。

    路径与身体都是**发出去之前才现取**（lazy）：加 / 删班次那两条要独一无二的
    名字，删掉的那条得是刚建出来的 —— 管理员与有能力的员工各跑一遍时，第二遍
    不会撞名字、也不会删到还在用的班次。
    """

    def shift_id():
        return client.get("/api/scheduling/shifts").json()["shifts"][0]["id"]

    def fresh_name():
        counter[0] += 1
        return f"矩阵班次{counter[0]}"

    def disposable_shift():
        created = client.post("/api/scheduling/shifts", json={"name": fresh_name()})
        assert created.status_code == 200, created.text
        return created.json()["shift"]["id"]

    def all_ids():
        body = client.get("/api/scheduling/shifts/manage").json()
        return [shift["id"] for shift in body["shifts"]]

    return [
        ("GET", lambda: "/api/scheduling/shifts", None, 200),
        ("GET", lambda: "/api/scheduling/shifts/manage", None, 200),
        ("POST", lambda: "/api/scheduling/shifts", lambda: {"name": fresh_name()}, 200),
        ("PUT", lambda: "/api/scheduling/shifts/order", lambda: {"ids": all_ids()}, 200),
        (
            "PUT",
            lambda: f"/api/scheduling/shifts/{shift_id()}",
            lambda: {"is_active": True},
            200,
        ),
        ("DELETE", lambda: f"/api/scheduling/shifts/{disposable_shift()}", None, 200),
        ("GET", lambda: "/api/scheduling/calendar?month=2026-09", None, 200),
        ("GET", lambda: "/api/scheduling/day?date=2026-09-24", None, 200),
        ("GET", lambda: "/api/scheduling/week", None, 200),
        ("GET", lambda: "/api/scheduling/roster", None, 200),
        (
            "PUT",
            lambda: f"/api/scheduling/zone-defaults/{employee_id}",
            lambda: {"shift_id": shift_id(), "zone_id": None},
            200,
        ),
        (
            "PUT",
            lambda: f"/api/scheduling/rules/{employee_id}",
            lambda: {"cycle": [shift_id()]},
            200,
        ),
        ("DELETE", lambda: f"/api/scheduling/rules/{employee_id}", None, 200),
        (
            "POST",
            lambda: "/api/scheduling/overrides/batch",
            lambda: {"action": "rest", "items": []},
            200,
        ),
        (
            "PUT",
            lambda: f"/api/scheduling/overrides/{employee_id}/2026-09-26",
            lambda: {"is_rest": True},
            200,
        ),
        (
            "DELETE",
            lambda: f"/api/scheduling/overrides/{employee_id}/2026-09-26",
            None,
            200,
        ),
        ("GET", lambda: "/api/scheduling/inbox", None, 200),
        ("POST", lambda: "/api/scheduling/inbox/999999/approve", None, 404),
        ("POST", lambda: "/api/scheduling/inbox/999999/reject", None, 404),
        # 周表页的手动推送三条：预览 / 推送 / 最近一次。没有订阅时「推送」是 400
        # （要说没发出去），其余两条照常 200。
        (
            "GET",
            lambda: "/api/scheduling/weekly-schedule/push-preview?week_start=2026-09-24",
            None,
            200,
        ),
        (
            "POST",
            lambda: "/api/scheduling/weekly-schedule/push",
            lambda: {"week_start": "2026-09-24"},
            400,
        ),
        ("GET", lambda: "/api/scheduling/weekly-schedule/last-push", None, 200),
    ]


def _refused_management_calls():
    """同一批 19 条的静态形状：被门拒的时候 handler 一步都不跑，身体是什么不重要。"""
    return [
        ("GET", "/api/scheduling/shifts", None),
        ("GET", "/api/scheduling/shifts/manage", None),
        ("POST", "/api/scheduling/shifts", {"name": "矩阵班次"}),
        ("PUT", "/api/scheduling/shifts/order", {"ids": []}),
        ("PUT", "/api/scheduling/shifts/1", {"is_active": True}),
        ("DELETE", "/api/scheduling/shifts/1", None),
        ("GET", "/api/scheduling/calendar?month=2026-09", None),
        ("GET", "/api/scheduling/day?date=2026-09-24", None),
        ("GET", "/api/scheduling/week", None),
        ("GET", "/api/scheduling/roster", None),
        ("PUT", "/api/scheduling/zone-defaults/1", {"shift_id": 1, "zone_id": None}),
        ("PUT", "/api/scheduling/rules/1", {"cycle": [1]}),
        ("DELETE", "/api/scheduling/rules/1", None),
        ("POST", "/api/scheduling/overrides/batch", {"action": "rest", "items": []}),
        ("PUT", "/api/scheduling/overrides/1/2026-09-26", {"is_rest": True}),
        ("DELETE", "/api/scheduling/overrides/1/2026-09-26", None),
        ("GET", "/api/scheduling/inbox", None),
        ("POST", "/api/scheduling/inbox/1/approve", None),
        ("POST", "/api/scheduling/inbox/1/reject", None),
        ("GET", "/api/scheduling/weekly-schedule/push-preview?week_start=2026-09-24", None),
        ("POST", "/api/scheduling/weekly-schedule/push", {"week_start": "2026-09-24"}),
        ("GET", "/api/scheduling/weekly-schedule/last-push", None),
    ]


def test_every_management_route_is_behind_the_schedule_edit_action(
    scheduling_http, monkeypatch
):
    """管理面 22 条 = 一个动作门：admin 放行、员工看「人事管理」能力，匿名 401。

    放行的两个身份还要照旧拿到业务响应（200 / `unknown_request` 404）—— 门换了，
    门后面那条路没换。被拒的 403 带 `capability_required`、401 是裸的，文案逐字。
    """
    client, _db, accounts = scheduling_http
    employee_id = _employee_id(accounts)
    _wire_staff_accounts(monkeypatch, accounts)
    admin = _admin_cookie(client)
    counter = [0]

    allowed = _management_calls(client, employee_id, counter)
    assert len(allowed) == 22
    for method, path, body, expected in allowed:
        response = client.request(method, path(), json=body() if body else None)
        assert response.status_code == expected, (method, path(), response.text)
        if expected == 404:
            assert response.json()["detail"] == "这条申请不存在：可能已经被撤回，刷新看看"
            assert response.headers["x-error-code"] == "unknown_request"

    # 员工会话 + 「人事管理」：同一批请求照旧跑通（不是只放行读）。
    _run(accounts.set_admin_caps(employee_id, ["schedule"]))
    _staff_cookie(client, accounts)
    for method, path, body, expected in allowed:
        response = client.request(method, path(), json=body() if body else None)
        assert response.status_code == expected, (method, path(), response.text)

    refused = _refused_management_calls()
    assert len(refused) == 22

    # 员工会话在、能力不在：每一条都 403，文案逐字，头是能力门那一枚。
    _run(accounts.set_admin_caps(employee_id, []))
    _staff_cookie(client, accounts)
    for method, path, body in refused:
        response = client.request(method, path, json=body)
        assert response.status_code == 403, (method, path, response.text)
        assert response.json()["detail"] == SCHEDULE_EDIT_DENIED
        assert response.headers["x-error-code"] == "capability_required"

    # 匿名：401「未授权」，带的是 401 的 body，不是一个能力错误码。
    _as_manager(client, admin)
    client.cookies.clear()
    for method, path, body in refused:
        response = client.request(method, path, json=body)
        assert response.status_code == 401, (method, path, response.text)
        assert response.json()["detail"] == "未授权"
        assert "x-error-code" not in response.headers


def _refused_staff_calls():
    """`/me` 10 条的静态形状（被拒时 handler 不跑，路径里的 id 用占位）。"""
    return [
        ("GET", "/api/scheduling/me", None),
        ("GET", "/api/scheduling/me/month", None),
        ("GET", "/api/scheduling/me/day?date=2026-09-24", None),
        ("GET", "/api/scheduling/me/requests", None),
        ("GET", "/api/scheduling/me/colleagues", None),
        ("POST", "/api/scheduling/me/requests", {"start_date": "2026-09-28"}),
        ("DELETE", "/api/scheduling/me/requests/1", None),
        (
            "POST",
            "/api/scheduling/me/swaps",
            {"peer_employee_id": 1, "business_date": "2026-09-26"},
        ),
        ("POST", "/api/scheduling/me/swaps/1/accept", None),
        ("POST", "/api/scheduling/me/swaps/1/reject", None),
    ]


def test_every_staff_route_is_behind_the_staff_door(scheduling_http, monkeypatch):
    """`/me` 10 条只认员工 cookie：管理端会话与匿名都是 401「需要员工登录」。"""
    client, db, accounts = scheduling_http
    me = _employee_id(accounts)
    peer = _employee_id(accounts, phone="13800138001", name="李四")
    _wire_staff_accounts(monkeypatch, accounts)
    admin = _admin_cookie(client)

    store = SchedulingStore(db)
    ids = _shift_ids(client)
    _run(store.set_rule(me, [ids["白班"]]))
    _run(store.set_rule(peer, [ids["白班"]]))
    accept_id = _run(store.submit_swap(peer, me, TODAY))["id"]
    reject_id = _run(store.submit_swap(peer, me, "2026-09-25"))["id"]

    refused = _refused_staff_calls()
    assert len(refused) == 10
    for method, path, body in refused:
        _as_manager(client, admin)
        response = client.request(method, path, json=body)
        assert response.status_code == 401, (method, path, response.text)
        assert response.json()["detail"] == "需要员工登录"
        assert "x-error-code" not in response.headers

        client.cookies.clear()
        response = client.request(method, path, json=body)
        assert response.status_code == 401, (method, path, response.text)
        assert response.json()["detail"] == "需要员工登录"
        assert "x-error-code" not in response.headers

    # 员工自己：10 条照旧走通（提交请假 / 提交换班 / 回应换班都要真的写进去）。
    _staff_cookie(client, accounts)
    assert client.get("/api/scheduling/me").json()["employee"]["id"] == me
    assert client.get("/api/scheduling/me/month").status_code == 200
    assert client.get("/api/scheduling/me/day", params={"date": TODAY}).status_code == 200
    assert client.get("/api/scheduling/me/requests").status_code == 200
    assert client.get("/api/scheduling/me/colleagues").status_code == 200

    leave = client.post("/api/scheduling/me/requests", json={"start_date": "2026-09-28"})
    assert leave.status_code == 200, leave.text
    request_id = leave.json()["request"]["id"]
    assert client.delete(f"/api/scheduling/me/requests/{request_id}").status_code == 200

    swap = client.post(
        "/api/scheduling/me/swaps",
        json={"peer_employee_id": peer, "business_date": "2026-09-26"},
    )
    assert swap.status_code == 200, swap.text
    assert client.post(f"/api/scheduling/me/swaps/{accept_id}/accept").status_code == 200
    assert client.post(f"/api/scheduling/me/swaps/{reject_id}/reject").status_code == 200


def test_the_week_pages_last_push_only_shows_the_employees_own_push(
    scheduling_http, monkeypatch
):
    """周表页那行「最近一次」按人分：员工只看自己推的，店长看全部。

    只取「最近一条手动推送」的话，同事推过之后员工那行会显示同事的名字与结果 ——
    既不是他要的信息，也把别人的动作时序漏给了他（与卫生 / 排班 nudge 的 scope
    过滤同一个理由）。
    """
    import json

    client, db, accounts = scheduling_http
    employee_id = _employee_id(accounts)
    _run(accounts.set_admin_caps(employee_id, ["schedule"]))
    _wire_staff_accounts(monkeypatch, accounts)
    admin = _admin_cookie(client)

    channel_id = _run(db.wecom_webhook_create({
        "name": "门店群",
        "webhook_url_encrypted": "encrypted",
        "webhook_url_masked": "***",
    }))
    assert channel_id

    def enqueue(reference, created_at, operator_id, operator_name, week_start):
        params = json.dumps({
            "week_start": week_start,
            "title": "本周排班",
            "operator_name": operator_name,
            "operator_kind": "staff" if operator_id else "admin",
            "operator_employee_id": operator_id,
            "manual": True,
        })
        _run(db.wecom_outbox_enqueue({
            "topic_id": "weekly_schedule",
            "params_json": params,
            "target_channel_id": channel_id,
            "content_summary": "手动推送 · " + operator_name,
            "idempotency_key": "weekly_schedule:" + reference + ":" + str(channel_id),
            "scheduled_at": created_at,
            "created_at": created_at,
        }))

    enqueue("own-ref", "2026-09-24T09:00:00+08:00", employee_id, "张三", "2026-09-21")
    enqueue("peer-ref", "2026-09-24T10:00:00+08:00", 999999, "李四", "2026-09-28")

    _staff_cookie(client, accounts)
    own = client.get("/api/scheduling/weekly-schedule/last-push").json()["last"]
    assert own["operator_name"] == "张三"
    assert own["week_start"] == "2026-09-21"

    _as_manager(client, admin)
    everyone = client.get("/api/scheduling/weekly-schedule/last-push").json()["last"]
    assert everyone["operator_name"] == "李四"
    assert everyone["week_start"] == "2026-09-28"
