import { createRouter, createWebHistory } from 'vue-router'
import { hasCap } from '../utils/adminCaps'
import { isLoggedIn } from '../utils/authStatus'
import { buildLoginNextFromRoute } from '../utils/loginNext'
import { staffSessionState } from '../utils/hygieneStaff'
import { staffCapsProbe } from '../utils/staffCaps'
import { installWorkbenchDocument } from '../utils/workbenchDocument'
import { pageMeta, pageTitle } from './pageRoutes.js'

const HygieneAdminLayout = () => import('../views/hygiene/HygieneAdminLayout.vue')
const HygieneStaffAuthLayout = () => import('../views/hygiene/HygieneStaffAuthLayout.vue')
const SchedulingLayout = () => import('../views/scheduling/SchedulingLayout.vue')
const WorkbenchLayout = () => import('../views/workbench/WorkbenchLayout.vue')
const PrepPlanShell = () => import('../views/prep/PrepPlanShell.vue')

// 页面清单（`./pageRoutes.json`）是唯一来源（票 01）：每条路由的「独立外壳 / 免登录」
// 标记与页面标题都从它派生。加一页先改那张表 —— 后端的页面路由清单与两张页面豁免表
// 也对着同一张表校验（`tests/test_spa_page_routes.py`），两边不会各说各话。
function hygieneAdminPage(path, name, loader) {
  return {
    path,
    component: HygieneAdminLayout,
    meta: pageMeta(path),
    children: [{ path: '', name, component: loader }],
  }
}

function hygieneStaffAuthPage(path, name, loader) {
  return {
    path,
    component: HygieneStaffAuthLayout,
    meta: { ...pageMeta(path), staffPageTitle: pageTitle(path) },
    children: [{ path: '', name, component: loader }],
  }
}

/** 工作台人事四个域（排班 / 考勤 / 员工 / 培训）的页面：套人事壳
 *  （SchedulingLayout：窄栏 + 本组的页内 tab + 进「卫生」组的门），页面本体在子记录里。
 *
 *  2026-11-29 用户裁定把九个并列入口收成四个域，域根就是默认 tab。子 tab 用**绝对路径**
 *  登记（与备货计划同一写法），并且每个子路由都必须自己带 meta：父路由的 audience
 *  会合并下来，少了它守卫会拿域根的身份放错人（备货计划那段注释记过同一个坑）。
 *
 *  花名册仍是**人事**页，仍在卫生的数据库与接口上跑，只是 URL 与外壳跟着分组走。 */
function workbenchHrPage(path, name, loader, children = []) {
  return {
    path,
    component: SchedulingLayout,
    meta: pageMeta(path),
    children: [
      { path: '', name, component: loader },
      ...children.map((child) => ({ ...child, meta: pageMeta(child.path) })),
    ],
  }
}

/** 工作台「我的」那一组（员工端）的页面：套工作台外壳（顶上一条窄栏 + 按身份过滤的
 *  导航），页面本体还在子记录里。
 *
 *  `staffProbe: false` 三页一致：页面自己那一次请求本来就分得清 401 与断网，不必先陪
 *  守卫白等一次员工会话探针超时（弱网下最多 4 秒，而这是员工手机上每次导航都要付的）。
 *  **它只免掉员工会话那一次探针**：守卫仍会用管理端会话判一次身份 —— 管理端 cookie
 *  在这类页上只会被员工接口 401，不先拦下来就会落成员工登录页（见守卫里那段注释）。
 *  票 04 时只有两页带它 —— 同前缀两套行为正是 navigation-audit 条目 7 记的问题，
 *  这次收齐。
 *  `realtime: true`：店长改了排班 / 派了活，页面上的格子与待办要跟着变。 */
function workbenchStaffPage(path, name, loader) {
  return {
    path,
    component: WorkbenchLayout,
    meta: { ...pageMeta(path), staffProbe: false, realtime: true },
    children: [{ path: '', name, component: loader }],
  }
}

/** 工作台「产品」那一组（票 07：配方；票 08 的备货计划同组）里套工作台外壳的页面：
 *  壳是 `WorkbenchLayout`（手机档一行页头 + 按身份过滤的底栏），页面本体在子记录里。
 *
 *  **2026-10-08 起这一组的六页全走这个工厂**：阅读 / 打印 / 印码那三页原来不在其中
 *  （理由见下面路由那一段），用户裁定一并套上 —— 组内导航与配色跟同组其余页面对齐。
 *  六页在页面清单里都记 `standalone: true`（那条的语义是「不渲染管理后台那条导航」）。 */
function workbenchKitchenPage(path, name, loader) {
  return {
    path,
    component: WorkbenchLayout,
    meta: pageMeta(path),
    children: [{ path: '', name, component: loader }],
  }
}

const routes = [
  { path: '/', name: 'dashboard', component: () => import('../views/DashboardView.vue'), meta: pageMeta('/') },
  { path: '/admin', name: 'admin', component: () => import('../views/AdminView.vue'), meta: pageMeta('/admin') },
  { path: '/sales-report', name: 'sales-report', component: () => import('../views/SalesReportView.vue'), meta: pageMeta('/sales-report') },
  { path: '/logs', name: 'logs', component: () => import('../views/LogsView.vue'), meta: pageMeta('/logs') },
  { path: '/wecom-push', name: 'wecom-push', component: () => import('../views/WecomPushView.vue'), meta: pageMeta('/wecom-push') },
  // ── 工作台（排班 + 卫生合并成一个子系统，2026-10-04）──────────────────────
  // 票 05 起页面按组落在 URL 上，两组各有自己的壳：
  //   人事 `/workbench/hr/*`（排班 / 考勤 / 员工 / 培训四个域）套 `SchedulingLayout`；
  //   卫生 `/workbench/floor/*`（卫生七页）套 `HygieneAdminLayout`（自带 rail）。
  // 两个壳都靠 `meta.standalone` 让 `App.vue` 不渲染后台导航 —— 这个标记从页面清单派生。
  // 两组的落点（`/workbench/hr/scheduling`、`/workbench/floor/daily`）写在 `utils/workbenchCopy.js`，
  // 两个壳与页内跳转都从那一份常量走，不各写一遍。
  //
  // **票 05 之前那批平铺地址（`/workbench/inbox`、`/workbench/roster` …）随这一票作废**：
  // 不给别名、不做重定向、自然 404。`?next=` 里可能还存着它们（手机上存着的旧链接），
  // 由 `utils/loginNext.js` 的 `LEGACY_NEXT_PATHS` 在入口换成新地址 —— 不给老路径留路由，
  // 那样迟早会漂成两套（`/hygiene/*`、`/scheduling*`、`/staff/*` 走的是同一条路）。
  //
  // 这一段里的路径**都要写成字面量**（或没有插值的模板字符串）：`tests/test_spa_page_routes.py`
  // 按源码解析这些注册写法 —— 变量路径与插值模板它解析不出来，会当场报错而不是静默漏页。
  // 排班域：月历（默认落点）/ 待办 / 班次表 / 加班补钟。待办（票 08）是店长批请假的地方，
  // 班次表（票 11）维护班次本身；过去各占一行下拉，现在收进同一颗 tab。
  // 加班补钟审批（2026-11-03 用户裁定）是加班与补钟的唯一管理页 —— 原「加班统计」
  // （/workbench/hr/overtime）早已并入，旧路径不留别名；2026-11-29 用户裁定从考勤域
  // 挪到排班域（加班跟排班一起排）。一页两种身份：超管用管理端会话、勾了「人事管理」
  // 的店长用员工会话，页面自己选端点；台账与加班费只给管理端（底薪不下发员工端）。
  workbenchHrPage('/workbench/hr/scheduling', 'workbench-hr-scheduling-calendar', () => import('../views/scheduling/SchedulingCalendarView.vue'), [
    {
      path: '/workbench/hr/scheduling/inbox',
      name: 'workbench-hr-scheduling-inbox',
      component: () => import('../views/scheduling/SchedulingInboxView.vue'),
    },
    {
      path: '/workbench/hr/scheduling/shifts',
      name: 'workbench-hr-scheduling-shifts',
      component: () => import('../views/scheduling/SchedulingShiftsView.vue'),
    },
    {
      path: '/workbench/hr/scheduling/overtime',
      name: 'workbench-hr-scheduling-overtime',
      component: () => import('../views/overtime/OvertimeReviewView.vue'),
    },
  ]),
  // 考勤域：考勤表（默认）/ 节假日。
  // 节假日日历（考勤表导出 票 02）是「法定节假日补休」的唯一依据（代码里没有年度表），
  // 所以这一页只给管理端 —— 页内 tab 与域根按各自的身份过滤，不把权限摊平。
  workbenchHrPage('/workbench/hr/attendance', 'workbench-hr-attendance', () => import('../views/attendance/AttendanceSheetView.vue'), [
    {
      path: '/workbench/hr/attendance/holidays',
      name: 'workbench-hr-attendance-holidays',
      component: () => import('../views/hr/HolidayCalendarView.vue'),
    },
  ]),
  // 员工域：花名册（默认，票 05 从卫生那八页搬进人事组）/ 人事提醒（票 05：该调工龄奖的
  // 人含历史欠调 + 档案待补，只提醒，钱要人工点确认）/ 职级（2026-11-30 从设置页搬来，
  // 维护 app_settings.employee_ranks 那份清单）。花名册仍跑在卫生的库与接口上。
  workbenchHrPage('/workbench/hr/employees', 'workbench-hr-employees', () => import('../views/hygiene/HygieneRosterView.vue'), [
    {
      path: '/workbench/hr/employees/reminders',
      name: 'workbench-hr-employees-reminders',
      component: () => import('../views/hr/HrRemindersView.vue'),
    },
    {
      // 职级清单（2026-11-30 用户裁定）：从设置页搬来单开一页，排在人事提醒后面。
      path: '/workbench/hr/employees/ranks',
      name: 'workbench-hr-employees-ranks',
      component: () => import('../views/hr/JobRanksView.vue'),
    },
  ]),
  // 培训是独立的一域，但它自己页内已有七个栏（总览 / 课程 / 视频库 / 题库 / 考试 / 档案 /
  // 数据），外面再套一条只剩一个词的 tab 就是两条横条叠着。壳仍用人事壳，WorkbenchSectionTabs
  // 在只有一项时不渲染。
  workbenchHrPage('/workbench/hr/training', 'workbench-hr-training', () => import('../views/training/admin/TrainingAdminView.vue')),
  hygieneAdminPage('/workbench/floor/zones', 'workbench-floor-zones', () => import('../views/hygiene/HygieneZonesView.vue')),
  // 日常清单（手机单独一页；桌面端仍是工作区页右栏，这里只是手机的落点）。
  hygieneAdminPage('/workbench/floor/zone-items', 'workbench-floor-zone-items', () => import('../views/hygiene/HygieneZoneItemsView.vue')),
  hygieneAdminPage('/workbench/floor/daily', 'workbench-floor-daily', () => import('../views/hygiene/HygieneDailyView.vue')),
  // 仪容仪表（票 12）：按人拍，名单由排班给（休假的与没排到的不在表上）。
  hygieneAdminPage('/workbench/floor/attire', 'workbench-floor-attire', () => import('../views/hygiene/HygieneAttireView.vue')),
  hygieneAdminPage('/workbench/floor/deep-clean', 'workbench-floor-deep-clean', () => import('../views/hygiene/HygieneDeepCleanView.vue')),
  hygieneAdminPage('/workbench/floor/fix', 'workbench-floor-fix', () => import('../views/hygiene/HygieneFixView.vue')),
  hygieneAdminPage('/workbench/floor/boards', 'workbench-floor-boards', () => import('../views/hygiene/HygieneBoardsView.vue')),
  hygieneAdminPage('/workbench/floor/data', 'workbench-floor-data', () => import('../views/hygiene/HygieneDataView.vue')),
  // 卫生趋势（2026-10-05 用户裁定）：卫生组的第八页。前面七页全是「当下」，数据页是
  // 台账与导出 —— 这一页回答「这周比上周好还是差」。
  hygieneAdminPage('/workbench/floor/trend', 'workbench-floor-trend', () => import('../views/hygiene/HygieneTrendView.vue')),
  // ── 工作台 · 后勤（配方票 07；备货计划票 08）────────────────────────────────
  // 配方从独立域 `/recipe*` 搬进「后勤」组，同时**阅读面从免登录改成要登录**
  // （ADR 0092 里那个推翻既有刻意设计的动作）。扫码看岗位配方的路子保留：扫码 →
  // 未登录 → 登录页默认开员工栏 → 回到那条配方（回跳白名单在 `utils/loginNext.js`）。
  //
  // **六页一律套 `WorkbenchLayout`**（都不是管理后台那条导航，所以清单里一律 `standalone: true`）。
  // 2026-10-08 用户裁定：阅读 / 打印 / 印码这三页原来**自带顶栏底栏、不套外壳**（那时的理由是
  // "扫码进来的人是来看那一条配方的"），代价是既没有组内导航、也不吃工作台那套深青墨，
  // 跟同组其余页面同屏就是两种观感。现在一并收进外壳；外壳自己带 `no-print`
  // （`views/workbench/WorkbenchLayout.vue`），所以「配方打印」那一页打印时顶栏底栏不会被打进去。
  // 旧的 `/recipe*` 一条都不留（自然 404，不给别名、不做重定向）。
  workbenchKitchenPage('/workbench/kitchen/recipe', 'recipe-stations', () => import('../views/recipe/RecipeStationsView.vue')),
  workbenchKitchenPage('/workbench/kitchen/recipe/manage', 'recipe-manage', () => import('../views/recipe/RecipeManageView.vue')),
  workbenchKitchenPage('/workbench/kitchen/recipe/detail', 'recipe-detail', () => import('../views/recipe/RecipeDetailView.vue')),
  workbenchKitchenPage('/workbench/kitchen/recipe/print', 'recipe-print', () => import('../views/recipe/RecipePrintView.vue')),
  workbenchKitchenPage('/workbench/kitchen/recipe/qr', 'recipe-qr', () => import('../views/recipe/RecipeQrView.vue')),
  // 备货计划（2026-11-17 用户裁定）：计划 / 备货品 / 换算规则 / 复盘 收成同一页的模块
  // tab，四个子页面共用 «工作台外壳 + 模块 tab»。父路由挂 `PrepPlanShell`（它自己再套
  // `WorkbenchLayout`），子路由用绝对路径登记，页面清单与后端 `SPA_PAGE_ROUTES` 保持
  // 一一对应；旧的三条独立地址（prep-review / prep-rules / prep-items）已删除 ——
  // 自然 404，不给别名、不做重定向。
  {
    path: '/workbench/kitchen/prep-plan',
    component: PrepPlanShell,
    meta: pageMeta('/workbench/kitchen/prep-plan'),
    children: [
      { path: '', name: 'prep-plan', component: () => import('../views/PrepPlanView.vue') },
      {
        path: '/workbench/kitchen/prep-plan/items',
        name: 'prep-plan-items',
        component: () => import('../views/prep/PrepItemsView.vue'),
        // 子路由必须自己带 meta：父路由的 `audience: both` 会合并下来，而这三页
        // 在清单里是 `admin`（复盘还带 `staffCap`）。少了这一行，路由守卫会拿
        // 「计划」那一档的 both 放员工进备货品 / 换算规则。
        meta: pageMeta('/workbench/kitchen/prep-plan/items'),
      },
      {
        path: '/workbench/kitchen/prep-plan/rules',
        name: 'prep-plan-rules',
        component: () => import('../views/prep/PrepRulesView.vue'),
        meta: pageMeta('/workbench/kitchen/prep-plan/rules'),
      },
      {
        path: '/workbench/kitchen/prep-plan/review',
        name: 'prep-plan-review',
        component: () => import('../views/PrepReviewView.vue'),
        meta: pageMeta('/workbench/kitchen/prep-plan/review'),
      },
      {
        path: '/workbench/kitchen/prep-plan/status',
        name: 'prep-plan-status',
        component: () => import('../views/prep/PrepStatusView.vue'),
        meta: pageMeta('/workbench/kitchen/prep-plan/status'),
      },
    ],
  },
  // 损耗分析（从 worktool2 那个小程序搬过来）：后勤组的第三页 —— 店长按月看损耗的
  // 总数 / 原因分布 / 高损耗物料 / 逐日趋势，下半页是按条件翻的明细。清单里是
  // `audience: admin` + `staffCap: wastage`（2026-10-14 用户裁定）：管理端会话直接进，
  // 员工会话勾了「损耗分析」这一项也能进（看全店统计与含「谁记的」的明细）。
  // 没勾的员工手输 URL 落 `/workbench/forbidden`；员工自己登记仍走登记页
  // （`/workbench/staff/loss`），接口那一侧同一批端点按归属分、统计另有一道能力门。
  workbenchKitchenPage('/workbench/kitchen/loss', 'wastage-analysis', () => import('../views/wastage/WastageAnalysisView.vue')),
  // 员工餐采购（ADR 0135 / 2026-11-11 用户裁定）：后勤组的一页，月历 + 点某天进单。
  // 页面清单里是 `audience: both` —— 这一域不设能力开关，员工身份直接进；接口侧
  // `api/staff_meal.py` 再判「是不是本人提交的单」。单日视图是这一页的**页内状态**，不拆子路由
  // —— 拆了以后「今天」这类入口与页头面包屑都要多认一层。
  workbenchKitchenPage('/workbench/kitchen/staff-meal', 'staff-meal', () => import('../views/workbench/StaffMealView.vue')),
  // 厨房采购（从 worktool2 小程序搬来）：后勤组的五页。下单 / 采购单 / 详情三页
  // 页面清单里是 audience: both + staffCap: purchase —— 管理端直接进，员工会话勾了
  // 「厨房采购」才进；它们不是管理权限页，只是员工这一档额外要能力键。目录与分析只给
  // 管理端；详情页是静态路径 + ?id=（仓库先例：配方详情 ?slug=）。
  workbenchKitchenPage('/workbench/kitchen/purchase', 'purchase-order', () => import('../views/purchase/PurchaseOrderView.vue')),
  workbenchKitchenPage('/workbench/kitchen/purchase/orders', 'purchase-orders', () => import('../views/purchase/PurchaseOrdersView.vue')),
  workbenchKitchenPage('/workbench/kitchen/purchase/order', 'purchase-order-detail', () => import('../views/purchase/PurchaseOrderDetailView.vue')),
  workbenchKitchenPage('/workbench/kitchen/purchase/catalog', 'purchase-catalog', () => import('../views/purchase/PurchaseCatalogView.vue')),
  workbenchKitchenPage('/workbench/kitchen/purchase/analysis', 'purchase-analysis', () => import('../views/purchase/PurchaseAnalysisView.vue')),
  // 数据迁移（0.9.1 上线前补）：把云开发导出的 8 个集合从网页搬进采购域，
  // 只给管理端；先 dry-run 预览、再确认写库。页面清单里是 audience: admin。
  workbenchKitchenPage('/workbench/kitchen/purchase/import', 'purchase-import', () => import('../views/purchase/PurchaseImportView.vue')),
  // 菜品教学（2026-11-29）：后勤组第 6 扇门。列表与播放页两档都进（播放页是沉浸页，
  // `flush` + `ownBottomBar`，不叠工作台底栏）；管理面两页只给管理端。
  // 播放页是静态路径 + ?id=&v= —— 同配方详情的先例，不拆动态路由。
  workbenchStaffPage('/workbench/staff/training', 'me-training', () => import('../views/training/staff/TrainingHomeView.vue')),
  workbenchStaffPage('/workbench/staff/training/course', 'me-training-course', () => import('../views/training/staff/TrainingCourseView.vue')),
  workbenchStaffPage('/workbench/staff/training/chapter', 'me-training-chapter', () => import('../views/training/staff/TrainingChapterView.vue')),
  workbenchStaffPage('/workbench/staff/training/exam', 'me-training-exam', () => import('../views/training/staff/TrainingExamView.vue')),
  workbenchStaffPage('/workbench/staff/training/videos', 'me-training-videos', () => import('../views/training/staff/TrainingVideosView.vue')),
  workbenchStaffPage('/workbench/staff/training/archive', 'me-training-archive', () => import('../views/training/staff/TrainingArchiveView.vue')),
  // 工作台「任务」（2026-11-11 起）：管理端新的一级组「任务」，底栏第 5 格。两页都套
  // 工作台外壳（`WorkbenchLayout`）；页面本身在清单里是 `audience: admin`，员工端走
  // `/workbench/staff/tasks`（「我的任务」）。票 01 只立页与空态，发布 / 验收 / 定期
  // 任务的数据在票 02~06 接上。
  workbenchKitchenPage('/workbench/tasks', 'workbench-tasks', () => import('../views/tasks/TasksBoardView.vue')),
  workbenchKitchenPage('/workbench/tasks/recurring', 'workbench-tasks-recurring', () => import('../views/tasks/TasksRecurringView.vue')),
  // 子应用根（票 06）：就是「今天」首页 —— 按身份用已有接口聚合今日摘要，只做分流与
  // 摘要、不做业务动作。它套**工作台外壳**（`WorkbenchLayout`：顶栏一条 + 按身份过滤的
  // 导航），跟「我的」那三页同一个壳；月历仍自己占一行（人事组的落点），两行不再指
  // 同一个页面组件。`audience: both` 与页面墙对 `/workbench` 的判定同一口径（任一会话）。
  {
    path: '/workbench',
    component: WorkbenchLayout,
    meta: pageMeta('/workbench'),
    children: [
      { path: '', name: 'workbench', component: () => import('../views/workbench/WorkbenchHomeView.vue'), meta: pageMeta('/workbench') },
    ],
  },
  // ── 工作台 · 我的（员工端，票 03）──────────────────────────────────────────
  // 三页从 `/staff/*` 搬进 `/workbench/staff/*`：**只改前缀与名字**，页内结构与那五个
  // tab 一个不动。旧前缀连带 `main.py` 里那条裸 `/staff` 免墙条目一起删掉、不留别名
  // （旧书签自然 404，spec 故事 48）。员工登录后的落点、登录回跳白名单、花名册页那张
  // 二维码、PWA 归属判据都从 `utils/staffPaths.js` 那一份常量走，不各写一遍。
  // 三页都套工作台外壳（导航里只有「我的」一格，票 07 / 08 往里加配方与备货计划）。
  workbenchStaffPage('/workbench/staff/today', 'today', () => import('../views/today/TodayView.vue')),
  // 整月：从「今天」页那张排班卡的「整月」按钮进来，看自己这个月每天上什么班。
  workbenchStaffPage('/workbench/staff/month', 'today-month', () => import('../views/today/TodayMonthView.vue')),
  // 加班与补钟（票 01）：员工自己提一笔、看自己的记录与月度净时长。管理端的审批与
  // 统计在人事组的「加班补钟审批」（`/workbench/hr/scheduling/overtime`，2026-11-03 起
  // 原「加班统计」也并进了那一页），店长在手机上的审批面在票 04 —— 这一页现在只认
  // 员工会话（`audience: staff`）。
  workbenchStaffPage('/workbench/staff/overtime', 'me-overtime', () => import('../views/overtime/MeOvertimeView.vue')),
  // 我的任务（2026-11-11）：员工端「我的」组里的新页 —— 待我做 / 待我验收 / 我发布的。
  // 勾了「任务管理」的员工还能在这页发布；管理端在电脑上用 `/workbench/tasks`。
  // 票 01 只立页与空态，接口在票 03（待我做）与票 04（待我验收）接上。
  workbenchStaffPage('/workbench/staff/tasks', 'me-tasks', () => import('../views/tasks/MyTasksView.vue')),
  // 损耗登记（从 worktool2 那个小程序搬过来）：记一笔（物料 / 数量 / 原因 / 照片），
  // 顺带看自己最近记的几笔。`audience: both` —— 员工用员工会话、店长用管理端会话，
  // **都能登记**（店长也天天在厨房里，让他为了记一笔先去做员工登录不合理）。
  // 接口那一侧按归属分：员工只看得到自己记的，全店数据在管理端的分析页。
  workbenchStaffPage('/workbench/staff/loss', 'me-wastage', () => import('../views/wastage/WastageRegisterView.vue')),
  // 我的学习（2026-11-29）：「我的」组的一条窄入口 —— 本月学了什么、还欠几条。
  // 后勤组那扇门是「找视频」，这一页回答「我还差哪些」，两处入口各有各的问题。
  // 卫生待办（员工那半）：五个 tab 与页内结构照旧。
  workbenchStaffPage('/workbench/staff/clean', 'hygiene-home', () => import('../views/hygiene/HygieneHomeView.vue')),
  // 越权落点（票 03）：有会话、但这一页不是这个身份的 —— 一页说明 + 一颗回自己首页的
  // 按钮，不再静默改道（旧行为把员工换成 `/staff/today`，`?next=` 也丢了）。
  { path: '/workbench/forbidden', name: 'workbench-forbidden', component: () => import('../views/workbench/ForbiddenView.vue'), meta: pageMeta('/workbench/forbidden') },
  // 员工登录页已并入 `/login` 的员工栏（票 03）：原 `/hygiene/login` 这条路由与
  // `HygieneLoginView.vue` 一起删掉了。
  // 员工自助注册（票 02）：公开页，从员工前缀里挪到顶层 /register，仍走同一套员工鉴权排印
  // 布局（浅色）。页面标题从页面清单来（票 01），不在这里再写一遍。
  hygieneStaffAuthPage('/register', 'register', () => import('../views/hygiene/HygieneRegisterView.vue')),
  { path: '/login', name: 'login', component: () => import('../views/LoginView.vue'), meta: pageMeta('/login') },
  // 扫码登录的确认页（ADR 0173）：手机扫开二维码落在这里。公开页 —— 手机可能还没登录，
  // 这一页会带着 `?next=` 把人送去登录页、登完再回来点确认。它自己不签会话，
  // 会话只在展示端那次轮询的响应里下发。
  { path: '/qr-confirm', name: 'qr-confirm', component: () => import('../views/QrConfirmView.vue'), meta: pageMeta('/qr-confirm') },
  { path: '/settings', name: 'settings', component: () => import('../views/SetupView.vue'), meta: pageMeta('/settings') },
]

const router = createRouter({
  history: createWebHistory(),
  routes,
})

// 工作台的**文档级契约**（票 06 / ADR 0106 决策 7）：`<html data-workbench>` 与共享样式表
// `hygiene-admin.css` 那一份 `<link>`。判据只有一处 —— `meta.workbenchTheme`（由 `pageMeta`
// 从页面清单派生：`/workbench` 前缀一律开，前缀之外只有 `/register` 显式标了 true）。
// 装在这里而不是各页面里：页面 8 处各挂一份会让同一页出现两条指向同一文件的 `<link>`
// （`useScopedStylesheet` 自己不做 DOM 去重），而壳外的 `/workbench/forbidden` 与住在顶层
// 路径的员工鉴权壳又必须拿得到。实现与「为什么不能用路径前缀判」都在那个 util 里。
installWorkbenchDocument(router)

// 「一个会话都没有」的落点（票 02）：登录页 + 原目标。身份不匹配走下面的
// `forbiddenRedirect` —— 两者分开正是票 03 的验收之一。
function loginRedirect(to) {
  return { path: '/login', query: { next: buildLoginNextFromRoute(to) } }
}

// 有会话但这不是他的页（票 03）：落明确的「无权访问」页，原目标一起带过去（那一页
// 据此说明这页属于谁）。与 `loginRedirect` 的分界就是「有没有会话」—— 一个会话都没有
// 时不该说「这不是你的页」，该让他先登录、登录后仍回原目标。
function forbiddenRedirect(to) {
  return { path: '/workbench/forbidden', query: { next: buildLoginNextFromRoute(to) } }
}

// 全站登录守卫（票 02）：判据是页面清单里的「允许的身份」三态（`meta.audience`），
// 不再是逐个路由手写的布尔标记。
//   admin → 只认管理端会话；staff → 只认员工会话；both → 任一会话有效即可
//   （工作台外壳就是这一档，与服务端页面墙对 `/workbench` 的判定同一口径）。
// 免登录（`meta.public`）优先于身份判定：public 是「不需要会话就能拿到页面壳」，
// `/register` 与配方阅读面在这一档，页面自己那次请求 401 时各自 replace 到
// `/login?next=<fullPath>`（见 `HygieneHomeView.leaveForStaffLogin`、`TodayView.load`）。
// 票 03 起工作台里的页一律不是 public（工作台是「进去要登录」的页面区）。
router.beforeEach(async (to) => {
  if (to.meta.public) return true

  const audience = to.meta.audience

  // 员工页（`/workbench/staff/*`）：只认员工会话。
  if (audience === 'staff') {
    // **管理端会话先判**，而且要判在 `staffProbe` 短路之前：这类页拿管理端 cookie 去
    // 请求员工接口必然 401，页面自己那条 401 兜底会把人送去 `/login?next=<员工页>`
    // —— 落成**员工登录页**，与 `forbiddenRedirect` 的口径打架（D3：管理端打开
    // `/workbench/staff/today` 看到的是手机号表单，页面上还一个出口都没有）。
    // 有会话但身份不匹配是 forbidden 那一档，不是 login 那一档，所以这一条不能参与
    // 「跳过探针」——跳过的只是**员工会话**探针（让员工在弱网下少等一次超时），
    // 不是「这页该不该给这个身份看」的判定。
    if (await isLoggedIn()) {
      // 两套 cookie 都在时仍按员工身份放行：同浏览器双会话是店里那台共用电脑的常态，
      // 员工会话本人就是这把钥匙（票 04 的「只降不升」把显示交给切换器，不管授权）。
      if ((await staffSessionState()) !== 'unauthenticated') return true
      return forbiddenRedirect(to)
    }
    // 页面自己会拉数据的（`staffProbe: false`）跳过员工会话探针：那一次请求本来就分得清
    // 401 与断网，探针只是让员工在白屏前多等一次超时。
    if (to.meta.staffProbe === false) return true
    // 网络不明（断网 / 后端刚重启 / 超时）时放行到页面：那里会显示"网络不好，
    // 正在重试"并退避重试。把这种情况也判成未登录，弱网下就会把员工反复甩到登录页。
    if ((await staffSessionState()) !== 'unauthenticated') return true
    return loginRedirect(to)
  }

  if (await isLoggedIn()) return true

  // **员工会话 + 那项能力**也能进店长专属页（2026-10-14 用户裁定，清单里的 `staffCap`）：
  // 排班四页与损耗分析归这一档。探针顺带把 `admin_caps` 带回来（`utils/staffCaps.js`），
  // 所以这里只问一次「这个员工有没有那一项」。
  //   有 → 放行（与 `both` 同等）；
  //   没有 → 越权落点，不静默改道（票 03 的口径）；
  //   问不到（断网 / 超时）→ 放行到页面：不能因为一次网络失败就把员工判成越权，
  //     页面自己那条 401 / 断网兜底会处理。
  // 2026-11-22 用户裁定：厨房采购的下单 / 采购单 / 详情三页不是管理页，改成
  // `audience: both + staffCap: purchase` —— `both` 只说明两档都能进，员工这一档仍要
  // 能力键；管理端已在上面 `isLoggedIn()` 那条放行，所以不能把 `both` 一律当「谁都看得见」。
  if (to.meta.staffCap && (audience === 'admin' || audience === 'both')) {
    const probe = await staffCapsProbe()
    if (probe.state === 'unauthenticated') return loginRedirect(to)
    if (probe.state === 'unknown') return true
    return hasCap(probe.caps, to.meta.staffCap) ? true : forbiddenRedirect(to)
  }

  const staff = await staffSessionState()
  if (staff !== 'unauthenticated') {
    // `both`：工作台外壳对两种身份都开。
    if (audience === 'both') return true
    // 员工会话进店长专属页（票 03 的核心那一条）：落「无权访问」页。
    if (audience === 'admin') return forbiddenRedirect(to)
  }

  // 一个会话都没有、会话过期、以及认不出的 audience（fail-closed：宁可多问一次
  // 登录，也不静默放行一页）都落这里。
  return loginRedirect(to)
})

export default router
