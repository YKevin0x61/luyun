#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""企业微信自动推送 API。

鉴权口径（票 06）：这一页的**写操作**只接受浏览器登录会话（``require_session``），
读操作沿用 router 级的 ``verify_admin_token``（会话 / API token / 过渡密钥都行）。
分界线是「会不会改配置」：写接口用 token 调用一律 401 「需要登录」，页面是唯一调用方，
所以没有脚本会因此断掉（spec「鉴权与审计」）。
"""

import base64
import json
import logging
import re
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, Response, UploadFile
from pydantic import BaseModel, Field, field_validator, model_validator

from api.security import require_session, verify_admin_token
from services.hygiene.images import sniff_image_content_type
from database import get_db, DatabaseManager
from services import auth_service, wecom_audit
from services.wecom_outbox import (
    IMAGE_MENTION_TEXT,
    ResolvedTarget,
    resolve_targets,
    wecom_outbox,
)
from services.wecom_push_slots import (
    SCHEDULE_SLOT_LIMIT,
    ScheduleSlot,
    dump_slots,
    normalize_date,
    parse_slots,
    row_last_sent_at,
    schedule_text as schedule_text_of,
    slot_labels,
    slots_from_row,
)
from services.wecom_push_topics import (
    TOPIC_MANUAL_SEND,
    TOPIC_TEST_MESSAGE,
    WECOM_PUSH_API_VERSION,
    PushTopic,
    PushTrigger,
    all_topics,
    get_topic,
    topic_display_name,
)
from services.wecom_push_service import (
    RenderedMessage,
    ALLOWED_PUSH_TYPES,
    DATA_QUALITY_PUSH_TYPE,
    SALES_REPORT_PUSH_TYPE,
    WECOM_IMAGE_BYTE_LIMIT,
    WECOM_TEXT_BYTE_LIMIT,
    decrypt_webhook_url,
    encrypt_webhook_url,
    expand_messages,
    mask_webhook_url,
    validate_schedule_time,
    validate_webhook_url,
    wecom_push_service,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/wecom-push",
    tags=["企业微信推送"],
    dependencies=[Depends(verify_admin_token)],
)

# 群组重名是「名称已存在」而不是「服务器出错」：repo 层用返回 0 表达（它不复用同名
# 群组，见 `wecom_channel_group_create` 的理由），路由层把它翻成 400 给页面。
_DUPLICATE_GROUP_NAME = "群组名称已存在，请换一个"

def _image_mime_type(data: bytes) -> str:
    """预览时 data URL 的 MIME：自定义消息的图是压缩后的 JPEG，报表图是 PNG。"""
    return "image/jpeg" if data[:3] == b"\xff\xd8\xff" else "image/png"


# ISO 时间戳 → 页面上那串「2026-10-05 21:30:12」。只留到秒：卡片上不需要毫秒，
# 而 `last_sent_at` 由迁移 0016 搬来的历史行也长得不完全一样（有的没带时区）。
_SENT_AT_DISPLAY = re.compile(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})")


def _sent_at_display(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    matched = _SENT_AT_DISPLAY.match(text)
    return f"{matched.group(1)} {matched.group(2)}" if matched else text


def _topic_name(topic_id: str) -> str:
    """内容类型的显示名（注册表 → 内部类型 → 退回 id 本身）。

    退回 id 而不是丢掉这一行：库里可能留着某个已下线内容类型的订阅或出站行（注册表删了
    一类内容，历史还在），页面要看得见这一行才谈得上清理与排查。
    """
    return topic_display_name(topic_id)



def _channel_snapshot(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """渠道变更记录里的快照（没这一行说明这次是新建）。

    **只放名称、启停与掩码地址**：地址的明文与密文都不进审计表 —— 变更历史要能读出
    「改了什么」，但不该变成第二份凭据存储（页面上的渠道卡片显示的也正是掩码）。
    """
    if not row:
        return None
    return {
        "name": row.get("name", ""),
        "enabled": bool(row.get("enabled")),
        "url": row.get("webhook_url_masked", ""),
    }


async def _group_snapshot(
    db: DatabaseManager, group_id: int
) -> Optional[Dict[str, Any]]:
    """群组变更记录里的快照：名称 / 启停 / **成员名单**（成员是群组自身的配置）。

    成员用渠道名（不是 id）：记录要能直接读，页面上那几列不该再让人拿 id 去别处对照。
    渠道已经被删掉时退回 ``#id``，不丢这一项。
    """
    group = await db.wecom_channel_group_get(group_id)
    if group is None:
        return None
    members = await db.wecom_channel_group_members(group_id)
    names = {
        int(row["id"]): str(row.get("name") or "")
        for row in await db.wecom_webhooks_all()
    }
    # 按渠道 id 排（渠道的登记顺序），不是按名字排：名字是中文，字典序在这种地方
    # 只会让「谁先进来的」看不出来。
    return {
        "name": group.get("name", ""),
        "enabled": bool(group.get("enabled")),
        "members": [
            names.get(int(member["channel_id"])) or f"#{int(member['channel_id'])}"
            for member in sorted(members, key=lambda row: int(row["channel_id"]))
        ],
    }


def _subscription_snapshot(
    row: Optional[Dict[str, Any]], target_name: str
) -> Optional[Dict[str, Any]]:
    """订阅变更记录里的快照：内容类型 + 目标（渠道名或群组名）+ 启停。

    「订阅了什么」在接口上只有 id，记录里必须是名字 —— 半年后那个渠道可能已经删了，
    而这一列正是要回答「当时是谁把日报群取消的」。
    """
    if not row:
        return None
    return {
        # 订阅自己的 id（记录里那一行的标识；删除时快照取自删除前的同一行）。
        "id": row.get("id"),
        "topic_id": str(row.get("topic_id") or ""),
        "target_channel_id": row.get("target_channel_id"),
        "target_group_id": row.get("target_group_id"),
        "target_name": target_name,
        "enabled": bool(row.get("enabled")),
    }


def _subscription_name(topic_id: str, target_name: str) -> str:
    """订阅记录的对象名：「内容类型 → 目标」——历史里一眼看得出这是哪一条订阅。"""
    return f"{_topic_name(topic_id)} → {target_name or '（未知目标）'}"


async def _job_snapshot(db: DatabaseManager, job_id: int) -> Optional[Dict[str, Any]]:
    """任务变更记录里的快照：名称 / 内容类型 / 时间 / 启停（参数不逐字段铺开）。"""
    job = await db.wecom_job_get(job_id)
    if job is None:
        return None
    return {
        "name": job.get("name", ""),
        "topic_id": str(job.get("topic_id") or ""),
        "schedule_time": job.get("schedule_time", ""),
        # 一组触发点才看得出「改时间」到底改了什么；只记首行会让 11:30 → 21:30
        # 这种改动在变更历史里看起来毫无变化。
        "slots": [slot.as_dict() for slot in slots_from_row(job)],
        "enabled": bool(job.get("enabled")),
        "mention_all": bool(job.get("mention_all")),
    }


async def _record_audit(
    db: DatabaseManager, audit: Dict[str, Any], item: Dict[str, Any]
) -> None:
    """落一条变更记录：**这里吞掉一切异常，只记日志**。

    这是票面的硬要求 —— 审计写失败不能让原本成功的配置变更报错。业务事务在这一行之前
    就已经提交了，所以这里再抛出去只会把一个已经生效的变更在页面上显示成失败（店长会
    重做一次，于是变更被执行两遍）。

    ``db.wecom_audit_add`` 自己也会吞异常（与 ``wecom_repo.py`` 的既有方法一致），
    但这一层不依赖被调方守约：换成任何实现（真探到了爆炸路径）都不会穿到路由。
    用例见 ``tests/test_wecom_push_audit_api.py`` 的
    ``test_a_channel_change_still_succeeds_when_the_audit_write_fails``。
    """
    try:
        await db.wecom_audit_add({**item, "actor": (audit or {}).get("actor", "")})
    except Exception as exc:  # noqa: BLE001 - 审计绝不阻断业务
        logger.error("写入推送配置变更记录失败（这次变更仍然生效）: %s", exc)


# ── 配置变更历史（票 11）────────────────────────────────────────────────────
#
# 埋点落点：**挂在写路由的依赖上**（`audit_context`），业务函数一个字不用改 —— 处理函数
# 只在自己的身份参数里多一句 ``_audit=Depends(audit_context)``。好处有两条：
#
#   1. 门禁与身份只解析一次。这一页的写操作已经收紧成只接受浏览器会话
#      （票 06 的 `require_session`），操作人就是那个会话对应的管理员账号；
#   2. 新增写路由时忘不了它 —— 与既有的 `require_session` 契约测试同一处口径
#      （`test_wecom_push_channels_api.py` 里那条路由表断言）。
#
# `require_session` 本身**不动**：它返回的是 session id，而审计要的是账号名，并且
# 另外几处（卫生、备份、更新）也在用它，改返回值会波及那些调用方。
async def audit_context(_session: str = Depends(require_session)) -> Dict[str, Any]:
    """这一次写操作的审计上下文：操作人（登录账号名）。

    取名字失败（库还没初始化 / 连接抖动）**不抛**：审计缺一个人名，不该让一个本来能
    成功的配置变更报 500 —— 与「审计写失败只记日志」是同一条口径。名字取不到时留空串，
    记录照写（时间、动作、对象、前后值都还在）。
    """
    try:
        return {"actor": await auth_service.get_admin_username() or ""}
    except Exception as exc:  # noqa: BLE001 - 审计上下文绝不阻断业务
        logger.warning("读取审计操作人失败（记录仍会写入，操作人留空）: %s", exc)
        return {"actor": ""}


def _audit(row: Dict[str, Any]) -> Dict[str, Any]:
    """一条审计记录回给页面的形状（与 ``auditQuery`` 的筛选参数同名）。"""
    return {
        "id": int(row["id"]),
        "created_at": row.get("created_at") or "",
        "actor": row.get("actor") or "",
        "action": row.get("action") or "",
        "object_type": row.get("object_type") or "",
        "object_id": row.get("object_id"),
        "object_name": row.get("object_name") or "",
        "before": _audit_json(row.get("before_json")),
        "after": _audit_json(row.get("after_json")),
    }


def _audit_json(value: Any) -> Dict[str, Any]:
    """快照那一列是 JSON 文本；坏了就回空对象（这一行仍要读得出来）。"""
    try:
        parsed = json.loads(str(value or "{}"))
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


class WebhookIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=60)
    webhook_url: Optional[str] = Field(None, max_length=500)
    enabled: bool = True
    # 三态：None = 不动这一列。列表上的「停用 / 启用」快捷开关和旧的前端 bundle（PWA
    # 缓存）都不会带这个字段 —— 给它一个 `False` 默认值，点一下「停用」就会把「卫生群」
    # 标记清掉，而且界面上看不出来。
    hygiene_feed: Optional[bool] = None
    notes: str = Field("", max_length=200)

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str) -> str:
        normalized_name = value.strip()
        if not normalized_name:
            raise ValueError("名称不能为空")
        return normalized_name

    @field_validator("webhook_url")
    @classmethod
    def normalize_webhook_url(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return validate_webhook_url(value)


class JobSlotIn(BaseModel):
    """一个触发点：weekday 省略 = 每天都推，给了 0-6 就只在那天推；date 给了就是
    指定那一天的一次性（与 weekday 互斥，服务端以日期为准）。"""

    weekday: Optional[int] = Field(None, ge=0, le=6)
    time: str = Field(..., min_length=1, max_length=8)
    # 只在那一个日历日的这个时刻发一次；发完任务自动停用。
    date: Optional[str] = Field(None, max_length=10)

    @field_validator("time")
    @classmethod
    def normalize_time(cls, value: str) -> str:
        return validate_schedule_time(value)

    @field_validator("date")
    @classmethod
    def normalize_date_value(cls, value: Optional[str]) -> Optional[str]:
        """空串当成「每天」；给了日期就校验格式与是否存在（不让页面自己判）。"""
        return normalize_date(value)


class JobIn(BaseModel):
    """推送任务的新形状（票 08）：内容类型 + 参数 + 时间。

    任务**不再持有收件人** —— 收件人由这个内容类型的推送订阅决定（`webhook_id` 那
    一列已经不再被读，迁移 0018 只给它补了默认值）。旧形状的请求体（带 `webhook_id`）
    由 `reject_legacy_job_payload` 明确拒绝，见那里的注释。
    """

    name: str = Field(..., min_length=1, max_length=60)
    topic_id: str = Field(..., min_length=1, max_length=60)
    # 参数形状由内容类型的 schema 决定（注册表是唯一入口）：这里原样收下对象，校验交给
    # `topic.validate_params` —— 那边的错误文案才带得上字段名（"station: 档口不存在"）。
    params: Dict[str, Any] = Field(default_factory=dict)
    # 触发点：一条任务可以一天推两次（11:30 + 21:30），也可以只在周一、周三推。
    slots: List[JobSlotIn] = Field(default_factory=list)
    # 旧 bundle 只发一个时刻：当成「每天该时刻」一行，保存时写进 slots_json。
    schedule_time: str = ""
    enabled: bool = True
    notes: str = Field("", max_length=200)
    # 发送时 @所有人（企微 text 消息的 mentioned_list；图片消息没有这个字段，只发图的
    # 任务由出站补一条「见上图」的文字再 @，见 services/wecom_outbox.py）。
    mention_all: bool = False

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str) -> str:
        normalized_name = value.strip()
        if not normalized_name:
            raise ValueError("名称不能为空")
        return normalized_name

    @field_validator("schedule_time")
    @classmethod
    def normalize_schedule_time(cls, value: str) -> str:
        text = (value or "").strip()
        return validate_schedule_time(text) if text else ""

    @model_validator(mode="after")
    def check_slots(self) -> "JobIn":
        if len(self.slots) > SCHEDULE_SLOT_LIMIT:
            raise ValueError(f"一条任务最多 {SCHEDULE_SLOT_LIMIT} 个推送时间")
        if not self.slots and not self.schedule_time:
            raise ValueError("请至少填一个推送时间")
        return self


# 旧形状（页面已更新，浏览器里还缓存着旧 bundle）的字段：请求体里出现任一个，就认定
# 这是旧页面发来的。`webhook_id` 是**收件人**字段，必须明确拒绝 —— 静默忽略会让店长
# 以为改了收件人其实没改（spec「页面」一节）。
_LEGACY_JOB_FIELDS = ("webhook_id", "push_type", "date_range_mode", "station")
STALE_JOB_PAYLOAD = "页面已更新，请刷新后重试"


async def reject_legacy_job_payload(request: Request) -> None:
    """旧形状的任务写请求：400 + 明确文案，且**不产生任何写入**。

    作为依赖挂在路由上（FastAPI 先解析依赖、再校验 body 参数），所以它在 pydantic
    报「缺 topic_id」之前就拦下来 —— 店长看到的是「页面已更新，请刷新后重试」，
    而不是一串字段校验错误。
    """
    try:
        body = await request.json()
    except Exception:
        return  # 不是 JSON：交给 pydantic 去报那一条错
    if not isinstance(body, dict):
        return
    if any(field in body for field in _LEGACY_JOB_FIELDS):
        raise HTTPException(status_code=400, detail=STALE_JOB_PAYLOAD)


class SendTextIn(BaseModel):
    webhook_id: int = Field(..., gt=0)
    content: str = Field(..., min_length=1, max_length=30000)
    push_type: str = SALES_REPORT_PUSH_TYPE

    @field_validator("content")
    @classmethod
    def validate_content(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("发送内容不能为空")
        return value

    @field_validator("push_type")
    @classmethod
    def validate_push_type(cls, value: str) -> str:
        normalized = (value or SALES_REPORT_PUSH_TYPE).strip()
        if normalized not in ALLOWED_PUSH_TYPES:
            raise ValueError("推送类型不支持")
        return normalized


class ChannelGroupIn(BaseModel):
    """群组的新增 / 改名。``enabled`` 与 ``notes`` 给默认值，改名时可以只发名称。"""

    name: str = Field(..., min_length=1, max_length=60)
    enabled: bool = True
    notes: str = Field("", max_length=200)

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("群组名称不能为空")
        return normalized


class GroupMemberIn(BaseModel):
    channel_id: int = Field(..., gt=0)


class SubscriptionIn(BaseModel):
    """订阅的勾选与取消。

    ``target_channel_id`` 与 ``target_group_id`` 恰好给一个（数据库同款 CHECK）。
    ``enabled`` 只有 POST 用得上：GET 之外的取消勾选走 DELETE（删行），而
    ``enabled=False`` 是**停用**——两者的区别见 `wecom_subscription_delete_for`。
    """

    topic_id: str = Field(..., min_length=1, max_length=60)
    target_channel_id: Optional[int] = Field(None, gt=0)
    target_group_id: Optional[int] = Field(None, gt=0)
    enabled: bool = True

    @field_validator("topic_id")
    @classmethod
    def check_topic(cls, value: str) -> str:
        normalized = (value or "").strip()
        if get_topic(normalized) is None:
            raise ValueError(f"未知的推送内容类型: {normalized}")
        return normalized

    @model_validator(mode="after")
    def check_target(self) -> "SubscriptionIn":
        if (self.target_channel_id is None) == (self.target_group_id is None):
            raise ValueError("订阅必须且只能指定一个目标（渠道或群组）")
        return self


def _safe_webhook(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["name"],
        "webhook_url_masked": row.get("webhook_url_masked", ""),
        "enabled": bool(row.get("enabled")),
        "hygiene_feed": bool(row.get("hygiene_feed")),
        "notes": row.get("notes", ""),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        # 渠道卡片要显示的最近一次发送成功时间（票 06/07）。群组与订阅内容在
        # /subscriptions 那一侧；「被几条任务引用」随票 08 一起下掉了 —— 任务不再绑定
        # 渠道，那个数在新模型里恒为 0。
        "last_sent_at": row.get("last_sent_at") or "",
    }


def _delivery_trigger(topic_id: str, idempotency_key: str, schedule_id: Any) -> str:
    """这条投递是怎么发起的：页面那一列要在一屏内回答「手动还是定时」。

    出站表没有 trigger 列（迁移 0016 只加了 ``schedule_id`` 与幂等键），但发起方式
    全都留在这三样里，所以判据只用已有数据、不为了显示加列：

    - ``legacy:`` 开头是迁移搬进来的历史行：当时没有这套语义，如实回 ``legacy``，
      不猜成「定时」；
    - 测试发送与销售报表页的「推送」各有自己的内部内容类型（它们不进订阅矩阵）；
    - 定时任务的「立即发送」与到点投递走同一条 ``enqueue_job``，差异只在幂等键里那段
      ``#manual#``（``services/wecom_push_service.py`` 的 ``send_job_now``）；
    - 剩下带 ``schedule_id`` 的是定时投递，不带的是事件触发（未映射菜品、采集失败…）。
      事件行没有任务，把它算成「定时」是错的 —— 票面只列了三种，这里是它的超集。
    """
    key = str(idempotency_key or "")
    if key.startswith("legacy:"):
        return "legacy"
    if topic_id == TOPIC_TEST_MESSAGE:
        return "test"
    if topic_id == TOPIC_MANUAL_SEND or "#manual#" in key:
        return "manual"
    if schedule_id is not None:
        return "scheduled"
    return "event"


def _delivery_row(
    row: Dict[str, Any],
    channels: Dict[int, Dict[str, Any]],
    jobs: Optional[Dict[int, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """一条发送记录回给页面的形状（票 07 / 03）。

    字段就是页面表格的那几列（时间 / 目标渠道 / 内容类型 / 任务 / 状态 / 字节数 /
    尝试次数 / 最后一次错误）加上 `content_summary`（鼠标悬停能认出这是哪一封）与
    `finished_at`（终态时间；没完成的行没有）。

    「哪条任务」= `schedule_id` + `job_name` + `trigger`：`schedule_id` 早就在表里
    （`migrations/pg/0016`），只是以前没投影出来。任务被删之后名字取不到，`job_name`
    回空串而 `schedule_id` 仍然留着 —— 页面据此写「任务 #12（已删除）」，历史投递不会
    变成空行。
    """
    channel_id = row.get("target_channel_id")
    channel = channels.get(int(channel_id)) if channel_id is not None else None
    topic_id = str(row.get("topic_id") or "")
    schedule_id = row.get("schedule_id")
    job = (jobs or {}).get(int(schedule_id)) if schedule_id is not None else None
    return {
        "id": int(row["id"]),
        "created_at": row.get("created_at") or "",
        "finished_at": row.get("finished_at") or "",
        "channel_id": int(channel_id) if channel_id is not None else None,
        # 渠道删掉之后名字取不到：回空串而不是让整行读不出来（历史不该跟着渠道消失）。
        "channel_name": channel.get("name", "") if channel else "",
        "topic_id": topic_id,
        # 注册表里没有这个 id（内容类型下过线）就退回 id：页面要看得见这一行。
        "topic_name": _topic_name(topic_id),
        "schedule_id": int(schedule_id) if schedule_id is not None else None,
        "job_name": str(job.get("name") or "") if job else "",
        "trigger": _delivery_trigger(
            topic_id, row.get("idempotency_key", ""), schedule_id
        ),
        "status": str(row.get("status") or ""),
        "message_bytes": int(row.get("message_bytes") or 0),
        "attempts": int(row.get("attempts") or 0),
        "last_error": str(row.get("last_error") or ""),
        "content_summary": str(row.get("content_summary") or ""),
    }


async def _channel_last_sent(db: DatabaseManager) -> Dict[int, str]:
    """每个渠道最近一次**成功**投递的完成时间（`{channel_id: ISO}`）。

    成功一次 = 出站表里 status = sent 的那一行，按渠道取 `MAX(finished_at)`：**聚合，
    不是采样**。以前是「取最近 200 条成功记录、按渠道挑首条」，一个长期没发过的群，
    它那条成功记录早被挤出窗口，卡片就显示成「从未发送」—— 恰恰是「这个地址是不是
    失效了」最需要的那一眼给出的却是错的（用户故事 26）。

    取不到（从未成功过）就不在字典里，页面上显示「从未发送」。
    """
    return await db.wecom_channel_last_sent()


async def _subscription_targets(db: DatabaseManager) -> Dict[str, Any]:
    """订阅矩阵一次取全，返回 ``{topics, channels, groups}``（页面上两处都读这一份）。

    - ``topics``：行 = 内容类型（注册表顺序），每行带它订阅到的渠道
      （``channels: [{id, enabled, via_group}]``）、整组订阅它的群组
      （``groups: [{id, name, enabled}]``）与 ``contains_employee_photos``；
    - ``channels``：列 = **全部渠道**，每个带启停 / 备注 / 所属群组 / 订阅了哪些内容 /
      最近一次发送成功时间。列取全渠道而不是「只取被订阅到的」：新建但还没勾过订阅的
      渠道也要出现在矩阵上（否则没有可勾的位置），而渠道卡片本来就要显示未被订阅的群。
    - ``groups``：群组与成员（``{id, name, enabled, notes, member_channel_ids}``），
      与 ``/webhooks`` 的 ``groups`` 同一份口径 —— 页面据此画出「群组整体订阅」那些行
      （GLOSSARY「推送渠道群组 … 可以整体被订阅」）。

    ``via_group`` 只在**仅**经群组命中时为真：页面据此把那一格画成只读的「经群组订阅」
    （直接取消勾选写的是 channel 级停用行，群组仍覆盖它，重载后还是勾着 —— 死交互）。
    """
    subscriptions = await db.wecom_subscriptions_all()
    group_rows = await db.wecom_channel_groups_all()
    groups = {int(group["id"]): group for group in group_rows}
    members_map = await db.wecom_channel_group_members_map()

    # 每个渠道订阅了哪些内容类型：直接订阅 + 经由群组（两种来路都要在卡片上看得出来）。
    by_channel: Dict[int, Dict[str, Any]] = {}
    # 每个内容类型被哪些群组**整组**订阅了（含群组已停用的那几行：订阅还在、投递暂停，
    # 矩阵上要显示成「已停用（订阅保留）」，与停用渠道的格子同一套语义）。
    groups_by_topic: Dict[str, set] = {}
    for subscription in subscriptions:
        if not subscription.get("enabled"):
            continue  # 停用的订阅不算「订阅了这类内容」
        topic_id = str(subscription["topic_id"])
        group_id = subscription.get("target_group_id")
        if group_id is None:
            entries = [(int(subscription["target_channel_id"]), False)]
        else:
            groups_by_topic.setdefault(topic_id, set()).add(int(group_id))
            group = groups.get(int(group_id))
            if group is None or not group.get("enabled"):
                continue  # 群组停用：这一组订阅暂停（与 resolve_targets 同一口径）
            entries = [
                (int(member["channel_id"]), True)
                for member in members_map.get(int(group_id), [])
            ]
        for channel_id, via_group in entries:
            item = by_channel.setdefault(channel_id, {"topics": {}, "groups": set()})
            existing = item["topics"].get(topic_id)
            # 一条订阅可以同时命中（渠道直接订阅 + 所属群组订阅）：直接订阅那条
            # 说了算，`via_group` 只在**仅**经群组命中时为真。
            if existing is None or (existing["via_group"] and not via_group):
                item["topics"][topic_id] = {"via_group": via_group}
            if via_group:
                item["groups"].add(int(group_id))

    # 渠道所属的群组还有一条来路：成员关系本身（没被订阅的群组也要显示在卡片上）。
    for group_id, members in members_map.items():
        group = groups.get(group_id)
        if group is None:
            continue
        for member in members:
            channel_id = int(member["channel_id"])
            by_channel.setdefault(channel_id, {"topics": {}, "groups": set()})["groups"].add(group_id)

    channels = {int(row["id"]): row for row in await db.wecom_webhooks_all()}
    last_sent = await _channel_last_sent(db)

    def channel_payload(channel_id: int) -> Optional[Dict[str, Any]]:
        channel = channels.get(channel_id)
        if channel is None:
            return None
        item = by_channel.get(channel_id, {"topics": {}, "groups": set()})
        return {
            "id": channel_id,
            "name": channel.get("name", ""),
            "enabled": bool(channel.get("enabled")),
            "notes": channel.get("notes", ""),
            "webhook_url_masked": channel.get("webhook_url_masked", ""),
            "last_sent_at": last_sent.get(channel_id, ""),
            # 渠道卡片显示的两样：所属群组与订阅了哪些内容（含「经群组来的」这一层）。
            # 名字在这里就取好，页面不必再拿 id 去两张表里对照。
            "groups": [
                {
                    "id": group_id,
                    "name": groups.get(group_id, {}).get("name", ""),
                    "enabled": bool(groups.get(group_id, {}).get("enabled")),
                }
                for group_id in sorted(item["groups"])
            ],
            "topics": [
                {
                    "id": topic_id,
                    "name": _topic_name(topic_id),
                    "via_group": entry["via_group"],
                }
                for topic_id, entry in sorted(item["topics"].items())
            ],
        }

    def topic_payload(
        topic,
        subscribed_channels: List[Dict[str, Any]],
        subscribed_group_ids: List[int],
    ) -> Dict[str, Any]:
        return {
            "id": topic.id,
            "name": topic.name,
            "triggers": [trigger.value for trigger in topic.triggers_in_order],
            "contains_employee_photos": topic.contains_employee_photos,
            "default_schedule_time": topic.default_schedule_time,
            # `{id, enabled, via_group}` 而不是 id 数组：页面要判「订阅了但渠道全停着」——
            # 那等于一条都不发，与零订阅同一种要亮出来的状态（用户故事 9）；`via_group`
            # 让那一格能画成只读的「经群组订阅」（票 08）。
            "channels": [
                {
                    "id": int(item["id"]),
                    "enabled": bool(channels[int(item["id"])].get("enabled")),
                    "via_group": bool(item["via_group"]),
                }
                for item in sorted(subscribed_channels, key=lambda entry: int(entry["id"]))
            ],
            # 整组订阅这一行内容类型的群组（票 08）：页面据此画「群组 × 内容类型」的勾选，
            # 并在一格都不发时说出是哪个群组订的。
            "groups": [
                {
                    "id": group_id,
                    "name": groups.get(group_id, {}).get("name", ""),
                    "enabled": bool(groups.get(group_id, {}).get("enabled")),
                }
                for group_id in sorted(subscribed_group_ids)
            ],
        }

    rows = []
    for topic in all_topics():
        subscribed_channels = [
            {"id": channel_id, "via_group": item["topics"][topic.id]["via_group"]}
            for channel_id, item in sorted(by_channel.items())
            if topic.id in item["topics"] and channel_id in channels
        ]
        rows.append(topic_payload(
            topic, subscribed_channels, groups_by_topic.get(topic.id, set())
        ))

    # 列：全部渠道，按名称排序（矩阵的列序与群组下拉的选项序一致）。
    column_ids = sorted(channels, key=lambda cid: str(channels[cid].get("name", "")))
    return {
        "topics": rows,
        "channels": [
            payload
            for payload in (channel_payload(cid) for cid in column_ids)
            if payload is not None
        ],
        "groups": [
            _group_payload(group, members_map.get(int(group["id"]), []))
            for group in group_rows
        ],
    }


async def _channel_card(db: DatabaseManager, channel_id: int) -> Optional[Dict[str, Any]]:
    """单个渠道的**最新**卡片形状，与 /webhooks 的 ``channels`` 同一份口径。

    新建 / 改名 / 启停之后把它回给页面：省掉一次整页重拉，也保证卡片上那几样
    （所属群组、订阅内容、最近一次发送成功）不会出现「本地拼的」与「拉来的」两份口径。
    """
    matrix = await _subscription_targets(db)
    for channel in matrix["channels"]:
        if int(channel["id"]) == int(channel_id):
            return channel
    return None


def _group_payload(group: Dict[str, Any], members: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {
        "id": int(group["id"]),
        "name": group.get("name", ""),
        "enabled": bool(group.get("enabled")),
        "notes": group.get("notes", ""),
        "member_channel_ids": sorted(int(m["channel_id"]) for m in members),
    }


async def _groups_with_members(db: DatabaseManager) -> List[Dict[str, Any]]:
    members_map = await db.wecom_channel_group_members_map()
    return [
        _group_payload(group, members_map.get(int(group["id"]), []))
        for group in await db.wecom_channel_groups_all()
    ]


async def _jobs_payload(
    db: DatabaseManager, rows: Optional[List[Dict[str, Any]]] = None
) -> List[Dict[str, Any]]:
    """推送任务回给页面的形状（票 08）。

    任务只描述「内容类型 + 参数 + 时间」；卡片要显示的**订阅目标数**由服务端按订阅
    求解后给出（页面不自己推）。同一个内容类型只求解一次 —— 多条任务共用一份结果。
    """
    jobs = await db.wecom_jobs_all() if rows is None else rows
    targets_by_topic: Dict[str, List[ResolvedTarget]] = {}
    for job in jobs:
        topic_id = str(job.get("topic_id") or "")
        if topic_id and topic_id not in targets_by_topic:
            targets_by_topic[topic_id] = await resolve_targets(db, topic_id)
    return [
        _job_payload(job, targets_by_topic.get(str(job.get("topic_id") or ""), []))
        for job in jobs
    ]


def _job_payload(row: Dict[str, Any], targets: List[ResolvedTarget]) -> Dict[str, Any]:
    topic_id = str(row.get("topic_id") or "")
    try:
        params = json.loads(str(row.get("params_json") or "{}"))
    except ValueError:
        params = {}
    params = params if isinstance(params, dict) else {}
    slots = slots_from_row(row)
    schedule_time = slots[0].time if slots else str(row.get("schedule_time") or "")
    state = wecom_push_service.today_schedule(row)
    return {
        "id": int(row["id"]),
        "name": row.get("name", ""),
        "topic_id": topic_id,
        # 注册表里没有这个 id（内容类型下过线）就退回 id：页面要看得见这一行。
        "topic_name": _topic_name(topic_id),
        "params": params,
        "slots": [slot.as_dict() for slot in slots],
        # 兼容字段：旧 bundle 只认一个时刻，取第一条触发点。
        "schedule_time": schedule_time,
        # 每行的独立标签（「周一 09:00」「每天 11:30」），供卡片按行展示。
        "schedule_labels": slot_labels(slots),
        # 卡片上那一枚时间徽章：每周触发的内容类型写成「每周日 13:00」—— 只写 13:00
        # 会让店长以为它每天都推。中文名与注册表同一份（`WEEKDAY_LABELS`）。
        "schedule_text": schedule_text_of(slots),
        "enabled": bool(row.get("enabled")),
        # 发送时 @所有人：卡片与编辑表单都要回显这一项。
        "mention_all": bool(row.get("mention_all")),
        "last_sent_date": row.get("last_sent_date", ""),
        # 卡片上「上次发送：11-23 21:30」用的具体时刻（只记到日期看不出是哪一次）。
        "last_sent_at": row_last_sent_at(row),
        # 今天这一次到点了没发：`sent` / `pending` / `missed` / `off`。
        # 只读判断，与调度循环用同一把尺子（`WecomPushService.today_state`）—— 页面自己
        # 算营业日会与调度器各说一套。
        "today_state": state["state"],
        # 今天哪几个点漏发了：卡片只在这一栏有货时提示，正常不显示。
        "missed_slots": state["missed"],
        # 下一个要触发的时刻（HH:MM），今天已全部发完时为空。
        "next_time": state["next_time"],
        # 全部触发点都是指定日期 = 一次性任务；发完（每个点都发过、且都过了）之后
        # 调度器会自动停用，卡片据此显示「已完成（一次性）」。
        "one_off": state["one_off"],
        "one_off_finished": state["one_off_finished"],
        "notes": row.get("notes", ""),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        # 订阅目标数：停用的渠道**也算**（订阅保留、投递跳过并在记录里写明原因）。
        "target_count": len(targets),
    }



def _job_topic(payload: JobIn) -> PushTopic:
    """任务的内容类型：必须存在，而且必须支持定时触发。"""
    topic = get_topic(payload.topic_id)
    if topic is None:
        raise HTTPException(
            status_code=400, detail=f"未知的推送内容类型: {payload.topic_id}"
        )
    if PushTrigger.SCHEDULED not in topic.triggers:
        raise HTTPException(
            status_code=400,
            detail=f"「{topic.name}」不支持定时触发，不能建成推送任务",
        )
    return topic


def _job_slots(payload: JobIn) -> List[ScheduleSlot]:
    """请求体 → 触发点列表：去重、上限、格式校验都在 `parse_slots` 里一并把关。

    顶层 `schedule_time` 是旧 bundle 的字段，只在 `slots` 为空时当作「每天该时刻」一行。
    """
    try:
        return parse_slots(
            [slot.model_dump() for slot in payload.slots],
            fallback_time=payload.schedule_time,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


def _require_weekly_slots(topic: PushTopic, slots: List[ScheduleSlot]) -> None:
    """每周任务必须给每个触发点选星期几。

    `weekday=None` 是「每天」：用在周任务上等于把一周一张的排班图变成每天一张。这里
    保存时就拒 —— 让调度侧静默跳过虽然也不会发错，但店长看不到原因。
    """
    if not topic.weekly:
        return
    for slot in slots:
        if slot.is_one_off:
            # 指定日期的点自带「哪一天」，不需要星期几（周排班表也可以在某一天发一次）。
            continue
        if slot.weekday is None:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"「{topic.name}」是每周任务，每个推送时间都要选星期几"
                    f"（现在 {slot.time} 是每天）"
                ),
            )


def _job_params(topic: PushTopic, payload: JobIn) -> Dict[str, Any]:
    """参数按注册表校验（内容类型的 schema 是唯一入口）。

    时间**不在参数里**：一条任务的时间和它推的内容是两回事，多个触发点共享同一份
    参数（档口、日报模块），时刻存在 `slots_json`。
    """
    try:
        return topic.validate_params(payload.params, trigger=PushTrigger.SCHEDULED)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# ------------------------------------------------------- 自定义消息的图片上传 / 读取
# 自定义消息要发一张店长自己选的图。图**不建素材库**：上传即落盘在
# `DATABASE_DIR/wecom-push-images/`，任务参数里只存引用 id，发送与预览时才读成字节
# （`services/wecom_push_images.py`）。这样任务行与出站行不会各自驮着一份 base64，
# 历史发送记录也不会因为后来换了图就跟着变。
_PUSH_IMAGE_UPLOAD_LIMIT = 10 * 1024 * 1024
_UPLOAD_CHUNK_BYTES = 256 * 1024

# iPhone 相机默认存 HEIC（`....ftyp<brand>`）：PIL 解码不了，也不是「坏图」。单独认出来
# 说一句能照做的话（转成 JPG），比笼统的「换一张」有用。
_HEIF_BRANDS = (b"heic", b"heix", b"hevc", b"heim", b"heis", b"hevm", b"hevs", b"mif1", b"msf1", b"avif")


def _looks_like_heif(data: bytes) -> bool:
    return len(data) >= 12 and data[4:8] == b"ftyp" and data[8:12] in _HEIF_BRANDS


async def _read_push_image_upload(file: UploadFile) -> bytes:
    """按块读上传，超 10MB 就 413 —— 先看 `size` 再边读边判，不把整个文件读进内存。"""
    declared = getattr(file, "size", None)
    if declared is not None and declared > _PUSH_IMAGE_UPLOAD_LIMIT:
        raise HTTPException(status_code=413, detail="图片不能超过 10 MB")
    data = bytearray()
    while True:
        chunk = await file.read(_UPLOAD_CHUNK_BYTES)
        if not chunk:
            break
        data.extend(chunk)
        if len(data) > _PUSH_IMAGE_UPLOAD_LIMIT:
            raise HTTPException(status_code=413, detail="图片不能超过 10 MB")
    return bytes(data)


@router.post("/images")
async def upload_push_image(
    file: UploadFile = File(...),
    _session: str = Depends(require_session),
):
    """上传自定义消息的一张图，返回引用 id（任务参数里填它）。

    类型按**字节内容**识别，不信客户端的 Content-Type（SVG 里的 <script> 会跟着同源
    响应头执行，是存储型 XSS；与卫生、损耗两处同一判据）。图在这里就压到企微 2MB
    以内：压不下去直接 400，而不是存一张发不出去的图、等发送记录里才报错。
    """
    from services.wecom_push_images import (
        MAX_PUSH_IMAGE_BYTES,
        PushImageError,
        fit_push_image,
        push_image_store,
    )

    data = await _read_push_image_upload(file)
    if not data:
        raise HTTPException(status_code=400, detail="图片是空的：请重新选一张")
    if sniff_image_content_type(data) is None:
        if _looks_like_heif(data):
            raise HTTPException(
                status_code=400,
                detail="这是 iPhone 相机默认的 HEIC 格式，网页这边处理不了：请先转成 JPG 再上传",
            )
        raise HTTPException(status_code=400, detail="这不是一张能用的图片：请换 JPG / PNG")
    try:
        fitted = fit_push_image(data, max_bytes=MAX_PUSH_IMAGE_BYTES)
    except PushImageError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    image_id = push_image_store().put(fitted)
    return {
        "success": True,
        "image_id": image_id,
        "url": f"/api/wecom-push/images/{image_id}",
        "byte_length": len(fitted),
        "limit": MAX_PUSH_IMAGE_BYTES,
    }


@router.get("/images/{image_id}")
async def read_push_image(image_id: str) -> Response:
    """读回一张已上传的图（表单里的缩略图、预览）。内容寻址，可以放心让浏览器缓存。"""
    from services.wecom_push_images import PushImageError, push_image_store

    try:
        data = push_image_store().get(image_id)
    except (PushImageError, FileNotFoundError):
        raise HTTPException(status_code=404, detail="图片不存在")
    return Response(
        content=data,
        media_type="image/jpeg",
        headers={"Cache-Control": "private, max-age=86400"},
    )


@router.get("/webhooks")
async def list_webhooks(db: DatabaseManager = Depends(get_db)):
    """渠道列表。

    **票 06 改了形状**：原来是 ``{"success", "webhooks"}`` 一个键，现在多了
    ``topics``（列：矩阵上的渠道）与 ``groups``（群组与成员）。旧 bundle 读的是
    ``data.webhooks``，那一支原样保留 —— 它只是拿不到新字段，不会报错。
    """
    matrix = await _subscription_targets(db)
    rows = await db.wecom_webhooks_all()
    last_sent = await _channel_last_sent(db)
    return {
        "success": True,
        "webhooks": [
            _safe_webhook({**row, "last_sent_at": last_sent.get(int(row["id"]), "")})
            for row in rows
        ],
        "channels": matrix["channels"],
        "topics": matrix["topics"],
        "groups": matrix["groups"],
    }


@router.post("/webhooks")
async def create_webhook(
    payload: WebhookIn,
    db: DatabaseManager = Depends(get_db),
    _session: str = Depends(require_session),
    audit: Dict[str, Any] = Depends(audit_context),
):
    if not payload.webhook_url:
        raise HTTPException(status_code=400, detail="webhook 地址不能为空")
    new_id = await db.wecom_webhook_create({
        "name": payload.name,
        "webhook_url_encrypted": encrypt_webhook_url(payload.webhook_url),
        "webhook_url_masked": mask_webhook_url(payload.webhook_url),
        "enabled": payload.enabled,
        "hygiene_feed": bool(payload.hygiene_feed),
        "notes": payload.notes,
    })
    if not new_id:
        raise HTTPException(status_code=500, detail="创建 webhook 失败")
    row = await db.wecom_webhook_get(new_id)
    await _record_audit(db, audit, wecom_audit.record(
        action=wecom_audit.AUDIT_ACTION_CREATE,
        object_type=wecom_audit.AUDIT_OBJECT_CHANNEL,
        object_id=new_id,
        object_name=str((row or {}).get("name") or payload.name),
        after=_channel_snapshot(row),
    ))
    # 旧 bundle 读 `webhook`，新页面读 `channel`（多带最近发送时间等）：两个都给，
    # 形状不变的那一支保持原样。
    return {"success": True, "webhook": _safe_webhook(row), "channel": await _channel_card(db, new_id)}


@router.put("/webhooks/{webhook_id}")
async def update_webhook(
    webhook_id: int,
    payload: WebhookIn,
    db: DatabaseManager = Depends(get_db),
    _session: str = Depends(require_session),
    audit: Dict[str, Any] = Depends(audit_context),
):
    existing = await db.wecom_webhook_get(webhook_id)
    if not existing:
        raise HTTPException(status_code=404, detail="webhook 不存在")
    update_values: Dict[str, Any] = {
        "name": payload.name,
        "enabled": payload.enabled,
        "notes": payload.notes,
    }
    if payload.webhook_url:
        update_values["webhook_url_encrypted"] = encrypt_webhook_url(payload.webhook_url)
        update_values["webhook_url_masked"] = mask_webhook_url(payload.webhook_url)
    # 只有明确给了 true/false 才写这一列：不传（快捷开关、旧 bundle）就是"不动"。
    if payload.hygiene_feed is not None:
        update_values["hygiene_feed"] = bool(payload.hygiene_feed)
    ok = await db.wecom_webhook_update(webhook_id, update_values)
    if not ok:
        raise HTTPException(status_code=500, detail="更新 webhook 失败")
    row = await db.wecom_webhook_get(webhook_id)
    await _record_audit(db, audit, wecom_audit.record(
        # 启停单列成 enable / disable（列表上的快捷开关正是这一种），其余是 update。
        action=wecom_audit.action_for_change(
            _channel_snapshot(existing), _channel_snapshot(row)
        ),
        object_type=wecom_audit.AUDIT_OBJECT_CHANNEL,
        object_id=webhook_id,
        object_name=str((row or {}).get("name") or payload.name),
        before=_channel_snapshot(existing),
        after=_channel_snapshot(row),
    ))
    return {
        "success": True,
        "webhook": _safe_webhook(row),
        "channel": await _channel_card(db, webhook_id),
    }


@router.delete("/webhooks/{webhook_id}")
async def delete_webhook(
    webhook_id: int,
    db: DatabaseManager = Depends(get_db),
    _session: str = Depends(require_session),
    audit: Dict[str, Any] = Depends(audit_context),
):
    """删除渠道。

    删除不拒绝：任务**不再绑定渠道**（票 08），删一个渠道不会让任何任务失效 —— 收件人
    由订阅决定。被订阅引用时不拒绝 —— 订阅与群组成员是跟着渠道走的附属关系（外键级联），
    删除渠道就是取消它全部的订阅，提示里把这层说清楚。
    """
    existing = await db.wecom_webhook_get(webhook_id)
    subscriptions = await db.wecom_subscriptions_all()
    drops_subscription = any(
        int(item.get("target_channel_id") or 0) == webhook_id for item in subscriptions
    )
    groups = await db.wecom_channel_groups_of_channel(webhook_id)
    group_note = ""
    if groups:
        names = "、".join(f"「{group.get('name')}」" for group in groups)
        group_note = f"；它同时会从群组 {names} 里移除"
    if drops_subscription:
        group_note += "；它的订阅会一并取消"
    ok = await db.wecom_webhook_delete(webhook_id)
    if not ok:
        raise HTTPException(status_code=500, detail="删除 webhook 失败")
    # 快照在删除**之前**取（上面那一行），删完就查不到名字了。
    await _record_audit(db, audit, wecom_audit.record(
        action=wecom_audit.AUDIT_ACTION_DELETE,
        object_type=wecom_audit.AUDIT_OBJECT_CHANNEL,
        object_id=webhook_id,
        object_name=str((existing or {}).get("name") or f"#{webhook_id}"),
        before=_channel_snapshot(existing),
    ))
    return {"success": True, "message": f"渠道已删除{group_note}"}


@router.post("/webhooks/{webhook_id}/test")
async def test_webhook(
    webhook_id: int,
    db: DatabaseManager = Depends(get_db),
    _session: str = Depends(require_session),
):
    try:
        result = await wecom_push_service.send_test_message(db, webhook_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return result


# ── 渠道群组与成员 ──────────────────────────────────────────────────────────


@router.get("/channel-groups")
async def list_channel_groups(db: DatabaseManager = Depends(get_db)):
    return {"success": True, "groups": await _groups_with_members(db)}


@router.post("/channel-groups")
async def create_channel_group(
    payload: ChannelGroupIn,
    db: DatabaseManager = Depends(get_db),
    _session: str = Depends(require_session),
    audit: Dict[str, Any] = Depends(audit_context),
):
    group_id = await db.wecom_channel_group_create({
        "name": payload.name,
        "enabled": payload.enabled,
        "notes": payload.notes,
    })
    if not group_id:
        raise HTTPException(status_code=400, detail=_DUPLICATE_GROUP_NAME)
    detail = await _group_detail(db, group_id)
    await _record_audit(db, audit, wecom_audit.record(
        action=wecom_audit.AUDIT_ACTION_CREATE,
        object_type=wecom_audit.AUDIT_OBJECT_GROUP,
        object_id=group_id,
        object_name=payload.name,
        after=await _group_snapshot(db, group_id),
    ))
    return {"success": True, "group": detail}


@router.put("/channel-groups/{group_id}")
async def update_channel_group(
    group_id: int,
    payload: ChannelGroupIn,
    db: DatabaseManager = Depends(get_db),
    _session: str = Depends(require_session),
    audit: Dict[str, Any] = Depends(audit_context),
):
    if await db.wecom_channel_group_get(group_id) is None:
        raise HTTPException(status_code=404, detail="渠道群组不存在")
    before = await _group_snapshot(db, group_id)
    ok = await db.wecom_channel_group_update(group_id, {
        "name": payload.name,
        "enabled": payload.enabled,
        "notes": payload.notes,
    })
    if not ok:
        raise HTTPException(status_code=500, detail="更新渠道群组失败")
    after = await _group_snapshot(db, group_id)
    await _record_audit(db, audit, wecom_audit.record(
        action=wecom_audit.action_for_change(before, after),
        object_type=wecom_audit.AUDIT_OBJECT_GROUP,
        object_id=group_id,
        object_name=payload.name,
        before=before,
        after=after,
    ))
    return {"success": True, "group": await _group_detail(db, group_id)}


@router.delete("/channel-groups/{group_id}")
async def delete_channel_group(
    group_id: int,
    db: DatabaseManager = Depends(get_db),
    _session: str = Depends(require_session),
    audit: Dict[str, Any] = Depends(audit_context),
):
    """删除群组：成员与指向它的订阅一起走（spec 用户故事 8 的另一面 —— 保留组就是
    「停用」，那一条用 PUT 改 enabled）。"""
    existing = await db.wecom_channel_group_get(group_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="渠道群组不存在")
    before = await _group_snapshot(db, group_id)
    ok = await db.wecom_channel_group_delete(group_id)
    if not ok:
        raise HTTPException(status_code=500, detail="删除渠道群组失败")
    await _record_audit(db, audit, wecom_audit.record(
        action=wecom_audit.AUDIT_ACTION_DELETE,
        object_type=wecom_audit.AUDIT_OBJECT_GROUP,
        object_id=group_id,
        object_name=str(existing.get("name") or f"#{group_id}"),
        before=before,
    ))
    return {"success": True}


@router.post("/channel-groups/{group_id}/members")
async def add_channel_group_member(
    group_id: int,
    payload: GroupMemberIn,
    db: DatabaseManager = Depends(get_db),
    _session: str = Depends(require_session),
    audit: Dict[str, Any] = Depends(audit_context),
):
    if await db.wecom_channel_group_get(group_id) is None:
        raise HTTPException(status_code=404, detail="渠道群组不存在")
    channel = await db.wecom_webhook_get(payload.channel_id)
    if channel is None:
        raise HTTPException(status_code=404, detail="渠道不存在")
    before = await _group_snapshot(db, group_id)
    ok = await db.wecom_channel_group_add_member(group_id, payload.channel_id)
    if not ok:
        raise HTTPException(status_code=500, detail="添加群组成员失败")
    after = await _group_snapshot(db, group_id)
    # 成员变更记在**群组**这一行上（成员是群组自身的配置），动作仍是 update：
    # 「渠道 X 什么时候进的这个组」在历史的变更内容里看得见。
    await _record_audit(db, audit, wecom_audit.record(
        action=wecom_audit.AUDIT_ACTION_UPDATE,
        object_type=wecom_audit.AUDIT_OBJECT_GROUP,
        object_id=group_id,
        object_name=str(channel.get("name") or f"#{payload.channel_id}"),
        before=before,
        after=after,
    ))
    return {"success": True, "group": await _group_detail(db, group_id)}


@router.delete("/channel-groups/{group_id}/members/{channel_id}")
async def remove_channel_group_member(
    group_id: int,
    channel_id: int,
    db: DatabaseManager = Depends(get_db),
    _session: str = Depends(require_session),
    audit: Dict[str, Any] = Depends(audit_context),
):
    if await db.wecom_channel_group_get(group_id) is None:
        raise HTTPException(status_code=404, detail="渠道群组不存在")
    # 渠道已经被删掉时也要能清掉这条成员关系：先删成员再删群组是页面上的正常顺序，
    # 不应该因为外键把行带走了就报 404。
    before = await _group_snapshot(db, group_id)
    channel = await db.wecom_webhook_get(channel_id)
    await db.wecom_channel_group_remove_member(group_id, channel_id)
    after = await _group_snapshot(db, group_id)
    await _record_audit(db, audit, wecom_audit.record(
        action=wecom_audit.AUDIT_ACTION_UPDATE,
        object_type=wecom_audit.AUDIT_OBJECT_GROUP,
        object_id=group_id,
        object_name=str((channel or {}).get("name") or f"#{channel_id}"),
        before=before,
        after=after,
    ))
    return {"success": True, "group": await _group_detail(db, group_id)}


async def _group_detail(db: DatabaseManager, group_id: int) -> Optional[Dict[str, Any]]:
    group = await db.wecom_channel_group_get(group_id)
    if group is None:
        return None
    members = await db.wecom_channel_group_members(group_id)
    return _group_payload(group, members)


# ── 推送订阅（内容类型 × 渠道的矩阵）─────────────────────────────────────────


@router.get("/subscriptions")
async def list_subscriptions(db: DatabaseManager = Depends(get_db)):
    """订阅矩阵：``topics`` 是行（每行带 ``contains_employee_photos``），
    ``channels`` 是列。零订阅的内容类型行里 ``channels`` 为空数组 —— 页面据此高亮
    并在顶部提示，判据只有这一处。

    ``groups``（票 08）是「群组整体订阅」那些行要用的群组与成员；``topics[].groups``
    是「这一行内容被哪些群组整组订了」。两者一起给出，页面才画得出群组行，也才分得清
    「整组订的」与「某个成员被单独订的」（后者是半选）。"""
    matrix = await _subscription_targets(db)
    return {
        "success": True,
        "api_version": WECOM_PUSH_API_VERSION,
        "topics": matrix["topics"],
        "channels": matrix["channels"],
        "groups": matrix["groups"],
    }


@router.post("/subscriptions")
async def upsert_subscription(
    payload: SubscriptionIn,
    db: DatabaseManager = Depends(get_db),
    _session: str = Depends(require_session),
    audit: Dict[str, Any] = Depends(audit_context),
):
    """勾选 / 取消勾选一条订阅。

    ``enabled=False`` 是**停用**（保留那一行，重新勾上不用重配）；彻底取消走
    DELETE。同一个「内容类型 × 目标」重复勾选不会多出一行（唯一索引 + upsert）。
    """
    target_name = ""
    if payload.target_channel_id is not None:
        channel = await db.wecom_webhook_get(payload.target_channel_id)
        if channel is None:
            raise HTTPException(status_code=404, detail="渠道不存在")
        target_name = str(channel.get("name") or "")
    else:
        group = await db.wecom_channel_group_get(payload.target_group_id)
        if group is None:
            raise HTTPException(status_code=404, detail="渠道群组不存在")
        target_name = str(group.get("name") or "")

    # 变更前的样子：同一「内容类型 × 目标」可能已经有一行（勾选 → 取消 → 再勾选），
    # 那时改的是 enabled 而不是新建 —— 前后值必须是**这一行**的真实差异。
    before = _subscription_snapshot(
        await db.wecom_subscription_for(
            payload.topic_id,
            target_channel_id=payload.target_channel_id,
            target_group_id=payload.target_group_id,
        ),
        target_name,
    )
    try:
        subscription_id = await db.wecom_subscription_upsert({
            "topic_id": payload.topic_id,
            "target_channel_id": payload.target_channel_id,
            "target_group_id": payload.target_group_id,
            "enabled": payload.enabled,
        })
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not subscription_id:
        raise HTTPException(status_code=500, detail="保存推送订阅失败")
    after = _subscription_snapshot(
        {
            # 这一行的 id 用 upsert 的返回值：不填的话，勾选 → 取消再勾选那一次会算出
            # 一个假的「id: 1 → （空）」变更（同一行，id 根本没动）。
            "id": subscription_id,
            "topic_id": payload.topic_id,
            "target_channel_id": payload.target_channel_id,
            "target_group_id": payload.target_group_id,
            "enabled": payload.enabled,
        },
        target_name,
    )
    await _record_audit(db, audit, wecom_audit.record(
        # 勾选与取消都是 update（这一行的启停变了）；新建那一行没有改前，判成 create。
        action=wecom_audit.action_for_change(before, after),
        object_type=wecom_audit.AUDIT_OBJECT_SUBSCRIPTION,
        object_id=subscription_id,
        object_name=_subscription_name(payload.topic_id, target_name),
        before=before,
        after=after,
    ))
    return {"success": True, "subscription_id": subscription_id}


@router.delete("/subscriptions")
async def delete_subscription(
    topic_id: str = Query(..., min_length=1, max_length=60),
    target_channel_id: Optional[int] = Query(None, gt=0),
    target_group_id: Optional[int] = Query(None, gt=0),
    db: DatabaseManager = Depends(get_db),
    _session: str = Depends(require_session),
    audit: Dict[str, Any] = Depends(audit_context),
):
    if get_topic(topic_id) is None:
        raise HTTPException(status_code=400, detail=f"未知的推送内容类型: {topic_id}")
    if (target_channel_id is None) == (target_group_id is None):
        raise HTTPException(status_code=400, detail="订阅必须且只能指定一个目标（渠道或群组）")
    # 目标名在删除**之前**取：这一行马上要没了，而记录里要写得出来是谁。
    if target_channel_id is not None:
        target = await db.wecom_webhook_get(target_channel_id)
        target_name = str((target or {}).get("name") or f"#{target_channel_id}")
    else:
        target = await db.wecom_channel_group_get(target_group_id)
        target_name = str((target or {}).get("name") or f"#{target_group_id}")
    before = _subscription_snapshot(
        await db.wecom_subscription_for(
            topic_id,
            target_channel_id=target_channel_id,
            target_group_id=target_group_id,
        ),
        target_name,
    )
    removed = await db.wecom_subscription_delete_for(
        topic_id,
        target_channel_id=target_channel_id,
        target_group_id=target_group_id,
    )
    if not removed:
        raise HTTPException(status_code=404, detail="这条订阅不存在")
    await _record_audit(db, audit, wecom_audit.record(
        action=wecom_audit.AUDIT_ACTION_DELETE,
        object_type=wecom_audit.AUDIT_OBJECT_SUBSCRIPTION,
        object_id=(before or {}).get("id"),
        object_name=_subscription_name(topic_id, target_name),
        before=before,
    ))
    return {"success": True, "removed": removed}


@router.post("/send-text")
async def send_text(
    payload: SendTextIn,
    db: DatabaseManager = Depends(get_db),
    _session: str = Depends(require_session),
):
    """手工把一段正文发给某个渠道（销售报表页的「推送」弹窗）。

    发出去的结果写进**统一出站**（票 07 的遗留）：它不再往旧的推送日志表里写，所以
    「手工发送」在页面的发送记录里看得见。同步发送保持不变 —— 这个入口要当场把成败
    回给用户，不排队等调度循环。

    它是**外发**入口（真往群里发消息），所以和这一页其它写接口同一个凭据口径：只认
    浏览器登录会话。调用方是管理端销售报表页的弹窗，带的正是会话 cookie。
    """
    webhook = await db.wecom_webhook_get(payload.webhook_id)
    if not webhook:
        raise HTTPException(status_code=404, detail="webhook 不存在")
    if not webhook.get("enabled"):
        raise HTTPException(status_code=400, detail="webhook 已停用")

    rendered_message = RenderedMessage(
        content=payload.content,
        byte_length=len(payload.content.encode("utf-8")),
    )
    webhook_url = decrypt_webhook_url(webhook["webhook_url_encrypted"])
    status = "success"
    response_text = ""
    error = ""
    try:
        ok, response_text = await wecom_push_service.send_text_chunks(webhook_url, payload.content)
        if not ok:
            status = "failed"
            error = response_text or "企业微信返回失败"
    except Exception as exc:
        status = "failed"
        error = str(exc)

    await wecom_outbox.record_direct_delivery(
        db,
        TOPIC_MANUAL_SEND,
        params={"text": payload.content},
        channel_id=int(webhook["id"]),
        status="sent" if status == "success" else "failed",
        message_bytes=rendered_message.byte_length,
        error=error,
    )
    return {
        "success": status == "success",
        "status": status,
        "message_bytes": rendered_message.byte_length,
        "error": error,
        "response_text": response_text,
    }


@router.get("/jobs")
async def list_jobs(db: DatabaseManager = Depends(get_db)):
    return {"success": True, "jobs": await _jobs_payload(db)}


@router.post("/jobs")
async def create_job(
    payload: JobIn,
    db: DatabaseManager = Depends(get_db),
    _session: str = Depends(require_session),
    _legacy: None = Depends(reject_legacy_job_payload),
    audit: Dict[str, Any] = Depends(audit_context),
):
    """新建推送任务：内容类型 + 参数 + 时间。收件人由订阅决定。"""
    topic = _job_topic(payload)
    params = _job_params(topic, payload)
    slots = _job_slots(payload)
    _require_weekly_slots(topic, slots)
    new_id = await db.wecom_job_create({
        "name": payload.name,
        "topic_id": payload.topic_id,
        "params_json": json.dumps(params, ensure_ascii=False),
        # schedule_time 列留第一条，只为兼容还读这一列的旧代码；调度与页面都读 slots_json。
        "schedule_time": slots[0].time,
        "slots_json": dump_slots(slots),
        "enabled": payload.enabled,
        "notes": payload.notes,
        "mention_all": payload.mention_all,
    })
    if not new_id:
        raise HTTPException(status_code=500, detail="创建推送任务失败")
    job = await db.wecom_job_get(new_id)
    await _record_audit(db, audit, wecom_audit.record(
        action=wecom_audit.AUDIT_ACTION_CREATE,
        object_type=wecom_audit.AUDIT_OBJECT_JOB,
        object_id=new_id,
        object_name=payload.name,
        after=await _job_snapshot(db, new_id),
    ))
    return {"success": True, "job": (await _jobs_payload(db, [job]))[0]}


@router.put("/jobs/{job_id}")
async def update_job(
    job_id: int,
    payload: JobIn,
    db: DatabaseManager = Depends(get_db),
    _session: str = Depends(require_session),
    _legacy: None = Depends(reject_legacy_job_payload),
    audit: Dict[str, Any] = Depends(audit_context),
):
    existing = await db.wecom_job_get(job_id)
    if not existing:
        raise HTTPException(status_code=404, detail="推送任务不存在")
    topic = _job_topic(payload)
    params = _job_params(topic, payload)
    slots = _job_slots(payload)
    _require_weekly_slots(topic, slots)
    before = await _job_snapshot(db, job_id)
    ok = await db.wecom_job_update(job_id, {
        "name": payload.name,
        "topic_id": payload.topic_id,
        "params_json": json.dumps(params, ensure_ascii=False),
        "schedule_time": slots[0].time,
        "slots_json": dump_slots(slots),
        "enabled": payload.enabled,
        "notes": payload.notes,
        "mention_all": payload.mention_all,
        # `last_sent_date` 不在写请求里：改任务不该让今天已经推过的那一次「重新可推」。
        "last_sent_date": existing.get("last_sent_date", ""),
    })
    if not ok:
        raise HTTPException(status_code=500, detail="更新推送任务失败")
    job = await db.wecom_job_get(job_id)
    after = await _job_snapshot(db, job_id)
    await _record_audit(db, audit, wecom_audit.record(
        # 任务的启停（表单里的「启用定时推送」）同样单列成 enable / disable。
        action=wecom_audit.action_for_change(before, after),
        object_type=wecom_audit.AUDIT_OBJECT_JOB,
        object_id=job_id,
        object_name=payload.name,
        before=before,
        after=after,
    ))
    return {"success": True, "job": (await _jobs_payload(db, [job]))[0]}


@router.delete("/jobs/{job_id}")
async def delete_job(
    job_id: int,
    db: DatabaseManager = Depends(get_db),
    _session: str = Depends(require_session),
    audit: Dict[str, Any] = Depends(audit_context),
):
    existing = await db.wecom_job_get(job_id)
    before = await _job_snapshot(db, job_id)
    ok = await db.wecom_job_delete(job_id)
    if not ok:
        raise HTTPException(status_code=500, detail="删除推送任务失败")
    await _record_audit(db, audit, wecom_audit.record(
        action=wecom_audit.AUDIT_ACTION_DELETE,
        object_type=wecom_audit.AUDIT_OBJECT_JOB,
        object_id=job_id,
        object_name=str((existing or {}).get("name") or f"#{job_id}"),
        before=before,
    ))
    return {"success": True}


@router.post("/jobs/{job_id}/preview")
async def preview_job(
    job_id: int,
    db: DatabaseManager = Depends(get_db),
    _session: str = Depends(require_session),
):
    """预览这条任务这一刻会发出去的正文（文字或图片）。

    它是 POST（要带任务 id 与参数，且报表类会现算数据）但**不写任何东西**；会话门禁
    与其它写路由同一口径 —— 这一页的调用方只有管理端 SPA。

    图片走 `image_data_url`（`data:image/png;base64,…`，前端直接塞进 `<img>`）：不另开
    静态端点，是因为这张图是一次性的预览，落盘既多一个要清理的文件、也绕开了本页的会话
    门禁。`content` 对图片为空串，前端按 `kind` 分支。
    """
    try:
        delivery = await wecom_push_service.preview_job_delivery(db, job_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    # 只用上面那一份 delivery：再调一次 preview_job 会把报表类的数据查询重算一遍
    # （预览本来就慢），而两份结果必然是同一份正文。
    job = await db.wecom_job_get(job_id)
    mention_all = bool((job or {}).get("mention_all"))
    content = delivery.text
    text_bytes = len(content.encode("utf-8"))
    text_chunks = expand_messages([content]) if content.strip() else []
    has_image = delivery.is_image
    image_bytes = delivery.image_bytes or b""
    # 图一条（不拆）+ 文字按 2048 字节拆：自定义消息「一张图 + 一段话」就是 1 + N 条。
    chunk_count = (1 if has_image else 0) + len(text_chunks)
    # 只发图又勾了 @所有人：图片消息没有 mentioned_list，出站会补一条文字挂 @，
    # 所以预览的条数要把它算进去，页面上「发送时共 N 条」才对得上。
    mention_text = IMAGE_MENTION_TEXT if mention_all and has_image and not text_chunks else ""
    if mention_text:
        chunk_count += 1
    return {
        "success": True,
        # kind 表示「这次主要发什么」：两样都有时按图片走（图下面照样显示文字）。
        "kind": "image" if has_image else "text",
        "content": content,
        "has_image": has_image,
        "has_text": bool(content.strip()),
        "image_data_url": (
            "data:"
            + _image_mime_type(image_bytes)
            + ";base64,"
            + base64.b64encode(image_bytes).decode("ascii")
        )
        if has_image
        else "",
        "byte_length": delivery.byte_length,
        "text_byte_length": text_bytes,
        "image_byte_length": len(image_bytes),
        # 旧字段：kind=image 时是图片上限，反之是文字上限。
        "limit": WECOM_IMAGE_BYTE_LIMIT if has_image else WECOM_TEXT_BYTE_LIMIT,
        "text_limit": WECOM_TEXT_BYTE_LIMIT,
        "image_limit": WECOM_IMAGE_BYTE_LIMIT,
        # 文字超长会拆条，所以按「每段都不超」算；图片必须整张装进 2MB。
        "within_limit": (
            (not has_image or len(image_bytes) <= WECOM_IMAGE_BYTE_LIMIT)
            and text_bytes <= WECOM_TEXT_BYTE_LIMIT * max(1, len(text_chunks))
        ),
        "chunk_count": chunk_count,
        # @所有人：勾了要回显；只发图时 mention_text 是出站会补的那句「见上图」。
        "mention_all": mention_all,
        "mention_text": mention_text,
        # part_count 是「几样东西」：图算一样、字算一样（拆条不算）。
        "part_count": (1 if has_image else 0) + (1 if content.strip() else 0),
    }


@router.post("/jobs/{job_id}/send-now")
async def send_job_now(
    job_id: int,
    db: DatabaseManager = Depends(get_db),
    _session: str = Depends(require_session),
):
    """立即发送：按这个内容类型的**全部订阅目标**入队（票 08）。

    结果不再当场返回「已发送」：真正发出去由统一出站做（每渠道节流、失败退避重试），
    成败在「发送记录」里看。这里返回这次入队了几个目标与正文大小。
    """
    try:
        return await wecom_push_service.send_job_now(db, job_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/logs")
async def list_logs(
    limit: int = Query(50, ge=1, le=200),
    page: int = Query(1, ge=1),
    page_size: Optional[int] = Query(None, ge=1),
    topic_id: Optional[str] = Query(None, max_length=60),
    channel_id: Optional[int] = Query(None, gt=0),
    job_id: Optional[int] = Query(None, gt=0),
    status: Optional[str] = Query(None, max_length=20),
    db: DatabaseManager = Depends(get_db),
):
    """发送记录（票 07 / 03）：读的是**统一出站表**（ADR 0095：队列表与发送记录是同一张表）。

    每行带上页面要显示的几样：时间、目标渠道、内容类型、任务与发起方式、状态、字节数、
    尝试次数、最后一次错误。渠道名、内容类型名与任务名在服务端配好
    （`channel_name` / `topic_name` / `job_name`），页面不必拿 id 去三张表里对照；渠道
    被删之后那一行的 `channel_id` 是 null、名字退回空串，任务被删之后 `job_name` 是
    空串而 `schedule_id` 还在，行本身仍然读得出来（历史不该跟着渠道或任务消失）。

    ``job_id``（票 03）按任务筛：排障时「这条任务最近发成了什么样」不用横跨两个 tab
    人肉拼。``trigger`` 见 ``_delivery_trigger``。

    ``logs`` 那一份是**旧表**的镜像，只为缓存着旧 bundle 的浏览器留着（新页面读
    `rows`）：它不是数据源，也不会再有这一页产生的新行。

    ``page_size`` 不给时退回 ``limit``：页面重构前的调用是 ``?limit=80``（没有分页与
    筛选），那一次它要的就是「最近 80 条」—— 切表之后这个口径逐字保住。页大小上限
    200，一次请求拉不走整张表。
    """
    size = min(page_size or limit, 200)
    result = await db.wecom_outbox_page(
        page=page,
        page_size=size,
        topic_id=topic_id,
        channel_id=channel_id,
        job_id=job_id,
        status=status,
    )
    channels = {int(row["id"]): row for row in await db.wecom_webhooks_all()}
    jobs = {int(row["id"]): row for row in await db.wecom_jobs_all()}
    return {
        "success": True,
        "api_version": WECOM_PUSH_API_VERSION,
        "rows": [_delivery_row(row, channels, jobs) for row in result["rows"]],
        "total": result["total"],
        "page": result["page"],
        "page_size": result["page_size"],
        "pages": result["pages"],
        # 旧形状：只读镜像，见 docstring。
        "logs": await db.wecom_logs_recent(limit),
    }


@router.get("/audit-log")
async def list_audit_log(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    object_type: Optional[str] = Query(None, max_length=60),
    db: DatabaseManager = Depends(get_db),
):
    """配置变更历史（票 11）：按时间倒序，可按对象类型筛。

    每行带上页面上要显示的五样：时间、操作人、操作、对象、变更内容
    （``before`` / ``after`` 两份快照，页面算出差异那一列）。

    ``object_types`` / ``actions`` 是**筛选项本身**（值 + 中文名）：页面的下拉读它，
    加一种对象类型只改后端 ``services/wecom_audit.py``。传一个认不出的对象类型不是错误
    —— 筛出来是空表（页面据此说「没有符合条件的记录」），而不是让整页报错。
    """
    result = await db.wecom_audit_page(
        page=page, page_size=page_size, object_type=object_type
    )
    return {
        "success": True,
        "api_version": WECOM_PUSH_API_VERSION,
        "rows": [_audit(row) for row in result["rows"]],
        "total": result["total"],
        "page": result["page"],
        "page_size": result["page_size"],
        "pages": result["pages"],
        "object_types": [
            {"id": value, "name": label} for value, label in wecom_audit.AUDIT_OBJECT_TYPES
        ],
        "actions": [
            {"id": value, "name": label} for value, label in wecom_audit.AUDIT_ACTIONS
        ],
    }


@router.get("/meta")
async def get_meta():
    """页面元数据：旧的字段**原样保留**（缓存着旧 bundle 的浏览器还在读它们）。

    新增的是推送内容类型注册表（票 02 / ADR 0097）：前端据此渲染内容类型下拉、
    参数表单（schema + uischema）与下拉选项，加一类内容类型只改后端注册表。

    票 06 多一个 ``api_version``：页面加载时拿它和本地构建里的版本比对，对不上显示
    顶部提示条（不阻断操作）。
    """
    return {
        "success": True,
        # 接口版本：改变本页接口形状的改动都要把它 +1（见 WECOM_PUSH_API_VERSION）。
        "api_version": WECOM_PUSH_API_VERSION,
        # ── 旧形状：`/jobs` 的 push_type 与任务模板仍按它工作，不要动 ──────────
        "push_types": [
            {"id": SALES_REPORT_PUSH_TYPE, "name": "销售报表文字版"},
            {"id": DATA_QUALITY_PUSH_TYPE, "name": "数据质量告警"},
        ],
        "date_range_modes": [
            {"id": "today", "name": "当天"},
            {"id": "yesterday", "name": "昨天"},
        ],
        "text_limit": WECOM_TEXT_BYTE_LIMIT,
        "job_templates": [
            {
                "id": "sales_report_daily",
                "push_type": SALES_REPORT_PUSH_TYPE,
                "name": "每日销售报表",
                "schedule_time": "21:30",
                "date_range_mode": "today",
            },
            {
                "id": "data_quality_daily",
                "push_type": DATA_QUALITY_PUSH_TYPE,
                "name": "数据质量日报",
                "schedule_time": "22:10",
                "date_range_mode": "today",
                "notes": "建议在日终对账（22:05）之后推送",
            },
        ],
        # ── 推送内容类型注册表 ────────────────────────────────────────────────
        "topics": [topic.payload() for topic in all_topics()],
        "triggers": [
            {"id": trigger.value, "name": trigger.label} for trigger in PushTrigger
        ],
    }
