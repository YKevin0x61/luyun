// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { createPinia, setActivePinia } from 'pinia'

// 工作台首页（票 06）：给定身份渲染哪些区块、数字为 0 / 读不出来时什么样、
// 每个数字点去哪。断言全是渲染出来的东西与发出去的请求 —— 不看组件内部状态。
//
// 身份直接放进 store（探针本身在 `workbenchShell.test.js` / `WorkbenchIdentitySwitcher.test.js`
// 里压过）：这里要压的是「首页拿到某一档之后渲染什么、不发什么」。

const ROUTES = [
  { path: '/workbench', component: { template: '<div />' } },
  { path: '/workbench/hr/scheduling', component: { template: '<div />' } },
  { path: '/workbench/hr/scheduling/inbox', component: { template: '<div />' } },
  { path: '/workbench/hr/employees', component: { template: '<div />' } },
  { path: '/workbench/floor/daily', component: { template: '<div />' } },
  { path: '/workbench/floor/fix', component: { template: '<div />' } },
  { path: '/workbench/staff/today', component: { template: '<div />' } },
  { path: '/workbench/staff/clean', component: { template: '<div />' } },
  { path: '/workbench/tasks', component: { template: '<div />' } },
  { path: '/workbench/staff/tasks', component: { template: '<div />' } },
  { path: '/login', component: { template: '<div />' } },
]

const DAY = {
  business_date: '2026-10-05',
  total: 3,
  groups: [
    { shift: { id: 1, name: '白班' }, count: 2, people: [{ id: 1, name: '张三' }, { id: 2, name: '李四' }] },
    { shift: { id: 2, name: '夜班' }, count: 1, people: [{ id: 3, name: '王五' }] },
  ],
  // 不在岗的（2026-10 店长要求摊在首页）：一个批了假、一个本来就休。
  off_count: 2,
  off_people: [
    { id: 4, name: '赵六', leave: true },
    { id: 5, name: '孙平', leave: false },
  ],
}

const ME = {
  employee: { id: 1, name: '张三' },
  today: '2026-10-05',
  days: [
    {
      business_date: '2026-10-05',
      is_today: true,
      scheduled: true,
      shift_id: 1,
      shift_name: '白班',
      zone_id: 3,
      zone_name: '后厨',
      leave: false,
    },
    { business_date: '2026-10-06', is_today: false, scheduled: true, shift_id: 2, shift_name: '夜班' },
  ],
}

/** 店长那一档的接口响应（默认全空 —— 「数字为空」那一条用它）。 */
function managerData(overrides = {}) {
  return {
    '/api/scheduling/day': { business_date: '2026-10-05', total: 0, groups: [] },
    '/api/scheduling/inbox': { today: '2026-10-05', requests: [], without_rule: [] },
    '/api/hygiene/admin/daily-queue': {
      date: '2026-10-05',
      is_today: true,
      items: [],
      // 健康证到期（2026-10 花名册改版）：第四格的数字来自这里，与花名册行标签同源。
      health_cert_due: { count: 0, items: [] },
    },
    '/api/hygiene/admin/fix': { items: [] },
    // 任务板（2026-11-11 票 07）：首页只读 counts（待验收数）。
    '/api/tasks/board': { counts: { pending_review: 0 } },
    // 人事提醒：本月该调工龄奖 + 本月生日 + 健康证临期/过期的人数，三块都从这一条来
    // （健康证到期 2026-10-08 从首页单独一格并进来）。
    '/api/hygiene/admin/hr-reminders': {
      seniority: { count: 0, items: [] },
      birthdays: { count: 0, items: [] },
      certs: { count: 0, items: [] },
      incomplete: { count: 0, items: [] },
    },
    ...overrides,
  }
}

/** 员工那一档的接口响应。 */
function staffData(overrides = {}) {
  return {
    '/api/scheduling/me': ME,
    '/api/scheduling/me/requests': { requests: [], incoming: [] },
    '/api/hygiene/staff/daily-work': { items: [] },
    '/api/hygiene/staff/deep-clean': { items: [] },
    '/api/hygiene/staff/fix': { items: [] },
    // 「今天的活」那一块（`components/staff/StaffHygieneCard.vue`，2026-10-14 从「我的今天」
    // 页搬来）自己那三条：日常清单与上面共用一条，另两条是它自己的
    // （班次 / 工作区 / 钟点，以及仪容仪表今天的状态）。
    '/api/hygiene/staff/me': {
      employee: { id: 1, name: '张三', shift: '白班', zone_id: 3, zone_name: '后厨' },
      daily_clocks: { day_hhmm: '18:00', night_hhmm: '02:00' },
      deep_clock: { hhmm: '20:00' },
    },
    '/api/hygiene/staff/attire': {
      attire: { business_date: '2026-10-05', required: true, status: 'todo', has_standard: true },
    },
    // 任务（2026-11-11 票 07）：员工端只读 counts（待做 / 待我验收）。
    '/api/tasks/mine': { counts: { todo: 0, review: 0 } },
    ...overrides,
  }
}

function jsonResponse(data, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: new Headers({ 'content-type': 'application/json' }),
    json: async () => data,
  }
}

function fetchStub(table) {
  return vi.fn(async (url, init = {}) => {
    const path = String(url).split('?')[0]
    if (Object.prototype.hasOwnProperty.call(table, path)) {
      const value = table[path]
      if (value === 'fail') return jsonResponse({ detail: '读不出来' }, 500)
      return jsonResponse(value)
    }
    // 别的接口一律 404：首页不该顺手打别的端点（断言里查得到）。
    return jsonResponse({ detail: 'not found' }, 404)
  })
}

async function mountHome({ identity = null, table = {}, path = '/workbench', staffCaps = [] } = {}) {
  vi.resetModules()
  const fetchMock = fetchStub(table)
  vi.stubGlobal('fetch', fetchMock)

  const [{ default: WorkbenchHomeView }, { useWorkbenchIdentityStore }] = await Promise.all([
    import('../WorkbenchHomeView.vue'),
    import('../../../stores/workbenchIdentity'),
  ])

  const pinia = createPinia()
  setActivePinia(pinia)
  const store = useWorkbenchIdentityStore()
  // 探针的结论直接放进 store：`sessions` 也都标成探过了，免得首页去等一个不会来的探针。
  store.identity = identity
  store.sessions = { admin: identity === 'super', staff: identity === 'staff' }
  store.available = identity ? [identity] : []
  // 店长走的是员工会话 + `schedule` 能力档：首页据此多渲染「店里的事」那一条。
  store.staffCaps = staffCaps

  const router = createRouter({ history: createMemoryHistory(), routes: ROUTES })
  await router.push(path)
  await router.isReady()

  const wrapper = mount(WorkbenchHomeView, { global: { plugins: [router, pinia] } })
  await flushPromises()
  await flushPromises()
  return { wrapper, router, fetchMock, store }
}

function requestedPaths(fetchMock) {
  return fetchMock.mock.calls.map(([url]) => String(url).split('?')[0])
}

let originalLocation

beforeEach(() => {
  originalLocation = window.location
})

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  if (window.location !== originalLocation) {
    Object.defineProperty(window, 'location', { value: originalLocation, writable: true })
  }
})

describe('工作台首页 · 身份还没探出来', () => {
  it('不渲染任何数字、也不发任何一个取数请求（别先闪一个错的视角）', async () => {
    const { wrapper, fetchMock } = await mountHome({ identity: null, table: {} })

    expect(wrapper.text()).toContain('正在确认身份')
    expect(wrapper.find('.wbh-num').exists()).toBe(false)
    expect(wrapper.find('.wbh-cell').exists()).toBe(false)
    expect(fetchMock).not.toHaveBeenCalled()
  })
})

describe('工作台首页 · 店长视角', () => {
  it('今天谁上班：各班人数与名字，点进排班月历', async () => {
    const { wrapper } = await mountHome({
      identity: 'super',
      table: managerData({ '/api/scheduling/day': DAY }),
    })

    const duty = wrapper.get('.wbh-duty')
    expect(duty.text()).toContain('今天谁上班')
    expect(duty.text()).toContain('白班')
    expect(duty.text()).toContain('张三')
    expect(duty.text()).toContain('夜班')
    // 休假名单：请假与休各一行，请假在前（店长要记着的是那批请假的）。
    const offs = duty.findAll('.wbh-offs li')
    expect(offs).toHaveLength(2)
    expect(offs[0].classes()).toContain('leave')
    expect(offs[0].text()).toContain('请假')
    expect(offs[0].text()).toContain('赵六')
    expect(offs[1].classes()).toContain('rest')
    expect(offs[1].text()).toContain('孙平')
    expect(wrapper.get('.wbh-duty').attributes('href')).toBe('/workbench/hr/scheduling')
    // 员工那一档的东西一个都不在。
    expect(wrapper.find('.wbh-me').exists()).toBe(false)
  })

  it('今天没人不在岗：休假那两行整块不出现（不留一行空的「休 0 人」）', async () => {
    const { wrapper } = await mountHome({
      identity: 'super',
      table: managerData({ '/api/scheduling/day': { ...DAY, off_count: 0, off_people: [] } }),
    })

    expect(wrapper.find('.wbh-offs').exists()).toBe(false)
    expect(wrapper.get('.wbh-duty').text()).toContain('今天谁上班')
  })

  it('全员休的那天：不写「今天还没排班」，把休假名单摊出来', async () => {
    const { wrapper } = await mountHome({
      identity: 'super',
      table: managerData({
        '/api/scheduling/day': {
          business_date: '2026-10-05',
          total: 0,
          groups: [],
          off_count: 2,
          off_people: DAY.off_people,
        },
      }),
    })

    const duty = wrapper.get('.wbh-duty')
    expect(duty.text()).toContain('0 人上班')
    expect(duty.text()).not.toContain('今天还没排班')
    expect(duty.get('.wbh-offs').text()).toContain('赵六')
    expect(duty.get('.wbh-offs').text()).toContain('孙平')
  })

  it('四个数字各自渲染，各点进对应专页', async () => {
    const { wrapper } = await mountHome({
      identity: 'super',
      table: managerData({
        '/api/scheduling/inbox': {
          requests: [{ id: 1, kind: 'leave' }, { id: 2, kind: 'swap' }],
        },
        '/api/hygiene/admin/daily-queue': {
          items: [{ status: '待验收' }, { status: '待验收' }],
          health_cert_due: { count: 3, items: [] },
        },
        '/api/hygiene/admin/fix': {
          items: [
            { id: 1, status: '待回拍', deadline: '2020-01-01T00:00:00+08:00' },
            { id: 2, status: '待回拍', deadline: '2999-01-01T00:00:00+08:00' },
          ],
        },
      }),
    })

    const cells = wrapper.findAll('.wbh-cell')
    expect(cells).toHaveLength(3)
    // 四张里三张非 0、一张 0：卡片区收窄（is-lean），桌面 1440 上把空间让给真需要的卡。
    expect(wrapper.get('.wbh-kpis').classes()).toContain('is-lean')
    expect(cells.map((cell) => cell.attributes('href'))).toEqual([
      '/workbench/hr/scheduling/inbox', '/workbench/floor/daily', '/workbench/floor/fix',
    ])
    // 待批请假只数请假（换班那条还在等对方点头，店长这儿看不到）。
    expect(wrapper.get('.wbh-cell.leaves .wbh-num').text()).toBe('1')
    expect(wrapper.get('.wbh-cell.reviews .wbh-num').text()).toBe('2')
    // 逾期整改只数过了截止时间、还等着回拍的那张。
    expect(wrapper.get('.wbh-cell.fixes .wbh-num').text()).toBe('1')
    // 人事提醒是 0：不占第四张大卡，收进小字条（链接还在）。
    expect(wrapper.find('.wbh-cell.reminders').exists()).toBe(false)
    expect(wrapper.get('.wbh-kpi-zeros').get('a[href="/workbench/hr/employees/reminders"]').exists()).toBe(true)
  })

  it('健康证到期不再占首页一格：它的数字并进人事提醒（2026-10-08 用户裁定）', async () => {
    const { wrapper } = await mountHome({
      identity: 'super',
      table: managerData({
        '/api/hygiene/admin/daily-queue': {
          date: '2026-10-05',
          is_today: true,
          items: [],
          // 这条接口仍然带健康证那一块，但首页已经不看它了 —— 数字走 hr-reminders。
          health_cert_due: { count: 2, items: [{ id: 5, name: '孙平', expires_on: '2026-09-01', state: 'expired' }] },
        },
      }),
    })

    expect(wrapper.find('.wbh-cell.certs').exists()).toBe(false)
    // 人事提醒是 0：不占卡，收进小字条，链接还在。
    expect(wrapper.find('.wbh-cell.reminders').exists()).toBe(false)
    expect(wrapper.get('.wbh-kpi-zeros').find('a[href="/workbench/hr/employees/reminders"]').exists()).toBe(true)
    // 首页只摊数字：敏感字段（底薪 / 身份证号）哪里都不出现。
    expect(wrapper.text()).not.toContain('底薪')
    expect(wrapper.text()).not.toContain('身份证号')
  })

  it('hr-reminders 读不出来时那一格给「—」，不是 0（少一块也不给半截数）', async () => {
    const { wrapper } = await mountHome({
      identity: 'super',
      table: managerData({ '/api/hygiene/admin/hr-reminders': 'fail' }),
    })
    expect(wrapper.get('.wbh-cell.reminders .wbh-num').text()).toBe('—')

    // 只回一半（缺 birthdays）：相加会得到一个偏小的数，比画「—」更误导。
    const partial = await mountHome({
      identity: 'super',
      table: managerData({
        '/api/hygiene/admin/hr-reminders': { seniority: { count: 2, items: [] } },
      }),
    })
    expect(partial.wrapper.get('.wbh-cell.reminders .wbh-num').text()).toBe('—')
  })

  it('人事提醒那一格：数字是三块相加，点进人事提醒页', async () => {
    const { wrapper } = await mountHome({
      identity: 'super',
      table: managerData({
        '/api/hygiene/admin/hr-reminders': {
          seniority: { count: 2, items: [] },
          birthdays: { count: 1, items: [] },
          // 健康证到期（2026-10-08 从首页单独一格并进来）：它算进这个数字。
          certs: { count: 1, items: [] },
          // 档案待补的人数**不进这一格** —— 那不是一件要办的事，是档案缺项。
          incomplete: { count: 7, items: [] },
        },
      }),
    })

    const cell = wrapper.get('.wbh-cell.reminders')
    expect(cell.get('.wbh-num').text()).toBe('4')
    expect(cell.attributes('href')).toBe('/workbench/hr/employees/reminders')
  })

  it('数字为 0 时收成一条小字（不再各占一张大卡），仍是稳稳的 0', async () => {
    const { wrapper } = await mountHome({ identity: 'super', table: managerData() })

    // 四张读数全 0：一张大卡都不占，收成一条小字；不是空白、也没把 0 写成「—」。
    expect(wrapper.findAll('.wbh-kpi')).toHaveLength(0)
    const zeros = wrapper.get('.wbh-kpi-zeros')
    expect(zeros.text()).toContain('其余 0：')
    for (const label of ['待批请假 0', '待验收 0', '逾期整改 0', '人事提醒 0']) {
      expect(zeros.text()).toContain(label)
    }
    expect(wrapper.get('.wbh-duty').text()).toContain('今天还没排班')
    // 0 也照旧点得进去（门口的意义就是「去看那一页」）。
    expect(zeros.get('a[href="/workbench/hr/scheduling/inbox"]').exists()).toBe(true)
  })

  it('某一块读不出来时那一格给「—」，别的格子照常显示', async () => {
    const { wrapper } = await mountHome({
      identity: 'super',
      table: managerData({
        '/api/hygiene/admin/daily-queue': 'fail',
        '/api/scheduling/inbox': { requests: [{ id: 1, kind: 'leave' }] },
      }),
    })

    expect(wrapper.get('.wbh-cell.leaves .wbh-num').text()).toBe('1')
    expect(wrapper.get('.wbh-cell.reviews .wbh-num').text()).toBe('—')
    // 确定的 0 不占卡，读不出来的「—」仍占卡：两种状态不能混成一种处理。
    expect(wrapper.find('.wbh-cell.fixes').exists()).toBe(false)
    expect(wrapper.get('.wbh-kpi-zeros').text()).toContain('逾期整改 0')
    expect(wrapper.get('.wbh-kpis').classes()).toContain('is-lean')
  })

  it('首页不发任何写请求、也不打员工端那些接口', async () => {
    const { fetchMock } = await mountHome({
      identity: 'super',
      table: managerData({ '/api/scheduling/day': DAY }),
    })

    for (const [, init] of fetchMock.mock.calls) {
      const method = (init && init.method) || 'GET'
      expect(method).toBe('GET')
    }
    const paths = requestedPaths(fetchMock)
    expect(paths).toContain('/api/scheduling/day')
    expect(paths).toContain('/api/scheduling/inbox')
    expect(paths).toContain('/api/hygiene/admin/daily-queue')
    expect(paths).toContain('/api/hygiene/admin/fix')
    expect(paths).toContain('/api/hygiene/admin/hr-reminders')
    for (const path of paths) {
      expect(path.startsWith('/api/hygiene/staff/')).toBe(false)
      expect(path.startsWith('/api/scheduling/me')).toBe(false)
      // 首页上不能出现验收 / 批准这类动作端点。
      expect(path).not.toMatch(/\/accept|\/reject|\/approve|\/submit/)
    }
    // 今天谁上班问的是**服务端那个营业日**（不是手机上的今天）：营业日从
    // `daily-queue` 那条响应拿（它不带日期时回的就是营业日），再拿它去问排班。
    const dayCall = fetchMock.mock.calls.find(([url]) => String(url).includes('/api/scheduling/day'))
    expect(String(dayCall[0])).toContain('date=2026-10-05')
    const queueCall = fetchMock.mock.calls.find(([url]) => String(url).includes('/api/hygiene/admin/daily-queue'))
    expect(String(queueCall[0])).not.toContain('date=')
  })
})

describe('工作台首页 · 员工视角', () => {
  it('我的班次与工作区用自己的接口，点进「整月」页那张卡（2026-10-30 用户裁定）', async () => {
    const { wrapper } = await mountHome({ identity: 'staff', table: staffData() })

    const me = wrapper.get('.wbh-me')
    expect(me.text()).toContain('白班')
    expect(me.text()).toContain('后厨')
    expect(me.attributes('href')).toBe('/workbench/staff/month')
    // 店长那三个数字与今天谁上班都不在。
    expect(wrapper.find('.wbh-duty').exists()).toBe(false)
    expect(wrapper.findAll('.wbh-cell.leaves')).toHaveLength(0)
  })

  it('我的班卡下面四个入口：请假 / 换班 / 加班 / 损耗（2026-10-29 用户裁定加上加班与损耗）', async () => {
    // 请假与换班都落在「今天」页（`?act=&date=`），发起表单只有月历那一天那一处；
    // 加班登记与损耗登记本来就在各自那一页，直接过去。
    const { wrapper } = await mountHome({ identity: 'staff', table: staffData() })

    const acts = wrapper.findAll('.wbh-me-act')
    expect(acts.map((a) => a.text())).toEqual(['请假', '换班', '加班', '损耗'])
    const [leave, swap, overtime, wastage] = acts.map((a) => a.attributes('href'))
    expect(leave).toBe('/workbench/staff/today?act=leave&date=2026-10-05')
    expect(swap).toBe('/workbench/staff/today?act=swap&date=2026-10-05')
    expect(overtime).toBe('/workbench/staff/overtime')
    expect(wastage).toBe('/workbench/staff/loss')
  })

  it('我的待办条数是自己那三块的和，点进「卫生待办」', async () => {
    const { wrapper } = await mountHome({
      identity: 'staff',
      table: staffData({
        '/api/hygiene/staff/daily-work': { items: [{ status: '待拍' }, { status: '已通过' }] },
        '/api/hygiene/staff/deep-clean': { items: [{ status: '待回拍' }] },
        '/api/hygiene/staff/fix': { items: [{ id: 9, status: '待回拍' }] },
      }),
    })

    expect(wrapper.get('.wbh-cell.myItems .wbh-num').text()).toBe('3')
    expect(wrapper.get('.wbh-cell.myItems').attributes('href')).toBe('/workbench/staff/clean')
  })

  it('等我回应的换班算一条待办，点进「今天」页处理', async () => {
    const { wrapper } = await mountHome({
      identity: 'staff',
      table: staffData({ '/api/scheduling/me/requests': { requests: [], incoming: [{ id: 7 }] } }),
    })

    const cell = wrapper.get('.wbh-cell.myRequests')
    expect(cell.get('.wbh-num').text()).toBe('1')
    expect(cell.attributes('href')).toBe('/workbench/staff/today')
    // 同一行另一张卡是 0：它不占位置，收进下面那条小字里。
    expect(wrapper.find('.wbh-cell.myItems').exists()).toBe(false)
    expect(wrapper.get('.wbh-zero-strip').text()).toContain('我的待办 0')
  })

  it('没班 / 数据为空时给一句人话，不是空白', async () => {
    const { wrapper } = await mountHome({
      identity: 'staff',
      table: staffData({
        '/api/scheduling/me': {
          employee: { id: 1, name: '张三' },
          today: '2026-10-05',
          days: [{ business_date: '2026-10-05', is_today: true, scheduled: true, shift_id: null }],
        },
      }),
    })

    expect(wrapper.get('.wbh-me').text()).toContain('休')
    expect(wrapper.get('.wbh-zero-strip').text()).toContain('我的待办 0')
  })

  it('今天的活那一块在首页上：日常进度、仪容仪表与两颗入口（2026-10-14 用户裁定）', async () => {
    // 这一块原来只在「我的今天」页（`/workbench/staff/today`）上；用户裁定把它搬到工作台首页，
    // 因为**员工端的默认首页就是「今天」**（`STAFF_ENTRY_PATH`）—— 一进来先看班、再看今天
    // 要交什么。搬走之后原页不再渲染它，两块内容一处一份。
    const { wrapper, fetchMock } = await mountHome({ identity: 'staff', table: staffData() })

    expect(wrapper.text()).toContain('今天没有要交的日常检查。')
    expect(wrapper.text()).toContain('仪容仪表：今天还没拍')
    expect(wrapper.text()).toContain('工作卫生 ›')

    // 它读的是员工自己那三条门（读谁由 cookie 定），管理端那侧一条都不打。
    const paths = requestedPaths(fetchMock)
    expect(paths).toContain('/api/hygiene/staff/me')
    expect(paths).toContain('/api/hygiene/staff/daily-work')
    expect(paths).toContain('/api/hygiene/staff/attire')
    expect(paths.filter((p) => p.startsWith('/api/hygiene/admin'))).toEqual([])
  })

  it('店长视角没有这一块（同一页两套互斥的视角）', async () => {
    const { wrapper, fetchMock } = await mountHome({ identity: 'super', table: managerData() })

    expect(wrapper.text()).not.toContain('工作卫生 ›')
    expect(wrapper.text()).not.toContain('仪容仪表：')
    // 也不替员工打那三条：店长这一档连请求都不该发出去。
    expect(requestedPaths(fetchMock).filter((p) => p.startsWith('/api/hygiene/staff'))).toEqual([])
  })
})

describe('工作台首页 · 灯的亮灭跟着数字走（2026-11-09 走查）', () => {
  it('四个读数为 0 时一张大卡都不占：第一屏不该每天先报一次警', async () => {
    const { wrapper } = await mountHome({ identity: 'super', table: managerData() })

    // 0 值不占卡、也没有灯：报一次警的前提是「真有事」。
    expect(wrapper.findAll('.wbh-kpi')).toHaveLength(0)
    const zeros = wrapper.get('.wbh-kpi-zeros')
    expect(zeros.text()).toContain('人事提醒 0')
    expect(zeros.findAll('.is-warn')).toHaveLength(0)
    expect(zeros.findAll('.is-bad')).toHaveLength(0)
  })

  it('有数字时才亮：待批 1 件是黄灯，逾期整改 1 件是红灯', async () => {
    const { wrapper } = await mountHome({
      identity: 'super',
      table: managerData({
        '/api/scheduling/inbox': { today: '2026-10-05', requests: [{ id: 1, kind: 'leave' }] },
        '/api/hygiene/admin/fix': {
          items: [{ id: 2, status: '待回拍', deadline: '2026-10-01T00:00:00+08:00' }],
        },
      }),
    })

    expect(wrapper.get('.wbh-cell.leaves').classes()).toContain('is-warn')
    expect(wrapper.get('.wbh-cell.leaves .wbh-led').classes()).toContain('warn')
    expect(wrapper.get('.wbh-cell.fixes').classes()).toContain('is-bad')
    expect(wrapper.get('.wbh-cell.fixes .wbh-led').classes()).toContain('bad')
  })

  it('员工读数卡为 0 时：不占卡、也不亮灯', async () => {
    const { wrapper } = await mountHome({ identity: 'staff', table: staffData() })

    expect(wrapper.find('.wbh-cell.myItems').exists()).toBe(false)
    expect(wrapper.find('.wbh-cell.myRequests').exists()).toBe(false)
    expect(wrapper.find('.wbh-cell.myTasks').exists()).toBe(false)
    const zeros = wrapper.get('.wbh-zero-strip')
    expect(zeros.text()).toContain('任务 0')
    expect(zeros.text()).toContain('我的待办 0')
    expect(zeros.text()).toContain('等我回应 0')
    expect(zeros.findAll('.is-warn')).toHaveLength(0)
  })
})

describe('工作台首页 · 店长（员工会话 + schedule）的「店里的事」', () => {
  const teamTable = () =>
    staffData({
      '/api/scheduling/inbox': {
        today: '2026-10-05',
        requests: [
          { id: 11, kind: 'leave', is_own: false },
          { id: 12, kind: 'leave', is_own: true },
        ],
      },
      '/api/scheduling/day': DAY,
      '/api/prep-plan/summary': { remaining: 70, stations: [] },
    })

  it('渲染待批请假 / 今天上班 / 备货还差，各点进对应页', async () => {
    const { wrapper } = await mountHome({
      identity: 'staff',
      staffCaps: ['schedule'],
      table: teamTable(),
    })

    const team = wrapper.get('.wbh-team')
    expect(team.text()).toContain('店里的事')
    const cells = team.findAll('.wbh-team-cell')
    expect(cells).toHaveLength(3)
    expect(cells[0].get('.wbh-num').text()).toBe('1') // 自己提的那条不算待批
    expect(cells[1].get('.wbh-num').text()).toBe('3')
    expect(cells[2].get('.wbh-num').text()).toBe('70')
    // 语义在数字前：先说「还差」，再放数字，63/63 就不会被读成完成度。
    const prepLine = cells[2].get('.wbh-prep-line').text()
    expect(prepLine.startsWith('还差')).toBe(true)
    expect(prepLine.endsWith('项')).toBe(true)
    expect(prepLine.indexOf('70')).toBeGreaterThan(prepLine.indexOf('还差'))
    expect(cells[2].get('.wbh-team-lab').text()).toBe('备货计划 ›')
    // 眉标只说这条里有哪些能力，不再写「管理员」：顶部徽标才是身份（超级管理员 / 员工）。
    const hint = wrapper.get('.wbh-hint').text()
    expect(hint).toBe('排班')
    expect(hint).not.toContain('管理员')
    expect(cells[0].attributes('href')).toBe('/workbench/hr/scheduling/inbox')
    expect(cells[1].attributes('href')).toBe('/workbench/hr/scheduling')
    expect(cells[2].attributes('href')).toBe('/workbench/kitchen/prep-plan')
    // 员工自己的那几块照旧还在。
    expect(wrapper.text()).toContain('我的班')
  })

  it('普通店员不渲染、也不打那三个接口', async () => {
    const { wrapper, fetchMock } = await mountHome({ identity: 'staff', table: staffData() })

    expect(wrapper.find('.wbh-team').exists()).toBe(false)
    const paths = requestedPaths(fetchMock)
    expect(paths).not.toContain('/api/scheduling/inbox')
    expect(paths).not.toContain('/api/scheduling/day')
    expect(paths).not.toContain('/api/prep-plan/summary')
  })
})

describe('工作台首页 · 管理员（员工会话 + 卫生复核能力）的卫生汇总（2026-11-10 用户裁定）', () => {
  const hygieneTable = () => staffData({
    // `review=1` 的响应：items 是今天待验收，pending_past 是更早营业日还挂着的旧账。
    '/api/hygiene/staff/daily-work': {
      items: [{ item_id: 1, status: '待验收' }],
      pending_past: [{ item_id: 2, status: '待验收' }, { item_id: 3, status: '待验收' }],
    },
    '/api/hygiene/staff/boards': {
      week_start: '2026-10-05T00:00:00+08:00',
      week_end: '2026-10-12T00:00:00+08:00',
      people: [{ employee_id: 9, name: '张织纷', 实拍: 4, 驳回: 2 }, { employee_id: 10, name: '李四', 驳回: 1 }],
    },
  })

  const teamTable = () => ({
    ...hygieneTable(),
    '/api/scheduling/inbox': { today: '2026-10-05', requests: [{ id: 11, kind: 'leave', is_own: false }] },
    '/api/scheduling/day': DAY,
    '/api/prep-plan/summary': { remaining: 70, stations: [] },
  })

  it('排班 + 卫生都有：三格下面多一行小条，数字与去向都对', async () => {
    const { wrapper, fetchMock } = await mountHome({
      identity: 'staff',
      staffCaps: ['schedule', 'daily_review'],
      table: teamTable(),
    })

    const row = wrapper.get('.wbh-team-row')
    expect(row.text()).toContain('待我复核 3 项')
    expect(row.text()).toContain('本周被驳回 3 次')
    expect(row.text()).toContain('卫生复核')
    expect(row.attributes('href')).toBe('/workbench/staff/clean')
    expect(row.get('.wbh-led').classes()).toContain('warn')
    // 排班三格照旧。
    expect(wrapper.findAll('.wbh-team-cell')).toHaveLength(3)
    // 走的是员工端只读接口：管理端卫生那几条一条都不打。
    const paths = requestedPaths(fetchMock)
    const reviewCall = fetchMock.mock.calls.find(([url]) => String(url).includes('/api/hygiene/staff/daily-work?review=1'))
    expect(reviewCall, '没有 review=1 的待复核请求').toBeTruthy()
    expect(paths).toContain('/api/hygiene/staff/boards')
    expect(paths.filter((p) => p.startsWith('/api/hygiene/admin'))).toEqual([])
  })

  it('只有卫生能力（没有 schedule）：不渲染排班三格，只渲染卫生小条', async () => {
    const { wrapper, fetchMock } = await mountHome({
      identity: 'staff',
      staffCaps: ['fix'],
      table: hygieneTable(),
    })

    expect(wrapper.findAll('.wbh-team-cell')).toHaveLength(0)
    expect(wrapper.get('.wbh-team-row').text()).toContain('待我复核 3 项')
    const paths = requestedPaths(fetchMock)
    expect(paths).not.toContain('/api/scheduling/inbox')
    expect(paths).not.toContain('/api/scheduling/day')
    expect(paths).not.toContain('/api/prep-plan/summary')
  })

  it('普通员工（没有任何能力档）看不到、也不请求卫生汇总', async () => {
    const { wrapper, fetchMock } = await mountHome({ identity: 'staff', table: staffData() })

    expect(wrapper.find('.wbh-team').exists()).toBe(false)
    expect(wrapper.find('.wbh-team-row').exists()).toBe(false)
    const paths = requestedPaths(fetchMock)
    expect(paths).not.toContain('/api/hygiene/staff/boards')
    expect(fetchMock.mock.calls.some(([url]) => String(url).includes('review=1'))).toBe(false)
  })

  it('卫生两块读不出来：小条给「—」，首页照常 ready、不阻塞', async () => {
    const { wrapper } = await mountHome({
      identity: 'staff',
      staffCaps: ['daily_review'],
      table: {
        ...staffData(),
        '/api/hygiene/staff/daily-work': 'fail',
        '/api/hygiene/staff/boards': 'fail',
      },
    })

    const row = wrapper.get('.wbh-team-row')
    expect(row.text()).toContain('待我复核 — 项')
    expect(row.text()).toContain('本周被驳回 — 次')
    expect(row.classes()).not.toContain('is-warn')
    expect(row.get('.wbh-led').classes()).toContain('off')
    // 首页其他块照常（员工自己的班还在）。
    expect(wrapper.text()).toContain('我的班')
  })

  it('0 值用中性灯：待复核与驳回都是 0 时不报警', async () => {
    const { wrapper } = await mountHome({
      identity: 'staff',
      staffCaps: ['deep_review'],
      table: staffData({
        '/api/hygiene/staff/daily-work': { items: [], pending_past: [] },
        '/api/hygiene/staff/boards': { week_start: '', week_end: '', people: [{ 驳回: 0 }] },
      }),
    })

    const row = wrapper.get('.wbh-team-row')
    expect(row.text()).toContain('待我复核 0 项')
    expect(row.text()).toContain('本周被驳回 0 次')
    expect(row.classes()).not.toContain('is-warn')
    expect(row.get('.wbh-led').classes()).toContain('off')
  })
})

describe('任务（2026-11-11 票 07）', () => {
  it('员工首页独立一张「任务」卡：待做数 + 落「我的任务」', async () => {
    const table = staffData({ '/api/tasks/mine': { counts: { todo: 3, review: 2 } } })
    const { wrapper } = await mountHome({ identity: 'staff', table, staffCaps: [] })
    const card = wrapper.get('.wbh-cell.myTasks')
    expect(card.attributes('href')).toBe('/workbench/staff/tasks')
    expect(card.get('.wbh-num').text()).toBe('3')
    // 没有任务管理能力：卡上不显示待验收数（避免点进去发现没那一段）。
    expect(card.get('.wbh-kf').text()).toBe('任务 ›')
  })

  it('有任务管理能力：卡上多一句待我验收数', async () => {
    const table = staffData({ '/api/tasks/mine': { counts: { todo: 3, review: 2 } } })
    const { wrapper } = await mountHome({ identity: 'staff', table, staffCaps: ['task'] })
    expect(wrapper.get('.wbh-cell.myTasks .wbh-kf').text()).toContain('待我验收 2 项')
  })

  it('任务数读不到画「—」，不是 0', async () => {
    const table = staffData()
    delete table['/api/tasks/mine']
    const { wrapper } = await mountHome({ identity: 'staff', table })
    expect(wrapper.get('.wbh-cell.myTasks .wbh-num').text()).toBe('—')
  })

  it('店长「等我处理」多一条待验收任务，点进任务页待验收段', async () => {
    const table = managerData({ '/api/tasks/board': { counts: { pending_review: 2 } } })
    const { wrapper } = await mountHome({ identity: 'super', table })
    const rows = wrapper.findAll('.wbh-todo')
    const taskRow = rows.find((row) => row.text().includes('待验收任务'))
    expect(taskRow).toBeTruthy()
    expect(taskRow.attributes('href')).toBe('/workbench/tasks?seg=pending')
    expect(taskRow.text()).toContain('2 件')
  })

  it('没有待验收任务就不占「等我处理」的位置', async () => {
    const { wrapper } = await mountHome({ identity: 'super', table: managerData() })
    expect(wrapper.findAll('.wbh-todo').some((row) => row.text().includes('待验收任务'))).toBe(false)
  })
})

// 2026-11-13 多角色走查改的三处（管理端空态 / 备货分母 / 员工档顺序）。
describe('工作台首页 · 2026-11-13 走查', () => {
  it('「等我处理」空了只交代这四类，不替人事提醒与备货下结论', async () => {
    const { wrapper } = await mountHome({
      identity: 'super',
      table: managerData({
        '/api/hygiene/admin/hr-reminders': {
          seniority: { count: 0, items: [] },
          birthdays: { count: 4, items: [] },
          certs: { count: 3, items: [] },
          incomplete: { count: 0, items: [] },
        },
      }),
    })

    const empty = wrapper.get('.wbh-todo-empty')
    // 旧文案「没有等你处理的事」是一句全局否定：同一屏上面还挂着 7 件人事提醒。
    expect(empty.text()).not.toContain('没有等你处理的事')
    expect(empty.text()).toContain('验收、整改、任务、请假都没有等你处理的')
    expect(empty.text()).toContain('人事提醒 7 件')
  })

  it('人事提醒是 0 时不多这一句（没有可指的格子）', async () => {
    const { wrapper } = await mountHome({ identity: 'super', table: managerData() })
    const empty = wrapper.get('.wbh-todo-empty')
    expect(empty.text()).toContain('都没有等你处理的')
    expect(empty.text()).not.toContain('人事提醒')
  })

  it('管理端备货写分母：70/70 与 58/70 是两种处境', async () => {
    const { wrapper } = await mountHome({
      identity: 'super',
      table: managerData({ '/api/prep-plan/summary': { total: 70, remaining: 58, stations: [] } }),
    })
    const hints = wrapper.findAll('.wbh-hint').map((node) => node.text())
    expect(hints.some((text) => text.includes('还差 58/70 项'))).toBe(true)
  })

  it('店长「店里的事」的备货格也写分母，且分母只作小字', async () => {
    const { wrapper } = await mountHome({
      identity: 'staff',
      staffCaps: ['schedule'],
      table: staffData({
        '/api/scheduling/inbox': { today: '2026-10-05', requests: [] },
        '/api/scheduling/day': DAY,
        '/api/prep-plan/summary': { total: 70, remaining: 58, stations: [] },
      }),
    })

    const cell = wrapper.findAll('.wbh-team-cell')[2]
    expect(cell.get('.wbh-num').text()).toBe('58/70')
    expect(cell.get('.wbh-den').text()).toBe('/70')
  })

  it('读不到总量时只写分子，不画一个假的分母', async () => {
    const { wrapper } = await mountHome({
      identity: 'staff',
      staffCaps: ['schedule'],
      table: staffData({
        '/api/scheduling/inbox': { today: '2026-10-05', requests: [] },
        '/api/scheduling/day': DAY,
        '/api/prep-plan/summary': { remaining: 58, stations: [] },
      }),
    })

    const cell = wrapper.findAll('.wbh-team-cell')[2]
    expect(cell.get('.wbh-num').text()).toBe('58')
    expect(cell.find('.wbh-den').exists()).toBe(false)
  })
})

describe('工作台首页 · 人事提醒副行（2026-11-13 走查）', () => {
  // 7 这个数字里混着生日与证件两件事：过期的证件是检查会罚的，副行必须把它点出来。
  // 数据形状见 `services/identity/accounts.py::list_hr_reminders` 的 certs（state=expired）。
  const reminders = (certs) => ({
    seniority: { count: 0, items: [] },
    birthdays: { count: 4, items: [] },
    certs,
    incomplete: { count: 1, items: [] },
  })

  it('有健康证过期时，副行写「过期几张 + 生日几人」', async () => {
    const { wrapper } = await mountHome({
      identity: 'super',
      table: managerData({
        '/api/hygiene/admin/hr-reminders': reminders({
          count: 3,
          items: [
            { name: '甲', state: 'expired', days_left: -316 },
            { name: '乙', state: 'expired', days_left: -149 },
            { name: '丙', state: 'expired', days_left: -61 },
          ],
        }),
      }),
    })

    const hints = wrapper.findAll('.wbh-kf').map((node) => node.text())
    expect(hints).toContain('健康证过期 3 · 生日 4')
    expect(wrapper.text()).not.toContain('工龄奖 · 生日 · 健康证')
  })

  it('没有过期证件时仍是原来那句口径', async () => {
    const { wrapper } = await mountHome({
      identity: 'super',
      table: managerData({
        '/api/hygiene/admin/hr-reminders': reminders({
          count: 1,
          items: [{ name: '甲', state: 'soon', days_left: 12 }],
        }),
      }),
    })

    const hints = wrapper.findAll('.wbh-kf').map((node) => node.text())
    expect(hints).toContain('工龄奖 · 生日 · 健康证')
  })
})
