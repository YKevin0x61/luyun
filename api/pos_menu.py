#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""移动银台菜品沽清 / 限量 API。

后台要做的两件事：看现在哪些菜被沽清或限量、点一下远程改掉。鉴权走
``mobiledevices/login`` 建立的业务会话（门店账号 + 设备三件套）；只有 App
抓包的设备三件套时退回「换票」模式——换票本身永远成功，但业务接口会一直
回「请先登录」，所以有账号密码时优先走 ``scraper.yintai_gateway`` 登录。

**写接口的回执不可信**：服务端对错误的字段名也回「沽清成功」（详见
``scraper/yintai_client.py`` 里 ``submit_item_sellout`` 的说明），所以
每个写接口都在提交后用查询接口复核一次，把 ``confirmed`` 一起返回。

**双通道鉴权**：五个既有端点 + 档口菜品列表 + 档口清单都挂在
``_require_menu_operator`` 上 —— 管理端会话放行；员工会话必须带
``sellout`` 能力（备货计划「状态」页是员工端的执行点，见
``services/identity/capabilities.py``）。router 本身不再挂管理端依赖，
否则员工永远进不来。
"""

from __future__ import annotations

import logging
import unicodedata
from typing import Any, Awaitable, Callable, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from api.security import require_any_identity_session
from config import KITCHEN_STATIONS
from database import DatabaseManager, get_db
from scraper.yintai_client import (
    YintaiAuthError,
    YintaiClient,
    YintaiCredentials,
    YintaiError,
)
from scraper.yintai_gateway import get_gateway, has_login_params
from services import credentials_store
from services.identity.capabilities import CAP_SELLOUT
from services.identity.session import SessionIdentity

logger = logging.getLogger(__name__)


router = APIRouter(
    prefix="/api/pos/menu",
    tags=["pos-menu"],
)


# ── 鉴权 ──────────────────────────────────────────────────────────────
#: 读写共用同一道门：员工端「状态」页既要看也要改，所以能力项不区分读写。
_FORBIDDEN_DETAIL = (
    "没有「菜品状态」权限：需要在花名册里开『菜品状态』权限（sellout）后才能"
    "查看 / 沽清 / 限量菜品与做法"
)


async def _require_menu_operator(
    identity: SessionIdentity = Depends(require_any_identity_session),
) -> SessionIdentity:
    """管理端直接放行；员工会话要求 ``sellout`` 能力（越权 403）。

    员工连读也拦：沽清 / 限量状态能看出今天哪道菜被停售，属于当天经营动作，
    不在员工默认可见范围内。
    """
    if not identity.is_admin and not identity.has_cap(CAP_SELLOUT):
        raise HTTPException(status_code=403, detail=_FORBIDDEN_DETAIL)
    return identity


class SelloutIn(BaseModel):
    """沽清 / 解除沽清。``sellout=False`` 表示解除。"""

    model_config = ConfigDict(extra="ignore")

    item_ids: list[str] = Field(..., min_length=1, description="菜品 itemId 列表")
    sellout: bool = Field(default=True, description="true=沽清，false=解除")
    reason_id: int = Field(default=22, description="沽清原因，22=售罄")
    sellout_type: int = Field(
        default=2, description="沽清时间类型：1=当前市别，2=当前营业日，3=永久"
    )


class LimitIn(BaseModel):
    """设置 / 解除限量。``limit=False`` 表示解除。"""

    model_config = ConfigDict(extra="ignore")

    item_ids: list[str] = Field(..., min_length=1, description="菜品 itemId 列表")
    limit: bool = Field(default=True, description="true=设置限量，false=解除")
    rest_quantity: float = Field(default=0, ge=0, description="可售份数（limit=True 时生效）")


class MethodSelloutIn(BaseModel):
    """做法沽清 / 解除。``sellout=False`` 表示解除。

    只给做法 id 就够了：``methodTypeId``（做法分类）由服务端返回的列表里反查，
    调用方不该自己拼。
    """

    model_config = ConfigDict(extra="ignore")

    method_ids: list[str] = Field(..., min_length=1, description="做法 methodId 列表")
    sellout: bool = Field(default=True, description="true=沽清，false=解除")
    sellout_type: int = Field(
        default=2, description="沽清时间类型：1=当前市别，2=当前营业日，3=永久"
    )


def _credentials() -> YintaiCredentials:
    bundle = credentials_store.get_credentials()
    if bundle is None:
        raise HTTPException(status_code=400, detail="尚未保存移动银台凭据")
    try:
        return YintaiCredentials.from_bundle(bundle)
    except YintaiAuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def _with_client(action: Callable[[YintaiClient], Awaitable[Any]]) -> Any:
    """建客户端、刷新票据、跑动作，并把客户端异常翻译成 HTTP 错误。

    有门店账号时先经网关走完整登录（``mobiledevices/login``）：业务接口要的
    是登录建立的业务会话，只换 accesstoken 会一直回「请先登录」。只有三件套
    的存量凭据退回换票模式，保持可用（但「请先登录」无法自愈，返回 401）。
    """
    bundle = credentials_store.get_credentials()
    if bundle is None:
        raise HTTPException(status_code=400, detail="尚未保存移动银台凭据")

    relogin: Optional[Callable[[], Awaitable[YintaiCredentials]]] = None
    if has_login_params(bundle):
        try:
            creds = await get_gateway().credentials_for(bundle)
        except YintaiAuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - 登录链路异常不向浏览器抛堆栈
            raise HTTPException(status_code=502, detail=f"移动银台登录失败：{exc}") from exc

        async def _relogin() -> YintaiCredentials:
            return await get_gateway().credentials_for(bundle, force=True)

        relogin = _relogin
    else:
        creds = _credentials()

    client = YintaiClient(creds, relogin=relogin) if relogin is not None else YintaiClient(creds)
    try:
        await client.refresh_access_token()
        return await action(client)
    except YintaiAuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except YintaiError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    finally:
        await client.aclose()


# ── 菜品字典 / 状态投影 ───────────────────────────────────────────────
# itemlist 的返回形状来自 2026-12-12 真机抓包
# （``.scratch/yintai-pro/revflows/134333_POST_200__..._itemlist.json``）：
# 每行有 ``id`` / ``name`` / ``code`` / ``stdPrice`` / ``selloutFlg``（0/1）/
# ``limitQuantity``（-1 = 未设限量）/ ``itemSizeId``，文档正文没记字段清单，
# 所以仍保留同名 / 近似名别名兜底，live 环境按实测收窄。
_ITEM_ID_KEYS = ("itemId", "item_id", "id")
_ITEM_NAME_KEYS = ("itemName", "item_name", "name", "dishName")
_ITEM_CODE_KEYS = ("itemCode", "item_code", "itemNo", "item_no", "code")
_ITEM_PRICE_KEYS = (
    "stdPrice",
    "price",
    "salePrice",
    "sellPrice",
    "itemPrice",
    "currentPrice",
    "standardPrice",
)
_ITEM_SELLOUT_FLAG_KEYS = ("selloutFlg", "isSellout", "selloutFlag")
_ITEM_LIMIT_TOTAL_KEYS = ("limitQuantity",)
_ITEM_LIMIT_REST_KEYS = ("restQuantity", "remainingQuantity", "remainQuantity")
_ITEM_LIMIT_SALES_KEYS = ("salesQuantity",)

#: 沽清时间类型（``itemselloutsubmit`` 的 type）。
_SELLOUT_TYPE_LABELS = {1: "当前市别", 2: "当前营业日", 3: "永久"}
#: 沽清原因 id（提交默认 22=售罄）；明细行没带名字时用它兜底。
_SELLOUT_REASON_LABELS = {22: "售罄"}


def _first(row: dict[str, Any], keys: tuple[str, ...]) -> Any:
    """按别名顺序取第一个非空值。"""
    for key in keys:
        if key in row:
            value = row[key]
            if value is not None and value != "":
                return value
    return None


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _as_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _as_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "y", "on"}:
        return True
    if text in {"0", "false", "no", "n", "off"}:
        return False
    return None


def _normalize_dish_name(value: Any) -> str:
    """菜名归一化：全半角统一（NFKC）后去掉所有空白字符。

    ``dish_stations.dish_name`` 是 POS 全名，与 ``itemlist`` 的 ``itemName``
    可能差空格 / 全角括号（「四色时蔬水晶饺」vs「四色时蔬 水晶饺」）。
    只做「去空白 + 全半角」这类保守归一：不做同音、错字或简称匹配，宁可漏配
    也不要错配到别的菜（漏配会 warning，见 ``_filter_by_station``）。
    """
    if value is None:
        return ""
    text = unicodedata.normalize("NFKC", str(value))
    return "".join(text.split())


def _item_key(row: dict[str, Any]) -> str:
    return _as_text(_first(row, _ITEM_ID_KEYS))


def _sellout_view(row: dict[str, Any], *, allow_bare_type: bool = True) -> dict[str, Any] | None:
    """把一行沽清明细投影成响应契约里的 ``sellout``（没有行则 ``None``）。"""
    if not row:
        return None
    type_keys = ("selloutType", "type") if allow_bare_type else ("selloutType",)
    type_id = _as_int(_first(row, type_keys))
    reason_id = _as_int(_first(row, ("selloutReasonId", "reasonId")))
    reason_label = _as_text(_first(row, ("selloutReasonName", "reasonName", "reasonLabel")))
    if not reason_label and reason_id in _SELLOUT_REASON_LABELS:
        reason_label = _SELLOUT_REASON_LABELS[reason_id]
    return {
        "type": type_id,
        "typeLabel": _SELLOUT_TYPE_LABELS.get(type_id),
        "reasonId": reason_id,
        "reasonLabel": reason_label or None,
    }


def _limit_view(row: dict[str, Any]) -> dict[str, Any] | None:
    """把一行限量明细投影成响应契约里的 ``limit``（没有行则 ``None``）。"""
    if not row:
        return None
    rest = _as_float(_first(row, _ITEM_LIMIT_REST_KEYS))
    sales = _as_float(_first(row, _ITEM_LIMIT_SALES_KEYS))
    total = _as_float(_first(row, _ITEM_LIMIT_TOTAL_KEYS))
    if rest is None and total is not None:
        rest = round(total - (sales or 0.0), 2)
    return {
        "restQuantity": rest if rest is not None else 0.0,
        "salesQuantity": sales if sales is not None else 0.0,
    }


def _index_rows(
    rows: list[dict[str, Any]], *, view_name: str, station_id: str
) -> dict[str, dict[str, Any]]:
    """按 itemId 索引状态明细；缺 itemId 的行记 warning。"""
    index: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = _item_key(row)
        if not key:
            logger.warning(
                "档口 %s 的 %s 有行缺少 itemId，已忽略：%s", station_id, view_name, row
            )
            continue
        index[key] = row
    return index


def _merge_state(
    row: dict[str, Any],
    sellout_row: dict[str, Any] | None,
    limit_row: dict[str, Any] | None,
    *,
    station_id: str,
    name: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """合并「itemlist 自带标记」与「状态视图明细」。

    以状态视图为准（它是沽清页/提交复核用的同一份数据）；itemlist 若也带
    标记且两边打架，只记 warning、不改结论。
    """
    sellout = _sellout_view(sellout_row) if sellout_row is not None else None
    flag = _as_bool(_first(row, _ITEM_SELLOUT_FLAG_KEYS))
    if flag is True and sellout is None:
        sellout = _sellout_view(row, allow_bare_type=False)
        logger.warning(
            "档口 %s 菜品「%s」itemlist 标记沽清，但 itemsellout 视图里没有对应行，"
            "按 itemlist 标记返回",
            station_id,
            name,
        )
    elif flag is False and sellout is not None:
        logger.warning(
            "档口 %s 菜品「%s」itemlist 未标记沽清，但 itemsellout 视图有记录，以视图为准",
            station_id,
            name,
        )

    limit = _limit_view(limit_row) if limit_row is not None else None
    limit_total = _as_float(_first(row, _ITEM_LIMIT_TOTAL_KEYS))
    # limitQuantity=0 在档案里通常表示「没限量」，不能据此认定限量。
    if limit is None and limit_total is not None and limit_total > 0:
        limit = _limit_view(row)
        logger.warning(
            "档口 %s 菜品「%s」itemlist 带限量 %s，但 itemlimit 视图里没有对应行，"
            "按 itemlist 返回",
            station_id,
            name,
            limit_total,
        )
    elif limit_row is not None:
        # 两边都带 total 才比：itemlimit 的 restQuantity 是剩余量，不能和 itemlist
        # 的 limitQuantity（总量）硬比。
        view_total = _as_float(_first(limit_row, _ITEM_LIMIT_TOTAL_KEYS))
        if view_total is not None and limit_total is not None and view_total != limit_total:
            logger.warning(
                "档口 %s 菜品「%s」限量总数不一致（itemlist=%s，itemlimit=%s），以 itemlimit 视图为准",
                station_id,
                name,
                limit_total,
                view_total,
            )
    return sellout, limit


def _build_catalog(
    rows: list[dict[str, Any]], status: dict[str, list[dict[str, Any]]], *, station_id: str
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """itemlist 行 + 状态视图 → 带 ``sellout`` / ``limit`` 的菜品列表。"""
    sellouts = _index_rows(status["sellouts"], view_name="itemsellout", station_id=station_id)
    limits = _index_rows(status["limits"], view_name="itemlimit", station_id=station_id)
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        item_id = _item_key(row)
        if not item_id:
            logger.warning("档口 %s 的 itemlist 有行缺少 itemId，已跳过：%s", station_id, row)
            continue
        if item_id in seen:
            continue
        seen.add(item_id)
        name = _as_text(_first(row, _ITEM_NAME_KEYS))
        sellout, limit = _merge_state(
            row,
            sellouts.get(item_id),
            limits.get(item_id),
            station_id=station_id,
            name=name,
        )
        items.append(
            {
                "itemId": item_id,
                "name": name,
                "code": _as_text(_first(row, _ITEM_CODE_KEYS)),
                "price": _as_float(_first(row, _ITEM_PRICE_KEYS)),
                "sellout": sellout,
                "limit": limit,
            }
        )
    return items, sellouts, limits


def _mapped_dish_names(rows: list[dict[str, Any]], *, station_id: str) -> dict[str, str]:
    """``dish_stations`` 该档口的菜名 → ``{归一化名: 原始名}``。"""
    by_key: dict[str, str] = {}
    for row in rows:
        dish_name = str(row.get("dish_name") or "").strip()
        key = _normalize_dish_name(dish_name)
        if not key:
            logger.warning("dish_stations 档口 %s 有空白菜名映射，已忽略：%s", station_id, row)
            continue
        if key in by_key and by_key[key] != dish_name:
            logger.warning(
                "dish_stations 档口 %s 的两个菜名归一化后相同（「%s」/「%s」），取第一个",
                station_id,
                by_key[key],
                dish_name,
            )
            continue
        by_key[key] = dish_name
    return by_key


def _filter_by_station(
    items: list[dict[str, Any]], mapped: dict[str, str], *, station_id: str
) -> list[dict[str, Any]]:
    """只留该档口映射里的菜；映射里有、POS 列表里匹配不上的菜名逐个 warning。"""
    matched: set[str] = set()
    kept: list[dict[str, Any]] = []
    for item in items:
        key = _normalize_dish_name(item["name"])
        if not key:
            logger.warning(
                "档口 %s 的 itemlist 有行缺少菜名（itemId=%s），已跳过",
                station_id,
                item["itemId"],
            )
            continue
        if key in mapped:
            matched.add(key)
            kept.append(item)

    for key, dish_name in mapped.items():
        if key not in matched:
            logger.warning(
                "档口 %s 的菜品「%s」在 POS 菜品列表里没匹配上（去空白 / 全半角归一化后比较），已忽略",
                station_id,
                dish_name,
            )
    return kept


def _station_label(station_id: str) -> str:
    info = KITCHEN_STATIONS.get(station_id) or {}
    return str(info.get("name") or station_id)


# ── 端点 ──────────────────────────────────────────────────────────────
@router.get("/status")
async def get_menu_status(
    identity: SessionIdentity = Depends(_require_menu_operator),
) -> dict[str, Any]:
    """当前沽清与限量的菜品列表（全量，不分档口）。"""

    async def _load(client: YintaiClient) -> dict[str, Any]:
        status = await client.fetch_item_status()
        return {
            "sellouts": status["sellouts"],
            "limits": status["limits"],
            "sellout_count": len(status["sellouts"]),
            "limit_count": len(status["limits"]),
        }

    return await _with_client(_load)


@router.get("/items")
async def get_station_items(
    station: str = Query(
        ..., description="档口 id，取 config.KITCHEN_STATIONS 的键（如 shulong）"
    ),
    identity: SessionIdentity = Depends(_require_menu_operator),
    db: DatabaseManager = Depends(get_db),
) -> dict[str, Any]:
    """某档口的全部菜 + 每道菜当前沽清 / 限量状态。

    菜品清单来自 ``itemlist`` 档案，档口归属来自数据库 ``dish_stations``
    （``station_id`` + ``dish_name``）；两边的菜名做「去空白 / 全半角」归一化后
    比较，映射里有但 POS 列表里匹配不上的菜名会逐个 warning，不静默丢。
    沽清 / 限量状态以 ``fetch_item_status`` 的视图为准，itemlist 若自带
    ``selloutFlg`` / ``limitQuantity`` 只参与交叉校验。
    """
    if station not in KITCHEN_STATIONS:
        raise HTTPException(status_code=404, detail=f"未知档口：{station}")

    async def _load(client: YintaiClient) -> tuple[dict[str, Any], dict[str, Any]]:
        return await client.fetch_item_list(), await client.fetch_item_status()

    catalog_rows, status = await _with_client(_load)
    items, _, _ = _build_catalog(catalog_rows, status, station_id=station)

    mapping_rows = await db.dish_stations.dish_stations_find({"station_id": station})
    mapped = _mapped_dish_names(mapping_rows, station_id=station)
    items = _filter_by_station(items, mapped, station_id=station)

    return {
        "station": station,
        "stationLabel": _station_label(station),
        "items": items,
        "selloutCount": sum(1 for item in items if item["sellout"] is not None),
        "limitCount": sum(1 for item in items if item["limit"] is not None),
    }


@router.get("/stations")
async def list_menu_stations(
    identity: SessionIdentity = Depends(_require_menu_operator),
) -> dict[str, Any]:
    """档口清单（id + 中文名），供备货计划「状态」页的档口切换用。

    不复用 ``/api/stations``：那条挂在管理端门上（``main.py`` 的 include 依赖），
    员工会话进不来；员工在这里只需要「能选的档口」，不需要管理端的完整设置。
    """
    return {
        "stations": [
            {"id": station_id, "label": _station_label(station_id)}
            for station_id in KITCHEN_STATIONS
        ]
    }


@router.post("/sellout")
async def submit_sellout(
    body: SelloutIn,
    identity: SessionIdentity = Depends(_require_menu_operator),
) -> dict[str, Any]:
    """沽清或解除沽清，提交后立刻复核状态。"""

    async def _do(client: YintaiClient) -> dict[str, Any]:
        requested = list(dict.fromkeys(body.item_ids))
        resp = await client.submit_item_sellout(
            [{"itemId": item_id} for item_id in requested],
            sellout=body.sellout,
            reason_id=body.reason_id,
            sellout_type=body.sellout_type,
        )
        status = await client.fetch_item_status()
        active = {row.get("itemId") for row in status["sellouts"]}
        return {
            "ok": True,
            "message": resp.get("msg"),
            # 写接口回执不可信，这里用查询结果说话
            "confirmed": all((item_id in active) == body.sellout for item_id in requested),
            "requested": requested,
            "sellouts": status["sellouts"],
            "sellout_count": len(status["sellouts"]),
        }

    return await _with_client(_do)


@router.post("/limit")
async def submit_limit(
    body: LimitIn,
    identity: SessionIdentity = Depends(_require_menu_operator),
) -> dict[str, Any]:
    """设置或解除限量，提交后立刻复核状态。"""

    async def _do(client: YintaiClient) -> dict[str, Any]:
        requested = list(dict.fromkeys(body.item_ids))
        before = await client.fetch_item_status()
        # 解除时要带上当前剩余份数与已售份数，否则服务端可能按 0 处理
        current = {row.get("itemId"): row for row in before["limits"]}
        items = []
        for item_id in requested:
            row = current.get(item_id) or {}
            items.append(
                {
                    "itemId": item_id,
                    "restQuantity": body.rest_quantity if body.limit else (row.get("restQuantity") or 0),
                    "salesQuantity": row.get("salesQuantity") or 0,
                }
            )

        resp = await client.submit_item_limit(items, limit=body.limit)
        after = await client.fetch_item_status()
        active = {row.get("itemId") for row in after["limits"]}
        return {
            "ok": True,
            "message": resp.get("msg"),
            "confirmed": all((item_id in active) == body.limit for item_id in requested),
            "requested": requested,
            "limits": after["limits"],
            "limit_count": len(after["limits"]),
        }

    return await _with_client(_do)


@router.get("/methods")
async def get_method_status(
    identity: SessionIdentity = Depends(_require_menu_operator),
) -> dict[str, Any]:
    """做法（口味/加工方式）的沽清状态。

    与菜品沽清不同：``methodselloutview`` 一次返回**全部做法**，每条带
    ``isSellout`` 布尔位。这里把「全部」与「已沽清」分开返回，前端两个用途
    都能直接用；``maxModifyTime`` 是提交时的版本锚点。
    """

    async def _load(client: YintaiClient) -> dict[str, Any]:
        status = await client.fetch_method_sellouts()
        methods = status["methods"]
        sellouts = [row for row in methods if row.get("isSellout")]
        return {
            "methods": methods,
            "sellouts": sellouts,
            "method_count": len(methods),
            "sellout_count": len(sellouts),
            "max_modify_time": status["maxModifyTime"],
        }

    return await _with_client(_load)


@router.post("/method-sellout")
async def submit_method_sellout(
    body: MethodSelloutIn,
    identity: SessionIdentity = Depends(_require_menu_operator),
) -> dict[str, Any]:
    """沽清或解除做法沽清，提交后立刻复核状态。

    做法沽清是「按做法分类同步」的：提交时要带服务端给的 ``maxModifyTime``，
    所以这里先查一次拿到锚点与 ``methodTypeId``，提交后再查一次复核。
    """

    async def _do(client: YintaiClient) -> dict[str, Any]:
        requested = list(dict.fromkeys(body.method_ids))
        before = await client.fetch_method_sellouts()
        anchor = before["maxModifyTime"]
        by_id = {str(row.get("id")): row for row in before["methods"]}
        missing = [method_id for method_id in requested if method_id not in by_id]
        if missing:
            raise HTTPException(status_code=400, detail=f"未找到做法：{', '.join(missing)}")
        if not anchor:
            raise HTTPException(status_code=502, detail="服务端未返回做法沽清的 maxModifyTime")

        items = [
            {
                "methodId": method_id,
                "methodTypeId": by_id[method_id].get("parentId"),
            }
            for method_id in requested
        ]
        resp = await client.submit_method_sellout(
            items,
            sellout=body.sellout,
            max_modify_time=anchor,
            sellout_type=body.sellout_type,
        )
        after = await client.fetch_method_sellouts()
        active = {str(row.get("id")) for row in after["methods"] if row.get("isSellout")}
        return {
            "ok": True,
            "message": resp.get("msg"),
            # 与沽清/限量同样：写接口回执不可信，用查询结果说话
            "confirmed": all((method_id in active) == body.sellout for method_id in requested),
            "requested": requested,
            "sellouts": [row for row in after["methods"] if row.get("isSellout")],
            "sellout_count": sum(1 for row in after["methods"] if row.get("isSellout")),
        }

    return await _with_client(_do)
