import { describe, expect, it } from 'vitest'
import {
  buildLoginNextFromRoute,
  isOnLoginPage,
  isRecipeReaderPath,
  loginRedirectTarget,
  resolveLoginNext,
  resolveLoginTab,
  resolveStaffNext,
  staffNextTarget,
} from '../loginNext.js'

describe('isRecipeReaderPath', () => {
  // 票 07：配方阅读面搬进工作台的「后勤」组，三条路径跟着换地址。
  it('岗位列表、详情、打印是阅读面（新地址）', () => {
    expect(isRecipeReaderPath('/workbench/kitchen/recipe')).toBe(true)
    expect(isRecipeReaderPath('/workbench/kitchen/recipe/detail')).toBe(true)
    expect(isRecipeReaderPath('/workbench/kitchen/recipe/print')).toBe(true)
  })

  it('印码不是阅读面（那是店长的活，扫码扫到的是详情页）', () => {
    // 票 04：印码页从「扫码即看的阅读面」里摘出来 —— 员工是扫码的那一方，
    // 扫到的是 detail 页；生成岗位码、印出来贴到岗位上是店长布置岗位码的动作。
    expect(isRecipeReaderPath('/workbench/kitchen/recipe/qr')).toBe(false)
  })

  it('配方管理不是阅读面（它只给管理端）', () => {
    expect(isRecipeReaderPath('/workbench/kitchen/recipe/manage')).toBe(false)
    expect(isRecipeReaderPath('/admin')).toBe(false)
  })

  it('旧的 /recipe* 不是阅读面了：搬走之后一条别名都不留', () => {
    for (const stale of ['/recipe', '/recipe/detail', '/recipe/print', '/recipe/qr']) {
      expect(isRecipeReaderPath(stale)).toBe(false)
    }
  })
})

describe('buildLoginNextFromRoute', () => {
  it('用已解码的 query 拼 next，slug 只编码一次', () => {
    const next = buildLoginNextFromRoute({
      path: '/workbench/kitchen/recipe/detail',
      query: { slug: '肠粉档' },
    })
    expect(next).toBe('/workbench/kitchen/recipe/detail?slug=%E8%82%A0%E7%B2%89%E6%A1%A3')
    expect(next).not.toContain('%25')
  })

  it('没有 query 时只返回 path', () => {
    expect(buildLoginNextFromRoute({ path: '/workbench/kitchen/recipe/manage', query: {} }))
      .toBe('/workbench/kitchen/recipe/manage')
  })
})

// 票 12 收的 O2：一页上并发的几个请求会各拿一个 401，各自调一次「回登录页」。第一个把人
// 送到 `/login?next=X`，后面几个若照跳不误，就会把**已经是登录页的当前地址**当成原目标
// 再包一层 —— `/login?next=/login?next=X`，`?next=` 里真正要回去的目标当场作废（真机实测
// 过：管理端身份打开员工页，最终 URL 就是这个套娃）。
describe('loginRedirectTarget：已经在登录页上就不再跳', () => {
  it('第一次：原目标整个带过去（path + query）', () => {
    expect(loginRedirectTarget({
      path: '/workbench/kitchen/recipe/detail',
      query: { slug: '肠粉档' },
    })).toEqual({
      path: '/login',
      query: { next: '/workbench/kitchen/recipe/detail?slug=%E8%82%A0%E7%B2%89%E6%A1%A3' },
    })
  })

  it('第二次（此刻已经在 /login?next=X 上）：返回 null，不套娃', () => {
    expect(loginRedirectTarget({ path: '/login', query: { next: '/workbench/staff/today' } })).toBeNull()
    expect(loginRedirectTarget({ path: '/login' })).toBeNull()
  })

  it('连跳两次之后 URL 里只有一个 next=', () => {
    const start = { path: '/workbench/staff/today', query: {} }
    const first = loginRedirectTarget(start)
    expect(first.query.next).toBe('/workbench/staff/today')

    // 第二个 401 到达时，当前地址已经是第一条跳转的落点。
    const second = loginRedirectTarget({ path: '/login', query: first.query })
    expect(second).toBeNull()
    expect(`/login?next=${first.query.next}`.match(/next=/g)).toHaveLength(1)
  })

  it('isOnLoginPage 只认登录页本身', () => {
    expect(isOnLoginPage('/login')).toBe(true)
    expect(isOnLoginPage('/login/')).toBe(false)
    expect(isOnLoginPage('/workbench/staff/today')).toBe(false)
    expect(isOnLoginPage(undefined)).toBe(false)
  })
})

describe('resolveLoginNext', () => {
  it('解开误伤的双重编码 slug', () => {
    const raw = '/workbench/kitchen/recipe/detail?slug=%25E8%2582%25A0%25E7%25B2%2589%25E6%25A1%25A3'
    expect(resolveLoginNext(raw)).toBe('/workbench/kitchen/recipe/detail?slug=%E8%82%A0%E7%B2%89%E6%A1%A3')
  })

  it('拒绝开放重定向', () => {
    expect(resolveLoginNext('https://evil.example/phish')).toBe('/')
    expect(resolveLoginNext('//evil.example')).toBe('/')
    expect(resolveLoginNext('/login?next=/admin')).toBe('/')
  })

  it('空值回退', () => {
    expect(resolveLoginNext(null, '/workbench/kitchen/recipe')).toBe('/workbench/kitchen/recipe')
    expect(resolveLoginNext('', '/workbench/kitchen/recipe')).toBe('/workbench/kitchen/recipe')
  })

  it('管理员身份不认员工端落点（身份互斥）', () => {
    // 员工页那扇门只认员工 cookie：管理员被送进去也只会被客户端守卫弹回 /login。
    expect(resolveLoginNext('/workbench/staff/today')).toBe('/')
    expect(resolveLoginNext('/workbench/staff/today?day=2')).toBe('/')
    expect(resolveLoginNext('/workbench/staff/month')).toBe('/')
    expect(resolveLoginNext('/workbench/staff/clean')).toBe('/')
    expect(resolveLoginNext('/workbench/staff/today', '/admin')).toBe('/admin')
  })

  it('管理员身份照旧放行任意站内管理路径（含 query 与配方阅读面）', () => {
    expect(resolveLoginNext('/workbench/hr/employees')).toBe('/workbench/hr/employees')
    expect(resolveLoginNext('/admin?tab=orders')).toBe('/admin?tab=orders')
    // 票 07：配方阅读面是 `both`，管理端登录后回那条配方也要放行（扫码的人里也有店长）。
    expect(resolveLoginNext('/workbench/kitchen/recipe/detail?slug=congee'))
      .toBe('/workbench/kitchen/recipe/detail?slug=congee')
    expect(resolveLoginNext('/workbench/kitchen/recipe')).toBe('/workbench/kitchen/recipe')
  })
})

// D4：`?next=` 不能「消费掉却什么也不说」。
// 管理栏拿到的目标若是员工专属页，落点交回调用方给的兜底 —— `LoginView` 传的是
// `/workbench/forbidden`，于是原目标跟着人去「无权访问」页（ADR 0092「不静默改道」）。
// 这里压的是**判据**：换成别的目标时仍然原样放行，别把这条兜底做成"什么都拦"。
describe('resolveLoginNext（D4）：员工专属目标交给调用方的兜底，不自己吞掉', () => {
  it('员工端前缀的目标回落到调用方给的 forbidden 落点（而不是 /）', () => {
    expect(resolveLoginNext('/workbench/staff/today', '/workbench/forbidden')).toBe('/workbench/forbidden')
    expect(resolveLoginNext('/workbench/staff/month', '/workbench/forbidden')).toBe('/workbench/forbidden')
    expect(resolveLoginNext('/workbench/staff/clean', '/workbench/forbidden')).toBe('/workbench/forbidden')
    // 老员工地址先迁移，迁移后仍是员工端 → 同样回落到 forbidden。
    expect(resolveLoginNext('/staff/today', '/workbench/forbidden')).toBe('/workbench/forbidden')
  })

  it('进得去的目标一个都不受影响（兜底只在身份不匹配时生效）', () => {
    const forbidden = '/workbench/forbidden'
    expect(resolveLoginNext('/workbench/hr/employees', forbidden)).toBe('/workbench/hr/employees')
    expect(resolveLoginNext('/workbench', forbidden)).toBe('/workbench')
    expect(resolveLoginNext('/workbench/kitchen/recipe/detail?slug=x', forbidden))
      .toBe('/workbench/kitchen/recipe/detail?slug=x')
    expect(resolveLoginNext('/sales-report', forbidden)).toBe('/sales-report')
  })

  it('站外 / 非法 / 登录页自身一律回落到兜底（开放重定向仍然挡着）', () => {
    const forbidden = '/workbench/forbidden'
    expect(resolveLoginNext('https://evil.example/phish', forbidden)).toBe(forbidden)
    expect(resolveLoginNext('//evil.example', forbidden)).toBe(forbidden)
    expect(resolveLoginNext('/login?next=/admin', forbidden)).toBe(forbidden)
    expect(resolveLoginNext(null, forbidden)).toBe(forbidden)
    expect(resolveLoginNext('', forbidden)).toBe(forbidden)
  })

  it('空兜底仍回落到 /（默认值没变，别的调用方不受影响）', () => {
    expect(resolveLoginNext('/workbench/staff/today', '')).toBe('/')
    expect(resolveLoginNext(null, undefined)).toBe('/')
  })
})

describe('resolveStaffNext', () => {
  it('员工那三页原样放行（含子页面与 query）', () => {
    expect(resolveStaffNext('/workbench/staff/today')).toBe('/workbench/staff/today')
    expect(resolveStaffNext('/workbench/staff/clean')).toBe('/workbench/staff/clean')
    expect(resolveStaffNext('/workbench/staff/month')).toBe('/workbench/staff/month')
    expect(resolveStaffNext('/workbench/staff/month?m=2026-09')).toBe('/workbench/staff/month?m=2026-09')
    expect(resolveStaffNext('/workbench/staff/today/')).toBe('/workbench/staff/today/')
  })

  it('站外地址与协议相对地址一律回落到员工默认落点', () => {
    expect(resolveStaffNext('https://evil.example/phish')).toBe('/workbench')
    expect(resolveStaffNext('//evil.example')).toBe('/workbench')
    expect(resolveStaffNext('/\\evil.example')).toBe('/workbench')
    expect(resolveStaffNext('javascript:alert(1)')).toBe('/workbench')
  })

  it('管理端页面不算员工落点（连名字像的也不算）', () => {
    expect(resolveStaffNext('/admin')).toBe('/workbench')
    expect(resolveStaffNext('/workbench/hr/employees')).toBe('/workbench')
    expect(resolveStaffNext('/workbench/floor/zones')).toBe('/workbench')
    expect(resolveStaffNext('/workbench/staffx')).toBe('/workbench')
    expect(resolveStaffNext('/login?next=/admin')).toBe('/workbench')
  })

  it('票 07：配方阅读面也是员工落点 —— 扫码的厨师登录后回到那条配方', () => {
    // 这是本票最容易漏的一处：只认「员工端落点」（`/workbench/staff/*`）的话，厨师在员工栏
    // 登录、`?next=` 是配方阅读路径时会**静默落到员工默认落点** ——
    // 「登录后回到那条配方」当场失效，而且没有任何报错。
    expect(resolveStaffNext('/workbench/kitchen/recipe'))
      .toBe('/workbench/kitchen/recipe')
    expect(resolveStaffNext('/workbench/kitchen/recipe/detail?slug=changfen'))
      .toBe('/workbench/kitchen/recipe/detail?slug=changfen')
    expect(resolveStaffNext('/workbench/kitchen/recipe/print?slug=changfen'))
      .toBe('/workbench/kitchen/recipe/print?slug=changfen')
    // 配方管理页没有 staffCap（仍只给管理端），照旧回落到员工默认落点。
    expect(resolveStaffNext('/workbench/kitchen/recipe/manage')).toBe('/workbench')
  })

  it('2026-10-14：带 staffCap 的店长页也是员工落点（员工会话 + 那项能力能进）', () => {
    // 员工会话在排班页 / 损耗分析页上过期、重新登录后要回到那一页 —— 不认它就会静默落到
    // 工作台首页，而且没有任何报错。
    expect(resolveStaffNext('/workbench/hr/scheduling')).toBe('/workbench/hr/scheduling')
    expect(resolveStaffNext('/workbench/hr/scheduling/inbox')).toBe('/workbench/hr/scheduling/inbox')
    expect(resolveStaffNext('/workbench/hr/scheduling/shifts')).toBe('/workbench/hr/scheduling/shifts')
    expect(resolveStaffNext('/workbench/kitchen/loss')).toBe('/workbench/kitchen/loss')
    // 2026-11-10：备货复盘 / 岗位二维码也进了可授权只读页，员工会话 + 那项能力进得去。
    expect(resolveStaffNext('/workbench/kitchen/prep-plan/review')).toBe('/workbench/kitchen/prep-plan/review')
    expect(resolveStaffNext('/workbench/kitchen/recipe/qr')).toBe('/workbench/kitchen/recipe/qr')
    // 花名册没有 staffCap（身份证与底薪不下发员工端）：仍不是员工落点。
    expect(resolveStaffNext('/workbench/hr/employees')).toBe('/workbench')
  })

  it('票 07：老地址 ?next=/recipe* 换成新地址之后才算员工落点', () => {
    expect(resolveStaffNext('/recipe/detail?slug=changfen'))
      .toBe('/workbench/kitchen/recipe/detail?slug=changfen')
    expect(resolveStaffNext('/recipe')).toBe('/workbench/kitchen/recipe')
  })

  it('旧员工路径不再是落点：搬走之后没留别名', () => {
    for (const stale of ['/today', '/today/month', '/hygiene']) {
      expect(resolveStaffNext(stale)).toBe('/workbench')
    }
  })

  it('注册页是员工侧界面，但不是登录后落点：?next=/register 回落到默认落点', () => {
    // 注册成功还在等超级管理员批准、会话也不存在 —— 把 /register 当落点就是死路。
    expect(resolveStaffNext('/register')).toBe('/workbench')
    expect(resolveStaffNext('/register?from=login')).toBe('/workbench')
  })

  it('默认落在工作台首页「今天」；也认调用方给的兜底', () => {
    expect(resolveStaffNext(null)).toBe('/workbench')
    expect(resolveStaffNext('')).toBe('/workbench')
    expect(resolveStaffNext(undefined)).toBe('/workbench')
    expect(resolveStaffNext(undefined, '/workbench/staff/clean')).toBe('/workbench/staff/clean')
    expect(resolveStaffNext('/admin', '/workbench/staff/clean')).toBe('/workbench/staff/clean')
  })

  it('默认落点自己也是合法回跳目标：401 之后登回来还是那一页', () => {
    // `/workbench` **不进** `isStaffLandingPath`（它是两种身份的共同首页，算成"员工页"会让
    // 店长点首页时被强制开员工栏）。认不出目标时回落的正是 `STAFF_ENTRY_PATH` —— 两条路
    // 落在同一页，员工被踢去登录页再登回来不会换地方。
    expect(resolveStaffNext('/workbench')).toBe('/workbench')
    expect(resolveStaffNext('/workbench/')).toBe('/workbench')
  })

  it('数组取第一个（vue-router 的 query 可能是数组）', () => {
    expect(resolveStaffNext(['/workbench/staff/today', '/admin'])).toBe('/workbench/staff/today')
    // 第一个不是员工落点 → 取不到，回落到员工默认落点（第二个不参与判定）。
    expect(resolveStaffNext(['/admin', '/workbench/staff/today'])).toBe('/workbench')
  })

  it('误伤的双重编码照旧解开', () => {
    expect(resolveStaffNext('/workbench/staff/today?next=%252Fworkbench%252Fstaff%252Ftoday')).toBe('/workbench/staff/today?next=%2Fworkbench%2Fstaff%2Ftoday')
  })
})

describe('resolveLoginTab（面板默认开在哪一栏）', () => {
  it('记住值优先；没有记住值时落在员工栏（员工手机一打开就是员工栏）', () => {
    expect(resolveLoginTab(null, 'admin')).toBe('admin')
    expect(resolveLoginTab(null, 'staff')).toBe('staff')
    expect(resolveLoginTab(null, null)).toBe('staff')
    expect(resolveLoginTab(null, '')).toBe('staff')
    expect(resolveLoginTab(null, 'boss')).toBe('staff')
  })

  it('?next 落在员工端前缀内时强制员工栏，优先于记住值', () => {
    expect(resolveLoginTab('/workbench/staff/today', 'admin')).toBe('staff')
    expect(resolveLoginTab('/workbench/staff/month?m=2026-09', 'admin')).toBe('staff')
    expect(resolveLoginTab('/workbench/staff/clean', 'admin')).toBe('staff')
    // 误伤的双重编码照旧认得出（`%25` 在路径后面时解一层）。
    expect(resolveLoginTab('/workbench/staff/today?next=%252Fworkbench%252Fstaff%252Ftoday', 'admin')).toBe('staff')
  })

  it('票 07：?next 是配方阅读路径时也强制员工栏（扫码的绝大多数是厨师）', () => {
    // 关键交互那条：「扫码 → 未登录 → 登录页**默认开员工栏**」。判据不是「路径前缀像员工端」
    // 而是「这条目标路径是一页配方阅读面」——前台/后厨共用的扫码入口就这么一个。
    expect(resolveLoginTab('/workbench/kitchen/recipe/detail?slug=changfen', 'admin')).toBe('staff')
    expect(resolveLoginTab('/workbench/kitchen/recipe', 'admin')).toBe('staff')
    // 老地址在入口先换成新地址，换完仍然开员工栏（扫码的人手里是旧二维码）。
    expect(resolveLoginTab('/recipe/detail?slug=changfen', 'admin')).toBe('staff')
  })

  it('印码页 2026-11-10 起带 staffCap：跟排班页一样不强制档位、跟记住值走', () => {
    // 印码页仍不是阅读面（isRecipeReaderPath 为 false），但它已对「员工会话 + recipe_qr」
    // 放开只读打印 —— 两种身份都可能开这一页，所以不能再写死管理栏；没记住过默认员工栏。
    expect(resolveLoginTab('/workbench/kitchen/recipe/qr', 'admin')).toBe('admin')
    expect(resolveLoginTab('/workbench/kitchen/recipe/qr', 'staff')).toBe('staff')
    expect(resolveLoginTab('/workbench/kitchen/recipe/qr', null)).toBe('staff')
    // 老地址 /recipe/qr 换成新地址之后判据一致。
    expect(resolveLoginTab('/recipe/qr', 'staff')).toBe('staff')
  })

  it('配方管理不是阅读面：它照旧跟着记住值走', () => {
    expect(resolveLoginTab('/workbench/kitchen/recipe/manage', 'admin')).toBe('admin')
  })

  it('2026-10-14：带 staffCap 的页两种身份都可能开，不强制任何一栏（交回记住值）', () => {
    // 排班三页与损耗分析：管理端与「勾了那项能力的员工」都进得去。写死员工栏会让管理端
    // 在手机号表单上白填一次；写死管理员栏会让员工找不到自己的入口。
    for (const path of [
      '/workbench/hr/scheduling',
      '/workbench/hr/scheduling/shifts?month=2026-10',
      '/workbench/kitchen/loss',
    ]) {
      expect(resolveLoginTab(path, 'admin'), path).toBe('admin')
      expect(resolveLoginTab(path, 'staff'), path).toBe('staff')
      expect(resolveLoginTab(path, null), path).toBe('staff')
    }
  })

  it('管理端路径、站外地址、登录页自身都不强制员工栏', () => {
    expect(resolveLoginTab('/admin', 'admin')).toBe('admin')
    expect(resolveLoginTab('/workbench/hr/employees', 'admin')).toBe('admin')
    expect(resolveLoginTab('/workbench/floor/daily', 'admin')).toBe('admin')
    expect(resolveLoginTab('//evil.example', 'admin')).toBe('admin')
    expect(resolveLoginTab('//evil.example/workbench/staff/today', 'admin')).toBe('admin')
    expect(resolveLoginTab('https://evil.example/workbench/staff/today', 'admin')).toBe('admin')
    expect(resolveLoginTab('/login?next=/workbench/staff/today', 'admin')).toBe('admin')
    // 旧路径也不是员工端了（搬走 + 删除，不留别名）。
    expect(resolveLoginTab('/today', 'admin')).toBe('admin')
    expect(resolveLoginTab(undefined, undefined)).toBe('staff')
  })

  it('数组取第一个', () => {
    // 第一个元素才参与判定：`?next=/admin` 是管理端专属页，所以强制管理员栏（D13 那条）。
    expect(resolveLoginTab(['/admin', '/workbench/staff/today'], 'staff')).toBe('admin')
    expect(resolveLoginTab(['/workbench/staff/today', '/admin'], 'admin')).toBe('staff')
  })
})

// 2026-11-01 用户裁定：`/login?next=/` 打开默认员工栏。`/` 是门店首页（页面清单里
// `audience: admin` 的「运营仪表盘」），但员工在手机浏览器里打开门店根地址时，守卫与
// 401 兜底给出的 `?next=` 正是这一条 —— 默认开管理员栏会让员工先看到用户名+密码表单。
describe('resolveLoginTab：`?next=/`（门店首页）打开默认员工栏', () => {
  it('没记住值时是员工栏，不是管理员栏', () => {
    expect(resolveLoginTab('/', null)).toBe('staff')
    expect(resolveLoginTab('/', undefined)).toBe('staff')
    // 记住值是脏数据时同样落员工栏（首页这条优先于记住值）。
    expect(resolveLoginTab('/', 'boss')).toBe('staff')
  })

  it('优先于「记住的是管理员栏」：从首页被踢回来就是员工栏', () => {
    expect(resolveLoginTab('/', 'admin')).toBe('staff')
    // 带 query 的首页同样认（`?next=/?tab=orders`）。
    expect(resolveLoginTab('/?tab=orders', 'admin')).toBe('staff')
  })

  it('只放首页这一条：其它管理端专属页仍强制管理员栏（D13 判据不变）', () => {
    expect(resolveLoginTab('/admin', null)).toBe('admin')
    expect(resolveLoginTab('/workbench/hr/employees', null)).toBe('admin')
    expect(resolveLoginTab('/sales-report', 'staff')).toBe('admin')
  })
})

// D13：`?next=` 指向**管理端专属页**时开管理员栏。
// 原来只按「是不是员工落点 / 配方阅读面」判，其余一律跟记住值走、没记住值就落员工栏 ——
// 于是 `/login?next=/workbench/hr/employees` 这种只认管理端 cookie 的目标，开出来是手机号
// 表单：员工会误填一次，管理端还得自己找 tab。身份只从页面清单那一行读，不另写前缀表。
describe('resolveLoginTab（D13）：?next 是管理端专属页时强制管理员栏', () => {
  it('没有记住值时也开管理员栏（这正是原来会开错的那一档）', () => {
    expect(resolveLoginTab('/workbench/hr/employees', null)).toBe('admin')
    expect(resolveLoginTab('/sales-report', null)).toBe('admin')
    expect(resolveLoginTab('/workbench/floor/daily', null)).toBe('admin')
    expect(resolveLoginTab('/workbench/kitchen/recipe/manage', null)).toBe('admin')
  })

  it('优先于「记住的是员工栏」：目标进不去就不该开员工栏让人白填', () => {
    // 2026-10-14 起月历 / 待办 / 班次表带 `staffCap`，不再属于「只认管理端」那一档
    // （它们按记住值走，见下面那条）。这里拿不带 staffCap 的花名册当例子。
    expect(resolveLoginTab('/workbench/hr/employees', 'staff')).toBe('admin')
    expect(resolveLoginTab('/admin?tab=orders', 'staff')).toBe('admin')
  })

  it('带 query 与老地址（先迁移再判身份）都认', () => {
    expect(resolveLoginTab('/workbench/hr/employees?tab=profile', null)).toBe('admin')
    expect(resolveLoginTab('/hygiene/daily', null)).toBe('admin')
    // 老地址先迁移、再按迁移**之后**那一页判身份：`/workbench/roster` 换到花名册
    // （不带 `staffCap`，强制管理员栏）；`/scheduling/inbox` 换到排班待办（2026-10-14 起
    // 带 `staffCap`，按记住值走，没有记住值时是员工栏）。
    expect(resolveLoginTab('/workbench/roster', null)).toBe('admin')
    expect(resolveLoginTab('/scheduling/inbox', null)).toBe('staff')
  })

  it('员工栏那两档不被抢走：员工页与配方阅读面照旧强制员工栏', () => {
    expect(resolveLoginTab('/workbench/staff/month', null)).toBe('staff')
    expect(resolveLoginTab('/workbench/kitchen/recipe/detail?slug=x', null)).toBe('staff')
  })

  it('`both` 页不算管理端专属：工作台首页与备货计划跟记住值走', () => {
    expect(resolveLoginTab('/workbench', null)).toBe('staff')
    expect(resolveLoginTab('/workbench', 'admin')).toBe('admin')
    expect(resolveLoginTab('/workbench/kitchen/prep-plan', null)).toBe('staff')
    expect(resolveLoginTab('/workbench/forbidden', null)).toBe('staff')
  })

  it('清单里没有的路径（老地址、手改的、站外）不强制，交回记住值', () => {
    expect(resolveLoginTab('/nowhere', 'admin')).toBe('admin')
    expect(resolveLoginTab('/nowhere', null)).toBe('staff')
    expect(resolveLoginTab('/prep-plan-x', 'admin')).toBe('admin')
    expect(resolveLoginTab('https://evil.example/admin', 'admin')).toBe('admin')
  })
})

describe('老地址的 ?next= 迁移（票 03/04/05/07/08）', () => {
  // 老路由已经删干净了，`?next=` 里可能还存着搬家前的老地址（旧书签、上一次被挡下来
  // 写进 URL 的那条）——在入口处换成新地址，原样放行就是跳进白屏。
  it('票 08：管理后台的 /prep-plan 换成后勤组的新地址，query 与 hash 原样带过去', () => {
    expect(resolveLoginNext('/prep-plan')).toBe('/workbench/kitchen/prep-plan')
    expect(resolveLoginNext('/prep-plan?day=2026-10-04'))
      .toBe('/workbench/kitchen/prep-plan?day=2026-10-04')
    expect(resolveLoginNext('/prep-plan#board')).toBe('/workbench/kitchen/prep-plan#board')
    expect(resolveLoginNext('/prep-plan/')).toBe('/workbench/kitchen/prep-plan/')
    // 前缀相同不等于老地址：只按整段（含尾斜杠那一种）匹配。
    expect(resolveLoginNext('/prep-plans')).toBe('/prep-plans')
    expect(resolveLoginNext('/prep-plan-x')).toBe('/prep-plan-x')
    // 员工栏不把它当落点（那是工作台里给管理端与员工共用的页，不是员工端前缀）：
    // 换了地址之后仍在 `/workbench/` 底下、但不是员工端，落回员工默认落点。
    expect(resolveStaffNext('/prep-plan')).toBe('/workbench')
  })

  it('票 07：独立域的 /recipe* 换成工作台「后勤」组的新地址，query 与 hash 原样带过去', () => {
    // 扫码看岗位配方这条路最值钱：岗位码指向新地址，但**已经贴出去/存下来的**老地址
    // 还在别人手机里（`?next=` 里也可能是上一次被挡下来时写的那条）。
    expect(resolveLoginNext('/recipe')).toBe('/workbench/kitchen/recipe')
    expect(resolveLoginNext('/recipe/detail?slug=changfen'))
      .toBe('/workbench/kitchen/recipe/detail?slug=changfen')
    expect(resolveLoginNext('/recipe/print?slug=changfen'))
      .toBe('/workbench/kitchen/recipe/print?slug=changfen')
    expect(resolveLoginNext('/recipe/qr')).toBe('/workbench/kitchen/recipe/qr')
    expect(resolveLoginNext('/recipe/manage')).toBe('/workbench/kitchen/recipe/manage')
    expect(resolveLoginNext('/recipe/detail#top')).toBe('/workbench/kitchen/recipe/detail#top')
    expect(resolveLoginNext('/recipe/detail/')).toBe('/workbench/kitchen/recipe/detail/')
    // 前缀相同不等于老地址：只按整段（含尾斜杠那一种）匹配。
    expect(resolveLoginNext('/recipex')).toBe('/recipex')
    expect(resolveLoginNext('/recipe-x')).toBe('/recipe-x')
    // 员工栏同样认得（扫码的厨师走的就是这一栏）。
    expect(resolveStaffNext('/recipe/detail?slug=changfen'))
      .toBe('/workbench/kitchen/recipe/detail?slug=changfen')
  })

  it('票 05：工作台平铺的地址换成「人事 / 卫生」两组的新地址', () => {
    // 票 04 那版平铺的 `/workbench/*` 是**正式地址**，这一票刚把它们按组重排 ——
    // 手机里存着的、上一次登录写进 URL 的都可能是这一批。
    expect(resolveLoginNext('/workbench/roster')).toBe('/workbench/hr/employees')
    expect(resolveLoginNext('/workbench/inbox')).toBe('/workbench/hr/scheduling/inbox')
    expect(resolveLoginNext('/workbench/shifts?tab=add')).toBe('/workbench/hr/scheduling/shifts?tab=add')
    expect(resolveLoginNext('/workbench/zones')).toBe('/workbench/floor/zones')
    expect(resolveLoginNext('/workbench/daily')).toBe('/workbench/floor/daily')
    expect(resolveLoginNext('/workbench/attire')).toBe('/workbench/floor/attire')
    expect(resolveLoginNext('/workbench/deep-clean')).toBe('/workbench/floor/deep-clean')
    expect(resolveLoginNext('/workbench/fix')).toBe('/workbench/floor/fix')
    expect(resolveLoginNext('/workbench/boards')).toBe('/workbench/floor/boards')
    expect(resolveLoginNext('/workbench/data')).toBe('/workbench/floor/data')
    // 带尾斜杠的写法也换（有人在地址栏里留过它）。
    expect(resolveLoginNext('/workbench/daily/')).toBe('/workbench/floor/daily/')
    expect(resolveLoginNext('/workbench/daily#top')).toBe('/workbench/floor/daily#top')
  })

  it('子应用根 /workbench 不是老地址：票 06 之前它仍是排班月历，原样留着', () => {
    expect(resolveLoginNext('/workbench')).toBe('/workbench')
    expect(resolveLoginNext('/workbench?tab=x')).toBe('/workbench?tab=x')
    // 前缀相同不等于老地址：只按整段（含尾斜杠那一种）匹配。
    expect(resolveLoginNext('/workbench/daily-x')).toBe('/workbench/daily-x')
  })

  it('更老的前缀（/hygiene/*、/scheduling*）直接换成新分组，query 与 hash 原样带过去', () => {
    expect(resolveLoginNext('/hygiene/daily')).toBe('/workbench/floor/daily')
    expect(resolveLoginNext('/hygiene/deep-clean')).toBe('/workbench/floor/deep-clean')
    // 花名册是人事页（票 05 起），老地址也照新分组换。
    expect(resolveLoginNext('/hygiene/roster')).toBe('/workbench/hr/employees')
    expect(resolveLoginNext('/scheduling')).toBe('/workbench/hr/scheduling')
    expect(resolveLoginNext('/scheduling/inbox')).toBe('/workbench/hr/scheduling/inbox')
    expect(resolveLoginNext('/scheduling/shifts?tab=add')).toBe('/workbench/hr/scheduling/shifts?tab=add')
    expect(resolveLoginNext('/hygiene/daily#top')).toBe('/workbench/floor/daily#top')
  })

  it('编码过的形态到这里是"挡掉"而不是"认下来"（解码在 route.query 那层）', () => {
    // `?next=%2Fhygiene%2Fdaily` 进来时已被 vue-router 解成 `/hygiene/daily` —— 上一条覆盖的
    // 就是这个形态。裸的 `%2F…` 不是这条函数的输入，落到这里就按"不是站内路径"安全回落。
    expect(resolveLoginNext('%2Fhygiene%2Fdaily')).toBe('/')
    expect(resolveLoginNext('%2Fhygiene%2Fdaily', '/admin')).toBe('/admin')
  })

  it('新地址、别的后台页、站外地址都不受影响', () => {
    expect(resolveLoginNext('/workbench/floor/daily')).toBe('/workbench/floor/daily')
    expect(resolveLoginNext('/workbench/hr/scheduling')).toBe('/workbench/hr/scheduling')
    expect(resolveLoginNext('/logs')).toBe('/logs')
    // 新地址（票 08 起备货计划住在工作台里）原样留着。
    expect(resolveLoginNext('/workbench/kitchen/prep-plan?day=2026-10-04'))
      .toBe('/workbench/kitchen/prep-plan?day=2026-10-04')
    expect(resolveLoginNext('https://evil.example/hygiene/daily')).toBe('/')
    // 员工端前缀照旧不算管理端落点（老前缀迁过来之后仍然不是）。
    expect(resolveLoginNext('/hygiene/daily') === '/workbench/floor/daily').toBe(true)
    expect(resolveLoginNext('/workbench/staff/today')).toBe('/')
  })

  it('员工栏：老的管理端地址既不是员工端、也不该被当落点', () => {
    expect(resolveStaffNext('/hygiene/daily')).toBe('/workbench')
    expect(resolveStaffNext('/workbench/daily')).toBe('/workbench')
    expect(resolveLoginTab('/hygiene/daily', 'admin')).toBe('admin')
    expect(resolveLoginTab('/scheduling/inbox', 'admin')).toBe('admin')
    expect(resolveLoginTab('/workbench/daily', 'admin')).toBe('admin')
  })

  it('员工端：`/staff/*` 换成工作台「我的」组（票 03）——那是唯一发出去过的老地址', () => {
    // 花名册页那张二维码发出去的就是 `/staff/today`，登录页的 `?next=` 里也可能还存着它。
    // 地址本身照旧 404（不留路由），这里换的只是「登录之后回哪儿」。
    expect(resolveStaffNext('/staff/today')).toBe('/workbench/staff/today')
    expect(resolveStaffNext('/staff/month?m=2026-09')).toBe('/workbench/staff/month?m=2026-09')
    expect(resolveStaffNext('/staff/clean')).toBe('/workbench/staff/clean')
    expect(resolveLoginTab('/staff/today', 'admin')).toBe('staff')
    expect(resolveLoginTab('/staff/clean', 'admin')).toBe('staff')
    // 管理栏照样不认它（换完仍在员工前缀里）。
    expect(resolveLoginNext('/staff/today')).toBe('/')
  })
})

describe('扫码登录确认页（ADR 0173）：/qr-confirm 的回跳与开栏', () => {
  const staffTicket = '/qr-confirm?t=abc123&p=staff'
  const adminTicket = '/qr-confirm?t=abc123&p=admin'

  it('员工扫员工码：登录完回到确认页，不是员工默认首页', () => {
    // 不写这条判据的话，resolveStaffNext 会在员工默认落点那一步把确认页吞掉，
    // 员工登完被扔到工作台首页，手里那张票就再也确认不了。
    expect(staffNextTarget(staffTicket)).toBe(staffTicket)
    expect(resolveStaffNext(staffTicket)).toBe(staffTicket)
    expect(resolveLoginTab(staffTicket, 'admin')).toBe('staff')
  })

  it('超管的码：管理栏原样放行站内路径', () => {
    expect(resolveLoginNext(adminTicket)).toBe(adminTicket)
    expect(resolveLoginTab(adminTicket, 'staff')).toBe('admin')
  })

  it('只按 ?p= 定栏，缺了或脏了就落回记住值', () => {
    // 页面拿不到票的 purpose 时不该瞎猜：这条判据只认地址里那个 p。
    expect(resolveLoginTab('/qr-confirm?t=abc123', 'staff')).toBe('staff')
    expect(resolveLoginTab('/qr-confirm?t=abc123&p=whatever', 'admin')).toBe('admin')
  })

  it('员工栏不接超管的码（身份互斥，让确认页自己说清楚）', () => {
    expect(staffNextTarget(adminTicket)).toBe(null)
    expect(resolveStaffNext(adminTicket)).toBe('/workbench')
  })
})
