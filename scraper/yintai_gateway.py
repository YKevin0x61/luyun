#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""移动银台业务会话网关：登录一次，采集器与 API 共用。

2026-12-13 实测：``getaccesstokenforinside`` 换票只能拿到设备票据；
``querypointlist`` / ``itemlist`` 这些业务接口要的是 ``mobiledevices/login``
建立的**业务会话**。只换票会一直回「请先登录」，换票本身却永远成功，
所以只看换票结果会误判成「凭据有效」。

一次完整登录要打 regdev / getversion / token / archupdate / login，
每个采集轮次都做一遍既慢，又会让门店设备列表反复登记（登录带 devId）。
这里做成进程内缓存：

- 按凭据指纹（base_url / user_name / password / dev_id）缓存登录结果；
- 同指纹登录失败后冷却 ``relogin_interval`` 秒，避免每轮采集都重打登录
  （门店登录接口连续失败可能触发风控）；
- 用 ``asyncio.Lock`` 串行化，采集器与菜品状态 API 同时缺会话时只登录一次。

注意：缓存的是**会话**而不是 access_token。access_token 会过期，但业务会话
是否还在只有请求业务接口才知道；客户端收到「请先登录」时会带着新凭据
重登一次（见 ``YintaiClient`` 的 ``relogin`` 回调）。
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Optional

from scraper.yintai_auth import YintaiSession as YintaiAuthSession, login_yintai
from scraper.yintai_client import YintaiAuthError, YintaiCredentials

logger = logging.getLogger(__name__)

#: ``CredentialBundle.extra`` 里移动银台配置所在的键
LOGIN_SECTION = "yintai"


def _section(bundle: Any) -> dict[str, Any]:
    section = (getattr(bundle, "extra", None) or {}).get(LOGIN_SECTION) or {}
    return section if isinstance(section, dict) else {}


def _login_params(bundle: Any) -> dict[str, str]:
    """从凭据里取完整登录所需的四项；缺任何一项都抛 ``YintaiAuthError``。"""
    section = _section(bundle)
    base_url = str(section.get("base_url") or "").rstrip("/")
    user_name = str(section.get("user_name") or getattr(bundle, "phone", "") or "")
    password = str(section.get("password") or getattr(bundle, "password", "") or "")
    if not base_url or not user_name or not password:
        missing = [
            key
            for key, value in (
                ("base_url", base_url),
                ("user_name", user_name),
                ("password", password),
            )
            if not value
        ]
        raise YintaiAuthError(
            "缺少移动银台账号登录参数：" + ", ".join(missing)
            + "（完整登录需要 base_url / user_name / password；只有三件套时无法重建业务会话）"
        )
    return {
        "base_url": base_url,
        "user_name": user_name,
        "password": password,
        "dev_id": str(section.get("dev_id") or "").strip(),
    }


def has_login_params(bundle: Any) -> bool:
    """凭据里是否有完整登录需要的 base_url / user_name / password。"""
    try:
        _login_params(bundle)
    except YintaiAuthError:
        return False
    return True


def _fingerprint(bundle: Any) -> tuple[str, str, str]:
    """凭据指纹：账号或门店变化才重新登录。

    刻意不含 ``dev_id``：登录会自动注册设备并回写新的 devId，把它算进指纹
    会让同一账号登录一次就失效一次（每次取凭据都是新对象）。
    """
    params = _login_params(bundle)
    return (params["base_url"], params["user_name"], params["password"])


def credentials_from_session(session: YintaiAuthSession) -> YintaiCredentials:
    """把登录会话转成取数客户端要的三件套。"""
    return YintaiCredentials(
        base_url=session.base_url,
        dev_id=session.dev_id,
        access_key=session.access_key,
        access_token=session.access_token,
        dev_code=session.dev_code,
        user_id=session.user_id,
    )


class YintaiGateway:
    """进程级登录缓存；一个实例对应一个门店。"""

    def __init__(self, *, relogin_interval: float = 60.0) -> None:
        self._lock = asyncio.Lock()
        self._session: Optional[YintaiAuthSession] = None
        self._fingerprint: Optional[tuple[str, str, str]] = None
        self._failure_fingerprint: Optional[tuple[str, str, str]] = None
        self._failure_at = 0.0
        self._failure_message = ""
        self._relogin_interval = relogin_interval

    @property
    def relogin_interval(self) -> float:
        return self._relogin_interval

    async def session_for(self, bundle: Any, *, force: bool = False) -> YintaiAuthSession:
        """返回已登录会话；``force=True`` 忽略缓存重登（客户端自愈用）。"""
        fingerprint = _fingerprint(bundle)
        async with self._lock:
            if not force and self._session is not None and self._fingerprint == fingerprint:
                return self._session
            if (
                not force
                and self._failure_fingerprint == fingerprint
                and time.monotonic() - self._failure_at < self._relogin_interval
            ):
                remaining = int(self._relogin_interval - (time.monotonic() - self._failure_at)) + 1
                raise YintaiAuthError(
                    f"移动银台登录失败后冷却中（约 {remaining} 秒后再试）：{self._failure_message}"
                )
            params = _login_params(bundle)
            dev_id = params.pop("dev_id") or None
            try:
                session = await login_yintai(**params, dev_id=dev_id)
            except Exception as exc:  # noqa: BLE001 - 登录失败统一成鉴权错误，供上层重试/退避
                self._failure_fingerprint = fingerprint
                self._failure_at = time.monotonic()
                self._failure_message = str(exc)
                logger.error("❌ 移动银台登录失败：%s", exc)
                raise YintaiAuthError(f"移动银台登录失败：{exc}") from exc
            self._session = session
            self._fingerprint = fingerprint
            self._failure_fingerprint = None
            self._failure_message = ""
            # 复用已登记的 devId，避免每次登录都新注册设备、让门店设备号无限增长
            section = _section(bundle)
            if session.dev_id and section.get("dev_id") != session.dev_id:
                section["dev_id"] = session.dev_id
            logger.info(
                "✅ 移动银台业务会话已建立：user=%s devCode=%s",
                session.user_name,
                session.dev_code,
            )
            return session

    async def credentials_for(self, bundle: Any, *, force: bool = False) -> YintaiCredentials:
        """登录并转成 ``YintaiClient`` 需要的凭据。"""
        return credentials_from_session(await self.session_for(bundle, force=force))

    def invalidate(self) -> None:
        """丢掉缓存会话；下次 ``session_for`` 必定重登。"""
        self._session = None
        self._fingerprint = None


_gateway: Optional[YintaiGateway] = None


def get_gateway() -> YintaiGateway:
    """进程级单例：采集器、菜品状态 API 共用同一份登录会话。"""
    global _gateway
    if _gateway is None:
        _gateway = YintaiGateway()
    return _gateway


__all__ = [
    "LOGIN_SECTION",
    "YintaiGateway",
    "credentials_from_session",
    "get_gateway",
    "has_login_params",
]
