#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""管理接口鉴权（Session Cookie、API Token、过渡期 ADMIN_API_KEY）。"""

import logging
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlparse

from fastapi import Header, HTTPException, Request

from config import settings
from services import app_auth, auth_service
from services.app_auth import AppSession
from services.identity.session import SessionIdentity

logger = logging.getLogger(__name__)
_warned_open_admin = False

# 会改状态的方法。GET/HEAD/OPTIONS 不在其中（OPTIONS 还要留给 CORS 预检）。
_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
# 带这些头、且**没有 `Sec-Fetch-Site`** 的调用不是「浏览器自动附带凭据」，不构成 CSRF 面。
# 浏览器里的脚本也能带自定义头（跨站 fetch + CORS 预检就会放行任意头），所以这个豁免
# 只能给「根本不发 `Sec-Fetch-Site`」的非浏览器客户端（curl / 脚本 / KDS）用。
_CSRF_EXEMPT_HEADERS = ("authorization", "x-admin-token")

# 身份显式声明的取值：WebSocket 的 `?identity=` 与 HTTP 的 `?identity=` 共用这两个词。
# 两处都只拿它**选凭据**，不给身份、不放宽校验（见 `identify_ws` 与
# `require_any_identity_session`）。
IDENTITY_STAFF = "staff"
IDENTITY_ADMIN = "admin"
# HTTP 那一面从查询串读声明（WS 从 `?identity=` 读同一个参数名）。
_HTTP_IDENTITY_PARAM = "identity"


def csrf_origin_rejected(request: Request) -> bool:
    """跨站写请求判定（CSRF 纵深防御）。

    只对**浏览器会自动附带凭据**的请求生效：带会话 cookie。

    判定优先看 `Sec-Fetch-Site`——现代浏览器都发，而且**不受反向代理改写 Host 的
    影响**（部署里的 nginx/Caddy 都转发原 Host，但 Vite 开发代理是
    ``changeOrigin: true``，用 Origin/Host 比较会把本机开发全拦掉）：

    * ``cross-site`` → 拒绝；
    * ``same-origin`` / ``same-site`` / ``none`` → 放行；
    * 缺失（老浏览器、curl、脚本）→ 先看显式 token 头（非浏览器客户端才带得出它，
      这类调用本来就不在 CSRF 面里）；再看 ``Origin`` 与 ``Host``，两者都缺则放行。

    **自定义头不是通用豁免**：跨站页面里的 `fetch(..., {credentials: 'include',
    headers: {'X-Admin-Token': 'x'}})` 只要 CORS 预检通过，浏览器就会把自定义头与
    cookie 一起发出去。所以有 ``Sec-Fetch-Site`` 时它说了算，豁免只在它缺失的回退
    分支里生效 —— KDS 的 `?token=` 链路、curl、脚本照旧不受影响。

    `SameSite=Lax` 仍是主要屏障，这里是纵深：一旦将来为了让员工页嵌进别的站点而把
    cookie 放宽成 ``SameSite=None``，写接口不会被跨站表单直接打穿。
    """
    if request.method not in _UNSAFE_METHODS:
        return False
    cookies = request.cookies
    if not (
        cookies.get(settings.SESSION_COOKIE_NAME)
        or cookies.get(settings.STAFF_SESSION_COOKIE_NAME)
    ):
        return False

    fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if fetch_site:
        # 浏览器的请求一定带它、页面脚本也改不了它：有就以它为准，不看自定义头。
        return fetch_site == "cross-site"

    # 到这里只可能是老浏览器 / curl / 脚本：没有 `Sec-Fetch-Site` 的请求里，显式 token
    # 头才说明「凭据是调用方自己给的，不是浏览器自动附带」。
    for header in _CSRF_EXEMPT_HEADERS:
        if request.headers.get(header):
            return False

    origin = (request.headers.get("origin") or "").strip()
    host = (request.headers.get("host") or "").strip()
    if not origin or not host:
        return False
    return urlparse(origin).netloc.lower() != host.lower()




def _bearer_token(request: Request) -> Optional[str]:
    """`Authorization: Bearer <token>` 的 token；没有 / 不是 Bearer → None。

    同一份解析给三处用：管理端 API Token、App 超管令牌、App 员工令牌。
    两套令牌都是 Bearer，靠各自的校验把主体分开 —— 解析层不做任何猜测。
    """
    header = (request.headers.get("authorization") or "").strip()
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer":
        return None
    token = value.strip()
    return token or None


async def app_access_session(request: Request) -> Optional[AppSession]:
    """Bearer 若是有效的 App access，返回解析后的会话；否则 None。

    只认 access（refresh 不在这里校验，它只能打 /api/app/auth/refresh）。
    库未就绪时按「没带令牌」处理：启动那几秒各门给 401 / 503 的原语义不变。
    """
    token = _bearer_token(request)
    if not token:
        return None
    try:
        return await app_auth.resolve_access(token)
    except app_auth.AppAuthError:
        logger.warning("App 令牌校验时数据库未就绪", exc_info=True)
        return None


async def _app_admin_identity(request: Request) -> Optional[SessionIdentity]:
    """App 超管令牌 → 管理端身份；员工令牌不在这条路上（返回 None）。"""
    session = await app_access_session(request)
    if session is None or session.subject_kind != app_auth.SUBJECT_ADMIN:
        return None
    # 会话标识带 `app:` 前缀：审计列（如 workbench 的会话 id）据此区分
    # 「浏览器 cookie 会话」与「App 令牌会话」，排水时不会互相当成同一个。
    return SessionIdentity.admin(f"app:{session.id}")


async def _app_staff_identity(request: Request) -> Optional[SessionIdentity]:
    """App 员工令牌 → 员工身份；管理员令牌 / 已离职的员工都返回 None。"""
    session = await app_access_session(request)
    if session is None or session.subject_kind != app_auth.SUBJECT_STAFF:
        return None
    if session.employee_id is None:
        return None
    employee = await app_auth.staff_employee(session.employee_id)
    if employee is None:
        return None
    return SessionIdentity.staff(employee, f"app:{session.id}")


def warn_if_admin_open() -> None:
    """未初始化认证时在启动日志中告警。"""
    global _warned_open_admin
    if settings.ADMIN_API_KEY or _warned_open_admin:
        return
    _warned_open_admin = True
    logger.warning(
        "⚠️ 认证未初始化：请访问 /login 完成首次设置。"
        "在初始化前，写接口仍对局域网开放（若无 ADMIN_API_KEY）。"
    )


async def verify_admin_token(
    request: Request,
    authorization: Optional[str] = Header(None),
    x_admin_token: Optional[str] = Header(None),
) -> bool:
    """校验 Session Cookie、API Token 或过渡期 ADMIN_API_KEY。"""
    session_id = request.cookies.get(settings.SESSION_COOKIE_NAME)
    if await auth_service.validate_session_id(session_id):
        return True

    bearer_token = _bearer_token(request)
    provided = x_admin_token or bearer_token
    if provided and await auth_service.validate_api_token(provided):
        return True
    # App 超管令牌与 API Token 都是 Bearer：API Token 没命中时再按 App 会话查一次。
    # 员工令牌在这里必须落空（下面的 subject_kind 判断），否则员工 App 令牌就能直接
    # 打管理端 router —— 这是 ADR 0172 明令禁止的越权。
    app_session = await app_access_session(request)
    if app_session is not None and app_session.subject_kind == app_auth.SUBJECT_ADMIN:
        return True
    if settings.ADMIN_API_KEY and provided == settings.ADMIN_API_KEY:
        logger.warning("ADMIN_API_KEY 已弃用，请改用 Web 登录或 api_token")
        return True

    if (
        not await auth_service.is_initialized()
        and not settings.ADMIN_API_KEY
        and settings.ALLOW_UNAUTH_SETUP_FROM_LOCALHOST
        and request.client is not None
        and request.client.host in ("127.0.0.1", "::1")
    ):
        return True

    raise HTTPException(status_code=401, detail="未授权")


@dataclass(frozen=True)
class WsIdentity:
    """一条 WebSocket 连接的身份：鉴权方式 +（员工会话才有的）员工 id。"""

    auth: str
    employee_id: Optional[int] = None


# 连接可以用 `?identity=` 显式声明自己带的是哪套凭据。取值只有这两个——声明
# **只决定拿哪份凭据去验**，绝不放宽校验本身：声明 staff 时管理端 cookie / token
# 一律不看，没有有效员工会话就拒绝连接（fail-closed），反之亦然。认不出的值也拒绝，
# 不静默退回旧优先级——那会让拼错的声明悄悄拿到管理端身份。
# HTTP 面的 `require_any_identity_session` 用同一对取值（`IDENTITY_*`，定义在文件顶部）。
WS_IDENTITY_STAFF = IDENTITY_STAFF
WS_IDENTITY_ADMIN = IDENTITY_ADMIN
_WS_IDENTITY_PARAM = "identity"


async def _ws_app_identity(websocket, kind: str) -> Optional[WsIdentity]:
    """`?app_token=` 的 App access（ADR 0172）。

    主体不匹配（员工令牌走管理端 / 超管令牌走员工端）、令牌过期或被撤销，一律
    None —— 这里和 HTTP 面一样按 `subject_kind` 分岔，不做「先当员工试试」的猜测。
    """
    token = websocket.query_params.get("app_token")
    if not token:
        return None
    try:
        session = await app_auth.resolve_access(token)
    except app_auth.AppAuthError:
        return None
    if session is None or session.subject_kind != kind:
        return None
    if kind == app_auth.SUBJECT_STAFF:
        if session.employee_id is None:
            return None
        employee = await app_auth.staff_employee(session.employee_id)
        if not employee:
            return None
        return WsIdentity(auth="staff", employee_id=employee.get("id"))
    return WsIdentity(auth="app")


async def _admin_ws_identity(websocket) -> Optional[WsIdentity]:
    """管理端凭据：Session Cookie 优先，其次 `?token=` 的 API Token，最后 App 超管令牌。"""
    session_id = websocket.cookies.get(settings.SESSION_COOKIE_NAME)
    if await auth_service.validate_session_id(session_id):
        return WsIdentity(auth="session")

    token = websocket.query_params.get("token")
    if token and await auth_service.validate_api_token(token):
        return WsIdentity(auth="api_token")

    return await _ws_app_identity(websocket, app_auth.SUBJECT_ADMIN)


async def _staff_ws_identity(websocket) -> Optional[WsIdentity]:
    """员工 Session Cookie 优先，其次 `?app_token=` 的 App 员工令牌。"""
    staff_session_id = websocket.cookies.get(settings.STAFF_SESSION_COOKIE_NAME)
    employee = None
    if staff_session_id:
        try:
            from main import employee_accounts
        except ImportError:
            employee_accounts = None
        if employee_accounts is not None:
            employee = await employee_accounts.get_staff_session(staff_session_id)
    if employee is not None:
        # 取不到 id 也照样算 staff（fail-closed：hub 侧对没有 employee_id 的
        # 员工连接不派发任何 scope 带 employee_id 的 nudge，只给全店级事件）。
        return WsIdentity(auth="staff", employee_id=employee.get("id"))
    return await _ws_app_identity(websocket, app_auth.SUBJECT_STAFF)


async def identify_ws(websocket) -> Optional[WsIdentity]:
    """校验 WebSocket 连接并解析出「这条连接是谁」：鉴权方式 + 员工 id。

    优先级：**显式声明 > Session Cookie > `?token=` API Token > 员工 Session Cookie
    > `?app_token=` 的 App 令牌**（App 令牌按主体分两支：超管走管理端、员工走员工端）。

    显式声明（`?identity=staff|admin`）是「这台浏览器同时持两套 cookie 时用哪一份」的
    答案：员工端页面的连接声明自己是员工，于是不会被管理端 cookie 顶掉（那会让
    `allowed_topics` 全开、`_staff_owns_scope` 失效）。声明**只选凭据、不给身份**——
    声明的那一支验不过就拒绝连接，不回落到另一支。不带声明时优先级一个字不变。

    员工那一支必须把 employee_id 一起带出来：实时 hub 靠它做归属隔离（只给本人派发
    scope 里带 employee_id 的 nudge），而身份只能在这里——连接建立时、cookie 验过
    之后——定下来，绝不能听客户端在 subscribe 里自报。

    认不出来返回 None（端点据此 4401 关闭）。
    """
    declared = websocket.query_params.get(_WS_IDENTITY_PARAM)
    if declared is not None:
        declared = declared.strip().lower()
        if declared == WS_IDENTITY_STAFF:
            return await _staff_ws_identity(websocket)
        if declared == WS_IDENTITY_ADMIN:
            return await _admin_ws_identity(websocket)
        return None

    identity = await _admin_ws_identity(websocket)
    if identity is not None:
        return identity
    return await _staff_ws_identity(websocket)


async def authenticate_ws(websocket) -> Optional[str]:
    """校验 WebSocket 连接：显式声明（`?identity=`）优先，其余按 Session Cookie →
    `?token=` API Token → 员工 Session Cookie 的优先级（见 `identify_ws`）。

    返回鉴权方式（"session" / "api_token" / "app" / "staff"），全部失败返回 None。

    只关心鉴权方式时用它；需要员工的 employee_id 做归属隔离时用 `identify_ws`
    ——两者解析路径是同一份代码，不会各查一次库、更不会给出不一致的身份。
    """
    identity = await identify_ws(websocket)
    return None if identity is None else identity.auth


async def require_session(request: Request) -> str:
    """管理端会话标识：cookie 优先，其次 App **超管** access。

    返回值进审计列（例如 workbench 的会话 id）：App 令牌会话带 `app:` 前缀，
    一眼能看出这条记录是浏览器还是 App 写的。员工令牌在这道门上必须 401。
    """
    session_id = request.cookies.get(settings.SESSION_COOKIE_NAME)
    if await auth_service.validate_session_id(session_id):
        return session_id
    app_session = await app_access_session(request)
    if app_session is not None and app_session.subject_kind == app_auth.SUBJECT_ADMIN:
        return f"app:{app_session.id}"
    raise HTTPException(status_code=401, detail="需要登录")


async def require_app_session(request: Request) -> AppSession:
    """App 令牌门的依赖：只认 `Authorization: Bearer` 的有效 access。

    返回解析后的会话（主体、设备信息、过期时间）。没有令牌、令牌无效/过期/
    被撤销一律 401 —— 这里不分管理端/员工端，主体由调用方按
    `session.subject_kind` 自己判断。
    """
    session = await app_access_session(request)
    if session is None:
        raise HTTPException(status_code=401, detail="需要登录")
    return session


def _staff_accounts():
    """员工账号服务：`main` 启动时装配（测试里也会替换它）。

    真正会撞上「还没装配好」的是**服务刚起的那几秒**：那时候 `main.employee_accounts`
    还是 None，员工手机上第一条请求就落在这一支。这里给 503（稍后再试）而不是 500 ——
    这不是代码错。`ImportError` 那一支才是「没经由 main 起」的场景（命令行脚本）。
    """
    try:
        from main import employee_accounts
    except ImportError:  # pragma: no cover - 只在不经由 main 起的脚本里发生
        employee_accounts = None
    if employee_accounts is None:
        raise HTTPException(status_code=503, detail="员工账号服务未就绪（服务正在启动）")
    return employee_accounts


async def require_staff_identity(request: Request) -> SessionIdentity:
    """员工会话的身份值（ADR 0170）：只投影 id / 姓名 / 管理能力开关。

    边界层（`api/workbench_boundary.py`）要记「这套 cookie 的会话 id」，员工整行
    不再随依赖返回值扩散（身份证号、工资、健康证日期）。拒绝语义保持不变：服务
    未装配先 503，cookie 无效 401「需要员工登录」。
    """
    staff_session = request.cookies.get(settings.STAFF_SESSION_COOKIE_NAME)
    if staff_session:
        accounts = _staff_accounts()
        employee = await accounts.get_staff_session(staff_session)
        if employee is not None:
            return SessionIdentity.staff(employee, staff_session)
    # 没有有效 cookie 时再看 App 员工令牌；管理端 App 令牌在这道门上不算身份。
    identity = await _app_staff_identity(request)
    if identity is not None:
        return identity
    # 带 Bearer 却没过（典型：超管 App 令牌）：401，不泄露「令牌有效但主体不对」；
    # 也不该因为员工账号服务没装配而报 503。
    if _bearer_token(request) is None:
        # 完全没凭据：走一次装配检查，保留「服务刚起 → 503」的旧契约；装配好了
        # 才是未登录的 401。App 员工令牌自带员工账号服务，不依赖这次装配。
        _staff_accounts()
    raise HTTPException(status_code=401, detail="需要员工登录")


async def require_staff_session(request: Request) -> SessionIdentity:
    """员工会话（手机端那个 cookie）：历史名字，现在返回身份值。

    身份本身在公共层（`services.identity.accounts`）：排班不该 import 卫生的路由模块
    去蹭它那个同名依赖 —— `tests/test_scheduling.py` 的分层测试盯的就是这条边界。
    """
    return await require_staff_identity(request)


async def _admin_session_identity(request: Request) -> Optional[SessionIdentity]:
    """管理端会话：Session Cookie 优先，其次 App 超管令牌。认不出返回 None。"""
    admin_session = request.cookies.get(settings.SESSION_COOKIE_NAME)
    if await auth_service.validate_session_id(admin_session):
        return SessionIdentity.admin(admin_session)
    return await _app_admin_identity(request)


async def _staff_session_identity(request: Request) -> Optional[SessionIdentity]:
    """员工会话（手机端那个 cookie）。认不出返回 None。

    没有员工 cookie 时**不碰**员工账号服务：未登录访客拿到的是 401，而不是服务刚起、
    `main.employee_accounts` 还没装配那几秒的 503。
    """
    staff_session = request.cookies.get(settings.STAFF_SESSION_COOKIE_NAME)
    if staff_session:
        accounts = _staff_accounts()
        employee = await accounts.get_staff_session(staff_session)
        if employee is not None:
            return SessionIdentity.staff(employee, staff_session)
    return await _app_staff_identity(request)


async def require_any_identity_session(request: Request) -> SessionIdentity:
    """「任一身份」门：管理端会话或员工会话，任一有效即放行（产出 `SessionIdentity`）。

    账号源走公共层 —— 配方（票 07）与备货计划
    （票 08）的读接口要用它，不该为了一个依赖 import 卫生的路由模块。判定顺序与
    CSRF 拦截、WS 身份那几处一致：两套 cookie 都在时**管理端优先**。返回值是
    `SessionIdentity`（ADR 0170），不再是包着员工整行的 dict。

    **显式声明（`?identity=staff|admin`）是「这台浏览器同时持两套 cookie 时按谁看」的
    答案**（形状照 WS 的 `identify_ws`）：店里那台共用电脑上两套 cookie 都在，员工页按
    默认优先级会被管理端顶掉 —— 他记的一笔归属成管理端、明细里还能看到全店。声明
    **只选凭据、不给身份**（fail-closed）：声明的那一支验不过就是 401，不回落到另一支；
    不带声明时优先级逐字不变（KDS / curl / 脚本照常）。

    拒绝时是 401「未授权」（与 `verify_admin_token` 同一个 body），不是「需要登录」
    —— 契约测试用这个 body 把「鉴权门拒绝」与业务自己的 401 分开。没带员工 cookie
    时不碰员工账号服务，所以服务刚起、`main.employee_accounts` 还没装配的那几秒，
    未登录访客拿到的是 401 而不是 503。
    """
    declared = request.query_params.get(_HTTP_IDENTITY_PARAM)
    if declared is not None:
        declared = declared.strip().lower()
        if declared == IDENTITY_STAFF:
            identity = await _staff_session_identity(request)
        elif declared == IDENTITY_ADMIN:
            identity = await _admin_session_identity(request)
        else:
            identity = None
        if identity is None:
            raise HTTPException(status_code=401, detail="未授权")
        return identity

    identity = await _admin_session_identity(request)
    if identity is not None:
        return identity
    identity = await _staff_session_identity(request)
    if identity is not None:
        return identity
    raise HTTPException(status_code=401, detail="未授权")
