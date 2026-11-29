import { describe, expect, it } from 'vitest'
import {
  HYGIENE_ADMIN_NAV,
  HYGIENE_BACK_TO_ADMIN_LABEL,
  HYGIENE_BRAND_MARK,
  HYGIENE_BRAND_TAGLINE,
  HYGIENE_BRAND_TITLE,
  HYGIENE_STAFF_TABS,
  HYGIENE_PERMISSIONS,
  HYGIENE_SHIFTS,
  HYGIENE_WEEKDAYS,
  HYGIENE_FIX_TYPES,
  hygieneDocumentTitle,
  hygienePermissionLabel,
  hygieneShiftLabel,
  hygieneWeekdayLabel,
  isAllowedHygienePermission,
  isAllowedHygieneShift,
  rosterStatusLabel,
} from '../hygieneCopy.js'

describe('hygieneCopy', () => {
  it('卫生权限只有普通员工或管理员，没有超级管理员', () => {
    expect(HYGIENE_PERMISSIONS).toEqual(['普通员工', '管理员'])
    expect(isAllowedHygienePermission('普通员工')).toBe(true)
    expect(isAllowedHygienePermission('管理员')).toBe(true)
    expect(isAllowedHygienePermission('超级管理员')).toBe(false)
    expect(isAllowedHygienePermission('领班')).toBe(false)
  })

  it('权限标签不把职位当成权限', () => {
    expect(hygienePermissionLabel('普通员工')).toBe('普通员工')
    expect(hygienePermissionLabel('管理员')).toBe('管理员')
    expect(hygienePermissionLabel('领班')).toBe('普通员工')
  })

  it('花名册状态：待批准、已批准、停用后仍能看见', () => {
    expect(rosterStatusLabel({ approved: false, resigned: false })).toBe('待批准')
    expect(rosterStatusLabel({ approved: true, resigned: false })).toBe('已批准')
    expect(rosterStatusLabel({ approved: true, resigned: true, resigned_at: '2026-09-01' })).toBe('已离职')
    // 离职日期待补单独一个说法：他确实是离职的人，但哪天走的没人记得。
    expect(rosterStatusLabel({ approved: true, resigned: true, resigned_at: '' })).toBe('离职日期待补')
  })

  it('班次只有白班或夜班，没选显示未选', () => {
    expect(HYGIENE_SHIFTS).toEqual(['白班', '夜班'])
    expect(isAllowedHygieneShift('白班')).toBe(true)
    expect(isAllowedHygieneShift('夜班')).toBe(true)
    expect(isAllowedHygieneShift('早班')).toBe(false)
    expect(hygieneShiftLabel('白班')).toBe('白班')
    expect(hygieneShiftLabel('夜班')).toBe('夜班')
    expect(hygieneShiftLabel(null)).toBe('未选')
    expect(hygieneShiftLabel('')).toBe('未选')
  })

  it('专项卫生按周一到周日配，下标 0 是周一', () => {
    expect(HYGIENE_WEEKDAYS).toEqual(['周一', '周二', '周三', '周四', '周五', '周六', '周日'])
    expect(hygieneWeekdayLabel(0)).toBe('周一')
    expect(hygieneWeekdayLabel(6)).toBe('周日')
    expect(hygieneWeekdayLabel(9)).toBe('')
  })

  it('整改类型只有卫生摆放标签', () => {
    expect(HYGIENE_FIX_TYPES).toEqual(['卫生', '摆放', '标签'])
    // 「时限未到只有开单人能验」已经不在这里算了：判据收进服务端
    // `services/hygiene/judge.py`，前端只渲染行上的 `review`。
  })

  it('卫生九页合成一个板块，不把员工手机入口与人事页算进去', () => {
    // 2026-10-04：排班与卫生合并成子系统「工作台」，这一组是它的「卫生」那一组
    // （组名 2026-10-08 由用户裁定，从「现场」改过来；管理端那一组 2026-11-29 也改回「卫生」），
    // 品牌三件套跟着子系统走（名字只在 workbenchCopy.js 写一次）。
    // 票 05：这一组按分组落在 `/workbench/floor/*`；花名册是**人事**页，从这条 rail 搬走。
    // 2026-10-05：加上「卫生趋势」（八页）—— 前七页都是"当下"、数据页是台账，
    // 没有一处回答"这周比上周好还是差"，那一页就是这个回答。
    // 这八条同时是「卫生页」的完整名单：原先另有一个 `isHygieneAdminPath()` 判据给
    // 页面区套"内部自己滚动"的壳，三壳合一（ADR 0105）后那段壳成了只裁不滚的死锁
    // （2026-10-12「卫生验收八页滑不动」），判据与壳一并删除、滚动统一交给 `.page-body`。
    // 平铺那批旧地址（`/workbench/roster`、`/workbench/daily`…）与 `/hygiene*` 前缀下的
    // 老页面都不在这张表里：删掉就是删掉，不留别名、不做重定向，由下面这条清单锁住。
    expect(HYGIENE_BRAND_TITLE).toBe('工作台')
    expect(hygieneDocumentTitle('花名册')).toBe('花名册 · 工作台')
    expect(HYGIENE_BRAND_MARK).toBe('台')
    expect(HYGIENE_BRAND_TAGLINE).toBe('卫生 · 对照实拍验收')
    expect(HYGIENE_ADMIN_NAV.map((item) => item.path)).toEqual([
      '/workbench/floor/zones',
      // 日常清单（2026-10-19 用户裁定）：手机上是独立一页、电脑端仍是工作区页的右栏 ——
      // 入口两档都要有，都读这份手写名单。
      '/workbench/floor/zone-items',
      '/workbench/floor/daily',
      '/workbench/floor/attire',
      '/workbench/floor/deep-clean',
      '/workbench/floor/fix',
      '/workbench/floor/boards',
      '/workbench/floor/data',
      '/workbench/floor/trend',
    ])
    expect(HYGIENE_ADMIN_NAV.map((item) => item.shortTitle)).toEqual([
      '工作区', '清单', '日常', '仪容', '专项', '整改', '榜', '数据', '趋势',
    ])
    expect(HYGIENE_STAFF_TABS.map((item) => item.id)).toEqual([
      'inbox', 'deep', 'fix', 'boards', 'me',
    ])
    expect(HYGIENE_BACK_TO_ADMIN_LABEL).toBe('后台')
  })
})
