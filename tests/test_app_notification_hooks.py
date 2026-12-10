#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""票 03 的接入点：谁该收到站内通知（ADR 0173）。

notify() 本身（去重、分页、越权）已由 tests/test_app_notifications.py 按住；这里只钉
两处**收件人解析**，它们都是「照排班上游算出来的人」，算错了不会报错，只会：

- 卫生整改单：漏掉当天在这个区当班的人（单子开着没人知道），或者把开单人自己再叫一次；
- 加班裁决：批了 / 驳了却没落到员工收件箱（他只能来问人）。

两条链路都跳过 HTTP：_notify_zone_fix 与 _notify_entry_decision 是端点调用的那一段，
HTTP 层在本轮之前已有自己的用例，这里要钉的是 SQL 判据与文案。

**写种子必须在一个协程里做完**：PgConnection 的串行锁按 asyncio 任务记持有者，
而每次 run_until_complete 都是一个新任务——跨多次调用的事务会被当成「持有者已结束」
强制接管并回滚（票 03 踩过：插进去的行立刻查不到，且没有任何报错）。
"""

import asyncio
from datetime import datetime
from pathlib import Path

import api.overtime as overtime_module
from config import settings
from database import CHINA_TZ, DatabaseManager
from services.app_runtime import AppRuntime, set_runtime
from services.hygiene.accounts import hygiene_business_date
from services.hygiene.captures import FileCaptureStore
from services.hygiene.work import HygieneWork

NOW = datetime.now(CHINA_TZ)
DAY = hygiene_business_date(NOW)

OPENER_ID = 31
MATE_ID = 32
NO_SHIFT_ID = 33
OTHER_ZONE_ID = 34

_LOOP = None


def _run(coro):
    """固定一个事件循环跑到底，避免 pytest 插件换循环导致连接重连。"""
    global _LOOP
    if _LOOP is None or _LOOP.is_closed():
        _LOOP = asyncio.new_event_loop()
        asyncio.set_event_loop(_LOOP)
    return _LOOP.run_until_complete(coro)


def _rows(conn, sql, params=()):
    cur = _run(conn.execute(sql, params))
    return _run(cur.fetchall())


async def _seed_async(db):
    conn = db.table("hygiene_employees").conn
    ids = (OPENER_ID, MATE_ID, NO_SHIFT_ID, OTHER_ZONE_ID)
    for employee_id in ids:
        await conn.execute("DELETE FROM staff_assignments WHERE employee_id = ?", (employee_id,))
        await conn.execute("DELETE FROM hygiene_employees WHERE id = ?", (employee_id,))
    await conn.execute("DELETE FROM hygiene_zones WHERE id IN (901, 902)")
    await conn.execute("DELETE FROM app_notifications")
    now_iso = NOW.isoformat()
    for employee_id, name in zip(ids, ("开单人", "同区同事", "同区没排班", "别的区")):
        await conn.execute(
            """INSERT INTO hygiene_employees
                   (id, phone, name, password_hash, permission, approved, created_at, updated_at)
               VALUES (?, ?, ?, '', '普通员工', 1, ?, ?)""",
            (employee_id, f"138000000{employee_id}", name, now_iso, now_iso),
        )
    for zone_id, name in ((901, "炒锅区"), (902, "凉菜区")):
        await conn.execute(
            """INSERT INTO hygiene_zones (id, name, created_at, updated_at)
               VALUES (?, ?, ?, ?)""",
            (zone_id, name, now_iso, now_iso),
        )
    # 排班上游：开单人与同事都在 901 当班；同区没排班的人 shift_id 为空（那天休息）；
    # 第四个人在 902 当班 —— 他不该收到 901 的整改单。
    for employee_id, zone_id, shift_id in (
        (OPENER_ID, 901, 1),
        (MATE_ID, 901, 1),
        (NO_SHIFT_ID, 901, None),
        (OTHER_ZONE_ID, 902, 1),
    ):
        await conn.execute(
            """INSERT INTO staff_assignments
                   (employee_id, business_date, shift_id, zone_id, source, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'manual', ?, ?)""",
            (employee_id, DAY, shift_id, zone_id, now_iso, now_iso),
        )
    await conn.commit()


def _seed(db, tmp_path):
    _run(_seed_async(db))
    return HygieneWork(
        db,
        captures=FileCaptureStore(Path(tmp_path) / "hygiene-captures"),
        now=lambda: NOW,
    )


def _notifications(db):
    return [
        dict(row)
        for row in _rows(
            db.table("hygiene_employees").conn,
            "SELECT id, employee_id, kind, title, body, payload, dedupe_key"
            " FROM app_notifications ORDER BY id",
        )
    ]


def _with_database(tmp_path, body):
    old = settings.DATABASE_DIR
    settings.DATABASE_DIR = str(tmp_path)
    db = DatabaseManager()
    assert _run(db.connect()) is not False
    set_runtime(AppRuntime(db=db))
    try:
        body(db)
    finally:
        set_runtime(None)
        _run(db.close())
        settings.DATABASE_DIR = old


def test_zone_fix_notifies_on_duty_members_but_not_the_opener(tmp_path):
    """收件人 = 那天在这个区、有班次的人；开单人自己不再提醒一次。"""

    def body(db):
        work = _seed(db, tmp_path)
        _run(
            work._notify_zone_fix(
                zone_id=901,
                zone_name="炒锅区",
                ticket_id=77,
                body_text="案板发霉了",
                duration_seconds=1800,
                opener_id=OPENER_ID,
            )
        )
        rows = _notifications(db)
        assert [row["employee_id"] for row in rows] == [MATE_ID], rows
        row = rows[0]
        assert row["kind"] == "hygiene_fix"
        assert row["title"] == "炒锅区有卫生整改单"
        assert "30 分钟内整改：案板发霉了" in row["body"]
        assert '"/workbench/staff/clean"' in str(row["payload"])
        assert row["dedupe_key"] == "hygiene_fix:77"

    _with_database(tmp_path, body)


def test_zone_fix_is_silent_when_nobody_is_on_duty(tmp_path):
    """区里今天没人排班：不插行、也不报错（整改单本身照常开着）。"""

    def body(db):
        work = _seed(db, tmp_path)
        _run(
            work._notify_zone_fix(
                zone_id=903,
                zone_name="空区",
                ticket_id=78,
                body_text="没人管",
                duration_seconds=600,
                opener_id=None,
            )
        )
        assert _notifications(db) == []

    _with_database(tmp_path, body)


def test_overtime_entry_decision_lands_in_the_inbox(tmp_path):
    """批了与驳了各一条；同一条重复调用被去重键挡住；驳回理由进正文。"""

    def body(db):
        _seed(db, tmp_path)
        entry = {
            "id": 501,
            "employee_id": MATE_ID,
            "entry_date": "2026-12-05",
            "half_hours": 3,
            "hours": 1.5,
        }
        _run(overtime_module._notify_entry_decision(entry, approved=True))
        _run(overtime_module._notify_entry_decision(entry, approved=True))
        rows = _notifications(db)
        assert len(rows) == 1, rows
        assert rows[0]["employee_id"] == MATE_ID
        assert rows[0]["kind"] == "overtime_decided"
        assert rows[0]["title"] == "加班登记批了"
        assert "2026-12-05 的 1.5 小时加班已批准" in rows[0]["body"]

        rejected = dict(entry, id=502)
        _run(
            overtime_module._notify_entry_decision(
                rejected, approved=False, reason="那天没加班"
            )
        )
        rows = _notifications(db)
        assert len(rows) == 2, rows
        assert rows[1]["title"] == "加班登记被驳回"
        assert rows[1]["body"] == "2026-12-05 的加班没批：那天没加班"
        assert rows[1]["dedupe_key"] == "overtime:502:rejected"

    _with_database(tmp_path, body)


def test_overtime_makeup_decision_says_makeup_not_overtime(tmp_path):
    """负时长是补钟：文案不能把「补钟」写成「加班」（员工看的是这个区别）。"""

    def body(db):
        _seed(db, tmp_path)
        entry = {
            "id": 601,
            "employee_id": MATE_ID,
            "entry_date": "2026-12-04",
            "half_hours": -2,
            "hours": -1.0,
        }
        _run(overtime_module._notify_entry_decision(entry, approved=True))
        rows = _notifications(db)
        assert rows[0]["title"] == "补钟登记批了"
        assert "补钟已批准" in rows[0]["body"]

    _with_database(tmp_path, body)
