-- 0066：培训系统（.scratch/training-system/spec.md，ADR 0162–0165）
--
-- 纯加成，不改既有表；teaching_* 三表原样保留，视频库并入培训后继续用它们。
-- 14 张表：
--   employee_stations              员工 × 配方岗位（多岗、主岗、历史）
--   training_courses               课程身份（标题与规则在版本上）
--   training_course_versions       发布即冻结的内容版本
--   training_course_stations       课程 × 岗位的必修规则
--   training_chapters              版本内的章节（视频/图文/测验/实操）
--   training_questions             题库
--   training_exams                 考试（独立对象，可被课程引用）
--   training_enrollments           员工 × 课程的一次学习周期
--   training_chapter_progress      报名 × 章节的完成状态
--   training_exam_assignments      独立考试的岗位 / 个人指派
--   training_exam_tasks            员工 × 考试的任务（课程考试也走它）
--   training_exam_attempts         一次作答（含题目快照）
--   training_practical_submissions 实操照片 / 视频与签核
--   training_settings              企微 webhook 与学时口径（单行）
--
-- 文件本体不进库：data/training/ 下按 cover / richtext / practical 分目录，表里只存
-- 相对 DATABASE_DIR 的路径。培训媒体进冷备（included true），与教学视频原片不同。

CREATE TABLE IF NOT EXISTS employee_stations (
    id            BIGSERIAL PRIMARY KEY,
    tenant_id     BIGINT NOT NULL DEFAULT 1 REFERENCES tenants(id),
    employee_id   BIGINT NOT NULL REFERENCES hygiene_employees(id) ON DELETE CASCADE,
    station_slug  TEXT NOT NULL,
    station_title TEXT NOT NULL DEFAULT '',
    is_primary    BIGINT NOT NULL DEFAULT 0,
    started_on    DATE NOT NULL,
    ended_on      DATE,
    created_by    TEXT NOT NULL DEFAULT '',
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_employee_stations_current
    ON employee_stations (employee_id, station_slug) WHERE ended_on IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_employee_stations_primary
    ON employee_stations (employee_id) WHERE ended_on IS NULL AND is_primary = 1;
CREATE INDEX IF NOT EXISTS idx_employee_stations_slug
    ON employee_stations (station_slug) WHERE ended_on IS NULL;

CREATE TABLE IF NOT EXISTS training_questions (
    id          BIGSERIAL PRIMARY KEY,
    tenant_id   BIGINT NOT NULL DEFAULT 1 REFERENCES tenants(id),
    kind        TEXT NOT NULL CHECK (kind IN ('single', 'multiple', 'truefalse')),
    stem        TEXT NOT NULL,
    options     JSONB NOT NULL DEFAULT '[]'::jsonb,
    correct     JSONB NOT NULL DEFAULT '[]'::jsonb,
    explanation TEXT NOT NULL DEFAULT '',
    tags        TEXT[] NOT NULL DEFAULT '{}',
    active      BIGINT NOT NULL DEFAULT 1,
    created_by  TEXT NOT NULL DEFAULT '',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_training_questions_kind
    ON training_questions (active, kind);
CREATE INDEX IF NOT EXISTS idx_training_questions_tags
    ON training_questions USING GIN (tags);

CREATE TABLE IF NOT EXISTS training_exams (
    id                 BIGSERIAL PRIMARY KEY,
    tenant_id          BIGINT NOT NULL DEFAULT 1 REFERENCES tenants(id),
    title              TEXT NOT NULL,
    description        TEXT NOT NULL DEFAULT '',
    status             TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'published', 'archived')),
    rules              JSONB NOT NULL DEFAULT '[]'::jsonb,
    pass_score         INTEGER NOT NULL DEFAULT 80,
    duration_minutes   INTEGER NOT NULL DEFAULT 30,
    max_attempts       INTEGER NOT NULL DEFAULT 3,
    retry_gap_minutes  INTEGER NOT NULL DEFAULT 10,
    created_by         TEXT NOT NULL DEFAULT '',
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS training_courses (
    id                 BIGSERIAL PRIMARY KEY,
    tenant_id          BIGINT NOT NULL DEFAULT 1 REFERENCES tenants(id),
    status             TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'published', 'archived')),
    current_version_id BIGINT,
    sort_weight        INTEGER NOT NULL DEFAULT 0,
    created_by         TEXT NOT NULL DEFAULT '',
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    archived_at        TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS training_course_versions (
    id                 BIGSERIAL PRIMARY KEY,
    tenant_id          BIGINT NOT NULL DEFAULT 1 REFERENCES tenants(id),
    course_id          BIGINT NOT NULL REFERENCES training_courses(id) ON DELETE CASCADE,
    version_no         INTEGER NOT NULL,
    status             TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'published')),
    title              TEXT NOT NULL,
    summary            TEXT NOT NULL DEFAULT '',
    cover_rel_path     TEXT NOT NULL DEFAULT '',
    allow_free_order   BIGINT NOT NULL DEFAULT 0,
    exam_id            BIGINT REFERENCES training_exams(id) ON DELETE SET NULL,
    due_days           INTEGER NOT NULL DEFAULT 0,
    newcomer_due_days  INTEGER NOT NULL DEFAULT 0,
    validity_months    INTEGER NOT NULL DEFAULT 0,
    published_at       TIMESTAMPTZ,
    published_by       TEXT NOT NULL DEFAULT '',
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (course_id, version_no)
);
CREATE INDEX IF NOT EXISTS idx_training_versions_course
    ON training_course_versions (course_id, version_no DESC);

CREATE TABLE IF NOT EXISTS training_course_stations (
    id            BIGSERIAL PRIMARY KEY,
    tenant_id     BIGINT NOT NULL DEFAULT 1 REFERENCES tenants(id),
    course_id     BIGINT NOT NULL REFERENCES training_courses(id) ON DELETE CASCADE,
    station_slug  TEXT NOT NULL,
    station_title TEXT NOT NULL DEFAULT '',
    active        BIGINT NOT NULL DEFAULT 1,
    created_by    TEXT NOT NULL DEFAULT '',
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    ended_at      TIMESTAMPTZ
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_training_course_stations_active
    ON training_course_stations (course_id, station_slug) WHERE active = 1;
CREATE INDEX IF NOT EXISTS idx_training_course_stations_slug
    ON training_course_stations (station_slug) WHERE active = 1;

CREATE TABLE IF NOT EXISTS training_chapters (
    id                   BIGSERIAL PRIMARY KEY,
    tenant_id            BIGINT NOT NULL DEFAULT 1 REFERENCES tenants(id),
    version_id           BIGINT NOT NULL REFERENCES training_course_versions(id) ON DELETE CASCADE,
    chapter_key          TEXT NOT NULL,
    order_no             INTEGER NOT NULL,
    kind                 TEXT NOT NULL CHECK (kind IN ('video', 'richtext', 'quiz', 'practical')),
    title                TEXT NOT NULL,
    body_html            TEXT NOT NULL DEFAULT '',
    video_id             BIGINT REFERENCES teaching_videos(id) ON DELETE SET NULL,
    video_version_id     BIGINT REFERENCES teaching_video_versions(id) ON DELETE SET NULL,
    quiz_question_ids    BIGINT[] NOT NULL DEFAULT '{}',
    quiz_pass_ratio      NUMERIC(4,3) NOT NULL DEFAULT 0.800,
    practical_instructions TEXT NOT NULL DEFAULT '',
    content_hash         TEXT NOT NULL DEFAULT '',
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (version_id, chapter_key),
    UNIQUE (version_id, order_no)
);
CREATE INDEX IF NOT EXISTS idx_training_chapters_video
    ON training_chapters (video_version_id);

CREATE TABLE IF NOT EXISTS training_enrollments (
    id              BIGSERIAL PRIMARY KEY,
    tenant_id       BIGINT NOT NULL DEFAULT 1 REFERENCES tenants(id),
    employee_id     BIGINT NOT NULL REFERENCES hygiene_employees(id) ON DELETE CASCADE,
    course_id       BIGINT NOT NULL REFERENCES training_courses(id) ON DELETE CASCADE,
    version_id      BIGINT NOT NULL REFERENCES training_course_versions(id) ON DELETE RESTRICT,
    source          TEXT NOT NULL CHECK (source IN ('station', 'newcomer', 'assigned', 'elective')),
    status          TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'completed', 'expired', 'cancelled')),
    cycle_no        INTEGER NOT NULL DEFAULT 1,
    assigned_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    due_at          TIMESTAMPTZ,
    started_at      TIMESTAMPTZ,
    completed_at    TIMESTAMPTZ,
    expires_at      TIMESTAMPTZ,
    origin_rule_id  BIGINT,
    assigned_by     TEXT NOT NULL DEFAULT '',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_training_enrollments_active
    ON training_enrollments (employee_id, course_id) WHERE status = 'active';
CREATE INDEX IF NOT EXISTS idx_training_enrollments_employee
    ON training_enrollments (employee_id, status, due_at);
CREATE INDEX IF NOT EXISTS idx_training_enrollments_course
    ON training_enrollments (course_id, status);
CREATE INDEX IF NOT EXISTS idx_training_enrollments_due
    ON training_enrollments (due_at) WHERE status = 'active';

CREATE TABLE IF NOT EXISTS training_chapter_progress (
    id                    BIGSERIAL PRIMARY KEY,
    tenant_id             BIGINT NOT NULL DEFAULT 1 REFERENCES tenants(id),
    enrollment_id         BIGINT NOT NULL REFERENCES training_enrollments(id) ON DELETE CASCADE,
    chapter_id            BIGINT NOT NULL REFERENCES training_chapters(id) ON DELETE CASCADE,
    chapter_key           TEXT NOT NULL,
    status                TEXT NOT NULL DEFAULT 'locked' CHECK (status IN ('locked', 'unlocked', 'completed')),
    video_covered_ms      BIGINT NOT NULL DEFAULT 0,
    quiz_score            INTEGER,
    practical_submission_id BIGINT,
    completed_at          TIMESTAMPTZ,
    completed_by          TEXT NOT NULL DEFAULT '',
    created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (enrollment_id, chapter_id)
);
CREATE INDEX IF NOT EXISTS idx_training_progress_enrollment
    ON training_chapter_progress (enrollment_id);

CREATE TABLE IF NOT EXISTS training_exam_assignments (
    id            BIGSERIAL PRIMARY KEY,
    tenant_id     BIGINT NOT NULL DEFAULT 1 REFERENCES tenants(id),
    exam_id       BIGINT NOT NULL REFERENCES training_exams(id) ON DELETE CASCADE,
    target_kind   TEXT NOT NULL CHECK (target_kind IN ('station', 'employee')),
    target_value  TEXT NOT NULL,
    due_days      INTEGER NOT NULL DEFAULT 0,
    active        BIGINT NOT NULL DEFAULT 1,
    created_by    TEXT NOT NULL DEFAULT '',
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    ended_at      TIMESTAMPTZ
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_training_exam_assignments_active
    ON training_exam_assignments (exam_id, target_kind, target_value) WHERE active = 1;

CREATE TABLE IF NOT EXISTS training_exam_tasks (
    id              BIGSERIAL PRIMARY KEY,
    tenant_id       BIGINT NOT NULL DEFAULT 1 REFERENCES tenants(id),
    employee_id     BIGINT NOT NULL REFERENCES hygiene_employees(id) ON DELETE CASCADE,
    exam_id         BIGINT NOT NULL REFERENCES training_exams(id) ON DELETE CASCADE,
    enrollment_id   BIGINT REFERENCES training_enrollments(id) ON DELETE CASCADE,
    source          TEXT NOT NULL CHECK (source IN ('course', 'station', 'assigned')),
    status          TEXT NOT NULL DEFAULT 'assigned' CHECK (status IN ('assigned', 'passed', 'failed', 'expired')),
    assigned_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    due_at          TIMESTAMPTZ,
    best_score      INTEGER NOT NULL DEFAULT 0,
    attempts_used   INTEGER NOT NULL DEFAULT 0,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_training_exam_tasks_enrollment
    ON training_exam_tasks (enrollment_id) WHERE enrollment_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_training_exam_tasks_standalone
    ON training_exam_tasks (employee_id, exam_id) WHERE enrollment_id IS NULL AND status = 'assigned';
CREATE INDEX IF NOT EXISTS idx_training_exam_tasks_employee
    ON training_exam_tasks (employee_id, status, due_at);

CREATE TABLE IF NOT EXISTS training_exam_attempts (
    id                 BIGSERIAL PRIMARY KEY,
    tenant_id          BIGINT NOT NULL DEFAULT 1 REFERENCES tenants(id),
    task_id            BIGINT NOT NULL REFERENCES training_exam_tasks(id) ON DELETE CASCADE,
    employee_id        BIGINT NOT NULL,
    exam_id            BIGINT NOT NULL,
    attempt_no         INTEGER NOT NULL,
    status             TEXT NOT NULL DEFAULT 'in_progress' CHECK (status IN ('in_progress', 'submitted', 'auto_submitted')),
    started_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    submitted_at       TIMESTAMPTZ,
    duration_seconds   INTEGER,
    score              INTEGER NOT NULL DEFAULT 0,
    passed             BIGINT NOT NULL DEFAULT 0,
    question_snapshot  JSONB NOT NULL DEFAULT '[]'::jsonb,
    answers            JSONB NOT NULL DEFAULT '{}'::jsonb,
    violation_count    INTEGER NOT NULL DEFAULT 0,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (task_id, attempt_no)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_training_attempts_in_progress
    ON training_exam_attempts (task_id) WHERE status = 'in_progress';
CREATE INDEX IF NOT EXISTS idx_training_attempts_employee
    ON training_exam_attempts (employee_id, exam_id, submitted_at DESC);

CREATE TABLE IF NOT EXISTS training_practical_submissions (
    id                     BIGSERIAL PRIMARY KEY,
    tenant_id              BIGINT NOT NULL DEFAULT 1 REFERENCES tenants(id),
    enrollment_id          BIGINT NOT NULL REFERENCES training_enrollments(id) ON DELETE CASCADE,
    chapter_id             BIGINT NOT NULL REFERENCES training_chapters(id) ON DELETE CASCADE,
    employee_id            BIGINT NOT NULL,
    attempt_no             INTEGER NOT NULL DEFAULT 1,
    photos                 JSONB NOT NULL DEFAULT '[]'::jsonb,
    video_rel_path         TEXT NOT NULL DEFAULT '',
    video_poster_rel_path  TEXT NOT NULL DEFAULT '',
    video_status           TEXT NOT NULL DEFAULT 'none' CHECK (video_status IN ('none', 'uploading', 'transcoding', 'ready', 'failed')),
    video_error            TEXT NOT NULL DEFAULT '',
    note                   TEXT NOT NULL DEFAULT '',
    status                 TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected')),
    reviewer_id            BIGINT REFERENCES hygiene_employees(id) ON DELETE SET NULL,
    reviewed_at            TIMESTAMPTZ,
    reject_reason          TEXT NOT NULL DEFAULT '',
    created_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (enrollment_id, chapter_id, attempt_no)
);
CREATE INDEX IF NOT EXISTS idx_training_practical_status
    ON training_practical_submissions (status, created_at);

CREATE TABLE IF NOT EXISTS training_settings (
    id                     BIGINT PRIMARY KEY DEFAULT 1,
    tenant_id              BIGINT NOT NULL DEFAULT 1 REFERENCES tenants(id),
    webhook_id             BIGINT REFERENCES wecom_push_webhooks(id) ON DELETE SET NULL,
    weekly_enabled         BIGINT NOT NULL DEFAULT 1,
    weekly_dow             INTEGER NOT NULL DEFAULT 1,
    weekly_time            TEXT NOT NULL DEFAULT '09:00',
    minutes_per_1000_chars NUMERIC(4,1) NOT NULL DEFAULT 3.0,
    updated_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (id = 1)
);
INSERT INTO training_settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING;
