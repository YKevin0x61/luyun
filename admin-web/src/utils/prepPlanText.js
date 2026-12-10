import { EMPTY_LIST_TEXT, PREP_PLAN_TITLE, horizonLabel } from './prepPlanCopy'

/** 复制清单：这张清单的纯文本版，发群里用。
 *
 *  只导出当前页签那一档（页面上「复制清单」就在档口页签下面）。
 *  时间跨度是每个备货品自己的属性，所以逐行带上「· 24 小时」；页头不再写单一终点。
 */

function qtyLine(item) {
  const raw = Number(item.final_qty ?? item.suggested_qty ?? 0)
  // 半成品按整份写（后端算出来就是整数，这里再兜一层，老清单也不会出现 58.7 份）
  const value = item.kind === 'made' ? Math.ceil(raw) : Math.round(raw * 10) / 10
  const unit = item.unit || ''
  const span = item?.horizon_hours ? ` · ${horizonLabel(item.horizon_hours)}` : ''
  if (value <= 0) return `${item.item_name}  不用做${span}`
  return `${item.item_name}  ${value}${unit}${span}`
}

export function buildPrepPlanText({ stations, closed }) {
  const lines = [closed ? `【${PREP_PLAN_TITLE}】今天` : `【${PREP_PLAN_TITLE}】现在起`, '']

  if (closed) {
    lines.push('今天已打烊。')
    return lines.join('\n')
  }

  if (!stations || !stations.length) {
    lines.push(EMPTY_LIST_TEXT)
  } else {
    stations.forEach((group) => {
      lines.push(`【${group.stationLabel}】`)
      group.items.forEach((item) => lines.push(qtyLine(item)))
      lines.push('')
    })
  }

  while (lines[lines.length - 1] === '') lines.pop()
  return lines.join('\n')
}
