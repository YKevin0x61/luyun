-- 0071：App 站内通知（ADR 0173）
--
-- 通知**落库**、nudge 只做提醒：WS 的 nudge 不带内容（ADR 0090），员工离线期间
-- 的消息必须能在下次打开 App 时补拉，所以内容只能存在库里。
--
-- 去重：唯一索引 (tenant_id, employee_id, dedupe_key)。dedupe_key 为 NULL 时
-- PG 认为互不相等，因此「不去重」的调用总能插进去；业务接入点都给了键，
-- 重复触发（重试 / 常驻循环 / 用户连点）只留第一条。
--
-- 保留：90 天，由后台清理任务按 created_at 删；不随员工删除（离职员工的历史
-- 通知留到期再清）。
--
-- 幂等：IF NOT EXISTS；纯加成，不 DROP、不改既有表。

CREATE TABLE IF NOT EXISTS "app_notifications" (
    id          BIGSERIAL PRIMARY KEY,
    tenant_id   BIGINT NOT NULL DEFAULT 1 REFERENCES tenants(id),
    -- 收件人。不建外键：员工离职后通知要留到期，不能挡住花名册的删除/停用。
    employee_id BIGINT NOT NULL,
    kind        TEXT NOT NULL,
    title       TEXT NOT NULL,
    body        TEXT NOT NULL DEFAULT '',
    -- 只放路由参数（如 route=/workbench/tasks, instance_id=12），不放敏感字段。
    payload     JSONB NOT NULL DEFAULT '{}'::jsonb,
    dedupe_key  TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    read_at     TIMESTAMPTZ
);

CREATE UNIQUE INDEX IF NOT EXISTS "app_notifications_dedupe_key"
    ON "app_notifications" ("tenant_id", "employee_id", "dedupe_key");

-- 收件箱查询：按人 + 未读 + 时间倒序（未读角标与列表共用）。
CREATE INDEX IF NOT EXISTS "app_notifications_inbox_idx"
    ON "app_notifications" ("employee_id", "read_at", "created_at" DESC);

-- 清理任务按时间扫。
CREATE INDEX IF NOT EXISTS "app_notifications_created_idx"
    ON "app_notifications" ("created_at");
