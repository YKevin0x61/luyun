#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「自定义消息」定时任务：自己填文字 / 传一张图，可在指定日期只发一次。

覆盖三处**外部行为**，不测内部调用顺序：

* 图片上传：按字节识别类型、压到企微 2MB 以内、落盘后能按 id 读回；
* 任务与预览：文字与图片可以同时填，预览同时给回两样；
* 调度：指定日期按**日历日**命中、同一天同一个点只发一次、发完自动停用。
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import tempfile
import unittest
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from config import settings
from database import CHINA_TZ, DatabaseManager
from services.wecom_outbox import RenderedDelivery, WeComOutbox
from services.wecom_push_images import (
    MAX_PUSH_IMAGE_BYTES,
    PushImageError,
    PushImageStore,
    fit_push_image,
    push_image_store,
    referenced_image_ids,
    render_custom_message,
    reset_push_image_store,
    sweep_push_image_orphans,
)
from services.wecom_push_service import (
    WeComPushService,
    encrypt_webhook_url,
    mask_webhook_url,
    wecom_push_service,
)
from services.wecom_push_slots import ScheduleSlot, normalize_date, parse_slots
from services.wecom_push_topics import TOPIC_CUSTOM_MESSAGE, PushTrigger
from tests.test_wecom_push_jobs_api import (
    API_PREFIX,
    WEBHOOK_URL,
    WecomAdmin,
    _create_channel,
    _subscribe,
)

ADMIN_USERNAME = "admin"
ADMIN_PASSWORD = "password123"


def _png_bytes(width=320, height=200, *, noise=False) -> bytes:
    """一张能用的 PNG。noise=True 时随机像素，压不小 —— 用来验证「压到 2MB 以内」。"""
    if noise:
        import os

        image = Image.frombytes("RGB", (width, height), os.urandom(width * height * 3))
    else:
        image = Image.new("RGB", (width, height), (200, 60, 40))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.fixture
def api(tmp_path):
    old = settings.DATABASE_DIR
    settings.DATABASE_DIR = str(tmp_path)
    reset_push_image_store()
    import main as main_module

    with TestClient(main_module.app) as client:
        init = client.post(
            "/api/auth/init",
            json={
                "username": ADMIN_USERNAME,
                "password": ADMIN_PASSWORD,
                "confirm_password": ADMIN_PASSWORD,
            },
        )
        assert init.status_code == 200, init.text
        login = client.post(
            "/api/auth/login",
            json={
                "username": ADMIN_USERNAME,
                "password": ADMIN_PASSWORD,
                "remember": False,
                "issue_api_token": True,
            },
        )
        assert login.status_code == 200, login.text
        session_id = client.cookies.get(settings.SESSION_COOKIE_NAME)
        assert session_id, "登录必须下发会话 cookie"
        yield WecomAdmin(client, session_id, login.json()["api_token"])
    settings.DATABASE_DIR = old
    reset_push_image_store()


def _upload(api: WecomAdmin, data: bytes, name="photo.png", mime="image/png"):
    return api.as_session("POST", f"{API_PREFIX}/images", files={"file": (name, data, mime)})


def _custom_job(api: WecomAdmin, **overrides) -> dict:
    payload = {
        "name": "周末提醒",
        "topic_id": "custom_message",
        "params": {"text": "今天记得领料"},
        "slots": [{"date": "2099-12-01", "time": "09:00"}],
        "enabled": True,
        "notes": "",
    }
    payload.update(overrides)
    resp = api.as_session("POST", f"{API_PREFIX}/jobs", json=payload)
    assert resp.status_code == 200, resp.text
    return resp.json()["job"]


# ── 图片上传 ────────────────────────────────────────────────────────────────


def test_uploaded_image_can_be_fetched_back_by_id(api):
    resp = _upload(api, _png_bytes())

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["success"] is True
    assert len(body["image_id"]) == 32
    assert body["url"] == f"{API_PREFIX}/images/{body['image_id']}"
    assert body["byte_length"] <= MAX_PUSH_IMAGE_BYTES

    fetched = api.as_session("GET", body["url"])

    assert fetched.status_code == 200, fetched.text
    assert fetched.headers["content-type"].startswith("image/")
    assert "private" in fetched.headers["cache-control"]
    # 服务器统一重编码成 JPEG：回来的字节能解码、尺寸不变形。
    image = Image.open(io.BytesIO(fetched.content))
    assert image.size == (320, 200)


def test_a_non_image_upload_is_rejected(api):
    resp = _upload(api, b"<svg><script>alert(1)</script></svg>", "a.svg", "image/svg+xml")

    assert resp.status_code == 400
    assert "图片" in resp.json()["detail"]


def test_an_oversized_upload_is_rejected_with_413(api):
    payload = b"\x89PNG\r\n\x1a\n" + b"0" * (10 * 1024 * 1024)

    resp = _upload(api, payload)

    assert resp.status_code == 413, resp.text


def test_a_big_photo_is_compressed_before_it_is_stored(api):
    """>2MB 的原图在**上传时**就压好：存一张发不出去的图没有意义。"""
    large = _png_bytes(1400, 1000, noise=True)
    assert len(large) > MAX_PUSH_IMAGE_BYTES

    resp = _upload(api, large)

    assert resp.status_code == 200, resp.text
    assert resp.json()["byte_length"] <= MAX_PUSH_IMAGE_BYTES


def test_reading_an_unknown_image_is_a_404(api):
    resp = api.as_session("GET", f"{API_PREFIX}/images/{'0' * 32}")

    assert resp.status_code == 404


# ── 任务与预览 ──────────────────────────────────────────────────────────────


def test_custom_message_needs_text_or_image(api):
    resp = api.as_session(
        "POST",
        f"{API_PREFIX}/jobs",
        json={
            "name": "空的",
            "topic_id": "custom_message",
            "params": {"text": "", "image_id": ""},
            "slots": [{"date": "2099-12-01", "time": "09:00"}],
            "enabled": True,
            "notes": "",
        },
    )

    assert resp.status_code == 400
    assert "文字和图片至少填一样" in resp.json()["detail"]


def test_a_custom_job_keeps_both_the_text_and_the_image(api):
    image_id = _upload(api, _png_bytes()).json()["image_id"]

    job = _custom_job(api, params={"text": "今天记得领料", "image_id": image_id})

    assert job["topic_id"] == "custom_message"
    assert job["params"] == {"text": "今天记得领料", "image_id": image_id}
    # 指定日期 = 一次性：卡片据此显示「已完成（一次性）」而不是每天的时间徽章。
    assert job["slots"] == [{"weekday": None, "time": "09:00", "date": "2099-12-01"}]
    assert job["schedule_labels"] == ["2099-12-01 09:00"]
    assert job["one_off"] is True
    assert job["one_off_finished"] is False


def test_preview_returns_the_text_and_the_image_together(api):
    image_id = _upload(api, _png_bytes()).json()["image_id"]
    job = _custom_job(api, params={"text": "今天记得领料", "image_id": image_id})

    preview = api.as_session("POST", f"{API_PREFIX}/jobs/{job['id']}/preview").json()

    assert preview["has_text"] is True
    assert preview["has_image"] is True
    assert preview["content"] == "今天记得领料"
    assert preview["image_data_url"].startswith("data:image/")
    assert preview["chunk_count"] == 2, "一张图 + 一段话 = 两条消息"
    assert preview["within_limit"] is True


def test_preview_of_an_image_only_job_has_no_text(api):
    image_id = _upload(api, _png_bytes()).json()["image_id"]
    job = _custom_job(api, params={"text": "", "image_id": image_id})

    preview = api.as_session("POST", f"{API_PREFIX}/jobs/{job['id']}/preview").json()

    assert preview["kind"] == "image"
    assert preview["has_image"] is True
    assert preview["has_text"] is False
    assert preview["content"] == ""
    assert preview["chunk_count"] == 1


def test_a_mentioned_job_remembers_the_flag_and_preview_reports_it(api):
    image_id = _upload(api, _png_bytes()).json()["image_id"]

    job = _custom_job(
        api,
        params={"text": "今天记得领料", "image_id": image_id},
        mention_all=True,
    )

    assert job["mention_all"] is True

    preview = api.as_session("POST", f"{API_PREFIX}/jobs/{job['id']}/preview").json()
    assert preview["mention_all"] is True
    # 图 + 文：@ 直接挂在文字上，不额外补一条。
    assert preview["mention_text"] == ""
    assert preview["chunk_count"] == 2


def test_an_image_only_mentioned_job_preview_names_the_companion_text(api):
    image_id = _upload(api, _png_bytes()).json()["image_id"]

    job = _custom_job(
        api,
        params={"text": "", "image_id": image_id},
        mention_all=True,
    )

    preview = api.as_session("POST", f"{API_PREFIX}/jobs/{job['id']}/preview").json()
    assert preview["mention_text"] == "见上图"
    assert preview["chunk_count"] == 2, "图片消息没法 @，要多发一条文字"

    plain = _custom_job(api, params={"text": "", "image_id": image_id})
    plain_preview = api.as_session(
        "POST", f"{API_PREFIX}/jobs/{plain['id']}/preview"
    ).json()
    assert plain["mention_all"] is False
    assert plain_preview["mention_text"] == ""
    assert plain_preview["chunk_count"] == 1


def test_a_bad_date_is_rejected(api):
    resp = api.as_session(
        "POST",
        f"{API_PREFIX}/jobs",
        json={
            "name": "日期写错",
            "topic_id": "custom_message",
            "params": {"text": "提醒"},
            "slots": [{"date": "2026-13-01", "time": "09:00"}],
            "enabled": True,
            "notes": "",
        },
    )

    assert resp.status_code == 422, resp.text
    assert "日期" in resp.text


# ── 触发点解析 ──────────────────────────────────────────────────────────────


def test_a_date_slot_wins_over_the_weekday():
    slots = parse_slots([{"date": "2026-12-01", "time": "09:00", "weekday": 0}])

    assert slots == [ScheduleSlot(weekday=None, time="09:00", date="2026-12-01")]
    assert slots[0].label() == "2026-12-01 09:00"


def test_normalize_date_accepts_only_real_days():
    assert normalize_date("") is None
    assert normalize_date("2026-12-01") == "2026-12-01"
    with pytest.raises(ValueError):
        normalize_date("2026-02-30")


# ── 图片存储与渲染 ──────────────────────────────────────────────────────────


class PushImageStoreTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = PushImageStore(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_store_round_trip(self):
        image_id = self.store.put(b"bytes")

        assert len(image_id) == 32
        assert self.store.get(image_id) == b"bytes"
        assert self.store.exists(image_id) is True
        self.store.delete(image_id)
        assert self.store.exists(image_id) is False

    def test_traversal_ids_are_rejected(self):
        for bad in ("../etc/passwd", "0" * 31, "0" * 33, "ZZ" + "0" * 30):
            with self.assertRaises(PushImageError):
                self.store.get(bad)

    def test_a_large_photo_is_shrunk_to_the_limit(self):
        data = _png_bytes(2600, 2000, noise=True)  # ~15MB 的 PNG，专测「压到 2MB」
        assert len(data) > MAX_PUSH_IMAGE_BYTES

        fitted = fit_push_image(data)

        assert len(fitted) <= MAX_PUSH_IMAGE_BYTES
        image = Image.open(io.BytesIO(fitted))
        assert max(image.size) <= 1600


class PushImageOrphanSweepTest(unittest.IsolatedAsyncioTestCase):
    """换图 / 选完没保存留下的图要能被回收，仍被任务引用的不能误删。"""

    async def asyncSetUp(self):
        self._old_dir = settings.DATABASE_DIR
        self._tmp = tempfile.TemporaryDirectory()
        settings.DATABASE_DIR = self._tmp.name
        reset_push_image_store()

    async def asyncTearDown(self):
        settings.DATABASE_DIR = self._old_dir
        reset_push_image_store()
        self._tmp.cleanup()

    async def test_a_picture_no_job_points_at_is_recycled(self):
        store = push_image_store()
        referenced = store.put(_png_bytes())
        orphan = store.put(_png_bytes())
        os.utime(store.path_for(referenced), (1, 1))
        os.utime(store.path_for(orphan), (1, 1))
        db = AsyncMock()
        db.wecom_jobs_all.return_value = [
            {"params_json": json.dumps({"text": "带图", "image_id": referenced})},
            {"params_json": "坏掉的 json 当没有引用"},
        ]

        removed = await sweep_push_image_orphans(db)

        self.assertEqual(removed, 1)
        self.assertTrue(store.exists(referenced))
        self.assertFalse(store.exists(orphan))
        db.wecom_jobs_all.assert_awaited_once_with(include_disabled=True)

    async def test_a_just_uploaded_picture_survives_until_it_is_saved(self):
        store = push_image_store()
        fresh = store.put(_png_bytes())
        db = AsyncMock()
        db.wecom_jobs_all.return_value = []

        self.assertEqual(await sweep_push_image_orphans(db), 0)
        self.assertTrue(store.exists(fresh))

    async def test_disabled_jobs_still_protect_their_picture(self):
        store = push_image_store()
        image_id = store.put(_png_bytes())
        os.utime(store.path_for(image_id), (1, 1))
        db = AsyncMock()
        db.wecom_jobs_all.return_value = [
            {"params_json": json.dumps({"image_id": image_id}), "enabled": 0},
        ]

        self.assertEqual(await sweep_push_image_orphans(db), 0)
        self.assertTrue(store.exists(image_id))

    async def test_the_scheduler_sweeps_at_most_once_a_day(self):
        service = WeComPushService()
        db = AsyncMock()
        with patch(
            "services.wecom_push_images.sweep_push_image_orphans",
            new=AsyncMock(return_value=2),
        ) as sweep:
            self.assertEqual(await service.sweep_push_images_if_due(db), 2)
            self.assertEqual(await service.sweep_push_images_if_due(db), 0)

        self.assertEqual(sweep.await_count, 1)

    def test_referenced_ids_ignore_jobs_without_a_picture(self):
        self.assertEqual(referenced_image_ids([{"params_json": "{\"text\": \"x\"}"}]), set())
        self.assertEqual(referenced_image_ids([{}]), set())


class CustomMessageRenderTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._old_dir = settings.DATABASE_DIR
        self._tmp = tempfile.TemporaryDirectory()
        settings.DATABASE_DIR = self._tmp.name
        reset_push_image_store()

    async def asyncTearDown(self):
        settings.DATABASE_DIR = self._old_dir
        reset_push_image_store()
        self._tmp.cleanup()

    async def test_render_returns_the_text_and_the_image(self):
        image_id = push_image_store().put(_png_bytes())

        delivery = await render_custom_message({}, {"text": "记得领料", "image_id": image_id})

        assert delivery.text == "记得领料"
        assert delivery.is_image is True
        assert delivery.image_bytes
        assert delivery.byte_length == len("记得领料".encode("utf-8")) + len(delivery.image_bytes)

    async def test_a_missing_image_says_so(self):
        with self.assertRaisesRegex(ValueError, "重新上传"):
            await render_custom_message({}, {"text": "记得领料", "image_id": "0" * 32})


# ── 出站：一张图 + 一段话 ───────────────────────────────────────────────────


class FakeSender:
    def __init__(self):
        self.sent = []
        self.images = []

    async def send_text(self, webhook_url, content):
        self.sent.append((webhook_url, content))
        return True, "ok"

    async def send_image(self, webhook_url, image_bytes):
        self.images.append((webhook_url, image_bytes))
        return True, "ok"


IMAGE_BYTES = b"\xff\xd8\xff\xe0fake-jpeg"


class CustomMessageOutboxTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._old_dir = settings.DATABASE_DIR
        self._tmp = tempfile.TemporaryDirectory()
        settings.DATABASE_DIR = self._tmp.name
        reset_push_image_store()
        self.db = DatabaseManager()
        self.assertTrue(await self.db.connect())
        self.clock = datetime(2026, 12, 1, 9, 0, tzinfo=CHINA_TZ)
        self.sender = FakeSender()
        self.outbox = WeComOutbox(sender=self.sender, now=lambda: self.clock, gap_seconds=0)
        self.channel = await self.db.wecom_webhook_create({
            "name": "门店群",
            "webhook_url_encrypted": encrypt_webhook_url(WEBHOOK_URL),
            "webhook_url_masked": mask_webhook_url(WEBHOOK_URL),
            "enabled": True,
            "notes": "",
        })
        await self.db.wecom_subscription_upsert({
            "topic_id": TOPIC_CUSTOM_MESSAGE,
            "target_channel_id": self.channel,
        })

    async def asyncTearDown(self):
        await self.db.close()
        settings.DATABASE_DIR = self._old_dir
        reset_push_image_store()
        self._tmp.cleanup()

    async def test_an_image_and_a_text_go_out_as_two_messages(self):
        image_id = push_image_store().put(IMAGE_BYTES)
        self.outbox.register_renderer(TOPIC_CUSTOM_MESSAGE, render_custom_message)

        await self.outbox.enqueue_topic(
            self.db,
            TOPIC_CUSTOM_MESSAGE,
            params={"text": "记得领料", "image_id": image_id},
            trigger=PushTrigger.SCHEDULED,
            business_reference="2026-12-01#1#2026-12-01 09:00",
            schedule_id=1,
        )
        sent = await self.outbox.dispatch_pending(self.db)

        assert sent == 1
        assert self.sender.images == [(WEBHOOK_URL, IMAGE_BYTES)]
        assert self.sender.sent == [(WEBHOOK_URL, "记得领料")], "先图后字，文字紧跟一张图"
        row = (await self.db.wecom_outbox_recent())[0]
        assert row["status"] == "sent"
        assert int(row["message_bytes"]) == len(IMAGE_BYTES) + len("记得领料".encode("utf-8"))


# ── 调度：指定日期只发一次，发完自动停用 ────────────────────────────────────


class CustomMessageDispatchTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._old_dir = settings.DATABASE_DIR
        self._tmp = tempfile.TemporaryDirectory()
        settings.DATABASE_DIR = self._tmp.name
        reset_push_image_store()
        self.db = DatabaseManager()
        self.assertTrue(await self.db.connect())
        self.channel = await self.db.wecom_webhook_create({
            "name": "门店群",
            "webhook_url_encrypted": encrypt_webhook_url(WEBHOOK_URL),
            "webhook_url_masked": mask_webhook_url(WEBHOOK_URL),
            "enabled": True,
            "notes": "",
        })
        await self.db.wecom_subscription_upsert({
            "topic_id": TOPIC_CUSTOM_MESSAGE,
            "target_channel_id": self.channel,
        })

    async def asyncTearDown(self):
        await self.db.close()
        settings.DATABASE_DIR = self._old_dir
        reset_push_image_store()
        self._tmp.cleanup()

    async def _one_off_job(self, day="2026-12-01", time="09:00") -> int:
        return await self.db.wecom_job_create({
            "name": "周末提醒",
            "topic_id": TOPIC_CUSTOM_MESSAGE,
            "params_json": json.dumps({"text": "记得领料"}),
            "slots_json": json.dumps([{"weekday": None, "time": time, "date": day}]),
            "schedule_time": time,
        })

    async def test_a_date_slot_fires_on_that_calendar_day_only(self):
        job_id = await self._one_off_job("2026-12-02")

        # 前一天同一个时刻：不该发（指定日期比的是日历日，不是星期几）。
        self.assertEqual(
            await wecom_push_service.dispatch_due_jobs(
                self.db, now=datetime(2026, 12, 1, 9, 0, tzinfo=CHINA_TZ)
            ),
            0,
        )
        self.assertEqual(await self.db.wecom_outbox_recent(), [])

        self.assertEqual(
            await wecom_push_service.dispatch_due_jobs(
                self.db, now=datetime(2026, 12, 2, 9, 0, tzinfo=CHINA_TZ)
            ),
            1,
        )
        rows = await self.db.wecom_outbox_recent()
        assert len(rows) == 1
        assert rows[0]["status"] == "pending"
        job = await self.db.wecom_job_get(job_id)
        sent = json.loads(job["last_sent_json"])
        assert "2026-12-02 09:00" in sent["2026-12-02"]

    async def test_the_same_one_off_point_is_not_sent_twice(self):
        await self._one_off_job("2026-12-01")
        now = datetime(2026, 12, 1, 9, 0, tzinfo=CHINA_TZ)

        self.assertEqual(await wecom_push_service.dispatch_due_jobs(self.db, now=now), 1)
        self.assertEqual(await wecom_push_service.dispatch_due_jobs(self.db, now=now), 0)

        assert len(await self.db.wecom_outbox_recent()) == 1

    async def test_a_one_off_job_turns_itself_off_after_it_sent(self):
        job_id = await self._one_off_job("2026-12-01")

        await wecom_push_service.dispatch_due_jobs(
            self.db, now=datetime(2026, 12, 1, 9, 0, tzinfo=CHINA_TZ)
        )
        # 下一分钟：没有到点的点了，但这一轮要收尾（停机跨过日期之后重跑也照样收尾）。
        await wecom_push_service.dispatch_due_jobs(
            self.db, now=datetime(2026, 12, 1, 9, 1, tzinfo=CHINA_TZ)
        )

        job = await self.db.wecom_job_get(job_id)
        assert job["enabled"] in (False, 0)
        state = wecom_push_service.today_schedule(job, now=datetime(2026, 12, 1, 9, 2, tzinfo=CHINA_TZ))
        assert state["one_off"] is True
        assert state["one_off_finished"] is True

    async def test_a_missed_one_off_job_is_not_marked_finished(self):
        """发不出去（零订阅 / 失败）就留在「漏发」，不能盖一句「已完成」。"""
        job_id = await self._one_off_job("2026-12-01")
        await self.db.wecom_subscription_delete_for(
            TOPIC_CUSTOM_MESSAGE, target_channel_id=self.channel
        )

        await wecom_push_service.dispatch_due_jobs(
            self.db, now=datetime(2026, 12, 1, 9, 0, tzinfo=CHINA_TZ)
        )

        job = await self.db.wecom_job_get(job_id)
        assert job["enabled"] in (True, 1)
        state = wecom_push_service.today_schedule(job, now=datetime(2026, 12, 1, 9, 40, tzinfo=CHINA_TZ))
        assert state["one_off_finished"] is False
        assert "09:00" in state["missed"]
