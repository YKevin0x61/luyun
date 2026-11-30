/**
 * 员工的「职位」显示口径（ADR 0166）：岗位优先，岗位空了回退职级。
 *
 * 这一条是拆列后「到处都写 job_title || '—'」的防回归：管理层那 7 个人的岗位在迁移里
 * 被清空了（旧职位文字已经是职级名），漏了回退就会在考勤、排班、教学、培训一起显示「—」。
 */
import { describe, expect, it } from 'vitest'

import { employeeTitle } from '../employeeTitle'

describe('employeeTitle：岗位优先、空了回退职级', () => {
  it('有岗位就写岗位（哪怕是员工档也一样）', () => {
    expect(employeeTitle({ job_title: '明档', job_rank: '员工' })).toBe('明档')
  })

  it('岗位为空、或只有空白，回退职级', () => {
    expect(employeeTitle({ job_title: '', job_rank: '主管' })).toBe('主管')
    expect(employeeTitle({ job_title: '   ', job_rank: 'A级副主管' })).toBe('A级副主管')
  })

  it('两者都没有就返回空串 —— 写「—」还是别的由调用方定', () => {
    expect(employeeTitle({})).toBe('')
    expect(employeeTitle({ job_title: '', job_rank: '' })).toBe('')
    expect(employeeTitle(null)).toBe('')
  })
})
