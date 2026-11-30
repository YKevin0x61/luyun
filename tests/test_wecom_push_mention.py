#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""发送时 @所有人：出站层的行为（文字挂 @、只发图补一条文字、入队冻结）。

只断言**发出去的东西**与出站行的终态：谁在第几段拿到 mentioned_list、群里会不会多一条
「见上图」、发送记录里的字节数是否把补的那条算进去。企微追加 @ 的渲染不在本地模拟。
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime

from config import settings
from database import CHINA_TZ, DatabaseManager
from services.wecom_outbox import IMAGE_MENTION_TEXT, RenderedDelivery, WeComOutbox
from services.wecom_push_service import encrypt_webhook_url, mask_webhook_url
from services.wecom_push_topics import TOPIC_HYGIENE_PHOTO, PushTrigger

TOPIC_TEXT = "hygiene_reminder"
URL = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=mention-key-0000"
IMAGE_BYTES = b"fake-image-bytes"


class MentionSender:
    """记下每次 send_text 的 mentioned_list（三个位置参数都要看得到）。"""

    def __init__(self):
        self.sent = []
        self.images = []

    async def send_text(self, webhook_url, content, *, mentioned_list=None):
        self.sent.append((webhook_url, content, mentioned_list))
        return True, "ok"

    async def send_image(self, webhook_url, image_bytes):
        self.images.append((webhook_url, image_bytes))
        return True, "ok"


class MentionOutboxTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._old_dir = settings.DATABASE_DIR
        self._tmpdir = tempfile.TemporaryDirectory()
        settings.DATABASE_DIR = self._tmpdir.name
        self.db = DatabaseManager()
        self.assertTrue(await self.db.connect())
        self.clock = datetime(2026, 11, 30, 9, 0, tzinfo=CHINA_TZ)
        self.sender = MentionSender()
        self.outbox = WeComOutbox(sender=self.sender, now=lambda: self.clock, gap_seconds=0)
        self.channel = await self.db.wecom_webhook_create({
            "name": "门店群",
            "webhook_url_encrypted": encrypt_webhook_url(URL),
            "webhook_url_masked": mask_webhook_url(URL),
            "enabled": True,
            "notes": "",
        })

    async def asyncTearDown(self):
        await self.db.close()
        settings.DATABASE_DIR = self._old_dir
        self._tmpdir.cleanup()

    async def _subscribe(self, topic=TOPIC_TEXT):
        await self.db.wecom_subscription_upsert({
            "topic_id": topic,
            "target_channel_id": self.channel,
        })

    async def _enqueue_text(self, text="今天补货", *, mention_all=False, reference="2026-11-30:a"):
        return await self.outbox.enqueue_topic(
            self.db,
            TOPIC_TEXT,
            params={"text": text},
            trigger=PushTrigger.EVENT,
            business_reference=reference,
            mention_all=mention_all,
        )

    async def _enqueue_photo(self, mention_all=False, *, reference="2026-11-30:photo"):
        return await self.outbox.enqueue_topic(
            self.db,
            TOPIC_HYGIENE_PHOTO,
            params={
                "ref_key": "1:白班:2026-11-30",
                "capture_id": "cap-1",
                "extra_capture_id": "",
            },
            trigger=PushTrigger.EVENT,
            business_reference=reference,
            mention_all=mention_all,
        )

    async def _pending_row(self):
        rows = await self.db.wecom_outbox_recent()
        self.assertEqual(len(rows), 1)
        return rows[0]


class MentionDispatchTest(MentionOutboxTestCase):
    async def test_mention_goes_on_the_last_text_chunk_only(self):
        """多段文字只在**最后一段**挂 @：中间段挂会让「@所有人」落在半句话后面。"""
        await self._subscribe()
        long_text = "\n".join(f"第{i}行补货说明" + "细节" * 40 for i in range(40))
        await self._enqueue_text(long_text, mention_all=True)

        self.assertEqual(await self.outbox.dispatch_pending(self.db), 1)

        self.assertGreater(len(self.sender.sent), 1, "这段正文应当被拆成多条")
        mentions = [mention for _, _, mention in self.sender.sent]
        self.assertEqual(mentions[:-1], [None] * (len(mentions) - 1))
        self.assertEqual(mentions[-1], ["@all"])

        row = await self._pending_row()
        self.assertEqual(row["status"], "sent")
        self.assertEqual(int(row["message_bytes"]), len(long_text.encode("utf-8")))

    async def test_plain_text_has_no_mentioned_list(self):
        await self._subscribe()
        await self._enqueue_text("今天补货", mention_all=False)

        await self.outbox.dispatch_pending(self.db)

        self.assertEqual(self.sender.sent, [(URL, "今天补货", None)])

    async def test_image_only_with_mention_sends_image_then_companion_text(self):
        """图片消息没有 mention 字段：先发图，再补一条「见上图」的文字来挂 @。"""
        await self._subscribe(TOPIC_HYGIENE_PHOTO)
        self.outbox.register_renderer(
            TOPIC_HYGIENE_PHOTO,
            lambda _row, _params: _image_delivery(),
        )
        await self._enqueue_photo(mention_all=True)

        self.assertEqual(await self.outbox.dispatch_pending(self.db), 1)

        self.assertEqual(self.sender.images, [(URL, IMAGE_BYTES)])
        self.assertEqual(self.sender.sent, [(URL, IMAGE_MENTION_TEXT, ["@all"])])
        row = await self._pending_row()
        self.assertEqual(row["status"], "sent")
        self.assertEqual(
            int(row["message_bytes"]),
            len(IMAGE_BYTES) + len(IMAGE_MENTION_TEXT.encode("utf-8")),
            "补的那条文字也要算进这次投递的字节数",
        )

    async def test_image_with_text_does_not_add_a_companion(self):
        """图 + 说明：@ 直接挂在说明上，不额外补「见上图」。"""
        await self._subscribe(TOPIC_HYGIENE_PHOTO)
        self.outbox.register_renderer(
            TOPIC_HYGIENE_PHOTO,
            lambda _row, _params: _image_delivery(text="这张是今天的验收图"),
        )
        await self._enqueue_photo(mention_all=True)

        await self.outbox.dispatch_pending(self.db)

        self.assertEqual(self.sender.images, [(URL, IMAGE_BYTES)])
        self.assertEqual(
            self.sender.sent, [(URL, "这张是今天的验收图", ["@all"])]
        )


class MentionEnqueueTest(MentionOutboxTestCase):
    async def test_mention_is_frozen_on_the_outbox_row(self):
        """入队时冻结：任务之后改开关，不影响已经排进队列的这条。"""
        await self._subscribe()
        await self._enqueue_text(mention_all=True, reference="2026-11-30:a")

        row = await self._pending_row()
        self.assertEqual(int(row["mention_all"]), 1)

    async def test_rows_without_mention_default_to_zero(self):
        await self._subscribe()
        await self._enqueue_text(mention_all=False, reference="2026-11-30:b")

        row = await self._pending_row()
        self.assertEqual(int(row["mention_all"]), 0)


async def _image_delivery(text: str = "") -> RenderedDelivery:
    return RenderedDelivery(text=text, image_bytes=IMAGE_BYTES)
