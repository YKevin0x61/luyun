import { describe, expect, it } from 'vitest'
import {
  HOME_LINKS,
  countHygieneRejected,
  countHygieneReview,
  countHrReminders,
  countOverdueFixes,
  countPendingItems,
  countPendingLeaves,
  countStaffTasks,
  countTaskReviews,
  managerTodoRows,
  MANAGER_TODO_LIMIT,
  offDutyNames,
  onDutyNames,
  staffShiftCell,
  staffWorkCounts,
  workbenchHomeSummary,
} from '../workbenchHome.js'

// 工作台首页（票 06）的聚合口径：**只用已有接口的响应**算出那几个数字，
// 不多发一次请求、不新增端点，也不在这里做任何业务动作。
//
// 断言对着**接口真实形状**写（`/api/scheduling/day` 的 `groups[].people[]`、
// `/api/scheduling/inbox` 的 `requests[].kind`、`/api/hygiene/admin/daily-queue`
// 的 `items[].status`、`/api/hygiene/admin/fix` 的 `items[].deadline`）——
// 形状是从 `api/*.py` 与 `services/*` 读出来的，不是照着实现再抄一遍。

const DAY = {
  business_date: '2026-10-05',
  total: 3,
  off_count: 2,
  groups: [
    {
      shift: { id: 1, name: '白班' },
      count: 2,
      people: [{ id: 1, name: '张三', zone: '后厨' }, { id: 2, name: '李四', zone: null }],
    },
    { shift: { id: 2, name: '夜班' }, count: 1, people: [{ id: 3, name: '王五', zone: '洗碗间' }] },
  ],
  // 不在岗的：一个批了假、一个本来就休（`leave` 是服务端 `day_detail` 给的判据）。
  off_people: [
    { id: 4, name: '赵六', zone: null, overridden: true, leave: true },
    { id: 5, name: '孙平', zone: null, overridden: false, leave: false },
  ],
}

const INBOX = {
  today: '2026-10-05',
  requests: [
    { id: 1, kind: 'leave', employee_name: '张三' },
    { id: 2, kind: 'swap', employee_name: '李四' },
    { id: 3, kind: 'leave', employee_name: '王五' },
  ],
  without_rule: [],
}

const QUEUE = {
  date: '2026-10-05',
  is_today: true,
  items: [{ item_id: 1, status: '待验收' }],
  // 健康证到期那一块（2026-10 花名册改版加的）：**首页 2026-10-08 起不再读它** —— 那个
  // 数字并进了下面 `REMINDERS` 的 `certs`（同一件事不再两处报数）。留在这里是因为它仍是
  // `daily-queue` 已发布的响应形状。
  health_cert_due: { count: 2, items: [{ id: 5, name: '孙平', expires_on: '2026-09-01', state: 'expired' }] },
}

const FIX = {
  items: [
    { id: 1, status: '待回拍', deadline: '2026-10-05T02:00:00+08:00' },
    { id: 2, status: '待回拍', deadline: '2026-10-06T02:00:00+08:00' },
    { id: 3, status: '待验收', deadline: '2026-10-05T01:00:00+08:00' },
  ],
}

// 人事提醒那一格的三块（`GET /api/hygiene/admin/hr-reminders`）：`seniority.count` 只数
// 「该调的」（含历史欠调）、`birthdays.count` 是本月生日人数、`certs.count` 是健康证临期 /
// 过期人数（2026-10-08 从首页单独一格并进来）。
const REMINDERS = {
  seniority: {
    count: 2,
    items: [
      { id: 1, name: '张三', should_be: 300, current: 100, gap: 200, state: 'due', due_month: '2026-09' },
      { id: 2, name: '李四', should_be: 200, current: 0, gap: 200, state: 'due', due_month: '2026-10' },
    ],
  },
  birthdays: {
    count: 1,
    items: [{ id: 3, name: '王五', birthday: '10-14', on: '2026-10-14', day: 14, state: 'upcoming' }],
  },
  incomplete: { count: 0, items: [] },
  certs: { count: 1, items: [] },
}

describe('店长那三个数字', () => {
  it('待批请假只数请假，等对方点头的换班不算（它在店长这儿还看不到）', () => {
    expect(countPendingLeaves(INBOX)).toBe(2)
    expect(countPendingLeaves({ requests: [{ kind: 'swap' }] })).toBe(0)
    // 队列整个读不出来：给 null（页面画「—」），不是 0 —— 「没有待批」与「没读到」不是一回事。
    expect(countPendingLeaves(null)).toBeNull()
    expect(countPendingLeaves(undefined)).toBeNull()
  })

  it('待验收就是队列里那几条（不带日期时服务端已经只回「待验收」）', () => {
    expect(countPendingItems(QUEUE)).toBe(1)
    expect(countPendingItems({ items: [{ status: '待验收' }, { status: '待验收' }] })).toBe(2)
    // 回看某个历史营业日时会带上别的状态（已通过 / 待拍），那些不算。
    expect(countPendingItems({ items: [{ status: '已通过' }, { status: '待拍' }] })).toBe(0)
    expect(countPendingItems(null)).toBeNull()
  })

  it('逾期整改只数「过了截止时间、还等着回拍」那些', () => {
    const now = Date.parse('2026-10-05T03:00:00+08:00')
    // 1 号已超时且待回拍 → 算；2 号还没到点 → 不算；3 号是等验收（已回拍）→ 不算。
    expect(countOverdueFixes(FIX, now)).toBe(1)
    // 时间点换到 6 号：两张待回拍都过点了。
    expect(countOverdueFixes(FIX, Date.parse('2026-10-06T03:00:00+08:00'))).toBe(2)
    // 没有截止时间 / 坏时间戳的：不算逾期（判不了就不报）。
    expect(countOverdueFixes({ items: [{ status: '待回拍', deadline: null }] }, now)).toBe(0)
    expect(countOverdueFixes({ items: [{ status: '待回拍', deadline: '不是时间' }] }, now)).toBe(0)
    expect(countOverdueFixes(null, now)).toBeNull()
  })

  it('今天谁上班：按班次分组，名字取那些真上班的人（休的人不在里面）', () => {
    const groups = onDutyNames(DAY)
    expect(groups.map((group) => group.shift)).toEqual(['白班', '夜班'])
    expect(groups.map((group) => group.count)).toEqual([2, 1])
    expect(groups[0].names).toEqual(['张三', '李四'])
    // 名字缺失（花名册里刚被清掉）时不渲染空名字，也不抛错。
    expect(onDutyNames({ groups: [{ shift: { name: '白班' }, people: [{ id: 9, name: '' }] }] }))
      .toEqual([{ shift: '白班', count: 0, names: [] }])
    expect(onDutyNames(null)).toEqual([])
  })

  it('休假名单：请假与休分成两组、请假的排在前面（请假的人也在名单里）', () => {
    const off = offDutyNames(DAY)
    expect(off.map((group) => group.label)).toEqual(['请假', '休'])
    expect(off.map((group) => group.tone)).toEqual(['leave', 'rest'])
    expect(off.map((group) => group.count)).toEqual([1, 1])
    expect(off[0].names).toEqual(['赵六'])
    expect(off[1].names).toEqual(['孙平'])
  })

  it('休假名单：没有的那一组不占一行，`leave` 缺失按「休」算，空名字不渲染', () => {
    // 只有请假的人：不给一行空的「休 0 人」（页面渲染空名字行只会让人以为漏了谁）。
    expect(offDutyNames({ off_people: [{ id: 4, name: '赵六', leave: true }] }))
      .toEqual([{ label: '请假', tone: 'leave', count: 1, names: ['赵六'] }])
    // 只有休的人：同样只有一行。
    expect(offDutyNames({ off_people: [{ id: 5, name: '孙平' }] }))
      .toEqual([{ label: '休', tone: 'rest', count: 1, names: ['孙平'] }])
    // 名字缺失（花名册里刚被清掉）：不渲染空名字，也不抛错；人数跟着名字走。
    expect(offDutyNames({ off_people: [{ id: 9, name: '  ' }, { id: 4, name: '赵六', leave: true }] }))
      .toEqual([{ label: '请假', tone: 'leave', count: 1, names: ['赵六'] }])
    // 今天没人不在岗 / 响应里根本没有这一块：空数组（页面据此整块不渲染）。
    expect(offDutyNames({ groups: [] })).toEqual([])
    expect(offDutyNames(null)).toEqual([])
  })
})

describe('员工那一档', () => {
  const ME = {
    employee: { id: 1, name: '张三' },
    today: '2026-10-05',
    days: [{
      business_date: '2026-10-05',
      is_today: true,
      scheduled: true,
      shift_id: 1,
      shift_name: '白班',
      zone_id: 3,
      zone_name: '后厨',
      leave: false,
    }],
  }

  it('我的班次与工作区复用「今天」页那套翻译（休 / 请假 / 还没排分得开）', () => {
    expect(staffShiftCell(ME.days[0])).toEqual({
      headline: '白班', subline: '今天上班 · 后厨', tone: '',
    })
    expect(staffShiftCell({ scheduled: true, shift_id: null }).headline).toBe('休')
    expect(staffShiftCell({ scheduled: false }).headline).toBe('今天没有你的班')
    expect(staffShiftCell({ scheduled: true, shift_id: null, leave: true }).headline).toBe('请假')
    // 班次被删了：说「班次已调整」，不假装那天是休（跟「今天」页同一条口径）。
    expect(staffShiftCell({ scheduled: true, shift_id: 5, shift_name: null }).headline)
      .toBe('班次已调整')
    expect(staffShiftCell(null).headline).toBe('今天没有你的班')
  })

  it('我的待办条数：日常 + 专项 + 整改里没通过的那些，加上等我回应的换班', () => {
    const buckets = {
      daily: { items: [{ status: '待拍' }, { status: '待验收' }, { status: '已通过' }] },
      deep: { items: [{ status: '待拍' }] },
      fix: { items: [{ id: 1, status: '待回拍' }, { id: 2, status: '已通过' }] },
      requests: { incoming: [{ id: 7, kind: 'swap' }] },
    }
    expect(countPendingItems(buckets.daily)).toBe(1)
    const summary = workbenchHomeSummary({ identity: 'staff', me: ME, inbox: buckets.requests,
      daily: buckets.daily, deep: buckets.deep, fix: buckets.fix })
    expect(summary.view).toBe('staff')
    expect(summary.work.pending).toBe(4)
    // 三块分别数出来（首页只摊一个总数，但分块数在票尾要能对上）。日常那三条里
    // 只有「待拍」与「待验收」是没完成的 —— 与员工端「卫生待办」页三个角标同一口径。
    expect(summary.work.daily).toBe(2)
    expect(summary.work.deep).toBe(1)
    expect(summary.work.fix).toBe(1)
    // 等我回应的换班也算我的待办（在「今天」页那张卡上处理）。
    expect(summary.incoming).toBe(1)
  })

  it('拿不到数据时数出来是 0，不是 NaN', () => {
    const summary = workbenchHomeSummary({ identity: 'staff', me: null })
    // 一块都没读到：整格给 null（页面画「—」），不是 0 —— 「没有活」与「没读到」不是一回事。
    expect(summary.work.pending).toBeNull()
    expect(summary.incoming).toBeNull()
    expect(summary.me.shift.headline).toBe('今天没有你的班')
  })

  it('有一块待办读不出来时，总数不装作少了一块（给 null）', () => {
    const counts = staffWorkCounts({
      daily: { items: [{ status: '待拍' }] },
      deep: null,
      fix: { items: [{ id: 1, status: '待回拍' }] },
      requests: { incoming: [] },
    })
    expect(counts.daily).toBe(1)
    expect(counts.deep).toBeNull()
    expect(counts.pending).toBeNull()
    expect(counts.incoming).toBe(0)
  })
})

describe('按身份给两个视角', () => {
  it('店长：今天谁上班 + 四个数字（各自带跳转目标）', () => {
    const summary = workbenchHomeSummary({
      identity: 'super',
      day: DAY,
      inbox: INBOX,
      queue: QUEUE,
      fix: FIX,
      reminders: REMINDERS,
      now: Date.parse('2026-10-05T03:00:00+08:00'),
    })
    expect(summary.view).toBe('super')
    expect(summary.duty.total).toBe(3)
    expect(summary.duty.groups.map((group) => group.shift)).toEqual(['白班', '夜班'])
    // 不在岗的也在这份 summary 里（页面拿它渲染「请假 / 休」那两行）。
    expect(summary.duty.off.map((group) => group.label)).toEqual(['请假', '休'])
    expect(summary.leaves).toBe(2)
    expect(summary.reviews).toBe(1)
    expect(summary.fixes).toBe(1)
    expect(summary.reminders).toBe(4)
  })

  it('健康证到期不再是首页单独一格：它的数字并进人事提醒（2026-10-08 用户裁定）', () => {
    // 钉住「同一件事不再两处报数」：那一格的落点不该再存在，数字改由人事提醒承载。
    expect(HOME_LINKS.certs).toBeUndefined()
    expect(
      countHrReminders({ seniority: { count: 2 }, birthdays: { count: 1 }, certs: { count: 3 } }),
    ).toBe(6)
  })

  it('人事提醒：三块相加；少一块就给 null（不给一个偏小的「看着没事」的数）', () => {
    expect(countHrReminders(REMINDERS)).toBe(4)
    expect(
      countHrReminders({ seniority: { count: 0 }, birthdays: { count: 0 }, certs: { count: 0 } }),
    ).toBe(0)
    expect(
      countHrReminders({ seniority: { count: 2 }, birthdays: { count: 1 }, certs: { count: 1 } }),
    ).toBe(4)
    // 少一块：相加出来的数会偏小、看上去像「这个月没事」，所以整格按「没读到」办。
    expect(countHrReminders({ seniority: { count: 2 }, birthdays: { count: 1 } })).toBeNull()
    expect(countHrReminders({ seniority: { count: 2 }, certs: { count: 1 } })).toBeNull()
    expect(countHrReminders({ birthdays: { count: 1 }, certs: { count: 1 } })).toBeNull()
    // 计数缺失 / 不是数（服务端换了形状）同样按没读到。
    expect(
      countHrReminders({ seniority: { count: null }, birthdays: { count: 1 }, certs: { count: 1 } }),
    ).toBeNull()
    expect(
      countHrReminders({ seniority: { count: 'x' }, birthdays: { count: 1 }, certs: { count: 1 } }),
    ).toBeNull()
    expect(countHrReminders(null)).toBeNull()

    const summary = workbenchHomeSummary({ identity: 'super', reminders: REMINDERS })
    expect(summary.reminders).toBe(4)
    // 整块没读到（接口失败 / 还没回来）也是 null，不是 0。
    expect(workbenchHomeSummary({ identity: 'super' }).reminders).toBeNull()
  })

  it('员工：不摊店长那几个数字（两种视角互斥，不各显一半）', () => {
    const summary = workbenchHomeSummary({
      identity: 'staff',
      day: DAY,
      inbox: INBOX,
      queue: QUEUE,
      fix: FIX,
    })
    expect(summary.view).toBe('staff')
    expect(summary.duty).toBeNull()
    expect(summary.leaves).toBeNull()
    expect(summary.reviews).toBeNull()
    expect(summary.fixes).toBeNull()
    expect(summary.reminders).toBeNull()
  })

  it('身份还没探出来（null）：哪个视角都不给', () => {
    for (const identity of [null, undefined, '', 'admin']) {
      const summary = workbenchHomeSummary({ identity, day: DAY, inbox: INBOX })
      expect(summary.view, String(identity)).toBeNull()
      expect(summary.duty).toBeNull()
      expect(summary.me).toBeNull()
      expect(summary.reminders).toBeNull()
    }
  })
})

describe('数字点进去的地方', () => {
  it('四个数字各指一页专页，员工那两个指员工页', () => {
    expect(HOME_LINKS.leaves).toBe('/workbench/hr/scheduling/inbox')
    expect(HOME_LINKS.reviews).toBe('/workbench/floor/daily')
    expect(HOME_LINKS.fixes).toBe('/workbench/floor/fix')
    expect(HOME_LINKS.reminders).toBe('/workbench/hr/employees/reminders')
    expect(HOME_LINKS.duty).toBe('/workbench/hr/scheduling')
    expect(HOME_LINKS.myItems).toBe('/workbench/staff/clean')
    expect(HOME_LINKS.myRequests).toBe('/workbench/staff/today')
    // 任务：管理端任务页 / 首页待验收落段 / 员工「我的任务」。
    expect(HOME_LINKS.tasks).toBe('/workbench/tasks')
    expect(HOME_LINKS.tasksPending).toBe('/workbench/tasks?seg=pending')
    expect(HOME_LINKS.myTasks).toBe('/workbench/staff/tasks')
  })
})

describe('任务计数（2026-11-11 票 07）', () => {
  it('店长：只认数字，读不到给 null —— 「没有」与「没读到」不是一回事', () => {
    expect(countTaskReviews({ counts: { pending_review: 2 } })).toBe(2)
    expect(countTaskReviews({ counts: { pending_review: 0 } })).toBe(0)
    expect(countTaskReviews({ counts: {} })).toBeNull()
    expect(countTaskReviews({ counts: null })).toBeNull()
    expect(countTaskReviews(null)).toBeNull()
  })

  it('员工：待做 / 待我验收各取各的，都读不到才给 null', () => {
    expect(countStaffTasks({ counts: { todo: 2, review: 1 } })).toEqual({ todo: 2, review: 1 })
    expect(countStaffTasks({ counts: { todo: 0 } })).toEqual({ todo: 0, review: null })
    expect(countStaffTasks({ counts: {} })).toBeNull()
    expect(countStaffTasks(null)).toBeNull()
  })

  it('「等我处理」多一条任务待验收，夹在待验收与请假之间，点进任务页待验收段', () => {
    const now = Date.parse('2026-10-18T09:00:00+08:00')
    const queue = { items: [{ item_id: 1, shift: '白班', zone_name: '案板', item_name: '案板桌面', status: '待验收' }] }
    const inbox = { requests: [{ id: 7, kind: 'leave', employee_name: '张姐', start_date: '2026-10-18', end_date: '2026-10-19', days: [{}, {}] }] }
    const rows = managerTodoRows({ inbox, queue, fix: null, tasks: { counts: { pending_review: 3 } }, now })
    expect(rows.map((row) => row.kind)).toEqual(['验收', '任务', '请假'])
    const row = rows[1]
    expect(row.title).toBe('待验收任务')
    expect(row.meta).toContain('3 件')
    expect(row.to).toBe('/workbench/tasks?seg=pending')
    expect(row.tone).toBe('warn')
  })

  it('没有待验收 / 没读到 / 身份未定：都不插任务行', () => {
    const now = Date.now()
    expect(managerTodoRows({ tasks: { counts: { pending_review: 0 } }, now })).toEqual([])
    expect(managerTodoRows({ tasks: null, now })).toEqual([])
  })

  it('首页汇总把任务数带进两份视角', () => {
    const admin = workbenchHomeSummary({ identity: 'super', tasks: { counts: { pending_review: 4 } } })
    expect(admin.tasks).toBe(4)
    const staff = workbenchHomeSummary({ identity: 'staff', tasks: { counts: { todo: 2, review: 1 } } })
    expect(staff.tasks).toEqual({ todo: 2, review: 1 })
    expect(workbenchHomeSummary({ identity: null }).tasks).toBeNull()
  })
})

describe('店长首页「等我处理」：四个读数的展开版（2026-10-18 实用性改进）', () => {
  const now = Date.parse('2026-10-18T09:00:00+08:00')
  const queue = {
    items: [
      { item_id: 1, shift: '白班', zone_name: '案板', item_name: '案板桌面', status: '待验收', submitter_phone: '刘厨' },
      { item_id: 2, shift: '夜班', zone_name: '熟笼', item_name: '冰箱内部', status: '已通过' },
    ],
  }
  const inbox = {
    requests: [
      { id: 7, kind: 'leave', employee_name: '张姐', start_date: '2026-10-18', end_date: '2026-10-19', days: [{}, {}] },
      { id: 8, kind: 'swap', employee_name: '小陈', start_date: '2026-10-20', end_date: '2026-10-20', days: [{}] },
    ],
  }
  const fix = {
    items: [
      { id: 3, zone_name: '煎炸', ticket_type: '卫生', body_text: '地板有垃圾', status: '待回拍', deadline: '2026-10-18T08:00:00+08:00' },
      { id: 4, zone_name: '案板', ticket_type: '标签', body_text: '标签没贴', status: '待回拍', deadline: '2026-10-19T08:00:00+08:00' },
      { id: 5, zone_name: '明档1', ticket_type: '卫生', body_text: '已交', status: '待验收', deadline: '2026-10-17T08:00:00+08:00' },
    ],
  }

  it('三类各取「店长真能动手的」，按急迫排：逾期整改 → 待验收 → 待批请假', () => {
    const rows = managerTodoRows({ inbox, queue, fix, now })
    expect(rows.map((row) => row.kind)).toEqual(['整改', '验收', '请假'])
    // 只取逾期的整改（未到时限那条、已交的那条都不进来）
    expect(rows[0].title).toContain('煎炸')
    // 只取「待验收」的日常项
    expect(rows[1].title).toContain('案板')
    // 只取请假（换班要对方点头才进店长待办）
    expect(rows[2].title).toContain('张姐')
    expect(rows[2].meta).toContain('2 天')
    // 每条都能直达对应专页
    expect(rows.map((row) => row.to)).toEqual([
      '/workbench/floor/fix',
      '/workbench/floor/daily',
      '/workbench/hr/scheduling/inbox',
    ])
  })

  it('一块读不出来就是少一类，不编造条目', () => {
    expect(managerTodoRows({ inbox: null, queue, fix: null, now }).map((r) => r.kind)).toEqual(['验收'])
    expect(managerTodoRows({ inbox: null, queue: null, fix: null, now })).toEqual([])
  })

  it('聚合不截断，截断交给页面（标题要如实报「共 N 件」）', () => {
    const many = { items: Array.from({ length: 20 }, (_, i) => ({ item_id: i, shift: '白班', status: '待验收' })) }
    expect(managerTodoRows({ queue: many }).length).toBe(20)
    expect(MANAGER_TODO_LIMIT).toBe(6)
  })
})

describe('卫生复核 / 被驳回（2026-11-10 用户裁定，员工端只读接口）', () => {
  it('待我复核 = items + pending_past：压在更早营业日的旧账也要算', () => {
    expect(countHygieneReview({ items: [{}, {}], pending_past: [{}] })).toBe(3)
    expect(countHygieneReview({ items: [], pending_past: [] })).toBe(0)
    expect(countHygieneReview({ items: [{}] })).toBe(1)
    expect(countHygieneReview({ pending_past: [{}, {}] })).toBe(2)
  })

  it('两块都没有时给 null（页面画「—」），不把没读到说成 0', () => {
    expect(countHygieneReview(null)).toBeNull()
    expect(countHygieneReview({})).toBeNull()
    expect(countHygieneReview({ items: 'oops' })).toBeNull()
  })

  it('本周被驳回 = people[].驳回 求和；没这一列按 0 算', () => {
    expect(countHygieneRejected({ people: [{ 驳回: 2 }, { 驳回: 1 }, {}] })).toBe(3)
    expect(countHygieneRejected({ people: [] })).toBe(0)
    expect(countHygieneRejected({ people: [{ 驳回: '2' }] })).toBe(2)
  })

  it('读不到时给 null', () => {
    expect(countHygieneRejected(null)).toBeNull()
    expect(countHygieneRejected({})).toBeNull()
    expect(countHygieneRejected({ people: null })).toBeNull()
  })
})
