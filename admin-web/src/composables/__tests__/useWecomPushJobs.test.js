import { beforeEach, describe, expect, it, vi } from 'vitest'

// 票 08 页面那一半的验收：定时任务表单的数据来源是 `/meta` 的注册表（内容类型下拉 +
// 参数区），请求体是新形状（内容类型 + 参数 + 触发点，没有收件人），任务卡片显示的是
// 「订阅目标数」而不是某个群名。
//
// 断言的是**页面发出去的请求体**与**纯函数的输出**：选项从哪来、参数怎么初始化、确认框
// 说了什么。组件怎么组织这些数据可以改，这几条不能改。

const apiGet = vi.fn()
const apiPost = vi.fn()
const apiPut = vi.fn()
const apiDelete = vi.fn()

vi.mock('../../api/client', () => ({
  api: {
    get: (...args) => apiGet(...args),
    post: (...args) => apiPost(...args),
    put: (...args) => apiPut(...args),
    delete: (...args) => apiDelete(...args),
  },
}))

const {
  useWecomPush, scheduledTopics, defaultJobParams, jobPayload,
  normalizeJobSlots, defaultJobSlots, jobParamsForTopic, jobMissedLabel, jobLastSentLabel,
  sendNowConfirmText, canSendNow, jobTodayStateLabel,
} = await import('../useWecomPush.js')

/** 注册表（`/meta` 的 topics）：页面只认这一份，不自己维护名字表与参数形状。 */
const TOPICS = [
  {
    id: 'sales_report',
    name: '销售报表',
    triggers: ['scheduled'],
    default_schedule_time: '21:30',
    default_weekday: null,
    params_schema: {
      type: 'object',
      additionalProperties: false,
      properties: {
        station: {
          type: 'string',
          default: '',
          title: '档口',
          oneOf: [{ const: '', title: '全部（排除楼面）' }, { const: 'shulong', title: '熟笼档' }],
        },
      },
    },
    uischema: { type: 'VerticalLayout', elements: [] },
  },
  {
    id: 'reconcile_diff',
    name: '对账差异告警',
    triggers: ['scheduled', 'event'],
    default_schedule_time: '22:10',
    default_weekday: null,
    params_schema: {
      type: 'object',
      additionalProperties: false,
      properties: {},
    },
    uischema: { type: 'VerticalLayout', elements: [] },
  },
  {
    id: 'weekly_schedule',
    name: '下周排班表',
    triggers: ['scheduled'],
    weekly: true,
    default_schedule_time: '13:00',
    default_weekday: 6,
    params_schema: { type: 'object', additionalProperties: false, properties: {} },
    uischema: { type: 'VerticalLayout', elements: [] },
  },
  {
    id: 'hygiene_photo',
    name: '验收照片',
    triggers: ['event'],
    default_schedule_time: null,
    default_weekday: null,
    params_schema: { type: 'object', properties: {} },
    uischema: { type: 'VerticalLayout', elements: [] },
  },
]

function jobFixture(overrides = {}) {
  return {
    id: 3,
    name: '每日销售报表',
    topic_id: 'sales_report',
    topic_name: '销售报表',
    params: { station: '' },
    slots: [{ weekday: null, time: '21:30' }],
    schedule_time: '21:30',
    schedule_text: '每天 21:30',
    enabled: true,
    last_sent_date: '',
    last_sent_at: '',
    missed_slots: [],
    notes: '',
    target_count: 2,
    ...overrides,
  }
}

function metaPayload() {
  return { success: true, api_version: 'v8', topics: TOPICS, job_templates: [] }
}

beforeEach(() => {
  apiGet.mockReset()
  apiPost.mockReset()
  apiPut.mockReset()
  apiDelete.mockReset()
  apiGet.mockImplementation(async (path) => {
    if (path === '/api/wecom-push/meta') return metaPayload()
    if (path === '/api/wecom-push/jobs') return { success: true, jobs: [] }
    return {}
  })
  apiPost.mockResolvedValue({ success: true, job: jobFixture() })
  apiPut.mockResolvedValue({ success: true, job: jobFixture() })
})

describe('定时任务表单的内容类型下拉', () => {
  it('只列支持定时触发的内容类型（事件类不进下拉）', () => {
    expect(scheduledTopics({ topics: TOPICS }).map((topic) => topic.id))
      .toEqual(['sales_report', 'reconcile_diff', 'weekly_schedule'])
    expect(scheduledTopics({})).toEqual([])
  })
})

describe('任务的请求体', () => {
  it('新形状：内容类型 + 参数 + 触发点，没有任何收件人字段', () => {
    const payload = jobPayload({
      name: ' 每日销售报表 ',
      topicId: 'sales_report',
      params: { station: 'shulong' },
      slots: [{ weekday: null, time: '21:30' }],
      notes: ' 早班 ',
      enabled: true,
    }, TOPICS)

    expect(payload).toEqual({
      name: '每日销售报表',
      topic_id: 'sales_report',
      params: { station: 'shulong' },
      slots: [{ weekday: null, time: '21:30' }],
      schedule_time: '21:30',
      enabled: true,
      notes: '早班',
      mention_all: false,
    })
    // 旧的收件人字段一个都不能带：带上就会被后端明确拒绝
    expect(payload.webhook_id).toBeUndefined()
    expect(payload.push_type).toBeUndefined()
    expect(payload.date_range_mode).toBeUndefined()
  })

  it('时间不再进内容参数：参数里那几个键是这一类的 schema 说了算', () => {
    const payload = jobPayload({
      topicId: 'sales_report',
      params: { station: '' },
      slots: [{ weekday: null, time: '09:05' }],
    }, TOPICS)

    expect(payload.schedule_time).toBe('09:05')
    expect(payload.params.schedule_time).toBeUndefined()
    expect(payload.slots).toEqual([{ weekday: null, time: '09:05' }])
  })

  it('@所有人（v8）随任务上送，不是内容参数', () => {
    const payload = jobPayload({
      topicId: 'sales_report',
      params: { station: 'shulong' },
      slots: [{ weekday: null, time: '21:30' }],
      mentionAll: true,
    }, TOPICS)

    expect(payload.mention_all).toBe(true)
    expect(payload.params.mention_all).toBeUndefined()
    // 不勾时也要显式带 false：编辑一条勾过的任务时不带，后端会保住旧值。
    expect(jobPayload({ topicId: 'sales_report', slots: [{ weekday: null, time: '21:30' }] }, TOPICS).mention_all)
      .toBe(false)
  })

  it('一条任务可以有好几个触发点，星期几照原样上送', () => {
    const payload = jobPayload({
      topicId: 'sales_report',
      slots: [{ weekday: null, time: '11:30' }, { weekday: 2, time: '21:30' }],
    }, TOPICS)

    expect(payload.slots).toEqual([{ weekday: null, time: '11:30' }, { weekday: 2, time: '21:30' }])
    // 兼容字段只带第一条：旧后端不认 slots 时至少还能发一次
    expect(payload.schedule_time).toBe('11:30')
  })

  it('没填时间的行被丢掉；全空时退回注册表的默认时间', () => {
    expect(normalizeJobSlots([{ weekday: null, time: '' }, { weekday: 1, time: ' 09:05:00 ' }]))
      .toEqual([{ weekday: 1, time: '09:05' }])
    const payload = jobPayload({ topicId: 'reconcile_diff', slots: [] }, TOPICS)
    expect(payload.slots).toEqual([{ weekday: null, time: '22:10' }])
  })

  it('指定日期（v7）：有日期的那一行不带星期几，日期原样上送', () => {
    // 指定日期是一次性任务，与「星期几」互斥：表单里切到日期模式时 weekday 就置空了，
    // 这里再兜一层，免得切模式时残留的星期几让后端按周重复。
    expect(normalizeJobSlots([{ weekday: 3, date: '2026-12-01', time: '09:00' }]))
      .toEqual([{ weekday: null, time: '09:00', date: '2026-12-01' }])
    // 普通触发点的形状与 v6 逐字相同：没有日期就不带 date 键（旧后端不会因多一个键报错，
    // 但存量任务的 slots_json 不该被前端悄悄改形）。
    expect(normalizeJobSlots([{ weekday: null, date: '', time: '09:00' }]))
      .toEqual([{ weekday: null, time: '09:00' }])

    const payload = jobPayload({
      topicId: 'custom_message',
      params: { text: '记得领料' },
      slots: [{ date: '2026-12-01', time: '09:00:00' }],
    }, TOPICS)
    expect(payload.slots).toEqual([{ weekday: null, time: '09:00', date: '2026-12-01' }])
    expect(payload.schedule_time).toBe('09:00')
  })

  it('参数里还塞着旧的时间（旧调用方）时，把它当成一行触发点', () => {
    const payload = jobPayload({ topicId: 'sales_report', params: { station: '', schedule_time: '09:05' } }, TOPICS)

    expect(payload.slots).toEqual([{ weekday: null, time: '09:05' }])
    expect(payload.schedule_time).toBe('09:05')
  })
})

describe('切换内容类型时的参数区与推送时间', () => {
  it('参数按该类型的 schema 默认值初始化（前端不写死字段名）', () => {
    expect(defaultJobParams(TOPICS[0])).toEqual({ station: '' })
    expect(defaultJobParams(TOPICS[1])).toEqual({})
    expect(defaultJobParams(undefined)).toEqual({})
  })

  it('推送时间铺一行默认值：周任务带星期，其余是每天', () => {
    expect(defaultJobSlots(TOPICS[0])).toEqual([{ weekday: null, time: '21:30' }])
    expect(defaultJobSlots(TOPICS[2])).toEqual([{ weekday: 6, time: '13:00' }])
  })

  it('存量任务参数里 v6 之前的键被过滤掉（extra=forbid 会 400）', () => {
    expect(jobParamsForTopic(TOPICS[0], {
      schedule_time: '21:30', date_range_mode: 'today', station: 'shulong',
    })).toEqual({ station: 'shulong' })
    expect(jobParamsForTopic(TOPICS[1], { schedule_time: '22:10' })).toEqual({})
    expect(jobParamsForTopic(undefined, { station: '' })).toEqual({})
  })

  it('选一个内容类型就把参数与推送时间换成它的默认值', async () => {
    const { loadMeta, pickJobTopic, jobForm } = useWecomPush()
    await loadMeta()

    pickJobTopic('reconcile_diff')
    expect(jobForm.topic_id).toBe('reconcile_diff')
    expect(jobForm.params).toEqual({})
    expect(jobForm.slots).toEqual([{ weekday: null, time: '22:10' }])

    pickJobTopic('weekly_schedule')
    expect(jobForm.slots).toEqual([{ weekday: 6, time: '13:00' }])
  })
})

describe('保存任务', () => {
  it('新建走 POST /jobs，请求体带触发点列表', async () => {
    const { loadMeta, pickJobTopic, jobForm, saveJob } = useWecomPush()
    await loadMeta()
    pickJobTopic('sales_report')
    Object.assign(jobForm, { name: '每日销售报表', notes: '早班' })

    await saveJob()

    expect(apiPost).toHaveBeenCalledTimes(1)
    const [url, payload] = apiPost.mock.calls[0]
    expect(url).toBe('/api/wecom-push/jobs')
    expect(payload).toMatchObject({
      name: '每日销售报表',
      topic_id: 'sales_report',
      slots: [{ weekday: null, time: '21:30' }],
      notes: '早班',
      enabled: true,
    })
    expect(payload.params.schedule_time).toBeUndefined()
    expect(payload.webhook_id).toBeUndefined()
    // 保存后重新拉列表（卡片上的订阅目标数要跟着刷）
    expect(apiGet).toHaveBeenCalledWith('/api/wecom-push/jobs')
  })

  it('编辑既有任务：填回它的内容类型、参数与触发点，保存走 PUT', async () => {
    const { loadMeta, editJob, jobForm, saveJob } = useWecomPush()
    await loadMeta()
    editJob(jobFixture({
      id: 9,
      topic_id: 'reconcile_diff',
      topic_name: '对账差异告警',
      params: {},
      slots: [{ weekday: null, time: '22:10' }],
      name: '对账差异日报',
    }))

    expect(jobForm.params).toEqual({})
    expect(jobForm.slots).toEqual([{ weekday: null, time: '22:10' }])

    await saveJob()

    const [url, payload] = apiPut.mock.calls[0]
    expect(url).toBe('/api/wecom-push/jobs/9')
    expect(payload.topic_id).toBe('reconcile_diff')
    expect(payload.slots).toEqual([{ weekday: null, time: '22:10' }])
    expect(payload.schedule_time).toBe('22:10')
  })

  it('老响应只有 schedule_time 时，编辑页仍铺出一行', async () => {
    const { loadMeta, editJob, jobForm } = useWecomPush()
    await loadMeta()
    const legacy = jobFixture()
    delete legacy.slots
    editJob(legacy)

    expect(jobForm.slots).toEqual([{ weekday: null, time: '21:30' }])
  })

  it('一个时间都没有时不发请求，当场报错', async () => {
    const { loadMeta, pickJobTopic, jobForm, saveJob } = useWecomPush()
    await loadMeta()
    pickJobTopic('sales_report')
    Object.assign(jobForm, { name: '空时间', slots: [] })

    await expect(saveJob()).rejects.toThrow('推送时间')
    expect(apiPost).not.toHaveBeenCalled()
  })

  it('没选内容类型时不发请求，当场报错', async () => {
    const { jobForm, saveJob } = useWecomPush()
    Object.assign(jobForm, { name: '没类型', topic_id: '', params: {}, slots: [] })

    await expect(saveJob()).rejects.toThrow('内容类型')
    expect(apiPost).not.toHaveBeenCalled()
  })
})

describe('任务卡片的订阅目标数', () => {
  it('列表里的任务是后端给的目标数，页面不自己推', async () => {
    apiGet.mockImplementation(async (path) => {
      if (path === '/api/wecom-push/meta') return metaPayload()
      if (path === '/api/wecom-push/jobs') {
        return { success: true, jobs: [jobFixture({ target_count: 3 })] }
      }
      return {}
    })
    const { loadJobs, jobs } = useWecomPush()

    await loadJobs()

    expect(jobs.value[0].target_count).toBe(3)
    expect(jobs.value[0].topic_name).toBe('销售报表')
  })
})

// 一天可以有多个点：卡片上「上次发送」与「漏了哪个点」都必须报时刻，否则 11:30 与
// 21:30 两个点只看日期分不出是谁。
describe('任务卡上的发送痕迹（v6）', () => {
  it('上次发送报日期与时刻', () => {
    expect(jobLastSentLabel({ last_sent_at: '2026-11-23T21:30:04+08:00' })).toBe('上次发送：11-23 21:30')
  })

  it('没有记录时留白（页面自己写「未发送」）', () => {
    expect(jobLastSentLabel({})).toBe('')
    expect(jobLastSentLabel({ last_sent_at: '不是时间' })).toBe('')
    expect(jobLastSentLabel(null)).toBe('')
  })

  it('漏了几个点就点名几个时刻', () => {
    expect(jobMissedLabel({ missed_slots: ['11:30'] })).toBe('今天 11:30 漏发')
    expect(jobMissedLabel({ missed_slots: ['11:30', '21:30'] })).toBe('今天 11:30、21:30 漏发')
    expect(jobMissedLabel({ missed_slots: [] })).toBe('')
    expect(jobMissedLabel({})).toBe('')
    expect(jobMissedLabel(null)).toBe('')
  })
})

// 「立即发送」会把消息真的发到门店群、撤不回来：确认框必须说清"发给几个群"与字节数。
describe('立即发送的确认文案', () => {
  const JOB = { name: '每日销售报表', topic_name: '销售报表', target_count: 3 }

  it('写明将发给几个群、消息大小与正文首行', () => {
    const text = sendNowConfirmText({ job: JOB, bytes: 812, content: '今日营业额 ¥14525\n明细…' })

    expect(text).toContain('3 个群')
    expect(text).toContain('销售报表')
    expect(text).toContain('812 / 2048 字节')
    expect(text).toContain('无法撤回')
    expect(text).toContain('今日营业额')
  })

  it('预览为空时明确说"没有预览内容"，不再声称有当前预览', () => {
    const text = sendNowConfirmText({ job: JOB, bytes: 0, content: '' })

    expect(text).toContain('没有预览内容')
    expect(text).toContain('0 / 2048 字节')
    expect(text).not.toContain('当前预览对应的')
  })

  it('零订阅时说清这次发送会被拒绝，而不是假装发得出去', () => {
    const text = sendNowConfirmText({
      job: { ...JOB, target_count: 0 }, bytes: 10, content: 'x',
    })

    expect(text).toContain('没有任何群订阅')
    expect(text).toContain('订阅')
  })

  it('正文首行过长时截断，不让确认框被一整段顶开', () => {
    const text = sendNowConfirmText({ job: JOB, bytes: 100, content: `${'甲'.repeat(80)}\n第二行` })

    expect(text).toContain('…')
    expect(text).not.toContain('甲'.repeat(41))
  })

  it('没有预览内容就不允许点「立即发送」', () => {
    expect(canSendNow({ job: JOB, content: '有内容' })).toBe(true)
    expect(canSendNow({ job: JOB, content: '' })).toBe(false)
    // 只有空白字符同样不算"核对过内容"
    expect(canSendNow({ job: JOB, content: '   \n  ' })).toBe(false)
    expect(canSendNow({ job: null, content: '有内容' })).toBe(false)
  })
})

// 票 10：任务卡上「今天这一次到点了没发」。
//
// 判断在后端（`WeComPushService.today_schedule`，营业日 06:00 切、周规则、每个触发点
// 各自的状态都用调度循环同一把尺子），前端只负责把它说成一句人话 —— 所以这里钉的是
// 文案与「未知值一律留白」，不重复测营业日。
describe('任务卡上的「今天发没发」（票 10）', () => {
  it('漏了、还没到点、已发各有各的说法', () => {
    expect(jobTodayStateLabel('missed')).toBe('今日未发送')
    expect(jobTodayStateLabel('pending')).toBe('今天还没到点')
    expect(jobTodayStateLabel('sent')).toBe('今天已发送')
  })

  it('停用与未知值留白（停用的任务卡片上已经有一枚「停用」徽章）', () => {
    expect(jobTodayStateLabel('off')).toBe('')
    expect(jobTodayStateLabel('')).toBe('')
    expect(jobTodayStateLabel(null)).toBe('')
    expect(jobTodayStateLabel(undefined)).toBe('')
    expect(jobTodayStateLabel('未来的新状态')).toBe('')
  })
})