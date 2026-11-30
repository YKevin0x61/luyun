-- 0069：企微推送「发送时 @所有人」
--
-- 用户需求（2026-11-30）：定时推送发出时能 @所有人。企微群机器人的 `text` 消息用
-- `mentioned_list: ["@all"]` 实现，@ 由企微追加在气泡末尾，正文里不写「@所有人」；
-- `image` 消息没有 mention 字段，所以只发图的任务要在图后面补一条文字再 @。
--
--   * wecom_push_jobs.mention_all    0/1，任务的默认行为（新建 / 编辑时写）。
--   * wecom_push_outbox.mention_all  0/1，**入队时冻结**：已经排进队列的行不随后续
--                                    改任务而变，发出去的那条就是当时勾的样子。
--
-- 幂等：ADD COLUMN IF NOT EXISTS；纯加成，不 DROP，不改既有列。旧行默认 0 = 不 @。

ALTER TABLE "wecom_push_jobs"
    ADD COLUMN IF NOT EXISTS "mention_all" SMALLINT NOT NULL DEFAULT 0;

ALTER TABLE "wecom_push_outbox"
    ADD COLUMN IF NOT EXISTS "mention_all" SMALLINT NOT NULL DEFAULT 0;
