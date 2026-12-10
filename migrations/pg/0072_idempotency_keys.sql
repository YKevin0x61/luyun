-- 0072：幂等键（ADR 0174）
--
-- App 的写请求要能安全重试：断网时进 outbox 队列，联网后按指数退避重发；
-- 服务端只执行一次，重放首次响应。没有 Idempotency-Key 头的老调用行为不变。
--
-- 唯一键是 (tenant_id, employee_id, key)：跨员工同 key 互不影响；同一个
-- 员工同一个 key 只留一行，2xx 的响应体逐字缓存（回放时不再执行、不再发通知）。
-- 4xx / 5xx 不缓存（服务端删掉占位行），所以重试仍有意义：5xx 是临时故障，
-- 4xx 是请求本身不对，重试会得到同样的 4xx。
--
-- 主键故意不叫 id：驱动会把带 id 的表当自增整数主键并追加 RETURNING id，
-- 见 0070 与 db_core/backend/pg.py；这里用 entry_id 避开那条路径。
--
-- 保留 7 天，由后台清理任务按 created_at 删。
-- 幂等：IF NOT EXISTS；纯加成，不 DROP、不改既有表。

CREATE TABLE IF NOT EXISTS "idempotency_keys" (
    entry_id      BIGSERIAL PRIMARY KEY,
    tenant_id     BIGINT NOT NULL DEFAULT 1 REFERENCES tenants(id),
    employee_id   BIGINT NOT NULL,
    key           TEXT NOT NULL,
    -- 首次请求执行完才有值；NULL 表示这一行的响应还在路上（并发重复请求会撞到）。
    status_code   INTEGER,
    response_json TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS "idempotency_keys_owner_key"
    ON "idempotency_keys" ("tenant_id", "employee_id", "key");

CREATE INDEX IF NOT EXISTS "idempotency_keys_created_idx"
    ON "idempotency_keys" ("created_at");
