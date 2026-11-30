-- 职级 / 岗位分列（2026-11-30 用户裁定）
--
-- 花名册原来只有一个自由文本 `job_title`（「头衔，比如领班」），而它同时装着两件不同的事：
--
--   * **职级**（管理阶梯）：A级主管 / 主管 / A级副主管 / 副主管 / 先锋队 / A级领班 / 领班 / 员工
--     —— 有固定档位、有先后顺序，考勤表要按它排；档位清单存 `app_settings.employee_ranks`，
--     设置页可改（增删 / 改名 / 上下移）。
--   * **岗位**（干哪一摊）：主西饼 / 明档 / 帮熟笼 …… 自由文本，一家店一种叫法，不该被下拉框住。
--
-- 所以拆成两列：`job_rank` 是职级（受控，NOT NULL DEFAULT '员工'），`job_title` 从此只表示岗位。
-- 显示口径统一是「岗位空了显示职级」（`services/identity/ranks.py` 的 `display_title`）——
-- 管理层大多没有岗位名，卡片上落回职级正是他们要的那一行字。
--
-- 回填：现有 7 位管理人员的 `job_title` 写的本来就是职级（主管 / A级副主管 / …），
-- 按文本原样搬到 `job_rank`，再把 `job_title` 清空（岗位留空 = 显示职级）。
-- 每人一条 UPDATE，幂等：跑第二次时 `job_title` 已经是空串，一条都不命中。

ALTER TABLE hygiene_employees ADD COLUMN IF NOT EXISTS job_rank TEXT NOT NULL DEFAULT '员工';

UPDATE hygiene_employees SET job_rank = '主管', job_title = '' WHERE job_title = '主管';
UPDATE hygiene_employees SET job_rank = 'A级副主管', job_title = '' WHERE job_title = 'A级副主管';
UPDATE hygiene_employees SET job_rank = '副主管', job_title = '' WHERE job_title = '副主管';
UPDATE hygiene_employees SET job_rank = '先锋队', job_title = '' WHERE job_title = '先锋队';
UPDATE hygiene_employees SET job_rank = 'A级领班', job_title = '' WHERE job_title = 'A级领班';
UPDATE hygiene_employees SET job_rank = '领班', job_title = '' WHERE job_title = '领班';
UPDATE hygiene_employees SET job_rank = 'A级主管', job_title = '' WHERE job_title = 'A级主管';
