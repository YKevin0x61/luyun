import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { describe, expect, it } from 'vitest'
import { workbenchPagesOf } from '../../utils/workbenchNav.js'

const here = dirname(fileURLToPath(import.meta.url))
const router = readFileSync(join(here, '../index.js'), 'utf8')
const lines = router.split('\n')

function lineFor(path) {
  // 父路由的组件与路径同一行；tab 子路由写成多行对象（路径 / 名字 / 组件各一行），
  // 所以从命中路径那一行起连看四行，才足以判断它挂的是哪个组件。
  const index = lines.findIndex((line) => line.includes(`'${path}'`))
  return index === -1 ? undefined : lines.slice(index, index + 4).join('\n')
}

// 票 05：工作台的十一条页面按「人事 / 卫生」两组落位（票 04 之前那批平铺地址随这一票
// 作废 —— 不留别名、不做重定向、自然 404；`?next=` 里的老地址由 `utils/loginNext.js`
// 在入口换成新地址）。更早的 `/hygiene/*`、`/scheduling*`、`/staff/*` 在票 03/04 已收口。
// 2026-11-29 用户裁定：九个并列入口收成四个域，每域一个父路由 + 模块 tab。
// 域根就是默认 tab（排班月历 / 考勤表 / 花名册 / 培训），子 tab 用绝对路径登记。
const HR_PARENTS = [
  ['/workbench/hr/scheduling', 'SchedulingCalendarView.vue'],
  ['/workbench/hr/attendance', 'AttendanceSheetView.vue'],
  ['/workbench/hr/employees', 'HygieneRosterView.vue'],
  ['/workbench/hr/training', 'TrainingAdminView.vue'],
]
const HR_CHILDREN = [
  ['/workbench/hr/scheduling/inbox', 'SchedulingInboxView.vue'],
  ['/workbench/hr/scheduling/shifts', 'SchedulingShiftsView.vue'],
  ['/workbench/hr/scheduling/overtime', 'OvertimeReviewView.vue'],
  ['/workbench/hr/attendance/holidays', 'HolidayCalendarView.vue'],
  ['/workbench/hr/employees/reminders', 'HrRemindersView.vue'],
  ['/workbench/hr/employees/ranks', 'JobRanksView.vue'],
]
const HR_PAGES = [...HR_PARENTS, ...HR_CHILDREN]

const FLOOR_PAGES = [
  ['/workbench/floor/zones', 'HygieneZonesView.vue'],
  ['/workbench/floor/daily', 'HygieneDailyView.vue'],
  ['/workbench/floor/attire', 'HygieneAttireView.vue'],
  ['/workbench/floor/deep-clean', 'HygieneDeepCleanView.vue'],
  ['/workbench/floor/fix', 'HygieneFixView.vue'],
  ['/workbench/floor/boards', 'HygieneBoardsView.vue'],
  ['/workbench/floor/data', 'HygieneDataView.vue'],
  // 卫生趋势（2026-10-05 用户裁定）：卫生组的第八页，同壳（hygieneAdminPage）。
  ['/workbench/floor/trend', 'HygieneTrendView.vue'],
]

// 工作台「产品」那一组（票 07 的配方，票 08 的备货计划）—— **六页一律套工作台外壳**。
// 2026-10-08 用户裁定：阅读 / 打印 / 印码三页原来是不套壳的沉浸页（各挂自己那一行路由
// 对象），现在一并收进 `WorkbenchLayout`，组内导航与配色跟同组其余页对齐。
const KITCHEN_PAGES = [
  ['/workbench/kitchen/recipe', 'RecipeStationsView.vue'],
  ['/workbench/kitchen/recipe/manage', 'RecipeManageView.vue'],
  ['/workbench/kitchen/recipe/detail', 'RecipeDetailView.vue'],
  ['/workbench/kitchen/recipe/print', 'RecipePrintView.vue'],
  ['/workbench/kitchen/recipe/qr', 'RecipeQrView.vue'],
]

// 备货计划（2026-11-17）：一个父路由 + 五个子页（2026-12-12 加了「状态」）。父路由套 `PrepPlanShell`（模块 tab），
// 子页用绝对路径登记；旧的三条独立地址已删除（自然 404）。
const PREP_PLAN_CHILDREN = [
  "import('../views/PrepPlanView.vue')",
  "import('../views/prep/PrepItemsView.vue')",
  "import('../views/prep/PrepRulesView.vue')",
  "import('../views/PrepReviewView.vue')",
  // 2026-12-12：把移动银台的沽清 / 限量收进工作台，员工要 `sellout` 能力才看到这一页。
  "import('../views/prep/PrepStatusView.vue')",
]

const PAGES = [
  ...HR_PAGES,
  ...FLOOR_PAGES,
  ['/workbench/forbidden', 'ForbiddenView.vue'],
  ...KITCHEN_PAGES,
]

// 工作台「我的」那一组（员工端）：套 `WorkbenchLayout`（工作台外壳），页面本体在子记录里。
const STAFF_PAGES = [
  ['/workbench/staff/today', 'TodayView.vue'],
  ['/workbench/staff/month', 'TodayMonthView.vue'],
  // 加班与补钟（票 01）：员工自己提一笔、看自己的记录与月度净时长。
  ['/workbench/staff/overtime', 'MeOvertimeView.vue'],
  ['/workbench/staff/clean', 'HygieneHomeView.vue'],
]

describe('工作台路由（票 05 按分组落位之后）', () => {
  it('工作台内页各挂在自己那条 /workbench 路径上', () => {
    for (const [path, view] of PAGES) {
      const line = lineFor(path)
      expect(line, `${path} 没注册`).toBeTruthy()
      expect(line).toContain(view)
    }
    // 备货计划：父路由挂模块壳，五个子页由子路由承载（不再是一行 `workbenchKitchenPage`）。
    expect(router).toContain('component: PrepPlanShell')
    for (const view of PREP_PLAN_CHILDREN) {
      expect(router, `备货计划的子页没注册：${view}`).toContain(view)
    }
  })

  it('人事四个域走人事壳、卫生八页走卫生壳、配方五页走工作台外壳、备货计划走模块壳', () => {
    for (const [path] of HR_PARENTS) {
      expect(lineFor(path), `${path} 该走人事壳`).toContain('workbenchHrPage')
    }
    for (const [path, view] of HR_CHILDREN) {
      const line = lineFor(path)
      expect(line, `${path} 的子 tab 没注册`).toBeTruthy()
      expect(line).toContain(view)
      expect(line, `${path} 是 tab，不该自己再套一层壳`).not.toContain('workbenchHrPage')
    }
    for (const [path] of FLOOR_PAGES) {
      expect(lineFor(path), `${path} 该走卫生壳`).toContain('hygieneAdminPage')
    }
    // 配方五页全走工厂（2026-10-08 起阅读 / 打印 / 印码也套壳）：不再有"直接写的路由对象"。
    for (const [path] of KITCHEN_PAGES) {
      expect(lineFor(path), `${path} 该走工作台外壳`).toContain('workbenchKitchenPage')
    }
    // 备货计划：父路由自己套模块壳（`PrepPlanShell` 内部再套工作台外壳）。
    expect(router).toContain('component: PrepPlanShell')
  })

  it('员工三页套同一个工作台外壳（导航按身份渲染），自己不再是一整页', () => {
    // ③-2：导航面（`workbenchNavFor` / 身份过滤）收进统一壳；壳的包装件仍渲染 `<router-view />`。
    const shell = readFileSync(join(here, '../../views/workbench/WorkbenchShell.vue'), 'utf8')
    const layout = readFileSync(join(here, '../../views/workbench/WorkbenchLayout.vue'), 'utf8')
    for (const [path, view] of STAFF_PAGES) {
      const line = lineFor(path)
      expect(line, `${path} 没注册`).toBeTruthy()
      expect(line).toContain(view)
      expect(line).toContain('workbenchStaffPage')
    }
    expect(router).toMatch(/const WorkbenchLayout = \(\) => import\('\.\.\/views\/workbench\/WorkbenchLayout\.vue'\)/)
    expect(shell).toMatch(/workbenchNavFor/)
    expect(layout).toMatch(/<router-view \/>/)
  })

  it('子应用根 /workbench 就是首页（票 06），套工作台外壳、本体挂在空路径子记录上', () => {
    // 票 01：独立外壳标记从页面清单派生（`meta: pageMeta('/workbench')`），不再写死在这里。
    expect(router).toMatch(
      /path: '\/workbench',\n\s+component: WorkbenchLayout,\n\s+meta: pageMeta\('\/workbench'\),/,
    )
    expect(router).toMatch(
      /path: '', name: 'workbench', component: \(\) => import\('\.\.\/views\/workbench\/WorkbenchHomeView\.vue'\)/,
    )
    // 月历仍自己占一行（人事组的落点），但**不再兼职当首页**。
    expect(lineFor('/workbench/hr/scheduling')).toContain('SchedulingCalendarView.vue')
    expect(lineFor('/workbench')).not.toContain('SchedulingCalendarView.vue')
  })

  it('旧地址一条都不留（不留别名、不留重定向）', () => {
    // 路径写成字面量（或没有插值的模板）是契约测试的前提（`tests/test_spa_page_routes.py`
    // 解析路由源码），所以这里也按字面查：带着引号的旧路径一旦回来，就是"又长出了第二套地址"。
    expect(router).not.toMatch(/'\/hygiene\//)
    expect(router).not.toMatch(/'\/scheduling'/)
    expect(router).not.toMatch(/'\/scheduling\//)
    // 票 03：员工三页搬进工作台，`/staff/*` 与裸 `/staff` 一起作废 —— 同样不留别名。
    expect(router).not.toMatch(/'\/staff\//)
    expect(router).not.toMatch(/'\/staff'/)
    // 票 05：票 04 那批**平铺**的工作台地址（重排成 hr / floor 两组之前的正式地址）。
    for (const flat of [
      "'/workbench/inbox'", "'/workbench/shifts'", "'/workbench/roster'", "'/workbench/zones'",
      "'/workbench/daily'", "'/workbench/attire'", "'/workbench/deep-clean'", "'/workbench/fix'",
      "'/workbench/boards'", "'/workbench/data'",
    ]) {
      expect(router, `${flat} 又回到路由里了`).not.toContain(flat)
    }
    // 票 07 / 08：配方与备货计划的老地址（独立域 `/recipe*`、管理后台的 `/prep-plan`）。
    // 带着引号查 `/prep-plan` 会连新地址一起命中 —— 所以要查的是**老写法自身**：
    // `path: '/prep-plan'` 与 `to="/prep-plan"` 两种注册写法。
    for (const old of ["path: '/prep-plan'", 'to="/prep-plan"', "'/recipe'", "'/recipe/detail'"]) {
      expect(router, `${old} 又回到路由里了`).not.toContain(old)
    }
    // 老地址靠 `?next=` 迁移，不给它留路由：留了就会跟新前缀漂成两套。
    expect(router).not.toMatch(/alias:/)
    expect(router).not.toMatch(/redirect:/)
  })

  it('路由名唯一（vue-router 名字撞了会静默覆盖）', () => {
    const names = [...router.matchAll(/name: '([a-z-]+)'/g)].map((m) => m[1])
    const duplicated = names.filter((name, index) => names.indexOf(name) !== index)
    expect(duplicated).toEqual([])
  })

  it('「我的」那一组的导航带上加班与补钟（票 01：员工在导航里点得到它）', () => {
    // 组内页清单从页面清单的 `group` 派生（`workbenchPagesOf`），所以新页只要落对
    // 组就自动进导航 —— 这条断言钉的正是「落对了组」这件事，不是手写的名单。
    const paths = workbenchPagesOf('me').map((row) => row.path)
    expect(paths).toContain('/workbench/staff/overtime')
  })
})