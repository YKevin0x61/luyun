/** 备货品主数据那一页的地址（2026-10-27 新增）。
 *
 * 2026-11-17 起收进备货计划的模块 tab，作为 `/prep-plan` 的子路由；
 * 旧 `/prep-items` 自然 404。
 *
 * 为什么放常量：路由、工作台后勤那一格、换算规则页「数据管理」的跳转都指同一页。
 */
export const PREP_ITEMS_PATH = '/workbench/kitchen/prep-plan/items'

/** 「状态」页的地址（2026-12-12 新增）：员工在这里沽清 / 限量菜品与做法。
 *
 * 为什么和备货品常量放一起：两页都是备货计划模块 tab 的一个分面，地址只差最后一段；
 * 后端 `api/pos_menu.py` 的写端点判的是 `sellout` 能力，不是这一页的 URL。
 */
export const PREP_STATUS_PATH = '/workbench/kitchen/prep-plan/status'
