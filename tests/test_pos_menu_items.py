#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""移动银台菜品状态 API 的行为锁（``api/pos_menu.py``）。

三组契约：

1. ``GET /api/pos/menu/items`` 的响应形状与「档口过滤 + 状态交叉」；
2. 双通道鉴权：匿名 401、员工无 ``sellout`` 403、员工有能力 / 管理端放行；
3. ``main.py`` 的 include 层**不能**再挂 ``verify_admin_token`` —— 那会把员工
   先拒成 401，端点里的能力判断根本没机会跑。

POS 客户端与凭据一律 mock（``YintaiClient`` 换假实现、凭据读假 bundle），
**不会真的发请求** —— 门店在营业，写接口绝不能真调。
"""

from __future__ import annotations

import copy
import logging

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import pos_menu
from api.security import require_any_identity_session
from config import KITCHEN_STATIONS
from database import get_db
from services.identity.capabilities import CAP_SELLOUT
from services.identity.session import SessionIdentity

ADMIN = SessionIdentity.admin("test-admin-session")
STAFF_WITH_CAP = SessionIdentity.staff(
    {"id": 7, "name": "员工甲", "admin_caps": [CAP_SELLOUT]},
    "test-staff-session",
)
STAFF_WITHOUT_CAP = SessionIdentity.staff(
    {"id": 8, "name": "员工乙", "admin_caps": []},
    "test-staff-session-2",
)

_ALL_ROUTES = (
    "/api/pos/menu/status",
    "/api/pos/menu/items",
    "/api/pos/menu/stations",
    "/api/pos/menu/sellout",
    "/api/pos/menu/limit",
    "/api/pos/menu/methods",
    "/api/pos/menu/method-sellout",
)


# ── 假 POS 客户端 / 假凭据 / 假数据库 ────────────────────────────────
class _FakeBundle:
    """``credentials_store.get_credentials()`` 的返回值形状（只要求有 ``extra``）。"""

    extra = {
        "yintai": {
            "base_url": "https://pos.invalid",
            "dev_id": "dev-1",
            "access_key": "key-1",
        }
    }


class _FakePosClient:
    """类级可预置状态；``_with_client`` 每次都新建实例，断言用 ``instances``。"""

    item_list: list[dict] = []
    item_status: dict = {"sellouts": [], "limits": []}
    instances: list["_FakePosClient"] = []

    @classmethod
    def reset(cls) -> None:
        cls.item_list = []
        cls.item_status = {"sellouts": [], "limits": []}
        cls.instances = []

    def __init__(self, credentials) -> None:
        self.credentials = credentials
        self.calls: list[str] = []
        _FakePosClient.instances.append(self)

    async def refresh_access_token(self):
        self.calls.append("refresh")
        return "token"

    async def fetch_item_list(self):
        self.calls.append("itemlist")
        return copy.deepcopy(_FakePosClient.item_list)

    async def fetch_item_status(self):
        self.calls.append("status")
        return copy.deepcopy(_FakePosClient.item_status)

    async def submit_item_sellout(self, items, *, sellout, reason_id=22, sellout_type=2):
        self.calls.append("sellout")
        ids = [item["itemId"] for item in items]
        if sellout:
            _FakePosClient.item_status["sellouts"] = [
                {"itemId": item_id, "type": sellout_type, "selloutReasonId": reason_id}
                for item_id in ids
            ]
        else:
            _FakePosClient.item_status["sellouts"] = [
                row for row in _FakePosClient.item_status["sellouts"]
                if row.get("itemId") not in ids
            ]
        return {"result": 1, "msg": "沽清成功"}

    async def aclose(self):
        self.calls.append("close")


class _FakeDishStations:
    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows

    async def dish_stations_find(self, query, **kwargs):
        station = query.get("station_id")
        return [dict(row) for row in self.rows if row.get("station_id") == station]


class _FakeDb:
    def __init__(self, rows: list[dict] | None = None) -> None:
        self.dish_stations = _FakeDishStations(list(rows or []))


def _mapping(station: str, *dish_names: str) -> list[dict]:
    return [{"dish_name": name, "station_id": station} for name in dish_names]


def _mini_client(fake_db: _FakeDb, identity: SessionIdentity | None) -> TestClient:
    app = FastAPI()
    app.include_router(pos_menu.router)
    if identity is not None:
        app.dependency_overrides[require_any_identity_session] = lambda: identity
    app.dependency_overrides[get_db] = lambda: fake_db
    return TestClient(app)


@pytest.fixture()
def pos_env(monkeypatch):
    """假 POS 客户端 + 假凭据（真 ``_credentials()`` 会被跑到，只是读假 bundle）。"""
    _FakePosClient.reset()
    monkeypatch.setattr(pos_menu, "YintaiClient", _FakePosClient)
    monkeypatch.setattr(
        pos_menu.credentials_store, "get_credentials", lambda: _FakeBundle()
    )
    return _FakePosClient


def _dependency_names(dependant) -> list[str]:
    names: list[str] = []
    for child in dependant.dependencies:
        names.append(child.call.__name__)
        names.extend(_dependency_names(child))
    return names


# ── items 契约 ────────────────────────────────────────────────────────
def test_items_contract_station_filter_and_state_merge(pos_env, caplog):
    station = "shulong"
    _FakePosClient.item_list = [
        {"itemId": "A1", "itemName": "四色时蔬水晶饺", "itemCode": "3008", "price": 28.0},
        {"itemId": "A2", "itemName": "虾饺皇", "itemCode": "3009", "price": 32.5},
        # 真机 itemlist 的价格字段叫 stdPrice：A3 用它，A1 用 price 别名，两种都要认
        {"itemId": "A3", "itemName": "叉烧包", "itemCode": "3010", "stdPrice": 18.0},
        {"itemId": "B1", "itemName": "凤爪", "itemCode": "4001", "price": 22.0},
    ]
    _FakePosClient.item_status = {
        "sellouts": [{"itemId": "A1", "type": 3, "selloutReasonId": 22}],
        "limits": [{"itemId": "A2", "restQuantity": 3, "salesQuantity": 1}],
    }
    fake_db = _FakeDb(
        _mapping(station, "四色时蔬水晶饺", "虾饺皇", "叉烧包")
        # B1 属于别的档口，不该出现在本档口响应里
        + _mapping("changfen", "凤爪")
    )

    with caplog.at_level(logging.WARNING, logger="api.pos_menu"):
        response = _mini_client(fake_db, ADMIN).get(
            f"/api/pos/menu/items?station={station}"
        )

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"station", "stationLabel", "items", "selloutCount", "limitCount"}
    assert body["station"] == station
    assert body["stationLabel"] == KITCHEN_STATIONS[station]["name"] == "熟笼档"
    assert [item["itemId"] for item in body["items"]] == ["A1", "A2", "A3"]

    by_id = {item["itemId"]: item for item in body["items"]}
    assert set(by_id["A1"]) == {"itemId", "name", "code", "price", "sellout", "limit"}
    assert by_id["A1"]["sellout"] == {
        "type": 3,
        "typeLabel": "永久",
        "reasonId": 22,
        "reasonLabel": "售罄",
    }
    assert by_id["A1"]["limit"] is None
    assert by_id["A2"]["sellout"] is None
    assert by_id["A2"]["limit"] == {"restQuantity": 3.0, "salesQuantity": 1.0}
    assert by_id["A3"]["sellout"] is None and by_id["A3"]["limit"] is None
    assert by_id["A1"]["price"] == 28.0 and by_id["A1"]["code"] == "3008"
    assert by_id["A3"]["price"] == 18.0  # stdPrice 别名
    assert body["selloutCount"] == 1
    assert body["limitCount"] == 1
    # 该档口三道菜都匹配上了，不应有「没匹配上」的告警
    assert not [r for r in caplog.records if "没匹配上" in r.getMessage()]


def test_items_unmatched_dish_name_logs_warning_without_crash(pos_env, caplog):
    station = "shulong"
    # 「四色时蔬 水晶饺」带空格，POS 是「四色时蔬水晶饺」——归一化后应匹配上；
    # 「白灼菜心」在映射里但 POS 列表里没有 —— 要 warning，不能静默丢。
    _FakePosClient.item_list = [
        {"itemId": "A1", "itemName": "四色时蔬水晶饺", "itemCode": "3008", "price": 28.0},
    ]
    fake_db = _FakeDb(_mapping(station, "四色时蔬 水晶饺", "白灼菜心"))

    with caplog.at_level(logging.WARNING, logger="api.pos_menu"):
        response = _mini_client(fake_db, ADMIN).get(
            f"/api/pos/menu/items?station={station}"
        )

    assert response.status_code == 200
    assert [item["itemId"] for item in response.json()["items"]] == ["A1"]
    messages = [r.getMessage() for r in caplog.records]
    assert any("白灼菜心" in message and "没匹配上" in message for message in messages)
    # 空格归一化匹配上的那条不应被当成未匹配
    assert not any("四色时蔬 水晶饺" in message for message in messages)


def test_items_uses_itemlist_flags_when_status_view_missing(pos_env, caplog):
    """itemlist 自带 ``selloutFlg`` / ``limitQuantity`` 时直接用（带 warning）。"""
    station = "mingdang1"
    _FakePosClient.item_list = [
        {
            "itemId": "C1",
            "itemName": "豉汁凤爪",
            "itemCode": "5001",
            "price": 25.0,
            "selloutFlg": 1,
            "limitQuantity": 5,
            "salesQuantity": 2,
        }
    ]
    _FakePosClient.item_status = {"sellouts": [], "limits": []}
    fake_db = _FakeDb(_mapping(station, "豉汁凤爪"))

    with caplog.at_level(logging.WARNING, logger="api.pos_menu"):
        response = _mini_client(fake_db, ADMIN).get(
            f"/api/pos/menu/items?station={station}"
        )

    assert response.status_code == 200
    item = response.json()["items"][0]
    assert item["sellout"] is not None
    assert item["sellout"]["typeLabel"] is None
    assert item["limit"] == {"restQuantity": 3.0, "salesQuantity": 2.0}
    messages = [r.getMessage() for r in caplog.records]
    assert any("itemlist 标记沽清" in message for message in messages)
    assert any("itemlist 带限量" in message for message in messages)


def test_items_accepts_real_itemlist_field_shape(pos_env):
    """真机抓包里的字段形状（id / name / code / stdPrice / selloutFlg / limitQuantity=-1）。

    ``.scratch/yintai-pro/revflows/134333_POST_200__..._itemlist.json`` 的原始行没有
    ``itemId`` / ``itemName`` 这些别名，限量未设时 ``limitQuantity`` 是 ``-1``：
    直接按原样喂进来，确认能解析、且 ``-1`` 不会被当成限量。
    """
    station = "shulong"
    _FakePosClient.item_list = [
        {
            "id": "16487600000000267",
            "name": "荔湾鲜虾艇仔粥",
            "code": "401",
            "stdPrice": 28.0,
            "selloutFlg": 0,
            "limitQuantity": -1,
            "itemSizeId": "-1",
        },
        {
            "id": "16487600000000256",
            "name": "古法松软马拉糕",
            "code": "202",
            "stdPrice": 18.0,
            "selloutFlg": 0,
            "limitQuantity": -1,
            "itemSizeId": "-1",
        },
    ]
    _FakePosClient.item_status = {"sellouts": [], "limits": []}
    fake_db = _FakeDb(_mapping(station, "荔湾鲜虾艇仔粥", "古法松软马拉糕"))

    response = _mini_client(fake_db, ADMIN).get(
        f"/api/pos/menu/items?station={station}"
    )

    assert response.status_code == 200
    body = response.json()
    assert [item["itemId"] for item in body["items"]] == [
        "16487600000000267",
        "16487600000000256",
    ]
    first = body["items"][0]
    assert first["name"] == "荔湾鲜虾艇仔粥"
    assert first["code"] == "401"
    assert first["price"] == 28.0
    # limitQuantity=-1 = 未设限量；selloutFlg=0 = 未沽清
    assert first["sellout"] is None and first["limit"] is None
    assert body["selloutCount"] == 0 and body["limitCount"] == 0


def test_items_all_state_null_when_pos_has_none(pos_env):
    station = "xibing"
    _FakePosClient.item_list = [
        {"itemId": "D1", "itemName": "蛋挞", "itemCode": "6001", "price": 8.0}
    ]
    fake_db = _FakeDb(_mapping(station, "蛋挞"))

    body = _mini_client(fake_db, ADMIN).get(f"/api/pos/menu/items?station={station}").json()

    assert body["items"][0]["sellout"] is None
    assert body["items"][0]["limit"] is None
    assert body["selloutCount"] == 0 and body["limitCount"] == 0


def test_items_unknown_station_404_and_missing_param_422(pos_env):
    client = _mini_client(_FakeDb(), ADMIN)
    assert client.get("/api/pos/menu/items?station=not-a-station").status_code == 404
    assert client.get("/api/pos/menu/items").status_code == 422


def test_stations_contract_uses_config_labels(pos_env):
    body = _mini_client(_FakeDb(), ADMIN).get("/api/pos/menu/stations").json()

    assert [row["id"] for row in body["stations"]] == list(KITCHEN_STATIONS)
    labels = {row["id"]: row["label"] for row in body["stations"]}
    assert labels["shulong"] == "熟笼档"
    assert labels["mingdang1"] == "明档1"


# ── 鉴权三态（router 级，mini app） ─────────────────────────────────
def test_router_has_no_router_level_dependency():
    assert pos_menu.router.dependencies == []


def test_every_route_declares_endpoint_level_identity_guard():
    for route in pos_menu.router.routes:
        names = _dependency_names(route.dependant)
        assert "require_any_identity_session" in names, route.path
        assert "_require_menu_operator" in names, route.path


def test_anonymous_is_401_before_pos_client(pos_env):
    client = _mini_client(_FakeDb(), None)
    for path in ("/api/pos/menu/status", "/api/pos/menu/items?station=shulong"):
        response = client.get(path)
        assert response.status_code == 401
        assert response.json() == {"detail": "未授权"}
    assert _FakePosClient.instances == []


def test_staff_without_cap_is_403_on_read_and_write(pos_env):
    _FakePosClient.item_list = [
        {"itemId": "A1", "itemName": "四色时蔬水晶饺", "itemCode": "3008", "price": 28.0}
    ]
    fake_db = _FakeDb(_mapping("shulong", "四色时蔬水晶饺"))
    client = _mini_client(fake_db, STAFF_WITHOUT_CAP)

    read = client.get("/api/pos/menu/items?station=shulong")
    write = client.post("/api/pos/menu/sellout", json={"item_ids": ["A1"]})
    stations = client.get("/api/pos/menu/stations")

    for response in (read, write, stations):
        assert response.status_code == 403
        detail = response.json()["detail"]
        assert "菜品状态" in detail
        assert "花名册" in detail
    assert _FakePosClient.instances == []


def test_staff_with_cap_can_read_and_write(pos_env):
    _FakePosClient.item_list = [
        {"itemId": "A1", "itemName": "四色时蔬水晶饺", "itemCode": "3008", "price": 28.0}
    ]
    _FakePosClient.item_status = {"sellouts": [], "limits": []}
    fake_db = _FakeDb(_mapping("shulong", "四色时蔬水晶饺"))
    client = _mini_client(fake_db, STAFF_WITH_CAP)

    items = client.get("/api/pos/menu/items?station=shulong")
    write = client.post("/api/pos/menu/sellout", json={"item_ids": ["A1"]})

    assert items.status_code == 200
    assert write.status_code == 200
    assert write.json()["confirmed"] is True
    client_calls = _FakePosClient.instances[-1].calls
    assert client_calls == ["refresh", "sellout", "status", "close"]


def test_admin_session_can_read(pos_env):
    _FakePosClient.item_list = []

    response = _mini_client(_FakeDb(), ADMIN).get("/api/pos/menu/status")

    assert response.status_code == 200
    assert response.json()["sellout_count"] == 0


def test_missing_pos_credentials_400(pos_env, monkeypatch):
    monkeypatch.setattr(
        pos_menu.credentials_store, "get_credentials", lambda: None
    )
    client = _mini_client(_FakeDb(), ADMIN)

    response = client.get("/api/pos/menu/status")

    assert response.status_code == 400
    assert response.json()["detail"] == "尚未保存移动银台凭据"


# ── main.py 接线（真实 app，证明 include 层不再挂管理端门） ────────────
def test_main_app_pos_menu_routes_are_endpoint_guarded():
    import main

    seen: set[str] = set()
    for route in main.app.routes:
        path = getattr(route, "path", "")
        if path not in _ALL_ROUTES:
            continue
        seen.add(path)
        names = _dependency_names(route.dependant)
        # include 层若重新挂 verify_admin_token，员工会话会先被拒成 401
        assert "verify_admin_token" not in names, path
        assert "require_any_identity_session" in names, path
    assert seen == set(_ALL_ROUTES)


def test_main_app_anonymous_401(pos_env):
    import main

    response = TestClient(main.app).get("/api/pos/menu/status")

    assert response.status_code == 401
    assert response.json() == {"detail": "未授权"}


def test_main_app_staff_without_cap_403(pos_env, monkeypatch):
    import main

    monkeypatch.setitem(
        main.app.dependency_overrides, require_any_identity_session, lambda: STAFF_WITHOUT_CAP
    )
    response = TestClient(main.app).post(
        "/api/pos/menu/sellout", json={"item_ids": ["A1"]}
    )

    assert response.status_code == 403
    assert _FakePosClient.instances == []


def test_main_app_staff_with_cap_gets_through(pos_env, monkeypatch):
    import main

    _FakePosClient.item_list = [
        {"itemId": "A1", "itemName": "四色时蔬水晶饺", "itemCode": "3008", "price": 28.0}
    ]
    fake_db = _FakeDb(_mapping("shulong", "四色时蔬水晶饺"))
    monkeypatch.setitem(
        main.app.dependency_overrides, require_any_identity_session, lambda: STAFF_WITH_CAP
    )
    monkeypatch.setitem(main.app.dependency_overrides, get_db, lambda: fake_db)

    response = TestClient(main.app).get("/api/pos/menu/items?station=shulong")

    assert response.status_code == 200
    assert [item["itemId"] for item in response.json()["items"]] == ["A1"]
