// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import WecomPushView from '../WecomPushView.vue'

// 票 07 页面那一半的验收：发送记录 tab 的筛选控件、七列、失败行标识与分页。
//
// 断言的是**页面渲染出来的东西**与**页面发出去的请求**：下拉里有哪些选项、表头有哪几
// 列、翻页/改筛选时请求带什么参数。组件怎么组织这些数据可以改，这几条不能改。
//
// 内容类型下拉的来源是 `/meta` 的注册表（票 02 / ADR 0097）——「加一类内容只改后端」
// 这条约束在页面上就落成「选项不写死」。所以夹具里的 `/meta` 故意给出比渠道/订阅
// 数据里更多的一类内容：写死的实现会漏掉它。

const API_VERSION = 'v2'

/** 注册表（`/meta` 的 topics）：页面只认这一份，不自己维护名字表。 */
const REGISTRY_TOPICS = [
  { id: 'sales_report', name: '销售报表' },
  { id: 'unmapped_dish', name: '未映射菜品提醒' },
  { id: 'hygiene_reminder', name: '卫生提醒' },
]

function channel(id, name, overrides = {}) {
  return {
    id,
    name,
    enabled: true,
    notes: '',
    webhook_url_masked: `https://qyapi.weixin.qq.com/***${id}`,
    job_count: 0,
    last_sent_at: '',
    groups: [],
    topics: [],
    ...overrides,
  }
}

function topic(id, name, subscribed = []) {
  return {
    id,
    name,
    triggers: ['event'],
    contains_employee_photos: false,
    default_schedule_time: null,
    channels: subscribed.map((channelId) => ({ id: channelId, enabled: true })),
  }
}

function delivery(overrides = {}) {
  return {
    id: 11,
    created_at: '2026-10-05T21:30:12+08:00',
    finished_at: '2026-10-05T21:30:13+08:00',
    channel_id: 1,
    channel_name: '门店群',
    topic_id: 'sales_report',
    topic_name: '销售报表',
    status: 'sent',
    message_bytes: 512,
    attempts: 1,
    last_error: '',
    content_summary: '【销售报表】2026-10-05',
    // 票 03 新增的三样：哪条任务、任务名、怎么发出去的。
    schedule_id: 12,
    job_name: '每日销售报表',
    trigger: 'scheduled',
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

/** 记录每一次请求；`deliveriesFor` 让每一档夹具自己决定按什么筛选返回哪几行。 */
function probeFetch({
  channels = [], topics = [], groups = [], jobs = [], deliveriesFor = null,
} = {}) {
  const calls = []
  const fetchMock = vi.fn(async (url, options = {}) => {
    const path = String(url)
    calls.push({ path, method: options.method || 'GET', body: options.body })
    if (path.includes('/api/wecom-push/meta')) {
      return jsonResponse({
        success: true, api_version: API_VERSION, topics: REGISTRY_TOPICS, job_templates: [],
      })
    }
    if (path.includes('/api/wecom-push/subscriptions')) {
      return jsonResponse({ success: true, api_version: API_VERSION, channels, topics })
    }
    if (path.includes('/api/wecom-push/channel-groups')) {
      return jsonResponse({ success: true, groups })
    }
    if (path.includes('/api/wecom-push/webhooks')) {
      return jsonResponse({ success: true, webhooks: [], channels, topics, groups })
    }
    if (path.includes('/api/wecom-push/jobs')) return jsonResponse({ success: true, jobs })
    if (path.includes('/api/wecom-push/logs')) {
      if (deliveriesFor) return jsonResponse(deliveriesFor(new URL(path, 'http://x').searchParams))
      return jsonResponse({
        success: true, rows: [], total: 0, page: 1, page_size: 50, pages: 0, logs: [],
      })
    }
    if (path.includes('/api/stations')) return jsonResponse([])
    return jsonResponse({}, 404)
  })
  fetchMock.calls = calls
  return fetchMock
}

async function mountView(options) {
  const fetchMock = probeFetch(options)
  vi.stubGlobal('fetch', fetchMock)
  const pinia = createPinia()
  setActivePinia(pinia)
  const wrapper = mount(WecomPushView, { global: { plugins: [pinia] } })
  await flushPromises()
  await flushPromises()
  return { wrapper, fetchMock }
}

async function openTab(wrapper, name) {
  const tab = wrapper.findAll('.view-tab').find((node) => node.text() === name)
  expect(tab, `tab「${name}」不在页面上`).toBeTruthy()
  await tab.trigger('click')
  await flushPromises()
}

/** 筛选下拉的触发器（按程序化名称找，U10 给自绘下拉的名称）。 */
function filterTrigger(wrapper, label) {
  return wrapper.find(`.luyun-select-trigger[aria-label="${label}"]`)
}

/** 打开一个筛选下拉，返回它浮层里的 role=option 节点。 */
async function openFilterOptions(wrapper, label) {
  const trigger = filterTrigger(wrapper, label)
  expect(trigger.exists(), `筛选下拉「${label}」不在页面上`).toBe(true)
  if (trigger.attributes('aria-expanded') !== 'true') await trigger.trigger('click')
  const menuId = trigger.attributes('aria-controls')
  return wrapper.findAll(`#${menuId} [role="option"]`)
}

/** 按选项 value 选中（等价原来原生 select 的 setValue）。 */
async function pickFilter(wrapper, label, value) {
  const option = (await openFilterOptions(wrapper, label))
    .find((node) => node.attributes('data-value') === String(value))
  expect(option, `筛选下拉「${label}」里没有 value=${value} 的选项`).toBeTruthy()
  await option.trigger('click')
  await flushPromises()
}

/** 发送记录那张表：按表头文字找，免得被订阅矩阵的表格抢了。 */
function deliveryTable(wrapper) {
  return wrapper.findAll('table.data-table').find((table) =>
    table.findAll('thead th').map((cell) => cell.text()).includes('尝试次数'))
}

function lastLogsCall(fetchMock) {
  return [...fetchMock.calls].reverse().find((call) => call.path.includes('/api/wecom-push/logs'))
}

beforeEach(() => {
  vi.unstubAllGlobals()
})

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('发送记录 tab 的列表', () => {
  it('每行显示时间 / 目标渠道 / 内容类型 / 任务 / 状态 / 字节数 / 尝试次数 / 最后一次错误', async () => {
    const { wrapper } = await mountView({
      channels: [channel(1, '门店群')],
      topics: [topic('sales_report', '销售报表', [1])],
      deliveriesFor: () => ({
        success: true,
        rows: [delivery({
          status: 'failed', attempts: 4, message_bytes: 118,
          last_error: '第 1/1 条发送失败：invalid webhook url',
        })],
        total: 1, page: 1, page_size: 50, pages: 1,
      }),
    })

    await openTab(wrapper, '发送记录')

    const table = deliveryTable(wrapper)
    expect(table, '找不到发送记录表').toBeTruthy()
    expect(table.findAll('thead th').map((cell) => cell.text())).toEqual([
      '时间', '目标渠道', '内容类型', '任务', '状态', '字节数', '尝试次数', '最后一次错误',
    ])
    const cells = table.findAll('tbody tr')[0].findAll('td').map((cell) => cell.text())
    // 已完成的行显示**完成时间**：入队时间与「到底发出去没有」不是一回事
    expect(cells[0]).toContain('2026-10-05 21:30:13')
    expect(cells[1]).toBe('门店群')
    // 第 3 列是「类型名 + 正文首行」：同一个内容类型可以有好几封不同的信（「请假申请」
    // 与「请假已批」都挂在 `leave_request` 上），只写类型名就全长得一样。
    expect(cells[2]).toContain('销售报表')
    expect(cells[2]).toContain('【销售报表】2026-10-05')
    // 第 4 列（票 03）：哪条任务 + 怎么发出去的
    expect(cells[3]).toContain('每日销售报表')
    expect(cells[3]).toContain('定时')
    expect(cells[4]).toContain('失败')
    expect(cells[5]).toBe('118')
    expect(cells[6]).toBe('4')
    // 第 8 列是**人话版**摘要（U16）：`invalid webhook url` 这种企微原文翻成中文，
    // 原文一个字不丢、进「详情」（见下面「最后一次错误」那一组用例）。
    expect(cells[7]).toContain('webhook 地址无效')
  })

  it('还没完成的行显示入队时间并标注「未完成」，不会被读成已发送', async () => {
    const { wrapper } = await mountView({
      channels: [channel(1, '门店群')],
      topics: [topic('sales_report', '销售报表', [1])],
      deliveriesFor: () => ({
        success: true,
        rows: [delivery({ status: 'pending', finished_at: '', attempts: 0 })],
        total: 1, page: 1, page_size: 50, pages: 1,
      }),
    })

    await openTab(wrapper, '发送记录')

    const row = deliveryTable(wrapper).findAll('tbody tr')[0]
    expect(row.text()).toContain('2026-10-05 21:30:12')
    expect(row.text()).toContain('未完成')
    expect(row.text()).toContain('待发')
  })

  it('失败行整行有明显标识，成功行没有', async () => {
    const { wrapper } = await mountView({
      channels: [channel(1, '门店群')],
      topics: [topic('sales_report', '销售报表', [1])],
      deliveriesFor: () => ({
        success: true,
        rows: [
          delivery({ id: 2, status: 'failed', last_error: 'boom', attempts: 4 }),
          delivery({ id: 1, status: 'sent' }),
        ],
        total: 2, page: 1, page_size: 50, pages: 1,
      }),
    })

    await openTab(wrapper, '发送记录')

    const rows = deliveryTable(wrapper).findAll('tbody tr')
    expect(rows[0].classes()).toContain('wp-delivery-failed')
    expect(rows[1].classes()).not.toContain('wp-delivery-failed')
    // 「还没发出去」的行也要看得出来：待发不是已发
    expect(rows[1].text()).toContain('已发')
  })
})

describe('发送记录 tab 的筛选', () => {
  const CHANNELS = [channel(1, '门店群'), channel(2, '日报群')]

  it('内容类型下拉来自 /meta 的注册表，不写死', async () => {
    const { wrapper } = await mountView({
      channels: CHANNELS,
      topics: [topic('sales_report', '销售报表', [1])],
    })

    await openTab(wrapper, '发送记录')

    const labels = (await openFilterOptions(wrapper, '按内容类型筛选'))
      .map((option) => option.text())
    expect(labels[0]).toBe('全部内容类型')
    expect(labels).toContain('卫生提醒')
    for (const registered of REGISTRY_TOPICS) {
      expect(labels).toContain(registered.name)
    }
  })

  it('状态下拉给出全部五种出站状态', async () => {
    const { wrapper } = await mountView({ channels: CHANNELS, topics: [] })
    await openTab(wrapper, '发送记录')

    const labels = (await openFilterOptions(wrapper, '按状态筛选'))
      .map((option) => option.text())
    for (const label of ['待发', '发送中', '已发', '失败', '已跳过']) {
      expect(labels).toContain(label)
    }
  })

  it('选好筛选点「筛选」：请求带上三项参数，页码回到 1', async () => {
    const { wrapper, fetchMock } = await mountView({
      channels: CHANNELS,
      topics: [],
      deliveriesFor: () => ({
        success: true, rows: [delivery()], total: 1, page: 1, page_size: 50, pages: 1,
      }),
    })
    await openTab(wrapper, '发送记录')
    await pickFilter(wrapper, '按内容类型筛选', 'hygiene_reminder')
    await pickFilter(wrapper, '按目标渠道筛选', 2)
    await pickFilter(wrapper, '按状态筛选', 'failed')

    const apply = wrapper.findAll('button').find((node) => node.text() === '筛选')
    await apply.trigger('click')
    await flushPromises()

    const call = lastLogsCall(fetchMock)
    const query = new URL(call.path, 'http://x').searchParams
    expect(query.get('topic_id')).toBe('hygiene_reminder')
    expect(query.get('channel_id')).toBe('2')
    expect(query.get('status')).toBe('failed')
    expect(query.get('page')).toBe('1')
  })

  it('筛不到记录时说清是筛选的结果，而不是「暂无发送记录」', async () => {
    const { wrapper } = await mountView({
      channels: CHANNELS,
      topics: [],
      deliveriesFor: () => ({
        success: true, rows: [], total: 0, page: 1, page_size: 50, pages: 0,
      }),
    })
    await openTab(wrapper, '发送记录')
    await pickFilter(wrapper, '按状态筛选', 'failed')

    const apply = wrapper.findAll('button').find((node) => node.text() === '筛选')
    await apply.trigger('click')
    await flushPromises()

    const table = deliveryTable(wrapper)
    expect(table.text()).toContain('没有符合条件的记录')
    // 记录本身为空与筛完为空是两件事：第一页那一次老实的空表仍然说「暂无」
    const first = probeFetch({ channels: CHANNELS, topics: [] })
    vi.stubGlobal('fetch', first)
    const pinia = createPinia()
    setActivePinia(pinia)
    const second = mount(WecomPushView, { global: { plugins: [pinia] } })
    await flushPromises()
    await flushPromises()
    await openTab(second, '发送记录')
    expect(deliveryTable(second).text()).toContain('暂无发送记录')
  })
})

// 票 03：发送记录要回答「这是哪条任务发的」—— 定时任务的「立即发送」与到点投递在
// 这张表里长得一模一样，失败之后要能回到那条任务去处理。
describe('发送记录的任务列（票 03）', () => {
  const JOB = {
    id: 12,
    name: '每日销售报表',
    topic_id: 'sales_report',
    params: { schedule_time: '21:30', date_range_mode: 'today', station: '' },
    schedule_time: '21:30',
    enabled: true,
    notes: '',
  }

  function taskCell(wrapper) {
    return deliveryTable(wrapper).findAll('tbody tr')[0].findAll('td')[3]
  }

  it('定时投递显示任务名与发起方式', async () => {
    const { wrapper } = await mountView({
      channels: [channel(1, '门店群')],
      topics: [topic('sales_report', '销售报表', [1])],
      deliveriesFor: () => ({
        success: true, rows: [delivery()], total: 1, page: 1, page_size: 50, pages: 1,
      }),
    })
    await openTab(wrapper, '发送记录')

    const cell = taskCell(wrapper)
    expect(cell.text()).toContain('每日销售报表')
    expect(cell.text()).toContain('定时')
  })

  it('任务被删之后历史记录仍显示编号，不空白', async () => {
    const { wrapper } = await mountView({
      channels: [channel(1, '门店群')],
      topics: [topic('sales_report', '销售报表', [1])],
      deliveriesFor: () => ({
        success: true,
        rows: [delivery({ schedule_id: 12, job_name: '', trigger: 'scheduled' })],
        total: 1, page: 1, page_size: 50, pages: 1,
      }),
    })
    await openTab(wrapper, '发送记录')

    const cell = taskCell(wrapper)
    expect(cell.text()).toContain('任务 #12')
    expect(cell.text()).toContain('已删除')
  })

  it('没有任务的行按发起方式说清楚，不留白', async () => {
    const { wrapper } = await mountView({
      channels: [channel(1, '门店群')],
      topics: [topic('sales_report', '销售报表', [1])],
      deliveriesFor: () => ({
        success: true,
        rows: [
          delivery({ id: 3, schedule_id: null, job_name: '', trigger: 'legacy' }),
          delivery({ id: 2, schedule_id: null, job_name: '', trigger: 'event' }),
        ],
        total: 2, page: 1, page_size: 50, pages: 1,
      }),
    })
    await openTab(wrapper, '发送记录')

    const cells = deliveryTable(wrapper).findAll('tbody tr')
      .map((row) => row.findAll('td')[3].text())
    expect(cells[0]).toContain('历史记录')
    expect(cells[1]).toContain('事件触发')
  })

  it('失败行的「去这条任务」切到定时任务并打开它', async () => {
    const { wrapper } = await mountView({
      channels: [channel(1, '门店群')],
      topics: [topic('sales_report', '销售报表', [1])],
      jobs: [JOB],
      deliveriesFor: () => ({
        success: true,
        rows: [delivery({ status: 'failed', attempts: 4, last_error: 'boom' })],
        total: 1, page: 1, page_size: 50, pages: 1,
      }),
    })
    await openTab(wrapper, '发送记录')

    const go = wrapper.findAll('button').find((node) => node.text() === '去这条任务')
    expect(go, '失败行没有「去这条任务」').toBeTruthy()
    await go.trigger('click')
    await flushPromises()

    expect(wrapper.find('.view-tab.active').text()).toBe('定时任务')
    expect(wrapper.find('#wp-job-name').element.value).toBe('每日销售报表')
  })

  it('任务已经删掉时只说一声，不跳到空表单', async () => {
    const { wrapper } = await mountView({
      channels: [channel(1, '门店群')],
      topics: [topic('sales_report', '销售报表', [1])],
      jobs: [],
      deliveriesFor: () => ({
        success: true,
        rows: [delivery({ status: 'failed', attempts: 4, last_error: 'boom' })],
        total: 1, page: 1, page_size: 50, pages: 1,
      }),
    })
    await openTab(wrapper, '发送记录')

    const go = wrapper.findAll('button').find((node) => node.text() === '去这条任务')
    await go.trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('任务 #12 已被删除')
    expect(wrapper.find('.view-tab.active').text()).toBe('发送记录')
  })

  it('成功行不给「去这条任务」（没有什么要处理的）', async () => {
    const { wrapper } = await mountView({
      channels: [channel(1, '门店群')],
      topics: [topic('sales_report', '销售报表', [1])],
      deliveriesFor: () => ({
        success: true, rows: [delivery()], total: 1, page: 1, page_size: 50, pages: 1,
      }),
    })
    await openTab(wrapper, '发送记录')

    expect(wrapper.findAll('button').map((node) => node.text()))
      .not.toContain('去这条任务')
  })
})

describe('发送记录 tab 的分页', () => {
  it('显示第几页 / 共几页与总数，翻页请求目标页且筛选跟着走', async () => {
    const { wrapper, fetchMock } = await mountView({
      channels: [channel(1, '门店群')],
      topics: [],
      deliveriesFor: (query) => ({
        success: true,
        rows: [delivery({ id: Number(query.get('page')) || 1 })],
        total: 120,
        page: Number(query.get('page')) || 1,
        page_size: 50,
        pages: 3,
      }),
    })
    await openTab(wrapper, '发送记录')

    expect(wrapper.text()).toContain('共 120 条')
    expect(wrapper.text()).toContain('第 1 / 3 页')

    // 第一页时「上一页」不可点
    const prev = wrapper.findAll('button').find((node) => node.text() === '上一页')
    expect(prev.attributes('disabled')).toBeDefined()

    const next = wrapper.findAll('button').find((node) => node.text() === '下一页')
    await next.trigger('click')
    await flushPromises()

    expect(new URL(lastLogsCall(fetchMock).path, 'http://x').searchParams.get('page')).toBe('2')
    expect(wrapper.text()).toContain('第 2 / 3 页')
  })

  // U14：空表时完整的分页条（两个按钮都禁用、恒为「第 1 / 1 页」+ 保留期说明）纯噪音。
  it('一条记录都没有时不渲染分页条', async () => {
    const { wrapper } = await mountView({
      channels: [channel(1, '门店群')],
      topics: [],
      deliveriesFor: () => ({
        success: true, rows: [], total: 0, page: 1, page_size: 50, pages: 0, logs: [],
      }),
    })
    await openTab(wrapper, '发送记录')

    expect(wrapper.text()).toContain('暂无发送记录')
    expect(wrapper.find('.wp-delivery-pager').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('第 1 / 1 页')
  })

  // U18：真实场景是超过保留期的记录被清理 ⇒ `pages` 变小，而页面停在原来的页码上。
  it('翻到已经不存在的那一页时夹回第 1 页，不显示「第 2 / 1 页」+ 空表', async () => {
    let logsCalls = 0
    const { wrapper, fetchMock } = await mountView({
      channels: [channel(1, '门店群')],
      topics: [],
      deliveriesFor: () => {
        logsCalls += 1
        // ① 首屏：还有 2 页，「下一页」可点
        if (logsCalls === 1) {
          return { success: true, rows: [delivery()], total: 50, page: 1, page_size: 50, pages: 2 }
        }
        // ② 翻过去时后端已经清理到只剩 1 页：如实回 page 2 / pages 1
        if (logsCalls === 2) {
          return { success: true, rows: [], total: 50, page: 2, page_size: 50, pages: 1 }
        }
        // ③ 夹取后的那一页
        return { success: true, rows: [delivery()], total: 50, page: 1, page_size: 50, pages: 1 }
      },
    })
    await openTab(wrapper, '发送记录')
    expect(wrapper.text()).toContain('第 1 / 2 页')

    const next = wrapper.findAll('button').find((node) => node.text() === '下一页')
    await next.trigger('click')
    await flushPromises()
    await flushPromises()

    expect(logsCalls).toBe(3)
    expect(new URL(lastLogsCall(fetchMock).path, 'http://x').searchParams.get('page')).toBe('1')
    expect(wrapper.text()).toContain('第 1 / 1 页')
    expect(wrapper.text()).not.toContain('第 2 / 1 页')
    // 夹回来那一页是有数据的，不是一张空表
    expect(deliveryTable(wrapper).findAll('tbody tr')).toHaveLength(1)
  })
})

// D2：这张卡以前和「定时任务」共用一个两列 grid，而左列自己带
// `v-if="activeTab === 'jobs'"` —— 切到发送记录时左列不渲染，卡片被 grid 自动放进
// 第一列 `minmax(280px, 420px)`，1440 下这张宽表只有 388px 可视宽（要横向滚动），
// 右边 1000px 空白。结构上钉死：发送记录卡不在任何两列 grid 里。
describe('发送记录 tab 的整行布局（D2）', () => {
  it('发送记录卡不嵌在两列 grid 里（1440 下左列 420px 会把宽表格裁掉）', async () => {
    const { wrapper } = await mountView({
      channels: [channel(1, '门店群')],
      topics: [topic('sales_report', '销售报表', [1])],
    })
    await openTab(wrapper, '发送记录')

    const table = deliveryTable(wrapper)
    expect(table, '找不到发送记录表').toBeTruthy()
    const card = table.element.closest('.card')
    expect(card, '发送记录表不在卡片里').toBeTruthy()
    expect(card.closest('.grid')).toBeNull()
  })

  it('定时任务 tab 仍然是两列（左表单 / 右预览），没被顺手改成单列', async () => {
    const { wrapper } = await mountView({
      channels: [channel(1, '门店群')],
      topics: [topic('sales_report', '销售报表', [1])],
    })
    await openTab(wrapper, '定时任务')

    const form = wrapper.find('form')
    expect(form.exists()).toBe(true)
    expect(form.element.closest('.grid')).toBeTruthy()
    // 预览卡也在同一个 grid 里（它以前带 `v-if="activeTab === 'jobs'"`，现在整块只属于这个 tab）
    const preview = wrapper.findAll('.card').find((node) => node.text().includes('消息预览'))
    expect(preview).toBeTruthy()
    expect(preview.element.closest('.grid')).toBe(form.element.closest('.grid'))
  })
})

// U16：第 8 列「最后一次错误」被 `overflow:hidden` 硬裁、没有展开入口，内容还是英文原文。
// 现在：行内显示人话摘要，点「详情」展开完整原文（触屏没有 hover，`title` 等于没有）。
describe('发送记录第 8 列的错误详情（U16）', () => {
  const RAW = "HTTPSConnectionPool(host='qyapi.weixin.qq.com', port=443): Read timed out. (read timeout=10)"

  async function mountWithError(raw, extra = {}) {
    return mountView({
      channels: [channel(1, '门店群')],
      topics: [topic('sales_report', '销售报表', [1])],
      deliveriesFor: () => ({
        success: true,
        rows: [delivery({ status: 'failed', attempts: 3, last_error: raw, ...extra })],
        total: 1, page: 1, page_size: 50, pages: 1,
      }),
    })
  }

  it('常见错误翻成人话，完整原文默认不显示', async () => {
    const { wrapper } = await mountWithError(RAW)
    await openTab(wrapper, '发送记录')

    const table = deliveryTable(wrapper)
    expect(table.text()).toContain('连接企业微信超时')
    // 原文只在展开后才出现：默认一行摘要，不是把整段异常栈塞进格子
    expect(table.text()).not.toContain('HTTPSConnectionPool')
    const toggle = table.findAll('button').find((node) => node.text() === '详情')
    expect(toggle, '第 8 列没有展开入口').toBeTruthy()
    expect(toggle.attributes('aria-expanded')).toBe('false')
  })

  it('点「详情」行内展开完整错误原文 + 内容摘要，再点收起', async () => {
    const { wrapper } = await mountWithError(RAW, { content_summary: '【销售报表】2026-10-05' })
    await openTab(wrapper, '发送记录')

    const table = deliveryTable(wrapper)
    const toggle = table.findAll('button').find((node) => node.text() === '详情')
    await toggle.trigger('click')

    const detail = wrapper.find('tr.wp-delivery-detail')
    expect(detail.exists(), '展开后没有详情行').toBeTruthy()
    expect(detail.text()).toContain('HTTPSConnectionPool')
    expect(detail.text()).toContain('Read timed out')
    expect(detail.text()).toContain('【销售报表】2026-10-05')

    // 「收起」把它收回去（一次只展开一行）
    const collapse = wrapper.findAll('button').find((node) => node.text() === '收起')
    expect(collapse).toBeTruthy()
    await collapse.trigger('click')
    expect(wrapper.find('tr.wp-delivery-detail').exists()).toBe(false)
  })

  it('errcode 也翻成人话（企微限流这类最常见的失败）', async () => {
    const { wrapper } = await mountWithError(
      '企业微信接口返回 errcode=45009：api freq out of limit，当日调用次数已达上限',
    )
    await openTab(wrapper, '发送记录')

    const cell = deliveryTable(wrapper).findAll('tbody tr')[0].findAll('td')[7]
    expect(cell.text()).toContain('触发企业微信调用频率上限')
    expect(cell.text()).not.toContain('freq out of limit')
  })

  it('认不出的错误原样显示 —— 宁可露出英文，也不能把失败原因吞掉', async () => {
    const { wrapper } = await mountWithError('某种从没见过的新失败')
    await openTab(wrapper, '发送记录')

    expect(deliveryTable(wrapper).findAll('tbody tr')[0].findAll('td')[7].text())
      .toContain('某种从没见过的新失败')
  })

  it('没有错误的行不出现「详情」按钮', async () => {
    const { wrapper } = await mountView({
      channels: [channel(1, '门店群')],
      topics: [topic('sales_report', '销售报表', [1])],
      deliveriesFor: () => ({
        success: true,
        rows: [delivery({ status: 'sent' })],
        total: 1, page: 1, page_size: 50, pages: 1,
      }),
    })
    await openTab(wrapper, '发送记录')

    expect(deliveryTable(wrapper).findAll('button').map((node) => node.text()))
      .not.toContain('详情')
  })
})

// U2：390 下这张八列表格只能横向拖、关键列被卡片边缘硬切，也没有任何滚动提示。
// 改法是 ≤700px 时把它切成一行一卡 —— 卡片里的字段名就来自 `data-label`。
describe('发送记录的卡片式标记（U2）', () => {
  it('每个值格子都带 data-label，且表格挂上了卡片式类名', async () => {
    const { wrapper } = await mountView({
      channels: [channel(1, '门店群')],
      topics: [topic('sales_report', '销售报表', [1])],
      deliveriesFor: () => ({
        success: true,
        rows: [delivery({ status: 'failed', last_error: 'boom' })],
        total: 1, page: 1, page_size: 50, pages: 1,
      }),
    })
    await openTab(wrapper, '发送记录')

    const table = deliveryTable(wrapper)
    expect(table.classes()).toContain('wp-card-table')
    const labels = table.findAll('tbody tr')[0].findAll('td').map((cell) => cell.attributes('data-label'))
    expect(labels).toEqual([
      '时间', '目标渠道', '内容类型', '任务', '状态', '字节数', '尝试次数', '最后一次错误',
    ])
    expect(table.element.closest('.wp-card-table-wrap'), '滚动容器没挂卡片式的类').toBeTruthy()
  })
})

// 票 06：出站（`services/wecom_outbox.py`）自己写进 `last_error` 的三种失败，表格那 7 列
// 里的「最后一次错误」得能指导下一步 —— 光看 `目标渠道不存在: 5` / `正文渲染失败：…` 谁
// 也不知道该做什么。原文仍然只在「详情」里展开。
describe('出站失败的三种人话（票 06）', () => {
  async function mountWithOutboxError(raw) {
    return mountView({
      channels: [channel(1, '门店群')],
      topics: [topic('sales_report', '销售报表', [1])],
      deliveriesFor: () => ({
        success: true,
        rows: [delivery({ status: 'failed', attempts: 1, last_error: raw })],
        total: 1, page: 1, page_size: 50, pages: 1,
      }),
    })
  }

  function errorCell(wrapper) {
    // 票 03 在第 4 位插了「任务」列：错误详情现在是第 8 列。
    return deliveryTable(wrapper).findAll('tbody tr')[0].findAll('td')[7]
  }

  it('目标渠道不存在：告诉人去「订阅」重新勾收件群', async () => {
    const { wrapper } = await mountWithOutboxError('目标渠道不存在: 5')
    await openTab(wrapper, '发送记录')

    const cell = errorCell(wrapper)
    expect(cell.text()).toContain('发送目标渠道已被删除')
    expect(cell.text()).toContain('重新勾选收件群')
    // 不把后端原文（渠道 id）当成人话丢给店长
    expect(cell.text()).not.toContain('目标渠道不存在: 5')
  })

  it('正文渲染失败：带原因，并明确说这类失败不会自动重试', async () => {
    const raw = '正文渲染失败：请填写推送时间'
    const { wrapper } = await mountWithOutboxError(raw)
    await openTab(wrapper, '发送记录')

    const cell = errorCell(wrapper)
    expect(cell.text()).toContain('内容生成失败：请填写推送时间')
    expect(cell.text(), '这类失败直接落终态，不写清楚会让人一直等自动重试').toContain('不会自动重试')
    expect(cell.text()).toContain('重新发送')

    // 「详情」仍然能展开完整原文：人话是给人看的，原文不能吞掉
    const toggle = deliveryTable(wrapper).findAll('button').find((node) => node.text() === '详情')
    expect(toggle, '第 7 列没有展开入口').toBeTruthy()
    await toggle.trigger('click')
    expect(wrapper.find('tr.wp-delivery-detail').text()).toContain(raw)
  })

  it('webhook 解密失败：告诉人去「渠道」重填 webhook', async () => {
    const { wrapper } = await mountWithOutboxError('webhook 解密失败：InvalidToken')
    await openTab(wrapper, '发送记录')

    const cell = errorCell(wrapper)
    expect(cell.text()).toContain('渠道地址无法解密')
    expect(cell.text()).toContain('重新填写 webhook')
  })
})
