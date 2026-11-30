#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""考勤表的人序（2026-11-30，ADR 0166）：管理层优先，组内按职级清单。

用户裁定的一句话是「以管理层优先，再到员工」，落到四层判据（`_sheet_order_key`）：

  1. 组：在职管理层 → 离职管理层 → 在职员工 → 离职员工；
  2. 组内：职级在清单里的位置（清单外沉组尾）；
  3. 同档：入职日期早的在前，日期空最后；
  4. 再同：注册先后（id）。

这里只打 `AttendanceStore.sheet()` 这一面（不起 HTTP）：排序是读口的事；导出件另有一条
用例钉 C 列的「岗位空了显示职级」。
"""

import asyncio
from datetime import datetime
from io import BytesIO

import pytest
from openpyxl import load_workbook

from database import CHINA_TZ, DatabaseManager
from services.app_runtime import AppRuntime, set_runtime
from services.attendance import AttendanceStore
from services.attendance.export import build_attendance_workbook
from services.hygiene.accounts import EmployeeAccounts
from services.identity.ranks import RANKS_SETTING_KEY, save_ranks

FIXED_NOW = datetime(2026, 9, 24, 10, 0, tzinfo=CHINA_TZ)
MONTH = "2026-09"
PASSWORD = "password123"


def _run(coro):
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    return loop.run_until_complete(coro)


@pytest.fixture
def sheet_env():
    db = DatabaseManager()
    _run(db.connect())
    set_runtime(AppRuntime(db=db))
    accounts = EmployeeAccounts(db, now=lambda: FIXED_NOW)
    yield db, accounts
    _run(db.close())
    set_runtime(None)


def _person(accounts, *, name, phone, rank=None, title=None, hire=None, caps=None):
    """建一个已批准的人；`rank/title/caps` 只在给了的时候写。"""
    employee = _run(accounts.register(phone, PASSWORD, name, hire_date=hire))
    _run(accounts.approve(employee["id"]))
    fields = {}
    if hire is not None:
        fields["hire_date"] = hire
    if caps is not None:
        fields["admin_caps"] = caps
    if title is not None:
        fields["job_title"] = title
    if rank is not None:
        fields["job_rank"] = rank
    if fields:
        _run(accounts.update_fields(employee["id"], **fields))
    return employee["id"]


def _ids(sheet):
    return [row["id"] for row in sheet["employees"]]


async def _record(db, employee_id, day="2026-09-10"):
    """给这个人补一笔加班登记：进表判据是「有排班或有加班记录」。

    离职的人九成没有这个月的排班，靠它才留在表上（`_is_on_the_sheet` 的口径）——
    「离职管理层 / 离职员工」两档的人只在这时出现。
    """
    conn = getattr(db, "_conn", db)
    stamp = FIXED_NOW.isoformat()
    await conn.execute(
        """INSERT INTO overtime_entries
               (employee_id, entry_date, half_hours, reason, status, created_by, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (employee_id, day, 2, "离职当月", "approved", "test", stamp, stamp),
    )
    await conn.commit()


async def _set_raw(db, value):
    """把配置原样写进去（绕过 `settings_set_json` 的 JSON 编码），用来造坏值。"""
    conn = getattr(db, "_conn", db)
    await conn.execute(
        "INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)",
        (RANKS_SETTING_KEY, value, FIXED_NOW.isoformat()),
    )
    await conn.commit()


def test_the_sheet_puts_management_first_then_ranks_then_hire_date(sheet_env):
    db, accounts = sheet_env
    # 反着建（注册先后与期望次序相反），证明排的是判据不是 id。
    resigned_staff = _person(accounts, name="离职员工", phone="13900000001", rank="员工", hire="2019-01-01")
    resigned_manager = _person(accounts, name="离职主管", phone="13900000002", rank="主管", hire="2019-01-01", caps=["fix"])
    unknown_staff = _person(accounts, name="怪档员工", phone="13900000003", rank="神秘档", hire="2018-01-01")
    staff_late = _person(accounts, name="员工新人", phone="13900000004", rank="员工", hire="2026-01-01")
    purchase_only = _person(accounts, name="只有采购", phone="13900000005", rank="领班", hire="2020-01-01", caps=["purchase"])
    manager_lead = _person(accounts, name="领班甲", phone="13900000006", rank="领班", hire="2019-06-01", caps=["fix"])
    manager_super = _person(accounts, name="主管甲", phone="13900000007", rank="主管", hire="2022-01-01", caps=["fix"])
    staff_early = _person(accounts, name="员工老人", phone="13900000008", rank="员工", hire="2020-01-01")
    unknown_manager = _person(accounts, name="怪档管理", phone="13900000009", rank="幽灵档", hire="2018-01-01", caps=["daily_review"])
    no_hire = _person(accounts, name="没入职日期", phone="13900000010", rank="员工")
    _run(accounts.resign(resigned_staff, "2026-08-01"))
    _run(accounts.resign(resigned_manager, "2026-08-01"))
    # 离职的人只靠「这个月有记录」留在表上。
    _run(_record(db, resigned_staff))
    _run(_record(db, resigned_manager))

    sheet = _run(AttendanceStore(db, now=lambda: FIXED_NOW).sheet(MONTH))
    order = _ids(sheet)

    expected = [
        # 在职管理层：主管（清单第 2）→ 领班（第 7）→ 幽灵档（清单外 = 沉组尾）
        manager_super, manager_lead, unknown_manager,
        # 离职管理层
        resigned_manager,
        # 在职员工：有档位没权限的人（只有采购的领班）按档位排在员工组最前，
        # 员工档内按入职日期（2020 → 2026 → 空日期最后），怪档沉员工组尾
        purchase_only, staff_early, staff_late, no_hire, unknown_staff,
        # 离职员工
        resigned_staff,
    ]
    assert order == expected


def test_the_sheet_payload_carries_rank_and_manager_flag(sheet_env):
    db, accounts = sheet_env
    manager = _person(accounts, name="主管乙", phone="13900000011", rank="副主管", hire="2021-01-01", caps=["fix"])
    sheet = _run(AttendanceStore(db, now=lambda: FIXED_NOW).sheet(MONTH))
    row = next(item for item in sheet["employees"] if item["id"] == manager)
    assert row["job_rank"] == "副主管"
    assert row["is_manager"] is True
    assert row["job_title"] == ""


def test_the_export_writes_post_or_falls_back_to_the_rank(sheet_env):
    db, accounts = sheet_env
    _person(accounts, name="主管丙", phone="13900000012", rank="主管", hire="2021-01-01", caps=["fix"])
    _person(accounts, name="明档乙", phone="13900000013", rank="员工", title="明档", hire="2021-01-01")
    sheet = _run(AttendanceStore(db, now=lambda: FIXED_NOW).sheet(MONTH))
    workbook = load_workbook(BytesIO(build_attendance_workbook(sheet)))
    worksheet = workbook["Sheet1 "]
    # 名单从第 6 行起，B 列是姓名、C 列是「职位」那一格。
    texts = {}
    for row_no in range(6, 6 + len(sheet["employees"])):
        texts[worksheet.cell(row=row_no, column=2).value] = worksheet.cell(row=row_no, column=3).value
    assert texts["主管丙"] == "主管"   # 岗位空 → 职级
    assert texts["明档乙"] == "明档"   # 有岗位 → 岗位


def test_the_rank_list_order_is_what_moves_people(sheet_env):
    """清单改顺序后，下一次读表就按新次序排 —— 排序读的是清单，不是写死的档位表。"""
    db, accounts = sheet_env
    supervisor = _person(accounts, name="主管丁", phone="13900000014", rank="主管", hire="2021-01-01", caps=["fix"])
    lead = _person(accounts, name="领班丁", phone="13900000015", rank="领班", hire="2021-01-01", caps=["fix"])
    before = _ids(_run(AttendanceStore(db, now=lambda: FIXED_NOW).sheet(MONTH)))
    assert before.index(supervisor) < before.index(lead)

    _run(save_ranks(db, [
        {"id": "lead", "label": "领班"},
        {"id": "supervisor", "label": "主管"},
        {"id": "staff", "label": "员工"},
    ]))
    after = _ids(_run(AttendanceStore(db, now=lambda: FIXED_NOW).sheet(MONTH)))
    assert after.index(lead) < after.index(supervisor)


def test_a_broken_rank_setting_falls_back_to_the_builtin_order(sheet_env):
    """配置读坏（不是 JSON）时退回内置 8 档：宁可回到已知次序，也别随机。"""
    db, accounts = sheet_env
    manager = _person(accounts, name="主管戊", phone="13900000016", rank="主管", hire="2021-01-01", caps=["fix"])
    staff = _person(accounts, name="员工戊", phone="13900000017", rank="员工", hire="2019-01-01")
    _run(_set_raw(db, "{not json"))
    sheet = _run(AttendanceStore(db, now=lambda: FIXED_NOW).sheet(MONTH))
    order = _ids(sheet)
    row = next(item for item in sheet["employees"] if item["id"] == manager)
    assert row["job_rank"] == "主管"
    # 内置清单里主管在员工之前，坏配置没把管理层打散。
    assert order.index(manager) < order.index(staff)
