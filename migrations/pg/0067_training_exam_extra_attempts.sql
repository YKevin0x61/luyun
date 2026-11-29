-- 培训考试：给单个任务加派次数（spec §9「次数用尽管理端可加派次数」）
-- 只做加成：不重置历史 attempts，考试本身的 max_attempts 也不动。
ALTER TABLE training_exam_tasks
    ADD COLUMN IF NOT EXISTS extra_attempts INTEGER NOT NULL DEFAULT 0;
