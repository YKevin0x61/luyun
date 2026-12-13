// @vitest-environment jsdom
import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import LocalReleasePanel from '../LocalReleasePanel.vue'

const COMMIT = 'a'.repeat(40)
const SHA = 'b'.repeat(64)

function release(version, overrides = {}) {
  return {
    version,
    tag: `v${version}`,
    app_version: version,
    commit: COMMIT,
    requirements_fingerprint: `sha256:${'c'.repeat(64)}`,
    sha256: SHA,
    size: 48 * 1024 * 1024,
    filename: `luyun-release-bundle-${version}.tar.gz`,
    uploaded_at: '2026-12-13T12:00:00+08:00',
    uploaded_by: 'admin',
    original_filename: `luyun-release-bundle-${version}.tar.gz`,
    original_checksums_filename: 'SHA256SUMS',
    valid: true,
    problem: '',
    is_current: false,
    is_job_target: false,
    is_applicable: true,
    ...overrides,
  }
}

const META = {
  current_version: '0.10.0',
  store_dir: '/srv/luyun/data/release_bundles',
  keep_versions: 5,
  max_upload_mb: 512,
  max_extract_mb: 2048,
}

function mountPanel(props = {}) {
  return mount(LocalReleasePanel, {
    props: {
      releases: [release('0.10.1')],
      meta: META,
      ...props,
    },
  })
}

async function openApply(wrapper, version = '0.10.1') {
  const row = wrapper.findAll('tbody tr').find((tr) => tr.text().includes(`v${version}`))
  const button = row.findAll('button').find((b) => b.text() === '应用此版本')
  await button.trigger('click')
  return wrapper.get('.modal-overlay')
}

describe('本机发行包面板', () => {
  it('应用确认框给出版本 / commit / 完整 SHA256 / 大小 / 当前版本，并要求输入版本号', async () => {
    const wrapper = mountPanel()
    const dialog = await openApply(wrapper)
    const message = dialog.get('.modal-box > p').text()
    expect(message).toContain('v0.10.1')
    expect(message).toContain(COMMIT)
    expect(message).toContain(SHA)
    expect(message).toContain('48.00 MB')
    expect(message).toContain('当前运行版本：0.10.0')

    const confirm = dialog.findAll('.modal-footer button').at(1)
    expect(confirm.attributes('disabled')).toBeDefined()
    await dialog.get('textarea').setValue('0.10.')
    expect(confirm.attributes('disabled')).toBeDefined()
    await dialog.get('textarea').setValue('0.10.1')
    expect(confirm.attributes('disabled')).toBeUndefined()

    await confirm.trigger('click')
    expect(wrapper.emitted('apply')).toHaveLength(1)
    expect(wrapper.emitted('apply')[0][0]).toEqual({
      version: '0.10.1',
      peakOverride: false,
      discardLocalChanges: false,
    })
  })

  it('营业高峰 / 脏工作区勾选会随应用意图一起提交', async () => {
    const wrapper = mountPanel({ peakHoursActive: true, discardLocalChangesAllowed: true })
    const checks = wrapper.findAll('.local-check input')
    expect(checks).toHaveLength(0) // LuyunCheckbox 渲染成 button[role=checkbox]，不是原生 input
    const boxes = wrapper.findAll('.local-check [role="checkbox"]')
    await boxes[0].trigger('click')
    await boxes[1].trigger('click')
    await openApply(wrapper)
    await wrapper.get('textarea').setValue('0.10.1')
    await wrapper.findAll('.modal-footer button').at(1).trigger('click')
    expect(wrapper.emitted('apply')[0][0]).toMatchObject({
      peakOverride: true,
      discardLocalChanges: true,
    })
  })

  it('当前版本不能被再次应用或删除', () => {
    const wrapper = mountPanel({
      releases: [release('0.10.0', { is_current: true, is_applicable: false })],
      meta: { ...META, current_version: '0.10.0' },
    })
    const row = wrapper.get('tbody tr')
    const buttons = row.findAll('button')
    expect(buttons[0].text()).toBe('当前版本')
    expect(buttons[0].attributes('disabled')).toBeDefined()
    expect(buttons[1].attributes('disabled')).toBeDefined()
  })

  it('作业目标与损坏版本不能删除', () => {
    const wrapper = mountPanel({
      releases: [
        release('0.10.1', { is_job_target: true }),
        release('0.10.2', { valid: false, is_applicable: false }),
      ],
    })
    for (const row of wrapper.findAll('tbody tr')) {
      const del = row.findAll('button').find((b) => b.text() === '删除')
      expect(del.attributes('disabled')).toBeDefined()
    }
  })

  it('选择两个文件后才允许导入，事件带原始 File', async () => {
    const wrapper = mountPanel()
    const importButton = wrapper.findAll('button').find((b) => b.text() === '导入到本机')
    expect(importButton.attributes('disabled')).toBeDefined()

    const bundle = new File(['bundle'], 'luyun-release-bundle-0.10.1.tar.gz')
    const sums = new File(['sums'], 'SHA256SUMS')
    const [bundleInput, sumsInput] = wrapper.findAll('input[type="file"]')
    Object.defineProperty(bundleInput.element, 'files', { value: [bundle], configurable: true })
    Object.defineProperty(sumsInput.element, 'files', { value: [sums], configurable: true })
    await bundleInput.trigger('change')
    await sumsInput.trigger('change')

    expect(importButton.attributes('disabled')).toBeUndefined()
    await importButton.trigger('click')
    expect(wrapper.emitted('import')).toHaveLength(1)
    expect(wrapper.emitted('import')[0][0].bundle.name).toBe('luyun-release-bundle-0.10.1.tar.gz')
    expect(wrapper.emitted('import')[0][0].checksums.name).toBe('SHA256SUMS')
  })

  it('删除也要输入版本号，并发出 delete', async () => {
    const wrapper = mountPanel()
    const button = wrapper.findAll('tbody tr button').find((b) => b.text() === '删除')
    await button.trigger('click')
    const dialog = wrapper.get('.modal-overlay')
    expect(dialog.text()).toContain('删除本机发行包')
    await dialog.get('textarea').setValue('0.10.1')
    await dialog.findAll('.modal-footer button').at(1).trigger('click')
    expect(wrapper.emitted('delete')).toEqual([['0.10.1']])
  })
})
