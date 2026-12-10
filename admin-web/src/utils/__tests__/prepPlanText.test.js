import { describe, expect, it } from 'vitest'
import { buildPrepPlanText } from '../prepPlanText.js'

describe('复制清单', () => {
  it('按档口列出品名与数量，每行带该品自己的时间跨度', () => {
    const text = buildPrepPlanText({
      stations: [
        {
          stationLabel: '熟笼',
          items: [
            { item_name: '虾饺馅', final_qty: 80, unit: '份', horizon_hours: 24 },
            { item_name: '河粉', final_qty: 20, unit: '斤', horizon_hours: 48 },
          ],
        },
      ],
      closed: false,
    })

    expect(text).toContain('【备货计划】现在起')
    expect(text).toContain('【熟笼】')
    expect(text).toContain('虾饺馅  80份 · 24 小时')
    expect(text).toContain('河粉  20斤 · 48 小时')
    // 页头不再承诺统一终点
    expect(text).not.toContain('现在 →')
  })

  it('数量为 0 的写「不用做」，跨度也照写', () => {
    const text = buildPrepPlanText({
      stations: [
        {
          stationLabel: '熟笼',
          items: [{ item_name: '虾饺馅', final_qty: 0, unit: '份', horizon_hours: 24 }],
        },
      ],
      closed: false,
    })
    expect(text).toContain('虾饺馅  不用做 · 24 小时')
  })

  it('同一份清单混着不同跨度，各写各的，不折算到同一个窗口', () => {
    const text = buildPrepPlanText({
      stations: [
        {
          stationLabel: '熟笼',
          items: [
            { item_name: '打烊补做', final_qty: 10, unit: '份', horizon_hours: 2 },
            { item_name: '备两天', final_qty: 560, unit: '份', horizon_hours: 48 },
            { item_name: '备一周', final_qty: 900, unit: '份', horizon_hours: 168 },
          ],
        },
      ],
      closed: false,
    })

    expect(text).toContain('打烊补做  10份 · 2 小时')
    expect(text).toContain('备两天  560份 · 48 小时')
    expect(text).toContain('备一周  900份 · 7 天')
  })

  it('半成品写整份，原料写小数', () => {
    const text = buildPrepPlanText({
      stations: [
        {
          stationLabel: '熟笼',
          items: [
            { item_name: '烧卖', kind: 'made', final_qty: 58.7, unit: '份' },
            { item_name: '河粉', kind: 'bought', final_qty: 58.74, unit: '斤' },
          ],
        },
      ],
      closed: false,
    })

    expect(text).toContain('烧卖  59份')
    expect(text).toContain('河粉  58.7斤')
  })

  it('打烊后只给一句话', () => {
    const text = buildPrepPlanText({ stations: [], closed: true })
    expect(text).toContain('今天已打烊')
  })

  it('没有品时说今天不用做', () => {
    const text = buildPrepPlanText({ stations: [], closed: false })
    expect(text).toContain('今天不用做')
  })
})
