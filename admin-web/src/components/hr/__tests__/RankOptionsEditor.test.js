// @vitest-environment jsdom
/**
 * 「人事 · 职级选项」编辑器（ADR 0166；2026-11-30 起住在工作台「员工 → 职级」页）。
 *
 * 这里只钉四件用户真会碰到的事：
 *   1. 保存时 **id 原样往返**（丢了 id 的改名会被服务端当成删档，在用的人会拦下来）；
 *   2. 标签两端空白在提交前去掉；
 *   3. 少于 2 档 / 重名先在本地拦住，不打接口；
 *   4. 服务端的「还有 N 人在用」原样显示出来。
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'

const apiGet = vi.fn()
const apiPut = vi.fn()

vi.mock('../../../api/client', () => ({
  api: {
    get: (...args) => apiGet(...args),
    put: (...args) => apiPut(...args),
  },
}))

const RankOptionsEditor = (await import('../RankOptionsEditor.vue')).default

const ITEMS = [
  { id: 'a-supervisor', label: 'A级主管' },
  { id: 'supervisor', label: '主管' },
  { id: 'staff', label: '员工' },
]

async function mountEditor(items = ITEMS) {
  apiGet.mockResolvedValue({ items })
  const wrapper = mount(RankOptionsEditor)
  await flushPromises()
  return wrapper
}

function labelsOf(wrapper) {
  return wrapper.findAll('.ranks-row input').map((input) => input.element.value)
}

describe('职级编辑器', () => {
  beforeEach(() => {
    apiGet.mockReset()
    apiPut.mockReset()
  })

  it('按服务端顺序列出档位，序号从 1 开始', async () => {
    const wrapper = await mountEditor()
    expect(labelsOf(wrapper)).toEqual(['A级主管', '主管', '员工'])
    expect(wrapper.findAll('.ranks-no').map((node) => node.text())).toEqual(['1', '2', '3'])
    expect(apiGet).toHaveBeenCalledWith('/api/employee-ranks')
  })

  it('保存把 id 原样带回、标签去两端空白', async () => {
    const wrapper = await mountEditor()
    apiPut.mockResolvedValue({
      items: [
        { id: 'a-supervisor', label: 'A级主管' },
        { id: 'supervisor', label: '副主管' },
        { id: 'staff', label: '员工' },
      ],
    })
    await wrapper.findAll('.ranks-row input')[1].setValue('  副主管  ')
    const saveButton = wrapper.findAll('button').find((button) => button.text() === '保存职级')
    await saveButton.trigger('click')
    await flushPromises()

    expect(apiPut).toHaveBeenCalledWith('/api/employee-ranks', {
      items: [
        { id: 'a-supervisor', label: 'A级主管' },
        { id: 'supervisor', label: '副主管' },
        { id: 'staff', label: '员工' },
      ],
    })
    expect(wrapper.find('[role="status"]').text()).toBe('已保存')
  })

  it('少于 2 档先在本地拦住，不打接口', async () => {
    const wrapper = await mountEditor()
    const removeButtons = wrapper.findAll('button').filter((button) => button.text() === '删除')
    await removeButtons[2].trigger('click')
    await removeButtons[1].trigger('click')
    expect(labelsOf(wrapper)).toEqual(['A级主管'])
    await wrapper.findAll('button').find((button) => button.text() === '保存职级').trigger('click')
    await flushPromises()

    expect(wrapper.find('[role="alert"]').text()).toBe('职级至少要保留 2 档')
    expect(apiPut).not.toHaveBeenCalled()
  })

  it('重名先在本地拦住，不打接口', async () => {
    const wrapper = await mountEditor()
    await wrapper.findAll('.ranks-row input')[0].setValue('主管')
    await wrapper.findAll('button').find((button) => button.text() === '保存职级').trigger('click')
    await flushPromises()

    expect(wrapper.find('[role="alert"]').text()).toBe('职级名不能重复')
    expect(apiPut).not.toHaveBeenCalled()
  })

  it('上移下移直接改顺序，第一行不能上移、最后一行不能下移', async () => {
    const wrapper = await mountEditor()
    const rows = wrapper.findAll('.ranks-row')
    expect(rows[0].find('[aria-label="上移"]').attributes('disabled')).toBeDefined()
    expect(rows[2].find('[aria-label="下移"]').attributes('disabled')).toBeDefined()

    await rows[2].find('[aria-label="上移"]').trigger('click')
    expect(labelsOf(wrapper)).toEqual(['A级主管', '员工', '主管'])
  })

  it('服务端说「还有人在用」就原样显示，不改写文案', async () => {
    const wrapper = await mountEditor()
    apiPut.mockRejectedValue(new Error('还有 2 人在用「领班」，先去花名册把这些人改到别的职级'))
    const removeButtons = wrapper.findAll('button').filter((button) => button.text() === '删除')
    await removeButtons[1].trigger('click')
    await wrapper.findAll('button').find((button) => button.text() === '保存职级').trigger('click')
    await flushPromises()

    expect(wrapper.find('[role="alert"]').text()).toBe('还有 2 人在用「领班」，先去花名册把这些人改到别的职级')
  })
})
