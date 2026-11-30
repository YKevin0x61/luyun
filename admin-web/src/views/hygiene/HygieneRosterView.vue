<script setup>
/**
 * 花名册（工作台 · 人事组的第四页）。
 *
 * 改版口径见 `.scratch/roster-redesign/design.md`：这一页只做三件事 —— 名单（待批准置顶 +
 * 在职 / 已离职两档）、编辑抽屉（11 项字段 + 底部四个动作）、邀请店员弹层。原来那些
 * 当天排班/工作区控件、只读七项、规则折叠块全部退出本页（排班那件事的唯一真相源是排班页）。
 *
 * 三条不能动的约束：
 *   1. **抽屉与弹层不 Teleport**：`--hy-*` 全部定义在 `.hygiene-admin` 上，Teleport 到 body
 *      等于丢光样式。它们写成 `.roster-page` 的直接子元素。
 *   2. **它们都要 `animation: none`**：共享表给 `.roster-page > *` 挂了 `hy-rise`，那个
 *      `transform`（`both` 保留到最终帧）会让内部 `position: fixed` 相对卡片而不是视口定位。
 *   3. **`admin_caps` 是整组替换**：保存时必须用 `keepSupervisorOnlyCaps` 把只读七项在库里
 *      已有的值原样带回 —— 页面不显示 ≠ 可以抹掉（少带一个就是静默删权限）。
 *
 * 敏感字段口径（design §12.1）：身份证号与底薪只在这里的管理端出现（抽屉 / 导出），
 * 员工端两条接口都不下发它们。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import QRCode from 'qrcode'
import ConfirmDialog from '../../components/admin/ConfirmDialog.vue'
import LuyunDatePicker from '../../components/ui/LuyunDatePicker.vue'
import LuyunCheckbox from '../../components/ui/LuyunCheckbox.vue'
import LuyunSelect from '../../components/ui/LuyunSelect.vue'
import { api } from '../../api/client'
import { useHygieneRealtime } from '../../composables/useHygieneRealtime'
import {
  ADMIN_CAP_STAFF_DEFS,
  keepSupervisorOnlyCaps,
  normalizeCaps,
} from '../../utils/adminCaps'
import { rosterStatusLabel } from '../../utils/hygieneCopy'
import { formatHygieneStamp } from '../../utils/hygieneTime'
import { useHygieneDayStore } from '../../stores/hygieneDay'
import { STAFF_ENTRY_PATH } from '../../utils/staffPaths'
import { pageTitle } from '../../router/pageRoutes.js'
import { workbenchDocumentTitle } from '../../utils/workbenchCopy'

// 厨房采购单独一勾：它不归「管理权限」开关，普通员工也能直接拿到（ADR 0158）。
// 其余八项员工侧能力仍归管理权限，由开关控制显示。
const ADMIN_CAP_MANAGEMENT_DEFS = ADMIN_CAP_STAFF_DEFS.filter((cap) => cap.key !== 'purchase')

const employees = ref([])
// 职级清单（app_settings 里可改，工作台「员工 → 职级」页维护）：花名册只读它来给下拉出选项。
// **懒加载**：只在第一次打开编辑抽屉时读一次。这一页的数据契约是「只读花名册这一条接口」
// （rosterOverride.test.js），多一条启动请求就会把那条断言的 RTT 账算乱。
const rankOptions = ref([])
let ranksRequested = false
const loading = ref(true)
const loadedOnce = ref(false)
const loadError = ref('')
const errorText = ref('')
const savedHint = ref('')
let savedHintTimer = null

// 工具栏两个筛选位：搜索是**本地**过滤（不请求），分段筛选是这一页唯一的一组开关。
// `?q=` 给其它页的行级跳转用（人事提醒：健康证 / 档案待补那一行点过来就筛到这个人）。
// 读 `location` 而不是 `useRoute()`：这一页的既有测试没装 router，读数不该让页面挂掉。
const initialQuery = new URLSearchParams(window.location.search).get('q') || ''
const keyword = ref(initialQuery)
const segment = ref('all')
const SEGMENTS = [
  { id: 'all', label: '全部', title: '待批准和在职的人' },
  { id: 'missing', label: '待补', title: '档案没补全的员工' },
  { id: 'resigned', label: '已离职', title: '登记离职后不能登录的员工' },
]

// 抽屉：`drawerRow` 是打开那一刻的那一行，`draft` 是它的草稿。实时到只更新列表，
// **不覆盖正在编辑的草稿**（design §3.8）——否则管理员刚输入的值会被冲掉。
const drawerRow = ref(null)
const draft = ref(null)

// 抽屉里的下拉选项：当前值不在清单里时（懒加载还没回来，或设置页把这一档删了），先把
// 当前值补进选项——否则 LuyunSelect 找不到匹配项会显示「请选择」，看着像档案里的职级丢了。
const rankOptionsForDraft = computed(() => {
  const current = String(draft.value?.job_rank || '').trim()
  if (!current || rankOptions.value.some((item) => item.value === current)) return rankOptions.value
  return [{ value: current, label: current }, ...rankOptions.value]
})
const drawerError = ref('')
const busy = ref(false)
const discardOpen = ref(false)

const exporting = ref(false)

// 邀请店员弹层（二维码 + 链接 + 复制）。
const inviteOpen = ref(false)
const inviteUrl = ref('')
const inviteCopied = ref(false)
const inviteCopyTitle = ref('')
const qrCanvas = ref(null)

// 健康证办理上限、离职默认日期都用服务端认定的「卫生的一天」。浏览器本机时钟
// 与 +08:00 的偏差在凌晨会让这两格差一天（ADR 0125「没做的事」就是它们）。
const hygieneDay = useHygieneDayStore()
const todayDate = computed(() => hygieneDay.today)

function flash(text) {
  savedHint.value = text
  if (savedHintTimer) clearTimeout(savedHintTimer)
  savedHintTimer = setTimeout(() => { savedHint.value = '' }, 4000)
}

// ── 分组与排序 ────────────────────────────────────────────────────────────
// 全部 = 待批准 + 在职（**不含已离职**，已离职默认隐藏）；待补 = 未停用且档案缺项；
// 已离职 = `resigned`（含「离职日期待补」那一批）。计数看**整份名单**，不受搜索影响。
function employeeCount(id) {
  if (id === 'missing') {
    return employees.value.filter((row) => !row.resigned && row.profile_incomplete === true).length
  }
  if (id === 'resigned') {
    return employees.value.filter((row) => row.resigned === true).length
  }
  return 0
}

const searched = computed(() => {
  const needle = keyword.value.trim().toLowerCase()
  if (!needle) return employees.value
  return employees.value.filter((row) => (
    String(row.name || '').toLowerCase().includes(needle)
    || String(row.phone || '').toLowerCase().includes(needle)
  ))
})

const segmentRows = computed(() => {
  if (segment.value === 'missing') {
    return searched.value.filter((row) => !row.resigned && row.profile_incomplete === true)
  }
  if (segment.value === 'resigned') {
    return searched.value.filter((row) => row.resigned === true)
  }
  return searched.value.filter((row) => !row.resigned)
})

function phoneOrder(a, b) {
  return String(a.phone || '').localeCompare(String(b.phone || ''))
}

/** 在职 / 已离职：姓名中文升序，同名按手机号；没有姓名的一律排最后。 */
function byName(a, b) {
  const nameA = String(a.name || '').trim()
  const nameB = String(b.name || '').trim()
  if (!nameA && !nameB) return phoneOrder(a, b)
  if (!nameA) return 1
  if (!nameB) return -1
  const compared = nameA.localeCompare(nameB, 'zh-Hans-CN')
  return compared === 0 ? phoneOrder(a, b) : compared
}

/** 待批准：注册时间升序（等得最久的在最上面）；没有注册时间的按 id 升序。 */
function byCreatedAt(a, b) {
  const stampA = Date.parse(a.created_at || '')
  const stampB = Date.parse(b.created_at || '')
  if (Number.isFinite(stampA) && Number.isFinite(stampB) && stampA !== stampB) return stampA - stampB
  if (Number.isFinite(stampA) !== Number.isFinite(stampB)) return Number.isFinite(stampA) ? -1 : 1
  return Number(a.id) - Number(b.id)
}

const pendingRows = computed(() => (
  segment.value === 'resigned'
    ? []
    : segmentRows.value.filter((row) => !row.approved && !row.resigned).sort(byCreatedAt)
))
const activeRows = computed(() => (
  segment.value === 'resigned'
    ? []
    : segmentRows.value.filter((row) => row.approved && !row.resigned).sort(byName)
))
const resignedRows = computed(() => (
  segment.value === 'resigned'
    ? segmentRows.value.filter((row) => row.resigned).sort(byName)
    : []
))

/** 页面上实际渲染的分区（顺序固定：待批准最上面）。空分区整块不渲染。 */
const rosterGroups = computed(() => {
  const groups = []
  if (pendingRows.value.length) groups.push({ key: 'pending', title: '待批准', rows: pendingRows.value })
  if (activeRows.value.length) groups.push({ key: 'active', title: '在职', rows: activeRows.value })
  if (resignedRows.value.length) groups.push({ key: 'resigned', title: '已离职', rows: resignedRows.value })
  return groups
})

const searchMissed = computed(() => Boolean(keyword.value.trim()) && searched.value.length === 0)
// 「还没有人注册」只在真的一个人都没有时出现（搜索命不中走另一句）。
const nobodyYet = computed(() => !employees.value.length && segment.value !== 'resigned')

/** 分段格上的文字：`全部` 不带数字，`待补 3` / `已离职 1` 带（数字是**整份名单**里的计数）。 */
function segmentText(item) {
  return item.id === 'all' ? item.label : `${item.label} ${employeeCount(item.id)}`
}

/** 「管理员 · N 项 / 员工能力 · N 项 / 普通员工 · 无」。
 *
 *  项数只数员工端真正生效的九项（`admin_caps` 里可能存着超管专属七项，按全长度报会写成
 *  「管理员 · 8 项」而实际能用 0 项）。厨房采购是员工岗位能力，只有它时不算管理员，
 *  所以单独显示「员工能力」（ADR 0158）；任何非采购能力仍算管理员。 */
function capChip(row) {
  const caps = normalizeCaps(row.admin_caps)
  const usable = ADMIN_CAP_STAFF_DEFS.filter((item) => caps.includes(item.key)).length
  if (caps.some((key) => key !== 'purchase')) return `管理员 · ${usable} 项`
  if (caps.includes('purchase')) return `员工能力 · ${usable} 项`
  return '普通员工 · 无'
}

function healthChip(row) {
  if (row.health_cert_state === 'soon') {
    return { text: `健康证 ${row.health_cert_expires_on} 到期`, title: '30 天内到期', kind: 'is-warn' }
  }
  if (row.health_cert_state === 'expired') {
    return { text: `健康证 ${row.health_cert_expires_on} 已过期`, title: '已过期', kind: 'is-danger' }
  }
  // 未办理（2026-10-13 用户裁定）：注册页从这天起允许「暂时没有健康证」，于是
  // **在职而没证**成了一种合法状态 —— 必须让店长在名单上一眼看见。原先这里对
  // `none` 是静默的（那时它只可能来自脏数据或已离职的存量行，标出来是噪音）。
  if (row.health_cert_state === 'none') {
    return { text: '未办理健康证', title: '还没有健康证：尽快让他去办', kind: 'is-danger' }
  }
  return null
}

// ── 读取 ──────────────────────────────────────────────────────────────────
/** 职级选项：失败就空着（抽屉里的下拉退化成只剩当前值），下次打开抽屉再试，不挡这一页。 */
async function loadRanks() {
  if (ranksRequested) return
  ranksRequested = true
  try {
    const data = await api.get('/api/employee-ranks')
    rankOptions.value = (data.items || []).map((item) => ({
      value: item.label,
      label: item.label,
    }))
  } catch (err) {
    rankOptions.value = []
    ranksRequested = false
  }
}

async function loadRoster(options = {}) {
  const quiet = options.quiet === true
  if (!quiet) loading.value = true
  loadError.value = ''
  try {
    const data = await api.get('/api/hygiene/admin/roster')
    employees.value = data.employees || []
    loadedOnce.value = true
  } catch (err) {
    const message = err.message || '无法加载花名册'
    // 名单已经读到过一次：这次读挂了只报一行（列表留在原地），不把整张表换成错误态。
    if (loadedOnce.value) errorText.value = message
    else loadError.value = message
  } finally {
    if (!quiet) loading.value = false
  }
}

function onKeydown(event) {
  // 确认框自己处理 Esc（捕获阶段就吞掉了事件）；这里再兜一道：聚焦在确认框上时
  // 抽屉不该被同一次 Esc 关掉（那两个动作是两回事）。
  if (discardOpen.value || resignOpen.value || cancelResignOpen.value) return
  if (event.key !== 'Escape') return
  // 查证面板叠在抽屉上面，Esc 先关它 —— 否则同一次按键会把底下还开着的抽屉一起关掉。
  if (certOpen.value) {
    closeCertPanel()
    return
  }
  if (!drawerRow.value) return
  requestClose()
}

onMounted(() => {
  // 本页原来没设过标题，浏览器 tab 一直停在「厨务管家 · 管理后台」（真机走查）。
  document.title = workbenchDocumentTitle(pageTitle('/workbench/hr/employees'))
  hygieneDay.load().catch(() => {})
  loadRoster()
  document.addEventListener('keydown', onKeydown)
})

onBeforeUnmount(() => {
  document.removeEventListener('keydown', onKeydown)
  if (savedHintTimer) clearTimeout(savedHintTimer)
})

// 实时只订 roster：这一页不再有当天的编辑动作，收 assignment 只换来无意义的重取。
useHygieneRealtime({
  id: 'hygiene-admin-roster',
  resources: ['roster'],
  pull: () => loadRoster({ quiet: true }),
})

// ── 抽屉 ──────────────────────────────────────────────────────────────────
function draftFrom(row) {
  const caps = normalizeCaps(row.admin_caps)
  // 厨房采购从管理权限里拆出来：`purchase_enabled` 是独立的一勾，开关关掉也不会清它。
  const managementCaps = caps.filter((key) => key !== 'purchase')
  return {
    name: row.name || '',
    // 职级是受控档位（下拉），岗位是自由文本；两者在显示上互补，见 utils/employeeTitle.js。
    job_rank: row.job_rank || '',
    job_title: row.job_title || '',
    id_card_no: row.id_card_no || '',
    health_cert_date: row.health_cert_date || '',
    base_salary: row.base_salary === null || row.base_salary === undefined ? '' : String(row.base_salary),
    hire_date: row.hire_date || '',
    seniority_bonus:
      row.seniority_bonus === null || row.seniority_bonus === undefined
        ? ''
        : String(row.seniority_bonus),
    purchase_enabled: caps.includes('purchase'),
    admin_caps: managementCaps,
    // 「管理权限」开关：只由**非厨房采购**的能力派生（ADR 0158）。它只活在草稿里，保存后由
    // draftFrom(fresh) 重新算回来；点了保存却一项没勾，等于没开。
    admin_enabled: managementCaps.length > 0,
  }
}

/** 开关打开但一项没勾时的提示：这种草稿保存后仍是普通员工，得先说清。 */
const adminCapsHint = computed(() => {
  if (!draft.value || !draft.value.admin_enabled) return ''
  return normalizeCaps(draft.value.admin_caps).length ? '' : '勾一项才算管理员'
})

/** 开关：关掉就把已勾的具体权限一起清空 —— 普通员工不该留着管理权限。
 *  厨房采购是独立的一勾，不清（ADR 0158）。 */
function toggleAdminEnabled(on) {
  if (!draft.value || busy.value) return
  draft.value.admin_enabled = Boolean(on)
  if (!on) draft.value.admin_caps = []
}

/** 具体权限的一项：保持数组语义，仍按契约顺序归一（与原生多选 checkbox 的 v-model 同口径）。 */
function toggleAdminCap(key, on) {
  if (!draft.value || busy.value) return
  const next = new Set(draft.value.admin_caps)
  if (on) next.add(key)
  else next.delete(key)
  draft.value.admin_caps = normalizeCaps([...next])
}

function salaryValue(raw) {
  const text = String(raw ?? '').trim()
  if (!text) return null
  const num = Number(text)
  return Number.isFinite(num) ? num : null
}

/** PATCH 的 body：**只有这 8 个键**（不再发 `permission`，服务端按开关派生）。
 *
 *  工龄奖在列，但它**不是**「待补」四项之一 —— 空值的意思是「还没调过」，
 *  既不参与 `profile_incomplete`，也不挡批准（`docs/adr/0101`）。
 */
function patchBody(source, row) {
  return {
    name: String(source.name || '').trim(),
    job_rank: String(source.job_rank || '').trim(),
    job_title: String(source.job_title || '').trim(),
    id_card_no: String(source.id_card_no || '').trim().toUpperCase(),
    health_cert_date: source.health_cert_date || null,
    base_salary: salaryValue(source.base_salary),
    hire_date: source.hire_date || null,
    seniority_bonus: salaryValue(source.seniority_bonus),
    admin_caps: normalizeCaps([
      ...(source.purchase_enabled ? ['purchase'] : []),
      ...source.admin_caps,
      ...keepSupervisorOnlyCaps(row.admin_caps),
    ]),
  }
}

const dirty = computed(() => {
  if (!drawerRow.value || !draft.value) return false
  return JSON.stringify(patchBody(draft.value, drawerRow.value))
    !== JSON.stringify(patchBody(draftFrom(drawerRow.value), drawerRow.value))
})

const missingSalary = computed(() => Boolean(draft.value) && salaryValue(draft.value.base_salary) === null)
const missingHireDate = computed(() => Boolean(draft.value) && !String(draft.value.hire_date || '').trim())

/** 工龄奖那一栏旁边的对照：按入职日期算出的「应为」值（服务端派生，前端不复算）。
 *
 *  只提示、**不替人改** —— 高于应为值时同样只标出来（`docs/adr/0101` 说绝不自动下调），
 *  所以这句话是「应为 N 元」，不是「将改为 N 元」。
 */
const seniorityNote = computed(() => {
  const row = drawerRow.value
  if (!row || !draft.value) return ''
  if (!String(row.hire_date || '').trim()) return '待补入职日期'
  const shouldBe = row.seniority_should_be
  if (shouldBe === undefined || shouldBe === null) return ''
  if (salaryValue(draft.value.seniority_bonus) === shouldBe) return ''
  return `应为 ${shouldBe} 元`
})
const canApprove = computed(() => !missingSalary.value && !missingHireDate.value)
/** 批准门槛那一行（常显，不藏在悬浮里 —— 手机没有 hover）。只有「待批准」的人才有这一行：
 *  已批准 / 已离职的人下面根本没有「批准」按钮，摆一句"还缺…"是在说一件不存在的事。 */
const gateNote = computed(() => {
  if (!drawerRow.value || drawerRow.value.approved || drawerRow.value.resigned) return ''
  if (missingSalary.value && missingHireDate.value) return '还缺底薪和入职日期'
  if (missingSalary.value) return '还缺底薪'
  if (missingHireDate.value) return '还缺入职日期'
  return ''
})

const primaryAction = computed(() => {
  if (!drawerRow.value) return 'save'
  if (drawerRow.value.resigned) return 'cancel-resignation'
  if (!drawerRow.value.approved) return 'approve'
  return 'save'
})

const createdText = computed(() => {
  const stamp = drawerRow.value && drawerRow.value.created_at
  return stamp ? (formatHygieneStamp(stamp) || '—') : '—'
})

const expiresText = computed(
  // 「未办理」而不是「未设置」：这一格问的是"什么时候到期"，空着时要说清是**没证**。
  () => (drawerRow.value && drawerRow.value.health_cert_expires_on) || '未办理',
)

// ── 健康证官方查询（2026-11-17）──────────────────────────────────────────────
// 官方平台（北狐）按「姓名 + 身份证」查真证，返回体检日期与有效期。这里只做三件事：
// 查询、把结果里的办理日期写进档案（**独立的一次 PATCH**，只发 health_cert_date）、
// 改查询网址。不并入抽屉的保存：抽屉里可能还有没保存的其它改动，一并提交会超出
// 这一次动作的范围。
const certOpen = ref(false)
const certQuery = ref({ name: '', id_card: '' })
const certBusy = ref(false)
const certError = ref('')
const certResult = ref(null)
const certSaving = ref('')
const certWrittenIds = ref([])
const certSettings = ref({ url: '', default_url: '', is_default: true })
const certSettingsOpen = ref(false)
const certSettingsDraft = ref('')
const certSettingsBusy = ref(false)
const certSettingsError = ref('')

function openCertPanel() {
  const row = drawerRow.value
  if (!row || !draft.value) return
  certQuery.value = {
    name: draft.value.name || row.name || '',
    id_card: draft.value.id_card_no || row.id_card_no || '',
  }
  certError.value = ''
  certResult.value = null
  certWrittenIds.value = []
  certOpen.value = true
  loadCertSettings()
}

function closeCertPanel() {
  certOpen.value = false
  certBusy.value = false
  certSaving.value = ''
  certSettingsOpen.value = false
}

async function loadCertSettings() {
  try {
    const data = await api.get('/api/health-cert/settings')
    certSettings.value = data
    certSettingsDraft.value = data.url || ''
  } catch (err) {
    // 设置读不出来不影响查询（后端用的是库里的值），只在设置区报一句。
    certSettingsError.value = err.message || '查询网址读取失败'
  }
}

/** 官方返回的证 → 页面上的状态徽标（与花名册同一个派生口径，见服务端）。 */
function certStateChip(item) {
  if (item.state === 'expired') return { text: '已过期', kind: 'is-danger' }
  if (item.state === 'soon') return { text: `${item.days_left} 天后到期`, kind: 'is-warn' }
  if (item.state === 'ok') return { text: `有效 · ${item.days_left} 天后到期`, kind: '' }
  return { text: '无有效期', kind: '' }
}

async function runCertLookup() {
  const name = certQuery.value.name.trim()
  const idCard = certQuery.value.id_card.trim()
  if (!name || !idCard) return
  certBusy.value = true
  certError.value = ''
  certResult.value = null
  certWrittenIds.value = []
  try {
    certResult.value = await api.post('/api/health-cert/lookup', { name, id_card: idCard })
  } catch (err) {
    certError.value = err.message || '查询失败，请稍后重试'
  } finally {
    certBusy.value = false
  }
}

async function writeCertToRoster(item) {
  const row = drawerRow.value
  if (!row || !draft.value || !item.suggested_cert_date) return
  certSaving.value = item.cert_id
  certError.value = ''
  try {
    await api.patch(`/api/hygiene/admin/roster/${row.id}`, {
      health_cert_date: item.suggested_cert_date,
    })
    draft.value.health_cert_date = item.suggested_cert_date
    row.health_cert_date = item.suggested_cert_date
    if (!certWrittenIds.value.includes(item.cert_id)) certWrittenIds.value.push(item.cert_id)
    flash(`已写入档案：办理日期 ${item.suggested_cert_date}`)
    await loadRoster({ quiet: true })
    syncDrawerDerived()
  } catch (err) {
    certError.value = err.message || '写入档案失败'
  } finally {
    certSaving.value = ''
  }
}

/** 列表重取后把派生字段同步回抽屉里那一行（抽屉拿着的是旧对象）。 */
function syncDrawerDerived() {
  const row = drawerRow.value
  if (!row) return
  const fresh = employees.value.find((item) => item.id === row.id)
  if (!fresh) return
  row.health_cert_date = fresh.health_cert_date
  row.health_cert_expires_on = fresh.health_cert_expires_on
  row.health_cert_state = fresh.health_cert_state
  row.profile_incomplete = fresh.profile_incomplete
}

function toggleCertSettings() {
  certSettingsOpen.value = !certSettingsOpen.value
  certSettingsError.value = ''
  if (certSettingsOpen.value) certSettingsDraft.value = certSettings.value.url || ''
}

async function saveCertSettings() {
  certSettingsBusy.value = true
  certSettingsError.value = ''
  try {
    const saved = await api.put('/api/health-cert/settings', {
      url: certSettingsDraft.value.trim(),
    })
    certSettings.value = { ...certSettings.value, ...saved }
    certSettingsDraft.value = saved.url
    certSettingsOpen.value = false
    flash('查询网址已更新')
  } catch (err) {
    certSettingsError.value = err.message || '查询网址保存失败'
  } finally {
    certSettingsBusy.value = false
  }
}

async function resetCertSettings() {
  certSettingsDraft.value = certSettings.value.default_url || ''
  await saveCertSettings()
}

function openDrawer(row) {
  // 职级清单是懒加载的：第一次开抽屉才去读（见 rankOptions 上面的注释）。
  if (!rankOptions.value.length) loadRanks()
  drawerRow.value = row
  draft.value = draftFrom(row)
  drawerError.value = ''
  savedHint.value = ''
}

function closeDrawer() {
  drawerRow.value = null
  draft.value = null
  drawerError.value = ''
  discardOpen.value = false
  closeResetPassword()
  closeCertPanel()
}

function requestClose() {
  if (busy.value) return
  if (dirty.value) {
    discardOpen.value = true
    return
  }
  closeDrawer()
}

function confirmDiscard() {
  discardOpen.value = false
  closeDrawer()
}

/** 保存成功后抽屉留在原地、草稿换成服务端返回值（方便接着改）。 */
async function reloadDrawer(id) {
  await loadRoster({ quiet: true })
  const fresh = employees.value.find((row) => row.id === id)
  if (!fresh) {
    closeDrawer()
    return
  }
  drawerRow.value = fresh
  draft.value = draftFrom(fresh)
}

async function saveDraft() {
  const row = drawerRow.value
  if (!row || busy.value || !dirty.value) return
  const body = patchBody(draft.value, row)
  if (!body.name) {
    drawerError.value = '请填写员工姓名'
    return
  }
  busy.value = true
  drawerError.value = ''
  savedHint.value = ''
  try {
    await api.patch(`/api/hygiene/admin/roster/${row.id}`, body)
    await reloadDrawer(row.id)
    flash('已保存')
  } catch (err) {
    // 服务端的中文原话直接摆出来（空 PATCH / 底薪格式 / 身份证重复…），别吞。
    drawerError.value = err.message || '保存失败'
  } finally {
    busy.value = false
  }
}

async function approveRow() {
  const row = drawerRow.value
  if (!row || busy.value || !canApprove.value) return
  const label = row.name || row.phone
  busy.value = true
  drawerError.value = ''
  savedHint.value = ''
  try {
    // 门槛按**库里的值**判（服务端同一口径）：草稿里刚补上的两项先落地，再批准。
    if (dirty.value) {
      const body = patchBody(draft.value, row)
      if (!body.name) {
        drawerError.value = '请填写员工姓名'
        return
      }
      await api.patch(`/api/hygiene/admin/roster/${row.id}`, body)
    }
    await api.post(`/api/hygiene/admin/roster/${row.id}/approve`)
    closeDrawer()
    await loadRoster({ quiet: true })
    flash(`已批准 ${label}`)
  } catch (err) {
    drawerError.value = err.message || '批准失败'
  } finally {
    busy.value = false
  }
}

// ── 登记离职 / 取消离职（2026-10-29 取代「停用」） ────────────────────────────
// 登记离职由两件事拼成：一个日期（默认今天，可改成将来 —— 「干到月底」），和一句
// 「会删掉几天排班」的确认。排班删了回不来，所以先 dry_run 问一次数、再让店长按下去。
const resignOpen = ref(false)
const resignDate = ref('')
const resignPlan = ref(null) // { assignments_to_remove, rule_cleared } | null
const cancelResignOpen = ref(false)

async function askResign() {
  if (busy.value || !drawerRow.value) return
  await hygieneDay.load().catch(() => {})
  resignDate.value = hygieneDay.today
  resignPlan.value = null
  resignOpen.value = true
}

function closeResign() {
  resignOpen.value = false
  resignPlan.value = null
}

/** 第一步：只问数（`dry_run`），把「会删掉几天排班」摆到店长眼前。 */
async function planResign() {
  const row = drawerRow.value
  if (!row || busy.value) return
  if (!resignDate.value) {
    drawerError.value = '请选择离职日期'
    return
  }
  busy.value = true
  drawerError.value = ''
  try {
    resignPlan.value = await api.post(
      `/api/hygiene/admin/roster/${row.id}/resign`,
      { resigned_at: resignDate.value, dry_run: true },
    )
  } catch (err) {
    drawerError.value = err.message || '没能算出会删掉几天排班'
    closeResign()
  } finally {
    busy.value = false
  }
}

/** 第二步：真写。删排班 + 停轮转规则 + 落日期，服务端一次做完。 */
async function confirmResign() {
  const row = drawerRow.value
  if (!row || busy.value) return
  const label = row.name || row.phone
  const date = resignDate.value
  busy.value = true
  drawerError.value = ''
  savedHint.value = ''
  try {
    const result = await api.post(
      `/api/hygiene/admin/roster/${row.id}/resign`,
      { resigned_at: date },
    )
    closeResign()
    closeDrawer()
    await loadRoster({ quiet: true })
    const removed = result && result.assignments_to_remove
    flash(
      removed
        ? `已登记 ${label} ${date} 离职，删掉 ${removed} 天排班`
        : `已登记 ${label} ${date} 离职`,
    )
  } catch (err) {
    drawerError.value = err.message || '登记离职失败'
  } finally {
    busy.value = false
  }
}

function askCancelResignation() {
  if (busy.value || !drawerRow.value) return
  cancelResignOpen.value = true
}

async function confirmCancelResignation() {
  const row = drawerRow.value
  cancelResignOpen.value = false
  if (!row || busy.value) return
  const label = row.name || row.phone
  busy.value = true
  drawerError.value = ''
  savedHint.value = ''
  try {
    // 取消离职**不走**批准门槛（恢复不是新入职）。
    await api.post(`/api/hygiene/admin/roster/${row.id}/cancel-resignation`)
    closeDrawer()
    await loadRoster({ quiet: true })
    flash(`已取消 ${label} 的离职登记`)
  } catch (err) {
    drawerError.value = err.message || '取消离职失败'
  } finally {
    busy.value = false
  }
}

// ── 重设登录密码（2026-11-02）──────────────────────────────────────────────
// 密码在库里只有哈希，管理端**看不到也拿不回来**原文 —— 所以这里只有「重设」，没有
// 「查看」。员工忘了密码、或者怀疑别人知道他的密码，都走这一颗。
//
// 重设的代价写在请求里那两件事上：旧密码当场作废、该员工所有员工端会话被删。因此
// 弹层上那句提示要说清"要用新密码重新登录"，别让店长以为只是换了个密码而已。
const passwordOpen = ref(false)
const passwordNew = ref('')
const passwordConfirm = ref('')
const passwordSaving = ref(false)
const passwordError = ref('')

function askResetPassword() {
  if (busy.value || !drawerRow.value) return
  passwordNew.value = ''
  passwordConfirm.value = ''
  passwordError.value = ''
  passwordOpen.value = true
}

function closeResetPassword() {
  passwordOpen.value = false
  passwordNew.value = ''
  passwordConfirm.value = ''
  passwordError.value = ''
}

async function confirmResetPassword() {
  const row = drawerRow.value
  if (!row || passwordSaving.value) return
  passwordError.value = ''
  // 客户端先判一遍只是省一次往返：判据仍在服务端（它还要判长度策略）。
  if (!passwordNew.value) {
    passwordError.value = '请填写新密码'
    return
  }
  if (passwordNew.value !== passwordConfirm.value) {
    passwordError.value = '两次输入的新密码不一致'
    return
  }
  passwordSaving.value = true
  try {
    await api.post(`/api/hygiene/admin/roster/${row.id}/reset-password`, {
      new_password: passwordNew.value,
      confirm_password: passwordConfirm.value,
    })
    const label = row.name || row.phone
    closeResetPassword()
    flash(`已重设 ${label} 的登录密码，旧密码和已登录的设备都失效了`)
  } catch (err) {
    // 服务端的中文原话直接摆出来（至少 8 位 / 两次不一致 / 这个人不存在…）。
    passwordError.value = err.message || '重设密码失败'
  } finally {
    passwordSaving.value = false
  }
}

// ── 导出 ──────────────────────────────────────────────────────────────────
// 行集合与当前分段 + 搜索框**完全一致**（所见即所得）：分段给 `filter`、搜索词给 `q`。
const exportable = computed(() => (
  !loading.value && !loadError.value && !exporting.value && segmentRows.value.length > 0
))

async function exportRoster() {
  if (!exportable.value) return
  exporting.value = true
  errorText.value = ''
  try {
    const params = new URLSearchParams({ filter: segment.value })
    const needle = keyword.value.trim()
    if (needle) params.set('q', needle)
    await api.download(`/api/hygiene/admin/roster-export.csv?${params.toString()}`, 'roster.csv')
  } catch (err) {
    errorText.value = err.message || '导出失败'
  } finally {
    exporting.value = false
  }
}

// ── 邀请店员 ──────────────────────────────────────────────────────────────
async function openInvite() {
  inviteOpen.value = true
  inviteCopied.value = false
  inviteCopyTitle.value = ''
  // 用当前 origin：门店可能是内网 IP、也可能是域名，写死哪个都会有一半人打不开。
  // 路径取 `STAFF_ENTRY_PATH`（2026-10-14 起员工的默认首页是工作台首页「今天」），
  // 页面里不出现字面量路径。
  inviteUrl.value = `${window.location.origin}${STAFF_ENTRY_PATH}`
  await nextTick()
  if (!qrCanvas.value) return
  try {
    await QRCode.toCanvas(qrCanvas.value, inviteUrl.value, { width: 148, margin: 1 })
  } catch {
    // 画不出二维码不影响复制链接，静默降级（链接就在旁边）。
  }
}

function closeInvite() {
  inviteOpen.value = false
}

async function copyInvite() {
  try {
    await navigator.clipboard.writeText(inviteUrl.value)
    inviteCopied.value = true
    setTimeout(() => { inviteCopied.value = false }, 2000)
  } catch {
    // 内网明文 http 不是安全上下文，没有 clipboard API：链接在旁边，手动抄。
    inviteCopied.value = false
    inviteCopyTitle.value = '手动复制上面的链接'
  }
}
</script>

<template>
  <div class="roster-page">
    <header class="card roster-head wbx-head">
      <div class="wbx-head-main roster-head-main">
        <span class="roster-kicker">HR · 花名册</span>
        <h1>花名册</h1>
      </div>
      <div class="wbx-pills roster-pills">
        <button type="button" class="btn" @click="openInvite">邀请店员</button>
        <button
          type="button"
          class="btn"
          :disabled="!exportable"
          :title="exportable ? '导出当前分组' : '这个分组没有可导出的人'"
          @click="exportRoster"
        >导出</button>
        <button type="button" class="btn" :disabled="loading" @click="loadRoster()">刷新</button>
      </div>
    </header>

    <!-- 搜索 + 分段：一行「面板头」（v3：不再各占一条工具栏；页头右手只留动作） -->
    <div class="roster-tools-bar">
      <div class="roster-search">
        <input
          v-model="keyword"
          class="input"
          type="text"
          autocomplete="off"
          enterkeyhint="search"
          aria-label="按姓名或手机号搜索"
          placeholder="搜索姓名或手机号"
        >
        <button
          v-if="keyword"
          type="button"
          class="roster-search-clear"
          aria-label="清空搜索"
          @click="keyword = ''"
        >✕</button>
      </div>
      <div class="roster-seg" role="group" aria-label="花名册筛选">
        <button
          v-for="item in SEGMENTS"
          :key="item.id"
          type="button"
          class="roster-seg-item"
          :class="{ 'is-on': segment === item.id }"
          :title="item.title"
          :aria-pressed="segment === item.id ? 'true' : 'false'"
          @click="segment = item.id"
        >
          <span>{{ segmentText(item) }}</span>
        </button>
      </div>
    </div>

    <p v-if="errorText" class="roster-error" role="alert">{{ errorText }}</p>
    <p v-if="savedHint" class="roster-saved" role="status">{{ savedHint }}</p>

    <div v-if="loading" class="table-card">
      <div class="roster-empty">正在加载花名册…</div>
    </div>

    <div v-else-if="loadError" class="table-card">
      <div class="roster-empty">
        <span>花名册没读出来</span>
        <button type="button" class="btn btn-sm" @click="loadRoster">重试</button>
      </div>
    </div>

    <div v-else-if="nobodyYet" class="table-card">
      <div class="roster-empty">还没有人注册，点「邀请店员」</div>
    </div>

    <div v-else-if="searchMissed" class="table-card">
      <div class="roster-empty">没有找到匹配的人</div>
    </div>

    <div v-else-if="!segmentRows.length" class="table-card">
      <div class="roster-empty">这个分组现在没有人</div>
    </div>

    <template v-else>
      <!-- 三个分区，各自一张卡：待批准**永远在最上面**，其下才是在职；已离职只在
           「已离职」分段里出现（默认隐藏）。分区的行集合与标题在 `rosterGroups` 里算。 -->
      <section v-for="group in rosterGroups" :key="group.key" class="table-card">
        <div class="table-card-header">
          <i class="roster-led" :class="group.key === 'pending' ? 'warn' : group.key === 'resigned' ? 'bad' : 'ok'"></i>
          <h3>{{ group.title }} <span>{{ group.rows.length }}</span></h3>
        </div>
        <div class="hy-person-list">
          <button
            v-for="row in group.rows"
            :key="row.id"
            type="button"
            class="hy-person roster-row"
            :aria-label="`编辑 ${row.name || row.phone} 的资料`"
            @click="openDrawer(row)"
          >
            <span class="roster-person-copy">
              <strong>{{ row.name || '未设置姓名' }}</strong>
              <span>{{ row.phone }}</span>
            </span>
            <span class="roster-row-meta">
              <span class="roster-chip" title="员工能力与管理权限的实际项数">{{ capChip(row) }}</span>
              <span v-if="row.profile_incomplete" class="roster-chip is-warn" title="四项档案有一项为空">待补</span>
              <span
                v-if="healthChip(row)"
                class="roster-chip"
                :class="healthChip(row).kind"
                :title="healthChip(row).title"
              >{{ healthChip(row).text }}</span>
            </span>
            <span class="roster-row-tail">
              <i class="roster-led" :class="row.resigned ? 'bad' : (row.approved ? 'ok' : 'warn')"></i>
              <span class="roster-status" :data-status="rosterStatusLabel(row)">{{ rosterStatusLabel(row) }}</span>
              <span class="roster-row-go" aria-hidden="true">›</span>
            </span>
          </button>
        </div>
      </section>
    </template>

    <!-- 抽屉（桌面右侧滑出 / 手机全屏）。**不 Teleport**、**animation: none**：
         两条都是样式上的硬约束，见文件头。 -->
    <div
      v-if="drawerRow"
      class="modal-overlay roster-drawer-overlay"
      role="dialog"
      aria-modal="true"
      aria-labelledby="roster-drawer-title"
      @click.self="requestClose"
    >
      <div class="roster-drawer">
        <div class="roster-drawer-head">
          <h3 id="roster-drawer-title" class="roster-drawer-title">{{ drawerRow.name || drawerRow.phone }}</h3>
          <button type="button" class="btn btn-sm" aria-label="关闭" @click="requestClose">关闭</button>
        </div>

        <div class="roster-drawer-body">
          <!-- 抽屉开着时那行 flash 在页面顶部、被抽屉盖住：抽屉里再摆一份，
               否则"重设完密码"这种留在抽屉里的动作看不到任何结果。 -->
          <p v-if="savedHint" class="roster-saved-inline" role="status">{{ savedHint }}</p>
          <p v-if="drawerError" class="roster-error" role="alert">{{ drawerError }}</p>

          <div v-if="draft" class="hy-person-fields">
            <label>
              <span class="roster-field-head"><span>姓名</span></span>
              <input
                v-model="draft.name"
                class="input"
                type="text"
                maxlength="40"
                placeholder="请输入真实姓名"
                :disabled="busy"
              >
            </label>

            <!-- 职级 = 受控档位（工作台「员工 → 职级」维护，考勤表和导出按它排序/回退显示）；
                 岗位 = 自由文本。两者都不参与「档案待补」的四项。 -->
            <label title="考勤表按它排组内次序；工作台「员工 → 职级」里维护档位">
              <span class="roster-field-head"><span>职级</span></span>
              <LuyunSelect
                v-model="draft.job_rank"
                :options="rankOptionsForDraft"
                aria-label="职级"
                :disabled="busy"
              />
            </label>

            <label>
              <span class="roster-field-head"><span>岗位</span></span>
              <input
                v-model="draft.job_title"
                class="input"
                type="text"
                maxlength="40"
                placeholder="做哪一档，比如明档 / 帮熟笼"
                :disabled="busy"
              >
            </label>

            <label title="登录账号，员工本人能在「我的」里改">
              <span class="roster-field-head"><span>手机号</span></span>
              <span class="roster-readonly is-mono">{{ drawerRow.phone }}</span>
            </label>

            <!-- 登录密码（2026-11-02）：老板要的那件事 —— 员工忘了密码/怀疑泄露时，
                 店长在花名册里就能给他重设。库里只有哈希，所以这里**没有**「查看密码」，
                 只有「重设」；重设会让他所有设备重新登录（弹层里那句提示说的就是它）。 -->
            <label title="密码只有哈希，看不到原文；重设后旧密码和已登录的设备都失效">
              <span class="roster-field-head"><span>登录密码</span></span>
              <span class="roster-password-row">
                <span class="roster-readonly is-mono">••••••••</span>
                <button
                  type="button"
                  class="btn btn-sm"
                  :disabled="busy"
                  @click="askResetPassword"
                >重设密码</button>
              </span>
            </label>

            <label title="员工自己注册的时间">
              <span class="roster-field-head"><span>注册时间</span></span>
              <span class="roster-readonly">{{ createdText }}</span>
            </label>

            <label title="明文保存，用于核对证件">
              <span class="roster-field-head">
                <span>身份证号</span>
                <span v-if="!String(draft.id_card_no || '').trim()" class="roster-field-note">待补</span>
              </span>
              <input
                v-model="draft.id_card_no"
                class="input"
                type="text"
                maxlength="18"
                autocomplete="off"
                placeholder="18 位身份证号"
                :disabled="busy"
              >
            </label>

            <label title="按证件上的日期填，有效期一年">
              <span class="roster-field-head">
                <span>健康证办理日期</span>
                <span v-if="!draft.health_cert_date" class="roster-field-note">待补</span>
              </span>
              <!-- 站内的日期组件（2026-10-13 用户裁定「日期格式要中国本土化」）：原生
                   `<input type=date>` 的显示格式跟**浏览器界面语言**走 —— 中文机是
                   `yyyy/mm/dd`、英文机是 `mm/dd/yyyy`，页面上的 `lang` 改不动它。组件
                   把格式定死在 `yyyy-MM-dd`，与注册页那两格同一个样子。 -->
              <LuyunDatePicker
                v-model="draft.health_cert_date"
                :disabled="busy"
                :max-date="todayDate"
                placeholder="选择办理日期"
                aria-label="健康证办理日期"
              />
              <span class="roster-expiry">有效期至 {{ expiresText }}</span>
              <!-- 官方平台（北狐）按「姓名 + 身份证」查得到证上的体检日期与有效期
                   （2026-11-17）。入口只放抽屉里：列表行整行就是一个 button，再嵌一个
                   按钮既不合规，也会让「点这一行」到底开抽屉还是要查证变得模棱两可。 -->
              <button
                type="button"
                class="btn btn-sm roster-cert-entry"
                :disabled="busy"
                @click.prevent.stop="openCertPanel"
              >查官方健康证</button>
            </label>

            <label title="不发给员工端，只在管理端显示">
              <span class="roster-field-head">
                <span>底薪</span>
                <span v-if="missingSalary" class="roster-field-note">待补</span>
              </span>
              <span class="roster-input-suffix">
                <input
                  v-model="draft.base_salary"
                  class="input"
                  type="number"
                  inputmode="numeric"
                  min="0"
                  max="999999"
                  step="1"
                  :disabled="busy"
                >
                <span class="roster-suffix">元/月</span>
              </span>
            </label>

            <label title="由超级管理员补录">
              <span class="roster-field-head">
                <span>入职日期</span>
                <span v-if="missingHireDate" class="roster-field-note">待补</span>
              </span>
              <LuyunDatePicker
                v-model="draft.hire_date"
                :disabled="busy"
                placeholder="选择入职日期"
                aria-label="入职日期"
              />
            </label>

            <label title="满一年 100、第 10 年 1000 封顶；「应为」是照入职日期算出来的对照，改不改由你定">
              <span class="roster-field-head">
                <span>工龄奖</span>
                <span v-if="seniorityNote" class="roster-field-note">{{ seniorityNote }}</span>
              </span>
              <span class="roster-input-suffix">
                <input
                  v-model="draft.seniority_bonus"
                  class="input"
                  type="number"
                  inputmode="numeric"
                  min="0"
                  max="999999"
                  step="1"
                  :disabled="busy"
                >
                <span class="roster-suffix">元/月</span>
              </span>
            </label>

            <fieldset class="roster-purchase">
              <legend class="roster-purchase-title">厨房采购</legend>
              <label
                class="roster-purchase-check"
                title="普通员工也能勾：按岗位下单、看全店采购单与今日汇总；改单与管理页仍只认管理端"
              >
                <LuyunCheckbox v-model="draft.purchase_enabled" :disabled="busy" />
                <span>给这名员工开厨房采购</span>
              </label>
              <p class="roster-purchase-note">只开这一项不会变成管理员。改单、完成核对、商品与供应商、采购分析、数据迁移仍只认管理端。</p>
            </fieldset>

            <label title="开了才是管理员；管理员才能勾下面的八项具体权限，关掉会连同已勾的一起清空">
              <span class="roster-field-head">
                <span>管理权限</span>
                <span v-if="adminCapsHint" class="roster-field-note">{{ adminCapsHint }}</span>
              </span>
              <span class="roster-cap-toggle" :class="{ 'is-on': draft.admin_enabled }">
                <LuyunCheckbox
                  :model-value="Boolean(draft.admin_enabled)"
                  class="roster-cap-toggle-input"
                  :disabled="busy"
                  @update:model-value="toggleAdminEnabled($event)"
                />
                <span class="roster-cap-toggle-track" aria-hidden="true"></span>
                <span class="roster-cap-toggle-text">{{ draft.admin_enabled ? '管理员' : '普通员工' }}</span>
              </span>
            </label>

            <fieldset v-if="draft.admin_enabled" class="roster-caps">
              <legend class="roster-caps-title">具体权限</legend>
              <div class="roster-caps-grid">
                <label
                  v-for="cap in ADMIN_CAP_MANAGEMENT_DEFS"
                  :key="cap.key"
                  class="roster-cap"
                  :title="cap.note"
                >
                  <LuyunCheckbox
                    :model-value="draft.admin_caps.includes(cap.key)"
                    :disabled="busy"
                    @update:model-value="toggleAdminCap(cap.key, $event)"
                  />
                  <span>{{ cap.label }}</span>
                </label>
              </div>
            </fieldset>
          </div>
        </div>

        <div class="roster-drawer-foot">
          <p v-if="gateNote" class="roster-field-note">{{ gateNote }}</p>
          <div class="roster-foot-actions">
            <button
              v-if="!drawerRow.resigned"
              type="button"
              class="btn btn-danger roster-danger"
              :disabled="busy"
              @click="askResign"
            >登记离职</button>
            <button
              type="button"
              class="btn roster-save"
              :class="{ 'btn-primary': primaryAction === 'save' }"
              :disabled="busy || !dirty"
              :title="dirty ? undefined : '没有改动'"
              @click="saveDraft"
            >{{ busy ? '保存中…' : '保存' }}</button>
            <button
              v-if="!drawerRow.approved && !drawerRow.resigned"
              type="button"
              class="btn roster-primary"
              :class="{ 'btn-primary': primaryAction === 'approve' }"
              :disabled="busy || !canApprove"
              :title="canApprove ? undefined : gateNote"
              @click="approveRow"
            >批准</button>
            <button
              v-if="drawerRow.resigned"
              type="button"
              class="btn roster-primary"
              :class="{ 'btn-primary': primaryAction === 'cancel-resignation' }"
              :disabled="busy"
              @click="askCancelResignation"
            >取消离职</button>
          </div>
        </div>
      </div>
    </div>

    <!-- 邀请店员弹层：二维码搬进这里（页面上不再有独立的入口卡片）。 -->
    <!-- 查官方健康证（2026-11-17）：官方平台按「姓名 + 身份证」查真证。这里**不自动写库** ——
         查到先看，点「写入档案」才把办理日期 PATCH 进这一行；写库走独立的一次请求，只发
         health_cert_date 一个键，不复用抽屉的保存（抽屉里可能还有别的没保存的改动）。 -->
    <div v-if="certOpen" class="modal-overlay roster-cert-overlay" @click.self="closeCertPanel">
      <div class="modal-box roster-cert-box" role="dialog" aria-modal="true" aria-labelledby="roster-cert-title">
        <div class="modal-header">
          <h3 id="roster-cert-title">查官方健康证</h3>
          <button type="button" class="btn btn-sm" @click="closeCertPanel">关闭</button>
        </div>

        <div class="roster-cert-form">
          <label class="roster-field">
            <span>姓名</span>
            <input
              v-model="certQuery.name"
              class="input"
              type="text"
              maxlength="40"
              autocomplete="off"
              placeholder="证件上的姓名"
              :disabled="certBusy"
            >
          </label>
          <label class="roster-field">
            <span>身份证号</span>
            <input
              v-model="certQuery.id_card"
              class="input is-mono"
              type="text"
              maxlength="18"
              autocomplete="off"
              placeholder="18 位身份证号"
              :disabled="certBusy"
            >
          </label>
          <p class="editor-note">
            官方平台要求姓名与身份证号同证件完全一致；查不到时平台不区分「没办证」和「号码不对」。
          </p>
          <button
            type="button"
            class="btn btn-primary roster-cert-query"
            :disabled="certBusy || !certQuery.name.trim() || !certQuery.id_card.trim()"
            @click="runCertLookup"
          >{{ certBusy ? '查询中…' : '查询' }}</button>
        </div>

        <p v-if="certError" class="roster-error" role="alert">{{ certError }}</p>

        <div v-if="certResult" class="roster-cert-result">
          <!-- 这句话必须写在一行：模板里的换行会渲染成一个空格，中文里会多出「， 建议」。 -->
          <p v-if="!certResult.found" class="roster-cert-empty" role="status">官方查无数据。可能还没办证，也可能姓名或身份证号与证件对不上 —— 平台不区分这两种，建议先核对档案里的身份证号。</p>
          <template v-else>
            <p class="roster-cert-count">查到 {{ certResult.items.length }} 条</p>
            <article v-for="item in certResult.items" :key="item.cert_id" class="roster-cert-card">
              <div class="roster-cert-card-head">
                <strong>{{ item.name || certQuery.name }}</strong>
                <span class="roster-chip" :class="certStateChip(item).kind">{{ certStateChip(item).text }}</span>
              </div>
              <dl class="roster-cert-facts">
                <div><dt>体检日期</dt><dd>{{ item.exam_date || '—' }}</dd></div>
                <div><dt>有效期至</dt><dd>{{ item.expires_on || '—' }}</dd></div>
                <div v-if="item.exam_unit"><dt>体检单位</dt><dd>{{ item.exam_unit }}</dd></div>
                <div v-if="item.reg_no"><dt>证号</dt><dd class="is-mono">{{ item.reg_no }}</dd></div>
              </dl>
              <p v-if="item.suggested_cert_date" class="roster-cert-hint">按这张证，档案里的办理日期应是 <b>{{ item.suggested_cert_date }}</b><span v-if="item.suggested_source === 'expires_on'">（由有效期反推）</span><span v-else>（证件上的体检日期）</span></p>
              <div class="roster-cert-actions">
                <a
                  v-if="item.cert_url"
                  class="btn btn-sm"
                  :href="item.cert_url"
                  target="_blank"
                  rel="noopener"
                >查看电子证</a>
                <button
                  type="button"
                  class="btn btn-sm"
                  :class="{ 'btn-primary': !certWrittenIds.includes(item.cert_id) }"
                  :disabled="certSaving === item.cert_id || certWrittenIds.includes(item.cert_id) || !item.suggested_cert_date"
                  @click="writeCertToRoster(item)"
                >{{ certWrittenIds.includes(item.cert_id) ? '已写入档案' : (certSaving === item.cert_id ? '写入中…' : '写入档案') }}</button>
              </div>
            </article>
          </template>
        </div>

        <div class="roster-cert-settings">
          <button type="button" class="roster-cert-settings-toggle" @click="toggleCertSettings">
            查询网址{{ certSettings.is_default ? '（默认）' : '' }} · {{ certSettingsOpen ? '收起' : '修改' }}
          </button>
          <div v-if="certSettingsOpen" class="roster-cert-settings-body">
            <input
              v-model="certSettingsDraft"
              class="input is-mono"
              type="url"
              inputmode="url"
              placeholder="https://域名/app/机构编号/his/…"
              :disabled="certSettingsBusy"
            >
            <p class="editor-note">
              平台换链接时改这一条；机构编号从地址里的 /app/…/ 自动识别，不用单独填。
            </p>
            <p v-if="certSettingsError" class="roster-error" role="alert">{{ certSettingsError }}</p>
            <div class="roster-cert-settings-actions">
              <button type="button" class="btn btn-sm btn-primary" :disabled="certSettingsBusy" @click="saveCertSettings">
                {{ certSettingsBusy ? '保存中…' : '保存' }}
              </button>
              <button
                type="button"
                class="btn btn-sm"
                :disabled="certSettingsBusy || certSettings.is_default"
                @click="resetCertSettings"
              >恢复默认</button>
            </div>
          </div>
        </div>
      </div>
    </div>

    <div v-if="inviteOpen" class="modal-overlay roster-invite-overlay" @click.self="closeInvite">
      <div class="modal-box" role="dialog" aria-modal="true" aria-labelledby="roster-invite-title">
        <div class="modal-header">
          <h3 id="roster-invite-title">邀请店员</h3>
          <button type="button" class="btn btn-sm" aria-label="关闭" @click="closeInvite">关闭</button>
        </div>
        <div class="staff-entry">
          <canvas ref="qrCanvas" class="staff-entry-qr" role="img" aria-label="员工入口二维码"></canvas>
          <div class="staff-entry-copy">
            <code>{{ inviteUrl }}</code>
            <button
              type="button"
              class="btn"
              :title="inviteCopyTitle || undefined"
              @click="copyInvite"
            >{{ inviteCopied ? '已复制' : '复制链接' }}</button>
          </div>
        </div>
        <p class="editor-lead">扫这个码自助注册，批准后登录</p>
      </div>
    </div>

    <!-- 登记离职（2026-10-29 取代「停用」）：日期默认今天，点「下一步」先算出来会删掉
         几天排班，第二步才真写 —— 删掉的排班行回不来。 -->
    <div v-if="resignOpen" class="modal-overlay roster-resign-overlay" @click.self="closeResign">
      <div class="modal-box" role="dialog" aria-modal="true" aria-labelledby="roster-resign-title">
        <div class="modal-header">
          <h3 id="roster-resign-title">登记离职</h3>
          <button type="button" class="btn btn-sm" aria-label="关闭" @click="closeResign">关闭</button>
        </div>
        <p class="editor-lead">
          {{ drawerRow.name || drawerRow.phone }} 离职后不能登录，记录还在花名册里。
        </p>
        <label class="roster-field">
          <span>离职日期</span>
          <!-- 与抽屉里的健康证 / 入职日期同一个控件：原生的 date 输入显示格式由浏览器
               语言决定（英文机上是 mm/dd/yyyy），跟全页的 yyyy-MM-dd 打架。这里不加
               max —— 「干到月底」是允许的。 -->
          <LuyunDatePicker v-model="resignDate" :disabled="busy" aria-label="离职日期" />
        </label>
        <p class="editor-note">
          离职日<strong>当天照常上班</strong>；之后的排班会被删掉，轮转规则一并停用。
        </p>
        <p v-if="resignPlan" class="roster-resign-plan" role="status">
          这次会删掉 <b>{{ resignPlan.assignments_to_remove }}</b> 天排班<template v-if="resignPlan.rule_cleared">，并停用他的轮转规则</template>。
        </p>
        <div class="roster-foot-actions">
          <button type="button" class="btn" :disabled="busy" @click="closeResign">取消</button>
          <button
            v-if="!resignPlan"
            type="button"
            class="btn btn-primary"
            :disabled="busy || !resignDate"
            @click="planResign"
          >下一步</button>
          <button
            v-else
            type="button"
            class="btn btn-danger"
            :disabled="busy"
            @click="confirmResign"
          >确认登记离职</button>
        </div>
      </div>
    </div>

    <!-- 重设登录密码（2026-11-02）：没有"当前密码"这一格 —— 管理端拿不到原密码，
         员工忘了也只能被重设。两次输入在页面先判一遍，判据在服务端。 -->
    <div v-if="passwordOpen" class="modal-overlay roster-password-overlay" @click.self="closeResetPassword">
      <div class="modal-box" role="dialog" aria-modal="true" aria-labelledby="roster-password-title">
        <div class="modal-header">
          <h3 id="roster-password-title">重设登录密码</h3>
          <button type="button" class="btn btn-sm" aria-label="关闭" @click="closeResetPassword">关闭</button>
        </div>
        <p class="editor-lead">
          给 {{ drawerRow.name || drawerRow.phone }} 设一个新密码，设完告诉他。
        </p>
        <label class="roster-field">
          <span>新密码</span>
          <input
            v-model="passwordNew"
            type="password"
            class="input"
            minlength="8"
            autocomplete="new-password"
            :disabled="passwordSaving"
          >
        </label>
        <label class="roster-field">
          <span>确认新密码</span>
          <input
            v-model="passwordConfirm"
            type="password"
            class="input"
            minlength="8"
            autocomplete="new-password"
            :disabled="passwordSaving"
          >
        </label>
        <p class="editor-note">
          至少 8 位。重设后<strong>旧密码立即失效</strong>，他已登录的手机也要重新登录。
        </p>
        <p v-if="passwordError" class="roster-error" role="alert">{{ passwordError }}</p>
        <div class="roster-foot-actions">
          <button type="button" class="btn" :disabled="passwordSaving" @click="closeResetPassword">取消</button>
          <button
            type="button"
            class="btn btn-primary"
            :disabled="passwordSaving || !passwordNew || !passwordConfirm"
            @click="confirmResetPassword"
          >{{ passwordSaving ? '保存中…' : '重设密码' }}</button>
        </div>
      </div>
    </div>

    <ConfirmDialog
      v-if="cancelResignOpen"
      class="roster-dialog"
      title="取消离职"
      message="取消之后他回到在职，可以重新登录。当初删掉的排班不会恢复，需要重新铺。"
      confirm-label="取消离职"
      @confirm="confirmCancelResignation"
      @cancel="cancelResignOpen = false"
    />

    <ConfirmDialog
      v-if="discardOpen"
      class="roster-dialog"
      title="放弃改动"
      message="这次没保存的改动会丢掉。"
      confirm-label="放弃"
      @cancel="discardOpen = false"
      @confirm="confirmDiscard"
    />
  </div>
</template>

<style scoped>
/* B 案 v2 版式（2026-10-17）：页头 = kicker / H1 / 读数 pills + 一条工具栏；分区 = 面板；
   行 = 姓名手机（左）/ 标签（中）/ LED + 状态（右）；抽屉同语言。
   hero 渐变与毛玻璃用 scoped 覆盖掉（共享表不改）。 */
.roster-page {
  display: flex;
  flex-direction: column;
  gap: 16px;
  padding: var(--hy-page);
  padding-left: max(var(--hy-page), var(--safe-l));
  padding-right: max(var(--hy-page), var(--safe-r));
  padding-bottom: calc(40px + var(--safe-b));
}
@media (min-width: 900px) {
  .roster-page {
    padding: clamp(1.1rem, 2.2vw, 2rem) clamp(1.2rem, 3vw, 2.6rem) 2rem;
  }
}

/* 页头：回归统一骨架 —— kicker/H1 与右侧动作同一行（右手与 H1 基线底对齐），
   同时压掉共享表那层 hero（渐变 / 装饰竖条 / 毛玻璃 / 大投影）。 */
.roster-page .roster-head.card {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  column-gap: 16px;
  align-items: end;
  background: var(--surface-1);
  border: var(--edge-w, 2px) solid var(--edge);
  border-radius: var(--r-2);
  box-shadow: var(--paper-shadow-sm);
  -webkit-backdrop-filter: none;
  backdrop-filter: none;
  padding: 14px 16px;
  overflow: visible;
}
.roster-page header.roster-head.card::before { display: none; }
.roster-kicker {
  display: block;
  margin: 0 0 7px;
  font: 500 9.5px/1 var(--font-sans);
  letter-spacing: .26em;
  color: var(--ink-faint);
}
.roster-page header.roster-head.card h1 {
  margin: 0;
  font: 600 26px/1.1 var(--font-sans);
  letter-spacing: .01em;
  color: var(--ink);
}
/* 搜索 + 分段合成一行面板头 */
.roster-tools-bar {
  display: flex; flex-wrap: wrap; align-items: center; gap: 10px;
  padding: 8px 14px;
  background: var(--surface-1); border: var(--edge-w, 2px) solid var(--edge);
  border-radius: var(--r-1); box-shadow: var(--paper-shadow-sm);
}
.roster-led { width: 6px; height: 6px; border-radius: 50%; display: inline-block; flex: 0 0 6px; background: var(--line-strong); }
.roster-led.ok { background: var(--ok); }
.roster-led.warn { background: var(--warn); }
.roster-led.bad { background: var(--danger); }

/* 工具栏：搜索 / 分段 / 动作，一条平铺 */
.roster-page .roster-tools { display: flex; flex-wrap: wrap; align-items: center; gap: .5rem; }
.roster-page .roster-search { position: relative; display: flex; align-items: center; min-width: 0; }
.roster-page .roster-search .input { width: 100%; padding-right: 2.4rem; min-height: 44px; border-radius: var(--r-1); }
.roster-page .roster-search-clear {
  position: absolute; right: 0; top: 0; bottom: 0;
  display: grid; place-items: center; width: 2.4rem; min-height: 44px;
  border: 0; background: transparent; color: var(--ink-dim); font: inherit; font-size: .9rem; cursor: pointer;
}
.roster-page .roster-search-clear:hover { color: var(--ink); }
.roster-page .roster-seg {
  display: flex; align-items: center; gap: .2rem; padding: .18rem;
  border: var(--edge-w, 2px) solid var(--edge); border-radius: var(--r-1); background: var(--surface-2);
}
.roster-page .roster-seg-item {
  display: inline-flex; align-items: center; justify-content: center; gap: .3rem;
  min-height: 40px; padding: 0 .7rem;
  border: var(--edge-w, 2px) solid transparent; border-radius: var(--r-1); background: transparent;
  color: var(--ink-dim); font: inherit; font-size: .8rem; white-space: nowrap; cursor: pointer;
  transition: color .18s var(--ease), background .18s var(--ease), border-color .18s var(--ease);
}
.roster-page .roster-seg-item:hover { color: var(--ink); }
.roster-page .roster-seg-item.is-on { background: var(--surface-1); border-color: var(--action); color: var(--action); }
.roster-page .roster-tools-actions { display: flex; align-items: center; gap: .5rem; }
.roster-page .roster-tools-actions .btn { min-height: 40px; }

/* 分区 = 面板（唯一卡片语言） */
.roster-page section.table-card,
.roster-page div.table-card {
  background: var(--surface-1);
  border: var(--edge-w, 2px) solid var(--edge);
  border-radius: var(--r-2);
  box-shadow: var(--paper-shadow-sm);
  overflow: hidden;
}
.roster-page section.table-card > .table-card-header {
  display: flex; align-items: center; justify-content: flex-start; gap: 9px;
  padding: 11px 14px;
  background: transparent;
  border-bottom: 1px solid var(--line);
}
.roster-page section.table-card > .table-card-header h3 {
  margin: 0;
  font: 600 12.5px/1 var(--font-sans);
  letter-spacing: .06em;
  color: var(--ink);
}
.roster-page section.table-card > .table-card-header h3 span {
  display: inline-grid; place-items: center;
  min-width: 1.4rem; height: 1.2rem; padding: 0 .35rem;
  border: var(--edge-w, 2px) solid var(--edge); border-radius: var(--r-1);
  background: var(--surface-2); color: var(--ink-dim);
  font: 500 9.5px/1 var(--font-mono);
}

/* 列表行：≥44px、发丝分隔、hover 只换底色 */
.roster-page .hy-person-list { display: flex; flex-direction: column; }
.roster-page button.roster-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto auto;
  align-items: center;
  gap: .8rem;
  width: 100%;
  min-height: 64px;
  padding: 6px 14px;
  font: inherit;
  color: var(--ink);
  text-align: left;
  cursor: pointer;
  background: transparent;
  border: 0;
  border-bottom: 1px solid var(--wb-ink-a08);
}
.roster-page button.roster-row:last-child { border-bottom: 0; }
.roster-page button.roster-row:hover { background: var(--surface-2); }
.roster-page .roster-person-copy { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.roster-page .roster-person-copy strong { font-family: var(--font-sans); font-size: 12.5px; font-weight: 600; color: var(--ink); }
.roster-page .roster-person-copy span { font-family: var(--font-mono); font-size: 10px; color: var(--ink-faint); }
.roster-page .roster-row-meta { display: flex; flex-wrap: nowrap; justify-content: flex-end; gap: .3rem; min-width: 0; overflow: hidden; }
.roster-page .roster-row-tail { display: inline-flex; align-items: center; gap: .5rem; }
.roster-page .roster-row-go { color: var(--ink-faint); font-size: 1.05rem; line-height: 1; }
.roster-page .roster-row .roster-chip {
  display: inline-flex; align-items: center;
  min-height: 22px; padding: .15rem .5rem;
  border: var(--edge-w, 2px) solid var(--edge); border-radius: var(--r-1);
  background: var(--surface-2); color: var(--ink-dim);
  font-size: .7rem; line-height: 1.5; overflow-wrap: anywhere;
}
.roster-page .roster-row .roster-chip.is-warn { background: var(--warn-soft); border-color: var(--wb-warn-a45); color: var(--warn); }
.roster-page .roster-row .roster-chip.is-danger { background: var(--danger-soft); border-color: var(--wb-danger-a45); color: var(--danger-bright); }
.roster-page .roster-status { font-size: 9px; letter-spacing: .08em; color: var(--ink-dim); white-space: nowrap; }

/* 空态 / 提示 */
.roster-page .roster-empty {
  display: flex; align-items: center; justify-content: center; gap: 8px;
  min-height: 44px; padding: 10px 14px; text-align: center; font-size: 10.5px; color: var(--ink-faint);
}
.roster-page .roster-empty .btn { margin-left: .6rem; }
.roster-page .roster-error { margin: 0; font-size: 11px; color: var(--danger-bright); }
.roster-page .roster-saved { margin: 0; font-size: 11px; color: var(--ok); }
/* 抽屉里那份 flash（与页头那份同一句话，理由见模板注释）。 */
.roster-page .roster-saved-inline { margin: 0 0 2px; font-size: 11px; color: var(--ok); }
/* 小弹层的引导语与说明。这两个 class 原先只有标记没有样式（跟着 `.roster-field` 一起
   缺），默认 16px 会把"至少 8 位…"顶得比字段标签还大 —— 补回正文档。 */
.roster-page .editor-lead { margin: 0 0 10px; font-size: 13px; line-height: 1.6; color: var(--ink); }
.roster-page .editor-note { margin: 0 0 10px; font-size: 12px; line-height: 1.6; color: var(--ink-dim); }

/* 抽屉 / 弹层：抽屉是叠在队列档上的浮层（档位契约不变） */
.roster-page > .modal-overlay { animation: none; }
.roster-page > .roster-dialog { z-index: var(--z-queue); }
.roster-page .roster-drawer-overlay {
  align-items: stretch;
  justify-content: flex-end;
  padding: 0;
  z-index: var(--z-queue);
  touch-action: none;
}
/* 登记离职那个小弹层**盖在抽屉上面**（它是从抽屉里点出来的，抽屉还开着）——
   不抬一档的话它会被抽屉的 z-index 压住，按钮点不到（实测：点「取消」被抽屉吃掉）。 */
.roster-page > .roster-resign-overlay { z-index: calc(var(--z-queue) + 1); }
/* 重设密码同理：它也是从抽屉里点出来的小弹层，抽屉还开着 —— 同一档，不抬就会被吃掉点击。 */
.roster-page > .roster-password-overlay { z-index: calc(var(--z-queue) + 1); }
.roster-resign-plan {
  margin: 8px 0 0; padding: 7px 10px; border-radius: var(--r-1);
  border: 1px solid var(--warn); background: var(--warn-soft, transparent);
  font-size: 12px; line-height: 1.6; color: var(--ink);
}
.roster-page .roster-drawer {
  display: flex;
  flex-direction: column;
  width: min(480px, 100vw);
  height: 100dvh;
  max-height: 100dvh;
  background: var(--surface-1);
  border-left: 1px solid var(--line);
  border-radius: 0;
  box-shadow: var(--hy-shadow-md);
  touch-action: auto;
  overscroll-behavior: contain;
  animation: roster-slide .22s var(--ease) both;
}
.roster-page .roster-drawer-head {
  position: sticky; top: 0; z-index: var(--z-shell);
  display: flex; align-items: center; justify-content: space-between; gap: .6rem;
  padding: .85rem 1rem;
  border-bottom: 1px solid var(--line);
  background: var(--surface-1);
}
.roster-page .roster-drawer-title {
  margin: 0; min-width: 0;
  font-family: var(--font-sans);
  font-size: 15px;
  font-weight: 600;
  letter-spacing: .02em;
  color: var(--ink);
  overflow-wrap: anywhere;
}
.roster-page .roster-drawer-body {
  flex: 1 1 auto; min-height: 0; overflow-y: auto;
  overscroll-behavior: contain;
  padding: 1rem;
}
.roster-page .roster-drawer-foot {
  position: sticky; bottom: 0;
  display: flex; flex-wrap: wrap; align-items: center; justify-content: flex-end; gap: .5rem;
  padding: .7rem 1rem calc(.7rem + env(safe-area-inset-bottom));
  border-top: 1px solid var(--line);
  background: var(--surface-1);
}
.roster-page .roster-drawer-foot .roster-field-note { margin-right: auto; }
.roster-page .roster-foot-actions { display: flex; flex-wrap: wrap; gap: .5rem; }
.roster-page .roster-readonly {
  display: inline-flex; align-items: center;
  min-height: 38px; padding: 0 .7rem;
  border: 1px dashed var(--line-strong); border-radius: var(--r-1);
  background: var(--surface-2); color: var(--ink); font-weight: 500;
}
.roster-page .roster-readonly.is-mono { font-family: var(--font-mono); }
/* 「登录密码」那一格：左边是只读的圆点，右边是重设入口 —— 与手机号同一种"看着像只读、
   旁边开一个小口"的语言（2026-11-02）。 */
.roster-page .roster-password-row { display: flex; align-items: center; gap: .5rem; }
.roster-page .roster-password-row .roster-readonly { flex: 1 1 auto; min-width: 0; letter-spacing: .08em; }
/* 小弹层里的「标签在上、输入框在下」。`.roster-field` 这个名字原先只有标记没有样式
   （登记离职那个弹层也是它）：不加这一段，标签与输入框会挤成一排、两个输入框互相压住。 */
.roster-page .roster-field {
  display: flex; flex-direction: column; gap: .32rem;
  margin-bottom: .6rem;
  font-size: .76rem; font-weight: 600; color: var(--ink-dim);
}
.roster-page .roster-field .input { min-height: 44px; }
.roster-page .roster-field-head { display: flex; flex-wrap: wrap; align-items: baseline; gap: .35rem; }
.roster-page .roster-field-note { color: var(--warn); font-size: .72rem; font-weight: 600; }
.roster-page .roster-expiry { font-size: .72rem; font-weight: 500; color: var(--ink-faint); }
/* 「查官方健康证」入口（2026-11-17）。官方平台按姓名 + 身份证查真证，查到后由人点「写入档案」，
   不自动改库。按钮留在 label 内、自己左对齐 —— 它是这一格的一部分，不是独立字段。 */
.roster-page .roster-cert-entry { align-self: flex-start; margin-top: .15rem; }
/* 面板从抽屉里点出来，抽屉还开着 —— 与登记离职/重设密码同一档，不抬就会被抽屉吃掉点击。 */
.roster-page > .roster-cert-overlay { z-index: calc(var(--z-queue) + 1); }
.roster-page .roster-cert-form { display: flex; flex-direction: column; gap: .55rem; margin-bottom: .5rem; }
.roster-page .roster-cert-form .roster-field { margin-bottom: 0; }
.roster-page .roster-cert-form .editor-note { margin: 0; }
.roster-page .roster-cert-query { align-self: flex-start; }
.roster-page .roster-cert-result { display: flex; flex-direction: column; gap: .55rem; margin: .2rem 0 .7rem; }
.roster-page .roster-cert-count { margin: 0; font-size: .76rem; color: var(--ink-dim); }
.roster-page .roster-cert-empty {
  margin: 0; padding: .6rem .7rem;
  border: 1px dashed var(--line-strong); border-radius: var(--r-1);
  font-size: .78rem; line-height: 1.6; color: var(--ink-dim);
}
.roster-page .roster-cert-card {
  display: flex; flex-direction: column; gap: .45rem;
  padding: .6rem .7rem;
  border: var(--edge-w, 2px) solid var(--edge); border-radius: var(--r-1); background: var(--surface-2);
}
.roster-page .roster-cert-card-head { display: flex; flex-wrap: wrap; align-items: center; gap: .45rem; font-size: .84rem; }
.roster-page .roster-cert-facts {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(9rem, 1fr));
  gap: .35rem .8rem; margin: 0;
}
.roster-page .roster-cert-facts > div { display: flex; flex-direction: column; gap: .1rem; min-width: 0; }
.roster-page .roster-cert-facts dt { font-size: .7rem; color: var(--ink-faint); }
.roster-page .roster-cert-facts dd { margin: 0; font-size: .8rem; color: var(--ink); overflow-wrap: anywhere; }
.roster-page .roster-cert-hint { margin: 0; font-size: .74rem; line-height: 1.55; color: var(--ink-dim); }
.roster-page .roster-cert-actions { display: flex; flex-wrap: wrap; gap: .4rem; }
.roster-page .roster-cert-settings { border-top: 1px solid var(--line); padding-top: .55rem; }
.roster-page .roster-cert-settings-toggle {
  padding: 0; border: 0; background: none;
  font-size: .74rem; color: var(--ink-dim); text-align: left;
  text-decoration: underline; cursor: pointer;
}
.roster-page .roster-cert-settings-body { display: flex; flex-direction: column; gap: .45rem; margin-top: .55rem; }
.roster-page .roster-cert-settings-body .editor-note { margin: 0; }
.roster-page .roster-cert-settings-actions { display: flex; flex-wrap: wrap; gap: .4rem; }
/* 面板里的状态徽标：`.roster-chip` 的样式只写在 `.roster-row` 下面（列表行专用），
   这里补一条同样的外观，免得面板里的徽标退化成裸文字。 */
.roster-page .roster-cert-box .roster-chip {
  display: inline-flex; align-items: center;
  padding: .15rem .5rem;
  border: var(--edge-w, 2px) solid var(--edge);
  box-shadow: var(--paper-shadow-sm); border-radius: var(--r-1);
  background: var(--surface-1); color: var(--ink-dim);
  font-size: .7rem; line-height: 1.5; overflow-wrap: anywhere;
}
.roster-page .roster-cert-box .roster-chip.is-warn { background: var(--warn-soft); border-color: var(--wb-warn-a45); color: var(--warn); }
.roster-page .roster-cert-box .roster-chip.is-danger { background: var(--danger-soft); border-color: var(--wb-danger-a45); color: var(--danger-bright); }
.roster-page .roster-input-suffix { display: flex; align-items: center; gap: .4rem; }
.roster-page .roster-input-suffix .input { flex: 1 1 auto; min-width: 0; }
.roster-page .roster-suffix { flex: 0 0 auto; font-size: .76rem; font-weight: 500; color: var(--ink-dim); }
.roster-page .roster-caps { min-width: 0; margin: 0; padding: 0; border: 0; display: flex; flex-direction: column; gap: .35rem; }
.roster-page .roster-purchase { min-width: 0; margin: 0; padding: .55rem .7rem; border: var(--edge-w, 2px) solid var(--edge); border-radius: .5rem; background: var(--surface-2); display: flex; flex-direction: column; gap: .3rem; }
.roster-page .roster-purchase-title { padding: 0; font-size: .76rem; font-weight: 600; color: var(--ink-faint); }
.roster-page .hy-person-fields .roster-purchase-check { flex-direction: row; align-items: center; gap: .5rem; min-height: 44px; font-size: .8rem; color: var(--ink); cursor: pointer; }
.roster-page .roster-purchase-check .luyun-checkbox { flex: 0 0 auto; margin: 0; }
.roster-page .roster-purchase-check .luyun-checkbox:disabled { cursor: not-allowed; }
.roster-page .roster-purchase-note { margin: 0; color: var(--ink-faint); font-size: .72rem; font-weight: 500; line-height: 1.45; }
.roster-page .roster-caps-title { padding: 0; font-size: .76rem; font-weight: 600; color: var(--ink-faint); }
.roster-page .roster-caps-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(8rem, 1fr)); gap: .15rem .7rem; max-width: 44rem; }
.roster-page .hy-person-fields .roster-cap {
  display: flex; flex-direction: row; align-items: center; gap: .4rem;
  min-height: 34px; font-weight: 600; color: var(--ink); cursor: pointer;
}
.roster-page .roster-cap .luyun-checkbox { flex: 0 0 auto; margin: 0; }
.roster-page .roster-cap span { min-width: 0; }
/* 管理权限开关：滑轨 + 圆点。自绘 checkbox 透明铺满整条 —— 键盘、读屏、触控都还靠它，
   44px 的触控下限也由它撑着（designGuard 只拦 min-height < 44 的控件）。 */
.roster-page .roster-cap-toggle { position: relative; display: inline-flex; align-items: center; gap: .6rem; min-height: 44px; padding: .3rem .8rem .3rem .4rem; border: var(--edge-w, 2px) solid var(--edge); border-radius: .5rem; background: var(--surface-2); }
.roster-page .roster-cap-toggle-input { position: absolute; inset: 0; width: 100%; height: 100%; margin: 0; opacity: 0; cursor: pointer; }
.roster-page .roster-cap-toggle-input:disabled { cursor: not-allowed; }
/* 滑轨与文字不接点击：整条都交给那层透明 input，鼠标、自动化、读屏走同一条路。 */
.roster-page .roster-cap-toggle-track,
.roster-page .roster-cap-toggle-text { pointer-events: none; }
.roster-page .roster-cap-toggle-track { position: relative; flex: 0 0 auto; width: 42px; height: 24px; border-radius: 999px; background: var(--line-strong); transition: background .16s ease; }
.roster-page .roster-cap-toggle-track::after { content: ''; position: absolute; top: 3px; left: 3px; width: 18px; height: 18px; border-radius: 50%; background: var(--action-ink); box-shadow: 0 1px 2px var(--wb-ink-a45); transition: transform .16s ease; }
.roster-page .roster-cap-toggle.is-on .roster-cap-toggle-track { background: var(--action); }
.roster-page .roster-cap-toggle.is-on .roster-cap-toggle-track::after { transform: translateX(18px); }
.roster-page .roster-cap-toggle-input:focus-visible ~ .roster-cap-toggle-track { outline: 2px solid var(--action); outline-offset: 2px; }
.roster-page .roster-cap-toggle-text { font-weight: 600; }
.roster-page .roster-cap .luyun-checkbox:disabled { cursor: not-allowed; }
.roster-page .roster-cap:has(.luyun-checkbox:disabled) { cursor: not-allowed; color: var(--ink-faint); }

@keyframes roster-slide {
  from { transform: translateX(16px); opacity: .6; }
  to { transform: translateX(0); opacity: 1; }
}

/* 桌面（>720px） */
@media (min-width: 721px) {
  .roster-page .roster-search { width: 15rem; }
}

/* 手机（≤720px）：工具栏竖排、行两行、抽屉全屏、触控 ≥44 */
@media (max-width: 720px) {
  .roster-page .roster-tools { flex-direction: column; align-items: stretch; width: 100%; }
  .roster-page .roster-search { width: 100%; }
  .roster-page .roster-search-clear { width: 44px; min-height: 44px; }
  .roster-page .roster-seg { display: grid; grid-template-columns: repeat(3, 1fr); padding: .2rem; }
  .roster-page .roster-seg-item { min-height: 44px; padding: 0 .4rem; }
  .roster-page .roster-tools-actions { display: grid; grid-template-columns: 1fr 1fr; }
  .roster-page .roster-tools-actions .btn { min-height: 44px; }
  .roster-page .roster-head.card h1 { font-size: 22px; }
  .roster-page .roster-pills { gap: 6px; }

  .roster-page button.roster-row {
    grid-template-columns: minmax(0, 1fr) auto;
    align-items: start;
    gap: .45rem .6rem;
    min-height: 64px;
    padding: .85rem .9rem;
  }
  .roster-page button.roster-row .roster-person-copy { grid-column: 1; }
  .roster-page button.roster-row .roster-row-meta { grid-column: 1 / -1; justify-content: flex-start; flex-wrap: wrap; overflow: visible; }
  .roster-page button.roster-row .roster-row-tail { grid-column: 2; grid-row: 1; }

  .roster-page .roster-drawer { width: 100vw; border-left: 0; }
  .roster-page .roster-drawer-body,
  .roster-page .roster-drawer-foot {
    padding-left: max(1rem, env(safe-area-inset-left));
    padding-right: max(1rem, env(safe-area-inset-right));
  }
  .roster-page .roster-readonly { min-height: 44px; }
  .roster-page .hy-person-fields .roster-cap { min-height: 44px; }
  .roster-page .roster-foot-actions { display: grid; grid-template-columns: 1fr 1fr; gap: .5rem; width: 100%; }
  .roster-page .roster-foot-actions .btn { width: 100%; min-height: 44px; }
  .roster-page .roster-foot-actions .roster-danger { grid-column: 1 / -1; grid-row: 2; }
  .roster-page .roster-foot-actions .roster-save { grid-column: 1; grid-row: 1; }
  .roster-page .roster-foot-actions .roster-primary { grid-column: 2; grid-row: 1; }
}
.roster-page :deep(.btn) { min-height: 44px !important; border-radius: var(--r-1); }
</style>
