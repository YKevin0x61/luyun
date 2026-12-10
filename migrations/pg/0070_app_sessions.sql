-- 0070：App 端会话令牌（员工 + 系统超管）
--
-- ADR 0172。App 用不依赖 cookie 的 access/refresh 令牌：access 2 小时，refresh
-- 员工 60 天 / 超管 14 天，每次刷新轮换并把旧的 refresh 作废。库里只存 sha256，
-- 拿到库或备份也还原不出令牌。
--
-- 主体二选一：
--   * subject_kind='staff' → employee_id 有值、admin_user_id 为空（hygiene_employees）
--   * subject_kind='admin' → admin_user_id 有值、employee_id 为空（admin_user，恒 id=1）
-- 同一张表而不是两张：两类令牌的校验、轮换、撤销、列表逻辑完全一样，只有「主体
-- 是谁」不同；拆两张会让四道门各写一份 Bearer 分支。
--
-- 幂等：IF NOT EXISTS；纯加成，不 DROP、不改既有表。旧版本看不到这张表，回滚安全。

CREATE TABLE IF NOT EXISTS "app_sessions" (
    -- 不叫 id：驱动层把任何带 id 列的表当自增整数主键（INSERT ... RETURNING id
    -- 后 int()），TEXT 主键会在这里炸；会话表沿用 session_id 的既有命名。
    "session_id" TEXT PRIMARY KEY NOT NULL,
    tenant_id BIGINT NOT NULL DEFAULT 1 REFERENCES tenants(id),
    "subject_kind" TEXT NOT NULL,
    "employee_id" BIGINT,
    "admin_user_id" BIGINT,
    "access_hash" TEXT NOT NULL,
    "refresh_hash" TEXT NOT NULL,
    "access_expires_at" TEXT NOT NULL,
    "refresh_expires_at" TEXT NOT NULL,
    "last_seen_at" TEXT,
    "revoked_at" TEXT,
    "device_name" TEXT NOT NULL DEFAULT '',
    "platform" TEXT NOT NULL DEFAULT '',
    "app_version" TEXT NOT NULL DEFAULT '',
    "created_at" TEXT NOT NULL,
    CONSTRAINT "app_sessions_subject_kind_check"
        CHECK ("subject_kind" IN ('staff', 'admin')),
    CONSTRAINT "app_sessions_subject_check" CHECK (
        ("subject_kind" = 'staff' AND "employee_id" IS NOT NULL AND "admin_user_id" IS NULL)
        OR ("subject_kind" = 'admin' AND "admin_user_id" IS NOT NULL AND "employee_id" IS NULL)
    )
);

CREATE UNIQUE INDEX IF NOT EXISTS "app_sessions_access_hash_key"
    ON "app_sessions" ("access_hash");
CREATE UNIQUE INDEX IF NOT EXISTS "app_sessions_refresh_hash_key"
    ON "app_sessions" ("refresh_hash");
CREATE INDEX IF NOT EXISTS "app_sessions_subject_idx"
    ON "app_sessions" ("subject_kind", "employee_id", "admin_user_id");
CREATE INDEX IF NOT EXISTS "app_sessions_refresh_expiry_idx"
    ON "app_sessions" ("refresh_expires_at");
