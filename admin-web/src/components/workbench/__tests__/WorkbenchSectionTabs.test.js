// @vitest-environment jsdom
import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import WorkbenchSectionTabs from '../WorkbenchSectionTabs.vue'

// 页内模块 tab 是 2026-11-29 人事四个域共用的那颗分段控件（备货计划也用同一颗）。
// 它只负责画：身份过滤在调用方做；这里压三件事 —— 只有一项时整条不出现、
// 当前项只认精确地址（域根不能给子 tab 一起点亮）、待办角标读得出数字。
const TABS = [
  { to: '/workbench/hr/scheduling', label: '月历' },
  { to: '/workbench/hr/scheduling/inbox', label: '待办', badge: 3, badgeLabel: '条待批' },
  { to: '/workbench/hr/scheduling/shifts', label: '班次表' },
]

const ROUTES = [
  { path: '/workbench/hr/scheduling', component: { template: '<div>月历</div>' } },
  { path: '/workbench/hr/scheduling/inbox', component: { template: '<div>待办</div>' } },
  { path: '/workbench/hr/scheduling/shifts', component: { template: '<div>班次表</div>' } },
]

async function mountAt(path, props = {}) {
  const router = createRouter({ history: createMemoryHistory(), routes: ROUTES })
  await router.push(path)
  await router.isReady()
  return mount(WorkbenchSectionTabs, {
    props: { tabs: TABS, ariaLabel: '排班', ...props },
    global: { plugins: [router] },
  })
}

describe('页内模块 tab', () => {
  it('只有一项时整条不渲染：培训域不套第二层横条', async () => {
    const wrapper = await mountAt('/workbench/hr/training', { tabs: [{ to: '/workbench/hr/training', label: '培训' }] })
    expect(wrapper.find('.wst-row').exists()).toBe(false)
    expect(wrapper.find('.wst-tabs').exists()).toBe(false)
  })

  it('当前项只认精确地址：站在待办上，月历那条父路径不跟着点亮', async () => {
    const wrapper = await mountAt('/workbench/hr/scheduling/inbox')
    const links = wrapper.findAll('.wst-tab')
    expect(links.map((link) => link.attributes('href'))).toEqual([
      '/workbench/hr/scheduling',
      '/workbench/hr/scheduling/inbox',
      '/workbench/hr/scheduling/shifts',
    ])
    expect(links[1].classes()).toContain('is-on')
    expect(links[1].attributes('aria-current')).toBe('page')
    expect(links[0].classes()).not.toContain('is-on')
    expect(links[0].attributes('aria-current')).toBeUndefined()
    expect(wrapper.get('nav').attributes('aria-label')).toBe('排班')
  })

  it('待办角标：数字画在 tab 里，读屏读到的是「待办，3 条待批」', async () => {
    const wrapper = await mountAt('/workbench/hr/scheduling/inbox')
    const links = wrapper.findAll('.wst-tab')
    expect(links[1].attributes('aria-label')).toBe('待办，3 条待批')
    expect(links[1].get('.wst-badge').text()).toBe('3')
    expect(links[1].get('.wst-badge').attributes('aria-hidden')).toBe('true')
    expect(links[0].attributes('aria-label')).toBeUndefined()
    expect(links[0].find('.wst-badge').exists()).toBe(false)
  })

  it('宽档跟着内容走：排班 / 考勤加 is-wide，花名册通栏加 is-full，备货计划保持默认', async () => {
    const wide = await mountAt('/workbench/hr/scheduling', { wide: true })
    expect(wide.get('.wst-row').classes()).toContain('is-wide')
    const full = await mountAt('/workbench/hr/employees', { full: true })
    expect(full.get('.wst-row').classes()).toContain('is-full')
    const normal = await mountAt('/workbench/hr/scheduling')
    expect(normal.get('.wst-row').classes()).not.toContain('is-wide')
    expect(normal.get('.wst-row').classes()).not.toContain('is-full')
  })
})