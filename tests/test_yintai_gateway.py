#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""移动银台业务会话网关：登录缓存、指纹失效、失败冷却。"""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from scraper.yintai_client import YintaiAuthError
from scraper.yintai_gateway import (
    YintaiGateway,
    credentials_from_session,
    has_login_params,
)


class _Bundle:
    """最小 CredentialBundle：只需要 ``extra.yintai`` 与可选的 phone/password。"""

    def __init__(self, *, phone: str = "", password: str = "", **overrides) -> None:
        self.phone = phone
        self.password = password
        section = {
            "base_url": "https://shop.example.com",
            "user_name": "u",
            "password": "p",
            "dev_id": "dev-1",
        }
        section.update(overrides)
        self.extra = {"yintai": section}


def _session(**overrides) -> SimpleNamespace:
    values = {
        "base_url": "https://shop.example.com",
        "dev_id": "dev-1",
        "dev_code": "161",
        "access_key": "ak-1",
        "access_token": "at-1",
        "user_id": "u-1",
        "user_name": "u",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _fake_login(result):
    """返回一个记录调用次数的异步登录替身；``result`` 可以是异常实例。"""
    calls = []

    async def fake(base_url, *, user_name, password, dev_id=None, **kwargs):
        calls.append({
            "base_url": base_url,
            "user_name": user_name,
            "password": password,
            "dev_id": dev_id,
        })
        if isinstance(result, Exception):
            raise result
        return result

    return fake, calls


class LoginParamsTest(unittest.TestCase):
    def test_full_login_params_are_detected(self):
        self.assertTrue(has_login_params(_Bundle()))

    def test_triple_only_bundle_is_not_loginable(self):
        bundle = _Bundle()
        bundle.extra["yintai"].pop("password")
        bundle.extra["yintai"].pop("user_name")
        self.assertFalse(has_login_params(bundle))

    def test_phone_and_password_on_bundle_are_accepted(self):
        bundle = _Bundle(phone="13800000000", password="secret")
        bundle.extra["yintai"].pop("user_name")
        bundle.extra["yintai"].pop("password")
        self.assertTrue(has_login_params(bundle))

    def test_credentials_from_session(self):
        creds = credentials_from_session(_session())
        self.assertEqual(creds.base_url, "https://shop.example.com")
        self.assertEqual(creds.access_token, "at-1")
        self.assertEqual(creds.dev_code, "161")


class YintaiGatewayTest(unittest.IsolatedAsyncioTestCase):
    async def test_first_call_logs_in_and_caches(self):
        fake, calls = _fake_login(_session())
        gateway = YintaiGateway()
        with patch("scraper.yintai_gateway.login_yintai", fake):
            first = await gateway.session_for(_Bundle())
            second = await gateway.session_for(_Bundle())

        self.assertEqual(len(calls), 1)
        self.assertIs(first, second)
        self.assertEqual(calls[0]["dev_id"], "dev-1")

    async def test_force_relogs_in(self):
        fake, calls = _fake_login(_session())
        gateway = YintaiGateway()
        with patch("scraper.yintai_gateway.login_yintai", fake):
            await gateway.session_for(_Bundle())
            await gateway.session_for(_Bundle(), force=True)

        self.assertEqual(len(calls), 2)

    async def test_fingerprint_change_logs_in_again(self):
        fake, calls = _fake_login(_session())
        gateway = YintaiGateway()
        first = _Bundle()
        first.extra["yintai"]["password"] = "p1"
        second = _Bundle()
        second.extra["yintai"]["password"] = "p2"
        with patch("scraper.yintai_gateway.login_yintai", fake):
            await gateway.session_for(first)
            await gateway.session_for(second)

        self.assertEqual(len(calls), 2)

    async def test_triple_only_bundle_raises_before_login(self):
        fake, calls = _fake_login(_session())
        bundle = _Bundle()
        bundle.extra["yintai"].pop("password")
        bundle.extra["yintai"].pop("user_name")
        gateway = YintaiGateway()
        with patch("scraper.yintai_gateway.login_yintai", fake):
            with self.assertRaises(YintaiAuthError):
                await gateway.session_for(bundle)

        self.assertEqual(calls, [])

    async def test_failure_cooldown_blocks_immediate_retry(self):
        fake, calls = _fake_login(RuntimeError("门店登录接口 500"))
        gateway = YintaiGateway(relogin_interval=60.0)
        with patch("scraper.yintai_gateway.login_yintai", fake):
            with self.assertRaises(YintaiAuthError) as first:
                await gateway.session_for(_Bundle())
            with self.assertRaises(YintaiAuthError) as second:
                await gateway.session_for(_Bundle())

        self.assertEqual(len(calls), 1, "冷却期内不应重复打登录")
        self.assertIn("冷却中", str(second.exception))
        self.assertIn("500", str(first.exception))

    async def test_success_after_cooldown_clears_failure(self):
        fake, calls = _fake_login(RuntimeError("boom"))
        gateway = YintaiGateway(relogin_interval=0.0)
        with patch("scraper.yintai_gateway.login_yintai", fake):
            with self.assertRaises(YintaiAuthError):
                await gateway.session_for(_Bundle())

        fake_ok, calls_ok = _fake_login(_session())
        with patch("scraper.yintai_gateway.login_yintai", fake_ok):
            session = await gateway.session_for(_Bundle())

        self.assertEqual(session.dev_code, "161")
        self.assertEqual(len(calls_ok), 1)

    async def test_login_writes_back_registered_dev_id(self):
        fake, _calls = _fake_login(_session(dev_id="new-dev"))
        bundle = _Bundle()
        gateway = YintaiGateway()
        with patch("scraper.yintai_gateway.login_yintai", fake):
            await gateway.session_for(bundle)

        self.assertEqual(bundle.extra["yintai"]["dev_id"], "new-dev")

    async def test_credentials_for_uses_cached_session(self):
        fake, calls = _fake_login(_session())
        gateway = YintaiGateway()
        with patch("scraper.yintai_gateway.login_yintai", fake):
            creds = await gateway.credentials_for(_Bundle())
            await gateway.credentials_for(_Bundle())

        self.assertEqual(len(calls), 1)
        self.assertEqual(creds.access_key, "ak-1")
        self.assertEqual(creds.access_token, "at-1")

    async def test_invalidate_forces_next_login(self):
        fake, calls = _fake_login(_session())
        gateway = YintaiGateway()
        with patch("scraper.yintai_gateway.login_yintai", fake):
            await gateway.session_for(_Bundle())
            gateway.invalidate()
            await gateway.session_for(_Bundle())

        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()