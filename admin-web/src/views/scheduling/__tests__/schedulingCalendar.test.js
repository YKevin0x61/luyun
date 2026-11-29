import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { describe, expect, it } from 'vitest'
import { pageMeta } from '../../../router/pageRoutes.js'

const here = dirname(fileURLToPath(import.meta.url))
const view = readFileSync(join(here, '../SchedulingCalendarView.vue'), 'utf8')
const shell = readFileSync(join(here, '../SchedulingLayout.vue'), 'utf8')
// ③-2（三壳合一）：壳级的东西（共享样式表、组内导航 rail、手机档分叉、底栏）现在
// 只有一份实现，在统一壳里；人事壳只是它的薄包装。
const sharedShell = readFileSync(join(here, '../../workbench/WorkbenchShell.vue'), 'utf8')
const tokens = [
  // 令牌自 ③-1a（t44）起分布在**两份**：兼容层与布局留在 public/hygiene-admin.css，
  // 语义层 + `--hy-*` 本体搬进了 src/styles/theme.workbench.css 的 html[data-theme="workbench"]。
  // 守卫必须读**两份合并**，否则「令牌搬家」会被误报成「令牌未定义」（t46）。
  readFileSync(join(here, '../../../../public/hygiene-admin.css'), 'utf8'),
  readFileSync(join(here, '../../../../src/styles/theme.workbench.css'), 'utf8'),
].join('\n')
const router = readFileSync(join(here, '../../../router/index.js'), 'utf8')
const navBar = readFileSync(join(here, '../../../components/NavBar.vue'), 'utf8')

describe('店长端排班月历（原型 B）', () => {
  it('borrows the shared deep-teal tokens without joining the hygiene module', () => {
    // 令牌住在 public/hygiene-admin.css 里，但那是**共享样式表**：排班不 import
    // 卫生的 Python、不挂卫生菜单，两边各走各的门。
    // 共享样式表**票 06 起全站只有一份挂载点**：跟着 `<html data-workbench>` 走、由路由
    // 一处安装（`utils/workbenchDocument.js` 的 `installWorkbenchDocument`）—— 原先壳一层、
    // 页面再各挂一份，同页会挂出重复的 `<link>`。行为断言在
    // `src/__tests__/workbenchStylesheet.test.js`。
    expect(sharedShell).not.toMatch(/useScopedStylesheet\('\/hygiene-admin\.css'\)/)
    expect(view).not.toMatch(/useScopedStylesheet\(/)
    expect(view).toMatch(/class="hygiene-admin sched-page"/)
  })

  it('only talks to the scheduling API', () => {
    // 读接口（calendar / day / roster）与写口都搬进 board（ADR 0142），调用与参数
    // 在 `composables/__tests__/useSchedulingBoard.test.js` 里按 mock 断言；
    // 这一页只剩规则 / 固定区那条写路径直发。
    expect(view).toMatch(/api\.put\(`\/api\/scheduling\/rules\/\$\{employee\.id\}`/)
    expect(view).toMatch(/api\.delete\(`\/api\/scheduling\/rules\/\$\{employee\.id\}`\)/)
    expect(view).not.toMatch(/\/api\/hygiene/)
  })

  it('keeps the chosen prototype B shape', () => {
    // 用户选的店长端首页 = `.scratch/scheduling/prototype/admin-variants.html`
    // 的 B · 月历（以天为中心）：一月网格 → 选中那天的人 → 底部待处理条。
    for (const cls of ['gB-grid', 'gB-d', 'gB-legend', 'gB-card', 'gB-names', 'gPend']) {
      expect(view).toContain(cls)
    }
    expect(view).toMatch(/repeat\(7,\s*1fr\)/)
    expect(view).toMatch(/calendar\.lead/) // 月初空格由后端算，前端不重算星期
    expect(view).toMatch(/calendar\.window_end/) // 窗口尽头之后的格子要说「还没铺到」
  })

  it('renders however many shifts the API returns', () => {
    // 班次可配置（票 11 会加「早班」之类）：页面按 N 个班次渲染，不写死白/夜两个。
    expect(view).toMatch(/v-for="shift in shifts"/)
    expect(view).toMatch(/v-for="group in dayDetail\.groups"/)
    expect(view).not.toMatch(/['"]白班['"]/)
    expect(view).not.toMatch(/['"]夜班['"]/)
  })

  it('pins a fixed zone per person and per shift (票 03)', () => {
    // 区名单只有一份（卫生建的那张表），排班经公共层读出来 → 页面按 N 个区渲染，
    // 一个区名字都不写死。
    expect(view).toMatch(/\/api\/scheduling\/zone-defaults\/\$\{employee\.id\}/)
    // `zones` 的读取在 board（那里断 `/roster` 的 `data.zones`）；页面只按它渲染。
    expect(view).toMatch(/v-for="zone in zones"/)
    expect(view).toMatch(/v-for="person in group\.people"/)
    expect(view).toMatch(/person\.zone/)
    expect(view).toMatch(/未配区/)
  })

  it('edits a rotation cycle made of shift names and 休 (票 04)', () => {
    // 周期编辑：一格一天，写班次名或「休」，起点默认今天。天数的上限来自服务端
    // （`max_cycle_days`），示例按当前班次名拼 —— 都不许在页面里写死第二份。
    expect(view).toContain('gC-in')
    expect(view).toMatch(/:placeholder="cyclePlaceholder"/)
    expect(view).toMatch(/const cyclePlaceholder = computed/)
    expect(view).toMatch(/parseCycle/)
    expect(view).toMatch(/REST_WORDS/)
    // `max_cycle_days` 随 board 的 `/roster` 读下来（那里断言），页面只把它当上限用。
    expect(view).toMatch(/anchor_date: cycleAnchor\.value \|\| null/)
    // 「固定某个班」和「编周期」走同一个 PUT /rules，不是两套逻辑。
    expect(view.match(/api\.put\(`\/api\/scheduling\/rules\//g)).toHaveLength(2)
    // 空周期的提示也按**当前班次名**拼（票 11 能改名、能加第三个）：写死
    // 「白班 夜班 休」会让改了名的店对着一句不存在的话猜。
    expect(view).toMatch(/周期不能空着：至少写一天，例如「\$\{names \|\| '班次'\} 休」/)
    expect(view).not.toContain('例如「白班')
  })

  it('changes one day without touching the rule (票 07)', () => {
    // 单日覆盖：点当天卡里的一个人 → 就地改这一天。写的是 `/overrides/<人>/<哪天>`，
    // 跟规则那条路分开 —— 「固定一个班 / 编周期」改的是规则，「改这一天」改的是那天的快照。
    // 请求体与错误处理在 board（`saveOverride` / `deleteOverride`）：这一页只把
    // 「打开编辑器那一刻那一天」与表单里的班次 / 工作区交出去，成功才关对话框。
    expect(view).not.toMatch(/api\.(put|delete)\(`\/api\/scheduling\/overrides/)
    // 名字是一颗可以按的棋子；点开的是那一天的那个人。
    expect(view).toMatch(/class="gB-name"/)
    expect(view).toMatch(/@click="openDayEdit\(person, group\.shift\.id\)"/)
    expect(view).toMatch(/person\.overridden/)
    // 名单不在手边就先补：反过来（先预填再补名单）这个会话里第一次打开编辑器必然落回
    // 「跟固定区」，保存时 `zone_id: null` 把那天自己挑过的区悄悄退回。
    expect(view).toMatch(/if \(!zones\.value\.length\) await loadRoster\(\)/)
    // 预填按 id：`hygiene_zones` 的区名字没有唯一约束，按名字反查会指到别人身上。
    expect(view).toMatch(/person\.zone_id === null \|\| person\.zone_id === undefined/)
    // 哪一天冻在打开那一刻，且换一天就把编辑器收起来 —— 否则开着编辑器点月历另一天，
    // 保存会把上一个人的改动写到新那一天。
    expect(view).toMatch(/day: selectedDate\.value/)
    expect(view).toMatch(/watch\(selectedDate,/)
    expect(view).toMatch(/const day = person && person\.day/)
    expect(view).toMatch(/formatDayLabel\(editing\.day\)/)
  })

  it('批过的假只销一天，销完才排班（2026-11-29）', () => {
    // 请假是审批产物：paint_gate 对五个写口一律 400「先销掉这天的假再改班」。所以请假那天
    // 的卡换成另一支 —— 说清原请假是哪几天、那天排什么（默认按轮转规则）、按钮是
    // 「销掉这天的假」；**只销这一天**，区间里其余几天仍请假。
    expect(view).toMatch(/v-if="editing\.leave"/)
    expect(view).toMatch(/editing\.leaveRequest/)
    expect(view).toMatch(/const leaveSpan = computed/)
    expect(view).toMatch(/const revokeShift = ref\(''\)/)
    expect(view).toMatch(/@click="revokeLeave\(\)"/)
    // 写口在 board（`revokeLeaveDay`）：页面不自己拼 /requests/<id>/revoke 这条路径。
    expect(view).not.toMatch(/\/api\/scheduling\/requests\//)
    expect(view).toMatch(/board\.revokeLeaveDay\(/)
  })

  it('月历那天报「几个人休半天」，当天卡里那个人写着「休半天」（票 07）', () => {
    // 月历每格是**人数**，半天休不改人数口径（那天确实上了半天班）——所以多一个计数，
    // 靠它才看得出「这天有人只上半天」。当天卡里逐个点名，跟工作区那个标签同一处。
    expect(view).toMatch(/v-if="day\.half_rest" class="half">半\{\{ day\.half_rest \}\}/)
    expect(view).toMatch(/const halfRestDays = computed/)
    expect(view).toMatch(/class="gB-half"><i><\/i>半N = 这天 N 人休半天/)
    expect(view).toMatch(/v-if="person\.half_rest" class="gB-zone half">休半天/)
    // 月历 / 当天卡只读（它们只报数）；写它的地方是**周表笔栏**那颗「休半天」
    // （2026-10-29 起；考勤表页那条 PUT 是另一条路，两边写同一个 half_rest）。
    expect(view).toMatch(/<i class="dt half"><\/i>休半天/)
    expect(view).toMatch(/PICK_HALF_REST/)
  })

  it('marks the days that were changed by hand (票 07)', () => {
    // 格子右上角一个点 + 图例里一句解释：「改成休」在人数里根本看不出来，
    // 只有这个跟人数无关的标记记得住。图例那句只在当月真有过改动时出现。
    expect(view).toMatch(/over: day\.overridden > 0/)
    expect(view).toMatch(/\.gB-d\.over::after/)
    expect(view).toMatch(/<span v-if="overriddenDays" class="gB-ov"><i><\/i>这天有改动<\/span>/)
    // 休的人不是一行计数：规则铺出来的休、被改成休的人，都得点得开（不然改错了没处撤）。
    expect(view).toMatch(/v-for="person in restPeople"/)
    expect(view).toMatch(/@click="openDayEdit\(person, 'rest'\)"/)
    // 「撤销」只在本来就改过、且还撤得动的日子给；过去的日子给的是一句实话，不是
    // 一个点了也不变的按钮。后端说得出为什么改不了，原话转给店长。
    expect(view).toMatch(/v-if="editing\.overridden && editing\.undoable"/)
    expect(view).toMatch(/撤销覆盖，回到规则/)
    expect(view).toMatch(/v-if="editing\.overridden && !editing\.undoable"/)
    // 2026-10-18：过去的日子也能撤销了，这句改成「超出可补记窗口不给撤」。
    expect(view).toMatch(/超出可补记窗口/)
  })

  it('uses only tokens the shared stylesheet defines', () => {
    // 少一个 var() 就是一处静默失效的样式（无色/无圆角），而 scoped 样式块
    // 不会因为引用了不存在的自定义属性而报错。
    const used = new Set([...view.matchAll(/var\((--[a-z0-9-]+)\)/g)].map((m) => m[1]))
    expect(used.size).toBeGreaterThan(10)
    const missing = [...used].filter((name) => !tokens.includes(`${name}:`))
    expect(missing).toEqual([])
  })

  it('排班从后台壳里独立出来：自带窄栏，不再压后台那条导航（2026-10-04）', () => {
    // 后台导航在手机上要占 86px（`theme.css` 的 ≤720px 那套两行布局），而排班是"当场干活
    // 的界面"——跟卫生管理端、员工端一个路子：标 standalone，由 SchedulingLayout 提供
    // 自己的头（回后台的入口、页面名、实时状态，原先这三样都挂在后台导航上）。
    // 票 01：这个标记不再写死在 router 里，而是从页面清单派生（`meta: pageMeta('/workbench')`）；
    // 注册出来的路由确实等于清单，由 `router/__tests__/pageRoutes.test.js` 对着真实路由表钉。
    // 票 06：子应用根改成了「今天」首页（`audience: both`）—— 人事这一组这几页仍各自带
    // `audience: 'admin'` 的独立外壳标记（由 `workbenchHrPage` 那条工厂从清单派生）。
    expect(router).toMatch(/meta: pageMeta\(path\)/)
    expect(router).toMatch(/meta: pageMeta\('\/workbench'\)/)
    // 票 02：meta 里还多了内容区的两个 opt-out（`ownBottomBar` / `flush`）—— 人事这几页
    // 两项都关着（清单里没标），断的是整份 meta 的形状。
    // staffCap（2026-10-14，2026-10-31 起含考勤表）：人事四页对「勾了人事管理」的员工会话也开（`schedule`）。
    expect(pageMeta('/workbench/hr/scheduling')).toEqual({
      standalone: true, public: false, audience: 'admin', staffCap: 'schedule',
      workbenchTheme: true, ownBottomBar: false, flush: false,
    })
    expect(router).toMatch(/views\/scheduling\/SchedulingLayout\.vue/)
    // 「回后台」那条门现在在统一壳的顶栏里（`<router-link class="wb-back" to="/">`）。
    expect(sharedShell).toMatch(/class="wb-back" to="\/"/)
    expect(shell).toMatch(/inject\('wsConnected'/)
    // 票 05：三条排班页按组落在 `/workbench/hr/*`（月历 / 待办 / 班次表各一行，
    // 走人事壳那条工厂）。后端 `SPA_PAGE_ROUTES` 与 `tests/test_spa_page_routes.py`
    // 都从页面清单 / 路由源码里读路径（票 01 起解析面也认无插值模板），子路由因此写绝对路径。
    expect(router).toMatch(/workbenchHrPage\('\/workbench\/hr\/scheduling', 'workbench-hr-scheduling-calendar'/)
    expect(router).toContain("path: '/workbench/hr/scheduling/inbox'")
    expect(router).toContain("name: 'workbench-hr-scheduling-inbox'")
    expect(router).toContain("path: '/workbench/hr/scheduling/shifts'")
    expect(router).toContain("name: 'workbench-hr-scheduling-shifts'")
    // 平铺那批旧地址一条都不留（票 05 的收口）。
    expect(router).not.toMatch(/'\/workbench\/inbox'/)
    expect(router).not.toMatch(/'\/workbench\/shifts'/)
  })

  it('导航上排班与卫生并成一格「工作台」（2026-10-04 合并）', () => {
    // 原来是并排两格（「排班」+「卫生」）。合并成一个子系统之后只留一格，高亮覆盖两组。
    expect(navBar).toMatch(/WORKBENCH_TITLE/)
        expect(navBar).toMatch(/route\.path\.startsWith\('\/workbench'\)/)
    // B1 的小步：进「卫生」那一组不再靠壳里那扇单门（它是工作台导航的真子集，
    // 一次只到得了一页，还带着一个看着像下拉的 `›`），由壳渲染的**整排工作台级导航**
    // 接手 —— 同一颗组件（`components/workbench/WorkbenchNav.vue`）三个壳共用，
    // 表在 `utils/workbenchNav.js`，落点常量在 `utils/workbenchCopy.js`。
    // ③-2：工作台级导航那颗组件现在挂在统一壳上（人事壳只是包装）。
    expect(sharedShell).toMatch(/components\/workbench\/WorkbenchNav\.vue/)
    expect(sharedShell).toMatch(/<WorkbenchRail/)
    // ③-2：本组那一行（跨组的门牌与落点）只有导航模型那一份，壳只渲染。
    expect(sharedShell).toMatch(/workbenchNav\.js/)
    // 牌子写「工作台」就指工作台首页（B2：原来指本组首页，于是这条栏上没有回首页的路）。
    expect(sharedShell).toMatch(/class="wb-brand"/)
    // 子系统名字只写一次。
    expect(sharedShell).toMatch(/WORKBENCH_TITLE/)
  })

  it('has its own door in the admin shell', () => {
    expect(router).toMatch(/path: '\/workbench'/)
    expect(router).toMatch(/views\/scheduling\/SchedulingCalendarView\.vue/)
    expect(navBar).toMatch(/to="\/workbench"/)
    expect(navBar).toMatch(/prefix: '\/workbench'/)
  })

  it('月历页不再放同级入口，请假待办由页壳的 tab 承担（2026-11-29）', () => {
    // 月历、待办、班次表现在是「排班」域里的三个 tab：入口只留一处（页壳的 tab 条），
    // 页头 / 侧栏再放一遍就是同一级导航出现两次。
    expect(view).not.toMatch(/class="gPend gTodo"/)
    expect(view).not.toMatch(/router\.push\('\/workbench\/hr\/inbox'\)/)
    expect(shell).toMatch(/WorkbenchSectionTabs/)
    expect(shell).toMatch(/HR_SECTION_TABS/)
  })

  it('批过的请假自成一组，不跟「休」混（票 08）', () => {
    // 服务端在 day_detail 里已经分好了（`person.leave` 来自覆盖记录的 kind）：请假与「本来就休」
    // 在结果表里同形（都没有班次），页面上再不分，店长就分不清「他请假了」和「他今天本来就休」，
    // 更分不清它跟票 07 手动改成的休 —— 后者的青点标记是同一个。
    expect(view).toMatch(
      /const leavePeople = computed\(\(\) => offPeople\.value\.filter\(\(person\) => person\.leave\)\)/
    )
    expect(view).toMatch(/v-for="person in leavePeople"/)
    expect(view).toMatch(/<b>请假<\/b><i>\{\{ leavePeople\.length \}\}<\/i>/)
    expect(view).toMatch(/<em class="gB-zone leave">请假<\/em>/)
    expect(view).toMatch(/\.gB-grp-t\.leave \{ color: var\(--hy-aqua\); \}/)
    expect(view).toMatch(/\.gB-zone\.leave \{ color: var\(--hy-aqua\); \}/)
  })

  it('配规则只挑还在用的班次；当天那个下拉能显示停用的，但不给选', () => {
    // 「只能用还在用的班次」是服务端的口径（`set_rule` 的 `_require_shifts_usable`，
    // 单日覆盖那条路也校验）：停用班次出现在周期的解析表或固定工作区的选择里，
    // 店长选完只会吃一句 400。页面照同一口径把它们挡在选择之外。
    expect(view).toMatch(/const activeShifts = computed/)
    // 票 14（ADR 0107）之后一度是四处；2026-11-30 名单里的固定班次按钮改成下拉
    // （选项由 `ruleOptions` 生成，不再是一组 `v-for`），只剩月历图例和当天卡两处，
    // 数字跟着降到 2。
    expect((view.match(/v-for="shift in activeShifts"/g) || []).length).toBe(2)
    expect(view).toMatch(/v-for="item in zoneShiftsOf\(employee\)"/)
    // 当天卡那个下拉列的是**显示用**那份（他那天可能就是停用的那个班）——
    // 停用的那条标出来并禁掉。2026-11-30 起三个下拉换成自绘 LuyunSelect，
    // 选项由 shiftPickOptions 生成（label 带「（已停用）」、disabled: true）。
    expect(view).toMatch(/const shiftPickOptions = computed/)
    expect(view).toContain('（已停用）')
    expect(view).toMatch(/disabled: !shift\.is_active/)
    expect(view).toMatch(/:options="revokeShiftOptions"/)
    expect(view).toMatch(/:options="editShiftOptions"/)
  })

  it('名单里的规则用下拉框：固定班和清空在选项里，编周期留在旁边', () => {
    expect(view).toContain(':options="ruleOptions(employee)"')
    expect(view).toContain("label: `固定${shift.name}`")
    expect(view).toContain("value: 'clear', label: '清空规则'")
    expect(view).toMatch(/编周期/)
    expect(view).not.toContain('gR-shifts')
  })

  it('月历上标出「哪天有等着批的」—— 数据来自 /inbox，按天摊开（spec US 11）', () => {
    // 这条验收在票 02 与票 06 之间被转手两次、一直没人接：结果是店长只能滑到底、
    // 点进待办页才知道有几条在等他批。数据本来就够（`/inbox` 每条申请带
    // `start_date`/`end_date`），按天摊开数一遍就行，不用后端再出一个接口。
    // `/inbox` 的读取与按天摊开在 board（那里断言 `pendingMarks`）；页面只渲染角标。
    // 0061 起 `/inbox` 直接按天返回 `days`（每天带 counts/targets/sources），页面
    // 读它算「批了会缺」；不再需要在页面里用 `eachDayInRange` 摊日期。
    expect(view).toMatch(/for \(const entry of \(request\.days \|\| \[\]\)\)/)
    expect(view).toMatch(/v-if="pendingMarks\[day\.business_date\]"/)
    expect(view).toMatch(/class="pend"/)
    // 图例里那条记号只在真有角标时出现。
    expect(view).toMatch(/hasPendingMarks/)
    // 琥珀给「待批」、青点给「这天被改过」—— 票 07 特意分开的两套记号，不能混。
    expect(view).toMatch(/\.gB-d \.pend \{/)
    expect(view).toMatch(/\.gB-legend \.gB-pend i \{ background: var\(--hy-amber\); \}/)
    expect(view).toMatch(/\.gB-legend \.gB-ov i \{ background: var\(--hy-aqua\); \}/)
  })

  it('名单读不出来时不写成「全员都配好了」', () => {
    // 置 `null` 的那一步在 board（那里断言失败后是 `null` 而不是 0）；这一页不再自己赋值，
    // 但文案与「不是 0」的约束仍然钉在这里。
    expect(view).not.toMatch(/pendingCount\.value = 0\b/)
    expect(view).toMatch(/名单没读出来：点开重试一次/)
  })

  it('首屏失败时月份兜底：shiftMonth 不能拼出 NaN-NaN', () => {
    // 「换一天先清人 / 月份连点两次算数」已随 loader 进 board（那里断言 dayDetail 先清、
    // 旧响应被序号挡掉）；这一页只剩 shiftMonth 自己的兜底。
    expect(view).toMatch(/\(value \|\| currentMonthValue\(\)\)\.split\('-'\)/)
  })

  it('规则读不出来时说清，并且算进「要处理的人」', () => {
    // 后端收尾时给坏规则换了个形状：`{cycle: null, anchor_date: null, invalid: true}`
    //（原来它会让 `/roster` 整页 400，而名单面板是唯一能重配规则的入口 —— 等于自锁死）。
    // 页面得把「没配过」与「配了但读不出来」分开说，否则店长照着配一遍也修不好
    // （那条坏行还在），也看不出真正的原因。
    expect(view).toMatch(/if \(rule\.invalid\) return '规则坏了，重配一条'/)
    // 「坏规则也算要处理的人」的口径随 countPending 进了 board（那里按名单断言）。
  })

  it('订阅排班 nudge：别人提了申请/改了排班，这一页自己重读（票 10 收尾）', () => {
    // 没有实时的话，店长只能靠反复刷新手动发现「有人提了假」「另一个页面改了排班」。
    // nudge 不带数据，所以 pull 交给 board 静默重读（静默语义在 board 测试里断言）。
    expect(view).toMatch(/useNudgePull\(\{/)
    expect(view).toMatch(/id: 'scheduling-calendar'/)
    expect(view).toMatch(/topics: \['scheduling'\]/)
  })
})

// C 方向（2026-10-05 用户裁定）：工作台级导航（今天 / 人事 / 卫生 / 后勤 / 我的）在手机档
// 从顶栏下到底部的拇指区，顶栏因此只剩「‹后台 + 本组四页 + 身份 + 退出」。
// 手机档的排布是**布局**：jsdom 不做布局、也不解析媒体查询，所以这一组按源码断 ——
// 同一手法见 `views/workbench/__tests__/shellMobileChrome.test.js` 的 `mobileBlocks`
// （那边断的是工作台外壳自己的那份，这里断人事壳的）。
describe('C 方向：人事壳把工作台级导航让到底栏', () => {
  /** 把文件里 `@media (max-width: 720px)` 那几段规则拼起来。按大括号配对取块，
   *  不靠正则猜边界（文件末尾还有 ≤560px 与桌面档的规则，滑过去就会断错对象）。 */
  function mobileRules(source) {
    const marker = '@media (max-width: 720px)'
    const blocks = []
    let from = 0
    for (;;) {
      const start = source.indexOf(marker, from)
      if (start === -1) break
      const open = source.indexOf('{', start)
      let depth = 0
      let end = -1
      for (let i = open; i < source.length; i += 1) {
        if (source[i] === '{') depth += 1
        else if (source[i] === '}') {
          depth -= 1
          if (depth === 0) { end = i; break }
        }
      }
      if (end === -1) throw new Error('大括号不配对')
      blocks.push(source.slice(open, end + 1))
      from = end + 1
    }
    expect(blocks.length, `${marker} 一段都没有`).toBeGreaterThan(0)
    return blocks.join('\n')
  }

  it('底栏挂上了，而顶栏那一条在手机档整个收起来（桌面档还要它）', () => {
    expect(sharedShell).toMatch(/components\/workbench\/WorkbenchTabBar\.vue/)
    expect(sharedShell).toMatch(/<WorkbenchTabBar/)
    // 组件与它所在的带子都还在：桌面档（>720px）那条带子里仍是工作台级导航 + 本组四页。
    expect(sharedShell).toMatch(/components\/workbench\/WorkbenchNav\.vue/)
    expect(sharedShell).toMatch(/<WorkbenchRail/)
    // 手机档：**整条** `.sched-top` 收起来（2026-10-08 方案 C）—— 组内四页与退出 / 回后台
    // 都进 `WorkbenchMobileHead`，不再是"只收起工作台级那一排、其余留在带子上"。
    // 删组件（而不是 `display:none`）会把桌面档那一条一起删掉。
    expect(mobileRules(sharedShell)).toMatch(/\.wb-top\s*\{\s*display:\s*none/)
    expect(sharedShell).toMatch(/components\/workbench\/WorkbenchMobileHead\.vue/)
  })

  it('底栏钉在视口底、内容给它让出高度（两条都是壳自己的账）', () => {
    // 组件里那条 `position: fixed` 会被共享样式表的
    // `.hygiene-admin > *:not(.modal-overlay) { position: relative }` 打回 `relative`
    // （同特异度，而那张表更晚进 head —— 平局按文档顺序判）：底栏脱不出文档流，内容一长
    // 就跟着排到页面末尾，手机上等于没有。`.sched-shell` 这个父级是这条规则赢的条件，
    // 别当成冗余删掉。
    const rules = mobileRules(sharedShell)
    // 它是 fixed（不占流），内容末尾要让出那条栏的高度，否则最后一屏压在栏下滚不到底。
    // **票 03 起这份让位不在媒体查询里**：底栏高（57px）+ 安全区由壳算成一个数挂在内容
    // 容器上，媒体查询只剩「顶栏收起」那一条（否则「本屏渲染了底栏吗」会有两处各答一半）。
    // 这里断消费点；数与档位由 DOM 契约测试断（`views/workbench/__tests__/workbenchShell.test.js`）。
    expect(sharedShell).toMatch(/\.wb-main\s*\{[^}]*padding:[^}]*var\(--wb-inset-bottom/)
    expect(rules).not.toMatch(/\.wb-main\s*\{[^}]*padding-bottom/)
  })
})

// B 组（2026-11-09）：宽屏点日期时右栏「当天名单」被一个只给手机用的遮罩 div 挤走
// （实测 `.gSide` 从 x958,y201 掉到 x345,y1010，桌面看起来像名单消失、且没有收起入口）。
// base 把它移出布局、手机档再显式摆回 fixed 遮罩 —— 两边缺一条都会回归。
describe('当天名单遮罩与单日编辑卡（B 组 2026-11-09）', () => {
  it('抽屉遮罩在桌面档不占布局，只在手机档变成 fixed 遮罩', () => {
    expect(view).toMatch(/\.gDrawerScrim\s*\{\s*display:\s*none;\s*\}/)
    expect(view).toMatch(/\.gDrawerScrim\s*\{\s*display:\s*block;\s*position:\s*fixed;/)
  })

  it('点人打开单日编辑后，把卡片滚进视口（宽屏会落在首屏外）', () => {
    expect(view).toMatch(/import \{[^}]*nextTick[^}]*\} from 'vue'/)
    expect(view).toMatch(/function revealDayEditor\(\)/)
    expect(view).toMatch(/document\.querySelector\('\.gD'\)/)
    expect(view).toMatch(/scrollIntoView\(\{ block: 'nearest', behavior: 'smooth' \}\)/)
    expect(view).toMatch(/revealDayEditor\(\)/)
  })
})

// 目标人数（0061 / 2026-11-20）：月历只对「人配过的目标」标缺口，参考值不标红；缺口多少
// 交给当天面板与待批段回答。遮罩那条是集成时补的回归 —— `.gDrawerScrim` 的 base 是
// `display:none`，`.gCoverScrim` 只补 position/background 的话，桌面（>720px 不在那条
// 媒体查询里）遮罩根本不渲染：弹层悬空、点外面关不掉（1440 实测前后两帧像素完全相同）。
describe('目标人数与缺口（0061）', () => {
  it('月历格子只对配置过的目标标缺口，参考值不标红', () => {
    expect(view).toMatch(/short:\s*source === 'configured' && gap < 0/)
    expect(view).toMatch(/'is-short':\s*item\.short/)
    // 三角标记删掉了：3px 压在数字右上，把「10 5 1」糊成「10^ 5^ 1^」。
    expect(view).not.toMatch(/cShort/)
  })

  it('名单面板有目标人数入口，弹窗按平时 / 周末两组配', () => {
    expect(view).toMatch(/<h2>名单 · 规则<\/h2>[\s\S]{0,400}gPanel-demand/)
    expect(view).toMatch(/目标人数<\/b>/)
    expect(view).toMatch(/class="gCoverSheet gDemandSheet"/)
    expect(view).toMatch(/平时\$\{shift\.name\}目标人数/)
    expect(view).toMatch(/周末\$\{shift\.name\}目标人数/)
  })

  it('当天面板组头答「实到 / 目标」，缺了用 warn、多了用 ok、参考值用淡字', () => {
    expect(view).toMatch(/group\.source === 'configured' && group\.gap < 0/)
    expect(view).toMatch(/group\.count \}\}<template v-if="group\.target > 0">\//)
    expect(view).toMatch(/\.gB-grp-t \.gB-gap\.short/)
    expect(view).toMatch(/\.gB-grp-t \.gB-gap\.ok/)
  })

  it('遮罩在桌面档也要显形（否则弹层悬空、点外面关不掉）', () => {
    expect(view).toMatch(/\.gCoverScrim\s*\{[^}]*display:\s*block/)
  })
})
