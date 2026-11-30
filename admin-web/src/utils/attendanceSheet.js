/**
 * 考勤表（考勤表导出票 01 / 假期台账票 03）的界面口径：逐日三态、卡片上那两项，
 * 以及假期台账那一块（天数的写法、可展开的算式、待批加班那一句）。
 *
 * 服务端下发的是**状态码**（`work` / `rest` / `todo` / `null`）与派生值（`new_hire`
 * 可能是 `null`）：「是什么」在服务端算，「怎么写」只在这一处翻。
 *
 * **导出件不是同一批字。** 卡片上这三个词只服务这一页；导出件（票 08）是 Python、
 * import 不到这份文件，于是自己在 `services/attendance/export.py` 里另存了一份
 * `DAY_TEXT` / `HALF_REST_TEXT` / `TODO_TEXT`（一份 JS、一份 Python，物理上不可能只有
 * 一份）。两边因此**靠一条断言钉住**，不是靠人记得：
 * `views/attendance/__tests__/attendanceSheet.test.js` 里那条读源码的用例把两份源文件
 * 都读出来逐字比 —— 改一边忘另一边就红。「上班」是唯一一处**有意**不同：它在导出件的
 * 日格里是**空格子**（出勤不写字），所以只比另外三种写法。
 */

const DAY_STATE_TEXT = {
  work: '上班',
  rest: '休',
  todo: '待补',
}

/** 半天休（票 07 / ADR 0114）：那天仍然上本来那个班，只是只上半天。
 *
 *  卡片上那一格写这四个字 —— 只写班次名的话，店长（与导出的表）会以为他要上整天。
 *  它跟 `dayStateText` 的「上班 / 休 / 待补」不是一回事：那三态说的是**那天上不上班**，
 *  这一位说的是**上多久**，所以是叠在「上班」上面的一个词，不是第四个状态码。
 */
export const HALF_REST_TEXT = '休半天'

/** 那天这个人是什么：上班 / 休 / 待补。今天之后（`null`）**留空** —— 那是「还没到」，
 *  不是「要人工确认」，两者在纸面上必须长得不一样。 */
export function dayStateText(state) {
  return DAY_STATE_TEXT[state] || ''
}

/** 是否新入职：`null` = 入职日期为空、这一项算不出来 —— 留空，不是「否」。 */
export function newHireText(value) {
  if (value === true) return '是'
  if (value === false) return '否'
  return ''
}

/** 当月净时长（小时，可为负、可带 .5）：`+2 小时` / `−1.5 小时` / `0 小时`。
 *  带符号是因为「这个月净欠的」与「这个月净加的」要一眼分得开；减号用全角，与
 *  `utils/overtimeEntry.js` 的 `formatHalfHours` 同一个字符。 */
export function formatNetHours(hours) {
  const value = Number(hours) || 0
  if (value === 0) return '0 小时'
  const sign = value > 0 ? '+' : '−'
  const size = Math.abs(value)
  return `${sign}${Number.isInteger(size) ? size : size.toFixed(1)} 小时`
}

/** 天数（假期台账那一套，可带 .5、可为负）：`12 天` / `19.5 天` / `−10.5 天` / `0 天`。
 *
 *  正数不写 `+`（「出勤（含已排）12 天」不是一笔增减），负数写全角减号 —— 与
 *  `formatNetHours` 同一个字符：**欠班**与攒下的假在纸面上必须分得开
 *  （`GLOSSARY.md` 的存假：负数是欠班，不是脏数据）。 */
export function formatDays(days) {
  const value = Number(days) || 0
  if (value === 0) return '0 天'
  const sign = value > 0 ? '' : '−'
  const size = Math.abs(value)
  return `${sign}${Number.isInteger(size) ? size : size.toFixed(1)} 天`
}

/** 假期算式的展开文字（票 03 验收 9 的「可展开看算式」）。
 *
 *  六项照着 `spec.md` 的公式相加得到可用天数池，再拿池减本月自然天数就是存假。
 *  每一项都带单位：「哪一项算错了」要能一眼看出是哪一项。 */
export function leaveFormulaText(leave) {
  if (!leave) return ''
  // 离职月结清（ADR 0169）：六项整池折入出勤、存假固定 0。这时不再按「池 − 在岗」
  // 讲那条普通算式，否则会写出「存假 2 天」这种与结清规则相反的数。
  if (leave.settled_on_resignation) {
    const deducted = Number(leave.deducted_days || 0)
    if (deducted) {
      return `离职月结清：可用 ${formatDays(leave.pool)}，扣补钟抵扣 ${formatDays(deducted)}，折入出勤 ${formatDays(leave.month_attendance_days)}，存假 0 天`
    }
    return `离职月结清：可用 ${formatDays(leave.pool)}全部折入出勤，存假 0 天`
  }
  const terms = [
    ['出勤（含已排）', leave.actual_days],
    ['月例休', leave.monthly_rest],
    ['法定节假日补休', leave.holiday_makeup],
    ['生日假', leave.birthday_leave],
    ['年假', leave.annual_leave],
    ['上月存假', leave.previous_balance],
  ]
  const sum = terms.map(([label, value]) => `${label} ${formatDays(value)}`).join(' + ')
  // `month_days` 是**本月在岗天数**（2026-10-29）：老员工 = 整月，入职当月从他入职
  // 那天算起 —— 只写「本月 17 天」读起来像笔误，所以明说是「在岗」。
  // 本月经补钟抵扣（ADR 0124）只在真抵过的时候念出来：没抵过的人看到的仍是原来那句
  // 七项算式（存量页面的口径一个字没变）。
  const deducted = Number(leave.deducted_days || 0)
  const tail = deducted
    ? `；本月在岗 ${leave.month_days} 天，用存假抵 ${formatDays(deducted)}，存假 ${formatDays(leave.balance)}`
    : `；本月在岗 ${leave.month_days} 天，存假 ${formatDays(leave.balance)}`
  return `${sum} = 可用 ${formatDays(leave.pool)}${tail}`
}

/** 未审批的加班 / 补钟（故事 14）：有单子等着批就把这一格标色，并说清待批几小时。
 *  `null`（没有待批的单）时不留任何痕迹 —— 与「待批 0 小时」是两件事。 */
export function pendingOvertimeText(count, hours) {
  if (!count) return ''
  return `待批 ${formatNetHours(hours)}`
}

/** 手填的那几列（票 05）在卡片上的**只读写法**：空值显示为 `—`，不是留一个空白的窟窿。
 *  「没填」与「填了个空字符串」在页面上必须长得一样 —— 读侧已经把空串收敛成 `null`。 */
export function manualText(value) {
  const text = value === null || value === undefined ? '' : String(value).trim()
  return text || '—'
}

/** 「本月班次」那一格的**默认值**：台账里没填过（或清空了）时，服务端给的是当月众数
 *  （并列取班次显示顺序），写在输入框的提示语里；当月没排班的人没有这一项。
 *
 *  为什么输入框里要放空的、把默认写在提示语里：那四个值都是「手填」，填过与没填过在
 *  台账里是两件事（一个存了字、一个是 NULL）。给没填过的人预填上默认值，店长一存就把
 *  这条默认**固化**成他定的值，以后再改排班这一格也不会跟着变了。
 */
export function shiftNameDefault(person) {
  const landed = person?.default_shift_name
  return landed ? `默认：当月最多 ${landed}` : '这个月还没有排班'
}

/** 手填的四项那一块（票 05）在卡片上的摆法：标签 + **台账里存的那一列**（空 = `—`）。
 *
 *  「本月班次」念的是 `shift_name_stored`（台账的原始列，没填过就是 `null` → `—`），
 *  **不是** `shift_name`：那是读侧的回填值（没填过时是当月众数），导出件用它，
 *  但回显拿它当「填过的值」就是在替店长认账。
 */
export function manualStats(person) {
  return [
    { label: '本月班次', value: person?.shift_name_stored },
    { label: '是否住宿', value: person?.lodging },
    { label: '借调门店', value: person?.borrowed_store },
    // 「是否离职」2026-10-29 退役（离职改成花名册状态 + 日期），这一块只剩三项。
  ]
}

/** ISO 时刻 → `YYYY-MM-DD HH:MM`（票 04 的封账时刻就是这种串）。
 *
 *  只截字符串、**不在这里做时区换算**：服务端给的就是 +08:00 那一刻的墙上时间，
 *  再经一次 `Date` 反而会因为浏览器时区把它挪走。截不出形状就原样显示。 */
export function sealedAtText(value) {
  const text = String(value || '')
  const match = text.match(/^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})/)
  return match ? `${match[1]} ${match[2]}` : text
}

/** 期末存假（本月剩余，票 09）那一格旁边那句话：「系统建议」是**公式算出来的那个数**
 *  （`leave.balance_computed`），输入框绑的是台账里的原始值（`closing_balance_stored`）
 *  —— 两个不一致时，店长要一眼看得出当前这个数是他填的还是系统算的。
 *
 *  填过（`balance_is_manual`）时把「你填的」（有效值）与建议并排说清；老载荷没给这几位
 *  时给空串，不编一个数字出来。 */
export function closeSuggestionText(leave) {
  if (!leave) return ''
  const computed = leave.balance_computed
  if (computed === null || computed === undefined) return ''
  const suggestion = `系统建议：${formatDays(computed)}`
  if (!leave.balance_is_manual) return suggestion
  // 拼在一起时把冒号去掉，否则会念成「…，系统建议：−27 天」（逗号与冒号撞在一起）。
  const told = `系统建议 ${formatDays(computed)}`
  return `你填的是 ${formatDays(leave.balance)}，${told}`
}

/** 「这个月（卡片上这一份表）是不是已经封账」。封账之后**期末那一格**锁定：两个输入框
 *  都禁用，并写清「这个月已经封账，结余定稿」（票 09 验收）。
 *
 *  判据是「**当月这一行**（或顶层）的 `sealed_at`」—— 后端把这一位放在哪一层都接得住。
 *
 *  **拿不到这一位就不锁定**（现在的真载荷就是这种：`sheet()` 只给 `previous_month.sealed_at`）。
 *  绝**不能**退回用 `previous_month.sealed_at` 当判据：那是**上月**的封账时刻，它定稿的是
 *  上月的结余（变成本月的期初），与本月期末是否定稿无关 —— 拿它当判据，门店**第一次封账
 *  之后期末就永远填不了了**（这一页只显示当月，而封账只封已经过完的月；当月那一行不可能
 *  有 `sealed_at`）。真正的锁在服务端那条月级写口上：封账后再写 `closing_balance` → 409。
 *
 *  所以这一位现在只是**防御性**的：哪天这一页开始显示历史月（或服务端补上当月封账位），
 *  它才会真的生效。 */
export function isMonthSealed(sheet) {
  if (!sheet) return false
  if (sheet.sealed_at) return true
  const rows = Array.isArray(sheet.employees) ? sheet.employees : []
  // **只认「当月这一行（或顶层）的封账时刻」**。`previous_month.sealed_at` 说的是**上月**
  // 已经定稿 —— 它变成本月的期初，与**本月**的期末是不是定稿没有关系；拿它当判据的话，
  // 门店**第一次封账之后期末就永远填不了了**（这一页只显示当月，而封账只封已经过完的月）。
  // 所以拿不到这一位就**不锁定** —— 真正的锁在服务端那条月级写口上
  // （封账后再写 `closing_balance` → 409 `month_sealed`）。
  return rows.some((row) => row && row.sealed_at)
}

/** 上月封账那一句（票 04）：「2026-08 已封账（2026-09-24 10:00）」。
 *
 *  入参是服务端下发的 `previous_month`（`{month, sealed_at}`）。还没封账 / 老载荷没有
 *  这一位时给空串 —— 页面据此决定画「封账上月」那颗按钮，还是画这句已经封过的回执。
 *  封账行「看得出是什么时候封的」（验收 5）就靠这一句。 */
export function sealedMonthText(previous) {
  if (!previous || !previous.sealed_at) return ''
  const when = sealedAtText(previous.sealed_at)
  return previous.month ? `${previous.month} 已封账（${when}）` : `已封账（${when}）`
}

/** 待补排行（ADR 0166）的人序：**管理层整体先**（与卡片同一个组序口径），组内仍按
 *  `daysOf(person)` 降序，天数一样按列表位次（服务端已按职级 / 入职日期排好，别在浏览器
 *  里再排一遍组内次序）。`people` 传进来时已经筛掉了没缺口的人。
 *
 *  判层用的是服务端下发的 `is_manager`（除厨房采购外任一管理能力），**不看职级文字** ——
 *  与考勤卡片的分组同一条判据。 */
export function orderTodoPeople(people, daysOf) {
  return (people || [])
    .map((person, index) => ({ person, index }))
    .sort((a, b) => (
      Number(Boolean(b.person.is_manager)) - Number(Boolean(a.person.is_manager))
      || daysOf(b.person) - daysOf(a.person)
      || a.index - b.index
    ))
    .map((entry) => entry.person)
}
