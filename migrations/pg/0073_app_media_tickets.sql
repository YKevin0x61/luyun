-- 0073_app_media_tickets.sql
-- App 端媒体票据（票 10）：给视频播放器一个短期、只读、绑定单个视频的 URL 凭据。
-- 为什么不用 access token 直接拼 URL：token 有 2 小时寿命，会进 access log、
-- 浏览器历史与分享链路；票据只存 sha256、10 分钟过期、绑定 video_id。

CREATE TABLE IF NOT EXISTS app_media_tickets (
    -- 主键不叫 id：驱动对含 id 列的表会追加 RETURNING id 并做 int 转换（见 0070）
    ticket_id BIGSERIAL PRIMARY KEY,
    token_hash TEXT NOT NULL UNIQUE,
    employee_id BIGINT NOT NULL,
    video_id BIGINT NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS app_media_tickets_expiry_idx
    ON app_media_tickets (expires_at);
