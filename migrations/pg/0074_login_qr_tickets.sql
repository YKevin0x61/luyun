-- 扫码登录票据（ADR 0173）
--
-- 一张票 = 一次「电脑展示二维码 → 手机确认 → 电脑领会话」的完整往返。
-- 生命周期：pending → scanned → confirmed → consumed；任一未完成阶段可被
-- cancelled（电脑取消 / 手机拒绝）；过期是惰性判定的，判出来顺手写回 expired。
--
-- 为什么 claim_secret 只存 sha256：它是**领会话的钥匙**，拿到 ticket_id 还不够，
-- 必须同时有它。二维码里只放 ticket_id，钥匙只出现在创建响应里、存进创建者的
-- sessionStorage —— 旁人截了二维码也领不走会话。
--
-- 主键叫 ticket_id 而不是 id：驱动对含 id 列的表会追加 RETURNING id 并做 int
-- 转换（见 0073 的同一段注释），这张表的主键是随机串。

CREATE TABLE IF NOT EXISTS login_qr_tickets (
    ticket_id        TEXT PRIMARY KEY,
    claim_hash       TEXT NOT NULL,
    purpose          TEXT NOT NULL
        CHECK (purpose IN ('admin', 'staff')),
    status           TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'scanned', 'confirmed', 'consumed', 'cancelled', 'expired')),
    -- 二维码有效期。confirm 时会被抬到 GREATEST(expires_at, NOW() + 领取窗口)，
    -- 于是「确认后电脑没在看」不再被 120 秒的扫码时限掐死。
    expires_at       TIMESTAMPTZ NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    scanned_at       TIMESTAMPTZ,
    -- 扫码端身份：kind 决定该发哪一套会话；ref 是 employee_id（admin 固定 '1'）；
    -- name 是确认页显示与审计用的显示名。
    scanned_by_kind  TEXT,
    scanned_by_ref   TEXT,
    scanned_by_name  TEXT,
    confirmed_at     TIMESTAMPTZ,
    consumed_at      TIMESTAMPTZ,
    closed_at        TIMESTAMPTZ,
    close_reason     TEXT,
    -- 展示端设备信息：确认页要告诉手机「是谁在申请登录」。
    client_ip        TEXT,
    client_ua        TEXT,
    -- 领到的那条会话（审计用；会话本身在 sessions / hygiene_staff_sessions 里）。
    session_id       TEXT
);

CREATE INDEX IF NOT EXISTS login_qr_tickets_expires_at_idx ON login_qr_tickets (expires_at);
CREATE INDEX IF NOT EXISTS login_qr_tickets_status_idx ON login_qr_tickets (status);
