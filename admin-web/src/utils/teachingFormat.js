/**
 * 教学视频页面的纯格式化/纯计算小工具（不碰 DOM、不发请求），单测直接调。
 *
 * 时长一律以**毫秒**在接口里传，页面上再变成 `3:20` / `1 小时 2 分`：
 * 视频时长与观看时长同一口径（毫秒），避免「秒/毫秒」两套数在热度图与
 * 统计表之间对不上。
 */

/** 播放器时间轴：`m:ss`，超过一小时 `h:mm:ss`。 */
export function formatClock(ms) {
  const total = Math.max(0, Math.round((Number(ms) || 0) / 1000))
  const h = Math.floor(total / 3600)
  const m = Math.floor((total % 3600) / 60)
  const s = total % 60
  const pad = (n) => String(n).padStart(2, '0')
  return h > 0 ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`
}

/** 统计口径的人话时长：`12 分 30 秒` / `2 小时 5 分`；0 给 `0 秒`。 */
export function formatSpan(ms) {
  const total = Math.max(0, Math.round((Number(ms) || 0) / 1000))
  if (total < 60) return `${total} 秒`
  const h = Math.floor(total / 3600)
  const m = Math.floor((total % 3600) / 60)
  const s = total % 60
  if (h > 0) return m > 0 ? `${h} 小时 ${m} 分` : `${h} 小时`
  return s > 0 ? `${m} 分 ${s} 秒` : `${m} 分`
}

export function formatBytes(bytes) {
  const n = Number(bytes) || 0
  if (n <= 0) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let value = n
  let i = 0
  while (value >= 1024 && i < units.length - 1) {
    value /= 1024
    i += 1
  }
  return `${value >= 100 || i === 0 ? Math.round(value) : value.toFixed(1)} ${units[i]}`
}

/** 百分比：0.8734 → `87%`；`digits` 给小数位。 */
export function formatPercent(ratio, digits = 0) {
  const n = Number(ratio)
  if (!Number.isFinite(n)) return '—'
  return `${(n * 100).toFixed(digits)}%`
}

/** ISO 时间戳 → `11-29 18:30`；跨年补年份。解析失败原样返回。 */
export function formatDateTime(value, { withYear = false } = {}) {
  if (!value) return '—'
  const d = new Date(value)
  if (Number.isNaN(d.getTime())) return String(value)
  const pad = (n) => String(n).padStart(2, '0')
  const md = `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
  return withYear ? `${d.getFullYear()}-${md}` : md
}

/** 三态的人话标签（与服务端 `watch_state` 一一对应）。 */
export const WATCH_STATE_LABELS = {
  learned: '已学完',
  partial: '看了一半',
  untouched: '还没看',
}

export function watchStateLabel(state) {
  return WATCH_STATE_LABELS[state] || WATCH_STATE_LABELS.untouched
}

/** 版本状态标签。 */
export const VERSION_STATUS_LABELS = {
  uploading: '上传中',
  transcoding: '转码中',
  ready: '可播放',
  failed: '转码失败',
  file_removed: '文件已删除',
}

export function versionStatusLabel(status) {
  return VERSION_STATUS_LABELS[status] || status || '未知'
}

/** 本机时区的 `YYYY-MM-DD`（不经过 toISOString，避免 UTC 差一天）。 */
export function localDateISO(date = new Date()) {
  const d = date instanceof Date ? date : new Date(date)
  const pad = (n) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
}

export function daysAgoISO(days) {
  const d = new Date()
  d.setDate(d.getDate() - Math.max(0, Number(days) || 0))
  return localDateISO(d)
}

/** 统计页的四个快捷区间（结束日含今天）。 */
export function rangePreset(key) {
  if (key === 'today') return { start: localDateISO(), end: localDateISO() }
  if (key === '30d') return { start: daysAgoISO(29), end: localDateISO() }
  return { start: daysAgoISO(6), end: localDateISO() }
}

/**
 * 把本次播放产生的区间合并成「不重叠、按开始排序」的段。
 *
 * 播放器每 15 秒上报一次，服务端还会与自己库里的区间再合一次；这里先合是
 * 为了让一次上报的 payload 不随播放时长线性膨胀（一小时视频 15 秒一报是
 * 240 条，合完通常只剩个位数）。
 */
export function mergeIntervals(intervals) {
  const rows = (Array.isArray(intervals) ? intervals : [])
    .map((pair) => [Number(pair?.[0]), Number(pair?.[1])])
    .filter(([a, b]) => Number.isFinite(a) && Number.isFinite(b) && b > a)
    .sort((x, y) => x[0] - y[0])
  const merged = []
  for (const [a, b] of rows) {
    const last = merged[merged.length - 1]
    if (last && a <= last[1] + 400) {
      last[1] = Math.max(last[1], b)
    } else {
      merged.push([a, b])
    }
  }
  return merged
}

/** 区间总长（毫秒）。 */
export function intervalsLength(intervals) {
  return (Array.isArray(intervals) ? intervals : []).reduce(
    (sum, pair) => sum + Math.max(0, Number(pair?.[1]) - Number(pair?.[0])),
    0,
  )
}

/**
 * 把 0~1 的进度映射成档位（默认 20 档，每档 5%）。
 *
 * 进度条宽度、柱状图高度都靠它换成 `tch-lvl-N` 类，而不是写内联样式——
 * 设计护栏（designGuard.test.js）会数源码里的内联样式属性，动态的也算。
 */
export function progressLevel(ratio, steps = 20) {
  const value = Math.max(0, Math.min(1, Number(ratio) || 0))
  return Math.max(0, Math.min(steps, Math.round(value * steps)))
}

/** 覆盖率 0~1，按给定时长封顶。 */
export function intervalsRatio(intervals, durationMs) {
  const total = Number(durationMs) || 0
  if (total <= 0) return 0
  return Math.min(1, intervalsLength(intervals) / total)
}
