#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""登录失败限流：员工按「IP + 手机号」两维，超管按 IP。

**一处定义、两处使用**：管理端 cookie 登录（api/auth.py）、员工 cookie 登录
（api/hygiene.py）与 App 令牌登录（api/app_auth.py）共用这里的桶。各写一份的话，
攻击者换一个入口就能绕开另一个入口的计数——同一部手机在 App 上试 5 次、在网页上
再试 5 次，等于把上限翻倍。

桶是进程内状态（与既有实现一致，单 worker 部署下够用）；桶键与阈值见下，
窗口 60 秒。纯函数 + 模块级 dict，不依赖 FastAPI，避免 api 层互相 import。
"""

from __future__ import annotations

import logging
import time
from collections import defaultdict
from typing import Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)

# 员工：只按 IP 会被分布式绕过，只按手机号会被人拿来锁死同事的账号，两把尺子都要。
STAFF_WINDOW_SECONDS = 60
STAFF_MAX_PER_IP = 10
STAFF_MAX_PER_PHONE = 5
# 限流表的键数上限。模块级 dict 没有上限的话，攻击者用大量不同 IP / 手机号各失败
# 一次就能把它撑起来（每键约 200 字节，百万级就是几百 MB），而单 worker 进程扛不住。
STAFF_MAX_TRACKED_KEYS = 5000

# 超管：IP 一维即可（账号只有一个，不存在撞库面）。
ADMIN_WINDOW_SECONDS = 60
ADMIN_MAX_PER_IP = 5

staff_failures: Dict[str, List[float]] = defaultdict(list)
admin_failures: Dict[str, List[float]] = defaultdict(list)


def prune(
    buckets: Dict[str, List[float]],
    now: float,
    *,
    window_seconds: float,
    max_tracked: int,
) -> None:
    """表太大时清掉窗口外的键；仍然过大就按最旧淘汰到 80% 水位。

    淘汰而不是整体清空：清空会把正在被限流的桶（包括受害者账号）一起重置，
    等于给攻击者一次重置全场计数的机会。
    """
    if len(buckets) < max_tracked:
        return
    stale = [
        key
        for key, stamps in buckets.items()
        if not any(now - ts < window_seconds for ts in stamps)
    ]
    for key in stale:
        buckets.pop(key, None)
    if len(buckets) >= max_tracked:
        ordered = sorted(
            buckets.items(),
            key=lambda item: max(item[1]) if item[1] else 0.0,
        )
        target = int(max_tracked * 0.8)
        for key, _stamps in ordered[: max(0, len(ordered) - target)]:
            buckets.pop(key, None)
        logger.warning(
            "登录限流表超过 %s 个键，已按最旧淘汰到 %s 个", max_tracked, len(buckets)
        )


def check(
    buckets: Dict[str, List[float]],
    keys: Iterable[str],
    limits: Iterable[int],
    *,
    window_seconds: float,
    now: Optional[float] = None,
) -> Optional[str]:
    """超限时返回命中的桶键，否则 None（不抛异常，异常由调用方按层决定）。

    顺手把窗口外的旧时间戳裁掉，桶里只留本次窗口内的失败。
    """
    moment = time.time() if now is None else now
    for key, limit in zip(list(keys), list(limits)):
        recent = [ts for ts in buckets.get(key, []) if moment - ts < window_seconds]
        if recent:
            buckets[key] = recent
        else:
            buckets.pop(key, None)
        if len(recent) >= limit:
            return key
    return None


def record(
    buckets: Dict[str, List[float]],
    keys: Iterable[str],
    *,
    now: Optional[float] = None,
) -> None:
    moment = time.time() if now is None else now
    for key in keys:
        buckets[key].append(moment)


def clear(buckets: Dict[str, List[float]], keys: Iterable[str]) -> None:
    for key in keys:
        buckets.pop(key, None)
