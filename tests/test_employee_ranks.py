#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""职级清单（ADR 0166）：默认值、改名级联、删档拦截、坏配置回退、两条 HTTP 口。

清单是**排序列**，读坏了退回内置 8 档；写口的守恒（至少 2 档 / 改名级联 / 在用不许删）
都在 `services/identity/ranks.py`。接口层只把错误码换成中文，这里连文案一起钉住 ——
设置页把 `detail` 原样显示给店长。
"""

import asyncio
from datetime import datetime

import pytest
from fastapi import HTTPException

from api.employee_ranks import RanksPayload, RankItem, get_employee_ranks, put_employee_ranks
from api.hygiene import RosterPatchIn, admin_patch_roster
from database import CHINA_TZ, DatabaseManager
from services.app_runtime import AppRuntime, set_runtime
from services.hygiene.accounts import EmployeeAccounts
from services.identity.ranks import (
    DEFAULT_RANKS,
    RANKS_SETTING_KEY,
    RanksError,
    default_rank_label,
    display_title,
    load_ranks,
    rank_index,
    save_ranks,
)

FIXED_NOW = datetime(2026, 9, 24, 10, 0, tzinfo=CHINA_TZ)
PASSWORD = "password123"


def _run(coro):
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    return loop.run_until_complete(coro)


@pytest.fixture
def ranks_env():
    db = DatabaseManager()
    _run(db.connect())
    set_runtime(AppRuntime(db=db))
    accounts = EmployeeAccounts(db, now=lambda: FIXED_NOW)
    yield db, accounts
    _run(db.close())
    set_runtime(None)


def _labels(items):
    return [item["label"] for item in items]


async def _employee(accounts, name, phone, rank=None):
    employee = await accounts.register(phone, PASSWORD, name)
    await accounts.approve(employee["id"])
    if rank is not None:
        await accounts.update_fields(employee["id"], job_rank=rank)
    return employee["id"]


async def _rank_of(accounts, employee_id):
    return (await accounts._fetch_employee(employee_id))["job_rank"]


def test_unconfigured_ranks_fall_back_to_the_builtin_eight(ranks_env):
    db, _accounts = ranks_env
    items = _run(load_ranks(db))
    assert _labels(items) == [label for _rank_id, label in DEFAULT_RANKS]
    assert len(items) == 8
    assert items[0]["label"] == "A级主管" and items[-1]["label"] == "员工"
    assert default_rank_label(items) == "员工"
    assert rank_index("领班", items) == 6
    assert rank_index("不存在的档", items) == 8   # 清单外沉组尾


def test_saving_reorders_the_list(ranks_env):
    db, _accounts = ranks_env
    items = _run(load_ranks(db))
    flipped = list(reversed(items))
    _run(save_ranks(db, flipped))
    assert _labels(_run(load_ranks(db))) == _labels(flipped)


def test_renaming_cascades_to_people_using_that_rank(ranks_env):
    db, accounts = ranks_env
    employee_id = _run(_employee(accounts, "领班甲", "13900000021", rank="领班"))
    items = _run(load_ranks(db))
    renamed = [
        {**item, "label": "领班（A）"} if item["label"] == "领班" else item for item in items
    ]
    _run(save_ranks(db, renamed))
    assert _run(_rank_of(accounts, employee_id)) == "领班（A）"
    # 旧标签已经不在清单里，但这不算「删档」：人已经跟着走了。
    assert "领班" not in _labels(_run(load_ranks(db)))


def test_deleting_a_rank_that_someone_uses_is_refused(ranks_env):
    db, accounts = ranks_env
    _run(_employee(accounts, "领班乙", "13900000022", rank="领班"))
    items = [item for item in _run(load_ranks(db)) if item["label"] != "领班"]
    with pytest.raises(RanksError) as caught:
        _run(save_ranks(db, items))
    assert caught.value.code == "rank_in_use"
    assert caught.value.params == {"label": "领班", "count": 1}
    # 没被改坏：清单还是原来那 8 档。
    assert "领班" in _labels(_run(load_ranks(db)))


def test_deleting_an_unused_rank_is_fine(ranks_env):
    db, _accounts = ranks_env
    items = [item for item in _run(load_ranks(db)) if item["label"] != "A级主管"]
    _run(save_ranks(db, items))
    assert "A级主管" not in _labels(_run(load_ranks(db)))
    assert len(_labels(_run(load_ranks(db)))) == 7


def test_fewer_than_two_ranks_is_refused(ranks_env):
    db, _accounts = ranks_env
    with pytest.raises(RanksError) as caught:
        _run(save_ranks(db, [{"id": "staff", "label": "员工"}]))
    assert caught.value.code == "too_few_ranks"


def test_a_broken_setting_falls_back_to_the_builtin_order(ranks_env):
    db, _accounts = ranks_env
    conn = getattr(db, "_conn", db)
    _run(conn.execute(
        "INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)",
        (RANKS_SETTING_KEY, "{not json", FIXED_NOW.isoformat()),
    ))
    _run(conn.commit())
    assert _labels(_run(load_ranks(db))) == [label for _rank_id, label in DEFAULT_RANKS]


def test_display_title_falls_back_from_post_to_rank():
    assert display_title("明档", "员工") == "明档"
    assert display_title("", "主管") == "主管"
    assert display_title("   ", "领班") == "领班"
    assert display_title(None, None) == ""


def test_the_http_get_and_put_speak_the_same_shape(ranks_env):
    db, _accounts = ranks_env
    payload = _run(get_employee_ranks(db=db, _session="x"))
    assert len(payload["items"]) == 8

    trimmed = payload["items"][:3]
    saved = _run(put_employee_ranks(
        RanksPayload(items=[RankItem(**item) for item in trimmed]), db=db, _session="x"
    ))
    assert _labels(saved["items"]) == _labels(trimmed)
    assert _labels(_run(load_ranks(db))) == _labels(trimmed)


def test_the_http_put_reports_delete_in_use_in_chinese(ranks_env):
    db, accounts = ranks_env
    _run(_employee(accounts, "领班丙", "13900000023", rank="领班"))
    remaining = [
        item for item in _run(load_ranks(db)) if item["label"] != "领班"
    ]
    with pytest.raises(HTTPException) as caught:
        _run(put_employee_ranks(
            RanksPayload(items=[RankItem(**item) for item in remaining]), db=db, _session="x"
        ))
    assert caught.value.status_code == 400
    assert caught.value.detail == "还有 1 人在用「领班」，先去花名册把这些人改到别的职级"


def test_the_http_put_refuses_a_single_rank(ranks_env):
    db, _accounts = ranks_env
    with pytest.raises(HTTPException) as caught:
        _run(put_employee_ranks(
            RanksPayload(items=[RankItem(id="staff", label="员工")]), db=db, _session="x"
        ))
    assert caught.value.status_code == 400
    assert caught.value.detail == "职级至少要保留 2 档"


def test_the_roster_patch_refuses_a_rank_outside_the_list(ranks_env):
    db, accounts = ranks_env
    employee_id = _run(_employee(accounts, "明档丁", "13900000024"))
    with pytest.raises(HTTPException) as caught:
        _run(admin_patch_roster(
            employee_id,
            RosterPatchIn(job_rank="查无此档"),
            _session_id="x",
            accounts=accounts,
            db=db,
        ))
    assert caught.value.status_code == 400
    assert caught.value.detail == "职级不在清单里，请重选一档"


def test_the_roster_patch_writes_a_rank_from_the_list(ranks_env):
    db, accounts = ranks_env
    employee_id = _run(_employee(accounts, "明档戊", "13900000025"))
    result = _run(admin_patch_roster(
        employee_id,
        RosterPatchIn(job_rank="副主管", job_title="明档"),
        _session_id="x",
        accounts=accounts,
        db=db,
    ))
    employee = result["employee"]
    assert employee["job_rank"] == "副主管"
    assert employee["job_title"] == "明档"
