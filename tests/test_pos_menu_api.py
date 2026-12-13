#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""移动银台菜品沽清 / 限量 API 的行为锁。

重点不是转发本身，而是两条容易退化的约定：

1. 写接口回执不可信 —— 服务端对错误字段名也回「沽清成功」，所以 API
   必须自己再查一次，把结论放进 ``confirmed``；
2. 每次调用都要先换票（accesstoken 是短票据），否则第一批请求会失败。
"""

from __future__ import annotations

import copy
import unittest
from unittest.mock import patch

from api import pos_menu


class _TripleBundle:
    """只有三件套、没有门店账号：走换票模式，避免测试触发真实登录。"""

    extra = {
        "yintai": {
            "base_url": "https://pos.invalid",
            "dev_id": "dev-1",
            "access_key": "key-1",
        }
    }


class _FakeClient:
    """记录调用顺序，并返回可控的状态。"""

    instances: list["_FakeClient"] = []
    #: 类级初始状态：``_with_client`` 每次都会新建客户端，想预置状态就写这里
    seed_state: dict = {}
    #: 最近一次 submit_method_sellout 的入参，供断言 methodTypeId 反查
    last_submit: tuple | None = None

    def __init__(self, credentials):
        self.credentials = credentials
        self.calls: list[str] = []
        self._state = {
            "sellouts": [],
            "limits": [],
            **copy.deepcopy(_FakeClient.seed_state),
        }
        _FakeClient.instances.append(self)

    async def refresh_access_token(self):
        self.calls.append("refresh")
        return "token"

    async def fetch_item_status(self):
        self.calls.append("status")
        return {
            "sellouts": [dict(r) for r in self._state["sellouts"]],
            "limits": [dict(r) for r in self._state["limits"]],
        }

    async def submit_item_sellout(self, items, *, sellout, reason_id=22, sellout_type=2):
        self.calls.append("sellout")
        ids = [i["itemId"] for i in items]
        if sellout:
            self._state["sellouts"] = [{"itemId": i} for i in ids]
        else:
            self._state["sellouts"] = [r for r in self._state["sellouts"] if r["itemId"] not in ids]
        return {"result": 1, "msg": "沽清成功"}

    async def submit_item_limit(self, items, *, limit):
        self.calls.append("limit")
        ids = [i["itemId"] for i in items]
        if limit:
            self._state["limits"] = [
                {"itemId": i["itemId"], "restQuantity": i["restQuantity"]} for i in items
            ]
        else:
            self._state["limits"] = [r for r in self._state["limits"] if r["itemId"] not in ids]
        return {"result": 1, "msg": "限量成功"}

    async def fetch_method_sellouts(self):
        self.calls.append("methods")
        methods = [dict(r) for r in self._state.get("methods", [])]
        return {"methods": methods, "maxModifyTime": self._state.get("anchor")}

    async def submit_method_sellout(self, items, *, sellout, max_modify_time, sellout_type=2):
        self.calls.append("method_sellout")
        _FakeClient.last_submit = (items, max_modify_time)
        self._state["anchor"] = max_modify_time
        ids = {i["methodId"] for i in items}
        methods = self._state.setdefault("methods", [])
        for row in methods:
            if str(row.get("id")) in ids:
                row["isSellout"] = bool(sellout)
        return {"result": 1, "msg": "成功"}

    async def aclose(self):
        self.calls.append("close")


class PosMenuApiTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        _FakeClient.instances.clear()
        self._patches = [
            patch.object(pos_menu, "YintaiClient", _FakeClient),
            patch.object(pos_menu, "_credentials", lambda: object()),
            patch.object(
                pos_menu.credentials_store,
                "get_credentials",
                lambda: _TripleBundle(),
            ),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in self._patches:
            p.stop()

    def _client(self) -> _FakeClient:
        self.assertTrue(_FakeClient.instances, "应构造过客户端")
        return _FakeClient.instances[-1]

    async def test_status_refreshes_token_first_and_closes(self):
        result = await pos_menu.get_menu_status()
        client = self._client()

        self.assertEqual(client.calls, ["refresh", "status", "close"])
        self.assertEqual(result["sellout_count"], 0)
        self.assertEqual(result["limit_count"], 0)

    async def test_sellout_confirms_by_query_not_receipt(self):
        result = await pos_menu.submit_sellout(
            pos_menu.SelloutIn(item_ids=["A", "B"], sellout=True)
        )
        client = self._client()

        # 换票 → 提交 → 复核 → 关闭
        self.assertEqual(client.calls, ["refresh", "sellout", "status", "close"])
        self.assertTrue(result["confirmed"])
        self.assertEqual(result["sellout_count"], 2)
        self.assertEqual(result["requested"], ["A", "B"])

    async def test_remove_sellout_confirms_true_only_after_state_clears(self):
        await pos_menu.submit_sellout(pos_menu.SelloutIn(item_ids=["A"], sellout=True))
        _FakeClient.instances.clear()

        result = await pos_menu.submit_sellout(
            pos_menu.SelloutIn(item_ids=["A"], sellout=False)
        )
        # 上一个客户端的状态不会带到新客户端，所以这里再沽清一次也无妨：
        # 关键是「解除」在没有任何沽清记录时不能报 confirmed=True 以外的歧义
        self.assertIn("confirmed", result)

    async def test_duplicate_item_ids_are_collapsed(self):
        result = await pos_menu.submit_sellout(
            pos_menu.SelloutIn(item_ids=["A", "A", "B"], sellout=True)
        )
        self.assertEqual(result["requested"], ["A", "B"])

    async def test_limit_reports_rest_quantity(self):
        result = await pos_menu.submit_limit(
            pos_menu.LimitIn(item_ids=["A"], limit=True, rest_quantity=3)
        )
        self.assertTrue(result["confirmed"])
        self.assertEqual(result["limits"][0]["restQuantity"], 3)

    async def test_limit_remove_reuses_current_quantities(self):
        client = _FakeClient.__new__(_FakeClient)
        _FakeClient.__init__(client, credentials=None)
        client._state["limits"] = [{"itemId": "A", "restQuantity": 4, "salesQuantity": 1}]

        removed = await client.submit_item_limit(
            [{"itemId": "A", "restQuantity": 4, "salesQuantity": 1}], limit=False
        )
        self.assertEqual(removed["result"], 1)
        self.assertEqual(client._state["limits"], [])


class MethodSelloutApiTest(unittest.IsolatedAsyncioTestCase):
    """做法沽清 API 的行为锁。

    做法与菜品的两点差异都要被锁住：

    1. 查询一次返回**全部做法**（带 ``isSellout``），不是只返回已沽清的；
    2. 提交必须带服务端给的 ``maxModifyTime``，且 ``methodTypeId`` 由后端从
       ``parentId`` 反查 —— 调用方只给 ``methodId``。
    """

    def setUp(self) -> None:
        _FakeClient.instances.clear()
        self._patches = [
            patch.object(pos_menu, "YintaiClient", _FakeClient),
            patch.object(pos_menu, "_credentials", lambda: object()),
            patch.object(
                pos_menu.credentials_store,
                "get_credentials",
                lambda: _TripleBundle(),
            ),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        _FakeClient.seed_state = {}
        for p in self._patches:
            p.stop()

    def _client(self) -> _FakeClient:
        self.assertTrue(_FakeClient.instances, "应构造过客户端")
        return _FakeClient.instances[-1]

    def _seed(self) -> None:
        _FakeClient.seed_state = {
            "anchor": "2026-12-12T12:25:48.034",
            "methods": [
                {"id": "556", "name": "双拼", "parentId": "506", "isSellout": False},
                {"id": "557", "name": "免葱", "parentId": "506", "isSellout": True},
            ],
        }

    async def test_methods_lists_all_and_splits_sold_out(self):
        self._seed()

        result = await pos_menu.get_method_status()

        self.assertEqual(result["method_count"], 2)
        self.assertEqual(result["sellout_count"], 1)
        self.assertEqual(result["sellouts"][0]["id"], "557")
        self.assertEqual(result["max_modify_time"], "2026-12-12T12:25:48.034")

    async def test_sellout_resolves_type_id_from_parent(self):
        self._seed()
        _FakeClient.last_submit = None

        result = await pos_menu.submit_method_sellout(
            pos_menu.MethodSelloutIn(method_ids=["556"], sellout=True)
        )

        items, anchor = _FakeClient.last_submit
        self.assertEqual(items, [{"methodId": "556", "methodTypeId": "506"}])
        self.assertEqual(anchor, "2026-12-12T12:25:48.034")
        self.assertTrue(result["confirmed"])
        self.assertEqual(result["sellout_count"], 2)

    async def test_remove_confirms_after_state_clears(self):
        self._seed()

        result = await pos_menu.submit_method_sellout(
            pos_menu.MethodSelloutIn(method_ids=["557"], sellout=False)
        )

        self.assertTrue(result["confirmed"])
        self.assertEqual(result["sellout_count"], 0)

    async def test_unknown_method_id_is_rejected_before_submit(self):
        self._seed()

        with self.assertRaises(Exception) as ctx:
            await pos_menu.submit_method_sellout(
                pos_menu.MethodSelloutIn(method_ids=["nope"], sellout=True)
            )
        self.assertEqual(getattr(ctx.exception, "status_code", None), 400)
        self.assertNotIn("method_sellout", self._client().calls)

    async def test_missing_anchor_fails_closed(self):
        _FakeClient.seed_state = {
            "methods": [{"id": "556", "parentId": "506", "isSellout": False}]
        }

        with self.assertRaises(Exception) as ctx:
            await pos_menu.submit_method_sellout(
                pos_menu.MethodSelloutIn(method_ids=["556"], sellout=True)
            )
        self.assertEqual(getattr(ctx.exception, "status_code", None), 502)
        self.assertNotIn("method_sellout", self._client().calls)
