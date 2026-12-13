// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import HygieneRosterView from '../HygieneRosterView.vue'
import {
  ADMIN_CAP_STAFF_DEFS,
  ADMIN_CAP_SUPERVISOR_ONLY_DEFS,
} from '../../../utils/adminCaps'

/**
 * 花名册的「管理权限」（2026-10 改版：动作搬进编辑抽屉）。
 *
 * 三件事在这一组里压死：
 * 1. **管理权限可勾的只有员工端真有执行点的十项**（厨房采购单独一勾）；只读那七项
 *    **整块不渲染** —— 名字、说明、连 `title` 都不给（design §3.4）。页面不显示 ≠ 键可以抹掉，
 *    见第 4 条。
 * 2. **「管理权限」是开关**（2026-11-17 用户裁定）：关着时下面十项灰掉不可勾，关掉会
 *    清空已勾的项；厨房采购是独立的一勾，普通员工也能直接勾，不受这个开关管（ADR 0158）。
 *    开关只活在草稿里，页面仍不 PATCH `permission`（服务端按 admin_caps 派生标签）。
 * 3. **勾选不发请求**：点「保存」才发**一次** PATCH，`admin_caps` 是整组（归一化成契约顺序），
 *    并且必须把库里只读七项已有的值原样带回 —— 整组替换少带一个就是静默删权限。
 */
const ROW = {
  id: 11,
  name: '张三',
  phone: '13800000000',
  job_title: '案板',
  permission: '普通员工',
  admin_caps: [],
  approved: true,
  resigned: false,
  resigned_at: null,
  created_at: '2026-10-07T14:32:11+08:00',
  id_card_no: '110101199003077213',
  health_cert_date: '2025-12-01',
  health_cert_expires_on: '2026-12-01',
  health_cert_state: 'ok',
  health_cert_days_left: 40,
  base_salary: 6000,
  hire_date: '2026-01-01',
  profile_incomplete: false,
}

function jsonResponse(data, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: new Headers({ 'content-type': 'application/json' }),
    json: async () => data,
  }
}

/** 服务端那一份名单：PATCH 之后 GET 回的就是它（用来验"草稿跟着服务端走"）。 */
let rows = [ROW]
let patchCalls = []
/** 保存中那一次请求挂住不返回：用来验"保存中禁用"。 */
let patchGate = null
let patchGateRelease = () => {}

function serverRow(overrides = {}) {
  return { ...ROW, ...overrides }
}

beforeEach(() => {
  rows = [serverRow()]
  patchCalls = []
  patchGate = null
  vi.stubGlobal('fetch', vi.fn(async (url, options = {}) => {
    const path = String(url).split('?')[0]
    const method = (options.method || 'GET').toUpperCase()
    if (method === 'PATCH') {
      patchCalls.push({ path, body: JSON.parse(options.body) })
      if (patchGate) await patchGate
      // 服务端说了算：这里故意只留其中一项，草稿必须跟着它走。
      rows = [serverRow({ admin_caps: ['daily_review'] })]
      return jsonResponse({ employee: rows[0] })
    }
    if (path === '/api/hygiene/admin/roster') {
      return jsonResponse({ employees: rows, zones: [] })
    }
    return jsonResponse({})
  }))
})

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

async function mountRoster() {
  const wrapper = mount(HygieneRosterView, { global: { plugins: [createPinia()] } })
  await flushPromises()
  await flushPromises()
  return wrapper
}

/** 点列表行打开抽屉（改版后批准与保存都在抽屉里）。 */
async function openDrawer(wrapper) {
  await wrapper.get('.roster-row').trigger('click')
  await flushPromises()
}

const MANAGEMENT_DEFS = ADMIN_CAP_STAFF_DEFS.filter((cap) => cap.key !== 'purchase')

function capBoxes(wrapper) {
  return wrapper.findAll('.roster-cap [role="checkbox"]')
}

function saveButton(wrapper) {
  return wrapper.findAll('button').find((node) => node.text() === '保存')
}

describe('花名册 · 管理权限（抽屉）', () => {
  it('可勾的管理权限是员工端真正生效的十项；厨房采购单独一勾，普通员工也能直接勾', async () => {
    const wrapper = await mountRoster()
    await openDrawer(wrapper)

    // 抽屉里一个 `<select>` 都没有：上面那个是开关，不是下拉。
    expect(wrapper.findAll('select')).toHaveLength(0)
    expect(wrapper.text()).toContain('管理权限')
    expect(wrapper.text()).toContain('普通员工')
    // 普通员工（admin_caps 为空）：管理权限的具体权限整块不渲染，但厨房采购始终可勾。
    expect(wrapper.findAll('.roster-caps')).toHaveLength(0)
    expect(wrapper.text()).not.toContain('具体权限')
    const purchase = wrapper.get('.roster-purchase [role="checkbox"]')
    expect(purchase.attributes('aria-checked')).toBe('false')
    expect(purchase.attributes('disabled')).toBeUndefined()

    // 打开开关才轮到勾管理权限。
    await wrapper.get('.roster-cap-toggle-input').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('管理员')
    expect(wrapper.findAll('.roster-cap').map((node) => node.text()))
      .toEqual(MANAGEMENT_DEFS.map((item) => item.label))
    expect(capBoxes(wrapper)).toHaveLength(10)
    expect(capBoxes(wrapper).every((box) => box.attributes('disabled') === undefined)).toBe(true)
    // 只是打开开关、一项没勾：提示出来（这种草稿保存后仍是普通员工）。
    expect(wrapper.text()).toContain('勾一项才算管理员')

    wrapper.unmount()
  })

  it('关掉开关会把已勾的具体权限一起清空，保存后回到普通员工', async () => {
    rows = [serverRow({ admin_caps: ['daily_review', 'fix'] })]
    const wrapper = await mountRoster()
    await openDrawer(wrapper)

    expect(capBoxes(wrapper).filter((box) => box.attributes('aria-checked') === 'true')).toHaveLength(2)
    expect(wrapper.text()).toContain('管理员')

    await wrapper.get('.roster-cap-toggle-input').trigger('click')
    await flushPromises()

    // 关掉后具体权限整块消失；再打开回来，之前勾的两项已经清空。
    expect(wrapper.findAll('.roster-caps')).toHaveLength(0)
    expect(wrapper.text()).toContain('普通员工')
    await wrapper.get('.roster-cap-toggle-input').trigger('click')
    await flushPromises()
    expect(capBoxes(wrapper).filter((box) => box.attributes('aria-checked') === 'true')).toHaveLength(0)

    await saveButton(wrapper).trigger('click')
    await flushPromises()
    expect(patchCalls).toHaveLength(1)
    expect(patchCalls[0].body.admin_caps).toEqual([])

    wrapper.unmount()
  })

  it('只读七项整块不渲染：名字、说明、连 title 都不出现', async () => {
    const wrapper = await mountRoster()
    await openDrawer(wrapper)
    // 普通员工时具体权限整块不显示，先开成管理员再看渲染出来的内容。
    await wrapper.get('.roster-cap-toggle-input').trigger('click')
    await flushPromises()

    // 只看「管理权限」那一块（整页里「花名册」这四个字到处都是 —— 页面标题、分组名、
    // 页头的落点都是它，拿整页 HTML 判那个名字必然误红）。
    const capsBlock = wrapper.get('.roster-caps').html()
    for (const cap of ADMIN_CAP_SUPERVISOR_ONLY_DEFS) {
      expect(capsBlock).not.toContain(cap.label)
      expect(capsBlock).not.toContain(cap.note)
    }
    expect(wrapper.find('.roster-caps-readonly').exists()).toBe(false)

    wrapper.unmount()
  })

  it('三个勾一次改完只在本地，点「保存」才发一次 PATCH（整组、按契约顺序、不含 permission）', async () => {
    const wrapper = await mountRoster()
    await openDrawer(wrapper)
    // 普通员工默认勾不动，先把自己开成管理员。
    await wrapper.get('.roster-cap-toggle-input').trigger('click')
    await flushPromises()
    const boxes = capBoxes(wrapper)

    // 故意与契约顺序反着勾：先「整改单」（第 3 项）再「日常验收」（第 1 项）。
    await boxes[2].trigger('click')
    await boxes[0].trigger('click')
    await flushPromises()

    // 勾选期间一个请求都不该发。
    expect(patchCalls).toHaveLength(0)

    await saveButton(wrapper).trigger('click')
    await flushPromises()

    expect(patchCalls).toHaveLength(1)
    expect(patchCalls[0].path).toBe('/api/hygiene/admin/roster/11')
    // 整组替换 + 归一化：顺序按契约（不是勾选顺序），别的字段照旧一起发。
    expect(patchCalls[0].body.admin_caps).toEqual(['daily_review', 'fix'])
    expect(patchCalls[0].body).toMatchObject({ name: '张三', job_title: '案板' })
    // `permission` 不再由页面写（服务端按开关派生）。
    expect(patchCalls[0].body).not.toHaveProperty('permission')

    wrapper.unmount()
  })

  it('库里若已存着只读七项的值，保存时原样带回，不静默抹掉', async () => {
    // 历史数据（这七项从来没有可勾的界面，但键保留着，库里可能有值）。
    rows = [serverRow({ admin_caps: ['daily_review', 'data', 'boards'] })]
    const wrapper = await mountRoster()
    await openDrawer(wrapper)

    // 界面上看不见 data / boards 的勾。
    expect(capBoxes(wrapper)).toHaveLength(10)

    // 再加一项「专项验收」，然后保存。
    await capBoxes(wrapper)[1].trigger('click')
    await flushPromises()
    await saveButton(wrapper).trigger('click')
    await flushPromises()

    // 整组替换里必须仍带着 data / boards：少一个就是静默删权限。
    expect(patchCalls).toHaveLength(1)
    expect(patchCalls[0].body.admin_caps)
      .toEqual(['daily_review', 'deep_review', 'boards', 'data'])

    wrapper.unmount()
  })

  it('保存中开关禁用，成功后草稿同步成服务端返回值，并给一次 role="status" 的反馈', async () => {
    const wrapper = await mountRoster()
    await openDrawer(wrapper)
    await wrapper.get('.roster-cap-toggle-input').trigger('click')
    await flushPromises()
    await capBoxes(wrapper)[2].trigger('click')
    await flushPromises()

    patchGate = new Promise((resolve) => { patchGateRelease = resolve })
    await saveButton(wrapper).trigger('click')
    await flushPromises()
    expect(capBoxes(wrapper)[2].attributes('disabled')).toBeDefined()

    patchGateRelease()
    await flushPromises()
    await flushPromises()

    // 服务端只回了 daily_review：界面跟着它走，不再是我勾的那一项。
    expect(patchCalls).toHaveLength(1)
    const boxes = capBoxes(wrapper)
    expect(boxes[0].attributes('aria-checked')).toBe('true')
    expect(boxes[2].attributes('aria-checked')).toBe('false')
    expect(boxes[0].attributes('disabled')).toBeUndefined()

    // 保存成功要有一次可见反馈（真机实测：原来页面上什么都不变）。
    const hint = wrapper.get('.roster-saved')
    expect(hint.attributes('role')).toBe('status')
    expect(hint.text()).toBe('已保存')

    wrapper.unmount()
  })

  it('行内标签的项数只数员工端真正生效的十项（超管专属七项不计入）', async () => {
    rows = [serverRow({
      permission: '管理员',
      admin_caps: ['daily_review', 'fix', 'data', 'boards'],
    })]
    const wrapper = await mountRoster()

    const chip = wrapper.get('.roster-chip')
    expect(chip.text()).toBe('管理员 · 2 项')
    expect(chip.attributes('title')).toBe('员工能力与管理权限的实际项数')

    wrapper.unmount()
  })

  it('边缘情况照实显示「管理员 · 0 项」：标签派生为管理员，但一项可用的都没有', async () => {
    rows = [serverRow({ permission: '管理员', admin_caps: ['data', 'clock'] })]
    const wrapper = await mountRoster()

    expect(wrapper.get('.roster-chip').text()).toBe('管理员 · 0 项')

    wrapper.unmount()
  })

  it('普通员工不看项数：写「普通员工 · 无」', async () => {
    const wrapper = await mountRoster()

    expect(wrapper.get('.roster-chip').text()).toBe('普通员工 · 无')

    wrapper.unmount()
  })

  it('只勾厨房采购时不算管理员：行内写「员工能力 · 1 项」，抽屉里仍可直接改', async () => {
    rows = [serverRow({ permission: '普通员工', admin_caps: ['purchase'] })]
    const wrapper = await mountRoster()

    const chip = wrapper.get('.roster-chip')
    expect(chip.text()).toBe('员工能力 · 1 项')
    expect(chip.attributes('title')).toBe('员工能力与管理权限的实际项数')

    await openDrawer(wrapper)
    const purchase = wrapper.get('.roster-purchase [role="checkbox"]')
    expect(purchase.attributes('aria-checked')).toBe('true')
    expect(purchase.attributes('disabled')).toBeUndefined()
    // 管理权限一项都没有：开关关着，具体权限整块不显示。
    expect(wrapper.findAll('.roster-caps')).toHaveLength(0)

    wrapper.unmount()
  })

  it('普通员工不用先开管理权限，勾上厨房采购就能保存', async () => {
    const wrapper = await mountRoster()
    await openDrawer(wrapper)

    await wrapper.get('.roster-purchase [role="checkbox"]').trigger('click')
    await flushPromises()
    expect(patchCalls).toHaveLength(0)

    await saveButton(wrapper).trigger('click')
    await flushPromises()

    expect(patchCalls).toHaveLength(1)
    expect(patchCalls[0].body.admin_caps).toEqual(['purchase'])
    expect(patchCalls[0].body).not.toHaveProperty('permission')
    expect(patchCalls[0].body).not.toHaveProperty('purchase_enabled')

    wrapper.unmount()
  })
})
