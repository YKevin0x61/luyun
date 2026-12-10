#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""员工身份：花名册、手机号+密码登录、批准、停用/启用、职位、会话。

这是**公共层**：卫生和排班都从这里取「这个人是谁」，但两边都不认识对方的业务。
「他今天上哪个班、在哪个区」不属于这里——业务层覆写 ``_roster_extras`` /
``_session_extras`` 自己补。

Does not know 日常检查 / 专项卫生 / 整改单，也不知道排班。

表名仍是 ``hygiene_employees`` / ``hygiene_staff_sessions``：这次只搬代码、不搬表，
所以现场一个迁移都不用跑。改名的事等以后有理由再说。
"""

from __future__ import annotations

import logging
import hashlib
import re
import secrets
from datetime import date, datetime, timedelta
from typing import Any, Callable, Optional

from config import settings
from database import CHINA_TZ
# 写口只有一份实现；这个名字继续从这里转出（services/identity/__init__.py 与
# 各域 service 都还按老位置导入）。
from db_core.errors import is_integrity_violation
from db_core.write_gate import serialized_write
from services.identity.capabilities import dump_caps, is_manager, parse_caps
from services.identity.profile import (
    HEALTH_CERT_STATE_NONE,
    ProfileError,
    birthday_from_id_card,
    birthday_in_year,
    health_cert_status,
    normalize_base_salary,
    normalize_date,
    normalize_health_cert_date,
    normalize_id_card,
    normalize_seniority_bonus,
    profile_incomplete,
    seniority_base_month,
    seniority_due_month,
    seniority_next_adjust_month,
    seniority_should_be,
)
from services.identity.ranks import DEFAULT_RANK_LABEL
from services import password_hash

logger = logging.getLogger(__name__)

PERMISSION_STAFF = "普通员工"
PERMISSION_ADMIN = "管理员"
ALLOWED_PERMISSIONS = frozenset({PERMISSION_STAFF, PERMISSION_ADMIN})
FORBIDDEN_SUPER_PERMISSION = "超级管理员"

# Mainland China mobile: 11 digits, 1[3-9]...
_PHONE_RE = re.compile(r"^1[3-9]\d{9}$")

# sha256 十六进制摘要的形状。用来识别「这一行还是明文 cookie」。
_SESSION_HASH_RE = re.compile(r"^[0-9a-f]{64}$")

# last_seen_at 的刷新节流：员工端每 30s 轮询一次，不节流的话每次请求都要写库。
# 5 分钟的粒度对「闲置多久算失效」完全够用，也把写放大压回可忽略。
LAST_SEEN_REFRESH_SECONDS = 300

# 「永久」会话的 expires_at 哨兵：判定只做「now >= expires_at」比较，9999 年等价于
# 永不到期，于是判定代码一个字都不用改。**别对它做 timedelta 运算**（会溢出）。
FOREVER_EXPIRES_AT = "9999-12-31T23:59:59+08:00"
_FOREVER_EXPIRES_AT_DT = datetime(9999, 12, 31, 23, 59, 59, tzinfo=CHINA_TZ)

# 永久会话的 cookie Max-Age：Chrome 对单个持久 cookie 的上限约 400 天，写更长会被
# 截断。会话探针每次访问都把它续回这个窗口，所以只要还在用就不会因为 cookie 到期
# 掉线；Safari 对持久 cookie 另有更短的策略，那部分由浏览器决定。
PERSISTENT_SESSION_COOKIE_SECONDS = 400 * 86400


def remember_session_forever() -> bool:
    """勾了「记住密码」的会话是不是永久档（SESSION_REMEMBER_DAYS <= 0）。"""
    days = int(getattr(settings, "SESSION_REMEMBER_DAYS", 0) or 0)
    return days <= 0


def is_forever_expiry(value: Any) -> bool:
    """这个 expires_at 是不是永久哨兵。

    老的 30 天会话仍然按自己的日期判过期（本次改动不回溯改写存量行），所以「永久」
    是**逐会话**的事实，不是读当前配置猜出来的。
    """
    stamp = _parse_stamp(value)
    return stamp is not None and stamp >= _FOREVER_EXPIRES_AT_DT


def hash_session_id(session_id: str) -> str:
    """cookie 原文 → 入库值。

    库里只存 sha256：拿到 ``app.db`` 或备份的人无法把哈希还原成 cookie，也就无法
    冒充在线员工。cookie 本身仍然发原文，校验时把收到的值哈希后再等值查。
    """
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()


def _parse_stamp(value: Any) -> Optional[datetime]:
    """ISO 时间戳 → 带时区的 datetime；空值或坏值返回 None（不抛）。"""
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=CHINA_TZ)
    return stamp


def normalize_phone(phone: str) -> Optional[str]:
    """把手机号的常见写法归一成 11 位；不合法返回 None。

    与 ``EmployeeAccounts._normalize_phone`` 同一套规则。独立成模块级函数是为了让
    登录限流也能用它当桶键：``+8613800138000`` / ``138-0013-8000`` / ``8613800138000``
    打的是同一个账号，不归一化的话每种写法各占一个桶，手机号维度 5 次/分钟的上限
    会被轻易绕过——而那一维正是用来挡分布式撞库的。
    """
    digits = re.sub(r"[\s\-]", "", (phone or "").strip())
    if digits.startswith("+86"):
        digits = digits[3:]
    if digits.startswith("86") and len(digits) == 13:
        digits = digits[2:]
    if not _PHONE_RE.match(digits):
        return None
    return digits

MAX_NAME_LENGTH = 40


class EmployeeAccountsError(ValueError):
    def __init__(self, code: str, message: str = ""):
        self.code = code
        super().__init__(message or code)


def _as_bool(value: Any) -> bool:
    return bool(int(value or 0))


def resignation_in_month(resigned_at: Any, month: str) -> Optional[str]:
    """离职日期正好落在 YYYY-MM 这个月时，返回归一化的 YYYY-MM-DD；否则 None。

    离职月结清（ADR 0169）要的就是这一条：只有「这个月走了」的人才整池折入出勤。
    日期待补（空串）与坏值都不算——不知道哪天走，就不能替人结清。
    """
    if resigned_at is None:
        return None
    value = str(resigned_at)[:10]
    if not value:
        return None
    try:
        day = date.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return day.isoformat() if day.isoformat()[:7] == str(month)[:7] else None


def resigned_today(resigned_at: Any, today: str) -> bool:
    """到 `today` 为止，这个人算不算**已经离职** —— 员工离职的判据只有这一处（2026-10-29）。

    `resigned_at` 是花名册上的那一列，三种态：

    * ``None`` —— 在职（还没离职）；
    * ``''``   —— **已离职、日期待补**（存量从「停用」迁过来的那些人）：不知道哪天走的，
      当场算离职（保守：不能登录、不能再排班），但界面要标出来催着补日期；
    * ``'YYYY-MM-DD'`` —— 离职日**当天仍然上班**（他还是那天的人），**次日**起才算离职。
      所以判据是 `day < today`，不是 `<=`：「干到 10/31」的人 10/31 还能登录、还能被排班。

    将来日期（`day > today`）自然落进「在职」那一档，不用另判。
    """
    if resigned_at is None:
        return False
    value = str(resigned_at)[:10]
    if value == "":
        return True
    return value < today


class EmployeeAccounts:
    def __init__(self, conn_or_db, now: Optional[Callable[[], datetime]] = None):
        conn = getattr(conn_or_db, "_conn", conn_or_db)
        if conn is None:
            raise RuntimeError("EmployeeAccounts requires an open database connection")
        self._conn = conn
        self._now = now or (lambda: datetime.now(CHINA_TZ))
        self._write_lock_owner = conn_or_db

    def _now_dt(self) -> datetime:
        value = self._now()
        if value.tzinfo is None:
            return value.replace(tzinfo=CHINA_TZ)
        return value

    def _today(self) -> date:
        """**北京时自然日** —— 健康证有效期与「不得晚于今天」都按它算。

        刻意不用营业日（`business_date_of`，06:00 切）：证件上的有效期是日历日，
        员工凌晨看的也是同一个日期。
        """
        return self._now_dt().date()

    def today(self) -> str:
        """同一个日期的 `YYYY-MM-DD` 形式（导出的文件名也用它，好与注入的时钟一致）。"""
        return self._today().isoformat()

    def _now_iso(self) -> str:
        return self._now_dt().isoformat()

    @serialized_write
    async def prepare(self) -> None:
        """启动期一次性维护：把存量的明文 ``session_id`` 原地哈希化。

        幂等，只处理形状不像 sha256 摘要的行。存量行里存的就是 cookie 原文，所以
        直接对它做 sha256 即可——员工浏览器里的 cookie 还是那个原文，校验时哈希后
        照样匹配，**不需要重新登录**。

        调用点：``main.py`` 启动（与 ``hygiene_work.prepare()`` 并列）。表由
        ``connect()`` 建好；PG 侧由 ``0001`` bootstrap 建好。
        """
        cur = await self._conn.execute("SELECT session_id FROM hygiene_staff_sessions")
        rows = await cur.fetchall()
        stale = [
            str(row[0])
            for row in rows
            if row[0] and not _SESSION_HASH_RE.match(str(row[0]))
        ]
        if not stale:
            return
        for value in stale:
            await self._conn.execute(
                "UPDATE hygiene_staff_sessions SET session_id = ? WHERE session_id = ?",
                (hash_session_id(value), value),
            )
        await self._conn.commit()
        logger.info("hygiene 会话已哈希化 count=%s", len(stale))

    def _normalize_phone(self, phone: str) -> str:
        digits = normalize_phone(phone)
        if digits is None:
            raise EmployeeAccountsError("invalid_phone", "invalid_phone")
        return digits

    def _normalize_name(self, name: str) -> str:
        cleaned = " ".join((name or "").strip().split())
        if not cleaned:
            raise EmployeeAccountsError("invalid_name", "invalid_name")
        if len(cleaned) > MAX_NAME_LENGTH:
            raise EmployeeAccountsError("invalid_name", "invalid_name")
        return cleaned

    @staticmethod
    def _checked(fn, *args):
        """档案字段校验（`services/identity/profile.py`）→ 本层异常族。

        校验实现只此一处；这里只把 `ProfileError` 换成 `EmployeeAccountsError`，
        让接口层每个入口照旧一句 `except EmployeeAccountsError` 就够（与手机号/姓名
        校验同一套），code 逐字保留。
        """
        try:
            return fn(*args)
        except ProfileError as exc:
            raise EmployeeAccountsError(exc.code, exc.code) from exc

    def _employee_from_row(self, row) -> dict:
        return self._project_employee(dict(row))

    def _project_employee(self, mapping: dict, health: Optional[dict] = None) -> dict:
        """身份投影：管理端与员工端**共用**。

        ⚠️ 这里只放"这个人是谁"以及**员工本人也能看到**的档案项（`hire_date` /
        `health_cert_expires_on` / `health_cert_state`）。**敏感项绝不能加进来**：
        `id_card_no` / `base_salary` / `health_cert_date` 只在 :meth:`_roster_row`
        那份管理端投影里下发 —— 本函数同时喂着 `login()` 与 `get_staff_session()`，
        往里加一行就等于把它们发到员工手机上（design §0.3 的红线）。
        """
        # 管理权限开关（2026-10-05）：判据一律看这一组，`permission` 只当人话标签用。
        # 认不出的键会被 `parse_caps` 丢掉（fail-closed）—— 权限宁可少给一项。
        caps = parse_caps(mapping.get("admin_caps"))
        # 健康证：办理日期 + 12 个月，唯一实现在 `services/identity/profile.py`。
        # 这一行的 SELECT 没带 `health_cert_date` 时（老查询）按"没填"渲染。
        status = health or health_cert_status(
            mapping.get("health_cert_date"), self._today()
        )
        return {
            "id": int(mapping["id"]),
            "phone": mapping["phone"],
            "name": mapping.get("name") or "",
            "job_title": mapping.get("job_title") or "",
            # 职级（2026-11-30，ADR 0166）：受控档位，值就是职级清单里的标签。
            # 与 `job_title`（岗位，自由文本）分列；显示口径是「岗位空了显示职级」
            # （`services/identity/ranks.py` 的 `display_title`）。
            "job_rank": (mapping.get("job_rank") or "").strip() or DEFAULT_RANK_LABEL,
            # 档位标签**由开关派生**（2026-10-06 起，见 `docs/adr/0093`）：有任一项管理能力就是
            # 「管理员」，一项都没有就是「普通员工」。库里那一列保留（花名册的下拉照旧写它），
            # 但不再是真相来源 —— 两者不一致时一律以开关为准，界面上因此不可能出现
            # "标签说管理员、一项开关都没给"这种自相矛盾的行。
            # 2026-11-22 用户裁定（ADR 0158）：`purchase` 是员工岗位能力，**不派生管理员**；
            # 只有它时仍是「普通员工」，其余任一项仍按 ADR 0093 派生。
            "permission": PERMISSION_ADMIN if is_manager(caps) else PERMISSION_STAFF,
            "admin_caps": list(caps),
            "approved": _as_bool(mapping["approved"]),
            # 离职（2026-10-29 取代「停用」）：原始日期 + 派生状态。
            # `resigned_at` 三种态（`None` 在职 / `''` 待补 / `YYYY-MM-DD`），
            # `resigned` 是「到今天为止算不算已离职」，判据只走 `resigned_today`。
            "resigned_at": mapping.get("resigned_at"),
            "resigned": resigned_today(
                mapping.get("resigned_at"), self._today().isoformat()
            ),
            # 员工端「我的」也显示的档案项（非敏感）。空值一律 `None`：
            # 前端那些 `!= null` 的判据（批准门槛、有效期至）靠它。
            "hire_date": mapping.get("hire_date") or None,
            "health_cert_expires_on": status["expires_on"],
            "health_cert_state": status["state"],
            # 工龄奖（2026-10-07，见 `docs/adr/0101`）：`seniority_bonus` 是档案里
            # **落库的当前值**，另两个是按入职日期派生的「应为」值与下次调整月。
            # 员工看得到自己的档位 —— 入职日期本来就在这一份投影里，它不是底薪
            # 那种不下发的东西（0098 的红线是 `id_card_no` / `base_salary` /
            # `health_cert_date`，三个都没动）。派生只走 `profile.py` 一处。
            "seniority_bonus": (
                None
                if mapping.get("seniority_bonus") is None
                else int(mapping["seniority_bonus"])
            ),
            "seniority_should_be": seniority_should_be(
                mapping.get("hire_date"), self._today()
            ),
            "seniority_next_adjust_month": seniority_next_adjust_month(
                mapping.get("hire_date"), self._today()
            ),
            # 生日（2026-10-07，见 `docs/adr/0102`）：**从身份证号派生出来单独下发**。
            # 员工当然知道自己生日，所以它不是敏感项；红线是 `id_card_no` 本身不掉进
            # 这一份投影 —— `birthday_from_id_card` 只回 `MM-DD`，连年份都不带出去。
            # 读不出来（没填 / 15 位老号 / 坏值）回 `None`：花名册那边同时会把他标进
            # 「档案待补」，员工端这一栏就是空的，不编一个值。
            "birthday": birthday_from_id_card(mapping.get("id_card_no")),
        }

    def _roster_row(self, row) -> dict:
        """花名册行 = 身份投影 + **只在管理端下发**的档案字段。

        花名册是管理端专属响应（`require_session`），所以这里可以带身份证号与底薪；
        员工端那份走 `_project_employee`，两条路不会串。
        """
        mapping = dict(row)
        health = health_cert_status(mapping.get("health_cert_date"), self._today())
        employee = self._project_employee(mapping, health)
        employee.update(
            {
                "created_at": mapping.get("created_at") or "",
                "id_card_no": mapping.get("id_card_no") or None,
                "health_cert_date": mapping.get("health_cert_date") or None,
                "base_salary": (
                    None
                    if mapping.get("base_salary") is None
                    else int(mapping["base_salary"])
                ),
                "health_cert_days_left": health["days_left"],
                "profile_incomplete": profile_incomplete(mapping),
            }
        )
        return employee

    async def _fetch_employee(self, employee_id: int):
        cur = await self._conn.execute(
            """SELECT id, phone, name, job_title, job_rank, permission, admin_caps, approved,
                      resigned_at, created_at, id_card_no, base_salary, hire_date,
                      health_cert_date, seniority_bonus
               FROM hygiene_employees WHERE id = ?""",
            (employee_id,),
        )
        return await cur.fetchone()

    async def _fetch_employee_by_phone(self, phone: str):
        cur = await self._conn.execute(
            """SELECT id, phone, name, password_hash, job_title, job_rank, permission,
                      admin_caps, approved, resigned_at, created_at, id_card_no, base_salary,
                      hire_date, health_cert_date, seniority_bonus
               FROM hygiene_employees WHERE phone = ?""",
            (phone,),
        )
        return await cur.fetchone()

    async def _fetch_employee_by_id_card(self, id_card_no: str):
        cur = await self._conn.execute(
            """SELECT id, phone, name FROM hygiene_employees WHERE id_card_no = ?""",
            (id_card_no,),
        )
        return await cur.fetchone()

    @serialized_write
    async def register(
        self,
        phone: str,
        password: str,
        name: str,
        *,
        id_card_no: Optional[str] = None,
        health_cert_date: Optional[str] = None,
        hire_date: Optional[str] = None,
        job_rank: Optional[str] = None,
    ) -> dict:
        """员工自助注册。

        三个档案项（身份证号、健康证办理日期、入职日期）是**注册页的必填项**，但
        "必填"这一层由接口层把住（`StaffRegisterIn` + `_ERROR_DETAILS` 的逐字文案）；
        这里为空时照旧落库成 NULL —— 存量行与测试夹具都走这条路，档案缺项是合法状态
        （显示「待补」、挡在批准门槛前），不是错误。**给了值就必须合法**：形状/校验位
        （`services/identity/profile.py`）与同号唯一都在这里判，注册与 PATCH 共用。

        两个日期的**将来口径刻意相反**（判据都在 `profile.py` 的两个归一函数里）：
        健康证办理日期不得晚于今天（将来是笔误），入职日期允许将来（提前建档）。

        职级（`job_rank`）：接口层传**当前清单里的默认档**（`ranks.default_rank_label`）；
        没传就落列默认值「员工」。自助注册的人一张白纸，职级由店长之后在花名册里改。
        """
        normalized = self._normalize_phone(phone)
        employee_name = self._normalize_name(name)
        password_hash.validate_password(password)
        id_card = self._checked(normalize_id_card, id_card_no)
        cert_date = self._checked(
            normalize_health_cert_date, health_cert_date, self._today()
        )
        hire_value = self._checked(normalize_date, hire_date)
        existing = await self._fetch_employee_by_phone(normalized)
        if existing is not None:
            raise EmployeeAccountsError("duplicate_phone", "duplicate_phone")
        if id_card is not None and await self._fetch_employee_by_id_card(id_card) is not None:
            raise EmployeeAccountsError("duplicate_id_card", "duplicate_id_card")
        now = self._now_iso()
        hashed = await password_hash.hash_password_async(password)
        try:
            cur = await self._conn.execute(
                """INSERT INTO hygiene_employees
                   (phone, name, password_hash, job_title, job_rank, permission, approved,
                    id_card_no, health_cert_date, hire_date, created_at, updated_at)
                   VALUES (?, ?, ?, '', ?, ?, 0, ?, ?, ?, ?, ?)""",
                (
                    normalized,
                    employee_name,
                    hashed,
                    (job_rank or "").strip() or DEFAULT_RANK_LABEL,
                    PERMISSION_STAFF,
                    id_card,
                    cert_date,
                    hire_value,
                    now,
                    now,
                ),
            )
            await self._conn.commit()
        except Exception as exc:
            if not is_integrity_violation(exc):
                raise
            await self._conn.rollback()
            # 预检查在写锁外跑过，两个并发注册还是可能同时挤进来：撞上哪条唯一索引
            # 就报哪件事。按**查库结果**判定而不是按异常类名（`is_integrity_violation`
            # 已经把 SQLite 与 asyncpg 两族都算进来了）。
            if await self._fetch_employee_by_phone(normalized) is not None:
                raise EmployeeAccountsError("duplicate_phone", "duplicate_phone") from exc
            if id_card is not None and await self._fetch_employee_by_id_card(id_card) is not None:
                raise EmployeeAccountsError("duplicate_id_card", "duplicate_id_card") from exc
            raise
        logger.info("hygiene employee registered id=%s", cur.lastrowid)
        row = await self._fetch_employee(cur.lastrowid)
        return self._employee_from_row(row)

    async def _verify_credentials(self, phone: str, password: str) -> Optional[dict]:
        """手机号 + 密码校验，返回**含 password_hash** 的员工行（尚未投影）。

        调用方必须已持有写锁（本类里只有 @serialized_write 的两个入口会调它）。
        批准 / 离职判断与 legacy 哈希升级都在这里：cookie 登录与 App 令牌登录必须
        用同一张嘴说「这人能不能登」，否则两个入口的准入条件迟早会漂。
        重哈希的 UPDATE 不在这里提交 —— 由调用方决定事务边界。
        """
        try:
            normalized = self._normalize_phone(phone)
        except EmployeeAccountsError:
            return None
        row = await self._fetch_employee_by_phone(normalized)
        if row is None:
            return None
        mapping = dict(row)
        if not await password_hash.verify_password_async(password, mapping["password_hash"]):
            return None
        # 离职（2026-10-29 取代「停用」）：判据是「到今天为止算不算已离职」。
        if not _as_bool(mapping["approved"]) or resigned_today(
            mapping.get("resigned_at"), self._today().isoformat()
        ):
            return None
        if password_hash.needs_rehash(mapping["password_hash"]):
            # legacy 无前缀哈希：验证通过后按现行格式重写，下次登录只需一次
            # bcrypt。老密码可能不满足当前长度策略，此时放弃升级但不阻断登录。
            # 与下面的 session 写入共用同一次 commit。
            try:
                upgraded = await password_hash.hash_password_async(password)
            except ValueError as exc:
                logger.warning(
                    "hygiene legacy hash upgrade skipped id=%s: %s", mapping["id"], exc
                )
            else:
                await self._conn.execute(
                    "UPDATE hygiene_employees SET password_hash = ?, updated_at = ? WHERE id = ?",
                    (upgraded, self._now_iso(), int(mapping["id"])),
                )
        return mapping

    @serialized_write
    async def authenticate(self, phone: str, password: str) -> Optional[dict]:
        """只校验凭证、不建 cookie 会话 —— App 令牌登录（ADR 0172）的入口。

        与 :meth:`login` 共用 _verify_credentials：同一套密码校验、批准 / 离职
        判断与 legacy 哈希升级。区别只在于不往 hygiene_staff_sessions 写行，
        否则 App 用户会凭空多出一条网页会话（还会占掉 permanent 档的名额）。
        """
        mapping = await self._verify_credentials(phone, password)
        if mapping is None:
            return None
        # 重哈希可能已经写了行；成功登录统一提交一次。
        await self._conn.commit()
        return self._employee_from_row(mapping)

    async def get_employee_identity(self, employee_id: int) -> Optional[dict]:
        """员工本人投影（与 login 返回的 employee 同形）；查不到 / 未批准 / 已离职 → None。

        App 令牌只证明「这个 employee_id 登过」，每次带 Bearer 的请求还要回答
        「这个人现在还能不能用」—— 离职、撤批准之后令牌必须立刻失效，不能等
        60 天 refresh 到期。与 get_staff_session 的拦截条件同一口径。
        """
        row = await self._fetch_employee(int(employee_id))
        if row is None:
            return None
        mapping = dict(row)
        if not _as_bool(mapping["approved"]) or resigned_today(
            mapping.get("resigned_at"), self._today().isoformat()
        ):
            return None
        employee = self._employee_from_row(mapping)
        # 业务层补充（卫生是「今天的班次 / 工作区」）跟 cookie 那条路一样要带上：员工端
        # 同一个页面既可能拿 cookie 打开，也可能拿 App 令牌打开，两条路给出的 employee
        # 必须同形，否则卫生清单在 App 里会静默空掉（班次缺失 = 今天没有日常可交）。
        employee.update(await self._session_extras(employee))
        return employee

    @serialized_write
    async def login(self, phone: str, password: str, remember: bool = False) -> Optional[dict]:
        mapping = await self._verify_credentials(phone, password)
        if mapping is None:
            return None
        session_id = secrets.token_urlsafe(32)
        now_dt = self._now_dt()
        # 勾了「记住密码，自动登录」的会话是永久档（SESSION_REMEMBER_DAYS=0），否则
        # 维持班次级 8 小时。永久档写远期哨兵——列是 NOT NULL，而且判定只比大小，
        # 不存 NULL 就不用动 schema；存量 30 天会话仍按自己的日期过期。
        if remember and remember_session_forever():
            expires_iso = FOREVER_EXPIRES_AT
        elif remember:
            expires_iso = (
                now_dt + timedelta(days=int(settings.SESSION_REMEMBER_DAYS))
            ).isoformat()
        else:
            expires_iso = (
                now_dt + timedelta(hours=int(settings.SESSION_TTL_HOURS))
            ).isoformat()
        now = now_dt.isoformat()
        await self._conn.execute(
            """INSERT INTO hygiene_staff_sessions
               (session_id, employee_id, expires_at, created_at, last_seen_at)
               VALUES (?, ?, ?, ?, ?)""",
            (hash_session_id(session_id), mapping["id"], expires_iso, now, now),
        )
        await self._conn.commit()
        employee = self._employee_from_row(mapping)
        return {"session_id": session_id, "employee": employee}

    @serialized_write
    async def issue_session(self, employee_id: int, remember: bool = False) -> Optional[dict]:
        """给**已经用别的途径验证过身份**的调用方发一条新的员工会话。

        目前唯一的调用方是扫码登录（ADR 0173）：手机那边已经用员工会话确认过
        「我是谁」，展示端需要的只是同一身份的另一条会话。

        这里**不做密码校验**，所以必须自己再确认一次档案仍然可用 —— 离职或未
        审批的档案不能凭一张票换到会话（`get_staff_session` 下次验票时也会挡，
        但那张会话不该被造出来）。
        """
        row = await self._fetch_employee(employee_id)
        if row is None:
            return None
        mapping = dict(row)
        if not _as_bool(mapping["approved"]):
            return None
        if resigned_today(mapping.get("resigned_at"), self._today().isoformat()):
            return None
        session_id = secrets.token_urlsafe(32)
        now_dt = self._now_dt()
        # 有效期口径与 `login` 逐字相同：勾了「保持登录」才进永久 / N 天档。
        if remember and remember_session_forever():
            expires_iso = FOREVER_EXPIRES_AT
        elif remember:
            expires_iso = (
                now_dt + timedelta(days=int(settings.SESSION_REMEMBER_DAYS))
            ).isoformat()
        else:
            expires_iso = (
                now_dt + timedelta(hours=int(settings.SESSION_TTL_HOURS))
            ).isoformat()
        now = now_dt.isoformat()
        await self._conn.execute(
            """INSERT INTO hygiene_staff_sessions
               (session_id, employee_id, expires_at, created_at, last_seen_at)
               VALUES (?, ?, ?, ?, ?)""",
            (hash_session_id(session_id), mapping["id"], expires_iso, now, now),
        )
        await self._conn.commit()
        logger.info("扫码登录为员工签发会话 employee_id=%s", mapping["id"])
        return {"session_id": session_id, "employee": self._employee_from_row(mapping)}

    @serialized_write
    async def approve(self, employee_id: int) -> dict:
        row = await self._fetch_employee(employee_id)
        if row is None:
            raise EmployeeAccountsError("employee_not_found", "employee_not_found")
        now = self._now_iso()
        await self._conn.execute(
            "UPDATE hygiene_employees SET approved = 1, updated_at = ? WHERE id = ?",
            (now, employee_id),
        )
        await self._conn.commit()
        logger.info("hygiene employee approved id=%s", employee_id)
        row = await self._fetch_employee(employee_id)
        return self._employee_from_row(row)

    @serialized_write
    async def resign(self, employee_id: int, resigned_at: str) -> dict:
        """登记离职（2026-10-29 取代「停用」）：写下离职日期，按需清掉他的员工端会话。

        日期**允许是将来**（「干到月底」）：那天之前他还得上班、还得拍照，所以会话不清 ——
        到离职日**次日** `get_staff_session` 自己会返回 None（判据 `resigned_today`），
        会话自然失效。日期是今天或更早时当场清会话：他今天就进不来了。

        排班那边要做的清理（删离职日之后的排班行、停轮转规则）**不在这里做** ——
        排班是另一个领域，这一层不认识它；编排在 `api/hygiene.py` 那条路由里。
        日期本身的形状 / 日历合法性由 `normalize_date` 把着（`bad_date`）。
        """
        row = await self._fetch_employee(employee_id)
        if row is None:
            raise EmployeeAccountsError("employee_not_found", "employee_not_found")
        value = normalize_date(resigned_at)
        if not value:
            raise EmployeeAccountsError("bad_date", "bad_date")
        now = self._now_iso()
        await self._conn.execute(
            "UPDATE hygiene_employees SET resigned_at = ?, updated_at = ? WHERE id = ?",
            (value, now, employee_id),
        )
        if resigned_today(value, self._today().isoformat()):
            await self._conn.execute(
                "DELETE FROM hygiene_staff_sessions WHERE employee_id = ?",
                (employee_id,),
            )
        await self._conn.commit()
        logger.info("hygiene employee resigned id=%s at=%s", employee_id, value)
        row = await self._fetch_employee(employee_id)
        return self._employee_from_row(row)

    @serialized_write
    async def cancel_resignation(self, employee_id: int) -> dict:
        """取消离职（回到在职）：清空日期。

        **不恢复**当初删掉的排班与停掉的轮转规则 —— 删掉的行回不来，重铺是另一件事；
        界面上那句提示（「排班已删，需要重铺」）就是这一步的收尾。
        """
        row = await self._fetch_employee(employee_id)
        if row is None:
            raise EmployeeAccountsError("employee_not_found", "employee_not_found")
        now = self._now_iso()
        await self._conn.execute(
            "UPDATE hygiene_employees SET resigned_at = NULL, updated_at = ? WHERE id = ?",
            (now, employee_id),
        )
        await self._conn.commit()
        logger.info("hygiene employee resignation cancelled id=%s", employee_id)
        row = await self._fetch_employee(employee_id)
        return self._employee_from_row(row)

    async def _roster_extras(self, employees: list[dict]) -> None:
        """业务层往花名册行里补自己的字段（默认什么也不补）。

        身份层只答「这个人是谁」；「他今天上哪个班、在哪个区」是业务，
        由各自的业务层覆写。排班和卫生都不会在这里认识对方。
        """
        return None

    async def _session_extras(self, employee: dict) -> dict:
        """业务层往员工会话上补自己的字段（默认什么也不补）。"""
        return {}

    async def list_roster(self) -> list[dict]:
        """花名册：每行 = `_roster_row`（含只在管理端下发的档案字段）。

        排序仍是「未停用在前、待批准在前、按 id 升序」；页面自己按分段与姓名重排
        （票面 §2.2 的排序在前端），这里只保证集合与口径。
        """
        # 排序：「已离职的沉底、待批准在前、按 id 升序」。**第一条要用派生判据**，不能
        # 直接看 `resigned_at IS NOT NULL` —— 提前登记「干到月底」的人日期非空但**还在职**，
        # 按原始列排会把他从在职那一档挪走（导出件的行序、卡片顺序都会跟着变）。
        today = self._today().isoformat()
        cur = await self._conn.execute(
            """SELECT e.id, e.phone, e.name, e.job_title, e.job_rank, e.permission,
                      e.admin_caps, e.approved, e.resigned_at, e.created_at, e.id_card_no,
                      e.base_salary, e.hire_date, e.health_cert_date, e.seniority_bonus
               FROM hygiene_employees e
               ORDER BY (e.resigned_at IS NOT NULL
                         AND (e.resigned_at = '' OR e.resigned_at < ?)) ASC,
                        e.approved ASC, e.id ASC""",
            (today,),
        )
        rows = await cur.fetchall()
        employees = [self._roster_row(row) for row in rows]
        await self._roster_extras(employees)
        return employees

    async def get_profile_row(self, employee_id: int) -> dict:
        """一个员工的管理端投影（批准门槛这类判据要用 `base_salary` / `hire_date`）。

        跟花名册同一条投影，所以"缺什么算缺"只有一处口径（`profile.py` 的
        `approve_gate` / `profile_incomplete`）。找不到人 → `employee_not_found`（404）。
        """
        row = await self._fetch_employee(int(employee_id))
        if row is None:
            raise EmployeeAccountsError("employee_not_found", "employee_not_found")
        return self._roster_row(row)

    async def list_health_cert_due(self) -> list[dict]:
        """健康证**临期或已过期**的员工（超管首页那块待办）。

        只捞未停用的人（停用的人不用催办），阈值与花名册行标签同源 —— 都走
        `health_cert_status`，所以首页的数字与花名册里能数出来的标签数永远一致。
        每人一行：`{id, name, phone, expires_on, state, days_left}`，按到期日升序
        （最急的在最上面）。
        """
        # 「还在职」= 没有离职日期，或离职日期还没到（**当天仍算在职**）；
        # 空串（已离职、日期待补）在字符串比较里小于任何日期，所以进不了这一档。
        today = self._today().isoformat()
        cur = await self._conn.execute(
            """SELECT id, name, phone, health_cert_date
               FROM hygiene_employees
               WHERE resigned_at IS NULL OR resigned_at >= ?
               ORDER BY id ASC""",
            (today,),
        )
        rows = await cur.fetchall()
        due = []
        for row in rows:
            mapping = dict(row)
            status = health_cert_status(mapping.get("health_cert_date"), today)
            if status["state"] not in ("soon", "expired"):
                continue
            due.append(
                {
                    "id": int(mapping["id"]),
                    "name": mapping.get("name") or "",
                    "phone": mapping.get("phone") or "",
                    "expires_on": status["expires_on"],
                    "state": status["state"],
                    "days_left": status["days_left"],
                }
            )
        due.sort(key=lambda item: item["expires_on"])
        return due

    async def list_hr_reminders(self) -> dict:
        """超管「人事提醒」页的清单（工龄奖该调 + 本月生日 + 档案待补 + 健康证到期）。

        2026-10-07 用户裁定，口径见 `docs/adr/0101` / `0102`；**2026-10-08 健康证到期
        从首页那一行并进这一页**（首页少一格，同一件事不再两处报数）。**只捞未停用的人**
        （同 :meth:`list_health_cert_due` 的口径：人都停了就不用催）。四块一次查出来，
        形状都是 ``{items, count}`` —— 首页那一格（票 07）与页面读的是同一份，
        所以「首页说有 3 件、点进去只有 2 件」不可能发生。

        * ``seniority``：**现值低于应为**的（含历史欠调）与**现值高于应为**的
          （调过头，只标出来、绝不自动改写）都在列，``state`` 分别是 ``due`` /
          ``over``；现值等于应为的不列 —— 所以「档位到 1000 就不再催」是这条
          通用规则的自然结果，不需要为封顶单开一个分支。``count`` 只数 ``due``：
          首页那一格问的是「要处理几件」。
        * ``birthdays``：**本自然月**过生日的人，按日子升序。``birthday`` 是身份证上
          写着的那一天（闰日就是 ``02-29``），``on`` 是**这一年**的生效日子（平年的
          2 月 29 日折到 2 月 28 日，见 :func:`birthday_in_year`），``state`` 是
          ``past`` / ``today`` / ``upcoming`` —— 判据在服务端算，前端只渲染。
        * ``incomplete``：**算不出来**的人（入职日期缺 / 坏值 → 工龄奖算不出；身份证
          读不出生日），``missing`` 点名缺哪几项；两项都缺是**一行两项**、不是两行 ——
          「这个月没有要处理的」与「算不出来」在界面上必须长得不一样（ADR 0102）。
        * ``certs``：健康证**未办理 / 临期 / 已过期**的人（2026-10-08 用户裁定：这一条从
          首页单独一格并进来；2026-10-13 加上「未办理」）。临期与过期两块**复用**
          :meth:`list_health_cert_due`，不在这里另写一遍阈值 —— 判据的唯一实现是
          :func:`profile.health_cert_status`，花名册行上的标签、`daily-queue` 与这里必须
          是同一个答案。未办理（``state == "none"``，即办理日期为空）在**本次查询里顺带
          收出来**、排在最前面：注册页从 2026-10-13 起允许「暂时没有健康证」，这种人在职
          而没证，是这一栏里最该被看见的一批。
        """
        today = self._today()
        cur = await self._conn.execute(
            """SELECT id, name, phone, hire_date, seniority_bonus, id_card_no,
                      health_cert_date
               FROM hygiene_employees
               WHERE resigned_at IS NULL OR resigned_at >= ?
               ORDER BY id ASC""",
            (today.isoformat(),),
        )
        rows = await cur.fetchall()
        month_prefix = f"{today.month:02d}-"
        seniority_items: list[dict] = []
        birthday_items: list[dict] = []
        incomplete_items: list[dict] = []
        no_cert_items: list[dict] = []
        for row in rows:
            mapping = dict(row)
            hire_date = mapping.get("hire_date") or None
            birthday = birthday_from_id_card(mapping.get("id_card_no"))
            # 「算不出来」与「还没到时候」是两件事：前者进待补，后者静默。
            missing = []
            if seniority_base_month(hire_date) is None:
                missing.append("hire_date")
            if birthday is None:
                missing.append("id_card_no")
            if missing:
                incomplete_items.append(
                    {
                        "id": int(mapping["id"]),
                        "name": mapping.get("name") or "",
                        "phone": mapping.get("phone") or "",
                        "missing": missing,
                    }
                )
            # 没办健康证的人（2026-10-13 用户裁定）：办理日期为空 = `none` 状态。
            # 注册放开「暂时没有健康证」之后，这种人在职是合法的、而且**必须被催办** ——
            # 原先 `list_health_cert_due` 只捞临期/过期，他们哪个清单里都不出现。
            if not (mapping.get("health_cert_date") or "").strip():
                no_cert_items.append(
                    {
                        "id": int(mapping["id"]),
                        "name": mapping.get("name") or "",
                        "phone": mapping.get("phone") or "",
                        "expires_on": None,
                        "state": HEALTH_CERT_STATE_NONE,
                        "days_left": None,
                    }
                )
            if "hire_date" not in missing:
                should_be = seniority_should_be(hire_date, today)
                current = (
                    None
                    if mapping.get("seniority_bonus") is None
                    else int(mapping["seniority_bonus"])
                )
                settled = 0 if current is None else current
                if settled != should_be:
                    seniority_items.append(
                        {
                            "id": int(mapping["id"]),
                            "name": mapping.get("name") or "",
                            "phone": mapping.get("phone") or "",
                            "hire_date": hire_date,
                            "current": current,
                            "should_be": should_be,
                            "gap": should_be - settled,
                            "state": "due" if settled < should_be else "over",
                            "due_month": seniority_due_month(hire_date, today),
                            "next_adjust_month": seniority_next_adjust_month(
                                hire_date, today
                            ),
                        }
                    )
            if birthday is not None:
                on = birthday_in_year(birthday, today.year)
                if on is not None and on.startswith(month_prefix):
                    day = int(on[3:])
                    birthday_items.append(
                        {
                            "id": int(mapping["id"]),
                            "name": mapping.get("name") or "",
                            "phone": mapping.get("phone") or "",
                            "birthday": birthday,
                            "on": on,
                            "day": day,
                            "state": (
                                "past"
                                if day < today.day
                                else "today"
                                if day == today.day
                                else "upcoming"
                            ),
                        }
                    )
        # 要处理的在前，组内按「欠自哪个月」升序 —— 欠得最久的在最上面。
        seniority_items.sort(
            key=lambda item: (item["state"] != "due", item["due_month"] or "", item["id"])
        )
        # 生日按日子升序（同一天按员工号，次序稳定）。
        birthday_items.sort(key=lambda item: (item["day"], item["id"]))
        # 健康证到期：复用既有的那条查询，**不在这里重算阈值**（判据只有
        # `profile.health_cert_status` 一份，两处各算一次迟早会分叉）。
        cert_items = await self.list_health_cert_due()
        # 「未办理」排在「要换证」前面：没证比证要到期更急。两块合起来算一个数 ——
        # 首页那一格（`workbenchHome.countHrReminders`）只加总 `certs.count`。
        cert_items = no_cert_items + cert_items
        # 离职日期待补（2026-10-29）：已离职、但迁移时没带日期的那些人 —— 档案缺一项，
        # 与「缺入职日期」放进同一块提醒，不新开一格（用户裁定）。主查询只捞在职的人，
        # 所以这里不会与上面那些行重复。
        cur = await self._conn.execute(
            """SELECT id, name, phone FROM hygiene_employees
               WHERE resigned_at = ''
               ORDER BY id ASC""",
        )
        for row in await cur.fetchall():
            mapping = dict(row)
            incomplete_items.append(
                {
                    "id": int(mapping["id"]),
                    "name": mapping.get("name") or "",
                    "phone": mapping.get("phone") or "",
                    "missing": ["resigned_date"],
                }
            )
        return {
            "seniority": {
                "items": seniority_items,
                "count": sum(1 for item in seniority_items if item["state"] == "due"),
            },
            "birthdays": {"items": birthday_items, "count": len(birthday_items)},
            "incomplete": {"items": incomplete_items, "count": len(incomplete_items)},
            "certs": {"items": cert_items, "count": len(cert_items)},
        }

    @serialized_write
    async def set_job_title(self, employee_id: int, title: str) -> dict:
        row = await self._fetch_employee(employee_id)
        if row is None:
            raise EmployeeAccountsError("employee_not_found", "employee_not_found")
        cleaned = (title or "").strip()
        if len(cleaned) > 40:
            raise EmployeeAccountsError("invalid_job_title", "invalid_job_title")
        now = self._now_iso()
        await self._conn.execute(
            "UPDATE hygiene_employees SET job_title = ?, updated_at = ? WHERE id = ?",
            (cleaned, now, employee_id),
        )
        await self._conn.commit()
        row = await self._fetch_employee(employee_id)
        return self._employee_from_row(row)

    @serialized_write
    async def set_name(self, employee_id: int, name: str) -> dict:
        row = await self._fetch_employee(employee_id)
        if row is None:
            raise EmployeeAccountsError("employee_not_found", "employee_not_found")
        cleaned = self._normalize_name(name)
        now = self._now_iso()
        await self._conn.execute(
            "UPDATE hygiene_employees SET name = ?, updated_at = ? WHERE id = ?",
            (cleaned, now, employee_id),
        )
        await self._conn.commit()
        row = await self._fetch_employee(employee_id)
        return self._employee_from_row(row)

    @serialized_write
    async def update_profile(
        self,
        employee_id: int,
        *,
        name: Optional[str] = None,
        phone: Optional[str] = None,
    ) -> dict:
        row = await self._fetch_employee(employee_id)
        if row is None:
            raise EmployeeAccountsError("employee_not_found", "employee_not_found")
        mapping = dict(row)
        fields = []
        params: list = []
        if name is not None:
            fields.append("name = ?")
            params.append(self._normalize_name(name))
        if phone is not None:
            normalized = self._normalize_phone(phone)
            if normalized != mapping["phone"]:
                existing = await self._fetch_employee_by_phone(normalized)
                if existing is not None and int(dict(existing)["id"]) != int(employee_id):
                    raise EmployeeAccountsError("duplicate_phone", "duplicate_phone")
            fields.append("phone = ?")
            params.append(normalized)
        if not fields:
            raise EmployeeAccountsError("invalid_profile", "invalid_profile")
        fields.append("updated_at = ?")
        params.append(self._now_iso())
        params.append(employee_id)
        try:
            await self._conn.execute(
                f"UPDATE hygiene_employees SET {', '.join(fields)} WHERE id = ?",
                params,
            )
            await self._conn.commit()
        except Exception as exc:
            if not is_integrity_violation(exc):
                raise
            await self._conn.rollback()
            raise EmployeeAccountsError("duplicate_phone", "duplicate_phone") from exc
        logger.info("hygiene employee profile updated id=%s", employee_id)
        row = await self._fetch_employee(employee_id)
        return self._employee_from_row(row)

    @serialized_write
    async def change_password(
        self,
        employee_id: int,
        current_password: str,
        new_password: str,
        keep_session_id: Optional[str] = None,
    ) -> None:
        cur = await self._conn.execute(
            "SELECT password_hash FROM hygiene_employees WHERE id = ?",
            (int(employee_id),),
        )
        row = await cur.fetchone()
        if row is None:
            raise EmployeeAccountsError("employee_not_found", "employee_not_found")
        if not await password_hash.verify_password_async(current_password, dict(row)["password_hash"]):
            raise EmployeeAccountsError(
                "invalid_current_password",
                "invalid_current_password",
            )
        password_hash.validate_password(new_password)
        hashed = await password_hash.hash_password_async(new_password)
        await self._conn.execute(
            "UPDATE hygiene_employees SET password_hash = ?, updated_at = ? WHERE id = ?",
            (hashed, self._now_iso(), int(employee_id)),
        )
        if keep_session_id:
            await self._conn.execute(
                """DELETE FROM hygiene_staff_sessions
                   WHERE employee_id = ? AND session_id != ?""",
                (int(employee_id), hash_session_id(keep_session_id)),
            )
        else:
            await self._conn.execute(
                "DELETE FROM hygiene_staff_sessions WHERE employee_id = ?",
                (int(employee_id),),
            )
        await self._conn.commit()
        logger.info("hygiene employee password changed id=%s", employee_id)

    @serialized_write
    async def reset_password(self, employee_id: int, new_password: str) -> None:
        """管理员给员工**重设**登录密码（花名册抽屉，2026-11-02）。

        与 `change_password` 只差一件事：**不校验旧密码**。这不是省一道检查 —— 库里的
        密码是哈希，管理端本来就拿不到原文，员工忘了密码时除了重设没有第二条路。

        代价一并落在这里：旧密码当场作废，该员工的**所有**员工端会话全删。重设的语义
        就是「旧凭据不再可信」，留着会话等于让拿着旧设备的人继续用。

        `validate_password` 的失败照旧抛 `ValueError`（`password_too_short` 等），由
        HTTP 层翻成与注册、员工自助改密**同一批**中文原话。
        """
        if await self._fetch_employee(employee_id) is None:
            raise EmployeeAccountsError("employee_not_found", "employee_not_found")
        password_hash.validate_password(new_password)
        hashed = await password_hash.hash_password_async(new_password)
        await self._conn.execute(
            "UPDATE hygiene_employees SET password_hash = ?, updated_at = ? WHERE id = ?",
            (hashed, self._now_iso(), int(employee_id)),
        )
        await self._conn.execute(
            "DELETE FROM hygiene_staff_sessions WHERE employee_id = ?",
            (int(employee_id),),
        )
        await self._conn.commit()
        logger.info("hygiene employee password reset by admin id=%s", employee_id)

    @serialized_write
    async def set_permission(self, employee_id: int, permission: str) -> dict:
        row = await self._fetch_employee(employee_id)
        if row is None:
            raise EmployeeAccountsError("employee_not_found", "employee_not_found")
        value = (permission or "").strip()
        if value == FORBIDDEN_SUPER_PERMISSION or value not in ALLOWED_PERMISSIONS:
            raise EmployeeAccountsError("invalid_permission", "invalid_permission")
        now = self._now_iso()
        await self._conn.execute(
            "UPDATE hygiene_employees SET permission = ?, updated_at = ? WHERE id = ?",
            (value, now, employee_id),
        )
        await self._conn.commit()
        row = await self._fetch_employee(employee_id)
        return self._employee_from_row(row)

    @serialized_write
    async def set_admin_caps(self, employee_id: int, caps) -> dict:
        """整组替换这个人的管理权限开关（花名册里那十个勾，2026-10-05 用户裁定）。

        与 `set_permission` **分开**：那个改的是「普通员工 / 管理员」这一个人话标签
        （显示用），这个改的是他真能做什么。**判据只看这里** —— 见
        `services/identity/capabilities.py` 的说明，别再把两者绑在一起。
        `dump_caps` 会丢掉认不出的键、去重、按声明顺序排，所以库里那一列永远规整。
        """
        row = await self._fetch_employee(employee_id)
        if row is None:
            raise EmployeeAccountsError("employee_not_found", "employee_not_found")
        now = self._now_iso()
        await self._conn.execute(
            "UPDATE hygiene_employees SET admin_caps = ?, updated_at = ? WHERE id = ?",
            (dump_caps(caps), now, employee_id),
        )
        await self._conn.commit()
        row = await self._fetch_employee(employee_id)
        return self._employee_from_row(row)

    @serialized_write
    async def update_fields(
        self,
        employee_id: int,
        *,
        name: Optional[str] = None,
        job_title: Optional[str] = None,
        job_rank: Optional[str] = None,
        permission: Optional[str] = None,
        admin_caps: Optional[list] = None,
        id_card_no: Optional[str] = None,
        health_cert_date: Optional[str] = None,
        base_salary: Optional[Any] = None,
        hire_date: Optional[str] = None,
        seniority_bonus: Optional[Any] = None,
        changed_by: str = "super",
    ) -> dict:
        """花名册抽屉保存：只 SET **传进来的**列（`None` = 不动这一列）。

        `''`（空串）**是"清空"**：四个档案字段的空值在库里一律是 NULL，接口层把
        JSON 的 `null` 与空串都归一成 `''` 再传进来（见 `api/hygiene.py` 的
        `_profile_updates`）。底薪 `0` 与"没填"是两回事（0 会落成 0）。

        `permission` 仍是独立的一列、`admin_caps` 仍是**整组替换**：这里不做
        permission ↔ caps 的一致性校验或派生写回（那是 ADR 0093 明确留下的现状，
        两者不一致是合法状态）。

        工龄奖（`seniority_bonus`）是**钱**：值真的变了就在同一个事务里补一行
        `seniority_bonus_changes`（谁、何时、从多少到多少）；值没变就一个字都不写。
        `changed_by` 默认 `"super"` —— 眼下只有管理端那个共享账号能改它。它**不进**
        「待补」四项（`profile.py` 的 `PROFILE_FIELDS`），也不挡批准。
        """
        row = await self._fetch_employee(employee_id)
        if row is None:
            raise EmployeeAccountsError("employee_not_found", "employee_not_found")
        fields = []
        params: list = []
        if name is not None:
            fields.append("name = ?")
            params.append(self._normalize_name(name))
        if job_title is not None:
            cleaned_title = (job_title or "").strip()
            if len(cleaned_title) > 40:
                raise EmployeeAccountsError("invalid_job_title", "invalid_job_title")
            fields.append("job_title = ?")
            params.append(cleaned_title)
        if job_rank is not None:
            # 职级：受控档位，值必须在这份清单里（清单的持久化与它同在一层，
            # 所以这里是**唯一**把「清单位置」与「员工值」对上号的地方以外的那半边 ——
            # 校验只判形状与是否在清单里，档位清单本身由接口层先读好再传进来）。
            cleaned_rank = (job_rank or "").strip()
            if not cleaned_rank or len(cleaned_rank) > 20:
                raise EmployeeAccountsError("invalid_job_rank", "invalid_job_rank")
            fields.append("job_rank = ?")
            params.append(cleaned_rank)
        if permission is not None:
            value = (permission or "").strip()
            if value == FORBIDDEN_SUPER_PERMISSION or value not in ALLOWED_PERMISSIONS:
                raise EmployeeAccountsError("invalid_permission", "invalid_permission")
            fields.append("permission = ?")
            params.append(value)
        if admin_caps is not None:
            # 整组替换（前端一次提交十个勾的现状）——`dump_caps` 负责去重与排序。
            fields.append("admin_caps = ?")
            params.append(dump_caps(admin_caps))
        if id_card_no is not None:
            value = self._checked(normalize_id_card, id_card_no)
            existing = await self._fetch_employee_by_id_card(value) if value else None
            if existing is not None and int(dict(existing)["id"]) != int(employee_id):
                raise EmployeeAccountsError("duplicate_id_card", "duplicate_id_card")
            fields.append("id_card_no = ?")
            params.append(value)
        if health_cert_date is not None:
            fields.append("health_cert_date = ?")
            params.append(
                self._checked(
                    normalize_health_cert_date, health_cert_date, self._today()
                )
            )
        if base_salary is not None:
            fields.append("base_salary = ?")
            params.append(self._checked(normalize_base_salary, base_salary))
        if hire_date is not None:
            # 入职日期**允许将来**（提前建档），所以只校验日期形状。
            fields.append("hire_date = ?")
            params.append(self._checked(normalize_date, hire_date))
        # 工龄奖：先把归一后的新值与旧值比一比 —— 值没变就不写留痕（一次「保存」
        # 不该平白多出一行历史）。旧值取自这次读到的行。
        bonus_change = None
        if seniority_bonus is not None:
            current = dict(row).get("seniority_bonus")
            old_bonus = None if current is None else int(current)
            new_bonus = self._checked(normalize_seniority_bonus, seniority_bonus)
            fields.append("seniority_bonus = ?")
            params.append(new_bonus)
            if new_bonus != old_bonus:
                bonus_change = (old_bonus, new_bonus)
        if not fields:
            return self._employee_from_row(row)
        fields.append("updated_at = ?")
        params.append(self._now_iso())
        params.append(employee_id)
        try:
            await self._conn.execute(
                f"UPDATE hygiene_employees SET {', '.join(fields)} WHERE id = ?",
                params,
            )
            if bonus_change is not None:
                # 与 UPDATE 同一个事务：钱改了、痕迹没落，两边一起回滚。
                await self._conn.execute(
                    "INSERT INTO seniority_bonus_changes"
                    " (employee_id, old_value, new_value, changed_by, changed_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (
                        int(employee_id),
                        bonus_change[0],
                        bonus_change[1],
                        changed_by,
                        self._now_iso(),
                    ),
                )
            await self._conn.commit()
        except Exception as exc:
            if not is_integrity_violation(exc):
                raise
            await self._conn.rollback()
            # 同号身份证在并发下由局部唯一索引兜底（预检查在写锁外）。
            if id_card_no:
                value = normalize_id_card(id_card_no)
                existing = await self._fetch_employee_by_id_card(value) if value else None
                if existing is not None and int(dict(existing)["id"]) != int(employee_id):
                    raise EmployeeAccountsError(
                        "duplicate_id_card", "duplicate_id_card"
                    ) from exc
            raise
        refreshed = await self._fetch_employee(employee_id)
        return self._employee_from_row(refreshed)

    @serialized_write
    async def _touch_staff_session(self, session_key: str, now_iso: str) -> None:
        """刷新 last_seen_at。

        必须是 ``serialized_write``：``get_staff_session`` 在**每个**员工请求上都会
        跑，如果在锁外 ``commit()``，就会把并发写者（``serialized_write`` 里的显式
        事务）刚写了一半的事务顺手提交掉——``sweep_capture_orphans`` 犯过同样的错。
        """
        await self._conn.execute(
            "UPDATE hygiene_staff_sessions SET last_seen_at = ? WHERE session_id = ?",
            (now_iso, session_key),
        )
        await self._conn.commit()

    async def get_staff_session(
        self, session_id: Optional[str], session_meta: Optional[dict] = None
    ) -> Optional[dict]:
        """按 cookie 原文取会话；无效（过期 / 闲置 / 离职 / 未批）返回 None。

        传了 session_meta（dict）时**只在会话有效时**回填三件事：原文 session_id、
        persistent（这个会话是不是永久档）、refreshed（这次调用是否刚刷新过
        last_seen_at）。会话探针据此把永久档的 cookie Max-Age 续回 400 天窗口——
        续期发生在**用**的时候，所以持续使用不会因为 cookie 到期掉线，闲置超过
        SESSION_IDLE_HOURS 仍然会掉。
        """
        if not session_id:
            return None
        # 库里存的是 sha256，cookie 是原文：哈希后再查。
        # `e.admin_caps` 必须带出来 —— 它是**判据的来源**（`_staff_actor` 把这一组交给
        # 服务层的 `has_cap(...)`），漏掉这一列会让所有管理动作静默变成 403。
        # `e.id_card_no` 带出来**只为派生 `birthday`**：`_project_employee` 只下发那个
        # `MM-DD`，身份证号本身一条都不下发（ADR 0098 的红线）。
        cur = await self._conn.execute(
            """SELECT s.session_id, s.expires_at, s.last_seen_at,
                      e.id, e.phone, e.name, e.job_title, e.permission, e.admin_caps,
                      e.approved, e.resigned_at, e.hire_date, e.health_cert_date,
                      e.seniority_bonus, e.id_card_no
               FROM hygiene_staff_sessions s
               JOIN hygiene_employees e ON e.id = s.employee_id
               WHERE s.session_id = ?""",
            (hash_session_id(session_id),),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        mapping = dict(row)
        now_dt = self._now_dt()
        persistent = is_forever_expiry(mapping["expires_at"])
        refreshed = False
        expires_at = _parse_stamp(mapping["expires_at"]) or now_dt
        if now_dt >= expires_at:
            await self.logout(session_id)
            return None
        # 闲置上限：勾了「记住密码」的会话不再有绝对期限，这条把「手机一直挂着没人
        # 用」的窗口收窄。在用的会话每次请求都会刷新 last_seen_at，正常使用碰不到。
        idle_hours = int(getattr(settings, "SESSION_IDLE_HOURS", 0) or 0)
        last_seen = _parse_stamp(mapping.get("last_seen_at")) or now_dt
        if idle_hours > 0 and now_dt - last_seen >= timedelta(hours=idle_hours):
            await self.logout(session_id)
            logger.info(
                "hygiene 会话闲置超时已登出 employee_id=%s（阈值 %sh）",
                mapping["id"],
                idle_hours,
            )
            return None
        if (now_dt - last_seen).total_seconds() >= LAST_SEEN_REFRESH_SECONDS:
            await self._touch_staff_session(hash_session_id(session_id), now_dt.isoformat())
            refreshed = True
        # 离职（2026-10-29）：提前登记「干到月底」的人在那天之前照常持有会话，
        # 到离职日**次日**起这里开始返回 None，会话自然失效（不用定点踢人）。
        if not _as_bool(mapping["approved"]) or resigned_today(
            mapping.get("resigned_at"), self._today().isoformat()
        ):
            return None
        employee = self._employee_from_row(mapping)
        employee.update(await self._session_extras(employee))
        if session_meta is not None:
            session_meta["session_id"] = session_id
            session_meta["persistent"] = persistent
            session_meta["refreshed"] = refreshed
        return employee

    @serialized_write
    async def logout(self, session_id: str) -> None:
        await self._conn.execute(
            "DELETE FROM hygiene_staff_sessions WHERE session_id = ?",
            (hash_session_id(session_id),),
        )
        await self._conn.commit()
