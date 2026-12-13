/** 员工的管理权限开关（2026-10-05 用户裁定：由超级管理员在花名册里逐项放权）。
 *
 * ## 键名是前后端**逐字相同的契约**
 *
 * 后端那一份在 `services/identity/capabilities.py`（`CAPABILITIES` / `CAPABILITY_LABELS` /
 * `CAPABILITY_NOTES`）。下面 `ADMIN_CAP_DEFS` 里的 `key` 与它的顺序必须与那份 Python
 * **逐字一致** —— 改键名或改顺序要**两边一起改**（`tests/test_hygiene_admin_caps.py` 会读
 * 本文件与那份比对）。线上只走键名（英文下划线风格），中文只用于界面显示。
 *
 * ## 为什么判据从「档位」换成「开关」
 *
 * 原来只有一个档位：`hygiene_employees.permission`（`普通员工` / `管理员`），勾上「管理员」
 * 就一次拿到三项能力（日常验收、专项验收、整改单）——表达不出"只该判日常、不该开整改单"
 * 这种组合。现在每一项能力一个开关，**判据一律看 `admin_caps`**。
 *
 * ## 为什么 `permission` 那一列还留着
 *
 * 它不是判据了，但仍然是界面上唯一说得清「这个人是普通员工还是管理员」的**人话标签**
 * （花名册的下拉、员工端「我的」都在显示它）。升级当场行为不变：迁移 `0015` 把升级前的
 * 「管理员」回填成 `daily_review` + `deep_review` + `fix` 这三项，之后动的每一个勾都直接
 * 决定能不能做那件事。
 *
 * 2026-10-06 起这个标签**由开关派生**（后端读取时算：有任一项管理能力即「管理员」，一项都
 * 没有即「普通员工」），库里那一列留着也不再是真相来源 —— 接口给的标签与开关永远一致，
 * 所以页面不用再判断该信哪一个。
 */

/** 十八项能力：`key` 是契约键名，`label` / `note` 只用于界面显示，顺序 = 花名册里的显示顺序。
 *
 *  `staffSide` 标的是**员工端有没有执行点**（后端 `STAFF_SIDE_CAPABILITIES` 的同义字段）：
 *  只有前十一项在员工端（手机或电脑上的员工会话）真正生效 —— 三项在「卫生」页，`schedule` 在人事组四页（月历 /
 *  待办 / 班次表 / 考勤表）**以及**「加班与补钟」页（加班审批 2026-11-03 并进了这一项，
 *  原来那项 `overtime` 已删除），`wastage` 在后勤组的损耗分析页，`purchase` 在厨房采购的
 *  下单页与「我的采购单」，`prep_review` 在备货复盘，`sellout` 在备货计划的「状态」页
 *  （2026-12-12 新增，把移动银台的沽清 / 限量收进工作台）—— 花名册里
 *  **可勾**的也只有它们。
 *
 *  ## 为什么后七项还在表里，却不可勾
 *
 *  2026-10-06 的真机实测：十项并排画在一次，超管勾「数据与归档」→ 保存成功 → 员工端**零变化**
 *  （那七项对应的是卫生八页，全是超级管理员在电脑端的活，员工端根本没有入口）。勾了
 *  不生效、界面也不说，是最坏的一类缺陷。所以把这一组降级成**只读说明**。
 *
 *  **键不删** —— 真理由是**把「这七项归超级管理员」显式编码进契约**，并保留扩展路径：将来
 *  真给员工端开出这些入口，把 `staffSide` 改回 `true` 即可，契约与数据面都不用动。2026-10-14
 *  的排班就是这么走的（`schedule` 从这一组拆出去，`roster` 留在这一组只管花名册）。（旧注释
 *  把这句理由写成"删了会静默丢掉库里已有的值、不可逆"，而 2026-10-06 实测生产库含这七项的
 *  是 **0 行** —— 那句理由与数据不符，别照抄。）
 */
export const ADMIN_CAP_DEFS = [
  { key: 'daily_review', label: '日常验收', note: '判别人交的日常检查，看原图与标准图对照', staffSide: true },
  { key: 'deep_review', label: '专项验收', note: '判专项卫生的前后对照', staffSide: true },
  { key: 'fix', label: '整改单', note: '开整改单、验收或驳回整改单', staffSide: true },
  { key: 'schedule', label: '人事管理', note: '改全店排班、批请假与换班、管班次表，看与改考勤表；批 / 驳加班与补钟登记', staffSide: true },
  { key: 'wastage', label: '损耗分析', note: '看全店损耗统计与明细，含「谁记的」', staffSide: true },
  { key: 'purchase', label: '厨房采购', note: '按岗位下单、看全店采购单与今日汇总；管理页与改单仍只认管理端', staffSide: true },
  { key: 'prep_review', label: '备货复盘', note: '只读看备货复盘：偏差口径、分组对比与多备代价', staffSide: true },
  { key: 'sellout', label: '菜品状态', note: '员工可在备货计划「状态」页对菜品与做法做沽清/限量', staffSide: true },
  { key: 'recipe_qr', label: '岗位二维码', note: '只读查看并打印各岗位二维码', staffSide: true },
  { key: 'task', label: '任务管理', note: '发布、验收与改派工作任务', staffSide: true },
  { key: 'training', label: '培训管理', note: '建课、指派学习、看培训档案、签核实操、看培训数据', staffSide: true },
  { key: 'attire', label: '仪容仪表', note: '看与判仪容打卡，维护仪容标准', staffSide: false },
  { key: 'standard', label: '标准图管理', note: '换标准图、改标注、导出整套标准', staffSide: false },
  { key: 'zone', label: '工作区与检查项', note: '加/改/删工作区与检查项', staffSide: false },
  { key: 'roster', label: '花名册', note: '审批入职、登记离职、改权限', staffSide: false },
  { key: 'boards', label: '红黑榜与教材', note: '标记合格对照、发红黑榜、编教材', staffSide: false },
  { key: 'clock', label: '时限设置', note: '设日常与专项的时限', staffSide: false },
  { key: 'data', label: '数据与归档', note: '看历史记录、导出归档、清理数据', staffSide: false },
]

/** 键名清单（顺序 = 契约）：`normalizeCaps` 的排序与后端 `dump_caps` 的写法都以它为准。 */
export const ADMIN_CAPABILITIES = ADMIN_CAP_DEFS.map((item) => item.key)

/** 员工端有执行点的十一项。花名册把厨房采购单独一勾，其余十项归「管理权限」开关。 */
export const ADMIN_CAP_STAFF_DEFS = ADMIN_CAP_DEFS.filter((item) => item.staffSide)

/** 超管专属的七项：键保留、员工端暂无入口，花名册不渲染。 */
export const ADMIN_CAP_SUPERVISOR_ONLY_DEFS = ADMIN_CAP_DEFS.filter((item) => !item.staffSide)

/** 只读那七项的键 —— 保存一行时要**原样保留**库里已有的值，不能因为界面不显示就抹掉。 */
export const ADMIN_CAP_SUPERVISOR_ONLY_KEYS = ADMIN_CAP_SUPERVISOR_ONLY_DEFS.map((item) => item.key)

/** 从一组能力里挑出「只读那七项」已有的值（保存时原样带回，避免静默清除）。 */
export function keepSupervisorOnlyCaps(raw) {
  const kept = new Set(normalizeCaps(raw).filter((key) => ADMIN_CAP_SUPERVISOR_ONLY_KEYS.includes(key)))
  return ADMIN_CAP_SUPERVISOR_ONLY_KEYS.filter((key) => kept.has(key))
}

/** 键 → 中文标签。 */
export const ADMIN_CAP_LABELS = Object.fromEntries(
  ADMIN_CAP_DEFS.map((item) => [item.key, item.label]),
)

/** 键 → 一句话说明（界面上给管理员看的那句）。 */
export const ADMIN_CAP_NOTES = Object.fromEntries(
  ADMIN_CAP_DEFS.map((item) => [item.key, item.note]),
)

const KNOWN_CAPS = new Set(ADMIN_CAPABILITIES)

/** 后端 `parse_caps` 吃的是库里那一列的 JSON 文本；万一某条接口把原文发出来也认。
 *  按 `JSON.parse` 的规范它先 `ToString` 入参，所以 undefined / 对象 / 坏格式都在这里
 *  解析失败 → 空数组（fail-closed）。 */
function jsonArrayOrEmpty(raw) {
  try {
    const parsed = JSON.parse(raw)
    return Array.isArray(parsed) ? parsed : []
  } catch {
    return []
  }
}

/**
 * 把任意来源的一组管理权限归一成**只留认识的键、去重、按声明顺序**的字符串数组。
 *
 * 与后端 `parse_caps` / `dump_caps` 同口径：**认不出的键一律丢掉、坏数据当空**（fail-closed，
 * 这一组是权限，宁可少给一项也不能因为格式坏了就默认放行）。花名册的草稿、员工端的判据
 * 都先过它一道，页面各处拿到的因此永远是同一个形状。
 */
export function normalizeCaps(raw) {
  // 正常形状是数组（接口发下来的就是 JSON 数组）；不是数组的交给 `jsonArrayOrEmpty`。
  const list = Array.isArray(raw) ? raw : jsonArrayOrEmpty(raw)
  const picked = new Set()
  for (const item of list) {
    // 跟后端 `parse_caps` 一样按字符串认键（`str(item).strip()`）：数字、null 这些都不是键。
    const key = item === null || item === undefined ? '' : String(item).trim()
    if (KNOWN_CAPS.has(key)) picked.add(key)
  }
  return ADMIN_CAPABILITIES.filter((key) => picked.has(key))
}

/**
 * 这个人有没有这一项（后端 `has_cap` 的前端版）。
 *
 * 页面上的判据统一走它：**不要再写 `employee.permission === '管理员'`** —— 那个档位现在只
 * 是显示用的人话标签，同一档的两个人可以有完全不同的开关，拿标签判会放行没给的那件事。
 */
export function hasCap(caps, key) {
  if (!key) return false
  return normalizeCaps(caps).includes(key)
}
