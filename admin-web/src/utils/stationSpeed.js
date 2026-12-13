/**
 * 「合计」视图的计算：把后端按档口返回的逐槽位（5 分钟）单量合并成一条整店曲线。
 *
 * 口径与 `/api/orders/station-speed` 的 SQL 保持一致：
 *  - 只累加 `type === 'today'` 的系列；`yesterday` / `last_week` / `last_month` 是对比线，
 *    不进合计。
 *  - 空档口与楼面（`loumian`）已在后端 SQL 里排除，这里不再过滤 —— 前端看到的
 *    `series` 就是「参与统计的档口」全集，逐点相加即可，不需要第二条取数路径。
 *
 * 全部是纯函数：组件只负责画图，算错了能在单测里复现（`__tests__/stationSpeed.test.js`）。
 */

/** @typedef {{ slots: string[], data: number[] }} MergedSpeed */

/**
 * 逐槽位合并所有档口的某个日期口径的单量。
 *
 * `type` 与后端 series 的 type 对齐：today（默认）/ yesterday / last_week /
 * last_month。合计视图的主线取 today，三条对比参考线各调一次本函数。
 *
 * @param {{ slots?: string[], series?: Array<{ type?: string, data?: number[] }> } | null} result
 * @param {string} [type='today']
 * @returns {MergedSpeed}
 */
export function mergeStationSpeedSeries(result, type = 'today') {
  const slots = result?.slots || []
  if (!slots.length) return { slots: [], data: [] }

  const data = new Array(slots.length).fill(0)
  for (const item of result?.series || []) {
    if (!item || item.type !== type) continue
    const values = item.data || []
    // series.data 理论上与 slots 等长；短了按 0 补齐，长了忽略（表外槽位不属于这张图）。
    const n = Math.min(values.length, data.length)
    for (let i = 0; i < n; i += 1) {
      data[i] += Number(values[i] || 0)
    }
  }
  return { slots: slots.slice(), data }
}

/**
 * 合计曲线的摘要（洞察卡用）。
 *
 * @param {object | null} result
 * @returns {{ total: number, peak: number, peakTime: string, avgActive: number, activeSlots: number }}
 */
export function summarizeMergedSpeed(result) {
  const { slots, data } = mergeStationSpeedSeries(result)
  const total = data.reduce((sum, value) => sum + value, 0)
  const peak = data.length ? Math.max(...data) : 0
  const peakIndex = data.indexOf(peak)
  const activeSlots = data.filter((value) => value > 0).length
  return {
    total,
    peak,
    // 全 0 时 indexOf 会命中 0（07:00），那只是首槽位、不是峰值时段，别拿它冒充。
    peakTime: peak > 0 ? slots[peakIndex] : '—',
    avgActive: activeSlots ? total / activeSlots : 0,
    activeSlots,
  }
}

/**
 * 合计曲线里进单最多的前 N 个槽位（峰值时段）。
 *
 * 同单量按时间先后排：先到的更靠前，避免 `sort` 的稳定性成为唯一依据。
 *
 * @param {object | null} result
 * @param {number} [limit=4]
 * @returns {Array<{ time: string, value: number, index: number }>}
 */
export function topMergedSpeedSlots(result, limit = 4) {
  const { slots, data } = mergeStationSpeedSeries(result)
  return data
    .map((value, index) => ({ time: slots[index] || '—', value, index }))
    .filter((row) => row.value > 0)
    .sort((a, b) => b.value - a.value || a.index - b.index)
    .slice(0, limit)
}

/** 默认视窗最多占全时段的比例：超过就不自动缩放，否则「聚焦」和「全时段」没区别。 */
export const ZOOM_FOCUS_MAX_RATIO = 0.7
/** 默认视窗在首个出单槽位前、当前槽位后各留几格，让峰顶不贴边。 */
export const ZOOM_FOCUS_PAD_SLOTS = 2

/**
 * 「已经走到哪一格」：后端给的 `live_slot` 优先。
 *
 * 为什么需要它：后端把 07:00–21:00 的 169 个槽位全量返回，今天**还没发生**的槽位在 SQL
 * 里没有行、被填成 0。照画就是一条贴着 0 的假平线（实测 11:00 之后能占掉七成宽度），
 * 把真实有单的区间压到左边一小条，读图的人会把「还没到」误读成「没有单」。
 * `live_slot` 由后端用营业日口径算（`db_core/aggregation.py` 的 `aggregate_station_speed`），
 * 前端不再自己猜时区或复制 06:00 切点；旧后端没有这个字段时退回「最后一个出单槽位」。
 *
 * @param {{ live_slot?: number, slots?: string[], series?: Array<{ type?: string, data?: number[] }> } | null} result
 * @returns {number} 0 起的槽位下标；全天无单或拿不到数据时 -1
 */
export function resolveLiveIndex(result) {
  if (Number.isInteger(result?.live_slot) && result.live_slot >= 0) return result.live_slot
  const { data } = mergeStationSpeedSeries(result)
  return data.reduce((end, value, index) => (value > 0 ? index : end), -1)
}

/**
 * 裁掉「今天还没发生」的槽位，返回副本（绘图不要改动入参）。
 *
 * @param {number[]} values
 * @param {number} liveIndex resolveLiveIndex 的结果；-1 表示不裁
 * @returns {number[]}
 */
export function clipToLive(values, liveIndex) {
  const list = Array.isArray(values) ? values : []
  return liveIndex >= 0 ? list.slice(0, liveIndex + 1) : list.slice()
}

/**
 * 默认缩放视窗：首个出单槽位前 2 格 ~ 当前槽位后 2 格，换算成 dataZoom 的百分比。
 *
 * 百分比而不是下标：用户拖拽缩放块时写回的也是 start/end 百分比，两者同一单位才能
 * 「拖过就记住」（否则每次 nudge 重绘都会把视窗抢回默认值）。
 *
 * @param {object | null} result
 * @param {number} [liveIndex]
 * @returns {{ start: number, end: number } | null} 有单区间够宽（达到全时段
 *   `ZOOM_FOCUS_MAX_RATIO`）或全天无单时返回 null，表示不缩放
 */
export function focusedSpeedZoom(result, liveIndex = resolveLiveIndex(result)) {
  const { data } = mergeStationSpeedSeries(result)
  const len = data.length
  if (len < 2) return null
  const last = liveIndex >= 0 ? Math.min(liveIndex, len - 1) : len - 1
  const first = data.slice(0, last + 1).findIndex((value) => value > 0)
  if (first < 0) return null
  const start = Math.max(0, first - ZOOM_FOCUS_PAD_SLOTS)
  const end = Math.min(len - 1, last + ZOOM_FOCUS_PAD_SLOTS)
  if ((end - start + 1) / len >= ZOOM_FOCUS_MAX_RATIO) return null
  return { start: (start / (len - 1)) * 100, end: (end / (len - 1)) * 100 }
}

/**
 * 图例初始选中态。
 *
 * 合计视图里「上月」对比线默认关掉：早高峰四条线叠得最密，先看清三条；图例项仍保留
 * （置灰），点一下就能打开。用户点过图例之后以他的选择为准 —— 每次 nudge 重绘都会重新
 * setOption，不记住的话点开的上月线过 30 秒又会被关回去。
 *
 * @param {string[]} legendNames 当前图例项
 * @param {string} [defaultOffName] 默认关闭的图例名（空串或不在图例里 = 不关）
 * @param {Record<string, boolean> | null} [userSelected] 用户点选后的完整选中态
 * @returns {Record<string, boolean>} 可直接交给 legend.selected
 */
export function buildLegendSelected(legendNames, defaultOffName = '', userSelected = null) {
  const names = legendNames || []
  const selected = {}
  // 只在图例里确实有这一项时才关：对比日零单量时后端不给系列，图例里也没有它。
  if (defaultOffName && names.includes(defaultOffName)) selected[defaultOffName] = false
  if (!userSelected) return selected
  for (const name of names) {
    if (name in userSelected) selected[name] = userSelected[name]
  }
  return selected
}
