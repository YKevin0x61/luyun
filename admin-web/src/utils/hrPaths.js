/** 人事组（2026-11-29 整合后）的四个域根与页内 tab 地址 —— 一处定义。
 *
 *  人事原来有九个并列入口（月历 / 待办 / 班次表 / 花名册 / 培训 / 人事提醒 /
 *  加班补钟审批 / 考勤表 / 节假日日历），顶栏下拉与手机页头摊成九行。现在按「同一件事
 *  的分面」收成四个域：排班（月历 + 待办 + 班次表 + 加班补钟）、考勤（考勤表 + 节假日）、
 *  员工（花名册 + 人事提醒）、培训（保留自己页内那七个栏）。
 *
 *  域根就是默认 tab：排班落月历、考勤落考勤表、员工落花名册、培训本身就是那一页。
 *  tab 各自有独立地址（刷新、书签、登录回跳都落在同一个 tab 上），但旧地址一条都不留
 *  —— 不做别名、不做重定向，自然 404；只由 loginNext.js 在登录入口把老 ?next= 换成新地址。
 *
 *  这里只放路径与显示用的短名：页面标题、身份与能力键仍归 router/pageRoutes.json。
 */
export const HR_SCHEDULING_PATH = '/workbench/hr/scheduling'
export const HR_SCHEDULING_INBOX_PATH = '/workbench/hr/scheduling/inbox'
export const HR_SCHEDULING_SHIFTS_PATH = '/workbench/hr/scheduling/shifts'
export const HR_SCHEDULING_OVERTIME_PATH = '/workbench/hr/scheduling/overtime'

export const HR_ATTENDANCE_PATH = '/workbench/hr/attendance'
export const HR_ATTENDANCE_HOLIDAYS_PATH = '/workbench/hr/attendance/holidays'

export const HR_EMPLOYEES_PATH = '/workbench/hr/employees'
export const HR_EMPLOYEES_REMINDERS_PATH = '/workbench/hr/employees/reminders'
// 职级（2026-11-30 用户裁定）：从设置页搬来单开一页，挂在员工域第三个页签。
export const HR_EMPLOYEES_RANKS_PATH = '/workbench/hr/employees/ranks'

export const HR_TRAINING_PATH = '/workbench/hr/training'

/** 人事四个域在顶栏 / rail / 手机页头里的短名（顺序就是下拉里的顺序）。
 *  页面自己的 H1 仍用全名（排班月历 / 加班补钟审批 …），这里只解决「域根叫什么」。 */
export const HR_SECTION_LINKS = [
  { path: HR_SCHEDULING_PATH, title: '排班' },
  { path: HR_ATTENDANCE_PATH, title: '考勤' },
  { path: HR_EMPLOYEES_PATH, title: '员工' },
  { path: HR_TRAINING_PATH, title: '培训' },
]

/** 每个域的页内 tab。tab 的顺序由用户定：排班的默认落点是月历（店长每天先看今天谁上班），
 *  考勤的默认落点是考勤表，员工的默认落点是花名册。培训不设外层 tab（它自己页内已有
 *  七个栏，外面再套一层就是两条横条叠在一起）。 */
export const HR_SECTION_TABS = {
  scheduling: {
    label: '排班',
    path: HR_SCHEDULING_PATH,
    tabs: [
      { to: HR_SCHEDULING_PATH, label: '月历' },
      { to: HR_SCHEDULING_INBOX_PATH, label: '待办', key: 'inbox' },
      { to: HR_SCHEDULING_SHIFTS_PATH, label: '班次表' },
      { to: HR_SCHEDULING_OVERTIME_PATH, label: '加班补钟' },
    ],
  },
  attendance: {
    label: '考勤',
    path: HR_ATTENDANCE_PATH,
    tabs: [
      { to: HR_ATTENDANCE_PATH, label: '考勤表' },
      { to: HR_ATTENDANCE_HOLIDAYS_PATH, label: '节假日' },
    ],
  },
  employees: {
    label: '员工',
    path: HR_EMPLOYEES_PATH,
    tabs: [
      { to: HR_EMPLOYEES_PATH, label: '花名册' },
      { to: HR_EMPLOYEES_REMINDERS_PATH, label: '人事提醒' },
      { to: HR_EMPLOYEES_RANKS_PATH, label: '职级' },
    ],
  },
  training: {
    label: '培训',
    path: HR_TRAINING_PATH,
    tabs: [{ to: HR_TRAINING_PATH, label: '培训' }],
  },
}
