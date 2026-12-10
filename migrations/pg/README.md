# PostgreSQL schema

`0001_initial_schema.sql` 是**冻结**的初始 schema（全部建表语句 + 多租户 `tenant_id`）。
它当年由 `scripts/archive/sqlite_to_pg_schema.py` 从 SQLite schema 生成，现在生成器和
SQLite schema 本身都已随 ADR 0089 退役——**不要再重新生成 `0001`**，此后的结构变更一律
走下面的增量脚本（现在 `db_core/schema.py` 只剩表名清单，DDL 只在这里）。

应用：

```bash
psql -d luyun -v ON_ERROR_STOP=1 -f migrations/pg/0001_initial_schema.sql
```

⚠️ 该脚本是 `DROP TABLE` + `CREATE TABLE`，**会清空目标库**，只能用于初次建立。

同一批脚本也用于测试：`tests/conftest.py` 在会话开始时按序号把 `migrations/pg/*.sql`
全部应用到专用测试库 `luyun_test`（`0001` 是 bootstrap-only，所以只在空库上跑）。

## 增量迁移（既有库）

`0001` 之后新增的索引/列放在带序号的小脚本里，全部写成幂等 DDL（`IF NOT EXISTS`），
可重复执行。

**推荐做法：更新作业自动应用**——「系统更新」的 Update Job 在 `installing`（已切到新树）
之后、`restarting` 之前有一个 `applying_migrations` 阶段，用**新树自己的**
`scripts/apply_db_migrations.py` 把待应用脚本跑完（迁移 SQL 随发行包下发，所以只有新树里
的这份代码读得到它们——作业进程本身跑的是旧树代码，见 ADR 0096）。没有待应用项时该阶段跳过，
失败则更新作业失败并回滚代码树。

**兜底：Admin 界面手工应用**——「系统更新」区块里有一块「数据库迁移」，会列出待应用的脚本
并支持一键应用（`GET /api/db-migrations` 列出待应用脚本，`POST /api/db-migrations/apply`
应用）。升级到第一个带 `applying_migrations` 的发行包时作业还是旧代码，那一次走这里；需要单独
补应用时同样走这里。两条路用的是同一套 `services/db_migrations` 逻辑与同一张
`schema_migrations` 记录表，所以发版时不必记得敲 psql，也不会出现「代码升了、schema 没升」
这种只在运行期才暴露的错位。

想手工应用也可以：

```bash
psql -d luyun -v ON_ERROR_STOP=1 -f migrations/pg/0002_hygiene_indexes.sql
```

| 脚本 | 内容 | 不执行的后果 |
|---|---|---|
| `0002_hygiene_indexes.sql` | 卫生系统 8 个索引（capture_id 反查、驳回判据、事件保留）+ `hygiene_board_events.reason` | 不报错，但原图接口退化成每请求 6 次全表扫描；驳回原因功能降级为不显示 |
| `0003_hygiene_board_ticket.sql` | `hygiene_board_events.ticket_id` 列 + `idx_hygiene_board_events_ticket` 索引（整改驳回的关联键） | 员工端看不到整改单被驳回，也拿不到驳回原因 |
| `0004_logs.sql` | 日志表 `logs` 进 PostgreSQL（SQLite 的 `data/logs.db` 已退场） | 日志写入全部失败（`relation "logs" does not exist`），`/logs` 页面与 `GET /api/logs/*` 无数据 |
| `0005_scheduling.sql` | 排班系统第一批表：`staff_shifts`（班次表，含白班/夜班两行）、`staff_assignments`（排出来的结果）、`scheduling_rules`（一人一条轮转规则） | 排班页面与 `/api/scheduling/*` 全部报错（`relation "staff_shifts" does not exist`），店长打不开月历 |
| `0006_scheduling_zone_defaults.sql` | `scheduling_zone_defaults`：每人每班次一个固定工作区（区名单仍在 `hygiene_zones`，不搬表） | 店长在排班页配不了工作区，排出来的行 `zone_id` 恒为空 |
| `0007_scheduling_overrides.sql` | `scheduling_overrides`：单日覆盖（某人某天跟规则不一样的那一天，班次+工作区整天快照） | 店长改某天（改班次/改成休/换区）与改规则都 503 并点名这个文件（展开要先读覆盖表）；月历与当日接口照常 200，只是「这天被改过」的青点永远不会出现（标记数的是 `staff_assignments.source`） |
| `0008_scheduling_requests.sql` | `scheduling_requests`：请假申请（一次申请一条，同一个人可以有多条，`kind`/起止日/状态/事由），批准后那几天写成 `kind=leave` 的单日覆盖 | 员工端提不了假、看不了自己的申请，店长的「待办」页 503 并点名这个文件；月历、当日、`/me` 与改某天照常工作（那几条读路径根本不查这张表：请假标记来自 0007 的覆盖记录，读不到就当没有） |
| `0009_scheduling_swap.sql` | `scheduling_requests."peer_employee_id"` 列（换班跟谁换）+ `idx_scheduling_requests_peer` 索引 + 未落定换班的局部唯一索引 `idx_scheduling_requests_swap_once`（同一对同一天只挂一条）；换班与请假共用 0008 那张表，靠 `kind` 分开 | 员工提不了换班（**请假照常**：读路径捕到缺列就按「没有换班」降级，写路径才 503 并点名这个文件）；店长「待办」里不会再出现**新的**换班卡 —— 这一列不在、表里却已经排上队的换班，会让那期间整页待办 503 并点名这个文件（看着像请假也打不开）。把列补回来页面就照常开：那一行的对方已经随列丢了（`DROP COLUMN` 连值一起走），那张卡补不回来 —— 渲染时会跳过它并记一条日志，不会拿空值当「对方」写排班；新提的换班照常走完 |
| `0010_shift_duty_slot.sql` | `staff_shifts."duty_slot"` 列（`day`/`night`/NULL）：这条班次的人做哪一档卫生日常检查，按**班次 id** 认而不是按名字（票 10）。回填现有的「白班」「夜班」两条 | 排班页面与 `/api/scheduling/*` 报 503 并点名这个文件（`list_shifts` 要读这一列，缺列就走 `not_migrated` 那条出口）；同时卫生的员工端交不了任何日常检查（公共层那个只读入口捕到缺列就按「还没接上」降级 —— 员工看到的是「今天没有要交的日常」，不是 500）。**这一条要先应用再看页面** |
| `0012_wecom_hygiene_feed.sql` | `wecom_push_webhooks."hygiene_feed"` 列：把某个企业微信群标成「卫生群」，卫生提醒与验收照片只发它 | 「企微推送」页的地址列表变空（查询捕到缺列就按空列表返回），编辑 / 停用报「webhook 不存在」；卫生侧同样挑不出群 —— **卫生消息一条都不发** |
| `0013_hygiene_wecom_shares.sql` | `hygiene_wecom_shares`：验收照片进群的分享记录（幂等键 + 发送状态 + 重试计数） | **验收照常成功**（代码侧探测到缺表会降级跳过推送，不会让验收事务回滚），但验收照片一张都发不出去，日志里只有一行「未建（迁移 0013 未应用）」 |
| `0014_hygiene_share_pair_image.sql` | `hygiene_wecom_shares."extra_capture_id"` 列：专项前后对照的「前」那张图（主列存「后」），发送时现拼成一张左前右后的对照图 | flush 的查询要读这一列 —— 缺列时**所有**验收照片都发不出去（每轮 flush 报一次错，日志可见）；验收本身照常成功 |
| `0015_hygiene_employee_admin_caps.sql` | `hygiene_employees."admin_caps"` 列：员工的管理能力逐项开关（JSON 数组文本），并按升级前行为回填 `permission = '管理员'` 那三项目 | 花名册里所有员工都变成「没有任何管理能力」（判定以 `admin_caps` 为准，`permission` 那一列不再作数） |
| `0016_wecom_push_subscriptions.sql` | 推送订阅的新模型：`wecom_push_subscriptions`（内容类型 × 渠道/群组）、`wecom_channel_groups`、`wecom_channel_group_members`、`wecom_push_outbox`（队列表兼发送记录），按**三条规则**回填现有收件人，并把 `wecom_push_logs` / `hygiene_wecom_shares` 的历史行搬进 `wecom_push_outbox` | 新代码读不到任何订阅 → **一条推送都发不出去**（卫生提醒、验收照片、采集告警、日报全停）；发送记录页空 |
| `0017_wecom_outbox_sending_at.sql` | `wecom_push_outbox."sending_at"` 列：这一行**进入发送的时刻**，也是「卡在 sending」的兜底判据（进程在 `mark_sending` 之后退出时，留给下一次派发把行捞回来） | 兜底查询捕到缺列 → 卡在 `sending` 的行**永远捞不回来**（就是票 03 返工修的那个缺口）；`mark_sending` 那条 UPDATE 也会整条落空（行留在 `pending`，投递照常，只是状态机少跳一步） |
| `0018_wecom_push_jobs_topic.sql` | 推送任务不再持有收件人：`wecom_push_jobs."topic_id"`（内容类型，按旧 `push_type` 回填）与 `"params_json"`（参数，从旧 `date_range_mode` / `station` / `schedule_time` 搬进来）两列，并给旧列 `webhook_id` 补默认值 | 任务列表与详情查询整条落空（缺列 → 页面「定时任务」空、`dispatch_due_jobs` 一条都不入队，**定时推送全停**）；新建任务也会失败（`webhook_id` 是 NOT NULL 而新代码不再写它）。收件人本身不受影响（那由 0016 的订阅决定） |
| `0019_wecom_push_audit.sql` | 配置变更历史 `wecom_push_audit`（只追加：时间 / 操作人 / 动作 / 对象 / 前后值快照）+ 两条按时间倒序的索引 | **配置变更不报错、只是不留痕**：审计写失败被吞成一行日志（`db_core/wecom_audit_repo.py`），所以页面「变更历史」tab 一直空、「谁在什么时候把这个群停用了」查不出来。渠道 / 订阅 / 任务本身照常工作 |
| `0020_hygiene_employee_profile.sql` | 员工档案四列 `hygiene_employees."id_card_no"` / `"health_cert_date"` / `"base_salary"` / `"hire_date"`（全可空、无默认值）+ 身份证号的部分唯一索引 `idx_hygiene_employees_id_card`（`tenant_id, id_card_no`，`WHERE id_card_no IS NOT NULL`） | **所有读员工行的路径整条报错、页面 500**（缺列：`column e.health_cert_date does not exist`）—— 不只花名册，员工登录、审批、员工端「我的」与排班读名单都要 `SELECT` 这几列。这里**刻意不做降级**：读不到档案时把它当"没填"渲染，会让所有人静默变成「待补」、底薪空着也能批准，比报错更难查。应用后即恢复。健康证到期日是派生值、不落库（ADR 0098） |

| `0021_overtime_entries.sql` | 加班与补钟台账 `overtime_entries`（票 01）：一条 = 一个**自然日** + 一个**带符号的半小时数**（`half_hours`，`CHECK <> 0`，±24 = ±12 小时）+ 必填事由 + 状态机（`pending` / `approved` / `rejected` / `cancelled` / `voided`），配三条索引（待办 / 我的记录 / 按日期统计） | 「加班与补钟」页整页 503 并点名这个文件（`OvertimeLedger` 的每个方法都把缺表异常转成 `not_migrated`）：员工提交、撤回与月度净时长都不可用。排班 / 卫生 / 员工登录不受影响（那几条路不碰这张表） |
| `0024_drop_prep_batch_tables.sql` | **例外：非加成性**（见下）。备货计划不再登记备货数量（ADR 0111）：删掉 `prep_batches` / `prep_stock_movements` 两张表，并清掉三张计划快照表上只服务批次模型的废列（`prep_plan_items.available_qty` / `.risk_level`、`prep_plan_item_slots.available_qty`、`prep_plan_runs` 的三个风险计数） | 不应用也不报错：新代码既不读也不写这些表与列，先切代码还是先跑迁移都不影响可用性 —— 代价只是库里多留两张死表、快照表上多几个恒为 0 的列 |
| `0025_prep_closed_days.sql` | `prep_closed_days`：店自己的**歇业日历**（整天不做生意的营业日，如春节 / 国庆头几天）。落在这些日子的时段不进建议，它们也从「完整营业日」样本里剔除 | 不应用也不报错：`_load_closed_days` 读不到表就按「没有歇业日」降级（一行 warning）。代价是节假日那天会照同星期算出一份看着像模像样的建议 —— 实测国庆当天给过「52 个品、合计 1311」，金莎的信心还是 `high`，师傅照做就是报废 |
| `0026_statutory_holidays.sql` | `statutory_holidays`：**法定节假日日历**（考勤面，票 02）。一条 = 一个自然日 + 名称，日期唯一（同一天重复标记是覆盖）；`ATTENDANCE_TABLES` 里只读列在数据浏览器，写入口是管理端「节假日日历」页。它是「法定节假日补休」（ADR 0113）的**唯一依据** —— 代码里没有写死的年度表 | 「节假日日历」页读 / 标 / 取消三条都 503 并点名这个文件（`HolidayCalendar` 把缺表异常转成 `not_migrated`）；补休因此算不出来（票 03 读的就是这张表）。其余功能不受影响（排班 / 卫生 / 加班 / 员工登录都不碰它） |
| `0027_attendance_ledger.sql` | `attendance_ledger`：**月度考勤台账**（考勤面，票 03）。员工 × 自然月一行（唯一键 `tenant_id, employee_id, month`）：假期期初余额、封账后的本月结余（存假）与四个手填列（本月班次 / 是否住宿 / 借调门店 / 是否离职）。它是存假跨月结转的载体（ADR 0113）：封账写它的是票 04、手填列写它的是票 05，票 03 只读它算「上月存假」。`ATTENDANCE_TABLES` 里只读列在数据浏览器 | 考勤表整页 503 并点名这个文件（票 03 的读路径要读它 —— `AttendanceStore` 把缺表异常转成 `not_migrated`，与缺 0026 同一个出口）：实际出勤、例休、补休、生日假、年假、上月存假与存假一个都算不出来。其余功能不受影响（排班 / 卫生 / 加班 / 节假日日历都不碰它） |
| `0030_prep_plan_rebuild.sql` | **例外：非加成性**（第二例，见下）。备货计划重建（ADR 0117）：删掉三张计划快照表（`prep_plan_runs` / `prep_plan_items` / `prep_plan_item_slots`）与歇业日日历（`prep_closed_days`），重建为「一天一行」的 `prep_plan_days` + 「一行一个品」的 `prep_plan_entries`，另建员工当日档口 `prep_staff_station_picks`；`prep_items` 加一列 `kind`（厨房做的 / 要买的，按 `category` 回填）。`prep_items` 与 `semi_finished_rules` 原样保留 | 不应用也不报错：新代码只读新表，旧表在不在都不影响 —— 代价是页面读到空清单（`prep_plan_days` 缺表时服务层会 500 并点名这个文件）。被删的旧计划记录是 2026-04 / 08 的测试性质数据，`prep_closed_days` 一条都没有，删除不构成业务损失 |
| `0028_staff_assignments_half_rest.sql` | `staff_assignments."half_rest"`（考勤面，票 07）：**半天休** —— 那天仍然只挂本来那个班次，只在结果行上加一个「是否休半天」的布尔式标志（BIGINT 0/1，`NOT NULL DEFAULT 0`）。见 `GLOSSARY.md` 的「半天休」与 ADR 0114。考勤表页（`AttendanceStore.set_half_rest`）与排班周表的「休半天」笔都能设它（周表走 `POST /api/scheduling/overrides/batch` 的 `action=half_rest`），排班月历 / 员工端只读地显示它，例休折算时那天算 0.5 天出勤 | **考勤表整页 503 并点名这个文件**（票 07 的读路径要 SELECT 这一列，`AttendanceStore` 把缺列转成 `not_migrated`）；`/api/scheduling/*` 那几条也一起 503（周表 / 员工端整月 / 今天要读它才分得出四态）。不应用也**不弄坏既有查询**：加列带默认值，月历人数、`/me`、卫生的当日分工（`services/identity/duty.py` 连这一列都不 SELECT）照常 |
| `0039_prep_rules_fix_unit_drift.sql` | **例外：非加成性（数据修正）**。虾饺的三条配方系数（堂食 / 外卖 / 外卖1只）单位写「份」、备货品主数据是「个」—— 备货建议按 `(名字, 单位)` 配对，主菜销量全挂在 `虾饺(份)` 上，清单读 `虾饺(个)` 恒为 0。按店长口径把单位改成「个」、系数 1 → 3（一份虾饺皇 = 3 个虾饺） | 不应用也不报错：那三条规则照旧不产生参考值（页面显示 0），与「单位漂移」这个已知缺陷同症状；应用后虾饺的参考值立刻恢复正常 |
| `0040_scheduling_overrides_voided.sql` | `scheduling_overrides."voided"`（排班面，2026-10-29）：**「清空这一天」** 的布尔式标志（BIGINT 0/1，`NOT NULL DEFAULT 0`）。`voided=1` 的覆盖行 = 这天不按轮转规则排、也没有排班结果行 —— 周表「清」笔写它（同时 DELETE 那天的 `staff_assignments` 行），`_expand_rows` 见到它跳过不重铺。空白本身仍由「没有结果行」表达，读取端不用改 | **排班 503 并点名这个文件**（`_expand_rows` 要 SELECT 这一列，缺列走 `not_migrated`）；周表「清」写不进去。不应用不会弄坏既有数据：加列带默认值，既有覆盖行一律回填 0（正常覆盖），应用前后读接口与展开行为完全一样 |
| `0046_wastage_amendments.sql` | 损耗登记的更正（2026-11-07）：`wastage_records` 加 `revoked_at` / `revoked_by_kind` / `revoked_by_employee_id`（撤回 = 软删，所有读路径加 `revoked_at IS NULL`），新建 `wastage_record_revisions`（每次更正留一条 `edit` / `revoke` 的整行 JSON 快照，不含照片）+ 按记录查的索引 | 不应用也不报错：新列全可空、既有读路径不 SELECT 它们，记损耗 / 列表 / 统计照常。代价是「24 小时内本人可以改一笔 / 撤回一笔」这两条写路径 503 并点名这个文件（`not_migrated` 出口），员工看到的是「暂时不能更正」 |
| `0041_employee_resignation.sql` | `hygiene_employees."resigned_at"`（员工面，2026-10-29）：离职改成**带日期的状态**，取代二元开关 `disabled`（ADR 0123）。`NULL` = 在职、`''` = 已离职但日期待补、`YYYY-MM-DD` = 已离职（当天仍上班，次日切断）。同时把存量 `disabled = 1` 的人回填成 `''`；`disabled` 列**保留不读不写** | **花名册 / 登录 / 排班 / 考勤表 / 导出件一起 503 或报错并点名这个文件**：这些读路径都要 SELECT 这一列（`not_migrated` 出口）。不应用不会弄坏既有数据，但「登记离职」写不进去、存量停用的人也不会按离职算 |
| `0049_prep_review_signals.sql` | 备货复盘信号（票 01）：新表 `prep_plan_events`（手改 / 完成 / 售罄 / 窗口结束事件）与 `prep_plan_context`（一天一行的节假日 / 天气 / 上班人数 / 备注快照），`prep_plan_actuals` 加 7 列销量轨迹（窗口后 1h / 2h、次日同钟点、堂食 / 外卖 / 退菜、逐小时曲线），`wastage_records` 加 3 列对齐备货品（`prep_item_id` / 窗口起止） | 不应用：事件、环境信号与销量轨迹无表无列，复盘采集侧写不进去；既有备货计划与复盘四指标照常 |
| `0050_dining_traffic.sql` | 客流/翻台按小时一行（票 10）：`dining_traffic` 存截断到整点的 `snapshot_at`、`plan_day`（自然日）、在座人数 / 开台数 / 总桌数三个汇总数；`UNIQUE (tenant_id, snapshot_at)` 让同一小时只留一行，写入 upsert 刷新数值，索引按「某天 → 时间顺序」建 | 不应用：`record_hourly` 每次采集只记一行 warning（采集本身不受影响，`run_cycle` 里是独立 try/except），复盘页与 90 天清理都读不到客流曲线 |
| `0051_prep_context_quality.sql` | 备货复盘环境信号补四项（票 08）：`prep_plan_context` 加 `data_quality_json`（当日订单条数 / 首末单时刻 / 快照覆盖小时 / 采集最近成功）、`runtime_json`（营业时段与来源：`prep_plan_runtime` → `scraper_runtime` → 默认 07:00/21:30）、`kitchen_json`（已出餐行数 / 中位出餐分钟 / 催菜 / 等叫）、`is_workday`（法定节假日 → 非工作日；周末按营业日，调休 / 补班暂不可知） | 不应用：`write_snapshot` 的环境信号 upsert 与复盘页的 context 读取都会因缺列报错（写失败被兜成一条日志），四项信号一直为空；既有计划与复盘四指标照常 |
| `0053_staff_meal.sql` | 员工餐采购（ADR 0135）：新表 `staff_meal_menu_days`（一天一行的午餐 / 晚餐 / 饮品菜单，`freeform` 标记自主发挥日）、`staff_meal_orders`（一天一张采购单：`draft` / `submitted`、推送状态、每次提交 +1 的 `push_seq`）、`staff_meal_order_dishes`（单内菜品快照，重传菜单不覆盖已提交单）、`staff_meal_order_items`（采购条目，`dish_id` 为空 = 单据级「其他采购项」） | 不应用也不报错：员工餐页与上传接口报 `not_migrated` 并提示去 Admin「系统更新 → 数据库迁移」应用这个文件，其它模块不受影响 |
| `0054_work_tasks.sql` | 工作台「任务」域（ADR 0131–0133，任务面）：7 张表 —— 任务定义 `work_task_definitions`（一次 / 定期、指派口径、每期截止时刻）、定义成员 `work_task_definition_members`、期实例 `work_task_instances`（内容快照 + 状态机 todo / pending / passed / cancelled）、实例成员 `work_task_instance_members`、提交 `work_task_submissions`（提交人快照 / late / 验收状态与驳回理由）、提交照片 `work_task_submission_photos`、任务图片台账 `work_task_images`（完成照 / 参考图，按 capture_id 记归属） | 不应用也不报错：任务页与 `/api/tasks/*` 报 `not_migrated`（503）并提示去 Admin「系统更新 → 数据库迁移」应用这个文件，其它模块不受影响 |
| `0059_hygiene_capture_ledger_indexes.sql` | 照片台账（`services/hygiene/captures_ledger.py`）扩到 10 路后，后四路（教材左/右、仪容实拍、仪容标准图）的 capture_id 索引 —— 0002 只给前 6 路建过 | 不应用不报错：图片端点默认 `variant=original`，那四类原图的反查退化成全表扫描（教材 / 仪容图照常下发，只是慢一点） |
| `0060_overtime_entries_status_check.sql` | 加班登记与存假抵扣合成一台状态机（ADR 0153）后，把 `overtime_entries.status` 的词表钉进库（pending / approved / rejected / cancelled / voided），与 0042 的抵扣表同口径 | 不应用也不报错：服务层仍只写这五个值，只是数据库少最后一道兜底 |
| `0070_app_sessions.sql` | App 端会话令牌（ADR 0172）：`app_sessions` 一张表装员工与超管两种主体，只存 access/refresh 的 sha256；access 2 小时，refresh 员工 60 天 / 超管 14 天。纯加成，旧版本看不到这张表 | App 登录、刷新、退出全部 503（`/api/app/auth/*` 要读写这张表）；旧 cookie/`?token` 链路不受影响 |
| `0071_app_notifications.sql` | App 站内通知（ADR 0173）：`app_notifications` 按人落库，`(tenant_id, employee_id, dedupe_key)` 唯一索引去重，90 天清理。纯加成 | 站内通知列表/未读数/已读接口不可用，任务、排班、培训等接入点也写不进通知；登录与业务写操作本身不依赖它 |
| `0072_idempotency_keys.sql` | 幂等键（ADR 0174）：`idempotency_keys` 以 `(tenant_id, employee_id, key)` 唯一，缓存 2xx 响应体供 outbox 重试回放，主键叫 `entry_id` 避开驱动的 `id` 自增假设。纯加成 | 带 `Idempotency-Key` 的 App 写请求降级为直接执行（`IdempotencyUnavailable`），无法保证重试只执行一次；不带该头的调用完全不受影响 |
| `0073_app_media_tickets.sql` | App 视频媒体票据（票 10）：`app_media_tickets` 只存票据 sha256，绑定 `video_id`，10 分钟过期。纯加成 | 视频章取不到短期播放票据，播放器无法拉流；课程文本、考试与其它页面不受影响 |
**`0001` 带 `luyun:bootstrap-only` 标记**：它含 `DROP TABLE`，只用于初次建库，
Admin 面板靠这行标记把它永久排除在待应用之外（`test_db_migrations.py` 会校验这个标记，
别删）。

**`0024` 与 `0030` 是非加成性例外**：它们 `DROP TABLE` / `DROP COLUMN`，而上面那条规矩是
增量脚本只做加成性变更。允许它们的理由写在脚本头注释里 —— 单机单实例、更新作业在
`applying_migrations` 阶段同批切代码与 schema，不存在「旧代码跑新 schema」的窗口；
被删的是从来没被用起来的执行记录。决策见 [ADR 0111](../../docs/adr/0111-prep-plan-does-not-track-produced-qty.md)
与 [ADR 0117](../../docs/adr/0117-prep-plan-rebuild-round-one-question.md)。
**再要破这条规矩之前先问一次**：两次都已经问过了，第三次尤其要问。

**为什么不在启动时自动补**：`_connect_postgres` 明确不承担结构变更（见其 docstring），
「schema 是谁改的」要可追溯。所以**改了结构就必须出脚本**，没有「重启即自愈」这条捷径。

**发布新版时的检查清单**：如果本次新增/改动了表或索引，就要同时出一个 `000N_*.sql`
（只做加成性变更）并**提交**——发行包按 `git archive HEAD` 打包，没提交的脚本不会进包，
门店也就应用不到。

运行期的 SQL 仍按 `?` 占位符与 `rowid` 的老写法书写，由驱动边界的方言层转成 PostgreSQL
方言——见 `db_core/backend/dialect.py`（SQLite 已退场，方言层保留）。

## 数据迁移注意事项

**导入数据后必须重置 identity 序列。**

用 `copy_records_to_table` 或 `INSERT ... (id, ...)` 显式写入主键时，PG 的
identity 序列**不会跟着推进**。之后任何不带 `id` 的 INSERT 都会从 1 开始生成
主键，直接报：

```
duplicate key value violates unique constraint "orders_pkey"
DETAIL:  Key (id)=(3) already exists.
```

这个坑在本次验证中真实触发过。每次导入数据后跑一次：

```sql
DO $$
DECLARE r RECORD; seq TEXT;
BEGIN
  FOR r IN
    SELECT c.relname FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.relkind = 'r' AND n.nspname = 'public'
      AND EXISTS (SELECT 1 FROM pg_attribute a
                  WHERE a.attrelid = c.oid AND a.attname = 'id' AND a.attnum > 0)
  LOOP
    seq := pg_get_serial_sequence('public.' || quote_ident(r.relname), 'id');
    IF seq IS NOT NULL THEN
      EXECUTE format(
        'SELECT setval(%L, COALESCE((SELECT MAX(id) FROM public.%I), 1))',
        seq, r.relname);
    END IF;
  END LOOP;
END $$;
```

`0001_initial_schema.sql` 只对 `tenants` 做了 setval——建表时其余表都是空的。

## 停机迁移流程

前置：目标 PG 库已应用 `0001_initial_schema.sql`；已确认可停机（多店前提下的
一次性切换）。

```bash
# 1. 停应用（迁移期间源库必须静止，否则会漏掉增量）
systemctl stop luyun          # 或 docker compose -f deploy/docker-compose.yml stop luyun

# 2. 备份源库——回滚靠它
sqlite3 data/app.db ".backup 'backups/pre-pg-migration.db'"

# 3. 预演：只统计两侧行数与依赖顺序，不写库
.venv/bin/python scripts/archive/migrate_sqlite_to_postgres.py --dry-run

# 4. 执行（每表 TRUNCATE + COPY，可重复执行；结束后自动重置 identity 序列）
.venv/bin/python scripts/archive/migrate_sqlite_to_postgres.py --apply

# 5. 切换后端并启动
DATABASE_BACKEND=postgres .venv/bin/uvicorn main:app --host 0.0.0.0 --port 8000 --workers 1
```

**冒烟清单**：`/api/healthz` 200 → 后台订单列表有数据 → KDS 厨房屏正常 →
admin 数据浏览器能翻页与编辑一行 → 用原密码能登录后台。

**回滚**：迁移脚本对源库全程只读（`mode=ro`），源库未被改动，所以这一步本身不做破坏性
写入。但**没有「把 `DATABASE_BACKEND` 改回 `sqlite`」这条回滚路**——SQLite 已退场
（ADR 0089），那样改只会让应用启动失败。切库后的数据回滚用 PG 快照（`pg_restore`，
见 `deploy/README.md` §10.4/§10.5）；`data/app.db` 只是历史快照，必要时用它重新灌一次
PG。观察期结束前不要删源库。

迁移脚本本身**不做增量同步**——它是停机窗口内的一次性全量搬运。若将来需要
零停机，要另做双写或逻辑复制，不在此脚本范围内。


## PG 下的备份与导出

**管理后台「备份中心 → 导出备份」打的是整库快照**：`.luyunbak` 的业务数据成员是
`app.pgdump`（`pg_dump --format=custom`），恢复时走 `pg_restore --clean` 整库覆盖——
**没有合并导入**，导入面板只提供「覆盖恢复」。

手工路径（宿主机冷备、页面不可用时）见
[`deploy/README.md` 第 10.4 节](../../deploy/README.md)。

**遗留的「导出 DB / 导入 DB」已收口**：管理后台的 `/api/admin/export/db` 现在打的
也是整库 `pg_dump`（下载名 `luyun-export-<时间戳>.pgdump`，与 `.luyunbak`、更新前
备份、`deploy/backup.sh` 是同一条路径），不再产出 SQLite 时代的 `.db` 逐表导出——
`PgConnection.backup`、`TABLE_DEDUP_KEY` 与 `db_core/backend/sqlite_export.py` 都随
SQLite 一起退场（ADR 0089）。`/api/admin/import/{preview,execute}` 固定返回 400 +
指引，因为逐表合并导入没有对应物：**恢复只剩 `.luyunbak` 整库覆盖这一条路**。

**配方数据取自当前连接**（PG 里的 `sop_*`），不是 `data/app.db` 那份迁移遗留副本。
两者在切换后就会分叉——源库按上面的流程只读保留，配方却继续在 PG 里改——把遗留
副本当备份用，恢复时会把配方回退到迁移那一刻。


## 已知取舍

- **时间戳保持 `TEXT`**（ISO 字符串）、**金额保持 `DOUBLE PRECISION`**，以兼容
  现有查询代码。代价是拿不到 PG 的日期函数，且金额求和会出现浮点尾差
  （实测 `1593.6` vs `1593.5999999999997`）。迁移为 `TIMESTAMPTZ` / `NUMERIC`
  是独立议题。
- **索引暂不以 `tenant_id` 为前导列**：单店阶段该列恒为 1，前导无选择性收益；
  多店数据落库后按实际执行计划再调。
- 13 个单店唯一约束已收敛为 `(tenant_id, ...)` 复合唯一。
- `admin_user` 的 `CHECK (id = 1)` 已移除（它是「只允许一个管理员」的硬编码来源）。
