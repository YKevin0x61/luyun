/** 培训页共用的显示口径。所有日期都按北京时间理解，不做 UTC 换算。 */

export function formatMinutes(total) {
  const value = Number(total) || 0
  if (value <= 0) return '0 分'
  const hours = Math.floor(value / 60)
  const minutes = Math.round(value % 60)
  if (!hours) return minutes + ' 分'
  return minutes ? hours + 'h' + String(minutes).padStart(2, '0') : hours + 'h'
}

export function formatClock(seconds) {
  const value = Math.max(0, Math.round(Number(seconds) || 0))
  const m = Math.floor(value / 60)
  const s = value % 60
  return m + ':' + String(s).padStart(2, '0')
}

export function formatMilliseconds(ms) {
  return formatClock((Number(ms) || 0) / 1000)
}

export function formatDateTime(value) {
  if (!value) return ''
  const text = String(value)
  const d = new Date(text)
  if (Number.isNaN(d.getTime())) return text.replace('T', ' ').slice(0, 16)
  const pad = (n) => String(n).padStart(2, '0')
  return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) + ' ' + pad(d.getHours()) + ':' + pad(d.getMinutes())
}

export function formatDate(value) {
  return formatDateTime(value).slice(0, 10)
}

export function daysUntil(value) {
  if (!value) return null
  const d = new Date(String(value))
  if (Number.isNaN(d.getTime())) return null
  const target = new Date(d.getFullYear(), d.getMonth(), d.getDate())
  const now = new Date()
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate())
  return Math.round((target - today) / 86400000)
}

export function dueLabel(days) {
  if (days === null || days === undefined) return '不限时间'
  if (days < 0) return '已逾期 ' + Math.abs(days) + ' 天'
  if (days === 0) return '今天截止'
  if (days === 1) return '明天截止'
  return '还有 ' + days + ' 天'
}

export function progressLevel(ratio, steps = 20) {
  const value = Math.max(0, Math.min(1, Number(ratio) || 0))
  return Math.max(0, Math.min(steps, Math.round(value * steps)))
}

export function percent(part, total) {
  const a = Number(part) || 0
  const b = Number(total) || 0
  return b ? Math.round((a * 100) / b) : 0
}

export function formatPercent(value) {
  return Math.max(0, Math.min(100, Math.round(Number(value) || 0))) + '%'
}

export const ENROLLMENT_STATUS = {
  active: '在学',
  completed: '已完成',
  expired: '已过期',
  cancelled: '已取消',
}

export const ENROLLMENT_SOURCE = {
  station: '岗位',
  newcomer: '新人',
  assigned: '指派',
  elective: '自选',
}

export const CHAPTER_KIND = {
  video: '视频',
  richtext: '图文',
  quiz: '测验',
  practical: '实操',
}

export const CHAPTER_STATUS = {
  locked: '待解锁',
  unlocked: '待学',
  completed: '已学完',
}

export const EXAM_TASK_STATUS = {
  assigned: '待考',
  passed: '已通过',
  failed: '未通过',
  expired: '已过期',
}

export const PRACTICAL_STATUS = {
  pending: '待审核',
  approved: '已通过',
  rejected: '已驳回',
}

export function optionLetter(index) {
  return String.fromCharCode(65 + Number(index || 0))
}

// 观看区间合并与教学视频共用一套实现（培训章节播放也要按覆盖区间上报）。
export { mergeIntervals } from './teachingFormat'

