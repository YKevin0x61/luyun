-- 0065：菜品教学视频（.scratch/teaching-videos/，ADR 0160 / 0161）
--
-- 三张表，纯加成，不改既有表：
--   * teaching_videos          一条视频 = 一道菜的一个做法（菜品名是自由文本，员工端按它分组）
--   * teaching_video_versions  同一条视频的每一次文件（换版本 = 加一行，不新建视频）
--   * teaching_watch_sessions  一次播放一行；覆盖区间与「已学习」都由它聚合出来
--
-- 文件本体不进库：data/teaching-videos/<video_id>/<version_id>/ 下落原片 / 成品 / 封面，
-- 表里只存相对 DATABASE_DIR 的路径（备份、搬库、恢复都按这层相对关系走）。
--
-- 队列状态直接记在 teaching_video_versions 上（uploading / transcoding / progress），
-- 不另建 upload_jobs 表：两份状态会在「转码进程重启」时打架，spec 初稿里的那张表因此
-- 在实施时收掉了（spec.md §4 已同步）。

CREATE TABLE IF NOT EXISTS teaching_videos (
    id                 BIGSERIAL PRIMARY KEY,
    tenant_id          BIGINT NOT NULL DEFAULT 1 REFERENCES tenants(id),
    dish_name          TEXT NOT NULL,                       -- 菜品名，自由文本；空串表示还没补
    title              TEXT NOT NULL,
    summary            TEXT NOT NULL DEFAULT '',
    station_slugs      TEXT[] NOT NULL DEFAULT '{}',        -- 配方岗位 sop_stations.slug
    tags               TEXT[] NOT NULL DEFAULT '{}',        -- 自由文本标签
    status             TEXT NOT NULL DEFAULT 'active',      -- active | archived
    current_version_id BIGINT,                              -- → teaching_video_versions.id
    sort_weight        INTEGER NOT NULL DEFAULT 0,
    created_by         TEXT NOT NULL DEFAULT '',
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_teaching_videos_status_dish
    ON teaching_videos (status, dish_name);
CREATE INDEX IF NOT EXISTS idx_teaching_videos_stations
    ON teaching_videos USING GIN (station_slugs);
CREATE INDEX IF NOT EXISTS idx_teaching_videos_tags
    ON teaching_videos USING GIN (tags);

CREATE TABLE IF NOT EXISTS teaching_video_versions (
    id                BIGSERIAL PRIMARY KEY,
    tenant_id         BIGINT NOT NULL DEFAULT 1 REFERENCES tenants(id),
    video_id          BIGINT NOT NULL REFERENCES teaching_videos(id) ON DELETE CASCADE,
    version_no        INTEGER NOT NULL,                     -- 从 1 起，同一条视频内唯一
    status            TEXT NOT NULL DEFAULT 'uploading',    -- uploading|transcoding|ready|failed|file_removed
    file_rel_path     TEXT NOT NULL DEFAULT '',             -- 成品（转码后的 mp4）
    original_rel_path TEXT NOT NULL DEFAULT '',             -- 原片（上传的原始文件，7 天后清）
    cover_rel_path    TEXT NOT NULL DEFAULT '',
    file_sha256       TEXT NOT NULL DEFAULT '',
    size_bytes        BIGINT NOT NULL DEFAULT 0,
    duration_ms       BIGINT NOT NULL DEFAULT 0,            -- 0 = 还不知道（没转码成）
    progress          INTEGER NOT NULL DEFAULT 0,           -- 转码进度 0-100，只给页面看
    error             TEXT NOT NULL DEFAULT '',
    original_purge_at TIMESTAMPTZ,                          -- 原片到期清理时间（转码成功才写）
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    ready_at          TIMESTAMPTZ,
    UNIQUE (video_id, version_no)
);
CREATE INDEX IF NOT EXISTS idx_teaching_versions_video
    ON teaching_video_versions (video_id, version_no DESC);

-- 一行 = 一次播放会话。**手机端 30 分钟内回到同一版本算同一次**（看视频时接个电话不涨
-- 次数）：复用判据是 last_event_at，不是 started_at。覆盖区间存已合并的 [[起, 止], ...]，
-- covered_ms 是它的总长（服务端每次上报都重算），统计只读这一列，不反复 unnest JSONB。
CREATE TABLE IF NOT EXISTS teaching_watch_sessions (
    id            BIGSERIAL PRIMARY KEY,
    tenant_id     BIGINT NOT NULL DEFAULT 1 REFERENCES tenants(id),
    video_id      BIGINT NOT NULL REFERENCES teaching_videos(id) ON DELETE CASCADE,
    version_id    BIGINT NOT NULL REFERENCES teaching_video_versions(id) ON DELETE CASCADE,
    employee_id   BIGINT NOT NULL REFERENCES hygiene_employees(id),
    started_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_event_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    ended_at      TIMESTAMPTZ,
    covered       JSONB NOT NULL DEFAULT '[]'::jsonb,
    covered_ms    BIGINT NOT NULL DEFAULT 0,
    position_ms   BIGINT NOT NULL DEFAULT 0,
    completed     BOOLEAN NOT NULL DEFAULT FALSE,
    wall_seconds  INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_teaching_sessions_employee
    ON teaching_watch_sessions (employee_id, version_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_teaching_sessions_version
    ON teaching_watch_sessions (version_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_teaching_sessions_started
    ON teaching_watch_sessions (started_at);
