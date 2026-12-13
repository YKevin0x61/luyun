// @vitest-environment jsdom
/**
 * 备货计划 ·「状态」页（2026-12-12）。
 *
 * 这一页把移动银台的菜品沽清 / 限量收进工作台。断言四件事：
 *  - 按档口拉数据、状态 pill / 详情文案 / 按钮随状态切换（设计稿定稿的那三档）；
 *  - 写操作发给哪个端点、body 长什么样（契约见任务单）；
 *  - `confirmed: false` 必须提示「服务端未确认」并重拉；
 *  - 没有 `sellout` 能力的员工整页只读（按钮不渲染），有才可写。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'

const identityState = vi.hoisted(() => ({
  identity: 'super',
  staffCaps: [],
  refresh: () => Promise.resolve(),
}))
const stationsState = vi.hoisted(() => ({
  list: [{ id: 'shulong', name: '熟笼档' }],
  load: () => Promise.resolve(),
}))

vi.mock('../../../api/client', () => ({
  api: { get: vi.fn(), post: vi.fn() },
}))
vi.mock('../../../stores/workbenchIdentity', () => ({
  useWorkbenchIdentityStore: () => ({
    get identity() {
      return identityState.identity
    },
    get staffCaps() {
      return identityState.staffCaps
    },
    refresh: identityState.refresh,
  }),
}))
vi.mock('../../../stores/stations', () => ({
  useStationsStore: () => stationsState,
}))

const { api } = await import('../../../api/client')
const { default: PrepStatusView } = await import('../PrepStatusView.vue')

const ITEMS_PAYLOAD = {
  station: 'shulong',
  stationLabel: '熟笼档',
  items: [
    {
      itemId: 'i1',
      name: '四色时蔬水晶饺',
      code: '3008',
      price: 28.0,
      sellout: { type: 3, typeLabel: '永久', reasonId: 22, reasonLabel: '售罄' },
      limit: null,
    },
    {
      itemId: 'i2',
      name: '虾饺',
      code: '3010',
      price: 22.0,
      sellout: null,
      limit: { restQuantity: 3, salesQuantity: 0 },
    },
    {
      itemId: 'i3',
      name: '烧卖',
      code: '3011',
      price: 18.0,
      sellout: null,
      limit: null,
    },
  ],
  selloutCount: 1,
  limitCount: 1,
}

const METHODS_PAYLOAD = {
  methods: [
    { id: 101, code: '012', name: '免葱', isSellout: true },
    { id: 102, code: '013', name: '免辣', isSellout: false },
  ],
  sellouts: [{ methodId: 101, type: 3, typeLabel: '永久' }],
  method_count: 2,
  sellout_count: 1,
  max_modify_time: '19:30',
}

beforeEach(() => {
  identityState.identity = 'super'
  identityState.staffCaps = []
  identityState.refresh = vi.fn(() => Promise.resolve())
  api.get.mockReset()
  api.post.mockReset()
  api.get.mockImplementation(async (path) => {
    if (path === '/api/pos/menu/items') return structuredClone(ITEMS_PAYLOAD)
    if (path === '/api/pos/menu/methods') return structuredClone(METHODS_PAYLOAD)
    return {}
  })
  api.post.mockResolvedValue({ confirmed: true })
})

afterEach(() => {
  vi.restoreAllMocks()
})

async function mountView() {
  const wrapper = mount(PrepStatusView)
  await flushPromises()
  await flushPromises()
  await flushPromises()
  return wrapper
}

function callsTo(path) {
  return api.get.mock.calls.filter(([url]) => url === path)
}

function dishRows(wrapper) {
  return wrapper.findAll('.ps-dish')
}

/* ---------------- 渲染 ---------------- */

describe('状态页 · 按档口渲染菜品', () => {
  it('用档口清单的第一个档口拉 items，并显示档口名与菜数', async () => {
    const wrapper = await mountView()

    const [call] = callsTo('/api/pos/menu/items')
    expect(call[1]).toEqual({ station: 'shulong' })
    expect(wrapper.text()).toContain('熟笼档')
    expect(wrapper.find('.ps-count').text()).toBe('本档口 3 道菜')
    expect(dishRows(wrapper)).toHaveLength(3)
  })

  it('三种状态的 pill、详情文案与按钮各不相同', async () => {
    const wrapper = await mountView()

    const rows = dishRows(wrapper)
    // 已沽清：红边 pill + 永久沽清文案（设计稿里是红字）。
    expect(rows[0].attributes('data-state')).toBe('soldout')
    expect(rows[0].find('.ps-pill').text()).toBe('已沽清')
    expect(rows[0].find('.ps-pill').classes()).toContain('is-soldout')
    expect(rows[0].find('.ps-dish-detail').text()).toBe('永久 · 售罄')
    expect(rows[0].find('.ps-dish-detail').classes()).toContain('is-permanent')
    expect(rows[0].findAll('.ps-acts button').map((b) => b.text())).toEqual(['修改', '解除'])

    // 已限量：橙边 pill + 剩余份数。
    expect(rows[1].attributes('data-state')).toBe('limit')
    expect(rows[1].find('.ps-pill').text()).toBe('已限量')
    expect(rows[1].find('.ps-pill').classes()).toContain('is-limit')
    expect(rows[1].find('.ps-dish-detail').text()).toBe('剩 3 份 · 当前营业日')
    expect(rows[1].findAll('.ps-acts button').map((b) => b.text())).toEqual(['改份数', '解除'])

    // 在售：灰 pill + 无限制 + 主按钮「沽清」。
    expect(rows[2].attributes('data-state')).toBe('onsale')
    expect(rows[2].find('.ps-pill').text()).toBe('在售')
    expect(rows[2].find('.ps-pill').classes()).toContain('is-onsale')
    expect(rows[2].find('.ps-dish-detail').text()).toBe('当前营业日 · 无限制')
    const onsaleButtons = rows[2].findAll('.ps-acts button')
    expect(onsaleButtons.map((b) => b.text())).toEqual(['沽清', '限量'])
    expect(onsaleButtons[0].classes()).toContain('is-primary')

    // 统计条：已沽清 1 / 已限量 1 / 在售 1。
    const summary = wrapper.find('.ps-summary').text()
    expect(summary).toContain('已沽清1')
    expect(summary).toContain('已限量1')
    expect(summary).toContain('在售1')
  })

  it('做法区（整店生效）：已沽清显示时长，可用显示编码', async () => {
    const wrapper = await mountView()

    const cards = wrapper.findAll('.ps-method')
    expect(cards).toHaveLength(2)
    expect(cards[0].attributes('data-state')).toBe('soldout')
    expect(cards[0].text()).toContain('免葱')
    expect(cards[0].find('.ps-pill').text()).toBe('已沽清')
    expect(cards[0].find('.ps-method-state').text()).toBe('永久')
    expect(cards[0].findAll('.ps-method-acts button').map((b) => b.text())).toEqual(['修改', '解除'])

    expect(cards[1].attributes('data-state')).toBe('onsale')
    expect(cards[1].text()).toContain('免辣')
    expect(cards[1].find('.ps-pill').text()).toBe('可用')
    expect(cards[1].find('.ps-method-state').text()).toBe('013')
    expect(cards[1].findAll('.ps-method-acts button').map((b) => b.text())).toEqual(['沽清'])

    expect(wrapper.find('.ps-sub-head').text()).toContain('整店生效 · 1 项已沽清')
    expect(wrapper.find('.ps-sub').text()).toContain('19:30')
  })
})

/* ---------------- 写操作 ---------------- */

describe('状态页 · 沽清 / 限量', () => {
  it('点「沽清」弹确认层：默认当前营业日、原因售罄，提交后按契约发请求并重拉', async () => {
    const wrapper = await mountView()

    await dishRows(wrapper)[2].findAll('.ps-acts button')[0].trigger('click')
    await flushPromises()

    const dialog = wrapper.find('.ps-dialog')
    expect(dialog.exists()).toBe(true)
    expect(dialog.text()).toContain('沽清 · 烧卖')
    // 沽清时长是自绘单选（不是原生 select），三段文案与设计稿一致。
    expect(wrapper.findAll('.luyun-radio-row').map((row) => row.text())).toEqual([
      '当前营业日',
      '当前市别',
      '永久',
    ])
    expect(wrapper.find('.ps-static').text()).toBe('售罄')

    // 选「永久」→ 提交。
    const permanent = wrapper.findAll('.luyun-radio-row').find((row) => row.text() === '永久')
    await permanent.find('.luyun-radio').trigger('click')
    await flushPromises()
    await wrapper.find('.ps-dialog-foot .is-primary').trigger('click')
    await flushPromises()
    await flushPromises()

    expect(api.post).toHaveBeenCalledWith('/api/pos/menu/sellout', {
      item_ids: ['i3'],
      sellout: true,
      reason_id: 22,
      sellout_type: 3,
    })
    expect(wrapper.find('.ps-dialog').exists()).toBe(false)
    // 写成功后重拉一次（只信服务端下一次给的事实）。
    expect(callsTo('/api/pos/menu/items')).toHaveLength(2)
    expect(callsTo('/api/pos/menu/methods')).toHaveLength(2)
  })

  it('限量的份数用自绘数字输入，提交 rest_quantity', async () => {
    const wrapper = await mountView()

    await dishRows(wrapper)[2].findAll('.ps-acts button')[1].trigger('click')
    await flushPromises()
    expect(wrapper.find('.ps-dialog').text()).toContain('限量 · 烧卖')

    await wrapper.find('.luyun-number__input').setValue('8')
    await flushPromises()
    await wrapper.find('.ps-dialog-foot .is-primary').trigger('click')
    await flushPromises()

    expect(api.post).toHaveBeenCalledWith('/api/pos/menu/limit', {
      item_ids: ['i3'],
      limit: true,
      rest_quantity: 8,
    })
  })

  it('「解除」直接发 sellout:false / limit:false', async () => {
    const wrapper = await mountView()

    await dishRows(wrapper)[1].findAll('.ps-acts button')[1].trigger('click')
    await flushPromises()
    expect(api.post).toHaveBeenCalledWith('/api/pos/menu/limit', {
      item_ids: ['i2'],
      limit: false,
    })

    await dishRows(wrapper)[0].findAll('.ps-acts button')[1].trigger('click')
    await flushPromises()
    expect(api.post).toHaveBeenCalledWith('/api/pos/menu/sellout', {
      item_ids: ['i1'],
      sellout: false,
    })
  })

  it('做法区：沽清可用的做法、解除已沽清的做法', async () => {
    const wrapper = await mountView()

    // 可用做法 → 沽清（默认当前营业日 = 2）。
    await wrapper.findAll('.ps-method')[1].find('.ps-method-acts .ps-btn').trigger('click')
    await flushPromises()
    expect(wrapper.find('.ps-dialog').text()).toContain('沽清 · 免辣')
    await wrapper.find('.ps-dialog-foot .is-primary').trigger('click')
    await flushPromises()
    expect(api.post).toHaveBeenCalledWith('/api/pos/menu/method-sellout', {
      method_ids: ['102'],
      sellout: true,
      sellout_type: 2,
    })

    // 已沽清做法 → 解除。
    await wrapper.findAll('.ps-method')[0].findAll('.ps-method-acts button')[1].trigger('click')
    await flushPromises()
    expect(api.post).toHaveBeenCalledWith('/api/pos/menu/method-sellout', {
      method_ids: ['101'],
      sellout: false,
    })
  })

  it('confirmed:false 时提示「服务端未确认」并重拉', async () => {
    api.post.mockResolvedValue({ confirmed: false })
    const wrapper = await mountView()

    await dishRows(wrapper)[0].findAll('.ps-acts button')[1].trigger('click')
    await flushPromises()
    await flushPromises()

    expect(wrapper.find('.ps-notice').text()).toContain('服务端未确认')
    expect(wrapper.find('.ps-notice').classes()).toContain('is-warn')
    expect(callsTo('/api/pos/menu/items')).toHaveLength(2)
  })

  it('写接口报错时把服务端的 detail 显示在弹层里，且不改本地状态', async () => {
    const error = new Error('请求失败')
    error.detail = '菜品状态已被别人改过'
    api.post.mockRejectedValue(error)
    const wrapper = await mountView()

    await dishRows(wrapper)[2].findAll('.ps-acts button')[0].trigger('click')
    await flushPromises()
    await wrapper.find('.ps-dialog-foot .is-primary').trigger('click')
    await flushPromises()

    expect(wrapper.find('.ps-dialog-error').text()).toBe('菜品状态已被别人改过')
    expect(wrapper.find('.ps-dialog').exists()).toBe(true)
    expect(callsTo('/api/pos/menu/items')).toHaveLength(1)
  })
})

/* ---------------- 能力 ---------- */

describe('状态页 · 按 sellout 能力只读', () => {
  it('没有 sellout 能力的员工：整页只读，操作按钮不渲染', async () => {
    identityState.identity = 'staff'
    identityState.staffCaps = []
    const wrapper = await mountView()

    expect(wrapper.find('.ps-readonly').exists()).toBe(true)
    expect(wrapper.findAll('.ps-acts')).toHaveLength(0)
    expect(wrapper.findAll('.ps-method-acts')).toHaveLength(0)
    // 数据照常可读（员工也能看到今天哪些菜沽清了）。
    expect(dishRows(wrapper)).toHaveLength(3)
  })

  it('带 sellout 能力的员工：写操作可用', async () => {
    identityState.identity = 'staff'
    identityState.staffCaps = ['sellout']
    const wrapper = await mountView()

    expect(wrapper.find('.ps-readonly').exists()).toBe(false)
    expect(wrapper.findAll('.ps-acts')).toHaveLength(3)
    expect(wrapper.findAll('.ps-method-acts')).toHaveLength(2)
  })

  it('管理端不勾能力也能写（会话本身就是管理端）', async () => {
    identityState.identity = 'super'
    identityState.staffCaps = []
    const wrapper = await mountView()

    expect(wrapper.find('.ps-readonly').exists()).toBe(false)
    expect(wrapper.findAll('.ps-acts')).toHaveLength(3)
  })
})
