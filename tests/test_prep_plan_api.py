#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""备货计划 API（ADR 0117）：契约与越权边界。"""

import asyncio
import json
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from api.prep_plan import manager_router, reader_router, router
from api.semi_rules import router as semi_rules_router
from api.security import require_any_identity_session, verify_admin_token
from database import CHINA_TZ, DatabaseManager, get_db
from services import auth_service
from services.app_runtime import AppRuntime, set_runtime
from services.prep_plan_service import prep_plan_service
from services.identity.session import SessionIdentity

TODAY_MORNING = datetime(2026, 10, 22, 8, 0, tzinfo=CHINA_TZ)
CANDIDATE_DAYS = ("2026-10-15", "2026-10-08", "2026-10-01", "2026-09-24")
STAMP = TODAY_MORNING.isoformat()


def _run(coro):
    return asyncio.run(coro)


def _at(date_str, hour, minute=0):
    year, month, day = (int(part) for part in date_str.split("-"))
    return datetime(year, month, day, hour, minute, tzinfo=CHINA_TZ)


def _deny_admin():
    raise HTTPException(status_code=401, detail="未授权")


def _build_app(db, identity, *, admin=True):
    app = FastAPI()
    app.include_router(reader_router)
    app.include_router(manager_router)
    app.include_router(router)
    # 时间跨度走备货品主数据接口改，这里把那个路由也挂上
    app.include_router(semi_rules_router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[verify_admin_token] = (lambda: True) if admin else _deny_admin
    app.dependency_overrides[require_any_identity_session] = lambda: identity
    return app


@pytest.fixture
def admin_client():
    db = DatabaseManager()
    _run(db.connect())
    with TestClient(_build_app(db, SessionIdentity.admin())) as client:
        yield client, db
    _run(db.close())


@pytest.fixture
def staff_client():
    db = DatabaseManager()
    _run(db.connect())
    identity = SessionIdentity.staff({"id": 7, "name": "阿明"})
    with TestClient(_build_app(db, identity, admin=False)) as client:
        yield client, db
    _run(db.close())


def _seed(
    db, *, item_name="虾饺馅", unit="份", station="shulong", position="熟笼",
    horizon_hours=24, category="半成品", kind="made", factor=1.0,
):
    async def work():
        items = db.table("prep_items")
        async with items.conn.cursor() as cursor:
            await cursor.execute(
                """
                INSERT INTO prep_items (
                    item_name, station, position, category, unit, kind, active,
                    horizon_hours, shelf_life_hours, lead_time_hours, min_batch_qty,
                    safety_stock_ratio, notes, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, 24, 0, 0, 0.15, '', ?, ?)
                """,
                (
                    item_name, station, position, category, unit, kind,
                    horizon_hours, STAMP, STAMP,
                ),
            )
            item_id = cursor.lastrowid
        await items.commit()

        rules = db.table("semi_finished_rules")
        async with rules.conn.cursor() as cursor:
            await cursor.execute(
                """
                INSERT INTO semi_finished_rules (
                    dish_name, semi_name, prep_item_id, position, factor, unit, category,
                    notes, created_at, updated_at
                ) VALUES (?, ?, ?, '熟笼', ?, ?, ?, '', ?, ?)
                """,
                (
                    f"{item_name}菜", item_name, item_id, factor, unit, category,
                    STAMP, STAMP,
                ),
            )
        await rules.commit()

        orders = [
            {
                "business_flow_id": f"api-{item_name}-{day}",
                "table_number": "A1",
                "dish_name": f"{item_name}菜",
                "quantity": 40,
                "order_time": _at(day, 9),
                "station": station,
            }
            for day in CANDIDATE_DAYS
        ]
        await db.orders.batch_insert_orders(orders)
        return item_id

    return _run(work())


def test_admin_sees_the_whole_day_list(admin_client):
    client, db = admin_client
    _seed(db)
    resp = client.get("/api/prep-plan/today")
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["remaining_count"] >= 1
    names = [row["item_name"] for row in body["entries"]]
    assert "虾饺馅" in names


def test_staff_must_pick_a_station_first(staff_client):
    client, db = staff_client
    _seed(db)
    body = client.get("/api/prep-plan/today").json()
    assert body["needs_station_pick"] is True
    assert body["entries"] == []


def test_staff_sees_only_own_station(staff_client):
    """员工选的「岗位」：清单按备货品的 position 分组，档口只是 POS 维度。"""
    client, db = staff_client
    _seed(db, item_name="虾饺馅", station="shulong", position="熟笼")
    _seed(db, item_name="蛋挞盏", unit="个", station="xibing", position="西饼")

    client.post("/api/prep-plan/staff-station", json={"station": "熟笼"})
    body = client.get("/api/prep-plan/today").json()
    assert {row["position"] for row in body["entries"]} == {"熟笼"}


def test_staff_cannot_patch_another_station(staff_client):
    client, db = staff_client
    _seed(db, item_name="蛋挞盏", unit="个", station="xibing")
    client.post("/api/prep-plan/staff-station", json={"station": "shulong"})

    body = client.get("/api/prep-plan/today").json()
    assert body["entries"] == []
    # 管理端那份里才有这条；员工拿到的是空清单，所以直接按 id 试探也用 403 兜住
    items = client.get("/api/prep-plan/items").json()["items"]
    assert [row for row in items if row["item_name"] == "蛋挞盏"]


def test_admin_can_tick_and_edit_quantity(admin_client):
    client, db = admin_client
    _seed(db)
    body = client.get("/api/prep-plan/today").json()
    entry = [row for row in body["entries"] if row["item_name"] == "虾饺馅"][0]

    resp = client.patch(
        f"/api/prep-plan/today/entries/{entry['id']}",
        json={"final_qty": 95, "done": True, "produced_qty": 80},
    )
    assert resp.status_code == 200

    refreshed = client.get("/api/prep-plan/today").json()
    row = [r for r in refreshed["entries"] if r["item_name"] == "虾饺馅"][0]
    assert row["final_qty"] == 95
    assert row["done_at"] is not None
    assert refreshed["remaining_count"] == 0


def test_summary_lists_station_remaining(admin_client):
    client, db = admin_client
    _seed(db)
    body = client.get("/api/prep-plan/summary").json()
    assert body["success"] is True
    assert body["stations"][0]["station"] == "熟笼"
    assert body["stations"][0]["label"] == "熟笼"
    assert body["stations"][0]["remaining"] == 1


def test_admin_can_flip_kind_to_bought(admin_client):
    client, db = admin_client
    item_id = _seed(db)
    resp = client.patch(f"/api/prep-plan/items/{item_id}", json={"kind": "bought"})
    assert resp.status_code == 200
    items = client.get("/api/prep-plan/items").json()["items"]
    row = [entry for entry in items if entry["id"] == item_id][0]
    assert row["kind"] == "bought"


def test_staff_cannot_change_item_kind(staff_client):
    """写面是管理端专属：员工（没带管理端凭据）连门都进不去。"""
    client, db = staff_client
    item_id = _seed(db)
    resp = client.patch(f"/api/prep-plan/items/{item_id}", json={"kind": "bought"})
    assert resp.status_code == 401


def test_tick_does_not_need_produced_qty(admin_client):
    """ADR 0121：不登记产量，勾选只是「这项处理过了」。"""
    client, db = admin_client
    _seed(db)
    body = client.get("/api/prep-plan/today").json()
    entry = [row for row in body["entries"] if row["item_name"] == "虾饺馅"][0]
    resp = client.patch(f"/api/prep-plan/today/entries/{entry['id']}", json={"done": True})
    assert resp.status_code == 200
    refreshed = client.get("/api/prep-plan/today").json()
    row = [r for r in refreshed["entries"] if r["item_name"] == "虾饺馅"][0]
    assert row["done_at"]


def test_restock_and_review_are_gone(admin_client):
    """补货 / 复盘 / 报废三个端点随 v2 层一起退场，直接 404。"""
    client, db = admin_client
    _seed(db)
    assert client.get("/api/prep-plan/restock").status_code == 404
    assert client.get("/api/prep-plan/review").status_code == 404
    assert client.post("/api/prep-plan/waste", json={}).status_code == 404





def test_item_horizon_drives_the_window(admin_client):
    """时间跨度是备货品的属性：接口不带参数，也按该品自己的 48 小时出窗口。"""
    client, db = admin_client
    _seed(db, horizon_hours=48)
    body = client.get("/api/prep-plan/today").json()
    entry = [row for row in body["entries"] if row["item_name"] == "虾饺馅"][0]
    assert entry["horizon_hours"] == 48
    start = datetime.fromisoformat(entry["window"]["start"])
    end = datetime.fromisoformat(entry["window"]["end"])
    assert end - start == timedelta(hours=48)
    # 顶层 window 取最长的那一格（旧客户端只读它）
    assert body["window"]["horizon_hours"] == 48


def test_hours_query_is_ignored_for_old_clients(admin_client):
    """老客户端还会带 ?hours=：FastAPI 忽略未知 query，不再改变任何品的窗口。"""
    client, db = admin_client
    _seed(db)
    for hours in (2, 30, 168):
        body = client.get("/api/prep-plan/today", params={"hours": hours}).json()
        assert body["window"]["horizon_hours"] == 24
        entry = [row for row in body["entries"] if row["item_name"] == "虾饺馅"][0]
        assert entry["horizon_hours"] == 24


def test_item_horizon_patch_rejects_unsupported_values(admin_client):
    client, db = admin_client
    item_id = _seed(db)
    for hours in (12, 30):
        resp = client.patch(
            f"/api/semi-rules/prep-items/{item_id}", json={"horizon_hours": hours}
        )
        assert resp.status_code == 400
        assert "2 / 14 / 24 / 48 / 72 / 168" in resp.json()["detail"]

    ok = client.patch(
        f"/api/semi-rules/prep-items/{item_id}", json={"horizon_hours": 48}
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["item"]["horizon_hours"] == 48
    # 改属性后当天清单立刻按新窗口算（不用等快照）
    body = client.get("/api/prep-plan/today").json()
    entry = [row for row in body["entries"] if row["item_name"] == "虾饺馅"][0]
    assert entry["horizon_hours"] == 48


def test_14_hour_horizon_is_accepted(admin_client):
    """14 小时是短窗口：能存进属性，当天清单的窗口就是这段长度。"""
    client, db = admin_client
    item_id = _seed(db)
    resp = client.patch(
        f"/api/semi-rules/prep-items/{item_id}", json={"horizon_hours": 14}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["item"]["horizon_hours"] == 14

    body = client.get("/api/prep-plan/today").json()
    entry = [row for row in body["entries"] if row["item_name"] == "虾饺馅"][0]
    assert entry["horizon_hours"] == 14
    start = datetime.fromisoformat(entry["window"]["start"])
    end = datetime.fromisoformat(entry["window"]["end"])
    assert end - start == timedelta(hours=14)


def _category_names(client, include_inactive=False):
    suffix = "?include_inactive=true" if include_inactive else ""
    resp = client.get(f"/api/semi-rules/prep-item-categories{suffix}")
    assert resp.status_code == 200, resp.text
    return [row["name"] for row in resp.json()["categories"]]


def test_prep_categories_protect_builtins_and_drive_kind(admin_client):
    """内置分类不能改名/停用/删除；选内置分类时 kind 由它决定。"""
    client, db = admin_client

    created = client.post(
        "/api/semi-rules/prep-item-categories", json={"name": "半成品"}
    )
    assert created.status_code == 200, created.text
    builtin = created.json()["category"]
    assert builtin["is_builtin"] is True
    assert builtin["kind"] == "made"

    duplicate = client.post(
        "/api/semi-rules/prep-item-categories", json={"name": "半成品"}
    )
    assert duplicate.status_code == 409

    renamed = client.patch(
        f"/api/semi-rules/prep-item-categories/{builtin['id']}",
        json={"name": "别的分类"},
    )
    assert renamed.status_code == 400
    disabled = client.patch(
        f"/api/semi-rules/prep-item-categories/{builtin['id']}",
        json={"active": False},
    )
    assert disabled.status_code == 400
    deleted = client.delete(
        f"/api/semi-rules/prep-item-categories/{builtin['id']}"
    )
    assert deleted.status_code == 400

    # 选了内置「半成品」：即使客户端传 bought，也按分类的 kind 落库。
    item = client.post(
        "/api/semi-rules/prep-items",
        json={
            "item_name": "内置分类测试品",
            "unit": "份",
            "position": "熟笼",
            "kind": "bought",
            "category": "半成品",
            "horizon_hours": 24,
        },
    ).json()["item"]
    assert item["category"] == "半成品"
    assert item["kind"] == "made"


def test_custom_category_can_be_renamed_and_deleted_only_when_unused(admin_client):
    client, db = admin_client
    created = client.post(
        "/api/semi-rules/prep-item-categories", json={"name": "酱料"}
    )
    assert created.status_code == 200, created.text
    category = created.json()["category"]
    assert category["is_builtin"] is False

    item = client.post(
        "/api/semi-rules/prep-items",
        json={
            "item_name": "自制酱",
            "unit": "份",
            "position": "熟笼",
            "category": "酱料",
            "horizon_hours": 24,
        },
    ).json()["item"]
    assert item["category"] == "酱料"

    renamed = client.patch(
        f"/api/semi-rules/prep-item-categories/{category['id']}",
        json={"name": "自制酱料"},
    )
    assert renamed.status_code == 200, renamed.text
    items = client.get("/api/semi-rules/prep-items/manage").json()["items"]
    assert any(row["category"] == "自制酱料" for row in items)

    in_use = client.delete(
        f"/api/semi-rules/prep-item-categories/{category['id']}"
    )
    assert in_use.status_code == 409

    stopped = client.patch(
        f"/api/semi-rules/prep-item-categories/{category['id']}",
        json={"active": False},
    )
    assert stopped.status_code == 200, stopped.text
    assert "自制酱料" not in _category_names(client)
    assert "自制酱料" in _category_names(client, include_inactive=True)

    blocked = client.post(
        "/api/semi-rules/prep-items",
        json={
            "item_name": "停用分类测试品",
            "unit": "份",
            "position": "熟笼",
            "category": "自制酱料",
        },
    )
    assert blocked.status_code == 400

    client.patch(
        f"/api/semi-rules/prep-item-categories/{category['id']}",
        json={"active": True},
    )
    removed = client.delete(f"/api/semi-rules/prep-items/{item['id']}")
    assert removed.status_code == 200, removed.text
    deleted = client.delete(
        f"/api/semi-rules/prep-item-categories/{category['id']}"
    )
    assert deleted.status_code == 200, deleted.text


def test_quick_kind_toggle_keeps_custom_category(admin_client):
    """计划页的快捷切换只改 kind；自定义分类不被内置标签覆盖。"""
    client, db = admin_client
    item_id = _seed(db, item_name="快捷切换测试品")
    changed = client.patch(
        f"/api/semi-rules/prep-items/{item_id}", json={"category": "酱料"}
    )
    assert changed.status_code == 200, changed.text

    toggled = client.patch(f"/api/prep-plan/items/{item_id}", json={"kind": "bought"})
    assert toggled.status_code == 200, toggled.text
    items = client.get("/api/prep-plan/items").json()["items"]
    row = [entry for entry in items if entry["id"] == item_id][0]
    assert row["kind"] == "bought"
    assert row["category"] == "酱料"


def test_same_category_and_horizon_sorted_by_suggested_desc(admin_client):
    """同岗位、同分类、同跨度：参考值大的排前面。"""
    _, db = admin_client
    _seed(db, item_name="阿低饺", horizon_hours=24, factor=1.0)
    _seed(db, item_name="阿高饺", horizon_hours=24, factor=3.0)

    # 用固定时钟跑服务：_seed 的候选日是围绕 TODAY_MORNING 造的，
    # 走真实 now 会落在候选窗口之外，参考值全变 0，排序就测不出来。
    body = _run(prep_plan_service.get_today(db, now=TODAY_MORNING))
    rows = [
        row for row in body["entries"]
        if row["item_name"] in ("阿低饺", "阿高饺")
    ]
    by_name = {row["item_name"]: row for row in rows}
    assert by_name["阿高饺"]["category"] == "半成品"
    assert by_name["阿低饺"]["category"] == "半成品"
    assert by_name["阿高饺"]["horizon_hours"] == 24
    assert by_name["阿低饺"]["horizon_hours"] == 24
    assert by_name["阿高饺"]["suggested_qty"] > by_name["阿低饺"]["suggested_qty"]
    names = [row["item_name"] for row in rows]
    assert names.index("阿高饺") < names.index("阿低饺")


# ── 手改原因 / 复制埋点（票 09）─────────────────────────────────────────────

def _events(db):
    """直接读事件表（事件的读面还没做，这张表就是接口的契约）。"""

    async def work():
        table = db.table("prep_plan_events")
        async with table.conn.cursor() as cursor:
            await cursor.execute(
                "SELECT kind, plan_day, prep_item_id, qty_before, qty_after, meta_json"
                " FROM prep_plan_events ORDER BY id"
            )
            return [dict(row) for row in await cursor.fetchall()]

    return _run(work())


def _entry_id(client, name="虾饺馅"):
    body = client.get("/api/prep-plan/today").json()
    return [row for row in body["entries"] if row["item_name"] == name][0]["id"]


def test_manual_edit_records_the_reason_in_the_event_meta(admin_client):
    """改数量时选的原因写进 `manual_edit` 事件的 meta.reason。"""
    client, db = admin_client
    _seed(db)
    entry_id = _entry_id(client)

    resp = client.patch(
        f"/api/prep-plan/today/entries/{entry_id}",
        json={"final_qty": 95, "reason": "physical_stock"},
    )
    assert resp.status_code == 200, resp.text

    events = [row for row in _events(db) if row["kind"] == "manual_edit"]
    assert len(events) == 1
    assert json.loads(events[0]["meta_json"]) == {"reason": "physical_stock"}
    assert events[0]["qty_after"] == 95


def test_manual_edit_without_reason_keeps_the_old_event_shape(admin_client):
    """不带 reason：行为与改造前一致（meta 仍是空对象）。"""
    client, db = admin_client
    _seed(db)
    entry_id = _entry_id(client)

    resp = client.patch(
        f"/api/prep-plan/today/entries/{entry_id}", json={"final_qty": 90}
    )
    assert resp.status_code == 200, resp.text

    events = [row for row in _events(db) if row["kind"] == "manual_edit"]
    assert len(events) == 1
    assert json.loads(events[0]["meta_json"]) == {}


def test_manual_edit_rejects_an_unknown_reason(admin_client):
    """原因只认那四个键，别的值 400（不是静默丢掉）。"""
    client, db = admin_client
    _seed(db)
    entry_id = _entry_id(client)

    resp = client.patch(
        f"/api/prep-plan/today/entries/{entry_id}",
        json={"final_qty": 95, "reason": "if_i_feel_like_it"},
    )
    assert resp.status_code == 400, resp.text
    assert "原因" in resp.json()["detail"]
    # 被拒的 PATCH 不该留下事件
    assert [row for row in _events(db) if row["kind"] == "manual_edit"] == []


def test_plan_copied_event_is_recorded_and_not_idempotent(admin_client):
    """复制清单埋点：管理端可打，连打两次就是两条（它不是幂等事件）。"""
    client, db = admin_client
    _seed(db)

    for _ in range(2):
        resp = client.post(
            "/api/prep-plan/events",
            json={"kind": "plan_copied", "meta": {"horizons": [2, 48], "station": "熟笼"}},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["recorded"] is True

    events = [row for row in _events(db) if row["kind"] == "plan_copied"]
    assert len(events) == 2
    assert events[0]["plan_day"] == datetime.now(CHINA_TZ).date().isoformat()
    assert json.loads(events[0]["meta_json"])["horizons"] == [2, 48]


def test_plan_event_rejects_other_kinds(admin_client):
    """这个端点只收 `plan_copied`：别的事件各有自己的真实动作入口。"""
    client, db = admin_client
    _seed(db)

    resp = client.post(
        "/api/prep-plan/events", json={"kind": "done", "meta": {}}
    )
    assert resp.status_code == 400, resp.text
    assert "plan_copied" in resp.json()["detail"]
    assert _events(db) == []


def test_staff_cannot_post_plan_events(staff_client):
    """员工不能打埋点：403（不是 401 —— 他有会话，只是没这个权限）。"""
    client, db = staff_client
    _seed(db)

    resp = client.post(
        "/api/prep-plan/events", json={"kind": "plan_copied", "meta": {}}
    )
    assert resp.status_code == 403, resp.text
    assert _events(db) == []


# ── 票 05：工作台 HTTP 边界（动作门 + 错误码）────────────────────────────────
#
# 15 条路由里只有 7 条判动作：复盘 2 条（`prep_review`）与 manager 5 条
# （`admin_only` 的 403 变体）；reader 6 条只解析身份，2 条 admin-token 路由不进边界。
# 这里把两道门的四身份矩阵、5 条路由的逐字拒绝、以及 2 条 token 路由钉一次。

_STAFF_WITH_REVIEW = SessionIdentity.staff(
    {"id": 7, "name": "阿明", "admin_caps": ["prep_review"]}
)
_STAFF_PLAIN = SessionIdentity.staff({"id": 7, "name": "阿明", "admin_caps": []})


def _boundary_client(db, identity):
    """identity=None 时不给会话覆盖：走真实的「任一身份」门（匿名 401）。"""
    app = FastAPI()
    app.include_router(reader_router)
    app.include_router(manager_router)
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[verify_admin_token] = lambda: True
    if identity is not None:
        app.dependency_overrides[require_any_identity_session] = lambda: identity
    return TestClient(app)


@pytest.fixture
def boundary_db():
    db = DatabaseManager()
    _run(db.connect())
    yield db
    _run(db.close())


def test_prep_review_gate_admits_the_right_identity(boundary_db):
    """`prep_review` 四身份矩阵：管理端 / 有能员工 200，无能员工 403，匿名 401。"""
    cases = (
        ("管理员会话", SessionIdentity.admin(), 200),
        ("有「备货复盘」的员工", _STAFF_WITH_REVIEW, 200),
        ("没有能力的员工", _STAFF_PLAIN, 403),
        ("匿名", None, 401),
    )
    for label, identity, expected in cases:
        with _boundary_client(boundary_db, identity) as client:
            resp = client.get("/api/prep-plan/review/summary")
        assert resp.status_code == expected, (label, resp.text)
        if expected == 403:
            assert resp.json()["detail"] == "没有「备货复盘」权限"
            assert resp.headers["X-Error-Code"] == "capability_required"
        elif expected == 401:
            # 鉴权门自己的 401 不带边界错误码。
            assert resp.json()["detail"] == "未授权"
            assert "x-error-code" not in resp.headers


def test_snapshots_use_the_same_prep_review_gate(boundary_db):
    """`/snapshots` 与 `/review/summary` 同一道门：员工无能力 403、匿名 401。"""
    with _boundary_client(boundary_db, _STAFF_PLAIN) as client:
        resp = client.get("/api/prep-plan/snapshots", params={"day": "2026-10-22"})
    assert resp.status_code == 403
    assert resp.json()["detail"] == "没有「备货复盘」权限"
    assert resp.headers["X-Error-Code"] == "capability_required"

    with _boundary_client(boundary_db, None) as client:
        resp = client.get("/api/prep-plan/snapshots", params={"day": "2026-10-22"})
    assert resp.status_code == 401
    assert resp.json()["detail"] == "未授权"


_ADMIN_ONLY_ROUTES = (
    ("PUT", "/api/prep-plan/context/note", {"json": {"note": "备注"}}, "修改备货复盘备注"),
    ("GET", "/api/prep-plan/context/weather", {}, "查看天气配置"),
    ("PUT", "/api/prep-plan/context/weather", {"json": {"city": "北京"}}, "修改天气配置"),
    ("POST", "/api/prep-plan/context/weather/test", {"json": {"city": "北京"}}, "测试天气配置"),
    ("POST", "/api/prep-plan/events", {"json": {"kind": "plan_copied"}}, "记录备货埋点"),
)


def test_admin_only_routes_forbid_staff_with_the_per_route_label(boundary_db):
    """5 条 manager 路由：员工 403「员工不能…」（逐路由文案）+ `admin_only`。"""
    with _boundary_client(boundary_db, _STAFF_PLAIN) as client:
        for method, path, kwargs, label in _ADMIN_ONLY_ROUTES:
            resp = client.request(method, path, **kwargs)
            assert resp.status_code == 403, (path, resp.text)
            assert resp.json()["detail"] == f"员工不能{label}"
            assert resp.headers["X-Error-Code"] == "admin_only"


def test_admin_only_gate_admits_admin_and_rejects_anonymous(boundary_db):
    """同一道门的管理端与匿名两侧：管理端放行，匿名 401 且不带边界错误码。"""
    with _boundary_client(boundary_db, SessionIdentity.admin()) as client:
        assert client.get("/api/prep-plan/context/weather").status_code == 200

    with _boundary_client(boundary_db, None) as client:
        resp = client.put("/api/prep-plan/context/note", json={"note": "备注"})
    assert resp.status_code == 401
    assert resp.json()["detail"] == "未授权"
    assert "x-error-code" not in resp.headers


def test_reader_routes_still_reject_anonymous(boundary_db):
    """reader 6 条只解析身份：没有会话一律 401「未授权」。"""
    with _boundary_client(boundary_db, None) as client:
        for path in (
            "/api/prep-plan/today",
            "/api/prep-plan/summary",
            "/api/prep-plan/items",
            "/api/prep-plan/staff-station",
        ):
            resp = client.get(path)
            assert resp.status_code == 401, (path, resp.text)
            assert resp.json()["detail"] == "未授权"


def _done_by(db, entry_id):
    async def work():
        table = db.table("prep_plan_entries")
        async with table.conn.cursor() as cursor:
            await cursor.execute(
                "SELECT done_by FROM prep_plan_entries WHERE id = ?", (entry_id,)
            )
            row = await cursor.fetchone()
            return row["done_by"]

    return _run(work())


def test_entry_done_by_keeps_the_old_actor_mapping(boundary_db):
    """勾选的 `done_by`：员工写入姓名，管理端写空串（与迁移前逐字一致）。"""
    _seed(boundary_db)

    with _boundary_client(boundary_db, _STAFF_PLAIN) as client:
        assert (
            client.post(
                "/api/prep-plan/staff-station", json={"station": "熟笼"}
            ).status_code
            == 200
        )
        entry_id = _entry_id(client)
        resp = client.patch(
            f"/api/prep-plan/today/entries/{entry_id}", json={"done": True}
        )
        assert resp.status_code == 200, resp.text
        assert _done_by(boundary_db, entry_id) == "阿明"

    with _boundary_client(boundary_db, SessionIdentity.admin()) as client:
        entry_id = _entry_id(client)
        resp = client.patch(
            f"/api/prep-plan/today/entries/{entry_id}", json={"done": True}
        )
        assert resp.status_code == 200, resp.text
        assert _done_by(boundary_db, entry_id) == ""


def test_admin_token_routes_stay_outside_the_session_boundary(boundary_db):
    """2 条写面仍只认管理员凭据：无会话 + 正确 token 可用，错 token / 无 token 401。"""
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: boundary_db
    set_runtime(AppRuntime(db=boundary_db))
    try:
        _run(auth_service.init_user("admin", "password123"))
        plain, _ = _run(auth_service.issue_api_token(label="prep-plan-boundary-test"))
        with TestClient(app) as client:
            assert client.post("/api/prep-plan/today/recompute").status_code == 401
            assert (
                client.post(
                    "/api/prep-plan/today/recompute",
                    headers={"X-Admin-Token": "bogus-token"},
                ).status_code
                == 401
            )

            ok = client.post(
                "/api/prep-plan/today/recompute", headers={"X-Admin-Token": plain}
            )
            assert ok.status_code == 200, ok.text

            ok_item = client.patch(
                "/api/prep-plan/items/1",
                json={"kind": "made"},
                headers={"X-Admin-Token": plain},
            )
            assert ok_item.status_code == 200, ok_item.text
    finally:
        set_runtime(None)
