#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""移动银台取数客户端：解析、鉴权失效识别、凭据读取。"""

import unittest

import httpx

from scraper.yintai_client import (
    YintaiAuthError,
    YintaiClient,
    YintaiCredentials,
    parse_point_states,
)

CREDS = YintaiCredentials(
    base_url="https://shop.example.com",
    dev_id="dev-1",
    access_key="ak-1",
    access_token="at-1",
    dev_code="097",
    user_id="1001",
)


def _client_with(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class ParsePointStatesTest(unittest.TestCase):
    def test_occupied_and_free_tables(self):
        payload = {
            "result": 1,
            "data": {
                "pointList": [
                    {
                        "pointId": "p1",
                        "pointName": "1",
                        "pointCode": "1",
                        "areaId": "a1",
                        "pointState": 1,
                        "defCapacity": 4,
                        "progressOfServingDishes": "0/0",
                    },
                    {
                        "pointId": "p2",
                        "pointName": "2",
                        "pointCode": "2",
                        "areaId": "a1",
                        "pointState": 2,
                        "openTime": "2026-10-29T13:42:44.261",
                        "peopleqty": 2,
                        "lastTotal": 12.0,
                        "bsId": "bs-9",
                        "progressOfServingDishes": "0/6",
                        "isVIP": 1,
                        "defCapacity": 4,
                    },
                ]
            },
        }

        states = parse_point_states(payload)

        self.assertEqual(len(states), 2)
        free, busy = states
        self.assertFalse(free.is_occupied)
        self.assertEqual(free.point_name, "1")
        self.assertEqual(free.capacity, 4)

        self.assertTrue(busy.is_occupied)
        self.assertEqual(busy.people_qty, 2)
        self.assertEqual(busy.last_total, 12.0)
        self.assertEqual(busy.bill_id, "bs-9")
        self.assertEqual(busy.serving_progress, "0/6")
        self.assertTrue(busy.is_vip)

    def test_empty_list(self):
        self.assertEqual(parse_point_states({"result": 1, "data": {"pointList": []}}), [])

    def test_missing_data_is_empty(self):
        self.assertEqual(parse_point_states({"result": 1}), [])


class YintaiClientTest(unittest.IsolatedAsyncioTestCase):
    async def test_fetch_point_states_sends_auth_headers(self):
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["path"] = request.url.path
            seen["accesskey"] = request.headers.get("accesskey")
            seen["devid"] = request.headers.get("devid")
            seen["accesstoken"] = request.headers.get("accesstoken")
            body = {
                "result": 1,
                "data": {
                    "pointList": [
                        {
                            "pointId": "p2",
                            "pointName": "2",
                            "pointCode": "2",
                            "areaId": "a1",
                            "pointState": 2,
                            "openTime": "2026-10-29T13:42:44",
                            "bsId": "bs-9",
                        }
                    ]
                },
            }
            return httpx.Response(200, json=body)

        client = YintaiClient(CREDS, client=_client_with(handler))
        states = await client.fetch_point_states()

        self.assertTrue(seen["path"].endswith("/mobiledevices/querypointlist"))
        self.assertEqual(seen["accesskey"], "ak-1")
        self.assertEqual(seen["devid"], "dev-1")
        self.assertEqual(seen["accesstoken"], "at-1")
        self.assertEqual(len(states), 1)
        self.assertTrue(states[0].is_occupied)

    async def test_auth_error_hint_raises_auth_error(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"result": -1, "msg": "客位档案生成失败，加密信息不正确，请重启APP重试"})

        client = YintaiClient(CREDS, client=_client_with(handler))
        with self.assertRaises(YintaiAuthError):
            await client.fetch_point_states()

    async def test_business_error_raises_plain_error(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"result": -1, "msg": "营业日未开班"})

        client = YintaiClient(CREDS, client=_client_with(handler))
        with self.assertRaises(Exception) as ctx:
            await client.fetch_point_states()
        self.assertNotIsInstance(ctx.exception, YintaiAuthError)

    async def test_http_500_raises(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, text="boom")

        client = YintaiClient(CREDS, client=_client_with(handler))
        with self.assertRaises(Exception):
            await client.fetch_point_states()

    async def test_regdev_without_token_headers(self):
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["accesskey"] = request.headers.get("accesskey")
            seen["devid"] = request.headers.get("devid")
            return httpx.Response(200, json={"result": 1, "data": {"devCode": "097", "shopName": "猎德店"}})

        client = YintaiClient(CREDS, client=_client_with(handler))
        data = await client.regdev()

        self.assertIsNone(seen["accesskey"])
        self.assertEqual(seen["devid"], "dev-1")
        self.assertEqual(data["devCode"], "097")


class FromBundleTest(unittest.TestCase):
    def _bundle(self, extra):
        class B:
            pass

        b = B()
        b.extra = extra
        return b

    def test_reads_nested_section(self):
        creds = YintaiCredentials.from_bundle(
            self._bundle(
                {
                    "yintai": {
                        "base_url": "https://shop.example.com/",
                        "dev_id": "d",
                        "access_key": "k",
                        "access_token": "t",
                        "user_id": "9",
                    }
                }
            )
        )
        self.assertEqual(creds.base_url, "https://shop.example.com")
        self.assertEqual(creds.user_id, "9")

    def test_missing_fields_raise(self):
        with self.assertRaises(YintaiAuthError) as ctx:
            YintaiCredentials.from_bundle(self._bundle({}))
        self.assertIn("access_key", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()


class UnsafeEndpointGuardTest(unittest.IsolatedAsyncioTestCase):
    """防回归：写接口必须被客户端拦截。

    背景：2026-10-29 把 ``posserial``（实为**结班**）当查询接口调用，
    门店班次被结掉，之后所有设备登录都报「POS 尚未开班」，
    需要收银台关掉收银软件重开才恢复。
    """

    def _client(self):
        from scraper.yintai_client import YintaiClient, YintaiCredentials

        return YintaiClient(
            YintaiCredentials(
                base_url="https://example.invalid",
                dev_id="a" * 32,
                access_key="k",
                access_token="t",
            )
        )

    async def test_posserial_is_rejected(self):
        from scraper.yintai_client import YintaiUnsafeCallError

        client = self._client()
        with self.assertRaises(YintaiUnsafeCallError) as ctx:
            await client._post("/mobiledevices/posserial", {})
        msg = str(ctx.exception)
        self.assertIn("posserial", msg)
        self.assertIn("结班", msg)

    async def test_known_writes_are_rejected(self):
        from scraper.yintai_client import YintaiUnsafeCallError

        for endpoint in ("settle", "cancelsettle", "addorder", "cancelorder",
                         "wipezero", "openbill", "bindselectpos",
                         "checkandopenclass", "unbindpos", "printsettledbill"):
            with self.subTest(endpoint=endpoint):
                with self.assertRaises(YintaiUnsafeCallError):
                    await self._client()._post(f"/mobiledevices/{endpoint}", {})

    async def test_unknown_endpoint_is_rejected_by_default(self):
        from scraper.yintai_client import YintaiUnsafeCallError

        with self.assertRaises(YintaiUnsafeCallError) as ctx:
            await self._client()._post("/mobiledevices/some_new_thing", {})
        self.assertIn("未登记为只读接口", str(ctx.exception))

    def test_read_only_whitelist_covers_scraper_needs(self):
        from scraper.yintai_client import READ_ONLY_ENDPOINTS

        for endpoint in ("querypointlist", "mergebillview", "querywuuorder",
                         "itemlist", "regdev", "getversion", "login", "archupdate"):
            with self.subTest(endpoint=endpoint):
                self.assertIn(endpoint, READ_ONLY_ENDPOINTS)

    def test_posserial_never_whitelisted(self):
        from scraper.yintai_client import READ_ONLY_ENDPOINTS

        self.assertNotIn("posserial", READ_ONLY_ENDPOINTS)


class BillPayloadTypeTest(unittest.IsolatedAsyncioTestCase):
    """防回归：``mergebillview`` 的 pointId / bsId 必须传数字。

    服务端做 Long 强转，传字符串会报
    ``java.lang.String cannot be cast to java.lang.Long``（2026-10-29 实测）。
    """

    async def test_point_id_and_bs_id_are_sent_as_ints(self):
        from scraper.yintai_client import YintaiClient, YintaiCredentials

        captured = {}

        class _Fake(YintaiClient):
            async def _post(self, path, payload, *, with_token=True, allow_unsafe=False):
                captured["path"] = path
                captured["payload"] = payload
                return {"result": 1, "data": {"itemList": []}}

        client = _Fake(
            YintaiCredentials(
                base_url="https://example.invalid",
                dev_id="a" * 32,
                access_key="k",
                access_token="t",
                dev_code="120",
                user_id="16487600000000309",
            )
        )
        await client.fetch_bill_items("16487600000000698", "1667681000046620")
        params = captured["payload"]["params"]
        self.assertIsInstance(params["pointId"], int)
        self.assertIsInstance(params["bsId"], int)
        self.assertEqual(params["pointId"], 16487600000000698)
        self.assertEqual(params["bsId"], 1667681000046620)


class FetchItemStatusTest(unittest.IsolatedAsyncioTestCase):
    """沽清/限量状态读取（2026-12-12 实测接口）。

    两个接口都要求业务参数放在 ``params`` 里并带 ``devCode``；平铺到顶层会得到
    「请求参数不能为空」。这里锁住请求形状，并确认返回值按 key 拆开。
    """

    def _make(self, captured):
        from scraper.yintai_client import YintaiClient, YintaiCredentials

        class _Fake(YintaiClient):
            async def _post(self, path, payload, *, with_token=True, allow_unsafe=False):
                captured.append((path.rsplit("/", 1)[-1], payload, allow_unsafe))
                if path.endswith("/itemsellout"):
                    return {"result": 1, "data": {"itemSellouts": [{"itemId": "1", "itemName": "甲"}]}}
                return {
                    "result": 1,
                    "data": {"itemLimits": [{"itemId": "2", "itemName": "乙", "restQuantity": 3.0}]},
                }

        return _Fake(
            YintaiCredentials(
                base_url="https://example.invalid",
                dev_id="a" * 32,
                access_key="k",
                access_token="t",
                dev_code="135",
                user_id="16487600000000309",
            )
        )

    async def test_reads_sellouts_and_limits_with_params_wrapper(self):
        captured: list = []
        status = await self._make(captured).fetch_item_status()

        self.assertEqual([c[0] for c in captured], ["itemsellout", "itemlimit"])
        for _endpoint, payload, _unsafe in captured:
            # 业务参数必须在 params 里，且设备上下文齐全
            self.assertIn("params", payload)
            self.assertEqual(payload["devCode"], "135")
            self.assertEqual(payload["devId"], "a" * 32)
            self.assertIsInstance(payload["userId"], int)

        self.assertEqual([r["itemName"] for r in status["sellouts"]], ["甲"])
        self.assertEqual([r["itemName"] for r in status["limits"]], ["乙"])

    async def test_limits_expose_remaining_and_sold(self):
        captured: list = []
        status = await self._make(captured).fetch_item_status()
        row = status["limits"][0]
        self.assertEqual(row["restQuantity"], 3.0)


class SelloutSubmitGuardTest(unittest.IsolatedAsyncioTestCase):
    """提交类接口必须仍在白名单外，避免误改门店售罄状态。"""

    async def test_submit_endpoints_are_not_whitelisted(self):
        from scraper.yintai_client import READ_ONLY_ENDPOINTS

        for name in ("itemselloutsubmit", "itemlimitsubmit", "stopfood"):
            self.assertNotIn(name, READ_ONLY_ENDPOINTS, f"{name} 不应进入只读白名单")

    async def test_query_endpoints_are_whitelisted(self):
        from scraper.yintai_client import READ_ONLY_ENDPOINTS

        for name in ("itemsellout", "itemlimit", "itemlist"):
            self.assertIn(name, READ_ONLY_ENDPOINTS)


class SubmitItemSelloutTest(unittest.IsolatedAsyncioTestCase):
    """沽清 / 解除沽清的请求形状（2026-12-12 抓包实测）。

    真机抓到的关键是字段名与字段集：

    - 沽清走 ``params.newItemSellouts[]``，每项带
      ``itemId / itemSizeId / modifyTime / selloutReasonId / type``，**没有 selloutFlg**；
    - 解除走 ``params.ids[]``，每项只有 ``itemId / itemSizeId / modifyTime``。

    早期用 ``itemSellouts`` + ``selloutFlg`` 服务端会回「沽清成功」却不生效
    （连不存在的 itemId 也回成功），所以这里把正确形状锁死。
    """

    def _make(self, captured):
        from scraper.yintai_client import YintaiClient, YintaiCredentials

        class _Fake(YintaiClient):
            async def _post(self, path, payload, *, with_token=True, allow_unsafe=False):
                captured.append((path.rsplit("/", 1)[-1], payload, allow_unsafe))
                return {"result": 1, "msg": "沽清成功"}

        return _Fake(
            YintaiCredentials(
                base_url="https://example.invalid",
                dev_id="b" * 32,
                access_key="k",
                access_token="t",
                dev_code="161",
                user_id="16487600000000309",
            )
        )

    async def test_sellout_uses_new_item_sellouts(self):
        captured: list = []
        await self._make(captured).submit_item_sellout(
            [{"itemId": "16487600000000219"}], sellout=True
        )
        endpoint, payload, unsafe = captured[0]

        self.assertEqual(endpoint, "itemselloutsubmit")
        self.assertTrue(unsafe, "写操作必须显式 allow_unsafe")
        self.assertEqual(payload["devCode"], "161")
        self.assertIsInstance(payload["userId"], int)

        rows = payload["params"]["newItemSellouts"]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["itemId"], "16487600000000219")
        self.assertEqual(row["itemSizeId"], "-1")
        self.assertEqual(row["selloutReasonId"], 22)
        self.assertEqual(row["type"], 2)
        self.assertNotIn("selloutFlg", row)
        # modifyTime 是毫秒时间戳（13 位），不是秒
        self.assertGreater(row["modifyTime"], 10**12)

    async def test_remove_uses_ids_and_drops_reason(self):
        captured: list = []
        await self._make(captured).submit_item_sellout(
            [{"itemId": "16487600000000219"}], sellout=False
        )
        _endpoint, payload, _unsafe = captured[0]

        self.assertIn("ids", payload["params"])
        self.assertNotIn("newItemSellouts", payload["params"])
        row = payload["params"]["ids"][0]
        self.assertEqual(set(row), {"itemId", "itemSizeId", "modifyTime"})

    async def test_missing_item_id_is_rejected_locally(self):
        from scraper.yintai_client import YintaiError

        captured: list = []
        with self.assertRaises(YintaiError):
            await self._make(captured).submit_item_sellout([{"itemSizeId": "-1"}], sellout=True)
        self.assertEqual(captured, [], "参数不合法时不应发出请求")


class SubmitItemLimitTest(unittest.IsolatedAsyncioTestCase):
    """限量设置 / 解除的请求形状（2026-12-12 抓包实测）。

    与沽清不同：字段叫 ``sizeId``（不是 ``itemSizeId``），且必须带
    ``isFullUpload: 1``；设置走 ``newItemLimits``、解除走 ``ids``，
    互斥的那一侧要显式给空数组而不是省略。
    """

    def _make(self, captured):
        from scraper.yintai_client import YintaiClient, YintaiCredentials

        class _Fake(YintaiClient):
            async def _post(self, path, payload, *, with_token=True, allow_unsafe=False):
                captured.append((path.rsplit("/", 1)[-1], payload, allow_unsafe))
                return {"result": 1, "msg": "成功"}

        return _Fake(
            YintaiCredentials(
                base_url="https://example.invalid",
                dev_id="c" * 32,
                access_key="k",
                access_token="t",
                dev_code="161",
                user_id="16487600000000309",
            )
        )

    async def test_set_limit_shape(self):
        captured: list = []
        await self._make(captured).submit_item_limit(
            [{"itemId": "16487600000000219", "restQuantity": 3}], limit=True
        )
        endpoint, payload, unsafe = captured[0]

        self.assertEqual(endpoint, "itemlimitsubmit")
        self.assertTrue(unsafe)
        params = payload["params"]
        self.assertEqual(params["ids"], [])
        self.assertEqual(params["isFullUpload"], 1)

        row = params["newItemLimits"][0]
        self.assertEqual(row["sizeId"], "-1")
        self.assertNotIn("itemSizeId", row)
        self.assertEqual(row["restQuantity"], 3.0)
        self.assertEqual(row["timeSettings"], [])
        self.assertFalse(row["isAutoRestore"])

    async def test_remove_limit_uses_ids_with_sales_quantity(self):
        captured: list = []
        await self._make(captured).submit_item_limit(
            [{"itemId": "16487600000000219", "restQuantity": 1, "salesQuantity": 2}], limit=False
        )
        _endpoint, payload, _unsafe = captured[0]

        params = payload["params"]
        self.assertEqual(params["newItemLimits"], [])
        row = params["ids"][0]
        self.assertEqual(set(row), {"itemId", "sizeId", "restQuantity", "salesQuantity"})
        self.assertEqual(row["salesQuantity"], 2.0)




class FetchMethodSelloutsTest(unittest.IsolatedAsyncioTestCase):
    """做法沽清状态读取（2026-12-12 实测接口）。

    ``methodselloutview`` 返回的是**全部做法**（每条带 ``isSellout`` 布尔位），
    不是只返回已沽清的那些 —— 与菜品沽清的 ``itemsellout`` 语义不同。
    响应里的 ``maxModifyTime`` 是提交时的版本锚点，必须一起带出来。
    """

    def _make(self, captured, body):
        from scraper.yintai_client import YintaiClient, YintaiCredentials

        class _Fake(YintaiClient):
            async def _post(self, path, payload, *, with_token=True, allow_unsafe=False):
                captured.append((path.rsplit("/", 1)[-1], payload, allow_unsafe))
                return body

        return _Fake(
            YintaiCredentials(
                base_url="https://example.invalid",
                dev_id="d" * 32,
                access_key="k",
                access_token="t",
                dev_code="161",
                user_id="16487600000000309",
            )
        )

    async def test_returns_methods_and_anchor(self):
        captured: list = []
        data = await self._make(
            captured,
            {
                "result": 1,
                "data": {
                    "methods": [
                        {"id": "1", "name": "打包", "parentId": "9", "isSellout": True},
                        {"id": "2", "name": "免葱", "parentId": "9", "isSellout": False},
                    ],
                    "maxModifyTime": "2026-12-12T12:25:48.034",
                },
            },
        ).fetch_method_sellouts()

        self.assertEqual(captured[0][0], "methodselloutview")
        self.assertFalse(captured[0][2], "只读接口不该走 allow_unsafe")
        self.assertEqual(len(data["methods"]), 2)
        self.assertEqual(data["maxModifyTime"], "2026-12-12T12:25:48.034")

    async def test_missing_anchor_is_none_not_crash(self):
        captured: list = []
        data = await self._make(captured, {"result": 1, "data": {"methods": []}}).fetch_method_sellouts()
        self.assertEqual(data["methods"], [])
        self.assertIsNone(data["maxModifyTime"])


class SubmitMethodSelloutTest(unittest.IsolatedAsyncioTestCase):
    """做法沽清 / 解除的请求形状（2026-12-12 抓包实测）。

    - 沽清走 ``params.addMethods[]``，每项 ``{methodId, methodTypeId, type}``，
      ``deleteMethods`` 显式给空数组；
    - 解除走 ``params.deleteMethods[]``，每项只有 ``{methodId, methodTypeId}``；
    - 两者都必须带 ``maxModifyTime``，值来自 :meth:`fetch_method_sellouts`。
    """

    ANCHOR = "2026-12-12T12:25:48.034"

    def _make(self, captured):
        from scraper.yintai_client import YintaiClient, YintaiCredentials

        class _Fake(YintaiClient):
            async def _post(self, path, payload, *, with_token=True, allow_unsafe=False):
                captured.append((path.rsplit("/", 1)[-1], payload, allow_unsafe))
                return {"result": 1, "msg": "成功"}

        return _Fake(
            YintaiCredentials(
                base_url="https://example.invalid",
                dev_id="e" * 32,
                access_key="k",
                access_token="t",
                dev_code="161",
                user_id="16487600000000309",
            )
        )

    async def test_sellout_uses_add_methods(self):
        captured: list = []
        await self._make(captured).submit_method_sellout(
            [{"methodId": "556", "methodTypeId": "506"}], sellout=True, max_modify_time=self.ANCHOR
        )
        endpoint, payload, unsafe = captured[0]

        self.assertEqual(endpoint, "methodselloutsubmit")
        self.assertTrue(unsafe, "写操作必须显式 allow_unsafe")
        params = payload["params"]
        self.assertEqual(params["maxModifyTime"], self.ANCHOR)
        self.assertEqual(params["deleteMethods"], [])
        row = params["addMethods"][0]
        self.assertEqual(set(row), {"methodId", "methodTypeId", "type"})
        self.assertEqual(row["type"], 2)

    async def test_remove_uses_delete_methods_without_type(self):
        captured: list = []
        await self._make(captured).submit_method_sellout(
            [{"methodId": "556", "methodTypeId": "506"}], sellout=False, max_modify_time=self.ANCHOR
        )
        _endpoint, payload, _unsafe = captured[0]

        params = payload["params"]
        self.assertEqual(params["addMethods"], [])
        row = params["deleteMethods"][0]
        self.assertEqual(set(row), {"methodId", "methodTypeId"})

    async def test_missing_anchor_is_rejected_locally(self):
        from scraper.yintai_client import YintaiError

        captured: list = []
        with self.assertRaises(YintaiError):
            await self._make(captured).submit_method_sellout(
                [{"methodId": "556", "methodTypeId": "506"}], sellout=True, max_modify_time=""
            )
        self.assertEqual(captured, [], "缺 maxModifyTime 时不应发出请求")

    async def test_missing_method_type_is_rejected_locally(self):
        from scraper.yintai_client import YintaiError

        captured: list = []
        with self.assertRaises(YintaiError):
            await self._make(captured).submit_method_sellout(
                [{"methodId": "556"}], sellout=True, max_modify_time=self.ANCHOR
            )
        self.assertEqual(captured, [])

class LoginSessionRecoveryTest(unittest.IsolatedAsyncioTestCase):
    """防回归：业务会话丢失（「请先登录」）必须重登，换票治不了。

    2026-12-13 实测：只换 accesstoken 时 ``querypointlist`` 永远回
    「查询客位列表失败，请先登录」；完整 ``mobiledevices/login`` 后立刻恢复。
    """

    def test_hint_classification(self):
        from scraper.yintai_client import (
            _looks_like_login_problem,
            _looks_like_token_problem,
        )

        self.assertTrue(_looks_like_login_problem("查询客位列表失败，请先登录"))
        self.assertFalse(_looks_like_token_problem("查询客位列表失败，请先登录"))
        self.assertTrue(_looks_like_token_problem("APP版本过低，请升级！"))

    async def test_login_problem_without_relogin_raises_need_login(self):
        from scraper.yintai_client import YintaiNeedLoginError

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"result": -1, "msg": "查询客位列表失败，请先登录"})

        client = YintaiClient(CREDS, client=_client_with(handler))
        with self.assertRaises(YintaiNeedLoginError):
            await client.fetch_point_states()

    async def test_login_problem_relogins_once_and_retries(self):
        calls = {"relogin": 0}
        tokens: list[str | None] = []
        fresh = YintaiCredentials(
            base_url=CREDS.base_url,
            dev_id=CREDS.dev_id,
            access_key=CREDS.access_key,
            access_token="at-2",
            dev_code=CREDS.dev_code,
            user_id=CREDS.user_id,
        )

        async def relogin() -> YintaiCredentials:
            calls["relogin"] += 1
            return fresh

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/querypointlist"):
                tokens.append(request.headers.get("accesstoken"))
                if len(tokens) == 1:
                    return httpx.Response(200, json={"result": -1, "msg": "请先登录"})
                return httpx.Response(200, json={"result": 1, "data": {"pointList": []}})
            return httpx.Response(200, json={"result": 1, "data": {}})

        client = YintaiClient(CREDS, client=_client_with(handler), relogin=relogin)
        states = await client.fetch_point_states()

        self.assertEqual(states, [])
        self.assertEqual(calls["relogin"], 1)
        self.assertEqual(tokens, ["at-1", "at-2"])

    async def test_version_too_low_refreshes_token_without_relogin(self):
        calls = {"relogin": 0, "refresh": 0, "point": 0}
        tokens: list[str | None] = []

        async def relogin() -> YintaiCredentials:
            calls["relogin"] += 1
            return CREDS

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("/getaccesstokenforinside"):
                calls["refresh"] += 1
                return httpx.Response(200, json={"result": 1, "data": {"accessToken": "at-new"}})
            if path.endswith("/querypointlist"):
                calls["point"] += 1
                tokens.append(request.headers.get("accesstoken"))
                if calls["point"] == 1:
                    return httpx.Response(200, json={"result": -1, "msg": "APP版本过低，请升级！"})
                return httpx.Response(200, json={"result": 1, "data": {"pointList": []}})
            return httpx.Response(200, json={"result": 1, "data": {}})

        client = YintaiClient(CREDS, client=_client_with(handler), relogin=relogin)
        await client.fetch_point_states()

        self.assertEqual(calls["relogin"], 0, "版本过低只换票，不重登")
        self.assertEqual(calls["refresh"], 1)
        self.assertEqual(tokens, ["at-1", "at-new"])
