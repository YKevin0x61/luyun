// @vitest-environment node
import { describe, expect, it } from 'vitest'

import {
  buildLegendSelected,
  clipToLive,
  focusedSpeedZoom,
  mergeStationSpeedSeries,
  resolveLiveIndex,
  summarizeMergedSpeed,
  topMergedSpeedSlots,
} from '../stationSpeed'

// 两个档口 + 一条昨日对比线：对比线若被算进合计，明细会明显变大（9 vs 3），一眼能看出。
const RESULT = {
  slots: ['07:00', '07:05', '07:10', '07:15'],
  stations: ['a', 'b'],
  series: [
    { station_id: 'a', type: 'today', data: [2, 0, 3, 1] },
    { station_id: 'b', type: 'today', data: [1, 0, 4, 0] },
    { station_id: 'a', type: 'yesterday', data: [9, 9, 9, 9] },
  ],
}

describe('合计速率：逐槽位合并', () => {
  it('所有 today 系列逐点相加，昨日/上周/上月对比线不参与', () => {
    expect(mergeStationSpeedSeries(RESULT).data).toEqual([3, 0, 7, 1])
  })

  it('槽位标签原样带出（图与摘要共用同一组时间）', () => {
    expect(mergeStationSpeedSeries(RESULT).slots).toEqual(RESULT.slots)
  })

  it('边界：没有数据时返回空结构，不造出 169 个 0', () => {
    expect(mergeStationSpeedSeries(null)).toEqual({ slots: [], data: [] })
    expect(mergeStationSpeedSeries({ slots: [], series: [] })).toEqual({ slots: [], data: [] })
  })

  it('边界：某档口 data 比 slots 短，缺的槽位按 0 补齐', () => {
    const short = {
      slots: ['07:00', '07:05', '07:10'],
      series: [{ type: 'today', data: [4] }],
    }
    expect(mergeStationSpeedSeries(short).data).toEqual([4, 0, 0])
  })

  it('边界：只有对比线（无 today）时合计全 0', () => {
    const onlyCompare = {
      slots: ['07:00', '07:05'],
      series: [{ type: 'yesterday', data: [5, 6] }],
    }
    expect(mergeStationSpeedSeries(onlyCompare).data).toEqual([0, 0])
  })
})

describe('合计速率：对比日合并', () => {
  // 三个口径混在一起：按 type 精确取，串了就会一眼看出（yt 是 5 不是 3 也不是 7）。
  const COMPARE = {
    slots: ['07:00', '07:05', '07:10'],
    compare_dates: { yesterday: '2026-11-18', last_week: '2026-11-12' },
    series: [
      { station_id: 'a', type: 'today', data: [1, 1, 1] },
      { station_id: 'a', type: 'yesterday', data: [4, 0, 2] },
      { station_id: 'b', type: 'yesterday', data: [1, 3, 0] },
      { station_id: 'a', type: 'last_week', data: [7, 7, 7] },
    ],
  }

  it('按指定口径合并：yesterday 只加昨日系列，不混入 today / 上周', () => {
    expect(mergeStationSpeedSeries(COMPARE, 'yesterday').data).toEqual([5, 3, 2])
    expect(mergeStationSpeedSeries(COMPARE, 'last_week').data).toEqual([7, 7, 7])
  })

  it('默认口径仍是 today，摘要与峰值时段不受新增参数影响', () => {
    expect(mergeStationSpeedSeries(COMPARE).data).toEqual([1, 1, 1])
    expect(summarizeMergedSpeed(COMPARE).total).toBe(3)
  })

  it('边界：该口径没有任何系列时返回全 0（调用方据此跳过这条对比线）', () => {
    expect(mergeStationSpeedSeries(COMPARE, 'last_month').data).toEqual([0, 0, 0])
  })

  it('边界：对比日 data 比 slots 短时同样按 0 补齐', () => {
    const short = { slots: ['07:00', '07:05'], series: [{ type: 'yesterday', data: [6] }] }
    expect(mergeStationSpeedSeries(short, 'yesterday').data).toEqual([6, 0])
  })
})

describe('合计速率：摘要', () => {
  it('总单量、峰值、峰值时段、活跃时段均值', () => {
    const summary = summarizeMergedSpeed(RESULT)
    expect(summary.total).toBe(11)
    expect(summary.peak).toBe(7)
    expect(summary.peakTime).toBe('07:10')
    expect(summary.activeSlots).toBe(3)
    expect(summary.avgActive).toBeCloseTo(11 / 3, 5)
  })

  it('边界：全 0 时峰值时段不拿首槽位（07:00）冒充', () => {
    const zero = { slots: ['07:00', '07:05'], series: [{ type: 'today', data: [0, 0] }] }
    expect(summarizeMergedSpeed(zero)).toMatchObject({
      total: 0, peak: 0, peakTime: '—', avgActive: 0,
    })
  })

  it('边界：空数据不会算出 NaN', () => {
    const summary = summarizeMergedSpeed(null)
    expect(summary).toMatchObject({ total: 0, peak: 0, peakTime: '—', avgActive: 0 })
  })
})

describe('合计速率：峰值时段', () => {
  it('按单量降序，0 单的槽位不占位', () => {
    const rows = topMergedSpeedSlots(RESULT, 4)
    expect(rows.map((row) => [row.time, row.value])).toEqual([
      ['07:10', 7],
      ['07:00', 3],
      ['07:15', 1],
    ])
  })

  it('边界：同单量按时间先后排，不依赖 sort 的稳定性', () => {
    const tie = {
      slots: ['07:00', '07:05', '07:10'],
      series: [{ type: 'today', data: [2, 2, 2] }],
    }
    expect(topMergedSpeedSlots(tie, 2).map((row) => row.time)).toEqual(['07:00', '07:05'])
  })

  it('边界：limit 收口，空数据返回空数组', () => {
    expect(topMergedSpeedSlots(RESULT, 1)).toHaveLength(1)
    expect(topMergedSpeedSlots(null)).toEqual([])
  })
})

// 60 槽：第 30 槽有单、第 50 槽也有单（用来验证「不越过 liveIndex」）。
const LONG_SLOTS = Array.from({ length: 60 }, (_, i) => `0${8 + Math.floor(i / 12)}:${String((i % 12) * 5).padStart(2, '0')}`)
const LONG = {
  slots: LONG_SLOTS,
  live_slot: 30,
  series: [
    { type: 'today', data: LONG_SLOTS.map((_, i) => (i === 30 ? 5 : i === 50 ? 2 : 0)) },
  ],
}

describe('当前槽位：live_slot 与未发生时段裁剪', () => {
  it('后端给了 live_slot 就用它（即使后面还有数据）', () => {
    expect(resolveLiveIndex(LONG)).toBe(30)
  })

  it('旧后端没有 live_slot 时退回最后一个出单槽位', () => {
    const legacy = { slots: LONG_SLOTS, series: LONG.series }
    expect(resolveLiveIndex(legacy)).toBe(50)
  })

  it('边界：live_slot 为 0 是合法值，不当成「没有」（0 是 07:00 那一格）', () => {
    expect(resolveLiveIndex({ ...LONG, live_slot: 0 })).toBe(0)
  })

  it('边界：全天无单 / 空数据返回 -1', () => {
    expect(resolveLiveIndex({ slots: ['07:00'], series: [] })).toBe(-1)
    expect(resolveLiveIndex(null)).toBe(-1)
  })

  it('裁到 liveIndex（含本格），右侧不再有假 0 线', () => {
    const clipped = clipToLive([3, 0, 7, 1], 1)
    expect(clipped).toEqual([3, 0])
  })

  it('边界：liveIndex 为 -1 时不裁，且返回副本（不改入参）', () => {
    const source = [1, 2, 3]
    const clipped = clipToLive(source, -1)
    expect(clipped).toEqual([1, 2, 3])
    expect(clipped).not.toBe(source)
  })

  it('边界：liveIndex 超过数组长度时退化为全长，不越界', () => {
    expect(clipToLive([1, 2], 99)).toEqual([1, 2])
  })
})

describe('默认缩放视窗：聚焦有单区间', () => {
  it('首个出单槽位前 2 格 ~ 当前槽位后 2 格，换算成百分比', () => {
    const window = focusedSpeedZoom(LONG, 30)
    expect(window.start).toBeCloseTo((28 / 59) * 100, 5)
    expect(window.end).toBeCloseTo((32 / 59) * 100, 5)
  })

  it('有单区间够宽（达到全时段 70%）时不缩放，返回 null', () => {
    // 第 1 槽到第 58 槽都有单：窗口 0..59，占满全时段。
    const wide = {
      slots: LONG_SLOTS,
      live_slot: 58,
      series: [{ type: 'today', data: LONG_SLOTS.map((_, i) => (i >= 1 && i <= 58 ? 1 : 0)) }],
    }
    expect(focusedSpeedZoom(wide, 58)).toBeNull()
  })

  it('边界：全天无单 / 空数据 / 单槽位都不缩放', () => {
    const zero = { slots: LONG_SLOTS, live_slot: 10, series: [{ type: 'today', data: LONG_SLOTS.map(() => 0) }] }
    expect(focusedSpeedZoom(zero, 10)).toBeNull()
    expect(focusedSpeedZoom(null)).toBeNull()
    expect(focusedSpeedZoom({ slots: ['07:00'], series: [{ type: 'today', data: [1] }] }, 0)).toBeNull()
  })

  it('边界：起始槽位就是 0 时窗口从头开始，百分比不为负', () => {
    const head = {
      slots: LONG_SLOTS,
      live_slot: 4,
      series: [{ type: 'today', data: LONG_SLOTS.map((_, i) => (i === 0 ? 3 : 0)) }],
    }
    expect(focusedSpeedZoom(head, 4)).toEqual({ start: 0, end: (6 / 59) * 100 })
  })
})

describe('图例选中态：上月对比线默认关闭', () => {
  const NAMES = ['合计', '昨天 12-11', '上周 12-05', '上月 11-12']
  const LAST_MONTH = '上月 11-12'

  it('默认只把上月置灰，其余项不写值（交给 echarts 默认显示）', () => {
    expect(buildLegendSelected(NAMES, LAST_MONTH)).toEqual({ [LAST_MONTH]: false })
  })

  it('用户点开上月后按他的选择：下一次重绘不会再关回去', () => {
    const userSelected = { 合计: true, '昨天 12-11': true, '上周 12-05': false, [LAST_MONTH]: true }
    const selected = buildLegendSelected(NAMES, LAST_MONTH, userSelected)
    expect(selected[LAST_MONTH]).toBe(true)
    expect(selected['上周 12-05']).toBe(false)
  })

  it('图例里没有这一项时不留无关键（对比日零单量，后端不给系列）', () => {
    expect(buildLegendSelected(['合计', '昨天 12-11'], LAST_MONTH)).toEqual({})
    expect(buildLegendSelected(NAMES, '')).toEqual({})
    expect(buildLegendSelected(null, LAST_MONTH)).toEqual({})
  })

  it('换日后图例名变了：旧记忆不会串到新名字上，上月仍默认关闭', () => {
    const stale = { '昨天 12-11': false }
    const nextDay = ['合计', '昨天 12-12', '上周 12-06', LAST_MONTH]
    expect(buildLegendSelected(nextDay, LAST_MONTH, stale)).toEqual({ [LAST_MONTH]: false })
  })
})
