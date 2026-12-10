#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Staff-phone and Admin SPA hygiene HTTP adapter. Rules live in the modules."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from collections import defaultdict
from pathlib import Path
from urllib.parse import quote
import asyncio
import csv
import io
import json
import logging
import time

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from api.security import app_access_session, require_session
from config import settings
from database import CHINA_TZ, get_db
from services.hygiene import day as hygiene_day
from services.idempotency import idempotent_write
from services.hygiene import judge
from db_core.errors import is_integrity_violation
from services import app_auth, auth_service
from services.export_jobs import (
    ExportJobBusy,
    ExportJobError,
    ExportJobFailed,
    ExportJobGone,
    ExportJobNotReady,
    ExportJobNotFound,
    JobHandle,
    JobResult,
    KIND_ARCHIVE,
    KIND_STANDARDS,
    export_jobs,
)
from services.hygiene.accounts import (
    EmployeeAccounts,
    EmployeeAccountsError,
    normalize_phone,
)
from services.identity import login_limits
from services.identity.accounts import PERSISTENT_SESSION_COOKIE_SECONDS
from services.identity.ranks import default_rank_label, display_title, load_ranks
from services.identity.capabilities import CAPABILITY_LABELS, STAFF_SIDE_CAPABILITIES
from services.identity.profile import (
    HEALTH_CERT_VALID_MONTHS,
    ProfileError,
    add_months,
    approve_gate,
    normalize_date,
)
from services.hygiene.archive import (
    KIND_DAILY,
    KIND_DEEP,
    KIND_FIX_RESHOOT,
    KIND_STANDARD,
    KIND_TEACHING,
    ArchiveQueryError,
    parse_archive_range,
    write_ledger_zip,
)
from services.hygiene.images import sniff_image_content_type
from services.hygiene.standards_export import write_archive
from services.hygiene.attire import HygieneAttire
from services.hygiene.work import (
    BOARD_EVENT_DEFAULT_LIMIT,
    BOARD_EVENT_MAX_LIMIT,
    DAILY_BACKFILL_DAYS,
    MAX_STANDARD_BYTES,
    HygieneWork,
    HygieneWorkError,
)
from services.realtime.workbench import nudge_hygiene as _hygiene_nudge
from services.scheduling.store import SchedulingStore

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/hygiene", tags=["hygiene"])

SUPER_ACTOR = {"kind": "super"}
MAX_UPLOAD_BYTES = MAX_STANDARD_BYTES
UPLOAD_CHUNK_BYTES = 1024 * 1024
# 员工端离线缓存标准图时用的变体：页面里这些图最大显示到 440px 高，没必要下发原图。
STANDARD_CACHE_VARIANT = "preview"


def _upload_too_large_detail(label: str) -> str:
    limit_mb = max(1, MAX_UPLOAD_BYTES // (1024 * 1024))
    return f"{label}不能超过 {limit_mb} MB"


async def _read_upload_bounded(file: UploadFile, label: str) -> bytes:
    declared_size = getattr(file, "size", None)
    if declared_size is not None and declared_size > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail=_upload_too_large_detail(label))

    data = bytearray()
    while True:
        chunk = await file.read(UPLOAD_CHUNK_BYTES)
        if not chunk:
            break
        data.extend(chunk)
        if len(data) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail=_upload_too_large_detail(label))
    return bytes(data)


def _clean_business_date(raw) -> str:
    text = str(raw or "").strip()
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date().isoformat()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="日期格式应为 YYYY-MM-DD") from exc


def _optional_business_date(raw) -> Optional[str]:
    """没给日期就当今天（验收动线），给了就必须是合法日期。"""
    if raw is None or not str(raw).strip():
        return None
    return _clean_business_date(raw)

_ERROR_DETAILS = {
    "invalid_phone": "请输入有效的中国大陆手机号",
    "password_too_short": f"密码至少 {settings.AUTH_MIN_PASSWORD_LENGTH} 位",
    "password_too_long": f"密码过长（最多 {settings.AUTH_MAX_PASSWORD_BYTES} 字节）",
    "invalid_current_password": "当前密码错误",
    "passwords_do_not_match": "两次输入的新密码不一致",
    "duplicate_phone": "该手机号已注册",
    "invalid_name": "请填写员工姓名",
    "invalid_profile": "没有需要修改的资料",
    "no_changes": "没有要保存的改动",
    # ── 员工档案（2026-10-07）：注册与花名册抽屉共用的逐字文案，前端用同一批常量 ──
    # 身份证号是敏感字段：这几句只描述"哪里不对"，**任何一句都不回显号码本身**。
    "id_card_required": "请填写身份证号",
    "id_card_length": "身份证号应为 18 位",
    "id_card_checksum": "身份证号校验位不对",
    "duplicate_id_card": "该身份证号已建档",
    "health_cert_required": "请选择健康证办理日期",
    "health_cert_future": "健康证办理日期不能是将来",
    # 员工自己更新健康证（2026-11 工作台未落地项）：员工看到的是证上的**到期日**，
    # 库里只存办理日期，所以这三句说的是「选哪一天」而不是「办证日期填错了」。
    "health_cert_expiry_required": "请选择新的健康证到期日",
    "health_cert_expiry_past": "新的健康证到期日不能早于今天",
    "health_cert_expiry_too_far": "新的健康证到期日最晚是今天往后 12 个月",
    "health_cert_expiry_unmapped": "这个到期日没有对应的办理日期，请改选一天",
    # 入职日期（2026-10-13）：只有"必填"这一句 —— 它**允许将来**（提前建档），所以没有
    # 健康证那种 `*_future` 对照文案；形状不对走 profile.py 共用的 `bad_date`。
    "hire_date_required": "请选择入职日期",
    "base_salary_not_integer": "底薪只能是整数元",
    "base_salary_negative": "底薪不能是负数",
    "base_salary_too_large": "底薪最多 999999 元",
    # 工龄奖（2026-10-07，票 05）：形状与底薪同一套，但文案各说各的 ——
    # 拿「底薪只能是整数元」去报工龄奖会指错格子。
    "seniority_bonus_not_integer": "工龄奖只能是整数元",
    "seniority_bonus_negative": "工龄奖不能是负数",
    "seniority_bonus_too_large": "工龄奖最多 999999 元",
    # 批准门槛（三个变体都逐字取自 design §7.2/§7.4）：说清缺哪几项。
    "approve_missing_both": "底薪与入职日期补齐后才能批准",
    "approve_missing_base_salary": "还缺底薪",
    "approve_missing_hire_date": "还缺入职日期",
    "invalid_permission": "卫生权限只能是普通员工或管理员",
    "invalid_job_title": "岗位过长",
    "invalid_job_rank": "职级不在清单里，请重选一档",
    "employee_not_found": "员工不存在",
    "invalid_shift": "班次只能是白班或夜班",
    "shift_already_picked": "当天班次已选定，不能自己改",
    # 票 10：员工不再自己选班次和工作区（管理员改派也从卫生这一侧撤了，落到排班的
    # 单日覆盖上）。这两句说的是「该去哪儿做」，不是「你填错了」。
    "assignment_from_schedule": "今天上哪个班、在哪个区由排班决定：去「今天」页看你的班，要改请找管理员",
    # 仪容仪表（按人，排到班次才要拍）：每一句都说清下一步该做什么。
    "attire_not_required": "今天没排到你的班次，这一项不用拍",
    "attire_standard_required": "管理员还没传标准图：等传了再拍，或者找他问一下",
    "attire_note_required": "请写明哪里不合格：员工要照着这句重拍",
    "attire_not_found": "这一张不存在：可能还没交，刷新看看",
    "attire_not_pending": "这一张不在等你验收：可能刚被处理过，刷新看看",
    "shift_from_schedule": "今天的班次由排班决定：去「今天」页看你的班，要改请找管理员",
    "forbidden": "没有权限做这一步",
    "standard_required": "没有标准图不能上架日常检查项",
    "standard_not_found": "标准图版本不存在",
    "standard_too_large": _upload_too_large_detail("标准图"),
    "capture_too_large": _upload_too_large_detail("照片"),
    "invalid_zone_name": "请填写卫生工作区名称",
    "zone_shift_required": "卫生工作区至少要有一个班次",
    "zone_shift_mismatch": "这个工作区没有该班次，请换一个工作区或班次",
    "invalid_item_name": "请填写日常检查项名称",
    "zone_not_found": "卫生工作区不存在",
    "item_not_found": "日常检查项不存在",
    "duplicate_zone": "已有同名卫生工作区",
    "duplicate_item": "该卫生工作区已有同名检查项",
    "shift_required": "请先选择当天班次",
    "shift_mismatch": "只能交自己班次的日常检查",
    # 票 10 起员工**不能自选**工作区（区域与班次由店长在排班页配），所以这两句不能再
    # 说"请先选择 / 所选"——那是旧口径，会把人指去一个已经不存在的操作。现在的真话是：
    # 他没被排到区，得找店长配。前端的门槛已经先拦一道，这里是绕过前端直接打接口时的那句。
    "zone_required": "今天排班没给你排到工作区：找管理员在排班页配一个",
    "zone_mismatch": "只能在自己今天那个区里操作",
    "live_required": "必须现场拍摄，不能从相册选图",
    "capture_required": "请拍摄日常检查照片",
    "cannot_self_accept": "交这张的人不能自己验收",
    # 整改单的时限：到了时限才轮到别人判，之前只有开单人能收。
    "before_deadline": "时限未到：这份只有开单人能现在验收",
    "already_accepted": "这项已经通过，不能再交",
    "not_pending": "没有待验收的实拍",
    # 隔夜补验的边界：能补验最近几天，再往前是历史回看（改判会动到红黑榜与趋势的旧数）。
    "past_day": f"只能补验收最近 {DAILY_BACKFILL_DAYS} 天内的日常：更早的请到历史回看里查",
    "photographer_required": "拍摄人未知",
    "invalid_clock": "逾期点须为 HH:MM，例如 15:00",
    "invalid_weekday": "请选择周一到周日",
    "invalid_type": "整改类型只能是卫生、摆放或标签",
    "invalid_body": "请写明哪里脏、怎么改",
    "invalid_duration": "请填写整改时限",
    "invalid_image": "图片无法读取，请换一张有效的照片",
    "invalid_variant": "图片尺寸类型不支持",
    "ticket_not_found": "整改单不存在",
    "not_passed": "只有已通过的对照才能标成卫生教材",
    "invalid_teaching": "请选择已通过的日常或专项对照",
    "teaching_not_found": "卫生教材不存在",
    # 数据与照片管理（ADR-0087）
    "record_not_found": "这条记录不存在或已经被删了",
    "kind_required": "请选择要清理的类型",
    "bad_kind": "不支持的类型",
    "standard_in_use": "当前标准图，或被提交当作对照用过的版本，不能删",
    "bad_date": "日期格式应为 YYYY-MM-DD",
    "bad_range": "开始日期晚于结束日期",
    "range_too_wide": "一次最多查 366 天，请收窄区间",
    "bad_capture": "缺少照片标识",
    "capture_unknown": "这张照片不属于卫生记录",
    "capture_missing": "照片文件已经不在磁盘上",
    "export_empty": "这个范围里没有可导出的记录",
    "export_running": "已经有一个导出任务在跑，请稍候",
    "bad_scope": "只支持「今天」这一个范围",
}


def _get_accounts() -> EmployeeAccounts:
    from main import employee_accounts

    if employee_accounts is None:
        raise HTTPException(status_code=500, detail="员工账号未初始化")
    return employee_accounts


def _get_attire() -> HygieneAttire:
    from main import hygiene_attire

    if hygiene_attire is None:
        raise HTTPException(status_code=500, detail="仪容仪表未初始化")
    return hygiene_attire


def _get_work() -> HygieneWork:
    from main import hygiene_work

    if hygiene_work is None:
        raise HTTPException(status_code=500, detail="卫生待办未初始化")
    return hygiene_work


def _error_detail(code: str) -> str:
    """错误码 → 给客户端看的中文文案。

    缺映射时**不回显原始 code**：code 是内部标识，一旦哪天有人把异常信息拼进
    code（``f"bad_x: {value}"``），回显就等于把内部细节漏给客户端。原 code 只进
    日志，客户端拿固定文案。
    """
    mapped = _ERROR_DETAILS.get(code)
    if mapped is not None:
        return mapped
    logger.warning("卫生接口出现未映射的错误码：%s", code)
    return "操作失败，请稍后重试"


def _http_error(exc: EmployeeAccountsError) -> HTTPException:
    status = 404 if exc.code == "employee_not_found" else 400
    if exc.code == "zone_not_found":
        status = 404
    if exc.code == "duplicate_phone" or exc.code == "shift_already_picked":
        status = 409
    # 票 10：员工不再自己选班次和区，管理员改派也不在卫生这一侧做了 —— 403 比 400 诚实：
    # 这不是「参数写错了」，是这件事换了地方做（排班页 / 「今天」页）。
    if exc.code in ("assignment_from_schedule", "shift_from_schedule"):
        status = 403
    return HTTPException(status_code=status, detail=_error_detail(exc.code))


def _work_http_error(exc: HygieneWorkError) -> HTTPException:
    if exc.code in (
        "forbidden",
        "cannot_self_accept",
        "before_deadline",
        "zone_mismatch",
    ):
        status = 403
    elif exc.code in (
        "zone_not_found",
        "item_not_found",
        "ticket_not_found",
        "teaching_not_found",
        "standard_not_found",
        "record_not_found",
        "attire_not_found",
    ):
        status = 404
    elif exc.code in ("duplicate_zone", "duplicate_item"):
        status = 409
    elif exc.code == "standard_too_large":
        status = 413
    elif exc.code == "capture_too_large":
        status = 413
    else:
        status = 400
    return HTTPException(status_code=status, detail=_error_detail(exc.code))


async def _delete_or_conflict(coro, detail: str):
    """删除类端点的统一兜底：还有没清干净的外键引用时给 409 而不是 500。

    正常路径已经在服务层按依赖顺序清了子行，这里是防止将来漏掉一张子表就
    把 500「服务器内部错误」抛给管理员。完整性异常按类名判定（`is_integrity_violation`），
    PostgreSQL 的 ``ForeignKeyViolationError`` 与 SQLite 的 ``IntegrityError`` 都算。
    """
    try:
        return await coro
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    except Exception as exc:
        if not is_integrity_violation(exc):
            raise
        logger.warning("hygiene delete blocked by integrity error: %s", exc)
        raise HTTPException(status_code=409, detail=detail) from exc


def _set_staff_cookie(response: Response, session_id: str, persistent: bool = False) -> None:
    """写员工会话 cookie。

    persistent=True 是永久档：Max-Age 取浏览器上限（400 天），`/staff/session` 探针
    每次访问再把它续回这个窗口，持续使用就不会因为 cookie 到期掉线；False 维持
    班次级（SESSION_TTL_HOURS）会话。闲置上限由 get_staff_session 负责。
    """
    max_age = (
        PERSISTENT_SESSION_COOKIE_SECONDS
        if persistent
        else int(settings.SESSION_TTL_HOURS) * 3600
    )
    response.set_cookie(
        key=settings.STAFF_SESSION_COOKIE_NAME,
        value=session_id,
        httponly=True,
        samesite="lax",
        path="/",
        max_age=max_age,
        secure=settings.session_cookie_secure,
    )


def _clear_staff_cookie(response: Response) -> None:
    response.delete_cookie(settings.STAFF_SESSION_COOKIE_NAME, path="/")


async def _staff_from_cookie(
    request: Request,
    accounts: EmployeeAccounts,
    session_meta: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """从员工会话 cookie 解出员工；没有 cookie、查不到、已过期 / 被清一律 None。

    判据只有这一处：`require_staff_session`（401 那一版）与 `/staff/session` 探针
    必须对「这个 cookie 算不算数」给出同一个答案。传 session_meta 时透传给
    `get_staff_session`，探针据此判断要不要给永久档续 cookie。
    """
    return await accounts.get_staff_session(
        request.cookies.get(settings.STAFF_SESSION_COOKIE_NAME),
        session_meta=session_meta,
    )


async def require_staff_session(
    request: Request,
    accounts: EmployeeAccounts = Depends(_get_accounts),
) -> Dict[str, Any]:
    """员工端入口：cookie 优先，其次原生 App 的 Bearer（ADR 0172）。

    两条路给出同一个形状（`session_id` + 员工整行投影），所以二十多个卫生端点
    不用分「App 还是网页」。App 会话的 session_id 带 `app:` 前缀，登出与改密据此
    判断该撤哪一类会话。
    """
    session_id = request.cookies.get(settings.STAFF_SESSION_COOKIE_NAME)
    employee = await _staff_from_cookie(request, accounts)
    if employee is not None:
        return {"session_id": session_id, "employee": employee}
    app_session = await app_access_session(request)
    if app_session is not None and app_session.subject_kind == app_auth.SUBJECT_STAFF:
        if app_session.employee_id is not None:
            identity = await app_auth.staff_identity(app_session.employee_id)
            if identity is not None:
                return {
                    "session_id": f"app:{app_session.id}",
                    "employee": identity["employee"],
                }
    raise HTTPException(status_code=401, detail="需要员工登录")


async def require_standard_cache_session(
    request: Request,
    accounts: EmployeeAccounts = Depends(_get_accounts),
) -> Dict[str, Any]:
    admin_session = request.cookies.get(settings.SESSION_COOKIE_NAME)
    if await auth_service.validate_session_id(admin_session):
        return {"kind": "admin", "session_id": admin_session}
    employee = await accounts.get_staff_session(
        request.cookies.get(settings.STAFF_SESSION_COOKIE_NAME)
    )
    if employee is not None:
        return {"kind": "staff", "employee": employee}
    raise HTTPException(status_code=401, detail="需要登录")


class StaffRegisterIn(BaseModel):
    name: str
    phone: str
    password: str
    # 三项必填的档案（2026-10-07 两项，2026-10-13 加入职日期）：注册页
    # `HygieneRegisterView.vue` 也校验同样三条。
    # 这里刻意声明成可选（而不是 `str` 必填）：pydantic 缺字段回的是 422 的英文结构，
    # 而票面要求「缺项 → 400 + 逐字中文原因」——必填在 `staff_register` 里判。
    id_card_no: Optional[str] = None
    health_cert_date: Optional[str] = None
    # 「暂时没有健康证」（2026-10-13 用户裁定）：勾了它就不必给办理日期 —— 两者必有
    # 其一，都不给仍是 400 +「请选择健康证办理日期」（加了这个选项不等于可以空着交）。
    # 落库仍然是空：`health_cert_date = NULL` 就是 `profile.py` 里那个 `none` 状态，
    # **不加列、不迁移** —— 「没有健康证」这一种事实在库里只有一种表示。
    health_cert_missing: bool = False
    # 入职日期（2026-10-13 用户裁定）：原先由超管在花名册补录、且「没补齐不能批准」，
    # 改成员工在注册页自报（**允许将来** —— 提前建档；工龄奖按它派生）。花名册里超管
    # 照样能改。它不再是批准门槛里"缺项"的来源，门槛那侧只剩底薪。
    hire_date: Optional[str] = None


class StaffLoginIn(BaseModel):
    phone: str
    password: str
    remember: bool = False


class StaffProfileIn(BaseModel):
    name: Optional[str] = None
    phone: Optional[str] = None


class StaffHealthCertIn(BaseModel):
    """员工自己更新健康证（2026-11，工作台未落地项）。

    `expires_on` 是**证上的到期日**。库里只有 `health_cert_date`（办理日期，ADR 0098：
    到期日不落库、只由 `services/identity/profile.py` 派生），接口层负责反推。
    两个字段都声明成可选、必填在 handler 里判：缺字段时 pydantic 回的是 422 英文结构，
    而这里要的是 400 + 中文原话（与注册、PATCH /staff/me 同一个口径）。
    """

    expires_on: Optional[str] = None
    # 选填说明：眼下没有核验流、也没有审计表，它只随一条 INFO 日志留痕（报告里写明边界）。
    note: Optional[str] = None


class StaffPasswordIn(BaseModel):
    current_password: str
    new_password: str
    confirm_password: str


class RosterPatchIn(BaseModel):
    name: Optional[str] = None
    # 岗位（自由文本，2026-11-30 起只管「干哪一摊」）与职级（受控档位，值必须是
    # `app_settings.employee_ranks` 里的某一档）。分列的口径见 ADR 0166。
    job_title: Optional[str] = None
    job_rank: Optional[str] = None
    permission: Optional[str] = None
    # 管理权限开关（2026-10-05）：整组替换那十个勾；不传就是不动它。
    # `permission` 那个下拉现在只是人话标签（花名册里显示"管理员 / 普通员工"），
    # **判据一律以这里为准** —— 见 `services/identity/capabilities.py`。
    admin_caps: Optional[List[str]] = None
    # 员工档案四项（2026-10-07，花名册抽屉）：**各自可选**，不传 = 不动这一列；
    # `null` / 空串 = 清空（库里一律是 NULL）。校验在服务层一处
    # （`services/identity/profile.py`），这里只做类型声明 —— 日期与底薪用宽松类型
    # 收下，好把「形状不对」也答成 400 中文，而不是 pydantic 的 422。
    id_card_no: Optional[str] = None
    health_cert_date: Optional[str] = None
    base_salary: Optional[Any] = None
    hire_date: Optional[str] = None
    # 工龄奖（2026-10-07，票 05）：花名册抽屉与「人事提醒」页的「确认调整」走**同一个**
    # 写入口。不传 = 不动这一列；`null` / 空串 = 清空成 NULL。它**不进**「待补」四项。
    seniority_bonus: Optional[Any] = None


class ShiftIn(BaseModel):
    shift: str
    # 驳回时可附一句原因：员工端会显示出来，否则他只能原样重拍。
    reason: Optional[str] = None
    # 隔夜验收（2026-10-18）：要验的是哪个营业日。不传 = 今天，与旧行为逐字一致；
    # 传了就是补验（下界由服务层 ``DAILY_BACKFILL_DAYS`` 判，更早报 ``past_day``）。
    business_date: Optional[str] = None


class RejectIn(BaseModel):
    """专项/整改驳回的可选说明；不传就是只驳回、不给原因。"""

    reason: Optional[str] = None


class AssignmentIn(BaseModel):
    shift: str
    zone_id: int


class ZoneIn(BaseModel):
    name: str
    shifts: Optional[list[str]] = None


class ZoneShiftsIn(BaseModel):
    shifts: list[str]


class OverdueClocksIn(BaseModel):
    day_hhmm: str
    night_hhmm: str


class DeepCleanItemIn(BaseModel):
    weekday: int
    name: str


class DeepCleanClockIn(BaseModel):
    hhmm: str


class TeachingMarkIn(BaseModel):
    kind: str
    item_id: int
    shift: Optional[str] = None


class StandardMarkupIn(BaseModel):
    """只改标注、不换图时的请求体（形状由服务层归一化，这里不重复校验）。"""

    markup: List[Dict[str, Any]] = Field(default_factory=list)


def _parse_markup_field(raw: Optional[str]) -> list:
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="标注格式不对") from exc
    if not isinstance(value, list):
        raise HTTPException(status_code=400, detail="标注格式不对")
    return value


async def _capture_from_upload(file: UploadFile, markup_raw: Optional[str]) -> dict:
    data = await _read_upload_bounded(file, "标准图")
    if not data:
        raise HTTPException(status_code=400, detail="请上传标准图")
    return {
        "bytes": data,
        "content_type": _stored_content_type(data),
        "markup": _parse_markup_field(markup_raw),
    }


def _stored_content_type(data: bytes) -> str:
    """落库用的图片类型：由内容决定，不用客户端声明的 Content-Type。

    只信客户端的话，``image/svg+xml`` 会被原样存下来、再以同源
    ``Content-Type: image/svg+xml`` 发回去，里面的 ``<script>`` 就成了存储型
    XSS。认不出来的一律按二进制流存，浏览器不会当文档渲染它。
    """
    return sniff_image_content_type(data) or "application/octet-stream"


def _staff_actor(employee: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "kind": "staff",
        "id": employee["id"],
        "permission": employee["permission"],
        # 管理权限开关（2026-10-05）：**判据看这一组**，`permission` 只当人话标签
        # （服务层的 `_require_reviewer` / `_require_fix_*` 都是 `has_cap(actor["caps"], …)`）。
        "caps": list(employee.get("admin_caps") or []),
        "name": employee.get("name") or "",
        "phone": employee["phone"],
        "shift": employee.get("shift"),
        "zone_id": employee.get("zone_id"),
        "zone_name": employee.get("zone_name"),
    }


def _live_flag(raw: Optional[str]) -> bool:
    return (raw or "").strip().lower() in {"true", "1", "yes"}


MAX_REJECT_REASON = 200


def _require_reject_reason(raw: Optional[str]) -> str:
    """驳回**必须**写一句原因（2026-10-05 用户裁定：不能选填）。

    以前 `reason` 是可选的，不写也能驳 —— 员工交完看到的就是一句"已驳回，请重拍"，
    他不知道自己错在哪，只能原样重拍，然后又被驳。判的尺度本来就在管理员脑子里
    （标准图只说明"该拍成什么样"，不说明"什么算不合格"），再不写一句，两边就对立了。

    七个驳回入口（员工端日常/专项/整改 + 管理端仪容/日常/专项/整改）**都过这里** ——
    判据只有一处，将来再加驳回入口也逃不掉。
    """
    text = (raw or "").strip()
    if not text:
        # 与仪容那条既有的必填文案（`attire_note_required`）**一字不差** —— 七个入口
        # 一句话，员工看到的提示与管理员看到的提示是同一句。
        raise HTTPException(status_code=400, detail="请写明哪里不合格：员工要照着这句重拍")
    return text[:MAX_REJECT_REASON]


async def _live_capture_from_upload(file: UploadFile, live_raw: Optional[str]) -> dict:
    data = await _read_upload_bounded(file, "照片")
    return {
        "bytes": data,
        "content_type": _stored_content_type(data),
        "live": _live_flag(live_raw),
    }


async def _daily_capture_response(
    work: HygieneWork,
    item_id: int,
    shift: str,
    actor: Dict[str, Any],
    variant: str = "original",
    request: Optional[Request] = None,
    business_date: Optional[str] = None,
) -> Response:
    try:
        review = await work.get_daily_review(
            item_id, shift, actor=actor, business_date=business_date
        )
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    return await _image_response(
        work,
        review["capture_id"],
        variant=variant,
        request=request,
    )


async def _frozen_standard_response(
    work: HygieneWork,
    item_id: int,
    shift: str,
    actor: Dict[str, Any],
    variant: str = "original",
    request: Optional[Request] = None,
    business_date: Optional[str] = None,
) -> Response:
    try:
        review = await work.get_daily_review(
            item_id, shift, actor=actor, business_date=business_date
        )
        standard = await work.standard_by_id(review["frozen_standard_id"])
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    return await _image_response(
        work,
        standard["capture_id"],
        variant=variant,
        request=request,
    )


async def _standard_image_response(
    work: HygieneWork,
    item_id: int,
    variant: str = "original",
    request: Optional[Request] = None,
) -> Response:
    try:
        standard = await work.current_standard(item_id)
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    return await _image_response(
        work,
        standard["capture_id"],
        variant=variant,
        request=request,
    )


def _etag_matches(request: Optional[Request], etag: Optional[str]) -> bool:
    if request is None or not etag:
        return False
    raw = request.headers.get("if-none-match") or ""
    return etag in {part.strip() for part in raw.split(",")}


async def _image_response(
    work: HygieneWork,
    capture_id: str,
    *,
    variant: str = "original",
    request: Optional[Request] = None,
    cache_control: str = "no-store",
) -> Response:
    try:
        view = await work.capture_view(capture_id, variant)
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="图片不存在") from exc
    headers = {
        "Cache-Control": cache_control,
        "Content-Encoding": "identity",
        # 类型已经由内容裁决（见 _stored_content_type），这里禁止浏览器再自行
        # 嗅探成可执行文档 —— 这是 SVG/HTML 伪装成图片那条路的第二道闸。
        "X-Content-Type-Options": "nosniff",
    }
    if view.get("sha256"):
        headers["ETag"] = f'"{view["sha256"]}"'
    if view.get("fallback"):
        headers["X-Hygiene-Variant-Fallback"] = "original"
    if _etag_matches(request, headers.get("ETag")):
        return Response(status_code=304, headers=headers)
    content_type = view.get("content_type") or "image/jpeg"
    # 认不出内容的字节按附件下发：浏览器不会在页面上下文里渲染它。
    headers["Content-Disposition"] = (
        'attachment; filename="capture.bin"'
        if content_type == "application/octet-stream"
        else 'inline; filename="capture.jpg"'
    )
    if view.get("path") is not None:
        # Let FileResponse derive Content-Length from the file itself. The
        # stored byte_size can lag behind a restored/copied capture and a
        # stale value makes uvicorn abort the stream mid-response.
        return FileResponse(
            path=view["path"],
            media_type=content_type,
            headers=headers,
        )
    body = await work.capture_bytes(view["capture_id"])
    return Response(content=body, media_type=content_type, headers=headers)


def _standard_cache_actor(identity: Dict[str, Any]) -> Dict[str, Any]:
    """把 require_standard_cache_session 的身份翻成 HygieneWork 的 actor。

    管理员会话不限工作区；员工会话按当天所选工作区切片，否则这份「可整包离线
    缓存」的清单就等于把全店标准图发给每个员工。
    """
    if isinstance(identity, dict) and identity.get("kind") == "staff":
        return _staff_actor(identity["employee"])
    return SUPER_ACTOR


@router.get("/standard-manifest")
async def standard_manifest(
    response: Response,
    identity=Depends(require_standard_cache_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    # 清单声明的必须是**实际下发的这一份**（preview 变体）的字节数与摘要：
    # 声明原图、下发变体的话，员工端按清单校验必然判「图片大小不一致」。
    manifest = await work.standard_manifest(
        _standard_cache_actor(identity),
        variant=STANDARD_CACHE_VARIANT,
    )
    for entry in manifest["standards"]:
        # 员工端会把整份清单离线缓存下来，而页面上这些图最大只显示到 440px 高：
        # 缓存 1600px 的 preview（250–450KB）而不是原图（2.5–4MB）。缺变体的老图
        # 由 _image_response 回落到原图，不会拿不到。
        entry["image_url"] = (
            f"/api/hygiene/standards/{int(entry['standard_id'])}/image"
            f"?variant={STANDARD_CACHE_VARIANT}"
        )
    # 每次切卫生路由都会拉这份清单：30 秒内让浏览器直接用缓存，标准图换版是低频操作。
    response.headers["Cache-Control"] = "private, max-age=30"
    response.headers["ETag"] = f'"{manifest["version"]}"'
    return manifest


@router.get("/standards/{standard_id}/image")
async def standard_version_image(
    standard_id: int,
    request: Request,
    variant: str = "original",
    identity=Depends(require_standard_cache_session),
    work: HygieneWork = Depends(_get_work),
) -> Response:
    try:
        standard = await work.standard_version(
            standard_id,
            _standard_cache_actor(identity),
        )
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    return await _image_response(
        work,
        standard["capture_id"],
        variant=variant,
        request=request,
        cache_control="private, max-age=31536000, immutable",
    )


@router.post("/staff/register")
async def staff_register(
    body: StaffRegisterIn,
    accounts: EmployeeAccounts = Depends(_get_accounts),
    db=Depends(get_db),
) -> Dict[str, Any]:
    """员工自助注册。

    姓名、手机号、密码之外，2026-10-07 起**必填**身份证号与健康证办理日期，
    2026-10-13 起**必填**入职日期（注册页同步校验，这里才是判据）：缺项、形状不对、
    同号重复都答 400 + 逐字中文（`_ERROR_DETAILS`），页面原话显示。

    健康证办理日期有一条**替代路径**（2026-10-13）：确实还没有证的人可以勾「暂时没有
    健康证」（`health_cert_missing`），这时日期为空是**明确表态**而不是漏填。两者都
    不给仍然是「请选择健康证办理日期」。两个都给了以日期为准（前端勾选会清空日期格，
    走不到这种组合）。

    两个日期的将来口径**刻意相反**：健康证办理日期不得晚于今天（将来是笔误），
    入职日期允许将来（提前建档，人还没到岗先注册）。
    """
    if not (body.id_card_no or "").strip():
        raise HTTPException(status_code=400, detail=_ERROR_DETAILS["id_card_required"])
    if not (body.health_cert_date or "").strip() and not body.health_cert_missing:
        raise HTTPException(
            status_code=400, detail=_ERROR_DETAILS["health_cert_required"]
        )
    if not (body.hire_date or "").strip():
        raise HTTPException(
            status_code=400, detail=_ERROR_DETAILS["hire_date_required"]
        )
    try:
        employee = await accounts.register(
            body.phone,
            body.password,
            body.name,
            id_card_no=body.id_card_no,
            health_cert_date=body.health_cert_date,
            hire_date=body.hire_date,
            # 新员工的职级 = 当前清单的默认档（内置的是「员工」）。店长之后再改。
            job_rank=default_rank_label(await load_ranks(db)),
        )
    except EmployeeAccountsError as exc:
        raise _http_error(exc) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=_error_detail(str(exc)),
        ) from exc
    await _hygiene_nudge("roster", "registered")
    return {"employee": employee}


# 员工登录限流。管理员登录（api/auth.py）与 App 令牌登录（api/app_auth.py）共用
# 同一套桶（services/identity/login_limits.py）：换入口不能绕过计数，否则 App 上
# 试 5 次、网页上再试 5 次就把上限翻倍了。两把尺子（IP + 手机号）仍然都要有：
# 只按 IP 会被分布式绕过，只按手机号会被人拿来锁死同事的账号。
_STAFF_LOGIN_WINDOW_SECONDS = login_limits.STAFF_WINDOW_SECONDS
_STAFF_LOGIN_MAX_PER_IP = login_limits.STAFF_MAX_PER_IP
_STAFF_LOGIN_MAX_PER_PHONE = login_limits.STAFF_MAX_PER_PHONE
_STAFF_LOGIN_MAX_TRACKED_KEYS = login_limits.STAFF_MAX_TRACKED_KEYS
# 测试直接引用这个名字清桶（tests/test_hygiene_login_rate_limit.py）；必须与 App
# 登录共用同一个 dict 对象，不能复制。
_staff_login_failures: Dict[str, list] = login_limits.staff_failures


def _prune_staff_login_failures(now: float) -> None:
    """表太大时清掉窗口外的键；仍然过大就按最旧淘汰到 80% 水位。

    实现与超管登录、App 登录共用（login_limits.prune）：淘汰而不是整体清空，
    否则正在被限流的桶（包括受害者账号）会被一起重置。
    """
    login_limits.prune(
        _staff_login_failures,
        now,
        window_seconds=_STAFF_LOGIN_WINDOW_SECONDS,
        max_tracked=_STAFF_LOGIN_MAX_TRACKED_KEYS,
    )


def _staff_login_keys(request: Request, phone: str) -> list:
    ip = request.client.host if request.client else "unknown"
    keys = [f"ip:{ip}"]
    # 必须归一化：`+8613800138000`、`138-0013-8000`、`8613800138000` 打的是同一个
    # 账号，按原样当键的话每种写法各占一个桶，这一维（防分布式撞库）就白设了。
    normalized = normalize_phone(phone)
    if normalized:
        keys.append(f"phone:{normalized}")
    return keys


def _check_staff_login_limit(keys: list) -> None:
    now = time.time()
    _prune_staff_login_failures(now)
    limits = [
        _STAFF_LOGIN_MAX_PER_PHONE if key.startswith("phone:") else _STAFF_LOGIN_MAX_PER_IP
        for key in keys
    ]
    if login_limits.check(
        _staff_login_failures,
        keys,
        limits,
        window_seconds=_STAFF_LOGIN_WINDOW_SECONDS,
        now=now,
    ):
        raise HTTPException(status_code=429, detail="尝试次数过多，请稍后再试")


def _record_staff_login_failure(keys: list) -> None:
    login_limits.record(_staff_login_failures, keys)


def _clear_staff_login_failures(keys: list) -> None:
    login_limits.clear(_staff_login_failures, keys)


@router.post("/staff/login")
async def staff_login(
    body: StaffLoginIn,
    request: Request,
    response: Response,
    accounts: EmployeeAccounts = Depends(_get_accounts),
) -> Dict[str, Any]:
    keys = _staff_login_keys(request, body.phone)
    _check_staff_login_limit(keys)
    result = await accounts.login(body.phone, body.password, remember=body.remember)
    if result is None:
        _record_staff_login_failure(keys)
        raise HTTPException(status_code=401, detail="手机号或密码错误，或账号未批准、已离职")
    _clear_staff_login_failures(keys)
    _set_staff_cookie(response, result["session_id"], persistent=body.remember)
    return {"success": True, "employee": result["employee"]}


@router.get("/staff/session")
async def staff_session(
    request: Request,
    response: Response,
    accounts: EmployeeAccounts = Depends(_get_accounts),
) -> Dict[str, Any]:
    """员工会话探针：**总是 200**，有没有会话都由 body 说。

    前端路由守卫与工作台外壳每次导航都要回答「这台设备有没有员工会话」，原来它们拿
    `/staff/me` 的 401 当答案 —— 判断是对的，代价是浏览器控制台里一条红色错误：401
    在探针里是**预期**结果，而探针跑在每一次导航上（管理端身份看工作台时每切一页留一条，
    排障时很吵）。管理端那一半早有对称入口（`/api/auth/status`：未登录回
    200 + `logged_in=false`），这条补的就是员工端缺的那一半。

    因此这里**不**挂 `require_staff_session`：免鉴权、永远 200，未登录回
    `{"authenticated": false, "employee": null}`；有会话时 `employee` 就是 `/staff/me`
    那一份投影（同一个 `_staff_from_cookie`），前端在探针里就能拿到姓名与能力档，
    不必为一个名字再打一次业务接口。免鉴权路由必须在 `main.PUBLIC_API_SURFACE` 登记。

    永久档（勾了「记住密码」）的 cookie 在这里滑动续期：前端每次导航都打这个探针，
    续期只发生在「用」的时候，所以不新增请求、也不用改 50 处鉴权依赖的签名。
    """
    session_meta: Dict[str, Any] = {}
    employee = await _staff_from_cookie(request, accounts, session_meta=session_meta)
    if employee is not None and session_meta.get("refreshed") and session_meta.get("persistent"):
        _set_staff_cookie(
            response, session_meta["session_id"], persistent=True
        )
    return {"authenticated": employee is not None, "employee": employee}


@router.get("/staff/me")
async def staff_me(
    staff=Depends(require_staff_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    return {
        "employee": staff["employee"],
        "daily_clocks": await work.get_daily_overdue_clocks(),
        "deep_clock": await work.get_deep_clean_overdue_clock(),
    }


@router.get("/staff/me/stats")
async def staff_my_stats(
    days: Optional[int] = None,
    staff=Depends(require_staff_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    """我的成绩：一段时间内的一次通过、被驳回与原因分布。

    给员工端那张"我干得怎么样"的卡片用（2026-10-05 用户裁定）。数据源是"人的榜"那张
    事件表，与管理员看到的榜**同一份记录** —— 员工看到的数字和店长看到的对得上。
    """
    employee = staff["employee"]
    try:
        return await work.staff_score(int(employee["id"]), days=days or 7)
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc


@router.patch("/staff/me")
async def staff_update_me(
    body: StaffProfileIn,
    staff=Depends(require_staff_session),
    accounts: EmployeeAccounts = Depends(_get_accounts),
) -> Dict[str, Any]:
    if body.name is None and body.phone is None:
        raise HTTPException(status_code=400, detail="请提供姓名或手机号")
    try:
        employee = await accounts.update_profile(
            staff["employee"]["id"],
            name=body.name,
            phone=body.phone,
        )
    except EmployeeAccountsError as exc:
        raise _http_error(exc) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=_error_detail(str(exc)),
        ) from exc
    await _hygiene_nudge("roster", "profile_updated")
    return {"employee": employee}


@router.patch("/staff/me/health-cert")
async def staff_update_health_cert(
    body: StaffHealthCertIn,
    staff=Depends(require_staff_session),
    accounts: EmployeeAccounts = Depends(_get_accounts),
) -> Dict[str, Any]:
    """员工更新**自己的**健康证（2026-11 工作台未落地项）。

    契约：body 收 `expires_on`（新证上的到期日，YYYY-MM-DD，不得早于北京时今天）+
    可选 `note`（说明，≤200 字）。响应与 `/staff/me` 同形：`{"employee": 投影}`，
    其中的 `health_cert_expires_on` / `health_cert_state` 已经是新值。

    只改 `staff["employee"]["id"]` 这一行 —— 员工会话里没有可填的 employee_id，
    这里也没有第二个人可指，越权没有入口。管理员花名册读的是同一列
    （`hygiene_employees.health_cert_date`），所以改完那一行自然显示新日期。

    为什么把到期日反推成办理日期：ADR 0098 / `profile.py` 的口径是**到期日不落库**，
    有效期永远 = 办理日期 + 12 个月，只有 `profile.py` 一处算。员工手里那张证印的是
    到期日，所以弹层让他选到期日，这里反推 12 个月落库，再用派生函数回环校验一次
    —— 2 月 29 日这种「反推出来那一天再加 12 个月对不回去」的到期日直接拒掉，
    不悄悄存一个差一天的日期（报告里记了这个边界）。

    没有核验流：谁都能替自己报一个新日期，管理员只能事后在花名册里看见。`note`
    也只随一条 INFO 日志留痕（`logs` 表由日志管线落库），不新建审计表。
    """
    raw = (body.expires_on or "").strip()
    if not raw:
        raise HTTPException(
            status_code=400,
            detail=_ERROR_DETAILS["health_cert_expiry_required"],
        )
    try:
        expires_on = normalize_date(raw)
    except ProfileError as exc:
        raise HTTPException(status_code=400, detail=_error_detail(exc.code)) from exc
    # normalize_date 只在空串时回 None（上面已挡）；显式兜底而不是 assert —— 生产
    # 解释器带 -O 时 assert 会被去掉，这里不能靠它挡。
    if expires_on is None:
        raise HTTPException(
            status_code=400,
            detail=_ERROR_DETAILS["health_cert_expiry_required"],
        )
    if date.fromisoformat(expires_on) < date.fromisoformat(accounts.today()):
        raise HTTPException(
            status_code=400,
            detail=_ERROR_DETAILS["health_cert_expiry_past"],
        )
    # 有效期固定 12 个月 → 到期日最多 = 今天 + 12 个月（再往后反推出的办理日期
    # 就是将来了，`update_fields` 会拒，但那时给员工的会是「办理日期不能是将来」，
    # 对着「到期日」这个输入说不通；先在这里用一句话说清楚）。
    if expires_on > add_months(accounts.today(), HEALTH_CERT_VALID_MONTHS):
        raise HTTPException(
            status_code=400,
            detail=_ERROR_DETAILS["health_cert_expiry_too_far"],
        )
    try:
        health_cert_date = add_months(expires_on, -HEALTH_CERT_VALID_MONTHS)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_error_detail("bad_date")) from exc
    if add_months(health_cert_date, HEALTH_CERT_VALID_MONTHS) != expires_on:
        raise HTTPException(
            status_code=400,
            detail=_ERROR_DETAILS["health_cert_expiry_unmapped"],
        )
    try:
        employee = await accounts.update_fields(
            staff["employee"]["id"],
            health_cert_date=health_cert_date,
        )
    except EmployeeAccountsError as exc:
        raise _http_error(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_error_detail(str(exc))) from exc
    note = (body.note or "").strip()[:200].replace("\r", " ").replace("\n", " ")
    logger.info(
        "staff health cert updated id=%s expires_on=%s old=%s note=%s",
        staff["employee"]["id"],
        expires_on,
        staff["employee"].get("health_cert_expires_on"),
        note,
    )
    await _hygiene_nudge("roster", "health_cert_updated")
    return {"employee": employee}


@router.patch("/staff/password")
async def staff_change_password(
    body: StaffPasswordIn,
    staff=Depends(require_staff_session),
    accounts: EmployeeAccounts = Depends(_get_accounts),
) -> Dict[str, bool]:
    if body.new_password != body.confirm_password:
        raise HTTPException(status_code=400, detail=_ERROR_DETAILS["passwords_do_not_match"])
    try:
        await accounts.change_password(
            staff["employee"]["id"],
            body.current_password,
            body.new_password,
            keep_session_id=staff["session_id"],
        )
    except EmployeeAccountsError as exc:
        raise _http_error(exc) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=_error_detail(str(exc)),
        ) from exc
    # 改密后所有 App 设备重新登录（网页 cookie 会话仍由 keep_session_id 保住）。
    await app_auth.revoke_all(app_auth.SUBJECT_STAFF, staff["employee"]["id"])
    await _hygiene_nudge("roster", "password_changed")
    return {"success": True}


@router.post("/staff/logout")
async def staff_logout(
    response: Response,
    staff=Depends(require_staff_session),
    accounts: EmployeeAccounts = Depends(_get_accounts),
) -> Dict[str, bool]:
    session_id = staff["session_id"]
    if isinstance(session_id, str) and session_id.startswith("app:"):
        await app_auth.revoke_session(
            app_auth.SUBJECT_STAFF, staff["employee"]["id"], session_id[4:]
        )
    else:
        await accounts.logout(session_id)
    _clear_staff_cookie(response)
    return {"success": True}


@router.post("/staff/assignment")
async def staff_pick_assignment(
    body: AssignmentIn,
    staff=Depends(require_staff_session),
    accounts: EmployeeAccounts = Depends(_get_accounts),
) -> Dict[str, Any]:
    """**票 10 起不再可用**：今天上哪个班、在哪个区由排班决定。

    跟 `/staff/shift` 各走各自的服务层入口（两个都必抛），答的话才对得上：这一条回
    `assignment_from_schedule`。

    这里原来还挂着一串「选成功了要做什么」——记一条换区留痕、再广播一次看板。自选撤了
    之后那些都不可达了，所以连带 `_record_zone_switch` 一起删掉；`work.py` 的
    `record_zone_switch` 与「换区」事件类型留着（个人榜还要聚合历史数据）。
    """
    try:
        picked = await accounts.pick_assignment(
            staff["employee"]["id"], body.shift, body.zone_id
        )
    except EmployeeAccountsError as exc:
        raise _http_error(exc) from exc
    return picked


@router.post("/staff/shift")
async def staff_pick_shift(
    body: AssignmentIn,
    staff=Depends(require_staff_session),
    accounts: EmployeeAccounts = Depends(_get_accounts),
) -> Dict[str, Any]:
    """**票 10 起不再可用**：班次由排班决定。

    跟 `/staff/assignment` 各走各的服务层入口（都必抛），答的话才对得上：只改班次的那条
    路回的是 `shift_from_schedule`（「今天的班次由排班决定」）。两条路都撤了，但说的是
    各自那件事 —— 合用一个处理器会让这一条答成「班次和工作区都改」。
    """
    try:
        picked = await accounts.pick_shift(staff["employee"]["id"], body.shift)
    except EmployeeAccountsError as exc:
        raise _http_error(exc) from exc
    await _hygiene_nudge("assignment", "changed", employee_id=staff["employee"]["id"])
    return picked


@router.get("/admin/roster")
async def admin_list_roster(
    _session_id: str = Depends(require_session),
    accounts: EmployeeAccounts = Depends(_get_accounts),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    """花名册（管理端）：每行含四个档案字段 + 健康证派生值 + `profile_incomplete`。

    身份证号与底薪只在这条路上下发（`_roster_row` 的管理端投影）；员工端那份
    （`/staff/me`）走 `_project_employee`，两边不可能串。`zones` 留给排班相关的旧
    调用方，花名册页面自己不再消费它。
    """
    return {
        "employees": await accounts.list_roster(),
        "zones": await work.list_zones(),
    }


@router.get("/admin/hr-reminders")
async def admin_hr_reminders(
    _session_id: str = Depends(require_session),
    accounts: EmployeeAccounts = Depends(_get_accounts),
) -> Dict[str, Any]:
    """「人事提醒」页的清单（工龄奖该调 + 本月生日 + 健康证到期 + 档案待补）。

    首页那一格读的也是这一条 —— 同一个数字与同一份名单出自一次查询，所以「首页说
    3 件、点进去只有 2 件」不可能发生。四块都是同样的 ``{items, count}`` 形状；
    健康证到期是 2026-10-08 从首页单独一格并进来的（同一件事不再两处报数）。
    """
    return await accounts.list_hr_reminders()


# ── 花名册导出（CSV，2026-10-07）──────────────────────────────────────────────
# 路径是**单段**的 `/admin/roster-export.csv`：写成 `/admin/roster/export.csv` 会正好
# 落进 `/admin/roster/{employee_id}` 的形状里（本仓 AGENTS.md 点过名的 FastAPI 顺序坑）。
#
# 行集合跟页面走：`filter` = 当前分段（all | missing | resigned，与页面分段同一口径），
# `q` = 搜索框里的关键字（姓名或手机号，空 = 不筛）—— 所见即所得。
ROSTER_EXPORT_COLUMNS = [
    "姓名",
    "手机号",
    "职位",
    "状态",
    "卫生权限",
    "管理权限",
    "身份证号",
    "健康证办理日期",
    "健康证到期日",
    "底薪(元/月)",
    "入职日期",
    "注册时间",
]

# 分段取值：页面用英文 id，票面用中文名描述同一段，两个都收。
_ROSTER_SEGMENTS = {
    "all": "all",
    "全部": "all",
    "missing": "missing",
    "待补": "missing",
    # 2026-10-29：员工状态从「停用」改成「离职」。旧的英文 id 与中文名继续认，
    # 免得旧书签 / 旧导出链接一夜之间 400 —— 它们映射到同一段。
    "resigned": "resigned",
    "已离职": "resigned",
    "disabled": "resigned",
    "已停用": "resigned",
}


def _roster_segment(raw: Optional[str]) -> str:
    value = (raw or "").strip()
    if not value:
        return "all"
    segment = _ROSTER_SEGMENTS.get(value.lower()) or _ROSTER_SEGMENTS.get(value)
    if segment is None:
        raise HTTPException(
            status_code=400,
            detail="分组只能是 all、missing 或 resigned",
        )
    return segment


def _roster_export_rows(employees: list, segment: str, keyword: Optional[str]) -> list:
    """分段 + 关键字 → 要导出的行（与页面两个筛选器同一口径）。

    * `all`      = 待批准 + 在职（**不含已离职**，页面上已离职默认隐藏）；
    * `missing`  = 在职且 `profile_incomplete`；
    * `resigned` = 已离职（含「离职日期待补」那一批）。
    """
    if segment == "resigned":
        rows = [row for row in employees if row.get("resigned")]
    elif segment == "missing":
        rows = [
            row
            for row in employees
            if not row.get("resigned") and row.get("profile_incomplete")
        ]
    else:
        rows = [row for row in employees if not row.get("resigned")]
    needle = (keyword or "").strip().lower()
    if needle:
        rows = [
            row
            for row in rows
            if needle in str(row.get("name") or "").lower()
            or needle in str(row.get("phone") or "").lower()
        ]
    return rows


def _roster_export_status(row: dict) -> str:
    if row.get("resigned"):
        return "已离职"
    return "已批准" if row.get("approved") else "待批准"


def _roster_export_caps(row: dict) -> str:
    """已勾**员工端真生效**的那三项（`、` 连接）；超管专属七项不进导出。"""
    granted = set(row.get("admin_caps") or [])
    return "、".join(
        CAPABILITY_LABELS[key] for key in STAFF_SIDE_CAPABILITIES if key in granted
    )


def _roster_export_stamp(value: Any) -> str:
    """`created_at`（ISO）→ `YYYY-MM-DD HH:mm`（北京时）。

    与抽屉里「注册时间」同一格式：裸时间戳按北京时解释（服务端一直写带偏移的值，
    这里只是对历史数据兜底）。
    """
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        return text
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=CHINA_TZ)
    return stamp.astimezone(CHINA_TZ).strftime("%Y-%m-%d %H:%M")


@router.get("/admin/roster-export.csv")
async def admin_roster_export_csv(
    segment: Optional[str] = Query(None, alias="filter"),
    status: Optional[str] = Query(None),
    q: Optional[str] = Query(None, max_length=64),
    _session_id: str = Depends(require_session),
    accounts: EmployeeAccounts = Depends(_get_accounts),
) -> Response:
    """花名册 CSV（管理端）。

    参数：`filter`（`all` / `missing` / `resigned`，与页面分段同一个 id；旧名 `disabled` 也认；票面用
    `status` 写同一件事，两个名字都收）+ `q`（姓名或手机号关键字，空 = 不筛）。
    UTF-8 **带 BOM** + CRLF + RFC4180 引号转义（Excel 双击直接看，中文不乱码），
    文件名 `roster-YYYY-MM-DD.csv`（北京时）。

    **导出会带身份证号与底薪**（台账用途，用户明确要的）。所以这条路的日志只有
    「谁、哪个分组、几行」三件事：不记内容、不记身份证号、异常消息也不回显字段值。
    """
    target = _roster_segment(segment if segment is not None else status)
    rows = _roster_export_rows(await accounts.list_roster(), target, q)
    if not rows:
        raise HTTPException(status_code=400, detail=_ERROR_DETAILS["export_empty"])
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(ROSTER_EXPORT_COLUMNS)
    for row in rows:
        writer.writerow(
            [
                row.get("name") or "",
                row.get("phone") or "",
                # 职位：**岗位空了显示职级**（与考勤表导出同一条口径，ADR 0166）。
                display_title(row.get("job_title"), row.get("job_rank")),
                _roster_export_status(row),
                row.get("permission") or "",
                _roster_export_caps(row),
                row.get("id_card_no") or "",
                row.get("health_cert_date") or "",
                row.get("health_cert_expires_on") or "",
                "" if row.get("base_salary") is None else row["base_salary"],
                row.get("hire_date") or "",
                _roster_export_stamp(row.get("created_at")),
            ]
        )
    operator = await auth_service.get_admin_username() or "超级管理员"
    # 「谁在何时导出了 N 行」——何时由日志自身的时间戳给，这里给人与行数。
    logger.info(
        "花名册导出 operator=%s filter=%s rows=%s",
        operator,
        target,
        len(rows),
    )
    filename = f"roster-{accounts.today()}.csv"
    payload = "\ufeff" + buffer.getvalue()
    return StreamingResponse(
        iter([payload.encode("utf-8")]),
        media_type="text/csv; charset=utf-8",
        headers={
            # 文件名是纯 ASCII，`quote` 只是沿用本仓导出的一贯写法（RFC 3986 转义一次）。
            "Content-Disposition": f'attachment; filename="{quote(filename)}"'
        },
    )


@router.post("/admin/roster/{employee_id}/approve")
async def admin_approve(
    employee_id: int,
    _session_id: str = Depends(require_session),
    accounts: EmployeeAccounts = Depends(_get_accounts),
) -> Dict[str, Any]:
    """批准入职。

    **门槛**（2026-10-07）：底薪与入职日期**齐了**才能批准 —— 档案没补全的人正是
    待批准那一批的主要来源，先批准再补档会让「待补」与「在职」两个状态互相矛盾。
    前端会同步把按钮置灰，但判据在这里。`/enable`（重新启用已停用的人）**不走这个
    门槛**：那是恢复，不是新入职。
    """
    try:
        profile = await accounts.get_profile_row(employee_id)
    except EmployeeAccountsError as exc:
        raise _http_error(exc) from exc
    blocker = approve_gate(profile)
    if blocker is not None:
        raise HTTPException(status_code=400, detail=_error_detail(blocker))
    try:
        employee = await accounts.approve(employee_id)
    except EmployeeAccountsError as exc:
        raise _http_error(exc) from exc
    await _hygiene_nudge("roster", "approved", employee_id=employee_id)
    return {"employee": employee}


class ResignRequest(BaseModel):
    """登记离职的请求体（2026-10-29 取代「停用」）。"""

    resigned_at: str = Field(..., description="离职日期 YYYY-MM-DD；允许将来")
    dry_run: bool = Field(False, description="true = 只数会删掉几天排班，不写任何东西")


@router.post("/admin/roster/{employee_id}/resign")
async def admin_resign(
    employee_id: int,
    payload: ResignRequest,
    _session_id: str = Depends(require_session),
    accounts: EmployeeAccounts = Depends(_get_accounts),
    db=Depends(get_db),
) -> Dict[str, Any]:
    """登记离职（2026-10-29 取代「停用」）：写日期 + 删离职日之后的排班 + 停轮转规则。

    **一个事务**：删排班与落日期要么都成、要么都不成。以前是两步各自提交，第二次
    失败就留下「排班删了、人还在职」——看起来只是少几天班，实际是这个人继续能登录、
    继续被排班，而抽屉已经显示离职。

    `dry_run=true` 只回「会删掉几天排班」（抽屉里那句确认用它），**一个字节都不写**。
    """
    try:
        value = normalize_date(payload.resigned_at)
    except ProfileError as exc:
        raise HTTPException(status_code=400, detail="离职日期要写成 YYYY-MM-DD") from exc
    if not value:
        raise HTTPException(status_code=400, detail="请填离职日期")
    store = SchedulingStore(db)
    plan = await store.clear_after_resignation(employee_id, value, dry_run=True)
    if payload.dry_run:
        return {"dry_run": True, **plan}
    try:
        async with db.write():
            await store.clear_after_resignation(employee_id, value, dry_run=False)
            employee = await accounts.resign(employee_id, value)
    except EmployeeAccountsError as exc:
        raise _http_error(exc) from exc
    # 离职后立刻失去 App：不能等令牌自然过期，那最多还有 60 天 refresh。
    await app_auth.revoke_all(app_auth.SUBJECT_STAFF, employee_id)
    await _hygiene_nudge("roster", "resigned", employee_id=employee_id)
    return {"employee": employee, **plan}


@router.post("/admin/roster/{employee_id}/cancel-resignation")
async def admin_cancel_resignation(
    employee_id: int,
    _session_id: str = Depends(require_session),
    accounts: EmployeeAccounts = Depends(_get_accounts),
    db=Depends(get_db),
) -> Dict[str, Any]:
    """取消离职（清空日期回到在职）。

    **不恢复**当初删掉的排班与停掉的轮转规则：删掉的行回不来，重铺是另一件事 ——
    界面上那句「排班已删，需要重铺」就是这一步的收尾。
    """
    try:
        async with db.write():
            employee = await accounts.cancel_resignation(employee_id)
    except EmployeeAccountsError as exc:
        raise _http_error(exc) from exc
    await _hygiene_nudge("roster", "resignation_cancelled", employee_id=employee_id)
    return {"employee": employee}


# 花名册抽屉能改的四项档案：**只在请求里出现过**才写（`None` 与空串都算"清空"）。
# 抽屉里能改的那几栏（`None` = 不动、空串 = 清空成 NULL）。工龄奖在列，但它**不在**
# `services/identity/profile.py` 的 `PROFILE_FIELDS`（「待补」四项）里 —— 空值的
# 意思是「还没调过」，不是「档案缺一项」，它也不挡批准（`docs/adr/0101`）。
_ROSTER_PROFILE_FIELDS = (
    "id_card_no",
    "health_cert_date",
    "base_salary",
    "hire_date",
    "seniority_bonus",
)


def _profile_updates(body: RosterPatchIn) -> Dict[str, Any]:
    """请求体 → `update_fields` 的关键字参数。

    判据是 pydantic 的 `model_fields_set`（**显式传过**的字段），不是值是否为 None：
    抽屉保存时 `{}`（这一格没动）与 `{"hire_date": null}`（清空入职日期）必须能分开 ——
    后者在库里要落成 NULL。清空统一归一成空串，服务层再把空串落成 NULL
    （design §0.3「空串按未填处理」）。
    """
    provided = body.model_fields_set
    updates: Dict[str, Any] = {}
    for field in ("name", "job_title", "job_rank", "permission", "admin_caps"):
        if field in provided:
            updates[field] = getattr(body, field)
    for field in _ROSTER_PROFILE_FIELDS:
        if field in provided:
            value = getattr(body, field)
            updates[field] = "" if value is None else value
    return updates


@router.patch("/admin/roster/{employee_id}")
async def admin_patch_roster(
    employee_id: int,
    body: RosterPatchIn,
    _session_id: str = Depends(require_session),
    accounts: EmployeeAccounts = Depends(_get_accounts),
    db=Depends(get_db),
) -> Dict[str, Any]:
    """花名册抽屉保存：姓名、岗位、职级、四项档案、管理权限开关各**可选**。

    * 四项档案的校验（身份证形状/校验位/同号唯一、健康证不得晚于今天、底薪整数与
      0–999999、日期形状）都在服务层一处实现，注册与这里共用；
    * `admin_caps` 仍是**整组替换**，不做 permission ↔ caps 的一致性校验或派生写回
      （ADR 0093 的现状：两者不一致是合法状态，判据只看开关）。页面不再发 `permission`。
    """
    updates = _profile_updates(body)
    if not updates:
        raise HTTPException(status_code=400, detail=_ERROR_DETAILS["no_changes"])
    if "job_rank" in updates:
        # 职级是受控档位：值必须在这份清单里（清单外的人会沉到考勤表组尾，
        # 下拉框里也选不中他）。空值不算「清空」—— 职级必填。
        labels = [item["label"] for item in await load_ranks(db)]
        if str(updates["job_rank"] or "").strip() not in labels:
            raise HTTPException(
                status_code=400, detail=_ERROR_DETAILS["invalid_job_rank"]
            )
    try:
        employee = await accounts.update_fields(employee_id, **updates)
    except EmployeeAccountsError as exc:
        raise _http_error(exc) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=_error_detail(str(exc)),
        ) from exc
    await _hygiene_nudge("roster", "updated", employee_id=employee_id)
    return {"employee": employee}


class RosterPasswordIn(BaseModel):
    """店长重设员工登录密码（2026-11-02）。

    与员工自助改密的 `StaffPasswordIn` 差一个字段：这里**没有** `current_password` ——
    库里只有哈希，管理端拿不到原文，员工忘了密码时只能被重设。两次输入一致那条规则
    仍然要有（打错一位就是把人家锁在门外），只在服务端判。
    """

    new_password: str
    confirm_password: str


@router.post("/admin/roster/{employee_id}/reset-password")
async def admin_reset_roster_password(
    employee_id: int,
    body: RosterPasswordIn,
    _session_id: str = Depends(require_session),
    accounts: EmployeeAccounts = Depends(_get_accounts),
) -> Dict[str, bool]:
    """店长给员工重设登录密码（花名册抽屉里的「重设密码」）。

    * 两次输入一致在这里判 —— 页面先判一遍只是省一次往返，判据在服务端；
    * 密码规则与注册、员工自助改密**同一套**（`services/password_hash.validate_password`），
      所以「至少 N 位」这类文案三处共用一份（`_ERROR_DETAILS`）；
    * 成功后旧密码立即作废、该员工所有员工端会话被删 —— 员工拿新密码重新登录。
      重设的用意就是「旧凭据不再可信」，留着会话等于让拿着旧设备的人继续用。

    管理端会话才进得来（`require_session`）：员工端那一侧只有自助改密
    （`PATCH /staff/password`，要旧密码），没有重设别人的入口。
    """
    if body.new_password != body.confirm_password:
        raise HTTPException(
            status_code=400,
            detail=_ERROR_DETAILS["passwords_do_not_match"],
        )
    try:
        await accounts.reset_password(employee_id, body.new_password)
    except EmployeeAccountsError as exc:
        raise _http_error(exc) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=_error_detail(str(exc)),
        ) from exc
    # 重设密码 = 旧凭据不再可信：该员工在所有设备上的 App 会话一并作废。
    await app_auth.revoke_all(app_auth.SUBJECT_STAFF, employee_id)
    await _hygiene_nudge("roster", "password_reset", employee_id=employee_id)
    return {"success": True}


async def _admin_set_assignment(
    employee_id: int,
    body: AssignmentIn,
    accounts: EmployeeAccounts = Depends(_get_accounts),
) -> Dict[str, Any]:
    try:
        picked = await accounts.super_set_assignment(
            employee_id,
            body.shift,
            body.zone_id,
        )
    except EmployeeAccountsError as exc:
        raise _http_error(exc) from exc
    return picked


@router.post("/admin/roster/{employee_id}/assignment")
async def admin_set_assignment(
    employee_id: int,
    body: AssignmentIn,
    _session_id: str = Depends(require_session),
    accounts: EmployeeAccounts = Depends(_get_accounts),
) -> Dict[str, Any]:
    picked = await _admin_set_assignment(employee_id, body, accounts)
    await _hygiene_nudge("assignment", "changed", employee_id=employee_id)
    return picked


@router.post("/admin/roster/{employee_id}/shift")
async def admin_set_shift(
    employee_id: int,
    body: AssignmentIn,
    _session_id: str = Depends(require_session),
    accounts: EmployeeAccounts = Depends(_get_accounts),
) -> Dict[str, Any]:
    picked = await _admin_set_assignment(employee_id, body, accounts)
    await _hygiene_nudge("assignment", "changed", employee_id=employee_id)
    return picked


async def _standard_export_entries(work: HygieneWork, variant: str) -> list:
    """收集 (工作区, 检查项, 图片路径, 标注)，只取各检查项的当前标准图。

    给的是路径不是字节：门店标准图上百张时，一次性把原图读进内存就是几百 MB，
    烘焙在线程里逐张读盘更稳。
    """
    entries: list = []
    for zone in await work.list_staff_daily_items():
        for item in zone.get("items") or []:
            capture_id = item.get("capture_id")
            if not capture_id:
                continue
            try:
                view = await work.capture_view(capture_id, variant)
            except (HygieneWorkError, FileNotFoundError) as exc:
                logger.warning(
                    "导出标准图：取不到这张图，已跳过 item=%s: %s", item.get("id"), exc
                )
                continue
            path = view.get("path")
            if path is None:
                continue
            entries.append(
                (zone["name"], item["name"], Path(path), item.get("markup") or [])
            )
    return entries


# 导出任务的生命周期（状态、TTL、并发、临时文件）在 services/export_jobs.py，
# 这里只负责「怎么把标准图打成包」和 HTTP 字段投影（ADR 0155）。


def _export_job_http_error(exc: ExportJobError) -> HTTPException:
    if isinstance(exc, ExportJobBusy):
        return HTTPException(status_code=429, detail=str(exc))
    if isinstance(exc, ExportJobNotFound):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, ExportJobGone):
        return HTTPException(status_code=410, detail=str(exc))
    if isinstance(exc, ExportJobNotReady):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, ExportJobFailed):
        return HTTPException(status_code=409, detail=str(exc))
    return HTTPException(status_code=409, detail=str(exc) or "导出失败")


async def _build_standards_export(
    handle: JobHandle, work: HygieneWork, size: str
) -> JobResult:
    """把标准图烘焙进图片并按工作区打包；进度交给注册表，前端轮询。"""
    entries = await _standard_export_entries(work, size)
    if not entries:
        raise ExportJobFailed("还没有带标准图的日常检查项")
    handle.progress(done=0, total=len(entries), stage="packing")
    archive_path = Path(handle.workdir) / "standards.zip"

    def report(done: int, total: int) -> None:
        handle.progress(done=done, total=total, stage="packing")

    written, failed = await asyncio.to_thread(
        write_archive, entries, archive_path, report
    )
    if not written:
        raise ExportJobFailed("标准图文件读不出来，无法导出")
    stamp = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d")
    size_bytes = archive_path.stat().st_size
    logger.info(
        "📦 [审计] 导出标准图 %s 张（跳过 %s 张，变体=%s，%.1f MB）",
        written, failed, size, size_bytes / 1024 / 1024,
    )
    return JobResult(
        artifact=archive_path,
        filename=f"标准图-{stamp}.zip",
        extra={"count": written, "skipped": failed},
    )


@router.post("/admin/standards-export/jobs")
async def start_standards_export(
    size: str = Query("preview", pattern="^(original|preview)$"),
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    """起一个导出任务，立刻返回 job_id；打包进度由状态接口轮询。

    同步返回会让浏览器干等十几秒（几十张原图要解码重编码 + 下载几十 MB），
    期间界面上没有任何反馈。这里改成任务：POST 立刻返回，前端按 done/total 显示
    进度，完成后再去下载。
    """
    async def build(handle: JobHandle) -> JobResult:
        return await _build_standards_export(handle, work, size)

    try:
        job_id = export_jobs.start(KIND_STANDARDS, build, max_running=2)
    except ExportJobError as exc:
        raise _export_job_http_error(exc) from exc
    return {"job_id": job_id, "state": "running"}


@router.get("/admin/standards-export/jobs/{job_id}")
async def read_standards_export(
    job_id: str,
    _session_id: str = Depends(require_session),
) -> Dict[str, Any]:
    try:
        snapshot = export_jobs.state(job_id)
    except ExportJobError as exc:
        raise _export_job_http_error(exc) from exc
    return {
        "state": snapshot["state"],
        "done": snapshot["done"],
        "total": snapshot["total"],
        "error": snapshot["error"],
        "count": snapshot.get("count"),
        "bytes": snapshot.get("bytes"),
    }


@router.get("/admin/standards-export/jobs/{job_id}/download")
async def download_standards_export(
    job_id: str,
    _session_id: str = Depends(require_session),
) -> Response:
    try:
        snapshot = export_jobs.state(job_id)
        path = export_jobs.path(job_id)
    except ExportJobError as exc:
        raise _export_job_http_error(exc) from exc
    filename = snapshot.get("filename") or "hygiene-standards.zip"
    return FileResponse(
        path,
        media_type="application/zip",
        headers={
            # ASCII 名兜底老浏览器；filename* 让前端拿到中文文件名。
            "Content-Disposition": (
                'attachment; filename="hygiene-standards.zip"; '
                f"filename*=UTF-8''{quote(filename)}"
            ),
            "X-Hygiene-Export-Count": str(snapshot.get("count") or 0),
        },
    )


@router.get("/admin/zones")
async def admin_list_zones(
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    return {"zones": await work.list_staff_daily_items()}


@router.post("/admin/zones")
async def admin_create_zone(
    body: ZoneIn,
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    try:
        zone = await work.create_zone(SUPER_ACTOR, body.name, body.shifts)
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    await _hygiene_nudge("zones", "created", zone_id=zone["id"])
    return {"zone": zone}


@router.patch("/admin/zones/{zone_id}")
async def admin_update_zone(
    zone_id: int,
    body: ZoneShiftsIn,
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    try:
        zone = await work.set_zone_shifts(SUPER_ACTOR, zone_id, body.shifts)
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    await _hygiene_nudge("zones", "updated", zone_id=zone_id)
    return {"zone": zone}


@router.delete("/admin/zones/{zone_id}")
async def admin_delete_zone(
    zone_id: int,
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    zone = await _delete_or_conflict(
        work.delete_zone(SUPER_ACTOR, zone_id),
        "该卫生工作区还有关联数据没清干净，暂时不能删",
    )
    await _hygiene_nudge("zones", "deleted", zone_id=zone_id)
    return {"zone": zone}


@router.get("/admin/overdue-clocks")
async def admin_get_overdue_clocks(
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    return await work.get_daily_overdue_clocks()


@router.patch("/admin/overdue-clocks")
async def admin_set_overdue_clocks(
    body: OverdueClocksIn,
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    try:
        clocks = await work.set_daily_overdue_clocks(
            SUPER_ACTOR, body.day_hhmm, body.night_hhmm
        )
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    await _hygiene_nudge("settings", "updated")
    return clocks


@router.get("/admin/board-events")
async def admin_board_events(
    since: Optional[str] = Query(None, description="只返回该时间之后的事件（ISO 时间戳）"),
    limit: int = Query(
        BOARD_EVENT_DEFAULT_LIMIT,
        ge=1,
        le=BOARD_EVENT_MAX_LIMIT,
        description="每个榜最多返回多少条",
    ),
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    # 事件表只增不减（一年几十万行），整包吐出去就是 O(历史) 响应体，所以带上
    # 时间窗与条数上限；不传时给一个保守的默认值。
    return {
        "zones": await work.list_zone_board_events(
            since=since,
            limit=limit,
        ),
        "people": await work.list_person_board_events(
            since=since,
            limit=limit,
        ),
    }


@router.get("/admin/boards")
async def admin_boards(
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    return await work.list_boards()


@router.get("/admin/trend")
async def admin_trend(
    days: Optional[int] = None,
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    """卫生趋势：按天、按工作区、按驳回原因三个切面（2026-10-05 用户裁定）。

    现场那七页都是"当下"，数据页是台账 —— 这一条回答"这周比上周好还是差"。
    数据源与红黑榜同一份事件记录，所以店长在两个页面上看到的数不会打架。
    """
    try:
        return await work.hygiene_trend(days=days or 30)
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc


@router.get("/staff/boards")
async def staff_boards(
    _staff=Depends(require_staff_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    return await work.list_boards()


@router.post("/admin/zones/{zone_id}/items")
async def admin_add_daily_item(
    zone_id: int,
    name: str = Form(...),
    markup: Optional[str] = Form(None),
    file: UploadFile = File(...),
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    capture = await _capture_from_upload(file, markup)
    try:
        item = await work.add_daily_item(SUPER_ACTOR, zone_id, name, capture)
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    await _hygiene_nudge("zones", "created", zone_id=item["zone_id"])
    return {"item": item}


@router.delete("/admin/items/{item_id}")
async def admin_delete_daily_item(
    item_id: int,
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    item = await _delete_or_conflict(
        work.delete_daily_item(SUPER_ACTOR, item_id),
        "该检查项还有关联数据没清干净，暂时不能删",
    )
    await _hygiene_nudge("zones", "deleted", item_id=item["id"])
    return {"item": item}


@router.post("/admin/items/{item_id}/standard")
async def admin_replace_standard(
    item_id: int,
    markup: Optional[str] = Form(None),
    file: UploadFile = File(...),
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    capture = await _capture_from_upload(file, markup)
    try:
        item = await work.replace_standard(SUPER_ACTOR, item_id, capture)
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    await _hygiene_nudge("zones", "standard_updated", item_id=item["id"])
    return {"item": item}


@router.get("/admin/items/{item_id}/standard")
async def admin_current_standard_image(
    item_id: int,
    request: Request,
    variant: str = "original",
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Response:
    return await _standard_image_response(work, item_id, variant, request)


@router.patch("/admin/items/{item_id}/standard/markup")
async def admin_update_standard_markup(
    item_id: int,
    body: StandardMarkupIn,
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    """只改当前标准图的标注，不重新上传图片。

    原来的唯一入口是 ``POST /admin/items/{id}/standard``（``file`` 必填），想补一个
    圈就得把同一张图再传一遍。这里复用同一份图片、只换 markup，服务层会新插一版
    标准并把 current_standard_id 指过去（历史冻结标准不动）。
    """
    try:
        item = await work.update_standard_markup(SUPER_ACTOR, item_id, body.markup)
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    await _hygiene_nudge("zones", "standard_updated", item_id=item["id"])
    return {"item": item}


# ── 仪容仪表（按人，今天排到班次才要拍）────────────────────────────────
#
# 跟日常 / 专项 / 整改不一样：那三类挂在**工作区**上，这一项挂在**人**上 —— 判据是
# 排班（今天排到班次），经公共层 `DutyRoster` 读，卫生不 import 排班。**没有截止钟点**
# （用户口径），所以这一族里没有 overdue、不进看板、不推企微。


class AttireRejectIn(BaseModel):
    note: Optional[str] = None


@router.get("/staff/attire")
async def staff_attire_view(
    staff=Depends(require_staff_session),
    attire: HygieneAttire = Depends(_get_attire),
) -> Dict[str, Any]:
    """我今天要不要拍、到哪一步、标准图有没有（「今天」页那一行读的就是这一条）。"""
    return {"attire": await attire.staff_view(staff["employee"]["id"])}


@router.get("/staff/attire/standard")
async def staff_attire_standard(
    request: Request,
    variant: str = "original",
    staff=Depends(require_staff_session),
    work: HygieneWork = Depends(_get_work),
    attire: HygieneAttire = Depends(_get_attire),
) -> Response:
    """员工照着拍的那张标准图。还没传时 404 + 一句人话（不是一张空白图）。"""
    standard = await attire.current_standard()
    if standard is None:
        raise HTTPException(status_code=404, detail=_error_detail("attire_standard_required"))
    return await _image_response(work, standard["capture_id"], variant=variant, request=request)


@router.post("/staff/attire/submit")
async def staff_submit_attire(
    live: Optional[str] = Form(None),
    file: UploadFile = File(...),
    staff=Depends(require_staff_session),
    attire: HygieneAttire = Depends(_get_attire),
) -> Dict[str, Any]:
    """交一张：必须现场拍（`_live_capture_from_upload` 跟日常那条同一个闸）。"""
    capture = await _live_capture_from_upload(file, live)
    try:
        view = await attire.submit(staff["employee"]["id"], capture)
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    await _hygiene_nudge("attire", "submitted", employee_id=staff["employee"]["id"])
    return {"attire": view}


@router.get("/admin/attire")
async def admin_attire_day(
    date: Optional[str] = None,
    _session_id: str = Depends(require_session),
    attire: HygieneAttire = Depends(_get_attire),
) -> Dict[str, Any]:
    """某一天：谁要拍、各自到哪一步（名单来自排班，休假的与没排到的不在里面）。

    每行带 ``review`` —— 仪容的判据是「只归超级管理员」，与通过/驳回两个口共用
    ``services.hygiene.judge`` 那张规则表。
    """
    day = await attire.admin_day(date)
    for person in day.get("people") or []:
        person["review"] = judge.review(
            judge.ATTIRE,
            SUPER_ACTOR,
            {
                "status": person.get("status"),
                "submitter_id": person.get("employee_id"),
            },
        )
    return day


@router.get("/admin/attire/standard")
async def admin_attire_standard(
    request: Request,
    variant: str = "original",
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
    attire: HygieneAttire = Depends(_get_attire),
) -> Response:
    """当前那张标准图（管理员那一侧看自己传了什么）。

    跟员工那条分开：员工读的是「照这个拍」，管理员读的是「我传的这版对不对」——
    同一张图、两扇门，各自按自己的会话鉴权。
    """
    standard = await attire.current_standard()
    if standard is None:
        raise HTTPException(status_code=404, detail=_error_detail("attire_standard_required"))
    return await _image_response(work, standard["capture_id"], variant=variant, request=request)


@router.get("/admin/attire/{employee_id}/shot")
async def admin_attire_shot(
    employee_id: int,
    request: Request,
    variant: str = "original",
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
    attire: HygieneAttire = Depends(_get_attire),
) -> Response:
    """某人当天交的那张实拍（验收看的就是它）。"""
    capture_id = await attire.pending_capture(employee_id)
    if not capture_id:
        raise HTTPException(status_code=404, detail=_error_detail("attire_not_found"))
    return await _image_response(work, capture_id, variant=variant, request=request)


@router.post("/admin/attire/{employee_id}/accept")
async def admin_attire_accept(
    employee_id: int,
    date: Optional[str] = None,
    _session_id: str = Depends(require_session),
    attire: HygieneAttire = Depends(_get_attire),
) -> Dict[str, Any]:
    # 仪容的判据只有一条：管理层（仪容不进员工的能力开关）。走同一张规则表，
    # 免得「谁能判」在这一项上变成路由自己的一句话。
    judge.require(judge.ATTIRE, SUPER_ACTOR)
    try:
        result = await attire.accept(employee_id, date)
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    await _hygiene_nudge("attire", "accepted", employee_id=employee_id)
    return result


@router.post("/admin/attire/{employee_id}/reject")
async def admin_attire_reject(
    employee_id: int,
    payload: AttireRejectIn,
    date: Optional[str] = None,
    _session_id: str = Depends(require_session),
    attire: HygieneAttire = Depends(_get_attire),
) -> Dict[str, Any]:
    """驳回：原因必填 —— 员工照着这句重拍（跟日常驳回同一条口径）。"""
    judge.require(judge.ATTIRE, SUPER_ACTOR)
    try:
        result = await attire.reject(employee_id, _require_reject_reason(payload.note), date)
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    await _hygiene_nudge("attire", "rejected", employee_id=employee_id)
    return result


@router.post("/admin/attire/standard")
async def admin_set_attire_standard(
    markup: Optional[str] = Form(None),
    file: UploadFile = File(...),
    _session_id: str = Depends(require_session),
    attire: HygieneAttire = Depends(_get_attire),
) -> Dict[str, Any]:
    """传/换标准图。这里**不要求现场拍摄**：它是管理员手里那张样板（跟日常标准图一样）。"""
    capture = await _capture_from_upload(file, markup)
    try:
        standard = await attire.set_standard(capture)
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    await _hygiene_nudge("attire", "standard_updated")
    return {"standard": standard}


@router.get("/staff/daily-catalog")
async def staff_daily_catalog(
    staff=Depends(require_staff_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    return {"zones": await work.list_staff_daily_items(_staff_actor(staff["employee"]))}


@router.get("/staff/items/{item_id}/standard")
async def staff_current_standard_image(
    item_id: int,
    request: Request,
    variant: str = "original",
    staff=Depends(require_staff_session),
    work: HygieneWork = Depends(_get_work),
) -> Response:
    try:
        await work.require_daily_item_access(_staff_actor(staff["employee"]), item_id)
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    return await _standard_image_response(work, item_id, variant, request)


@router.get("/staff/daily-work")
async def staff_daily_work(
    review: Optional[str] = Query(None),
    staff=Depends(require_staff_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    """员工端的日常检查。``?review=1`` 是**待我验收**那一档（员工账号上的「管理员」用）。

    他的验收权是全店的，但默认队列锁在他自己的区与班次里 —— 今天别的区有人交了他也
    看不到。这一档不另开端点：同一张表的形状、同一套渲染，只是范围与过滤不同，
    两条判据（有权限 / 不能是自己交的）都在服务层的 `list_daily_work` 里。
    """
    pending_review_only = str(review or "").lower() in ("1", "true", "yes")
    # 和 `staff_list_fix` 同一个坑：`list_daily_work` 会抛 `HygieneWorkError`（`?review=1`
    # 时普通员工撞的就是 `forbidden`），不过一遍 `_work_http_error` 就是 500 而不是 403。
    try:
        payload: Dict[str, Any] = {
            "items": await work.list_daily_work(
                _staff_actor(staff["employee"]), pending_review_only=pending_review_only
            )
        }
        if pending_review_only:
            # 隔夜验收（2026-10-18）：与 `/admin/daily-queue` 同一块口径。员工账号上的
            # 「管理员」补验昨晚的照片，得先看得见它 —— `items` 仍只回今天待验收
            # （形状不变），过去营业日里还没验的单独给 `pending_past`。
            today = work.business_date()
            payload["pending_past"] = [
                row
                for row in await work.list_pending_daily(
                    _staff_actor(staff["employee"]),
                    days=DAILY_BACKFILL_DAYS + 1,
                    pending_review_only=True,
                )
                if row.get("business_date") != today
            ]
        return payload
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc


@router.post("/staff/daily/{item_id}/submit")
@idempotent_write(identity="staff")
async def staff_submit_daily(
    item_id: int,
    request: Request,
    live: Optional[str] = Form(None),
    shift: Optional[str] = Form(None),
    file: UploadFile = File(...),
    staff=Depends(require_staff_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    capture = await _live_capture_from_upload(file, live)
    try:
        submitted = await work.submit_daily(
            _staff_actor(staff["employee"]),
            item_id,
            capture,
            shift=shift,
        )
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    await _hygiene_nudge("daily", "submitted", item_id=item_id)
    await _hygiene_nudge("boards", "changed")
    return submitted


@router.post("/staff/daily/{item_id}/accept")
async def staff_accept_daily(
    item_id: int,
    body: ShiftIn,
    staff=Depends(require_staff_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    try:
        accepted = await work.accept_daily(
            _staff_actor(staff["employee"]),
            item_id,
            body.shift,
            # 隔夜补验：与 admin 入口同一口径（不传就是今天）。收下不传的话，补验请求
            # 会被静默忽略 —— 若同一项今天也有一张待验收，验掉的会是**今天**那张。
            business_date=_optional_business_date(body.business_date),
        )
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    await _hygiene_nudge("daily", "accepted", item_id=item_id)
    await _hygiene_nudge("boards", "changed")
    return accepted


@router.post("/staff/daily/{item_id}/reject")
async def staff_reject_daily(
    item_id: int,
    body: ShiftIn,
    staff=Depends(require_staff_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    try:
        rejected = await work.reject_daily(
            _staff_actor(staff["employee"]),
            item_id,
            body.shift,
            reason=_require_reject_reason(body.reason),
            # 同上：补验（驳回）也要落到请求指定的营业日，而不是今天的实例。
            business_date=_optional_business_date(body.business_date),
        )
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    await _hygiene_nudge("daily", "rejected", item_id=item_id)
    await _hygiene_nudge("boards", "changed")
    return rejected


@router.get("/staff/daily/{item_id}/capture")
async def staff_daily_capture(
    item_id: int,
    shift: str,
    request: Request,
    variant: str = "original",
    staff=Depends(require_staff_session),
    work: HygieneWork = Depends(_get_work),
) -> Response:
    return await _daily_capture_response(
        work,
        item_id,
        shift,
        _staff_actor(staff["employee"]),
        variant,
        request,
    )


@router.get("/staff/daily/{item_id}/frozen-standard")
async def staff_daily_frozen_standard(
    item_id: int,
    shift: str,
    request: Request,
    variant: str = "original",
    staff=Depends(require_staff_session),
    work: HygieneWork = Depends(_get_work),
) -> Response:
    return await _frozen_standard_response(
        work,
        item_id,
        shift,
        _staff_actor(staff["employee"]),
        variant,
        request,
    )


@router.get("/staff/daily/{item_id}/review")
async def staff_daily_review(
    item_id: int,
    shift: str,
    staff=Depends(require_staff_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    try:
        return await work.get_daily_review(
            item_id,
            shift,
            actor=_staff_actor(staff["employee"]),
        )
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc


@router.get("/today")
async def hygiene_day_payload(
    _session_id: str = Depends(require_session),
) -> Dict[str, Any]:
    """页面默认要用的「今天」：卫生的一天（00:00 切）。

    前端不再自己算今天（ADR 0125「没做的事」）：日界只有服务端一处，浏览器只负责把
    返回的日期填进默认值。`day_end` 是当天结束的那一刻，前端拿它判断缓存是否过期，
    时区规则因此也不回到浏览器。字段与 `services.hygiene.day.payload` 同一个来源。
    """
    return hygiene_day.payload()


@router.get("/admin/daily-queue")
async def admin_daily_queue(
    date: Optional[str] = None,
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
    accounts: EmployeeAccounts = Depends(_get_accounts),
) -> Dict[str, Any]:
    """某个营业日的日常检查（超管首页也读这一条）。

    不带日期时与验收动线一致：`items` 只回「今天待验收」（字段名与形状不变），
    另给 `pending_past` —— 过去 ``DAILY_BACKFILL_DAYS`` 天里还没验收的行，每行带
    `business_date`，按日期倒序（今天在前）。隔夜交的照片早上还能验，靠的就是这一块。
    带日期是历史回看（ADR-0088）：回当天全部检查项与状态，让管理员看见漏拍与已通过的，
    那边只能看、不能验收。

    另带一块 `health_cert_due`（2026-10-07，首页第四格「健康证到期」用）：未停用、
    健康证**临期或已过期**的人。它是「现在」的事，与查的是哪一天无关，所以两个分支
    都按同一个口径算 —— 判据来自公共层 `health_cert_status`，与花名册行上的标签同源。
    """
    today = work.business_date()
    due = await accounts.list_health_cert_due()
    health_cert_due = {"count": len(due), "items": due}
    if date is None or not str(date).strip():
        items = await work.list_daily_work(SUPER_ACTOR)
        # 隔夜验收（2026-10-18）：`items` 保持原样（只回今天待验收），过去营业日里
        # 还没验的单独给一块 `pending_past`，每行带 `business_date`，按日期倒序。
        # 首页与现有前端读 `items` 不受影响；要不要展示由前端决定。
        pending_past = [
            row
            for row in await work.list_pending_daily(
                SUPER_ACTOR, days=DAILY_BACKFILL_DAYS + 1
            )
            if row.get("business_date") != today
        ]
        return {
            "date": today,
            "is_today": True,
            "items": [row for row in items if row.get("status") == "待验收"],
            "pending_past": pending_past,
            "health_cert_due": health_cert_due,
        }
    target = _clean_business_date(date)
    items = await work.list_daily_work(SUPER_ACTOR, target)
    return {
        "date": target,
        "is_today": target == today,
        "items": items,
        "health_cert_due": health_cert_due,
    }


@router.post("/admin/daily/{item_id}/accept")
async def admin_accept_daily(
    item_id: int,
    body: ShiftIn,
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    try:
        accepted = await work.accept_daily(
            SUPER_ACTOR,
            item_id,
            body.shift,
            business_date=_optional_business_date(body.business_date),
        )
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    await _hygiene_nudge("daily", "accepted", item_id=item_id)
    await _hygiene_nudge("boards", "changed")
    return accepted


@router.post("/admin/daily/{item_id}/undo-accept")
async def admin_undo_accept_daily(
    item_id: int,
    body: ShiftIn,
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    """撤销一次日常验收（2026-10-18）：状态回到「待验收」，可再验一次。

    只改站内状态与看板上的「一次通过」事件；**不撤回企微分享**（已入队/已发送）。
    """
    try:
        restored = await work.undo_accept_daily(
            SUPER_ACTOR,
            item_id,
            body.shift,
            business_date=_optional_business_date(body.business_date),
        )
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    # 撤销也要让别的端刷新：日常页要变回「待验收」，看板/首页的计数也跟着少一条。
    await _hygiene_nudge("daily", "accepted", item_id=item_id)
    await _hygiene_nudge("boards", "changed")
    return restored


@router.post("/admin/daily/{item_id}/reject")
async def admin_reject_daily(
    item_id: int,
    body: ShiftIn,
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    try:
        rejected = await work.reject_daily(
            SUPER_ACTOR,
            item_id,
            body.shift,
            reason=_require_reject_reason(body.reason),
            business_date=_optional_business_date(body.business_date),
        )
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    await _hygiene_nudge("daily", "rejected", item_id=item_id)
    await _hygiene_nudge("boards", "changed")
    return rejected


@router.get("/admin/daily/{item_id}/capture")
async def admin_daily_capture(
    item_id: int,
    shift: str,
    request: Request,
    variant: str = "original",
    date: Optional[str] = None,
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Response:
    return await _daily_capture_response(
        work,
        item_id,
        shift,
        SUPER_ACTOR,
        variant,
        request,
        business_date=_optional_business_date(date),
    )


@router.get("/admin/daily/{item_id}/frozen-standard")
async def admin_daily_frozen_standard(
    item_id: int,
    shift: str,
    request: Request,
    variant: str = "original",
    date: Optional[str] = None,
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Response:
    return await _frozen_standard_response(
        work,
        item_id,
        shift,
        SUPER_ACTOR,
        variant,
        request,
        business_date=_optional_business_date(date),
    )


@router.get("/admin/daily/{item_id}/review")
async def admin_daily_review(
    item_id: int,
    shift: str,
    date: Optional[str] = None,
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    try:
        return await work.get_daily_review(
            item_id,
            shift,
            actor=SUPER_ACTOR,
            business_date=_optional_business_date(date),
        )
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc


async def _deep_clean_shot_response(
    work: HygieneWork,
    item_id: int,
    which: str,
    variant: str = "original",
    request: Optional[Request] = None,
) -> Response:
    try:
        review = await work.get_deep_clean_review(item_id)
        capture_id = review["before_capture_id"] if which == "before" else review["after_capture_id"]
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    return await _image_response(
        work,
        capture_id,
        variant=variant,
        request=request,
    )


@router.get("/staff/deep-clean")
async def staff_deep_clean_work(
    staff=Depends(require_staff_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    return await work.list_deep_clean_work(_staff_actor(staff["employee"]))


@router.post("/staff/deep-clean/{item_id}/submit")
async def staff_submit_deep_clean(
    item_id: int,
    live: Optional[str] = Form(None),
    before: UploadFile = File(...),
    after: UploadFile = File(...),
    staff=Depends(require_staff_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    before_capture = await _live_capture_from_upload(before, live)
    after_capture = await _live_capture_from_upload(after, live)
    try:
        submitted = await work.submit_deep_clean_pair(
            _staff_actor(staff["employee"]),
            item_id,
            before_capture,
            after_capture,
        )
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    await _hygiene_nudge("deep", "submitted", item_id=item_id)
    return submitted


@router.post("/staff/deep-clean/{item_id}/accept")
async def staff_accept_deep_clean(
    item_id: int,
    staff=Depends(require_staff_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    try:
        accepted = await work.accept_deep_clean_pair(
            _staff_actor(staff["employee"]), item_id
        )
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    await _hygiene_nudge("deep", "accepted", item_id=item_id)
    return accepted


@router.post("/staff/deep-clean/{item_id}/reject")
async def staff_reject_deep_clean(
    item_id: int,
    body: Optional[RejectIn] = None,
    staff=Depends(require_staff_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    try:
        rejected = await work.reject_deep_clean_pair(
            _staff_actor(staff["employee"]),
            item_id,
            reason=_require_reject_reason(body.reason if body else None),
        )
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    await _hygiene_nudge("deep", "rejected", item_id=item_id)
    return rejected


@router.get("/staff/deep-clean/{item_id}/review")
async def staff_deep_clean_review(
    item_id: int,
    staff=Depends(require_staff_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    try:
        return await work.get_deep_clean_review(
            item_id, actor=_staff_actor(staff["employee"])
        )
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc


@router.get("/staff/deep-clean/{item_id}/before")
async def staff_deep_clean_before(
    item_id: int,
    request: Request,
    variant: str = "original",
    _staff=Depends(require_staff_session),
    work: HygieneWork = Depends(_get_work),
) -> Response:
    return await _deep_clean_shot_response(work, item_id, "before", variant, request)


@router.get("/staff/deep-clean/{item_id}/after")
async def staff_deep_clean_after(
    item_id: int,
    request: Request,
    variant: str = "original",
    _staff=Depends(require_staff_session),
    work: HygieneWork = Depends(_get_work),
) -> Response:
    return await _deep_clean_shot_response(work, item_id, "after", variant, request)


@router.get("/admin/deep-clean/items")
async def admin_list_deep_clean_items(
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    return {"items": await work.list_deep_clean_items()}


@router.post("/admin/deep-clean/items")
async def admin_add_deep_clean_item(
    body: DeepCleanItemIn,
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    try:
        item = await work.add_deep_clean_item(SUPER_ACTOR, body.weekday, body.name)
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    await _hygiene_nudge("deep", "configured", weekday=body.weekday)
    return {"item": item}


@router.delete("/admin/deep-clean/items/{item_id}")
async def admin_remove_deep_clean_item(
    item_id: int,
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    item = await _delete_or_conflict(
        work.remove_deep_clean_item(SUPER_ACTOR, item_id),
        "该专项卫生项还有关联数据没清干净，暂时不能删",
    )
    await _hygiene_nudge("deep", "configured", weekday=item["weekday"])
    return item


@router.get("/admin/deep-clean/clock")
async def admin_get_deep_clean_clock(
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    return await work.get_deep_clean_overdue_clock()


@router.patch("/admin/deep-clean/clock")
async def admin_set_deep_clean_clock(
    body: DeepCleanClockIn,
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    try:
        clock = await work.set_deep_clean_overdue_clock(SUPER_ACTOR, body.hhmm)
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    await _hygiene_nudge("settings", "updated")
    return clock


@router.get("/admin/deep-clean/calendar")
async def admin_deep_clean_calendar(
    from_date: str,
    to_date: str,
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    return {"days": await work.list_deep_clean_calendar(from_date, to_date)}


@router.get("/admin/deep-clean/queue")
async def admin_deep_clean_queue(
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    listed = await work.list_deep_clean_work(SUPER_ACTOR)
    pending = [row for row in listed["items"] if row["status"] == "待验收"]
    return {"items": pending, "status": listed["status"]}


@router.post("/admin/deep-clean/{item_id}/accept")
async def admin_accept_deep_clean(
    item_id: int,
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    try:
        accepted = await work.accept_deep_clean_pair(SUPER_ACTOR, item_id)
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    await _hygiene_nudge("deep", "accepted", item_id=item_id)
    return accepted


@router.post("/admin/deep-clean/{item_id}/reject")
async def admin_reject_deep_clean(
    item_id: int,
    body: Optional[RejectIn] = None,
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    try:
        rejected = await work.reject_deep_clean_pair(
            SUPER_ACTOR, item_id, reason=_require_reject_reason(body.reason if body else None)
        )
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    await _hygiene_nudge("deep", "rejected", item_id=item_id)
    return rejected


@router.get("/admin/deep-clean/{item_id}/review")
async def admin_deep_clean_review(
    item_id: int,
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    try:
        return await work.get_deep_clean_review(item_id, actor=SUPER_ACTOR)
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc


@router.get("/admin/deep-clean/{item_id}/before")
async def admin_deep_clean_before(
    item_id: int,
    request: Request,
    variant: str = "original",
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Response:
    return await _deep_clean_shot_response(work, item_id, "before", variant, request)


@router.get("/admin/deep-clean/{item_id}/after")
async def admin_deep_clean_after(
    item_id: int,
    request: Request,
    variant: str = "original",
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Response:
    return await _deep_clean_shot_response(work, item_id, "after", variant, request)


def _parse_duration_hours(raw: Optional[str]) -> timedelta:
    try:
        hours = float((raw or "").strip())
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=_ERROR_DETAILS["invalid_duration"]) from exc
    if hours <= 0:
        raise HTTPException(status_code=400, detail=_ERROR_DETAILS["invalid_duration"])
    return timedelta(hours=hours)


async def _open_fix_from_form(
    actor: dict,
    zone_id: int,
    ticket_type: str,
    body_text: str,
    duration_hours: Optional[str],
    live: Optional[str],
    file: UploadFile,
    markup: Optional[str],
    work: HygieneWork,
) -> Dict[str, Any]:
    capture = await _live_capture_from_upload(file, live)
    capture["markup"] = _parse_markup_field(markup)
    try:
        result = await work.open_fix(
            actor,
            zone_id,
            ticket_type,
            body_text,
            _parse_duration_hours(duration_hours),
            capture,
        )
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    await _hygiene_nudge(
        "fix",
        "opened",
        ticket_id=result["id"],
        zone_id=result["zone_id"],
    )
    return result


async def _fix_shot_response(
    work: HygieneWork,
    ticket_id: int,
    which: str,
    actor: Dict[str, Any],
    variant: str = "original",
    request: Optional[Request] = None,
) -> Response:
    try:
        ticket = await work.get_fix_ticket(ticket_id, actor=actor)
        if which == "original":
            capture_id = ticket["capture_id"]
        else:
            capture_id = ticket.get("reshoot_capture_id")
            if not capture_id:
                raise HygieneWorkError("not_pending", "not_pending")
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    return await _image_response(
        work,
        capture_id,
        variant=variant,
        request=request,
    )


@router.get("/staff/fix")
async def staff_list_fix(
    staff=Depends(require_staff_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    # 这一条曾经是全组**唯一**把业务异常漏成 500 的接口：`list_fix_tickets` 在没有工作区时
    # 抛 `zone_required`（今天没排班、或还没选工作区的员工必中，新入职的最容易撞），而这里
    # 直接返回、没过 `_work_http_error` —— 前端拿到「服务器内部错误」，整改单列表整块加载
    # 不出来，还把失败笼统报成"无法加载卫生待办"。文案早就备在 `_ERROR_DETAILS` 里
    # （`zone_required` → 「请先选择今天的卫生工作区」），翻一下就是 400 + 那句话。
    try:
        return {"items": await work.list_fix_tickets(_staff_actor(staff["employee"]))}
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc


@router.post("/staff/fix")
async def staff_open_fix(
    zone_id: int = Form(...),
    ticket_type: str = Form(...),
    body_text: str = Form(...),
    duration_hours: Optional[str] = Form(None),
    live: Optional[str] = Form(None),
    markup: Optional[str] = Form(None),
    file: UploadFile = File(...),
    staff=Depends(require_staff_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    return await _open_fix_from_form(
        _staff_actor(staff["employee"]),
        zone_id,
        ticket_type,
        body_text,
        duration_hours,
        live,
        file,
        markup,
        work,
    )


@router.get("/staff/fix/{ticket_id}")
async def staff_get_fix(
    ticket_id: int,
    staff=Depends(require_staff_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    try:
        return await work.get_fix_ticket(
            ticket_id,
            actor=_staff_actor(staff["employee"]),
        )
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc


@router.post("/staff/fix/{ticket_id}/reshoot")
async def staff_reshoot_fix(
    ticket_id: int,
    live: Optional[str] = Form(None),
    file: UploadFile = File(...),
    staff=Depends(require_staff_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    capture = await _live_capture_from_upload(file, live)
    try:
        reshoot = await work.reshoot_fix(
            _staff_actor(staff["employee"]), ticket_id, capture
        )
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    await _hygiene_nudge("fix", "reshot", ticket_id=ticket_id)
    return reshoot


@router.post("/staff/fix/{ticket_id}/accept")
async def staff_accept_fix(
    ticket_id: int,
    staff=Depends(require_staff_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    try:
        accepted = await work.accept_fix(_staff_actor(staff["employee"]), ticket_id)
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    await _hygiene_nudge("fix", "accepted", ticket_id=ticket_id)
    return accepted


@router.post("/staff/fix/{ticket_id}/reject")
async def staff_reject_fix(
    ticket_id: int,
    body: Optional[RejectIn] = None,
    staff=Depends(require_staff_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    try:
        rejected = await work.reject_fix(
            _staff_actor(staff["employee"]), ticket_id, reason=_require_reject_reason(body.reason if body else None)
        )
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    await _hygiene_nudge("fix", "rejected", ticket_id=ticket_id)
    return rejected


@router.get("/staff/fix/{ticket_id}/original")
async def staff_fix_original(
    ticket_id: int,
    request: Request,
    variant: str = "original",
    staff=Depends(require_staff_session),
    work: HygieneWork = Depends(_get_work),
) -> Response:
    return await _fix_shot_response(
        work,
        ticket_id,
        "original",
        _staff_actor(staff["employee"]),
        variant,
        request,
    )


@router.get("/staff/fix/{ticket_id}/reshoot")
async def staff_fix_reshoot_image(
    ticket_id: int,
    request: Request,
    variant: str = "original",
    staff=Depends(require_staff_session),
    work: HygieneWork = Depends(_get_work),
) -> Response:
    return await _fix_shot_response(
        work,
        ticket_id,
        "reshoot",
        _staff_actor(staff["employee"]),
        variant,
        request,
    )


@router.get("/admin/fix")
async def admin_list_fix(
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    return {"items": await work.list_fix_tickets(SUPER_ACTOR)}


@router.post("/admin/fix")
async def admin_open_fix(
    zone_id: int = Form(...),
    ticket_type: str = Form(...),
    body_text: str = Form(...),
    duration_hours: Optional[str] = Form(None),
    live: Optional[str] = Form(None),
    markup: Optional[str] = Form(None),
    file: UploadFile = File(...),
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    return await _open_fix_from_form(
        SUPER_ACTOR,
        zone_id,
        ticket_type,
        body_text,
        duration_hours,
        live,
        file,
        markup,
        work,
    )


@router.get("/admin/fix/{ticket_id}")
async def admin_get_fix(
    ticket_id: int,
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    try:
        return await work.get_fix_ticket(ticket_id, actor=SUPER_ACTOR)
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc


@router.post("/admin/fix/{ticket_id}/accept")
async def admin_accept_fix(
    ticket_id: int,
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    try:
        accepted = await work.accept_fix(SUPER_ACTOR, ticket_id)
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    await _hygiene_nudge("fix", "accepted", ticket_id=ticket_id)
    return accepted


@router.post("/admin/fix/{ticket_id}/reject")
async def admin_reject_fix(
    ticket_id: int,
    body: Optional[RejectIn] = None,
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    try:
        rejected = await work.reject_fix(
            SUPER_ACTOR, ticket_id, reason=_require_reject_reason(body.reason if body else None)
        )
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    await _hygiene_nudge("fix", "rejected", ticket_id=ticket_id)
    return rejected


@router.delete("/admin/fix/{ticket_id}")
async def admin_delete_fix(
    ticket_id: int,
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    try:
        ticket = await work.delete_fix_ticket(SUPER_ACTOR, ticket_id)
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    await _hygiene_nudge("fix", "deleted", ticket_id=ticket_id)
    return {"ticket": ticket}


@router.get("/admin/fix/{ticket_id}/original")
async def admin_fix_original(
    ticket_id: int,
    request: Request,
    variant: str = "original",
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Response:
    return await _fix_shot_response(
        work,
        ticket_id,
        "original",
        SUPER_ACTOR,
        variant,
        request,
    )


@router.get("/admin/fix/{ticket_id}/reshoot")
async def admin_fix_reshoot_image(
    ticket_id: int,
    request: Request,
    variant: str = "original",
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Response:
    return await _fix_shot_response(
        work,
        ticket_id,
        "reshoot",
        SUPER_ACTOR,
        variant,
        request,
    )


def _teaching_source(body: TeachingMarkIn) -> dict:
    source = {"kind": body.kind, "item_id": body.item_id}
    if body.shift:
        source["shift"] = body.shift
    return source


async def _teaching_shot_response(
    work: HygieneWork,
    example_id: int,
    which: str,
    variant: str = "original",
    request: Optional[Request] = None,
) -> Response:
    try:
        example = await work.get_teaching(example_id)
        key = "left" if which == "left" else "right"
        capture_id = example[f"{key}_capture_id"]
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    return await _image_response(
        work,
        capture_id,
        variant=variant,
        request=request,
    )


@router.get("/staff/teaching")
async def staff_list_teaching(
    _staff=Depends(require_staff_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    return {"items": await work.list_teaching()}


@router.get("/staff/teaching/{example_id}")
async def staff_get_teaching(
    example_id: int,
    _staff=Depends(require_staff_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    try:
        return await work.get_teaching(example_id)
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc


@router.get("/staff/teaching/{example_id}/left")
async def staff_teaching_left(
    example_id: int,
    request: Request,
    variant: str = "original",
    _staff=Depends(require_staff_session),
    work: HygieneWork = Depends(_get_work),
) -> Response:
    return await _teaching_shot_response(work, example_id, "left", variant, request)


@router.get("/staff/teaching/{example_id}/right")
async def staff_teaching_right(
    example_id: int,
    request: Request,
    variant: str = "original",
    _staff=Depends(require_staff_session),
    work: HygieneWork = Depends(_get_work),
) -> Response:
    return await _teaching_shot_response(work, example_id, "right", variant, request)


@router.get("/admin/teaching")
async def admin_list_teaching(
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    return {"items": await work.list_teaching()}


@router.post("/admin/teaching")
async def admin_mark_teaching(
    body: TeachingMarkIn,
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    try:
        example = await work.mark_teaching(SUPER_ACTOR, _teaching_source(body))
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    await _hygiene_nudge("teaching", "marked", example_id=example["id"])
    return {"example": example}


@router.get("/admin/teaching/{example_id}")
async def admin_get_teaching(
    example_id: int,
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    try:
        return await work.get_teaching(example_id)
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc


@router.get("/admin/teaching/{example_id}/left")
async def admin_teaching_left(
    example_id: int,
    request: Request,
    variant: str = "original",
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Response:
    return await _teaching_shot_response(work, example_id, "left", variant, request)


@router.get("/admin/teaching/{example_id}/right")
async def admin_teaching_right(
    example_id: int,
    request: Request,
    variant: str = "original",
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Response:
    return await _teaching_shot_response(work, example_id, "right", variant, request)


# ---- 数据与照片（ADR-0087）--------------------------------------------------
#
# 浏览 / 导出 / 删除三类操作在这里收口。删除是硬删除且不可逆：前端必须二次确认，
# 服务端只负责挡住越权与非法输入。查询与打包在 services/hygiene/archive.py，
# 删除在 HygieneWork（写路径唯一）。

# 一次能导出多少张照片。原图 1-2MB 起，几千张就是几个 GB——门店机器磁盘经不起
# 「手一滑导出全部」，超了让用户缩小区间重来。
ARCHIVE_EXPORT_MAX_PHOTOS = 2000

# 删除后要通知哪些资源。员工端待办会因删日常提交而变化，其余只是管理端自己刷新。
_ARCHIVE_NUDGE_RESOURCES = {
    KIND_DAILY: "daily",
    KIND_DEEP: "deep",
    KIND_FIX_RESHOOT: "fix",
    KIND_TEACHING: "teaching",
    KIND_STANDARD: "zones",
}


class ArchivePurgeIn(BaseModel):
    kinds: list[str] = Field(default_factory=list)
    date_from: Optional[str] = None
    date_to: Optional[str] = None


def _get_archive():
    from main import hygiene_archive

    if hygiene_archive is None:
        raise HTTPException(status_code=500, detail="卫生数据视图未初始化")
    return hygiene_archive


def _archive_http_error(exc: ArchiveQueryError) -> HTTPException:
    status = 404 if exc.code in ("capture_unknown", "capture_missing") else 400
    return HTTPException(status_code=status, detail=_error_detail(exc.code))


def _archive_kinds(raw: Optional[str]) -> Optional[list]:
    """`kinds=daily,deep` → ['daily', 'deep']；空串当没选（等于全部）。"""
    if raw is None:
        return None
    values = [item.strip() for item in str(raw).split(",") if item.strip()]
    return values or None


async def _notify_archive_change(kinds) -> None:
    for resource in dict.fromkeys(
        _ARCHIVE_NUDGE_RESOURCES.get(str(kind), "daily") for kind in kinds
    ):
        await _hygiene_nudge(resource, "deleted")


@router.get("/admin/data/records")
async def admin_data_records(
    kinds: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    zone_id: Optional[int] = None,
    page: int = 1,
    page_size: int = 24,
    _session_id: str = Depends(require_session),
    archive=Depends(_get_archive),
) -> Dict[str, Any]:
    try:
        return await archive.list_records(
            kinds=_archive_kinds(kinds),
            date_from=date_from,
            date_to=date_to,
            zone_id=zone_id,
            page=page,
            page_size=page_size,
        )
    except ArchiveQueryError as exc:
        raise _archive_http_error(exc) from exc


@router.get("/admin/data/storage")
async def admin_data_storage(
    _session_id: str = Depends(require_session),
    archive=Depends(_get_archive),
) -> Dict[str, Any]:
    return await archive.storage_summary()


@router.get("/admin/data/photo/{capture_id}")
async def admin_data_photo(
    capture_id: str,
    variant: str = Query("original", pattern="^(original|thumb|preview)$"),
    _session_id: str = Depends(require_session),
    archive=Depends(_get_archive),
) -> Response:
    try:
        view = await archive.photo_path(capture_id, variant)
    except ArchiveQueryError as exc:
        raise _archive_http_error(exc) from exc
    headers = {
        "Cache-Control": "no-store",
        "Content-Encoding": "identity",
        # 与其它取图接口同口径：类型由内容裁决，禁止浏览器再嗅探。
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": 'inline; filename="capture.jpg"',
    }
    return FileResponse(
        path=view["path"],
        media_type=view["content_type"],
        headers=headers,
    )


async def _build_archive_export(
    handle: JobHandle, archive, filters: dict, *, today: bool = False
) -> JobResult:
    """打包记录 CSV + 照片。进度交给注册表，前端轮询。"""
    records = await archive.iter_records(**filters)
    total_photos = sum(len(record["photos"]) for record in records)
    if not records:
        raise ExportJobFailed(_error_detail("export_empty"))
    if total_photos > ARCHIVE_EXPORT_MAX_PHOTOS:
        raise ExportJobFailed(
            f"这个范围有 {total_photos} 张照片，超过一次导出的上限 "
            f"{ARCHIVE_EXPORT_MAX_PHOTOS} 张，请缩小日期范围或类型"
        )
    handle.progress(done=0, total=total_photos, stage="collecting")
    entries = []
    for record in records:
        photos = []
        for photo in record["photos"]:
            try:
                view = await archive.photo_path(photo["capture_id"], "original")
                photos.append({**photo, "path": view["path"]})
            except ArchiveQueryError:
                # 文件已经没了就让它在 CSV 里留个名，别让整包导出失败。
                photos.append({**photo, "path": None})
        entries.append({"record": record, "photos": photos})
    archive_path = Path(handle.workdir) / "data.zip"

    def report(done: int, total: int) -> None:
        handle.progress(done=done, total=total, stage="packing")

    written, skipped = await asyncio.to_thread(
        write_ledger_zip, entries, archive_path, report
    )
    stamp = datetime.now(CHINA_TZ).strftime("%Y%m%d")
    size_bytes = archive_path.stat().st_size
    logger.info(
        "📦 [审计] 导出卫生数据 %s 条 / %s 张照片（跳过 %s 张，%.1f MB）",
        len(records),
        written,
        skipped,
        size_bytes / 1024 / 1024,
    )
    return JobResult(
        artifact=archive_path,
        filename=(
            f"今天的卫生照片-{stamp}.zip" if today else f"卫生数据-{stamp}.zip"
        ),
        extra={"count": written, "skipped": skipped, "records": len(records)},
    )


@router.post("/admin/data/export/jobs")
async def start_archive_export(
    kinds: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    zone_id: Optional[int] = None,
    scope: Optional[str] = None,
    _session_id: str = Depends(require_session),
    archive=Depends(_get_archive),
) -> Dict[str, Any]:
    # `scope=today`：一键保存**今天**的照片。「今天」由**服务端**算，而且与页面、
    # 存档列上的日期是同一把尺子（卫生的一天，00:00 切，见 services/hygiene/day.py）——
    # 让前端算的话，凌晨那一段「今天」会差一天；不传 kinds 就是全部类型（含仪容仪表）。
    if scope:
        if scope != "today":
            raise HTTPException(status_code=400, detail=_error_detail("bad_scope"))
        date_from = date_to = hygiene_day.today()
    filters = {
        "kinds": _archive_kinds(kinds),
        "date_from": date_from,
        "date_to": date_to,
        "zone_id": zone_id,
    }
    try:
        # 先校验区间，别让任务起来才失败——前端在轮询里看到 400 更慢。
        parse_archive_range(date_from, date_to)
    except ArchiveQueryError as exc:
        raise _archive_http_error(exc) from exc

    async def build(handle: JobHandle) -> JobResult:
        return await _build_archive_export(
            handle, archive, filters, today=(scope == "today")
        )

    try:
        job_id = export_jobs.start(KIND_ARCHIVE, build, max_running=1)
    except ExportJobError as exc:
        raise _export_job_http_error(exc) from exc
    return {"job_id": job_id, "state": "running"}


@router.get("/admin/data/export/jobs/{job_id}")
async def read_archive_export(
    job_id: str,
    _session_id: str = Depends(require_session),
) -> Dict[str, Any]:
    try:
        snapshot = export_jobs.state(job_id)
    except ExportJobError as exc:
        raise _export_job_http_error(exc) from exc
    return {
        "state": snapshot["state"],
        "done": snapshot["done"],
        "total": snapshot["total"],
        "error": snapshot["error"],
        "count": snapshot.get("count"),
        "skipped": snapshot.get("skipped"),
        "records": snapshot.get("records"),
        "bytes": snapshot.get("bytes"),
        # 前端拿它当下载的兜底名（正常情况下后端 Content-Disposition 已经定了名）。
        "filename": snapshot.get("filename"),
    }


@router.get("/admin/data/export/jobs/{job_id}/download")
async def download_archive_export(
    job_id: str,
    _session_id: str = Depends(require_session),
) -> Response:
    try:
        snapshot = export_jobs.state(job_id)
        path = export_jobs.path(job_id)
    except ExportJobError as exc:
        raise _export_job_http_error(exc) from exc
    filename = snapshot.get("filename") or "hygiene-data.zip"
    return FileResponse(
        path,
        media_type="application/zip",
        headers={
            "Content-Disposition": (
                'attachment; filename="hygiene-data.zip"; '
                f"filename*=UTF-8''{quote(filename)}"
            ),
            "X-Hygiene-Export-Count": str(snapshot.get("count") or 0),
        },
    )


@router.delete("/admin/data/records/{kind}/{record_id}")
async def admin_delete_data_record(
    kind: str,
    record_id: int,
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    try:
        result = await work.delete_archive_record(SUPER_ACTOR, kind, record_id)
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    await _notify_archive_change([kind])
    return result


@router.post("/admin/data/purge")
async def admin_purge_data(
    body: ArchivePurgeIn,
    _session_id: str = Depends(require_session),
    work: HygieneWork = Depends(_get_work),
) -> Dict[str, Any]:
    try:
        result = await work.purge_archive_records(
            SUPER_ACTOR, body.kinds, body.date_from, body.date_to
        )
    except HygieneWorkError as exc:
        raise _work_http_error(exc) from exc
    except ArchiveQueryError as exc:
        raise _archive_http_error(exc) from exc
    await _notify_archive_change([item["kind"] for item in result["kinds"]])
    return result
