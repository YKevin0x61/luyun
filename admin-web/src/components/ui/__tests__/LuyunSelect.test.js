// @vitest-environment jsdom
import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import { nextTick } from 'vue'
import LuyunSelect from '../LuyunSelect.vue'

const OPTIONS = [
  { value: '24', label: '24 小时' },
  { value: '48', label: '48 小时' },
  { value: '168', label: '7 天' },
]

function mountSelect(props = {}) {
  return mount(LuyunSelect, {
    attachTo: document.body,
    props: { modelValue: '24', options: OPTIONS, ariaLabel: '时间', ...props },
  })
}

function pointerdown(target) {
  target.dispatchEvent(new Event('pointerdown', { bubbles: true }))
}

describe('LuyunSelect', () => {
  it('点开列出全部选项（选中项打勾），点一项把值 emit 出去并收起', async () => {
    const wrapper = mountSelect()
    expect(wrapper.get('.luyun-select-value').text()).toBe('24 小时')
    expect(wrapper.get('.luyun-select-trigger').attributes('aria-expanded')).toBe('false')

    await wrapper.get('.luyun-select-trigger').trigger('click')
    expect(wrapper.get('.luyun-select-trigger').attributes('aria-expanded')).toBe('true')
    expect(wrapper.get('.luyun-select-menu').attributes('role')).toBe('listbox')

    const options = wrapper.findAll('.luyun-select-option')
    expect(options.map((node) => node.text())).toEqual(['24 小时', '48 小时', '7 天'])
    expect(options[0].attributes('aria-selected')).toBe('true')
    expect(options[1].attributes('aria-selected')).toBe('false')
    // 选中项才画勾
    expect(options[0].find('.luyun-select-check').exists()).toBe(true)
    expect(options[1].find('.luyun-select-check').exists()).toBe(false)

    await wrapper.get('[data-value="168"]').trigger('click')
    expect(wrapper.emitted('update:modelValue')[0]).toEqual(['168'])
    expect(wrapper.emitted('change')[0]).toEqual(['168'])
    expect(wrapper.find('.luyun-select-menu').exists()).toBe(false)
    wrapper.unmount()
  })

  it('禁用项点了不 emit，也不收起', async () => {
    const wrapper = mountSelect({
      options: [
        { value: '24', label: '24 小时' },
        { value: '48', label: '48 小时（已停用）', disabled: true },
      ],
    })
    await wrapper.get('.luyun-select-trigger').trigger('click')
    const disabled = wrapper.get('[data-value="48"]')
    expect(disabled.attributes('aria-disabled')).toBe('true')
    await disabled.trigger('click')
    expect(wrapper.emitted('update:modelValue')).toBeUndefined()
    expect(wrapper.find('.luyun-select-menu').exists()).toBe(true)
    wrapper.unmount()
  })

  it('点的还是当前那一项时不 emit，只收起', async () => {
    const wrapper = mountSelect()
    await wrapper.get('.luyun-select-trigger').trigger('click')
    await wrapper.get('[data-value="24"]').trigger('click')

    expect(wrapper.emitted('update:modelValue')).toBeUndefined()
    expect(wrapper.find('.luyun-select-menu').exists()).toBe(false)
    wrapper.unmount()
  })

  it('点浮层外面收起；点浮层里面不算外面', async () => {
    const wrapper = mountSelect()
    await wrapper.get('.luyun-select-trigger').trigger('click')

    pointerdown(wrapper.get('.luyun-select-option').element)
    await nextTick()
    expect(wrapper.find('.luyun-select-menu').exists()).toBe(true)

    pointerdown(document.body)
    await nextTick()
    expect(wrapper.find('.luyun-select-menu').exists()).toBe(false)
    wrapper.unmount()
  })

  it('Esc 收起并把焦点还给触发按钮', async () => {
    const wrapper = mountSelect()
    const trigger = wrapper.get('.luyun-select-trigger')
    await trigger.trigger('click')

    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    await nextTick()
    await nextTick()

    expect(wrapper.find('.luyun-select-menu').exists()).toBe(false)
    expect(document.activeElement).toBe(trigger.element)
    wrapper.unmount()
  })

  it('键盘：向下键打开并落到下一项，回车选中', async () => {
    const wrapper = mountSelect()
    const trigger = wrapper.get('.luyun-select-trigger')

    await trigger.trigger('keydown', { key: 'ArrowDown' })
    expect(wrapper.find('.luyun-select-menu').exists()).toBe(true)
    // 从当前选中项（24 小时）往下走一格
    await trigger.trigger('keydown', { key: 'Enter' })

    expect(wrapper.emitted('update:modelValue')[0]).toEqual(['48'])
    expect(wrapper.find('.luyun-select-menu').exists()).toBe(false)
    wrapper.unmount()
  })

  it('只有一项或没有选项时不给开（禁用态同理）', async () => {
    const empty = mountSelect({ options: [] })
    await empty.get('.luyun-select-trigger').trigger('click')
    expect(empty.find('.luyun-select-menu').exists()).toBe(false)
    empty.unmount()

    const disabled = mountSelect({ disabled: true })
    await disabled.get('.luyun-select-trigger').trigger('click')
    expect(disabled.find('.luyun-select-menu').exists()).toBe(false)
    disabled.unmount()
  })

  it('值找不到对应项时显示 placeholder，不显示空按钮', () => {
    const wrapper = mountSelect({ modelValue: 'nope', placeholder: '请选择' })
    expect(wrapper.get('.luyun-select-value').text()).toBe('请选择')
    expect(wrapper.get('.luyun-select-value').classes()).toContain('is-placeholder')
    wrapper.unmount()
  })

  it('视口底部有固定底栏时，按底栏上沿算空间，下边不够就往上翻', async () => {
    const wrapper = mountSelect()
    const trigger = wrapper.get('.luyun-select-trigger').element
    trigger.getBoundingClientRect = () => ({
      top: 462, bottom: 506, left: 0, right: 200, width: 200, height: 44, x: 0, y: 462,
      toJSON() {},
    })
    const bar = document.createElement('div')
    bar.style.position = 'fixed'
    bar.getBoundingClientRect = () => ({
      top: 660, bottom: 768, left: 0, right: 1024, width: 1024, height: 108, x: 0, y: 660,
      toJSON() {},
    })
    document.body.appendChild(bar)
    const original = document.elementsFromPoint
    document.elementsFromPoint = () => [bar]

    await wrapper.get('.luyun-select-trigger').trigger('click')
    await nextTick()

    // 没有底栏时下方还有 254px，会往下开；按底栏上沿算只剩 146px，于是翻到上方。
    expect(wrapper.classes()).toContain('is-up')
    wrapper.unmount()
    bar.remove()
    document.elementsFromPoint = original
  })
})
