#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""移动银台 Pro（商龙餐饮7 收银端）取数客户端。

2026-10-29 抓包实测的结论（详见 docs/pos/YINTAI_API.md）：

- 数据源是**门店自建服务器**（形如 ``https://<门店>.nat.tcsl.com.cn``），
  接口前缀 ``/cy7/canyin/ordererreceive/mobiledevices/``。
- 取数需要三个请求头（**不需要浏览器**）：

    ``accesskey``    设备级持久值，App 本地保存；App 重启、重走注册流程都不变，
                     只有「设备重新注册」（重装 / 清数据）才会换新并令旧值作废。
    ``accesstoken``  JWT，由 ``getaccesstokenforinside`` 下发。
    ``devid``        设备指纹。

- **只有三件套不够**（2026-12-13 实测）：``querypointlist`` / ``itemlist`` 这些
  业务接口要的是 ``mobiledevices/login`` 建立的**业务会话**；只换 accesstoken
  时换票本身永远成功，业务接口却一直回「查询客位列表失败，请先登录」。
  完整登录要门店账号（user_name / password），由 ``scraper.yintai_gateway``
  统一缓存；客户端收到「请先登录」时会通过 ``relogin`` 回调重登一次。

- 因此正常的复用姿势是「抓一次、长期用」；一旦返回
  ``加密信息不正确`` / ``设备ID为空``，先确认抄的不是 ``getversion`` 那个 16 字节
  占位 key（App 启动第一个请求带的就是它，用它对业务接口必然报错），
  再确认设备没被清数据；两者都排除才说明这组三件套作废，需要用 App 重新抓。

本模块只做取数，不改动既有的 cy7mm 采集链路。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Mapping, Optional, Sequence

import httpx

logger = logging.getLogger(__name__)

DEVICE_PATH = "/cy7/canyin/ordererreceive/mobiledevices"
BILL_PATH = "/cy7/canyin/ordererreceive/mobiledevicesbill"
TOKEN_PATH = "/cy7/canyin/apiauth/accesstoken/getaccesstokenforinside"

DART_UA = "Dart/3.2 (dart:io)"
APP_VERSION = "3.1.8"
APP_ID = "004"
DEV_TYPE = 4

#: 服务端在 accesskey/设备信息不可用时的回执关键字
AUTH_ERROR_HINTS = ("加密信息", "设备ID为空", "版本过低", "未登录", "登录失效", "请先登录")

#: 「业务会话丢了」的回执：只有重新走 ``mobiledevices/login`` 才能恢复，
#: 换 accesstoken（``getaccesstokenforinside``）治不了。
_LOGIN_PROBLEM_HINTS = ("请先登录", "未登录", "登录失效")


def _looks_like_token_problem(message: str) -> bool:
    """判断报错是否因为缺少/过期的 accesstoken（而非真·版本过低）。

    「APP版本过低，请升级！」是服务端在**没带 accesstoken** 时的固定话术，
    可以靠现场换票自愈。
    """
    return "版本过低" in message


def _looks_like_login_problem(message: str) -> bool:
    """判断报错是否因为业务会话丢失（``mobiledevices/login`` 建立的会话）。

    2026-12-13 实测：完整登录过的客户端收发业务接口正常；只换 accesstoken
    的客户端即使换票成功，``querypointlist`` 也回「查询客位列表失败，请先登录」。
    """
    return any(hint in message for hint in _LOGIN_PROBLEM_HINTS)


class YintaiError(RuntimeError):
    """移动银台接口调用失败。"""


#: ``posserial`` 之类的接口名字看不出语义，但会真实改门店业务状态。
#: 2026-10-29 实测 ``posserial`` 返回「结班成功」，把门店班次结掉，
#: 之后所有设备（含 App 本机）登录都报「POS 尚未开班」。
#: 因此客户端**默认拒绝**白名单外的接口，新增调用必须先确认语义再登记。
READ_ONLY_ENDPOINTS: frozenset[str] = frozenset({
    # 认证链
    "regdev", "getversion", "archupdate", "getaccesstokenforinside", "login",
    # 桌台
    "pointlist", "querypointlist", "justquerypointstate", "pointtypelist", "arealist",
    # 账单（只读视图）。注意 "merge" 在名字里只是合并展示，实测返回 itemList，
    # 不写库；同组 "settlepaywaygroup" 也一样，是支付方式分组查询。
    "mergebillview", "querybillbytotal", "querybillbyorder", "querysettledbillswithpoints",
    "querysettleddetails", "querywuuorder", "querywuuorderdetail", "queryguestbill",
    "billremarklist", "querydepositdetail",
    # 菜品/档案
    "itemlist", "itemclasslist", "pkglist", "sizelist", "itemsizelist",
    "methodlist", "methodclasslist", "methodgrouplist", "methodgrouplistformenu",
    "allpaywaylist", "settlepaywaygroup", "shoplist", "shiftlist", "emplist",
    "dutylist", "keepaccountposs", "reasonlist", "queryconfig", "getarchclassmt",
    "unit", "dinnertypelist", "servewaylist", "dailybuffetlist", "getstoresaid",
    "getticketusedata", "queryticket", "itemmethodlist", "itemandgrouprelation",
    "ordercustomclasslist", "ordercustomitemlist", "itemplanlist",
    # 沽清 / 限量状态（2026-12-12 实测：传空 params 只读返回，不改状态）
    "itemsellout", "itemlimit",
    # 做法沽清的只读视图（同上，空 params 只返回 methods + maxModifyTime）
    "methodselloutview",
    # 2026-12-12 全量只读普查新增（逐页面进入抓到，均为查询）
    "gettimenow", "getallcareinfo", "queryopenloaditems", "getcrminfo",
    "querysystemauth", "querysettleddetails", "querycrmmemberinfo",
    "querydepositdetail", "itemurgentview", "querysctemplist",
})

#: 已知会改业务状态的接口，被拦截时用来给出可读原因。
KNOWN_WRITE_ENDPOINTS: dict[str, str] = {
    "posserial": "结班（实测确认，调用后门店所有设备无法登录）",
    "settle": "结账", "cancelsettle": "取消结账", "presettle": "预结",
    "fastenforcesettle": "强制结账", "openbill": "开台",
    "checkandopenclass": "开班", "bindselectpos": "绑定 POS", "unbindpos": "解绑 POS",
    "addorder": "加菜", "cancelorder": "撤单", "wipezero": "抹零",
}


class YintaiUnsafeCallError(RuntimeError):
    """拦截白名单外的接口调用，避免误触发门店写操作。"""


class YintaiAuthError(YintaiError):
    """三件套失效或抄错（常见：抄成 ``getversion`` 的占位 key），需要用 App 重新抓一组。"""


class YintaiNeedLoginError(YintaiAuthError):
    """业务会话丢失：需要重新执行 ``mobiledevices/login``，换票不够。

    客户端带 ``relogin`` 回调时会先自动重登一次；仍失败才把这个异常抛给上层。
    """


@dataclass(frozen=True)
class PointState:
    """单张桌台的实时状态。

    ``state`` 是服务端原样返回的 ``pointState``；是否占用以 ``is_occupied``
    为准（服务端对「已开台」的桌会带 ``openTime`` 或 ``bsId``，空闲桌两者皆无）。
    """

    point_id: str
    point_name: str
    point_code: str
    area_id: str
    state: int
    open_time: Optional[str] = None
    people_qty: Optional[int] = None
    last_total: Optional[float] = None
    bill_id: Optional[str] = None
    serving_progress: str = ""
    is_vip: bool = False
    capacity: int = 0
    raw: Mapping[str, Any] = field(default_factory=dict)

    @property
    def is_occupied(self) -> bool:
        return bool(self.open_time or self.bill_id)


@dataclass(frozen=True)
class YintaiCredentials:
    """取数所需的三件套 + 门店服务器地址。"""

    base_url: str
    dev_id: str
    access_key: str
    access_token: str
    dev_code: str = ""
    user_id: Optional[str] = None

    @classmethod
    def from_bundle(cls, bundle: Any) -> "YintaiCredentials":
        """从 ``CredentialBundle.extra`` 读取（缺字段时抛 ``YintaiAuthError``）。"""
        extra = getattr(bundle, "extra", None) or {}
        section = extra.get("yintai") or {}
        # accesstoken 可以不给：它是有有效期的短票据，缺省时由
        # refresh_access_token() 现场换一张（换票只需要 accesskey + devid）。
        missing = [
            key
            for key in ("base_url", "dev_id", "access_key")
            if not section.get(key)
        ]
        if missing:
            raise YintaiAuthError(
                "缺少移动银台取数参数：" + ", ".join(missing)
                + "（需要先用 App 抓一组 accesskey/devid 写入凭据 extra.yintai）"
            )
        user_id = section.get("user_id")
        return cls(
            base_url=str(section["base_url"]).rstrip("/"),
            dev_id=str(section["dev_id"]),
            access_key=str(section["access_key"]),
            access_token=str(section.get("access_token") or ""),
            dev_code=str(section.get("dev_code") or ""),
            user_id=str(user_id) if user_id else None,
        )


def _to_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_int(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def parse_point_states(payload: Mapping[str, Any]) -> list[PointState]:
    """把 ``querypointlist`` 的响应体解析成桌台状态列表。"""
    data = payload.get("data") or {}
    rows = data.get("pointList") or []
    states: list[PointState] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        states.append(
            PointState(
                point_id=str(row.get("pointId") or ""),
                point_name=str(row.get("pointName") or ""),
                point_code=str(row.get("pointCode") or ""),
                area_id=str(row.get("areaId") or ""),
                state=_to_int(row.get("pointState")) or 0,
                open_time=row.get("openTime"),
                people_qty=_to_int(row.get("peopleqty")),
                last_total=_to_float(row.get("lastTotal")),
                bill_id=row.get("bsId"),
                serving_progress=str(row.get("progressOfServingDishes") or ""),
                is_vip=bool(row.get("isVIP")),
                capacity=_to_int(row.get("defCapacity")) or 0,
                raw=row,
            )
        )
    return states


class YintaiClient:
    """移动银台取数客户端（纯 HTTP，无浏览器）。"""

    def __init__(
        self,
        credentials: YintaiCredentials,
        *,
        client: Optional[httpx.AsyncClient] = None,
        timeout: float = 20.0,
        relogin: Optional[Callable[[], Awaitable[YintaiCredentials]]] = None,
    ):
        self._creds = credentials
        # 凭据是 frozen dataclass，刷新出来的 token 只能记在客户端上
        self._token = credentials.access_token
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=timeout, follow_redirects=True)
        # 业务会话（mobiledevices/login）丢失时的重登回调；None 表示只有三件套、
        # 无法自发重建会话（收到「请先登录」只能抛 YintaiNeedLoginError）。
        self._relogin = relogin

    # ------------------------------------------------------------------ helpers
    def _apply_credentials(self, credentials: YintaiCredentials) -> None:
        """换用一组新凭据（重登成功后调用）。"""
        self._creds = credentials
        self._token = credentials.access_token

    async def _relogin_once(self) -> None:
        """调用重登回调并更新客户端凭据。"""
        if self._relogin is None:
            raise YintaiNeedLoginError(
                "移动银台业务会话已失效，且客户端没有配置重登回调"
                "（需要 user_name/password 走 mobiledevices/login）"
            )
        credentials = await self._relogin()
        self._apply_credentials(credentials)
    def _headers(self, *, with_token: bool = True) -> dict[str, str]:
        # producttype / requesttype / cy_locale 是服务端定位「加密信息」上下文的必要条件，
        # 缺任意一个都会报「未找到加密信息」（见 docs/pos/YINTAI_API.md）。
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": DART_UA,
            "producttype": "2",
            "requesttype": "0",
            "cy_locale": "zh_CN",
            "contenttype": "application/x-www-form-urlencoded",
            "devid": self._creds.dev_id,
        }
        if with_token:
            headers["accesskey"] = self._creds.access_key
            if self._token:
                headers["accesstoken"] = self._token
        return headers

    def _device_payload(self, **extra: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "devId": self._creds.dev_id,
            "devCode": self._creds.dev_code,
            "devType": DEV_TYPE,
            "versionFlag": 2,
            "isCashierPos": 0,
        }
        payload.update(extra)
        return payload

    async def _post(
        self,
        path: str,
        payload: Mapping[str, Any],
        *,
        with_token: bool = True,
        allow_unsafe: bool = False,
        _auth_retry: bool = True,
    ) -> dict[str, Any]:
        """发送只读请求；鉴权失败时按情况自动换票或重登一次。"""
        return await self._post_once(
            path,
            payload,
            with_token=with_token,
            allow_unsafe=allow_unsafe,
            token_retry=_auth_retry,
            login_retry=True,
        )

    async def _post_once(
        self,
        path: str,
        payload: Mapping[str, Any],
        *,
        with_token: bool,
        allow_unsafe: bool,
        token_retry: bool,
        login_retry: bool,
    ) -> dict[str, Any]:
        endpoint = path.rstrip("/").rsplit("/", 1)[-1]
        if not allow_unsafe and endpoint not in READ_ONLY_ENDPOINTS:
            reason = KNOWN_WRITE_ENDPOINTS.get(endpoint, "未登记为只读接口")
            raise YintaiUnsafeCallError(
                f"拒绝调用 {endpoint}：{reason}。"
                "如确认安全，需先把它加入 READ_ONLY_ENDPOINTS 或显式传 allow_unsafe=True。"
            )
        # 需要票据但手上没有：先换一张（换票只要 accesskey + devid，不需要 token）
        # 换票端点自身除外，否则 refresh -> _post -> refresh 会递归
        if with_token and not self._token and endpoint != "getaccesstokenforinside":
            await self.refresh_access_token()
        url = f"{self._creds.base_url}{path}"
        try:
            resp = await self._client.post(url, json=dict(payload), headers=self._headers(with_token=with_token))
        except httpx.HTTPError as exc:
            raise YintaiError(f"请求 {path} 失败：{exc}") from exc

        if resp.status_code != 200:
            raise YintaiError(f"请求 {path} 返回 HTTP {resp.status_code}")

        try:
            body = resp.json()
        except ValueError as exc:
            raise YintaiError(f"请求 {path} 返回非 JSON：{resp.text[:120]}") from exc

        if body.get("result") != 1:
            message = str(body.get("msg") or body.get("message") or "")
            # 业务会话（mobiledevices/login）丢失：换票治不了，必须重登。
            # 实测「查询客位列表失败，请先登录」就是这种（2026-12-13）。
            if with_token and login_retry and _looks_like_login_problem(message):
                await self._relogin_once()
                return await self._post_once(
                    path,
                    payload,
                    with_token=with_token,
                    allow_unsafe=allow_unsafe,
                    token_retry=token_retry,
                    login_retry=False,
                )
            # 「APP版本过低」这类报错其实是缺/过期 accesstoken 的误报：换票重试一次
            if with_token and token_retry and _looks_like_token_problem(message):
                await self.refresh_access_token()
                return await self._post_once(
                    path,
                    payload,
                    with_token=with_token,
                    allow_unsafe=allow_unsafe,
                    token_retry=False,
                    login_retry=login_retry,
                )
            if any(hint in message for hint in AUTH_ERROR_HINTS):
                if _looks_like_login_problem(message):
                    raise YintaiNeedLoginError(
                        f"{path} 需要重新登录移动银台：{message}"
                        "（业务会话由 mobiledevices/login 建立，换 accesstoken 无效）"
                    )
                raise YintaiAuthError(
                    f"{path} 鉴权失败：{message}"
                    "（accesskey/accesstoken/devid 已作废或抄错，需要用 App 重新抓一组）"
                )
            raise YintaiError(f"{path} 业务失败：{message or body}")
        return body

    # --------------------------------------------------------------------- api
    async def regdev(self) -> dict[str, Any]:
        """设备注册 / 连通性检查；返回 ``devCode`` 与 ``extranetDomain``。"""
        body = await self._post(
            f"{DEVICE_PATH}/regdev",
            {
                "appVersion": APP_VERSION,
                "devId": self._creds.dev_id,
                "devType": DEV_TYPE,
                "supportStandardFlg": 1,
                "industryFlg": 1,
                "versionFlag": 2,
                "isCashierPos": 0,
            },
            with_token=False,
        )
        data = body.get("data") or {}
        logger.info("移动银台设备注册成功 devCode=%s shop=%s", data.get("devCode"), data.get("shopName"))
        return data

    async def refresh_access_token(self) -> str:
        """换取 accesstoken（JWT），并写回凭据供后续请求复用。"""
        body = await self._post(f"{TOKEN_PATH}", {"appId": APP_ID}, with_token=False)
        token = (body.get("data") or {}).get("accessToken")
        if not token:
            raise YintaiAuthError("getaccesstokenforinside 未返回 accessToken")
        self._token = str(token)
        return str(token)

    async def fetch_point_states(self) -> list[PointState]:
        """取实时桌台状态（scraper 的主数据源）。"""
        payload = self._device_payload(
            userId=_to_int(self._creds.user_id) if self._creds.user_id else None,
            params={
                "withTransferPoint": True,
                "dddVirtualPointFlg": False,
                "pointListSeparateQuery": "1",
                "selectParamList": ["reservePointMap"],
                "showCustomerFeedbackFlg": 0,
            },
        )
        if payload.get("userId") is None:
            payload.pop("userId", None)
        body = await self._post(f"{DEVICE_PATH}/querypointlist", payload)
        states = parse_point_states(body)
        occupied = sum(1 for s in states if s.is_occupied)
        logger.info("移动银台桌台 %s 张（占用 %s）", len(states), occupied)
        return states

    async def fetch_bill_items(self, point_id: str, bill_id: str) -> list[dict[str, Any]]:
        """取单桌账单的菜品明细（对应 App 的「点菜明细」页）。

        返回原始 ``itemList``；字段转换由 ``YintaiSession`` 负责，这里保持数据面纯净。
        """
        # 服务端对 pointId 做 Long 强转（java.lang.String cannot be cast to java.lang.Long），
        # 必须传数字；bsId 同理。
        payload = self._device_payload(
            userId=_to_int(self._creds.user_id) if self._creds.user_id else None,
            params={
                "pointId": _to_int(point_id),
                "bsId": _to_int(bill_id),
                "showCustomerFeedbackFlg": 0,
            },
        )
        if payload.get("userId") is None:
            payload.pop("userId", None)
        body = await self._post(f"{BILL_PATH}/mergebillview", payload)
        rows = (body.get("data") or {}).get("itemList") or []
        logger.info("移动银台账单 %s 明细 %s 行", bill_id, len(rows))
        return [r for r in rows if isinstance(r, dict)]

    async def fetch_item_list(self) -> list[dict[str, Any]]:
        """取全部菜品的档案行 ``itemlist``（只读）。

        ``itemlist`` 是登录后一次拉全的**档案字典**（见
        ``docs/pos/YINTAI_API_REFERENCE.md`` §5.4「全部菜品」），也是 App 沽清页
        的菜品列表来源。文档只记了 ``data.itemList`` 这个键，**没有字段清单**：
        它到底带不带 ``selloutFlg`` / ``limitQuantity`` 只能在真机上按实际返回确认，
        所以这里原样交出原始行，字段别名兼容留给调用方（``api/pos_menu.py``）。

        请求形状与 ``fetch_item_status`` 一致：业务参数放 ``params``，平铺到顶层
        服务端会报「请求参数不能为空」。
        """
        payload = self._device_payload(params={})
        uid = _to_int(self._creds.user_id) if self._creds.user_id else None
        if uid is not None:
            payload["userId"] = uid
        body = await self._post(f"{DEVICE_PATH}/itemlist", payload)
        data = body.get("data") or {}
        rows = data.get("itemList") or data.get("items") or []
        logger.info("移动银台菜品档案 %s 行", len(rows))
        return [r for r in rows if isinstance(r, dict)]

    async def fetch_item_status(self) -> dict[str, list[dict[str, Any]]]:
        """取沽清与限量状态（只读）。

        - ``itemsellout``：返回当前已沽清的菜品列表 ``itemSellouts``；
          与 ``itemlist`` 的 ``selloutFlg`` 互相印证。
        - ``itemlimit``：返回限量明细 ``itemLimits``，其中 ``restQuantity`` 是
          剩余份数、``salesQuantity`` 是已售份数；未设总量时 ``limitQuantity`` 为 null。

        两个接口都要求把业务参数放在 ``params`` 里并带 ``devCode``，
        平铺到顶层会得到「请求参数不能为空」。
        """
        uid = _to_int(self._creds.user_id) if self._creds.user_id else None

        def _payload() -> dict[str, Any]:
            payload = self._device_payload(params={})
            if uid is None:
                payload.pop("userId", None)
            else:
                payload["userId"] = uid
            return payload

        sellout_body = await self._post(f"{DEVICE_PATH}/itemsellout", _payload())
        limit_body = await self._post(f"{DEVICE_PATH}/itemlimit", _payload())
        sellouts = (sellout_body.get("data") or {}).get("itemSellouts") or []
        limits = (limit_body.get("data") or {}).get("itemLimits") or []
        logger.info("移动银台沽清 %s 道、限量 %s 道", len(sellouts), len(limits))
        return {
            "sellouts": [r for r in sellouts if isinstance(r, dict)],
            "limits": [r for r in limits if isinstance(r, dict)],
        }

    async def submit_item_sellout(
        self,
        items: Sequence[Mapping[str, Any]],
        *,
        sellout: bool,
        reason_id: int = 22,
        sellout_type: int = 2,
    ) -> dict[str, Any]:
        """提交沽清 / 解除沽清（**写操作**，立即改变门店菜品可售状态）。

        参数形状来自 2026-12-12 在 App 上实操的抓包（v3.1.8）：

        - 沽清：``params.newItemSellouts[]``，每项
          ``{itemId, itemSizeId, modifyTime, selloutReasonId, type}``
        - 解除：``params.ids[]``，每项 ``{itemId, itemSizeId, modifyTime}``

        早期试过的 ``params.itemSellouts`` + ``selloutFlg`` 写法，服务端会回
        「沽清成功」但状态纹丝不动（连不存在的 itemId 也回成功），所以
        **不要**用返回的 msg 判断成败 —— 必须再用 :meth:`fetch_item_status` 复核。

        ``sellout_type``：2 = 当前营业日（App 默认），1 = 当前市别，3 = 永久。
        ``reason_id``：22 = 售罄。
        """
        normalized: list[dict[str, str]] = []
        for raw in items:
            item_id = raw.get("itemId") or raw.get("item_id")
            if not item_id:
                raise YintaiError("沽清请求缺少 itemId")
            size_id = raw.get("itemSizeId") or raw.get("item_size_id") or "-1"
            normalized.append({"itemId": str(item_id), "itemSizeId": str(size_id)})
        if not normalized:
            raise YintaiError("沽清请求缺少菜品")

        now_ms = int(time.time() * 1000)
        if sellout:
            params: dict[str, Any] = {
                "newItemSellouts": [
                    {
                        **row,
                        "modifyTime": now_ms,
                        "selloutReasonId": reason_id,
                        "type": sellout_type,
                    }
                    for row in normalized
                ]
            }
        else:
            params = {"ids": [{**row, "modifyTime": now_ms} for row in normalized]}

        payload = self._device_payload(params=params)
        uid = _to_int(self._creds.user_id) if self._creds.user_id else None
        if uid is not None:
            payload["userId"] = uid

        body = await self._post(f"{DEVICE_PATH}/itemselloutsubmit", payload, allow_unsafe=True)
        logger.info(
            "移动银台%s沽清 %s 道（type=%s）",
            "提交" if sellout else "解除",
            len(normalized),
            sellout_type if sellout else "-",
        )
        return body

    async def submit_item_limit(
        self,
        items: Sequence[Mapping[str, Any]],
        *,
        limit: bool,
    ) -> dict[str, Any]:
        """设置 / 解除限量（**写操作**，立即改变门店菜品可售份数）。

        2026-12-12 抓包（v3.1.8）的两种形状：

        - 设置：``params.newItemLimits[]``，每项
          ``{itemId, sizeId, restQuantity, isAutoRestore, isPackage,
          timeReset, timeEveryDayReset, timeSettings: []}`` + ``params.ids: []``
        - 解除：``params.ids[]``，每项
          ``{itemId, sizeId, restQuantity, salesQuantity}`` + ``params.newItemLimits: []``

        两种都带 ``isFullUpload: 1``。实测解除单个菜品后，其余菜品的限量
        保持不动，所以它不表示「清空所有限量」。

        注意字段名是 ``sizeId``（沽清那边叫 ``itemSizeId``），别串了。
        """
        normalized: list[dict[str, Any]] = []
        for raw in items:
            item_id = raw.get("itemId") or raw.get("item_id")
            if not item_id:
                raise YintaiError("限量请求缺少 itemId")
            size_id = raw.get("sizeId") or raw.get("size_id") or raw.get("itemSizeId") or "-1"
            normalized.append(
                {
                    "itemId": str(item_id),
                    "sizeId": str(size_id),
                    "restQuantity": float(raw.get("restQuantity", raw.get("rest_quantity", 0)) or 0),
                    "salesQuantity": float(raw.get("salesQuantity", raw.get("sales_quantity", 0)) or 0),
                }
            )
        if not normalized:
            raise YintaiError("限量请求缺少菜品")

        if limit:
            params: dict[str, Any] = {
                "ids": [],
                "newItemLimits": [
                    {
                        "itemId": row["itemId"],
                        "sizeId": row["sizeId"],
                        "restQuantity": row["restQuantity"],
                        "isAutoRestore": False,
                        "isPackage": False,
                        "timeReset": 0,
                        "timeEveryDayReset": 0,
                        "timeSettings": [],
                    }
                    for row in normalized
                ],
                "isFullUpload": 1,
            }
        else:
            params = {
                "ids": [
                    {
                        "itemId": row["itemId"],
                        "sizeId": row["sizeId"],
                        "restQuantity": row["restQuantity"],
                        "salesQuantity": row["salesQuantity"],
                    }
                    for row in normalized
                ],
                "newItemLimits": [],
                "isFullUpload": 1,
            }

        payload = self._device_payload(params=params)
        uid = _to_int(self._creds.user_id) if self._creds.user_id else None
        if uid is not None:
            payload["userId"] = uid

        body = await self._post(f"{DEVICE_PATH}/itemlimitsubmit", payload, allow_unsafe=True)
        logger.info("移动银台%s限量 %s 道", "设置" if limit else "解除", len(normalized))
        return body

    async def fetch_method_sellouts(self) -> dict[str, Any]:
        """取做法（口味/加工方式）沽清状态（只读）。

        做法沽清走另一套端点：响应里 ``methods`` 是已沽清的做法，
        ``maxModifyTime`` 是服务端当前的版本锚点 —— 提交
        ``methodselloutsubmit`` 时必须原样带回去。它是增量同步的口令，
        不是客户端能自己算的时间；传错会被当成旧版本覆盖。
        """
        payload = self._device_payload(params={})
        uid = _to_int(self._creds.user_id) if self._creds.user_id else None
        if uid is not None:
            payload["userId"] = uid
        body = await self._post(f"{DEVICE_PATH}/methodselloutview", payload)
        data = body.get("data") or {}
        methods = data.get("methods") or data.get("methodSellouts") or []
        logger.info("移动银台做法沽清 %s 项", len(methods))
        return {
            "methods": [r for r in methods if isinstance(r, dict)],
            "maxModifyTime": data.get("maxModifyTime"),
        }

    async def submit_method_sellout(
        self,
        methods: Sequence[Mapping[str, Any]],
        *,
        sellout: bool,
        max_modify_time: str,
        sellout_type: int = 2,
    ) -> dict[str, Any]:
        """提交做法沽清 / 解除（**写操作**，立即改变门店可选做法）。

        2026-12-12 抓包（v3.1.8）：

        - 沽清：``params.addMethods[{methodId, methodTypeId, type}]`` +
          ``deleteMethods: []``
        - 解除：``params.deleteMethods[{methodId, methodTypeId}]`` +
          ``addMethods: []``
        - 两者都带 ``maxModifyTime``（字符串 ``2026-12-12T12:25:21.545``），
          值必须取自 :meth:`fetch_method_sellouts`。

        ``sellout_type``：2 = 当前营业日（App 默认），1 = 当前市别，3 = 永久。
        与菜品沽清一样，返回的 msg 不可信，提交后要再查一次。
        """
        normalized: list[dict[str, str]] = []
        for raw in methods:
            method_id = raw.get("methodId") or raw.get("method_id")
            type_id = raw.get("methodTypeId") or raw.get("method_type_id")
            if not method_id or not type_id:
                raise YintaiError("做法沽清请求缺少 methodId/methodTypeId")
            normalized.append({"methodId": str(method_id), "methodTypeId": str(type_id)})
        if not normalized:
            raise YintaiError("做法沽清请求缺少做法")
        if not max_modify_time:
            raise YintaiError("做法沽清需要先取 maxModifyTime")

        params: dict[str, Any] = {"maxModifyTime": str(max_modify_time)}
        if sellout:
            params["addMethods"] = [{**row, "type": sellout_type} for row in normalized]
            params["deleteMethods"] = []
        else:
            params["addMethods"] = []
            params["deleteMethods"] = normalized

        payload = self._device_payload(params=params)
        uid = _to_int(self._creds.user_id) if self._creds.user_id else None
        if uid is not None:
            payload["userId"] = uid

        body = await self._post(f"{DEVICE_PATH}/methodselloutsubmit", payload, allow_unsafe=True)
        logger.info("移动银台%s做法沽清 %s 项", "提交" if sellout else "解除", len(normalized))
        return body

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()
