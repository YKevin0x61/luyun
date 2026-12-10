-- 0075 备货品自己的时间跨度
--
-- 时间跨度从计划页的页面级筛选挪到备货品属性：每个品按自己设置的窗口
-- 算参考值、写快照、对实际销量。默认 24 小时，与迁移前的页面默认值一致，
-- 所以已有品上线后数字不变；只有之后手改的品才按新跨度算。
--
-- 与 shelf_life_hours（保质期，配方里「24 小时保质」用）是两件事，不复用。
-- 只加成性变更；幂等。

ALTER TABLE "prep_items"
    ADD COLUMN IF NOT EXISTS "horizon_hours" INTEGER NOT NULL DEFAULT 24;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'prep_items_horizon_hours_check'
          AND conrelid = 'prep_items'::regclass
    ) THEN
        ALTER TABLE "prep_items"
            ADD CONSTRAINT "prep_items_horizon_hours_check"
            CHECK ("horizon_hours" IN (2, 24, 48, 72, 168));
    END IF;
END
$$;

COMMENT ON COLUMN "prep_items"."horizon_hours" IS
    '这个品算备货参考值/写快照用的时间跨度（小时），2/24/48/72/168，默认 24';
