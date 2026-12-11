-- 0077 备货品时间跨度补 14 小时
--
-- 0075 的五档是按「整段 24 小时的倍数」挑的；14 小时是短窗口，
-- 和 2 小时一样只有一段，段长就是跨度本身。约束必须同步放宽，否则
-- 编辑弹窗能选、PATCH 却会被数据库打回。
--
-- 只加成性变更；可重复执行。

ALTER TABLE "prep_items"
    DROP CONSTRAINT IF EXISTS "prep_items_horizon_hours_check";

ALTER TABLE "prep_items"
    ADD CONSTRAINT "prep_items_horizon_hours_check"
    CHECK ("horizon_hours" IN (2, 14, 24, 48, 72, 168));

COMMENT ON COLUMN "prep_items"."horizon_hours" IS
    '这个品算备货参考值/写快照用的时间跨度（小时），2/14/24/48/72/168，默认 24';
