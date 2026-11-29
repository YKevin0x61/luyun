/** 员工手机端的页面归属，一处定义、三处消费：
 *  - `router/index.js` 的登录守卫（票 02 起按页面清单的 audience 判定，这些页是 `staff`；
 *    未登录落 `/login?next=<目标>`，面板按 `isStaffLandingPath` 强制开员工栏）；
 *  - 401 兜底豁免（票 10 起由页面清单派生：`router/pageRoutes.js` 的
 *    `skipsAdminLoginRedirect` 按 `audience` 判）—— 管理端 client 拿到 401 时不许把员工
 *    甩去 `/login`；这份前缀名单也是 PWA 归属判据的一半；
 *  - `pwaManifest`：这些页挂的是**工作台**那份清单与主题色（深青墨 `#0a1719`）—— 票 09 起
 *    员工侧界面（前缀 ∪ `STAFF_PHONE_EXACT`）与工作台前缀共用一个 App，不再有单独的
 *    「青绿员工清单」。
 *
 *  **票 03 起员工三页住在工作台的「我的」组里**（今天 `/workbench/staff/today`、整月
 *  `/workbench/staff/month`、卫生待办 `/workbench/staff/clean`）：前缀就是 `/workbench/staff`。
 *  服务端**不再为它单独免墙** —— 工作台的页面壳对任一会话都放行（票 02 的
 *  `_is_workbench_page` + `_has_staff_session`），员工自己的会话就是那把钥匙；
 *  `main.py` 里旧的 `/staff` 精确条目与 `/staff/` 前缀同时删掉（工作台是「进去要登录」
 *  的页面区）。`/workbench/hr/employees`、`/workbench/floor/zones` 这些店长页与这条前缀只差一个词，
 *  别被顺手带走。
 *
 *  **名单为什么分两层**（票 02）：员工自助注册页 `/register` 与前缀下的员工页不是一回事。
 *  - `isStaffPhonePath` = 前缀 ∪ 精确：这是「员工侧界面」。PWA 清单归属看它 —— 注册页
 *    装出来必须是青绿的员工应用；管理端 client 的 401 整页跳转豁免也看它 —— 注册页上
 *    本来就没有管理端会话，甩去 `/login` 等于把新员工挡在门外。
 *  - `isStaffLandingPath` = 只要前缀：这是「登录后的落点白名单」。`/register` **绝不能**
 *    进来 —— 注册成功还在等超级管理员批准、会话也不存在，把它当落点就是把员工送进一个
 *    自己进不去的页。所以 `?next=/register` 必须回落到员工默认落点。
 */
export const STAFF_PHONE_PREFIXES = ['/workbench/staff']

/** 前缀罩不住、但确实属于员工侧界面的精确路径。只给「员工侧界面」用，不进落点白名单。 */
export const STAFF_PHONE_EXACT = ['/register']

/** 员工端入口路径：员工登录后的默认落点，也是花名册页发给新店员的那个地址（票 03 把
 *  员工首页从 `/staff/today` 搬进工作台之后，旧的 `/staff/*` 已是死路径）。
 *
 *  **2026-10-14 用户裁定：落到工作台首页「今天」（`/workbench`）** —— 员工一进来就该看到
 *  今天上哪个班、今天要交什么（那一块卫生卡就摆在这一页上，见
 *  `components/staff/StaffHygieneCard.vue`），而不是先落「我的今天」再点一格。这一改也与
 *  工作台 PWA 清单的 `start_url`（`/workbench`）对齐了：从主屏打开与从 `/login` 登录落的是
 *  同一页。「我的今天」（`/workbench/staff/today`）仍是底栏「我的」那一格，放账号资料。
 *
 *  **它不进 `isStaffLandingPath`**（`?next=` 的员工落点白名单）：`/workbench` 是**两种身份
 *  的共同首页**（页面清单里 `audience: both`），把它算成"员工页"会让店长点工作台首页时被
 *  强制开员工栏。员工带着 `?next=/workbench` 登录照样回得来 —— `resolveStaffNext` 认不出
 *  目标时落的就是这个默认值，结果一致；面板开哪一栏交给记住值（员工手机上本来就是员工栏）。
 *
 *  **一处定义、三处消费** —— 落点默认值（`loginNext.resolveStaffNext`）、花名册页的
 *  二维码/可复制链接（`HygieneRosterView`）、以及 PWA 员工清单的 `start_url`（票 09）
 *  必须是同一个值。各写一个字面量就是本次缺陷：`/hygiene` 搬走时漏改了一处。
 */
export const STAFF_ENTRY_PATH = '/workbench'

function underPrefix(path, prefix) {
  return path === prefix || path.startsWith(`${prefix}/`)
}

/** 员工登录后的落点白名单：员工前缀下的页才算（`/register` 不是）。 */
export function isStaffLandingPath(pathname) {
  const path = String(pathname || '')
  return STAFF_PHONE_PREFIXES.some((prefix) => underPrefix(path, prefix))
}

/** 员工侧界面：前缀名单 ∪ 精确名单（PWA 归属、401 豁免看这个）。 */
export function isStaffPhonePath(pathname) {
  const path = String(pathname || '')
  return isStaffLandingPath(path) || STAFF_PHONE_EXACT.includes(path)
}
