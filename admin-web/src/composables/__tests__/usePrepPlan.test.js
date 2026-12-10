// @vitest-environment jsdom
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'

vi.mock('../../api/client', () => ({
  api: { get: vi.fn(), post: vi.fn(), patch: vi.fn() },
}))

const { api } = await import('../../api/client')
const { usePrepPlan } = await import('../usePrepPlan.js')

const TODAY = {
  plan_day: '2026-10-22',
  window: { start: '2026-10-22T08:00:00+08:00', end: '2026-10-22T21:30:00+08:00', closed: false },
  staff: false,
  staff_station: null,
  needs_station_pick: false,
  remaining_count: 2,
  stations: [
    { id: '熟笼', label: '熟笼' },
    { id: '西饼', label: '西饼' },
  ],
  entries: [
    {
      id: 1,
      prep_item_id: 11,
      item_name: '虾饺馅',
      unit: '份',
      station: 'shulong',
      position: '熟笼',
      kind: 'made',
      category: '半成品',
      horizon_hours: 24,
      suggested_qty: 80,
      final_qty: 80,
      qty_source: 'suggested',
      done_at: null,
      history: [],
    },
    {
      id: 2,
      prep_item_id: 12,
      item_name: '河粉',
      unit: '斤',
      station: 'shulong',
      position: '熟笼',
      kind: 'bought',
      category: '原料',
      horizon_hours: 48,
      suggested_qty: 20,
      final_qty: 20,
      qty_source: 'suggested',
      done_at: null,
      history: [],
    },
    {
      id: 3,
      prep_item_id: 13,
      item_name: '蛋挞盏',
      unit: '个',
      station: 'xibing',
      position: '西饼',
      kind: 'made',
      category: '半成品',
      horizon_hours: 24,
      suggested_qty: 30,
      final_qty: 30,
      qty_source: 'suggested',
      done_at: '2026-10-22T09:00:00+08:00',
      history: [],
    },
  ],
}

beforeEach(() => {
  setActivePinia(createPinia())
  api.get.mockReset()
  api.post.mockReset()
  api.patch.mockReset()
  api.get.mockImplementation(async (path) => {
    if (path === '/api/prep-plan/today') return TODAY
    return {}
  })
})

describe('岗位页签与分类分段', () => {
  it('按岗位分组、带剩余计数，默认落在第一个还有待办项岗位', async () => {
    const plan = usePrepPlan()
    await plan.load()

    expect(plan.state.value).toBe('ready')
    expect(plan.stationTabs.value.map((tab) => [tab.id, tab.remaining])).toEqual([
      ['熟笼', 2],
      ['西饼', 0],
    ])
    expect(plan.activeStation.value).toBe('熟笼')
  })

  it('档口内按分类分段，内置分类照常显示', async () => {
    const plan = usePrepPlan()
    await plan.load()

    expect(
      plan.groups.value.map((group) => [group.category, group.entries.map((row) => row.item_name)]),
    ).toEqual([
      ['半成品', ['虾饺馅']],
      ['原料', ['河粉']],
    ])
  })

  it('自定义分类自成一段，不并进半成品/原料', async () => {
    const custom = {
      ...TODAY,
      entries: [
        ...TODAY.entries,
        {
          id: 4,
          prep_item_id: 14,
          item_name: '自制酱',
          unit: '份',
          station: 'shulong',
          position: '熟笼',
          kind: 'made',
          category: '酱料',
          horizon_hours: 24,
          suggested_qty: 5,
          final_qty: 5,
          qty_source: 'suggested',
          done_at: null,
          history: [],
        },
      ],
    }
    api.get.mockImplementation(async (path) => (path === '/api/prep-plan/today' ? custom : {}))
    const plan = usePrepPlan()
    await plan.load()
    plan.activeStation.value = '熟笼'

    expect(plan.groups.value.map((group) => [group.category, group.entries.map((row) => row.item_name)]))
      .toEqual([
        ['半成品', ['虾饺馅']],
        ['原料', ['河粉']],
        ['酱料', ['自制酱']],
      ])
  })

  it('勾掉的进已做，不进待办', async () => {
    const plan = usePrepPlan()
    await plan.load()
    plan.activeStation.value = '西饼'

    expect(plan.groups.value).toEqual([])
    expect(plan.doneInStation.value.map((row) => row.item_name)).toEqual(['蛋挞盏'])
  })
})

describe('写动作', () => {
  it('勾选发 PATCH done:true，并把这一行标成已做', async () => {
    api.patch.mockResolvedValue({ success: true })
    const plan = usePrepPlan()
    await plan.load()
    const entry = plan.groups.value[0].entries[0]

    await plan.toggleDone(entry)

    expect(api.patch).toHaveBeenCalledWith('/api/prep-plan/today/entries/1', { done: true })
    expect(plan.remainingCount.value).toBe(1)
  })

  it('改数量发 PATCH final_qty，并把来源标成 manual', async () => {
    api.patch.mockResolvedValue({ success: true })
    const plan = usePrepPlan()
    await plan.load()
    const entry = plan.groups.value[0].entries[0]

    await plan.setQty(entry, 95)

    expect(api.patch).toHaveBeenCalledWith('/api/prep-plan/today/entries/1', { final_qty: 95 })
    const updated = plan.entries.value.find((row) => row.id === 1)
    expect(updated.final_qty).toBe(95)
    expect(updated.qty_source).toBe('manual')
  })

  it('非法数量不发请求', async () => {
    const plan = usePrepPlan()
    await plan.load()
    const entry = plan.groups.value[0].entries[0]

    await plan.setQty(entry, 'abc')
    expect(api.patch).not.toHaveBeenCalled()
  })
})


describe('时间跨度', () => {
  it('load 不再带页面级跨度参数：跨度是每个备货品自己的属性', async () => {
    const plan = usePrepPlan()
    await plan.load()
    expect(api.get).toHaveBeenCalledWith('/api/prep-plan/today')
    // 页面级状态与写入口一并退场，避免又长出一个「全局时间」下拉
    expect(plan.horizonHours).toBeUndefined()
    expect(plan.setHorizon).toBeUndefined()
  })

  it('不同品各自带着自己的跨度，原样交给页面', async () => {
    const plan = usePrepPlan()
    await plan.load()

    expect(plan.entries.value.map((row) => row.horizon_hours)).toEqual([24, 48, 24])
  })
})
