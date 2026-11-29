// @vitest-environment jsdom
import { describe, expect, it } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'

import PushParamsForm from '../PushParamsForm.vue'

// 票面验收项：**注册表新增一类内容类型时前端零改动**。
//
// 所以这里的夹具是一个前端代码里从未出现过的内容类型（id、字段名、下拉选项都是新的），
// 唯一来源是后端 `/meta` 会给的那份 schema + uischema。断言的是渲染出来的控件与
// emit 出去的参数对象 —— 只要参数区是照 schema 渲染的，这个用例就成立；哪天有人把
// 「销售报表有哪几个字段」写进前端，它立刻红。

/** 一个假的内容类型：模拟后端 `/meta` 里 topics[0] 的形状。 */
const FAKE_TOPIC = {
  id: 'fake_ops_watermark',
  name: '夹具内容类型',
  triggers: ['scheduled'],
  default_schedule_time: '07:15',
  contains_employee_photos: false,
  params_schema: {
    type: 'object',
    additionalProperties: false,
    title: 'FakeOpsParams',
    properties: {
      schedule_time: {
        type: 'string',
        default: '07:15',
        pattern: '^([01]\\d|2[0-3]):[0-5]\\d$',
        title: '推送时间',
        description: '每天在这个时间推送（营业日口径）。',
      },
      level: {
        type: 'string',
        default: 'warn',
        title: '水位等级',
        oneOf: [
          { const: 'warn', title: '告警' },
          { const: 'recover', title: '恢复' },
        ],
      },
      note: { type: 'string', default: '', title: '备注' },
    },
  },
  uischema: {
    type: 'VerticalLayout',
    elements: [
      {
        type: 'Control',
        scope: '#/properties/schedule_time',
        label: '推送时间',
        options: { control: 'time' },
      },
      {
        type: 'Control',
        scope: '#/properties/level',
        label: '水位等级',
        options: { control: 'select' },
      },
      {
        type: 'Control',
        scope: '#/properties/note',
        label: '备注',
        options: { control: 'text' },
      },
    ],
  },
}

function mountForm(overrides = {}) {
  return mount(PushParamsForm, {
    props: {
      schema: FAKE_TOPIC.params_schema,
      uischema: FAKE_TOPIC.uischema,
      data: { schedule_time: '07:15', level: 'warn', note: '' },
      ...overrides,
    },
  })
}

/** 自绘下拉：点触发器打开浮层，返回浮层里的 role=option 节点。 */
async function openSelectOptions(wrapper) {
  const trigger = wrapper.find('.luyun-select-trigger')
  expect(trigger.exists(), '参数区里没有自绘下拉').toBe(true)
  if (trigger.attributes('aria-expanded') !== 'true') await trigger.trigger('click')
  const menuId = trigger.attributes('aria-controls')
  return wrapper.findAll(`#${menuId} [role="option"]`)
}

/** 按选项 value 选中（等价原来原生 select 的 setValue）。 */
async function pickSelectOption(wrapper, value) {
  const options = await openSelectOptions(wrapper)
  const option = options.find((node) => node.attributes('data-value') === String(value))
  expect(option, `下拉里没有 value=${value} 的选项`).toBeTruthy()
  await option.trigger('click')
  await flushPromises()
}

describe('参数区由注册表的 schema + uischema 渲染', () => {
  it('前端从未见过的内容类型也能渲染出它的每个参数', () => {
    const wrapper = mountForm()

    expect(wrapper.text()).toContain('推送时间')
    expect(wrapper.text()).toContain('水位等级')
    expect(wrapper.text()).toContain('备注')
  })

  it('时间字段是 time 控件（后端说「时间用 time 控件」）', () => {
    const wrapper = mountForm()

    expect(wrapper.find('input[type="time"]').exists()).toBe(true)
  })

  it('下拉的选项来自 schema 的 oneOf，不是页面上写死的', async () => {
    const wrapper = mountForm()
    const trigger = wrapper.find('.luyun-select-trigger')

    expect(trigger.exists(), '参数区里没有自绘下拉').toBe(true)
    const labels = (await openSelectOptions(wrapper))
      .map((option) => option.text())
      .filter(Boolean)
    expect(labels).toEqual(['告警', '恢复'])
  })

  it('说明文字也一起渲染（description 属于注册表）', () => {
    const wrapper = mountForm()

    expect(wrapper.text()).toContain('每天在这个时间推送')
  })

  it('空 schema / 空 uischema 不炸（页面加载中途也能挂）', () => {
    const wrapper = mount(PushParamsForm, { props: {} })

    expect(wrapper.find('.wp-params-form').exists()).toBe(true)
  })
})

describe('参数变化回给调用方', () => {
  it('改一个字段就把整个参数对象 emit 出去（其余字段带着）', async () => {
    const wrapper = mountForm()

    await wrapper.find('input[type="time"]').setValue('08:30')

    const events = wrapper.emitted('update:data')
    expect(events, '改一个字段要回一个 update:data').toBeTruthy()
    expect(events.at(-1)[0]).toMatchObject({ schedule_time: '08:30', level: 'warn' })
  })

  it('选下拉也回一个完整的参数对象', async () => {
    const wrapper = mountForm()

    await pickSelectOption(wrapper, 'recover')

    const events = wrapper.emitted('update:data')
    expect(events.at(-1)[0]).toMatchObject({ level: 'recover', schedule_time: '07:15' })
  })

  it('父组件换一份参数（切内容类型 / 编辑任务）时表单跟着变', async () => {
    const wrapper = mountForm()

    await wrapper.setProps({ data: { schedule_time: '09:45', level: 'recover', note: 'x' } })

    // jsdom 的原生 time 控件会把值补成 HH:MM:SS（组件在 change 那一步会修剪回 HH:MM）
    expect(wrapper.find('input[type="time"]').element.value).toMatch(/^09:45/)
    expect(wrapper.find('.luyun-select-value').text()).toBe('恢复')
  })
})

// D3：「档口」下拉默认显示空白。vanilla 渲染器给每个 select 前面硬编码了一个没有文案的
// `<option value="">`，而「全部（排除楼面）」的 const 恰好也是空串 —— 浏览器按 value
// 选中前面那个 ⇒ 一行空白；从下拉里挑「全部（排除楼面）」也还是空白。
// 这里用**注册表真实的形状**（oneOf 里带一个 const 空串的选项）钉住三件事：
// 空值选项有文案、默认值空串时显示的就是它、选中它回传的仍是空串。
describe('下拉的空值选项（D3：档口不能显示成空白）', () => {
  const STATION_SCHEMA = {
    type: 'object',
    additionalProperties: false,
    properties: {
      station: {
        type: 'string',
        default: '',
        title: '档口',
        description: '只推某个档口；空 = 全部（排除楼面）。',
        oneOf: [
          { const: '', title: '全部（排除楼面）' },
          { const: 'chuanqi', title: '传菜' },
          { const: 'paicai', title: '派菜' },
        ],
      },
    },
  }
  const STATION_UISCHEMA = {
    type: 'VerticalLayout',
    elements: [
      {
        type: 'Control',
        scope: '#/properties/station',
        label: '档口',
        options: { control: 'select' },
      },
    ],
  }

  function mountStation(station = '') {
    return mount(PushParamsForm, {
      props: {
        schema: STATION_SCHEMA, uischema: STATION_UISCHEMA, data: { station },
      },
    })
  }

  it('空值选项带可读文案，且下拉里只剩一个 value="" 的选项', async () => {
    const options = await openSelectOptions(mountStation())

    expect(options.map((option) => option.attributes('data-value'))).toEqual(['', 'chuanqi', 'paicai'])
    // 两个 value="" 的选项正是 D3 的根因：浏览器会选中前面那个空文案的
    expect(options.filter((option) => option.attributes('data-value') === '')).toHaveLength(1)
    // 没有任何一个选项是「看得见的空白」
    const texts = options.map((option) => option.text())
    expect(texts.filter((text) => text.trim() === '')).toEqual([])
    expect(texts).toEqual(['全部（排除楼面）', '传菜', '派菜'])
  })

  it('默认值空串时显示「全部（排除楼面）」，不是空白', () => {
    const value = mountStation().find('.luyun-select-value')

    expect(value.text()).toBe('全部（排除楼面）')
    // 占位态的灰字样式不能落到这个真实选项上
    expect(value.classes()).not.toContain('is-placeholder')
  })

  it('选中「全部（排除楼面）」回传空串（写回后仍显示文案）', async () => {
    const wrapper = mountStation('chuanqi')
    expect(wrapper.find('.luyun-select-value').text()).toBe('传菜')

    await pickSelectOption(wrapper, '')

    const data = wrapper.emitted('update:data').at(-1)[0]
    expect(data.station).toBe('')
    // 父组件把这份参数写回来：不能又变回一行空白
    await wrapper.setProps({ data })
    expect(wrapper.find('.luyun-select-value').text()).toBe('全部（排除楼面）')
  })

  it('选档口回传的是档口 id（空值那条路没有把别的选项带坏）', async () => {
    const wrapper = mountStation()

    await pickSelectOption(wrapper, 'paicai')

    expect(wrapper.emitted('update:data').at(-1)[0]).toMatchObject({ station: 'paicai' })
  })

  it('没有空值选项的字段保持原样：前面仍是「清空」项（选中=清空）', async () => {
    const wrapper = mountForm()
    const options = await openSelectOptions(wrapper)

    // 第一项文案为空 = 原 vanilla 渲染器硬编码的那个空 option，语义是「清空」
    expect(options.map((option) => option.text())).toEqual(['', '告警', '恢复'])
    expect(options[0].attributes('data-value')).toBe('')

    await options[0].trigger('click')
    await flushPromises()
    const data = wrapper.emitted('update:data').at(-1)[0]
    // 「清空」＝把值去掉（后端按默认值处理），不是写一个空串进去
    expect(data.level).toBeUndefined()
  })
})
