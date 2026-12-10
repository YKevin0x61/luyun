#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""App 店长「发布排班」（票 14）：站内通知去重、只发给本周有班的人。

企业微信推周表是另一条链路（`/weekly-schedule/push`），这里不碰。
"""

import asyncio

import pytest

from tests.test_scheduling_api import (  # noqa: F401  fixture
    FIXED_NOW,
    TODAY,
    _employee_id,
    _run,
    scheduling_http,
)


def _notification_rows(db, employee_id):
    async def _read():
        cursor = await db._conn.execute(
            "SELECT kind, title, body, dedupe_key FROM app_notifications"
            " WHERE employee_id = ? AND kind = 'schedule_published' ORDER BY id",
            (employee_id,),
        )
        return await cursor.fetchall()

    return _run(_read())


def test_week_publish_notifies_only_people_with_a_shift_once(scheduling_http):
    client, db, accounts = scheduling_http
    employee_id = _employee_id(accounts)
    shift_id = client.get("/api/scheduling/shifts").json()["shifts"][0]["id"]

    # 周一就把规则铺起来，这一周每天都有班。
    saved = client.put(f"/api/scheduling/rules/{employee_id}", json={"cycle": [shift_id]})
    assert saved.status_code == 200, saved.text

    published = client.post("/api/scheduling/week/publish", json={"week_start": TODAY})
    assert published.status_code == 200, published.text
    body = published.json()
    assert body["week_start"] == "2026-09-21"
    assert body["week_end"] == "2026-09-27"
    assert body["notified"] == 1
    assert [person["id"] for person in body["recipients"]] == [employee_id]

    rows = _notification_rows(db, employee_id)
    assert len(rows) == 1
    assert rows[0]["kind"] == "schedule_published"
    assert rows[0]["title"] == "排班发布了"
    assert rows[0]["dedupe_key"] == f"schedule:publish:2026-09-21:{employee_id}"

    # 同一周再点一次：确认框照常报收件人，但不会再落一条、也不会再打扰。
    again = client.post("/api/scheduling/week/publish", json={"week_start": "2026-09-24"})
    assert again.status_code == 200, again.text
    assert again.json()["notified"] == 0
    assert len(_notification_rows(db, employee_id)) == 1


def test_week_publish_without_any_shift_has_no_recipients(scheduling_http):
    client, _db, accounts = scheduling_http
    _employee_id(accounts)

    # 没有任何排班规则：周表里每个人都是 scheduled=false，发布不该发通知。
    published = client.post("/api/scheduling/week/publish", json={"week_start": TODAY})
    assert published.status_code == 200, published.text
    assert published.json()["notified"] == 0
    assert published.json()["recipients"] == []
