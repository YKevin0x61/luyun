// @vitest-environment jsdom
/**
 * 损耗两页的页面级测试（从 worktool2 那个小程序搬过来的那一块）。
 *
 * 压三件服务端测试看不到的事：
 *   ① 登记页提交/修改的 body 形状（字段名 / 图片 id 列表 / 数量转数字 / PATCH 不带照片）；
 *   ② 登记页这一轮的交互契约（spec 4.1~4.5）：表单重排后必填在选填之前、选填三项收起、
 *      提交按钮不再 disabled 而是就地校验+聚焦、成功后不滚页面、草稿自动存/恢复/清、
 *      模板删除与记录撤回的二次确认、备货计划带过来的预填（含损耗清单里没有的单位）；
 *   ③ 分析页画的是**服务端给的数字**（总笔数、原因分布、物料排行、明细条数）与三把筛子。
 *
 * 服务端自己的口径（校验、归属、24h 窗口、统计算法）在 tests/test_wastage.py 里压，这里不重复。
 */
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { nextTick } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const get = vi.fn()
const post = vi.fn()
const patch = vi.fn()
const del = vi.fn()
const upload = vi.fn()

vi.mock('../../../api/client.js', () => ({
  api: {
    get: (...args) => get(...args),
    post: (...args) => post(...args),
    patch: (...args) => patch(...args),
    delete: (...args) => del(...args),
    upload: (...args) => upload(...args),
  },
}))

import WastageAnalysisView from '../WastageAnalysisView.vue'
import WastageRegisterView from '../WastageRegisterView.vue'
import { useWorkbenchIdentityStore } from '../../../stores/workbenchIdentity'

const DRAFT_KEY = 'luyun.wastage.draft'

const META = {
  today: '2026-10-17',
  meta: {
    reasons: [
      { value: 'spoiled', label: '变质腐败' },
      { value: 'expired', label: '过期丢弃' },
      { value: 'damaged', label: '破损/污染' },
      { value: 'production_fail', label: '制作失败' },
      { value: 'excess', label: '备货过量' },
      { value: 'other', label: '其他' },
    ],
    units: ['份', 'kg', 'g', '个', '盒', '袋', '瓶', '包', '斤'],
    max_images: 3,
    max_item_name: 50,
    max_unit: 10,
    max_remark: 200,
    max_quantity: 99999,
    max_templates: 20,
    max_image_bytes: 20971520,
    amend_window_hours: 24,
  },
}

const STATS = {
  start_date: '2026-10-01',
  end_date: '2026-10-31',
  total_count: 7,
  item_type_count: 3,
  by_reason: [
    { reason: 'spoiled', reason_text: '变质腐败', count: 4, percentage: 57 },
    { reason: 'expired', reason_text: '过期丢弃', count: 3, percentage: 43 },
  ],
  top_items: [
    { item_name: '五花肉', unit: 'kg', count: 2, total_quantity: 2.5 },
    { item_name: '豆腐', unit: '盒', count: 1, total_quantity: 3 },
  ],
  daily_stats: [{ date: '2026-10-05', count: 2 }],
}

const RECORDS = {
  total: 2,
  // 顶部状态（A2）用服务端 counts：今天 1 笔、昨天 1 笔。
  counts: { today: 1, yesterday: 1 },
  records: [
    {
      id: 2,
      item_name: '五花肉',
      quantity: 1.5,
      unit: 'kg',
      reason: 'spoiled',
      reason_text: '变质腐败',
      remark: '没放住',
      wastage_date: '2026-10-17',
      operator_name: '张伟',
      images: [{ capture_id: 'img-2', url: '/api/wastage/images/img-2' }],
      can_amend: true,
      amend_deadline_at: '2026-10-18T09:00:00+08:00',
      edit_count: 0,
    },
    {
      id: 1,
      item_name: '豆腐',
      quantity: 2,
      unit: '盒',
      reason: 'damaged',
      reason_text: '破损/污染',
      remark: '',
      wastage_date: '2026-10-16',
      operator_name: '管理端',
      images: [],
      can_amend: false,
      amend_deadline_at: null,
      edit_count: 0,
    },
  ],
}

const TEMPLATES = {
  templates: [
    { id: 1, item_name: '五花肉', unit: 'kg', reason: 'spoiled', reason_text: '变质腐败', is_custom: true },
  ],
}

function route() {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/', component: { template: '<div />' } },
      { path: '/workbench/staff/loss', component: { template: '<div />' } },
      { path: '/workbench/kitchen/loss', component: { template: '<div />' } },
    ],
  })
  return router
}

async function mountView(component, path, identity = 'staff', query = null) {
  const router = route()
  await router.push(query ? { path, query } : path)
  await router.isReady()
  // 工作台身份由外壳的探针定（真机上是 `stores/workbenchIdentity`）。这一页按它给请求
  // 声明 `?identity=staff|admin`（双 cookie 的共用电脑上必须显式声明），测试里直接预置
  // 「已探过」的那一档，不去打真实的会话探针接口。
  const pinia = createPinia()
  const identityStore = useWorkbenchIdentityStore(pinia)
  if (identity) {
    identityStore.identity = identity
    identityStore.available = [identity]
    identityStore.sessions = { admin: identity === 'super', staff: identity === 'staff' }
  }
  return mount(component, {
    attachTo: document.body,
    global: {
      plugins: [router, pinia],
      stubs: {
        LuyunDatePicker: { template: '<input />' },
        // 页内相机挂的是真组件（`getUserMedia` 在 jsdom 里没有）：这里替身只负责
        // 「在不在、交不交得回一张图」。
        HygieneLiveCamera: { name: 'HygieneLiveCamera', template: '<div class="stub-camera" />' },
        // 全屏相机与图片灯箱都 Teleport 到 body：测试里换成普通容器，断言才找得到内容
        // （真机上仍是 Teleport，见 WastageRegisterView 的 .loss-cam）。
        Teleport: { name: 'Teleport', template: '<div class="stub-teleport"><slot /></div>' },
      },
    },
  })
}

/** 选填三项收成了一行小按钮（spec 4.1.5）：按文案找那一颗。 */
function moreButton(wrapper, label) {
  return wrapper.findAll('.loss-more-btn').find((node) => node.text().includes(label))
}

/** 单位 chips（没有原生 select 了，spec 4.1.3）。 */
function unitChip(wrapper, label) {
  return wrapper.findAll('.loss-unit-chip').find((node) => node.text() === label)
}

/** 填满三项必填（物料 / 数量+单位 / 原因）。 */
async function fillRequired(wrapper, options = {}) {
  const item = options.item ?? '五花肉'
  const qty = options.qty ?? '1.5'
  const unitLabel = options.unit ?? 'kg'
  const reasonIndex = options.reasonIndex ?? 0
  await wrapper.get('#wastage-item-name').setValue(item)
  await wrapper.get('input[type="number"]').setValue(qty)
  await unitChip(wrapper, unitLabel).trigger('click')
  await wrapper.findAll('.loss-reason')[reasonIndex].trigger('click')
}

beforeEach(() => {
  get.mockReset()
  post.mockReset()
  patch.mockReset()
  del.mockReset()
  upload.mockReset()
  window.localStorage.clear()
  // jsdom 没有 scrollIntoView；页面里「成功后不滚动」这条要靠它反证。
  Element.prototype.scrollIntoView = vi.fn()
})

afterEach(() => {
  vi.useRealTimers()
  document.body.innerHTML = ''
})

describe('损耗登记页（员工端）', () => {
  beforeEach(() => {
    get.mockImplementation((url) => {
      if (url === '/api/wastage/meta') return Promise.resolve(META)
      if (url === '/api/wastage/templates') return Promise.resolve(TEMPLATES)
      // 带单位：chips 点一下要能把「五花肉 + kg」一起填好（2026-11-07）。
      if (url === '/api/wastage/suggestions') {
        return Promise.resolve({
          suggestions: [
            { item_name: '五花肉', unit: 'kg' },
            { item_name: '豆腐', unit: '盒' },
          ],
        })
      }
      if (url === '/api/wastage/records') return Promise.resolve(RECORDS)
      if (url === '/api/prep-plan/items') {
        return Promise.resolve({
          success: true,
          items: [
            { id: 3, item_name: '五花肉', unit: 'kg', station: 'shulong', kind: 'bought', category: '原料' },
            { id: 4, item_name: '河粉', unit: '斤', station: 'shulong', kind: 'made', category: '半成品' },
          ],
        })
      }
      return Promise.resolve({})
    })
    post.mockResolvedValue({
      record: {
        id: 9,
        item_name: '五花肉',
        quantity: 1.5,
        unit: 'kg',
        reason_text: '变质腐败',
      },
    })
    patch.mockResolvedValue({
      record: {
        id: 2,
        item_name: '五花肉',
        quantity: 2,
        unit: 'kg',
        reason_text: '变质腐败',
      },
    })
    del.mockResolvedValue({ record: { id: 2 } })
  })

  it('读四样东西：清单与上限、模板、名字补全、我最近的登记', async () => {
    const wrapper = await mountView(WastageRegisterView, '/workbench/staff/loss')
    await flushPromises()

    const calls = get.mock.calls.map(([url]) => url)
    expect(calls).toEqual([
      '/api/wastage/meta',
      '/api/wastage/templates',
      '/api/wastage/suggestions',
      '/api/wastage/records',
      // 「对应备货品」的候选项来自备货品主数据（同一道「任一身份」门，不新开权限）。
      '/api/prep-plan/items',
    ])
    // 员工档的页面每个请求都声明 identity=staff：共用电脑上两套 cookie 都在时，
    // 后端默认「管理端优先」会让员工页的归属与可见范围都是错的。
    for (const [, params] of get.mock.calls) {
      expect(params).toMatchObject({ identity: 'staff' })
    }
    // 模板 chips 与「我最近的登记」都摆出来了。
    expect(wrapper.text()).toContain('五花肉')
    expect(wrapper.text()).toContain('我最近的登记')
    expect(wrapper.findAll('.loss-item')).toHaveLength(2)
    // 六个原因与单位都来自服务端的清单，不是页面里写死的。
    expect(wrapper.findAll('.loss-reason')).toHaveLength(6)
    // 顶部状态（A2）：今天/昨天各几笔由服务端 counts 给，不额外请求。
    expect(wrapper.get('.loss-status').text()).toContain('今天 1 笔 · 昨天 1 笔')
    expect(get.mock.calls.map(([url]) => url)).not.toContain('/api/wastage/today-count')
  })

  it('顶部状态用服务端 counts（A2）：只补记了昨天时，不会出现「今天 0 笔」与满屏昨天记录打架', async () => {
    const history = Array.from({ length: 8 }, (_, index) => ({
      id: 200 + index,
      item_name: '生菜',
      quantity: 1,
      unit: '份',
      reason: 'expired',
      reason_text: '过期丢弃',
      remark: '',
      wastage_date: '2026-10-16',
      operator_name: '张伟',
      images: [],
      can_amend: true,
      amend_deadline_at: '2026-10-18T09:00:00+08:00',
      edit_count: 0,
    }))
    get.mockImplementation((url) => {
      if (url === '/api/wastage/meta') return Promise.resolve(META)
      if (url === '/api/wastage/templates') return Promise.resolve({ templates: [] })
      if (url === '/api/wastage/suggestions') return Promise.resolve({ suggestions: [] })
      if (url === '/api/wastage/records') {
        return Promise.resolve({ total: 8, counts: { today: 0, yesterday: 8 }, records: history })
      }
      if (url === '/api/prep-plan/items') return Promise.resolve({ items: [] })
      return Promise.resolve({})
    })

    const wrapper = await mountView(WastageRegisterView, '/workbench/staff/loss')
    await flushPromises()

    // 8 条记录全是昨天的，顶上一句是「今天 0 笔 · 昨天 8 笔」：两件事对得上。
    expect(wrapper.get('.loss-status').text()).toContain('今天 0 笔 · 昨天 8 笔')
    expect(wrapper.findAll('.loss-item')).toHaveLength(8)
  })

  it('记录区「查看全部」（A1）：默认 8 条，展开拿到全部，再点收起', async () => {
    const many = Array.from({ length: 30 }, (_, index) => ({
      id: 300 + index,
      item_name: '五花肉',
      quantity: 1,
      unit: 'kg',
      reason: 'spoiled',
      reason_text: '变质腐败',
      remark: '',
      wastage_date: '2026-10-17',
      operator_name: '张伟',
      images: [],
      can_amend: true,
      amend_deadline_at: '2026-10-18T09:00:00+08:00',
      edit_count: 0,
    }))
    get.mockImplementation((url, params) => {
      if (url === '/api/wastage/meta') return Promise.resolve(META)
      if (url === '/api/wastage/templates') return Promise.resolve({ templates: [] })
      if (url === '/api/wastage/suggestions') return Promise.resolve({ suggestions: [] })
      if (url === '/api/wastage/records') {
        const offset = Number(params && params.offset) || 0
        const limit = Number(params && params.limit) || 20
        return Promise.resolve({
          total: 30,
          counts: { today: 30, yesterday: 0 },
          records: many.slice(offset, offset + limit),
        })
      }
      if (url === '/api/prep-plan/items') return Promise.resolve({ items: [] })
      return Promise.resolve({})
    })

    const wrapper = await mountView(WastageRegisterView, '/workbench/staff/loss')
    await flushPromises()

    // 默认只摆 8 条，右上一个「查看全部 ›」——第 9 条以前的记录也能看到、也才改得到。
    expect(wrapper.findAll('.loss-item')).toHaveLength(8)
    expect(wrapper.get('.loss-more-link').text()).toContain('查看全部')

    await wrapper.get('.loss-more-link').trigger('click')
    await flushPromises()
    expect(wrapper.findAll('.loss-item')).toHaveLength(30)
    expect(wrapper.get('.loss-more-link').text()).toBe('收起')

    await wrapper.get('.loss-more-link').trigger('click')
    await flushPromises()
    expect(wrapper.findAll('.loss-item')).toHaveLength(8)
  })

  it('表单重排：必填三项在前，照片/备注/日期收成一行小按钮、点开才展开（4.1.1~4.1.5）', async () => {
    const wrapper = await mountView(WastageRegisterView, '/workbench/staff/loss')
    await flushPromises()

    const form = wrapper.get('form.loss-block')
    const html = form.html()
    // 必填三项：物料 → 原因 → 数量与单位（2026-11-11 用户要求原因与数量单位对调）。
    expect(html.indexOf('wastage-item-name')).toBeLessThan(html.indexOf('loss-reasons'))
    expect(html.indexOf('loss-reasons')).toBeLessThan(html.indexOf('loss-units'))
    // 选填三项收在必填之后，一行三颗小按钮。
    expect(html.indexOf('loss-reasons')).toBeLessThan(html.indexOf('loss-more'))
    const moreButtons = wrapper.findAll('.loss-more-btn')
    // 四颗：照片 / 备注 / 日期 / 对应备货品。「对应备货品」原本插在必填三项中间，
    // 70px 会把「原因」挤出首屏 —— 2026-11-07 挪进这一行，一行横滑不换行。
    expect(moreButtons).toHaveLength(4)
    // F 组（2026-11-09）：390 宽这一行只有 332px，四颗按钮原来 381px、第 4 颗被右缘切掉
    // 一截。日期 chip 不再带「· 今天」动态文案（补记确认挪到吸底条），第 4 颗缩成「＋备货品」。
    expect(moreButtons.map((node) => node.text())).toEqual([
      '＋现场照片',
      '＋备注',
      '改日期',
      '＋备货品',
    ])
    // 默认：照片条不占位（还没拍照）、备注框与日期快捷也不在 DOM 里（首屏一屏看完）。
    expect(wrapper.find('.loss-photo').exists()).toBe(false)
    expect(wrapper.find('textarea').exists()).toBe(false)
    expect(wrapper.find('.loss-day').exists()).toBe(false)
    expect(wrapper.findComponent({ name: 'HygieneLiveCamera' }).exists()).toBe(false)

    // 点第一颗 → **直接**开全屏相机（2026-11-11：原来要先展开照片区、再点「拍一张」）。
    await moreButton(wrapper, '现场照片').trigger('click')
    expect(wrapper.find('.loss-cam').exists()).toBe(true)
    expect(wrapper.find('.loss-cam .stub-camera').exists()).toBe(true)
    expect(document.body.style.overflow).toBe('hidden')
    // 收起 → 浮层消失、页面滚动解锁。
    await wrapper.get('.loss-cam-close').trigger('click')
    expect(wrapper.find('.loss-cam').exists()).toBe(false)
    expect(document.body.style.overflow).toBe('')

    // 备注：点开才出现。
    await moreButton(wrapper, '备注').trigger('click')
    expect(wrapper.find('textarea').exists()).toBe(true)
    // 日期：点开才出现今天/昨天。
    await moreButton(wrapper, '日期').trigger('click')
    expect(wrapper.findAll('.loss-day')).toHaveLength(2)
    // 原因三列两行：CSS 走 grid repeat(3, minmax(0, 1fr))，这里只确认容器与 6 颗按钮。
    expect(wrapper.findAll('.loss-reason')).toHaveLength(6)
  })

  it('单位是 chips 不是原生 select：选中用 --action 描边（4.1.3）', async () => {
    const wrapper = await mountView(WastageRegisterView, '/workbench/staff/loss')
    await flushPromises()

    // 单位是 chips，没有原生 select（原生 select 只剩收在选填里的「对应备货品」）。
    expect(wrapper.findAll('.loss-units select')).toHaveLength(0)
    // 只摆前 6 个常用单位 + 「其他…」。
    const chips = wrapper.findAll('.loss-unit-chip')
    expect(chips).toHaveLength(7)
    expect(chips.map((node) => node.text())).toEqual(['份', 'kg', 'g', '个', '盒', '袋', '其他…'])
    await unitChip(wrapper, 'kg').trigger('click')
    expect(unitChip(wrapper, 'kg').classes()).toContain('on')
    // 「其他…」展开自定义单位输入。
    await unitChip(wrapper, '其他…').trigger('click')
    expect(wrapper.find('.loss-unit-custom').exists()).toBe(true)
  })

  it('提交的 body 是服务端要的那几个字段（数量转数字、图片带 capture_id）', async () => {
    const wrapper = await mountView(WastageRegisterView, '/workbench/staff/loss')
    await flushPromises()

    await fillRequired(wrapper)
    await wrapper.get('form').trigger('submit')
    await flushPromises()

    expect(post).toHaveBeenCalledTimes(1)
    const [url, body, params] = post.mock.calls[0]
    expect(url).toBe('/api/wastage/records')
    // 写也要声明：归属（谁记的）由这一支决定。
    expect(params).toEqual({ identity: 'staff' })
    expect(body.item_name).toBe('五花肉')
    expect(body.quantity).toBe(1.5)
    expect(body.unit).toBe('kg')
    expect(body.reason).toBe('spoiled')
    expect(body.image_ids).toEqual([])
    // 没选备货品时显式传 null（复盘侧按品名兜底）。
    expect(body.prep_item_id).toBeNull()
    // 登记的这一天默认是服务端给的今天。
    expect(body.wastage_date).toBe('2026-10-17')
  })

  it('F1 补记（改日期）时吸底条在提交按钮旁确认「这一笔记在哪天」', async () => {
    const wrapper = await mountView(WastageRegisterView, '/workbench/staff/loss')
    await flushPromises()

    // 默认今天：吸底条不重复说日期，chip 也不带动态文案（390 宽横滑会切掉它）。
    expect(wrapper.get('.loss-actions').text()).not.toContain('补记')
    await moreButton(wrapper, '改日期').trigger('click')
    const days = wrapper.findAll('.loss-day')
    expect(days.map((node) => node.text())).toEqual(['今天', '昨天'])
    // 点「昨天」= 凌晨补记前一晚：提交按钮上方立刻出现日期确认。
    await days[1].trigger('click')
    expect(wrapper.get('.loss-actions').text()).toContain('这一笔记在昨天（补记）')
    // 日期 chip 有标记，收起面板后仍知道日期被改过。
    expect(moreButton(wrapper, '改日期').classes()).toContain('on')
    // 改回今天 → 确认消失。
    await wrapper.findAll('.loss-day')[0].trigger('click')
    expect(wrapper.get('.loss-actions').text()).not.toContain('补记')
  })

  it('可选「对应备货品」：选了下拉就把 prep_item_id 一起提交', async () => {
    const wrapper = await mountView(WastageRegisterView, '/workbench/staff/loss')
    await flushPromises()

    // 原生 select 已换成自绘 LuyunSelect（纸色弹层），且收在选填行里：点开才有（首屏不占位）。
    expect(wrapper.find('select').exists()).toBe(false)
    await moreButton(wrapper, '备货品').trigger('click')
    const trigger = wrapper.get('button[aria-label="对应备货品"]')
    expect(wrapper.text()).toContain('对应备货品')
    // 未选时显示空值文案，不是空白（D3）。
    expect(trigger.text()).toContain('不选（复盘按品名兜底）')

    await fillRequired(wrapper)
    // 自绘下拉：点开 trigger，再点浮层里文案匹配的 option。
    await trigger.trigger('click')
    const option = wrapper
      .findAll('.luyun-select-option')
      .find((node) => node.text().includes('五花肉'))
    expect(option).toBeTruthy()
    await option.trigger('click')
    await flushPromises()
    await wrapper.get('form').trigger('submit')
    await flushPromises()

    const [, body] = post.mock.calls[0]
    expect(body.prep_item_id).toBe(3)
  })

  it('按钮不再 disabled：只有 busy 时禁用（4.1.6）', async () => {
    const wrapper = await mountView(WastageRegisterView, '/workbench/staff/loss')
    await flushPromises()

    const button = wrapper.get('.loss-actions .btn-primary')
    // 空表单也点得动（上一版这里是 disabled，submit 里的校验成了死代码）。
    expect(button.attributes('disabled')).toBeUndefined()
    expect(button.text()).toContain('还差物料')

    // 在飞的请求期间才禁用。
    let resolvePost = null
    post.mockImplementation(
      () => new Promise((resolve) => {
        resolvePost = resolve
      }),
    )
    await fillRequired(wrapper)
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(button.attributes('disabled')).toBeDefined()
    expect(button.text()).toContain('提交中')

    resolvePost({ record: { id: 9, item_name: '五花肉', quantity: 1.5, unit: 'kg', reason_text: '变质腐败' } })
    await flushPromises()
    expect(button.attributes('disabled')).toBeUndefined()
  })

  it('缺项点提交：就地拦下、不发请求、提示在按钮上方、焦点落在缺的那一栏（4.1.6）', async () => {
    const wrapper = await mountView(WastageRegisterView, '/workbench/staff/loss')
    await flushPromises()

    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(post).not.toHaveBeenCalled()
    const actions = wrapper.get('.loss-actions')
    expect(actions.find('.loss-error').exists()).toBe(true)
    expect(actions.get('.loss-error').text()).toContain('先填物料')
    expect(document.activeElement).toBe(wrapper.get('#wastage-item-name').element)

    // 物料有了，按新顺序（物料 → 原因 → 数量与单位）先差原因 —— 按钮文案与提示都跟着走。
    await wrapper.get('#wastage-item-name').setValue('五花肉')
    expect(wrapper.get('.loss-actions .btn-primary').text()).toContain('还差原因')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(post).not.toHaveBeenCalled()
    expect(wrapper.get('.loss-actions .loss-error').text()).toContain('请选一个损耗原因')
    expect(document.activeElement).toBe(wrapper.get('.loss-reasons').element)

    // 选了原因，还差数量 —— 焦点落到数量输入框。
    await wrapper.findAll('.loss-reason')[1].trigger('click')
    expect(wrapper.get('.loss-actions .btn-primary').text()).toContain('还差数量')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.get('.loss-actions .loss-error').text()).toContain('数量要大于 0')
    expect(document.activeElement).toBe(wrapper.get('input[type="number"]').element)
  })

  it('选了「其他」时把备注展开并标成必填（判据仍在服务端）', async () => {
    const wrapper = await mountView(WastageRegisterView, '/workbench/staff/loss')
    await flushPromises()

    expect(wrapper.text()).not.toContain('选了「其他」要说明')
    await wrapper.findAll('.loss-reason')[5].trigger('click')
    await flushPromises()
    // 备注区就地展开（原来它在页底，红字提示被吸底条挡着）。
    expect(wrapper.find('textarea').exists()).toBe(true)
    expect(wrapper.text()).toContain('选了「其他」要说明')
  })

  it('现场照片：点「＋现场照片」一下就开全屏相机；拍完随手收起，缩略图留在表单里', async () => {
    const wrapper = await mountView(WastageRegisterView, '/workbench/staff/loss')
    await flushPromises()

    await moreButton(wrapper, '现场照片').trigger('click')
    // 一次点击直达取景 —— 没有「先展开照片区、再点拍一张」那一层（2026-11-11 用户反馈）。
    expect(wrapper.get('.loss-cam').find('.stub-camera').exists()).toBe(true)
    expect(wrapper.find('.loss-photo').exists()).toBe(false)
    // 没有 file input：不走「系统相机 / 相册」那条路 —— 那条路在 iPhone 上拿到的是
    // HEIC，后端认不出格式（用户真机上撞过）。
    expect(wrapper.find('input[type="file"]').exists()).toBe(false)
    // 浮层打开期间页面锁滚：取景框固定占满、不跟着手指滚。
    expect(document.body.style.overflow).toBe('hidden')

    upload.mockResolvedValue({
      image: { capture_id: 'abc', url: '/api/wastage/images/abc' },
    })
    wrapper
      .findComponent({ name: 'HygieneLiveCamera' })
      .vm.$emit('captured', new Blob(['jpeg'], { type: 'image/jpeg' }))
    await flushPromises()

    expect(upload).toHaveBeenCalledTimes(1)
    // 上传也带声明：图归属决定提交时能不能绑进这一笔。
    expect(upload.mock.calls[0][0]).toBe('/api/wastage/images?identity=staff')
    // 没拍满：相机继续开着（下一张不用再点进来），缩略图已在浮层里排上。
    expect(wrapper.find('.loss-cam').exists()).toBe(true)
    expect(wrapper.findAll('.loss-cam-shot')).toHaveLength(1)

    await wrapper.get('.loss-cam-close').trigger('click')
    expect(wrapper.find('.loss-cam').exists()).toBe(false)
    expect(document.body.style.overflow).toBe('')
    // 表单里的照片条：能看、能删、能「再拍」。
    expect(wrapper.get('.loss-photo').findAll('.loss-shot')).toHaveLength(1)
    expect(wrapper.get('.loss-shot-add').text()).toContain('再拍')
  })

  it('现场照片：拍满 3 张自动收起相机，删掉一张后恢复「再拍」', async () => {
    const wrapper = await mountView(WastageRegisterView, '/workbench/staff/loss')
    await flushPromises()

    await moreButton(wrapper, '现场照片').trigger('click')
    for (const id of ['a1', 'a2', 'a3']) {
      upload.mockResolvedValueOnce({
        image: { capture_id: id, url: '/api/wastage/images/' + id },
      })
      wrapper
        .findComponent({ name: 'HygieneLiveCamera' })
        .vm.$emit('captured', new Blob(['jpeg'], { type: 'image/jpeg' }))
      await flushPromises()
    }

    // 第 3 张一传完就自动收起（浮层还开着、按钮却点不动会像卡住）。
    expect(wrapper.find('.loss-cam').exists()).toBe(false)
    expect(document.body.style.overflow).toBe('')
    expect(wrapper.findAll('.loss-photo .loss-shot')).toHaveLength(3)
    expect(moreButton(wrapper, '现场照片').text()).toBe('现场照片 · 3/3')
    expect(wrapper.find('.loss-shot-add').exists()).toBe(false)

    // 删一张 → 照片条重新给「再拍」。
    await wrapper.get('.loss-shot-x').trigger('click')
    expect(wrapper.findAll('.loss-photo .loss-shot')).toHaveLength(2)
    expect(wrapper.get('.loss-shot-add').text()).toContain('再拍')
  })

  it('日期快捷：点「昨天」提交的就是昨天（跨零点补记）', async () => {
    const wrapper = await mountView(WastageRegisterView, '/workbench/staff/loss')
    await flushPromises()

    await moreButton(wrapper, '日期').trigger('click')
    // 服务端给的今天是 2026-10-17，页面上的「昨天」必须是 2026-10-16。
    const days = wrapper.findAll('.loss-day')
    expect(days).toHaveLength(2)
    await days[1].trigger('click')

    await fillRequired(wrapper, { qty: '1' })
    await wrapper.get('form').trigger('submit')
    await flushPromises()

    expect(post).toHaveBeenCalledTimes(1)
    expect(post.mock.calls[0][1].wastage_date).toBe('2026-10-16')
  })

  it('选了「其他」没写说明：就地拦下，不发请求，焦点在备注框', async () => {
    const wrapper = await mountView(WastageRegisterView, '/workbench/staff/loss')
    await flushPromises()

    await fillRequired(wrapper, { reasonIndex: 5 })
    await wrapper.get('form').trigger('submit')
    await flushPromises()

    expect(post).not.toHaveBeenCalled()
    const error = wrapper.get('.loss-actions .loss-error')
    expect(error.text()).toContain('选了「其他」要写一句说明')
    expect(document.activeElement).toBe(wrapper.get('textarea').element)
  })

  it('物料名可以点「最近记过的」直接填，名字和单位一起好（2026-11-07）', async () => {
    const wrapper = await mountView(WastageRegisterView, '/workbench/staff/loss')
    await flushPromises()

    const chips = wrapper.findAll('.loss-quick-chip')
    expect(chips.length).toBeGreaterThan(0)
    // chip 上带单位：员工看得见「五花肉 kg」，不是填完名字还得再猜一次单位。
    expect(chips[0].text()).toContain('五花肉')
    expect(chips[0].find('.loss-quick-unit').text()).toBe('kg')
    await chips[0].trigger('click')
    expect(wrapper.get('#wastage-item-name').element.value).toBe('五花肉')
    // 一下就把单位也选好了（省掉一次点击，这正是这一页存在的意义）。
    expect(unitChip(wrapper, 'kg').classes()).toContain('on')
  })

  it('「从备货单选」：品名和单位一起填好，还挂上对应备货品', async () => {
    const wrapper = await mountView(WastageRegisterView, '/workbench/staff/loss')
    await flushPromises()

    // 默认没有弹层（它挂在 body 层，不在表单里）。
    expect(wrapper.find('.loss-picker').exists()).toBe(false)
    await wrapper.get('.loss-link-btn').trigger('click')
    expect(wrapper.find('.loss-picker').exists()).toBe(true)
    // 备货品主数据来的两项都列着，带单位与分类。
    const rows = wrapper.findAll('.loss-picker-item')
    expect(rows).toHaveLength(2)
    expect(rows[0].text()).toContain('五花肉')
    expect(rows[0].text()).toContain('kg')

    // 搜「河」只剩河粉（员工记得住名字就行）。
    await wrapper.get('.loss-picker input[type="search"]').setValue('河')
    expect(wrapper.findAll('.loss-picker-item')).toHaveLength(1)
    await wrapper.get('.loss-picker-item').trigger('click')

    // 弹层关了，物料与单位都填好，来源说得清是哪一条。
    expect(wrapper.find('.loss-picker').exists()).toBe(false)
    expect(wrapper.get('#wastage-item-name').element.value).toBe('河粉')
    expect(unitChip(wrapper, '斤').classes()).toContain('on')
    expect(wrapper.get('.loss-source').text()).toContain('河粉 斤')

    // 提交时把对应备货品一起带上（复盘按它对齐数量）。材料齐了就能提交，
    // 数量只有现场知道 —— 所以弹层只填品名与单位。
    await wrapper.get('input[type="number"]').setValue('2')
    await wrapper.findAll('.loss-reason')[0].trigger('click')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(1)
    expect(post.mock.calls[0][1].prep_item_id).toBe(4)
  })

  it('提交成功后：不滚页面、提示在吸底条里、表单清空但原因留着、焦点回物料框（4.1.7）', async () => {
    const wrapper = await mountView(WastageRegisterView, '/workbench/staff/loss')
    await flushPromises()

    await fillRequired(wrapper)
    await wrapper.get('form').trigger('submit')
    await flushPromises()

    expect(post).toHaveBeenCalledTimes(1)
    // 成功那一声在吸底条里（按钮上方），提交那一刻一定在视野里。
    const actions = wrapper.get('.loss-actions')
    expect(actions.find('.loss-note').exists()).toBe(true)
    expect(actions.get('.loss-note').text()).toContain('已记下')
    // 提交成功后**页面不滚动**（上一版 scrollIntoView 到记录区，连记 5 笔每笔被弹走）。
    expect(Element.prototype.scrollIntoView).not.toHaveBeenCalled()
    // 焦点回物料框，方便连着记下一笔。
    expect(document.activeElement).toBe(wrapper.get('#wastage-item-name').element)
    // 表单清空，但原因/单位留着（连着记同一批损耗不用再点一次）。
    expect(wrapper.get('#wastage-item-name').element.value).toBe('')
    expect(wrapper.get('input[type="number"]').element.value).toBe('')
    expect(wrapper.find('.loss-reason.on').exists()).toBe(true)
    expect(unitChip(wrapper, 'kg').classes()).toContain('on')
    // 模板重拉一次（初始 1 次 + 提交后 1 次）：刚记的组合下一笔就能点。
    const templateLoads = get.mock.calls.filter(([url]) => url === '/api/wastage/templates')
    expect(templateLoads).toHaveLength(2)
  })

  it('提交失败：表单留着、错误上方多一句「再点一次就是重试」（4.3.2）', async () => {
    post.mockRejectedValue(Object.assign(new Error('这台机器暂时连不上'), { status: 500 }))
    const wrapper = await mountView(WastageRegisterView, '/workbench/staff/loss')
    await flushPromises()

    await fillRequired(wrapper)
    await wrapper.get('form').trigger('submit')
    await flushPromises()

    const error = wrapper.get('.loss-actions .loss-error')
    expect(error.text()).toContain('这台机器暂时连不上')
    expect(error.text()).toContain('再点一次就是重试')
    expect(wrapper.get('#wastage-item-name').element.value).toBe('五花肉')
  })

  it('模板删除要二次确认：点 × 先变「确认删」，再点一次才真删（4.4）', async () => {
    const wrapper = await mountView(WastageRegisterView, '/workbench/staff/loss')
    await flushPromises()

    // 第一次点 × 只把按钮换成「确认删」，不发请求。
    await wrapper.get('.loss-chip-x').trigger('click')
    await nextTick()
    expect(del).not.toHaveBeenCalled()
    expect(wrapper.get('.loss-chip-x-confirm').text()).toBe('确认删')

    // 再点一下才真删。
    await wrapper.get('.loss-chip-x-confirm').trigger('click')
    await flushPromises()
    expect(del).toHaveBeenCalledTimes(1)
    expect(del.mock.calls[0][0]).toBe('/api/wastage/templates/1')
    expect(del.mock.calls[0][1]).toEqual({ identity: 'staff' })
  })

  it('模板删除的「确认删」3 秒不点就复位，不会一直挂着（4.4）', async () => {
    const wrapper = await mountView(WastageRegisterView, '/workbench/staff/loss')
    await flushPromises()

    vi.useFakeTimers()
    await wrapper.get('.loss-chip-x').trigger('click')
    await nextTick()
    expect(wrapper.find('.loss-chip-x-confirm').exists()).toBe(true)
    // 3 秒不点就复位：还是那颗 ×，没发请求。
    vi.advanceTimersByTime(3001)
    await nextTick()
    expect(wrapper.find('.loss-chip-x-confirm').exists()).toBe(false)
    expect(wrapper.find('.loss-chip-x').exists()).toBe(true)
    expect(del).not.toHaveBeenCalled()
  })

  it('只有 can_amend 的行才有「改」「撤回」；撤回要行内二次确认（4.2.1/4.2.3）', async () => {
    const wrapper = await mountView(WastageRegisterView, '/workbench/staff/loss')
    await flushPromises()

    // 两条记录里只有 id=2 那一笔可以更正（24h 内、本人的）。
    expect(wrapper.findAll('.loss-item-acts')).toHaveLength(1)
    const acts = wrapper.get('.loss-item-acts')
    expect(acts.findAll('.loss-item-btn').map((node) => node.text())).toEqual(['改', '撤回'])

    await acts.findAll('.loss-item-btn')[1].trigger('click')
    // 撤回是行内二次确认，不是弹窗。
    expect(wrapper.get('.loss-item-btn.is-danger').text()).toBe('确认撤回')
    await wrapper.get('.loss-item-btn.is-danger').trigger('click')
    await flushPromises()

    expect(del).toHaveBeenCalledTimes(1)
    expect(del.mock.calls[0][0]).toBe('/api/wastage/records/2')
    expect(del.mock.calls[0][1]).toEqual({ identity: 'staff' })
    expect(wrapper.findAll('.loss-item')).toHaveLength(1)
    expect(wrapper.findAll('.loss-note').some((node) => node.text().includes('已撤回'))).toBe(true)
  })

  it('点「改」进编辑态：保存修改走 PATCH、成功后退出编辑并重拉列表（4.2.2）', async () => {
    const wrapper = await mountView(WastageRegisterView, '/workbench/staff/loss')
    await flushPromises()

    await wrapper.get('.loss-item-acts .loss-item-btn').trigger('click')
    await flushPromises()
    // 表单切到编辑态：说清正在改哪一笔，主按钮变「保存修改」，多一颗「取消」。
    expect(wrapper.get('.loss-status').text()).toContain('正在改')
    expect(wrapper.get('.loss-actions .btn-primary').text()).toBe('保存修改')
    expect(wrapper.get('.loss-actions').text()).toContain('取消')
    // 照片是现场证据：原记录的留着、不能换（照片入口变成一句静态说明）。
    expect(wrapper.find('.loss-edit-photo').text()).toContain('原记录的 1 张照片保留，不能换')
    expect(wrapper.find('.loss-more-btn.is-static').text()).toBe('照片保留')
    expect(wrapper.find('.loss-shot-add').exists()).toBe(false)
    // 字段回填。
    expect(wrapper.get('#wastage-item-name').element.value).toBe('五花肉')
    expect(wrapper.get('input[type="number"]').element.value).toBe('1.5')
    expect(unitChip(wrapper, 'kg').classes()).toContain('on')

    await wrapper.get('input[type="number"]').setValue('2')
    await wrapper.get('form').trigger('submit')
    await flushPromises()

    expect(patch).toHaveBeenCalledTimes(1)
    const [url, body, params] = patch.mock.calls[0]
    expect(url).toBe('/api/wastage/records/2')
    expect(params).toEqual({ identity: 'staff' })
    expect(body.quantity).toBe(2)
    expect(body.item_name).toBe('五花肉')
    expect(body.unit).toBe('kg')
    expect(body.reason).toBe('spoiled')
    expect(body.wastage_date).toBe('2026-10-17')
    // PATCH 不带照片：照片不可改不可增删。
    expect(body.image_ids).toBeUndefined()
    // 成功：退出编辑、提示「已改好」、列表重拉一次。
    expect(wrapper.find('.loss-status-edit').exists()).toBe(false)
    expect(wrapper.get('.loss-actions .loss-note').text()).toContain('已改好')
    const recordLoads = get.mock.calls.filter(([url2]) => url2 === '/api/wastage/records')
    expect(recordLoads).toHaveLength(2)
  })

  it('编辑态点「取消」退回新建，表单清空', async () => {
    const wrapper = await mountView(WastageRegisterView, '/workbench/staff/loss')
    await flushPromises()

    await wrapper.get('.loss-item-acts .loss-item-btn').trigger('click')
    await flushPromises()
    const cancel = wrapper.findAll('.loss-actions .btn').find((node) => node.text() === '取消')
    await cancel.trigger('click')
    await flushPromises()

    expect(wrapper.find('.loss-status-edit').exists()).toBe(false)
    expect(wrapper.get('.loss-actions .btn-primary').text()).toContain('确认登记')
    expect(wrapper.get('#wastage-item-name').element.value).toBe('')
    expect(patch).not.toHaveBeenCalled()
  })

  it('改这一笔被服务端挡下（409 超过 24 小时）：把服务端的话摆出来（4.2.2）', async () => {
    patch.mockRejectedValue(
      Object.assign(new Error('超过 24 小时了，这一笔不能再改；如果记错了，另记一笔说明'), { status: 409 }),
    )
    const wrapper = await mountView(WastageRegisterView, '/workbench/staff/loss')
    await flushPromises()

    await wrapper.get('.loss-item-acts .loss-item-btn').trigger('click')
    await flushPromises()
    await wrapper.get('input[type="number"]').setValue('2')
    await wrapper.get('form').trigger('submit')
    await flushPromises()

    expect(wrapper.get('.loss-actions .loss-error').text()).toContain('超过 24 小时了')
    // 窗口关了说明列表里的 can_amend 过时了：重拉一次。
    const recordLoads = get.mock.calls.filter(([url]) => url === '/api/wastage/records')
    expect(recordLoads).toHaveLength(2)
  })

  it('草稿：填了一半切走再回来会恢复；提交成功后清掉（4.3.1）', async () => {
    const first = await mountView(WastageRegisterView, '/workbench/staff/loss')
    await flushPromises()
    await first.get('#wastage-item-name').setValue('五花肉')
    await first.get('input[type="number"]').setValue('1.5')
    await flushPromises()

    const stored = JSON.parse(window.localStorage.getItem(DRAFT_KEY))
    expect(stored.item_name).toBe('五花肉')
    // input[type=number] 的 v-model 会把值转成数字，草稿里就是数字。
    expect(stored.quantity).toBe(1.5)
    expect(stored.day).toBe('2026-10-17')
    first.unmount()

    const second = await mountView(WastageRegisterView, '/workbench/staff/loss')
    await flushPromises()
    expect(second.get('#wastage-item-name').element.value).toBe('五花肉')
    expect(second.get('input[type="number"]').element.value).toBe('1.5')
    expect(second.find('.loss-draft').exists()).toBe(true)
    expect(second.get('.loss-draft').text()).toContain('上次没提交完的那一笔已恢复')

    await unitChip(second, 'kg').trigger('click')
    await second.findAll('.loss-reason')[0].trigger('click')
    await second.get('form').trigger('submit')
    await flushPromises()
    expect(window.localStorage.getItem(DRAFT_KEY)).toBe(null)
  })

  it('从备货计划带过来：预填物料与单位、显示来源、数量留空（4.5）', async () => {
    const wrapper = await mountView(WastageRegisterView, '/workbench/staff/loss', 'staff', {
      from: 'prep',
      item: '五花肉',
      unit: 'kg',
    })
    await flushPromises()

    expect(wrapper.get('#wastage-item-name').element.value).toBe('五花肉')
    expect(unitChip(wrapper, 'kg').classes()).toContain('on')
    // 数量必须现场确认：带过来的不带数量。
    expect(wrapper.get('input[type="number"]').element.value).toBe('')
    const source = wrapper.get('.loss-source')
    expect(source.text()).toContain('从备货计划带过来：五花肉 kg')
  })

  it('备货计划的单位不在损耗清单里（条/底/板/碗）：落到「其他…」带走，不丢（4.5 + Lead 边界）', async () => {
    const wrapper = await mountView(WastageRegisterView, '/workbench/staff/loss', 'staff', {
      from: 'prep',
      item: '鸭肠',
      unit: '条',
    })
    await flushPromises()

    expect(wrapper.get('#wastage-item-name').element.value).toBe('鸭肠')
    expect(unitChip(wrapper, '其他…').classes()).toContain('on')
    expect(wrapper.get('.loss-unit-custom').element.value).toBe('条')
    expect(wrapper.get('.loss-source').text()).toContain('从备货计划带过来：鸭肠 条')

    await wrapper.get('input[type="number"]').setValue('3')
    await wrapper.findAll('.loss-reason')[0].trigger('click')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(post.mock.calls[0][1].unit).toBe('条')
  })

  it('备货计划的单位在清单里但不在前六颗（瓶/包/斤）：补一颗并选中，不落到「其他…」（4.5 + Lead 边界）', async () => {
    const wrapper = await mountView(WastageRegisterView, '/workbench/staff/loss', 'staff', {
      from: 'prep',
      item: '冰糖',
      unit: '瓶',
    })
    await flushPromises()

    // 瓶在 units 里、但排在第七，默认六颗里没有它：要补一颗出来，且是选中态。
    const chip = unitChip(wrapper, '瓶')
    expect(chip).toBeTruthy()
    expect(chip.classes()).toContain('on')
    expect(wrapper.find('.loss-unit-custom').exists()).toBe(false)
    expect(wrapper.get('.loss-source').text()).toContain('从备货计划带过来：冰糖 瓶')

    await wrapper.get('input[type="number"]').setValue('2')
    await wrapper.findAll('.loss-reason')[0].trigger('click')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(post.mock.calls[0][1].unit).toBe('瓶')
  })

  it('别的来源的 query 不预填（只认 from=prep）', async () => {
    const wrapper = await mountView(WastageRegisterView, '/workbench/staff/loss', 'staff', {
      from: 'hygiene',
      item: '五花肉',
      unit: 'kg',
    })
    await flushPromises()
    expect(wrapper.get('#wastage-item-name').element.value).toBe('')
    expect(wrapper.find('.loss-source').exists()).toBe(false)
  })

  it('同页的店长档（管理端会话）声明 admin，而不是员工', async () => {
    const wrapper = await mountView(WastageRegisterView, '/workbench/staff/loss', 'super')
    await flushPromises()

    expect(get.mock.calls.map(([url]) => url)).toEqual([
      '/api/wastage/meta',
      '/api/wastage/templates',
      '/api/wastage/suggestions',
      '/api/wastage/records',
      // 「对应备货品」的候选项来自备货品主数据（同一道「任一身份」门，不新开权限）。
      '/api/prep-plan/items',
    ])
    for (const [, params] of get.mock.calls) {
      expect(params).toMatchObject({ identity: 'admin' })
    }
  })
})

describe('损耗分析页（管理端）', () => {
  beforeEach(() => {
    get.mockImplementation((url) => {
      if (url === '/api/wastage/meta') return Promise.resolve(META)
      if (url === '/api/wastage/statistics') return Promise.resolve(STATS)
      if (url === '/api/wastage/records') return Promise.resolve(RECORDS)
      if (url === '/api/prep-plan/items') {
        return Promise.resolve({
          success: true,
          items: [
            { id: 3, item_name: '五花肉', unit: 'kg', station: 'shulong', kind: 'bought', category: '原料' },
            { id: 4, item_name: '河粉', unit: '斤', station: 'shulong', kind: 'made', category: '半成品' },
          ],
        })
      }
      return Promise.resolve({})
    })
  })

  it('画的是服务端给的数字：总笔数 / 物料种类 / 原因分布 / 物料排行 / 明细', async () => {
    const wrapper = await mountView(WastageAnalysisView, '/workbench/kitchen/loss')
    await flushPromises()

    expect(get.mock.calls[0][0]).toBe('/api/wastage/meta')
    const statsCall = get.mock.calls.find(([url]) => url === '/api/wastage/statistics')
    expect(statsCall[1]).toEqual({ month: '2026-10' })

    const text = wrapper.text()
    expect(text).toContain('7')
    expect(text).toContain('3')
    expect(text).toContain('变质腐败')
    expect(text).toContain('五花肉')
    expect(wrapper.findAll('.loss-item')).toHaveLength(2)

    // 原因分布条是 SVG 的属性（不是内联样式）：宽度直接是服务端给的百分比。
    const fills = wrapper.findAll('.loss-bar-fill')
    expect(fills.map((node) => node.attributes('width'))).toEqual(['57', '43'])
  })

  it('明细的范围快捷项换的是请求参数（这个月 / 近30天 / 全部）', async () => {
    const wrapper = await mountView(WastageAnalysisView, '/workbench/kitchen/loss')
    await flushPromises()

    const detailCalls = () => get.mock.calls.filter(([url]) => url === '/api/wastage/records')
    expect(detailCalls().at(-1)[1].start_date).toBe('2026-10-01')
    expect(detailCalls().at(-1)[1].end_date).toBe('2026-10-31')

    await wrapper.findAll('.loss-mode')[1].trigger('click')
    await flushPromises()
    expect(detailCalls().at(-1)[1].start_date).toBe('2026-09-18')
    expect(detailCalls().at(-1)[1].end_date).toBe('2026-10-17')

    await wrapper.findAll('.loss-mode')[3].trigger('click')
    await flushPromises()
    // 「全部」不带日期：服务端那一侧不加范围条件。
    expect(detailCalls().at(-1)[1].start_date).toBe('')
    expect(detailCalls().at(-1)[1].end_date).toBe('')
  })

  it('页头那颗「去登记一笔」指着员工端那一页', async () => {
    const wrapper = await mountView(WastageAnalysisView, '/workbench/kitchen/loss')
    await flushPromises()
    expect(wrapper.get('.loss-head a').attributes('href')).toBe('/workbench/staff/loss')
  })
})
