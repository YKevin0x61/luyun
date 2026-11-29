// @vitest-environment jsdom
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'

const here = dirname(fileURLToPath(import.meta.url))
const view = readFileSync(join(here, '../HolidayCalendarView.vue'), 'utf8')
const grid = readFileSync(join(here, '../../../utils/holidayCalendar.js'), 'utf8')
const pageRoutes = readFileSync(join(here, '../../../router/pageRoutes.json'), 'utf8')
const router = readFileSync(join(here, '../../../router/index.js'), 'utf8')
const mainPy = readFileSync(join(here, '../../../../../main.py'), 'utf8')

/** 这一页只读自己那三条接口（`src/api/client.js` 的 `api`），所以取数只要一个 fetch 桩。 */
function jsonResponse(data) {
  return {
    ok: true,
    status: 200,
    headers: new Headers({ 'content-type': 'application/json' }),
    json: async () => data,
  }
}

describe('节假日日历（考勤表导出 票 02）', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('页面真的挂得起来（不白屏）：一屏只画当月，已标记的那天写着节名', async () => {
    // 打开就是今年这个月，桩跟着当月给一天 —— 写死 2026 会在换年之后变成「一格都没标」。
    const now = new Date()
    const year = now.getFullYear()
    const month = now.getMonth() + 1
    const day = `${year}-${String(month).padStart(2, '0')}-15`
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => jsonResponse({ year, days: [{ day, name: '国庆' }] })),
    )

    const View = (await import('../HolidayCalendarView.vue')).default
    const wrapper = mount(View)
    await flushPromises()

    // 面板头就是「今年 10 月」，格子里只有这一个月的日子（不是 12 个月）。
    expect(wrapper.find('.hMonthNow').text()).toBe(`${year} 年 ${month} 月`)
    expect(wrapper.findAll('button.hCell')).toHaveLength(
      new Date(year, month, 0).getDate(),
    )
    const marked = wrapper.findAll('.hCell.is-marked')
    expect(marked).toHaveLength(1)
    expect(marked[0].text()).toContain('国庆')
    expect(marked[0].text()).toContain('15')
    wrapper.unmount()
  })

  it('面板头左右箭头翻月，1 月往左回到上一年 12 月', async () => {
    const now = new Date()
    const year = now.getFullYear()
    const month = now.getMonth() + 1
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({ year, days: [] })))

    const View = (await import('../HolidayCalendarView.vue')).default
    const wrapper = mount(View)
    await flushPromises()

    expect(wrapper.findAll('.hNav')).toHaveLength(2)

    const expected = (step) => {
      const index = year * 12 + (month - 1) + step
      return `${Math.floor(index / 12)} 年 ${(index % 12) + 1} 月`
    }
    const prev = () => wrapper.find('[aria-label="上个月"]')
    const next = () => wrapper.find('[aria-label="下个月"]')

    await prev().trigger('click')
    await flushPromises()
    expect(wrapper.find('.hMonthNow').text()).toBe(expected(-1))

    await next().trigger('click')
    await next().trigger('click')
    await flushPromises()
    expect(wrapper.find('.hMonthNow').text()).toBe(expected(1))
    wrapper.unmount()
  })

  it('三处页面清单都登记了这一页（人事组、管理端专属、直连不 404）', () => {
    const row = JSON.parse(pageRoutes).pages.find(
      (item) => item.path === '/workbench/hr/attendance/holidays',
    )
    expect(row).toBeTruthy()
    expect(row.title).toBe('节假日日历')
    expect(row.group).toBe('hr')
    expect(row.audience).toBe('admin')
    expect(row.public).toBe(false)

    // 节假日是考勤域的子 tab：父路由是 /workbench/hr/attendance，不再单独走工厂。
    expect(router).toContain("path: '/workbench/hr/attendance/holidays'")
    expect(router).toContain("views/hr/HolidayCalendarView.vue")
    expect(mainPy).toContain('"/workbench/hr/attendance/holidays"')
  })

  it('只打自己那三条路由，且都在考勤日历那一个前缀下', () => {
    expect(view).toMatch(/api\.get\(PATH, \{ year: year\.value \}\)/)
    expect(view).toMatch(/api\.put\(`\$\{PATH\}\/\$\{day\}`/)
    expect(view).toMatch(/api\.delete\(`\$\{PATH\}\/\$\{day\}`\)/)
    expect(view).toMatch(/const PATH = '\/api\/attendance\/holidays'/)

    const calls = [...view.matchAll(/api\.(?:get|post|put|delete)\(\s*([^)]*)/g)].map(
      (match) => match[1],
    )
    expect(calls).toHaveLength(3)
    for (const call of calls) expect(call).toContain('PATH')
  })

  it('标记与取消走服务端的同一份判据，成功后按年重读（不用刷新页面）', () => {
    // 名称的规则（1~20 字）只有 `utils/holidayCalendar.js` 一处实现，页面不另抄。
    expect(view).toMatch(/nameError\(/)
    expect(grid).toMatch(/MAX_HOLIDAY_NAME = 20/)
    // 每次写完都重读这一年：页面上看到的立刻就是新的。
    expect(view.match(/await load\(\)/g).length).toBeGreaterThanOrEqual(3)
    // 取消标记是页面上的一颗按钮（验收 4）。
    expect(view).toContain('取消标记')
  })

  it('点一天后编辑带出现在日历下面（同一张面板、网格之后）', async () => {
    const year = new Date().getFullYear()
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({ year, days: [] })))

    const View = (await import('../HolidayCalendarView.vue')).default
    const wrapper = mount(View)
    await flushPromises()

    expect(wrapper.find('.hEditorBar').exists()).toBe(false)
    await wrapper.find('button.hCell').trigger('click')
    await flushPromises()

    const panel = wrapper.find('.hPanel')
    expect(panel.find('.hEditorBar').exists()).toBe(true)
    // 顺序：网格在前、编辑带在后 —— 用户裁定编辑带挂在日历下面，不压在上面。
    const html = panel.html()
    expect(html.indexOf('hGrid')).toBeLessThan(html.indexOf('hEditorBar'))
    wrapper.unmount()
  })

  it('一屏一个月：网格按 year/month 取当月，已标记的那天把节的名字写在格子里', () => {
    expect(view).toMatch(/monthGrid\(year\.value, month\.value\)/)
    expect(view).toMatch(/holidayMap\(body\.days\)/)
    expect(view).toMatch(/\{\{ marked\[day\] \}\}/)
    // 一天一格、格子可点（点一天就标记 / 取消那一天的判据在 `pick`）。
    expect(view).toMatch(/@click="pick\(day\)"/)
    expect(view).toMatch(/function pick\(day\)/)
    expect(view).toMatch(/v-if="marked\[day\]"/)
  })

  it('页面里没有写死的年度节假日表（日期与节名都由接口给）', () => {
    // 一天都不许写死：`2026-10-01` 这种字面量出现在页面上就是第二份真相。
    expect(view).not.toMatch(/'20\d\d-\d\d-\d\d'/)
    // 也没有「某年有哪些节」的常量：节名只从接口来（格子里那个 `marked[day]`）。
    expect(view).not.toMatch(/'(国庆|春节|元旦|中秋|清明|端午)'/)
    // 「国庆」在这份源码里只作为输入框的示例文案出现，不是数据。
    expect(view).toContain('placeholder="比如：国庆"')
  })

  it('影响面常显在网格上方，不用先展开「怎么用」', async () => {
    const year = new Date().getFullYear()
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({ year, days: [] })))

    const View = (await import('../HolidayCalendarView.vue')).default
    const wrapper = mount(View)
    await flushPromises()

    expect(wrapper.get('.hNotice').text()).toContain('补休、加班的口径只认这里')
    // 整年空白时给的是「一年还一天都没标」，不是按月那条。
    expect(wrapper.find('.hEmptyLine').exists()).toBe(true)
    expect(wrapper.find('.hMonthHint').exists()).toBe(false)
    wrapper.unmount()
  })

  it('整年标过、当月空白：网格上方提示「点下面任意一天」', async () => {
    const now = new Date()
    const year = now.getFullYear()
    // 挑一个肯定不是当月的日子，只让「全年已标」有数。
    const other = now.getMonth() === 0 ? `${year}-12-01` : `${year}-01-01`
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => jsonResponse({ year, days: [{ day: other, name: '元旦' }] })),
    )

    const View = (await import('../HolidayCalendarView.vue')).default
    const wrapper = mount(View)
    await flushPromises()

    expect(wrapper.get('.hMonthHint').text()).toContain('这个月还没有标记')
    wrapper.unmount()
  })

  it('取消标记先弹确认框，确认之后才发 DELETE', async () => {
    const now = new Date()
    const year = now.getFullYear()
    const month = now.getMonth() + 1
    const day = `${year}-${String(month).padStart(2, '0')}-15`
    const calls = []
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url, init = {}) => {
        const method = init.method || 'GET'
        calls.push({ url: String(url), method })
        if (method === 'GET') return jsonResponse({ year, days: [{ day, name: '国庆' }] })
        return jsonResponse({ ok: true })
      }),
    )

    const View = (await import('../HolidayCalendarView.vue')).default
    const wrapper = mount(View)
    await flushPromises()

    await wrapper.get('.hCell.is-marked').trigger('click')
    await flushPromises()
    const cancelBtn = wrapper
      .findAll('.hEditorBar button')
      .find((button) => button.text() === '取消标记')
    expect(cancelBtn).toBeTruthy()

    await cancelBtn.trigger('click')
    await flushPromises()
    expect(wrapper.find('.modal-box').exists()).toBe(true)
    expect(wrapper.get('.modal-box').text()).toContain('取消这一天的法定节假日')
    expect(calls.filter((call) => call.method === 'DELETE')).toHaveLength(0)

    await wrapper.get('.modal-footer .btn-danger').trigger('click')
    await flushPromises()
    const deletes = calls.filter((call) => call.method === 'DELETE')
    expect(deletes).toHaveLength(1)
    expect(deletes[0].url).toContain(`/api/attendance/holidays/${day}`)
    wrapper.unmount()
  })
})
