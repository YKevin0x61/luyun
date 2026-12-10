<script setup>
import { computed, getCurrentInstance, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import {
  useWecomPush, WECOM_PUSH_API_VERSION, MATRIX_CHANNEL_LIMIT, scheduledTopics,
  unschedulableTopics, topicTriggerLabel, jobTodayStateLabel,
  jobMissedLabel, jobLastSentLabel,
  channelDeleteConfirmText, channelGroupNames, channelTopicNames, formatSentAt,
  canSendNow, sendNowConfirmText, sendNowTargetNames, testChannelConfirmText,
  DELIVERY_STATUS_OPTIONS,
  deliveryStatusLabel, deliveryErrorSummary, formatDeliveryTime,
  deliveryTriggerLabel, deliveryTaskLabel,
  matrixCellState, topicSubscribedChannelIds,
  matrixGroups, groupMemberIds, groupCellState, topicChannelViaGroup,
  channelGroupSources, channelGroupSubscriptionText,
  auditActionLabel,
  auditObjectLabel, auditVisibleFields, auditChangeText,
} from '../composables/useWecomPush'
import SvgIcon from '../components/SvgIcon.vue'
import PushParamsForm from '../components/wecom/PushParamsForm.vue'
import LuyunCheckbox from '../components/ui/LuyunCheckbox.vue'
import LuyunSelect from '../components/ui/LuyunSelect.vue'
import LuyunTimePicker from '../components/ui/LuyunTimePicker.vue'
import LuyunDatePicker from '../components/ui/LuyunDatePicker.vue'

// 页内 tab：**路径不变**（页面清单契约保持绿），只把当前 tab 记进 URL 的 `?tab=`（票 02）。
//「变更历史」是票 11 的第五个 tab。
const TABS = [
  { id: 'channels', name: '渠道' },
  { id: 'subscriptions', name: '订阅' },
  { id: 'jobs', name: '定时任务' },
  { id: 'logs', name: '发送记录' },
  { id: 'audit', name: '变更历史' },
]

const {
  meta, channels, topics, groups, jobs, matrix, deliveries, audit, selectedJobId,
  previewContent, previewImage, previewMeta, previewStaleReason, loading, error, errorDetail,
  activeTab, channelForm,
  channelGroupForm, multiSelect, contractWarning, zeroSubscriptionTip, viewMode,
  zeroTopicIds,
  resetChannelForm, resetChannelGroupForm, resetJobForm, jobForm,
  // `loadAll` 不再直接调：首屏与「重试」都走 `reloadAll`（它还负责把发送记录一页带上）。
  reloadAll, loadSubscriptions, loadJobs, loadDeliveries, fetchDeliveryRows,
  applyDeliveryFilters, loadChannels, loadAuditLog, applyAuditFilters,
  editChannel, saveChannel, deleteChannel, toggleChannelEnabled, testChannel,
  editChannelGroup, saveChannelGroup, deleteChannelGroup,
  addGroupMember, removeGroupMember,
  toggleSubscription, pickMultiSelectTopic, saveMultiSelectTopic, subscribedChannelIds,
  editJob, pickJobTopic, applyJobPreset, saveJob, deleteJob, previewSelectedJob,
  sendSelectedJob,
} = useWecomPush()

// ── 页内 tab 的落点与 URL（票 02）────────────────────────────────────────────
// 只动 query：路径仍是 `/wecom-push`，`pageRoutes.json` / `main.py` / 反代一个字不用碰。
// 刷新、分享、从浏览器历史回来都还停在同一个 tab。
//
// 这里**不用** `useRoute()` / `useRouter()`：这一页的视图测试大多不装 router，缺注入时
// vue-router 会为每个用例打一条 injection 警告 —— 几十个文件的输出全被它淹了。改成从
// `appContext` 取（装了才有），没装时 tab 照常切、只是读写不到 URL：生产环境这一页一定
// 在 SPA 里，而单测里退回 window.location 反而会让同一文件里的用例互相污染（jsdom 共用
// 一个 window，前一个用例写进去的 `?tab=` 会变成后一个用例的深链）。
const router = (() => {
  const instance = getCurrentInstance()
  const injected = instance && instance.appContext.config.globalProperties.$router
  return injected && typeof injected.replace === 'function' ? injected : null
})()
const VALID_TABS = new Set(TABS.map((tab) => tab.id))
// 用户已经自己点过 tab：首屏数据回来后不要再拿默认落点覆盖他的选择。
let userPickedTab = false

/** 当前路由的 query（没装 router 就没有，当空对象）。 */
function currentQuery() {
  return (router && router.currentRoute.value.query) || {}
}

/** 把 tab 写进 URL（只动 query 里的 `tab`，路径与其它 query 不动）。 */
function writeTabQuery(tabId) {
  if (!router || String(currentQuery().tab || '') === tabId) return
  // `replace` 而不是 `push`：切五个 tab 不该留下五条历史。
  // 导航被拒（重复导航 / 组件已卸载）不影响页面已经切过去，但要留一条痕：
  // 静默吞掉的话，「点了 tab 但地址栏没变」这种问题在控制台里查不到任何线索。
  router.replace({ query: { ...currentQuery(), tab: tabId } })
    .catch((err) => console.warn('[wecom-push] tab 没写进地址栏:', tabId, err))
}

/** URL 里写得明明白白要哪个 tab 就用哪个；没写 / 名字不认识都当没写。 */
function tabFromQuery() {
  const raw = currentQuery().tab
  const name = Array.isArray(raw) ? raw[0] : raw
  return VALID_TABS.has(String(name || '')) ? String(name) : ''
}

/**
 * 默认落点随状态走（票 02）。原来固定落在「渠道」——那是几个月才配一次的事，而店长每天
 * 打开这一页想知道的是「今天的推送发出去没有」。三档按打开这一页要做的事排：
 *   一个渠道都没有 → 新装引导，先建渠道；
 *   有渠道、没任务   → 去建任务；
 *   常规环境         → 发送记录。
 */
function defaultTabForState() {
  if (!channels.value.length) return 'channels'
  if (!jobs.value.length) return 'jobs'
  return 'logs'
}

// 深链先落地：数据还没回来时就已经停在请求的 tab 上，不会先闪一下别的 tab。
if (tabFromQuery()) activeTab.value = tabFromQuery()

const toastMsg = ref('')
const toastType = ref('info')

function flash(msg, type = 'info') {
  toastMsg.value = msg
  toastType.value = type
  setTimeout(() => { if (toastMsg.value === msg) toastMsg.value = '' }, 3000)
}

/**
 * 渠道 / 群组两块数据的加载态（UI 走查 U4）。
 *
 * `loading` 一为真就说明首屏数据还没回来：这时**不能**渲染「0 个 / 暂无渠道」那种空态文案
 * —— 那是"确实没有"，与"还没拿到"是两件事，店长按前者就会去新建一个已经存在的渠道。
 * 判据带上 `!length`：重试时已经有旧数据在屏幕上，这时再闪骨架反而更乱。
 */
const channelsLoading = computed(() => loading.value && !channels.value.length)
const groupsLoading = computed(() => loading.value && !groups.value.length)

/**
 * 页头右上角的三块数：这一页现在是什么状态，不用切 tab 也看得见。
 *
 * 首屏还没回来时写「—」而不是 0 —— 「0 个渠道」是"确实没有"，会让人去新建一个
 * 已经存在的渠道（与 U4 的空态口径一致）。数字本身点得动，直接去对应的 tab。
 */
const heroStats = computed(() => [
  {
    id: 'channels',
    label: '启用渠道',
    value: channelsLoading.value ? '—' : channels.value.filter((item) => item.enabled).length,
    unit: '个',
    hint: channelsLoading.value ? '加载中' : `共 ${channels.value.length} 个`,
  },
  {
    id: 'jobs',
    label: '运行任务',
    value: channelsLoading.value ? '—' : jobs.value.filter((item) => item.enabled && !item.one_off_finished).length,
    unit: '条',
    hint: `共 ${jobs.value.length} 条 · 含一次性`,
  },
  {
    id: 'logs',
    label: '发送记录',
    value: loading.value && !deliveries.rows.length ? '—' : deliveries.total,
    unit: '条',
    hint: '最近入库的记录',
  },
])

/** 页顶错误条上的「重试」：三份首屏数据 + 发送记录一起重拉（口径在 composable 里）。 */
async function handleRetryLoad() {
  await reloadAll()
}

// 发送记录（票 07）：筛选控件是**本地草稿**，点「筛选」才写回 composable 并回第一页。
// 每次选择都立刻请求的话，店长调三个下拉就要看三次中途结果。
const deliveryFilterForm = ref({
  topicId: deliveries.filters.topicId,
  channelId: deliveries.filters.channelId,
  status: deliveries.filters.status,
})
// 内容类型下拉来自 `/meta` 的注册表（ADR 0097）：加一类内容只改后端，页面不写死。
// 用注册表而不是「记录里出现过的类型」：某一类还没发过也要能选中它（那正是要查的场景）。
const deliveryTopicOptions = computed(() => meta.value.topics || [])
// 一次筛选都没设：空表时说「暂无发送记录」，否则说「没有符合条件的记录」。
const deliveryFiltered = computed(() => Boolean(
  deliveries.filters.topicId || deliveries.filters.channelId || deliveries.filters.status,
))
const deliveryStatusOptions = DELIVERY_STATUS_OPTIONS
const deliveryTopicChoices = computed(() => [
  { value: '', label: '全部内容类型' },
  ...deliveryTopicOptions.value.map((item) => ({ value: item.id, label: item.name })),
])
const deliveryChannelChoices = computed(() => [
  { value: '', label: '全部渠道' },
  ...channels.value.map((item) => ({ value: item.id, label: item.name + (item.enabled ? '' : '（停用）') })),
])
const deliveryStatusChoices = computed(() => [
  { value: '', label: '全部状态' },
  ...deliveryStatusOptions.map((item) => ({ value: item.id, label: item.name })),
])

// 变更历史（票 11）：筛选控件同样是**本地草稿**，点「筛选」才写回 composable 并回第一页。
const auditFilterForm = ref({ objectType: audit.filters.objectType })
const auditObjectTypeChoices = computed(() => [
  { value: '', label: '全部对象类型' },
  ...audit.objectTypes.map((item) => ({ value: item.id, label: item.name })),
])
// 一次筛选都没设：空表时说「暂无变更记录」，否则说「没有符合条件的记录」。
const auditFiltered = computed(() => Boolean(audit.filters.objectType))

async function handleApplyAuditFilters() {
  try {
    await applyAuditFilters(auditFilterForm.value)
  } catch (e) { flash(e.message, 'error') }
}
async function handleAuditPage(page) {
  try {
    await loadAuditLog({ page })
  } catch (e) { flash(e.message, 'error') }
}
function handleRefreshAudit() {
  loadAuditLog().catch((e) => flash(e.message, 'error'))
}

/**
 * 切页内 tab。
 *
 * 「变更历史」**按需加载**（与发送记录在挂载时另拉一页同一个道理，只是更懒）：它长期
 * 保留、条数只会涨，而大多数时候店长是来看渠道 / 订阅的 —— 每次打开这一页都顺手拉一页
 * 历史没有意义。切过去的那一刻拉一次，之后靠「刷新」与翻页。
 */
function handleSwitchTab(tabId) {
  if (!VALID_TABS.has(tabId)) return
  userPickedTab = true
  activeTab.value = tabId
  // tab 进 URL（票 02）：`?tab=logs` 能直达，刷新不丢。
  writeTabQuery(tabId)
  if (tabId === 'audit') handleRefreshAudit()
}

/**
 * 一行记录里「变更内容」那几行的文本。
 *
 * 逐字段算差异，页面只负责渲染「改前 → 改后」（口径在 composable 的 `auditFieldChanges`
 * 里，与后端 `changed_fields` 同一份）：一次保存动了名字又动了启停时，两行都要看得见。
 * 行内 id 与已用名字表达过的外键由 `auditVisibleFields` 挡掉（记录里还在，只是不显示）。
 */
function auditChanges(row) {
  return auditVisibleFields(row).map(([field, change]) => auditChangeText(field, change))
}

async function handleApplyDeliveryFilters() {
  try {
    await applyDeliveryFilters(deliveryFilterForm.value)
  } catch (e) { flash(e.message, 'error') }
}
async function handleDeliveryPage(page) {
  try {
    await loadDeliveries({ page })
  } catch (e) { flash(e.message, 'error') }
}
function handleRefreshDeliveries() {
  loadDeliveries().catch((e) => flash(e.message, 'error'))
  // 渠道名是服务端配在记录里的：新建渠道后刷新记录顺带把渠道列表拉一遍，
  // 下拉里立刻能按新渠道筛（不然要整页刷新才看得到）。
  loadChannels().catch(() => {})
}

/**
 * 「去这条任务」（票 03）：某一封投递失败了，店长真正要处理的是**那条任务**（它下一次
 * 还会按同一个时间发）。带着 `schedule_id` 切到「定时任务」并打开它。
 *
 * 任务已经删掉时如实说，不要静默跳到一个空表单 —— 那看起来像「任务还在、只是没铺上参数」。
 */
function handleDeliveryTask(item) {
  const raw = item && item.schedule_id
  const jobId = raw === 0 || raw ? Number(raw) : 0
  if (!jobId) {
    flash('这条记录没有关联的定时任务（事件触发或历史记录）')
    return
  }
  const job = jobs.value.find((row) => Number(row.id) === jobId)
  if (!job) {
    flash(`任务 #${jobId} 已被删除，这条记录只剩历史`)
    return
  }
  handleSwitchTab('jobs')
  editJob(job)
}

const isEditingChannel = computed(() => !!channelForm.id)
const isEditingGroup = computed(() => !!channelGroupForm.id)
const selectedJob = computed(() => jobs.value.find((j) => j.id === selectedJobId.value))
// 定时任务的内容类型下拉：只列**支持定时触发**的（来自 /meta 的注册表，票 08）。
// 参数区跟着选中的这一类走 —— 字段名、标签、下拉选项全部由它的 schema + uischema 给。
const jobTopics = computed(() => scheduledTopics(meta.value))
// 票 07：不能建任务的那几类（只有事件触发）单独成组列在下拉里 —— 原来它们静默消失，
// 店长看不到「验收照片」就以为这类内容压根不会发。名单同样只来自 `/meta` 的 triggers。
const jobAutoTopics = computed(() => unschedulableTopics(meta.value))
const jobTopicChoices = computed(() => [
  { value: '', label: '请选择内容类型' },
  ...jobTopics.value.map((topic) => ({ value: topic.id, label: topic.name })),
  ...jobAutoTopics.value.map((topic) => ({
    value: topic.id,
    label: '自动触发（不能建任务） · ' + topic.name,
    disabled: true,
  })),
])
const selectedJobTopic = computed(
  () => jobTopics.value.find((topic) => topic.id === jobForm.topic_id) || null,
)
// 预览为空时「立即发送」不可点：这时页面没有任何可核对的内容，一点却会真的外发
// （后端 send-now 自己现算正文），是全页最容易误触的一条。
const sendReady = computed(() => canSendNow({
  job: selectedJob.value,
  content: previewContent.value,
  // 图片类内容（下周排班表）没有文字正文，预览只给了 data URL：不放行这一项，
  // 「立即发送」会在预览明明显示了图的情况下一直是灰的。
  hasImage: Boolean(previewImage.value),
}))
// 预览里图与字各自独立（v7 起两样可以同时有）：字节上限也不一样 —— 图 2MB、文字 2048。
const previewHasImage = computed(() => Boolean(previewMeta.value.hasImage && previewImage.value))
const previewHasText = computed(() => Boolean(previewMeta.value.hasText && previewContent.value))

/** 字节数给人看：图片动辄几十万字节，按 B / KB / MB 报比一长串数字好读。 */
function formatBytes(bytes) {
  const value = Number(bytes) || 0
  if (value >= 1024 * 1024) return `${(value / 1024 / 1024).toFixed(2)} MB`
  if (value >= 1024) return `${(value / 1024).toFixed(1)} KB`
  return `${value} B`
}
// 这次会发给哪些群（U7）：名字从订阅矩阵里取，判据在 composable（名字数与
// `target_count` 对不上时给空数组，确认框退回只说数量）。
const sendTargetNames = computed(() => sendNowTargetNames({
  job: selectedJob.value,
  matrix: matrix.value,
}))
// 订阅视图：渠道超过阈值就切「先选内容、再勾群」的多选列表（窄屏可点）
const isMultiSelectView = computed(() => viewMode.value === 'multi-select')
const matrixRows = computed(() => matrix.value.topics || [])
const matrixColumns = computed(() => matrix.value.channels || [])
// 群组整体订阅的那些行（票 08）：行 = 群组、列 = 内容类型。
const matrixGroupRows = computed(() => matrixGroups(matrix.value))
// 某个内容类型当前勾了哪些渠道：判据在 composable 里（`subscribedChannelIds` →
// `topicActiveChannelIds`），矩阵与多选列表共用同一份 —— 徽章「N 个渠道」数的就是它。
const subscriptionIds = computed(() => {
  const map = {}
  for (const row of matrixRows.value) {
    map[row.id] = subscribedChannelIds(row.id)
  }
  return map
})

// 多选形态里「现在选中的那一类内容」：停用渠道的格子在多选列表里也要判订阅状态（票 04）。
const pickedTopicRow = computed(
  () => matrixRows.value.find((row) => row.id === multiSelect.topicId) || null,
)

function topicSubscribed(topicId, channelId) {
  return (subscriptionIds.value[topicId] || []).includes(Number(channelId))
}
function topicHasPhotos(row) {
  return !!row.contains_employee_photos
}

// 矩阵加载态（U4）：与渠道 / 群组同一套判据，理由见上面 channelsLoading 的注释。
const subscriptionsLoading = computed(() => loading.value && !matrixRows.value.length)

/**
 * 矩阵格子的可访问名（U3）。
 *
 * 每一格原来只有一个 16×16 的勾选框、`<td>` 自己不可点，读屏读到的也只是「复选框」——
 * 既不知道是哪一类内容、也不知道发给哪个群。名字就说这两件事，勾选态由 `aria-checked` 给。
 */
function matrixCellLabel(row, channel) {
  return `${row.name} 发给 ${channel.name}`
}
function matrixCellId(row, channel) {
  return `wp-matrix-${row.id}-${channel.id}`
}
/**
 * 点矩阵格子（U3）：整格都是热区。
 *
 * 勾选框自己那一路（指针点在框上、或键盘 Space/Enter 触发原生 click）会由 CheckboxRoot
 * 处理并抛出 `update:model-value`，事件再冒泡到这里 —— 不按 target 挡掉的话一次点击会切
 * 两下（勾上又取消），所以这里只接管"点在格子空白处"的那些点击。
 */
function handleMatrixCellClick(row, channel, event) {
  if (event.target && event.target.closest && event.target.closest('.luyun-checkbox')) return
  // 票 04：渠道停用时格子是只读的 —— 点了不可能是「勾上又弹回去」，要说清楚为什么。
  if (!channel.enabled) {
    flashDisabledChannelSubscription(row, channel)
    return
  }
  // 票 08：仅经群组订的那一格同样只读 —— 直接取消勾选写的是「渠道这一条停用」，
  // 群组仍然覆盖它，重载之后还是勾着（死交互）。要说清楚去哪儿取消。
  if (topicChannelViaGroup(row, channel.id)) {
    flashViaGroupSubscription(row, channel)
    return
  }
  handleToggleSubscription(row, channel)
}

/** 群组行的格子标签 / id（票 08）：读屏要能听出「哪个群组、订的哪类内容」。 */
function groupCellLabel(row, group) {
  return `${group.name || group.id} 整体订阅 ${row.name}`
}
function groupCellId(row, group) {
  return `wp-group-matrix-${row.id}-${group.id}`
}

/** 点群组格子（票 08）：整格都是热区，理由同 `handleMatrixCellClick`（U3）。 */
function handleGroupCellClick(row, group, event) {
  if (event.target && event.target.closest && event.target.closest('.luyun-checkbox')) return
  if (!group.enabled) {
    flashDisabledGroupSubscription(row, group)
    return
  }
  handleToggleGroupSubscription(row, group)
}

/** 群组停用的格子被点：订阅还在不在、去哪儿启用（与停用渠道同一套说法）。 */
function flashDisabledGroupSubscription(row, group) {
  const kept = groupCellState(row, group) === 'group-disabled-subscribed'
  flash(kept
    ? `群组「${group.name || group.id}」已停用：整组的订阅还留着，到「渠道」tab 启用这个群组后就会恢复投递`
    : `群组「${group.name || group.id}」已停用：启用后才能整组订阅`)
}

/** 「经群组订阅」的格子被点：说清楚这条订阅是哪来的、去哪儿取消（票 08）。 */
function flashViaGroupSubscription(row, channel) {
  const names = channelGroupSources(row, channel.id, matrixGroupRows.value)
    .map((group) => `「${group.name || group.id}」`)
  flash(`「${channel.name}」收「${row.name}」的这条订阅来自群组 ${names.join('、') || '（未知）'} `
    + '的整体订阅：在下面「群组整体订阅」里取消那一格，或去群组里移除这个渠道')
}

/**
 * 勾 / 取消「整组订阅」（票 08）：一次写一行 `target_group_id`，展开成哪些渠道由后端
 * 求解（`resolve_targets` 已做并集去重 —— 同一渠道被直接订阅与群组订阅同时命中只投一次）。
 *
 * 半选（`partial`）时点一下等于「补齐整组」：向 enabled=true 走，与全未勾时同一个方向。
 *
 * `direct-covered`（组里每个渠道都被单独订了、但没有群组订阅行）**不写库**：那一格画成勾
 * 只是因为「事实上全订了」，并不存在可以取消的群组订阅行；照 `partial` 那条路走会凭空写
 * 一行 `enabled:false` 的死订阅。改为说清楚这些订阅的来处。
 */
async function handleToggleGroupSubscription(row, group) {
  const state = groupCellState(row, group)
  if (state === 'group-disabled' || state === 'group-disabled-subscribed') {
    flashDisabledGroupSubscription(row, group)
    return
  }
  if (state === 'direct-covered') {
    flash(`「${row.name}」在这组里的渠道都是各渠道单独订的（不是群组订阅）：`
      + '要取消请到上面矩阵里对应的渠道格，或把这个渠道移出群组')
    return
  }
  const enabled = state !== 'subscribed'
  try {
    await toggleSubscription({ topicId: row.id, groupId: group.id, enabled })
    flash(enabled
      ? `已把「${row.name}」整组订阅给「${group.name || group.id}」`
      : `已取消群组「${group.name || group.id}」对「${row.name}」的整组订阅`, 'success')
  } catch (e) { flash(e.message, 'error') }
}

/** 多选列表里点只读的那一行（停用渠道 / 经群组订阅）：给去处，不静默。 */
function handleMultiSelectRowClick(channel) {
  if (!channel.enabled) flashDisabledChannelSubscription(pickedTopicRow.value, channel)
  else if (topicChannelViaGroup(pickedTopicRow.value, channel.id)) {
    flashViaGroupSubscription(pickedTopicRow.value, channel)
  }
}

/** 「含群组订阅」徽章点开（票 08）：列出是哪个群组带来的哪几类订阅。 */
function handleChannelGroupBadge(channel) {
  const text = channelGroupSubscriptionText(channel, matrix.value)
  flash(text || `渠道「${channel.name}」没有经群组带来的订阅`)
}

/**
 * 停用渠道的格子被点：说明订阅还在不在、去哪儿启用（票 04）。
 *
 * 后端对「勾选停用渠道」没有任何兜底提示 —— 勾了只是把订阅写成启用，重载后仍未勾，
 * 所以这一格必须自己给出答案，不能静默。
 */
function flashDisabledChannelSubscription(row, channel) {
  const kept = topicSubscribedChannelIds(row).includes(Number(channel.id))
  flash(kept
    ? `渠道「${channel.name}」已停用：这条订阅还留着，到「渠道」tab 启用后就会恢复投递`
    : `渠道「${channel.name}」已停用：启用后才能勾选这条订阅`)
}

async function handleSaveChannel() {
  try {
    await saveChannel()
    flash('渠道已保存', 'success')
  } catch (e) { flash(e.message, 'error') }
}
async function handleDeleteChannel(item) {
  if (!window.confirm(channelDeleteConfirmText(item))) return
  try {
    const data = await deleteChannel(item.id)
    flash(data.message || '渠道已删除', 'success')
  } catch (e) { flash(e.message, 'error') }
}
async function handleToggleChannel(item) {
  try {
    await toggleChannelEnabled(item)
    flash(item.enabled ? `已停用「${item.name}」` : `已启用「${item.name}」`, 'success')
  } catch (e) { flash(e.message, 'error') }
}
async function handleTestChannel(item) {
  // 一点就真外发（旧清单 A29 真发进过门店群）：确认框是唯一一道闸门，文案点名目标群。
  if (!window.confirm(testChannelConfirmText(item))) return
  try {
    const result = await testChannel(item.id)
    flash(result.success ? '测试消息已发送' : `测试失败：${result.error || result.response_text}`, result.success ? 'success' : 'error')
  } catch (e) { flash(e.message, 'error') }
}
async function handleSaveChannelGroup() {
  try {
    await saveChannelGroup()
    flash('群组已保存', 'success')
  } catch (e) { flash(e.message, 'error') }
}
async function handleDeleteChannelGroup(item) {
  if (!window.confirm(`确定删除群组「${item.name}」？成员与指向它的订阅会一起取消。`)) return
  try {
    await deleteChannelGroup(item.id)
    flash('群组已删除', 'success')
  } catch (e) { flash(e.message, 'error') }
}
async function handleToggleMember(group, channelId) {
  const isMember = (group.member_channel_ids || []).map(Number).includes(Number(channelId))
  try {
    if (isMember) await removeGroupMember({ groupId: group.id, channelId })
    else await addGroupMember({ groupId: group.id, channelId })
    await loadChannels()
  } catch (e) { flash(e.message, 'error') }
}

/**
 * 群组卡的成员列表（UI 走查 U15）。
 *
 * 原来把**全部渠道**平铺成勾选行：3 个群组 × 10 个渠道 = 30 行，1440 下整页 2588px
 * ——"这个群有哪些渠道"要一行行读，而它正是这一页要看的东西。现在默认只列**已勾选的**，
 * 其余折进「展开全部 N 个渠道」：成员一眼可见，要加人时再展开。
 *
 * 展开状态只存在页面上（不发给后端）：它描述的是"我正在改哪个群组"，与订阅本身无关。
 */
const expandedGroupIds = ref([])
function isGroupExpanded(groupId) {
  return expandedGroupIds.value.includes(groupId)
}
function toggleGroupExpand(groupId) {
  expandedGroupIds.value = isGroupExpanded(groupId)
    ? expandedGroupIds.value.filter((id) => id !== groupId)
    : [...expandedGroupIds.value, groupId]
}
function groupMemberChannels(group) {
  if (isGroupExpanded(group.id)) return channels.value
  const memberIds = (group.member_channel_ids || []).map(Number)
  return channels.value.filter((channel) => memberIds.includes(Number(channel.id)))
}
async function handleToggleSubscription(row, channel) {
  try {
    await toggleSubscription({
      topicId: row.id,
      channelId: channel.id,
      enabled: !topicSubscribed(row.id, channel.id),
    })
  } catch (e) { flash(e.message, 'error') }
}
function handlePickTopic(topicId) {
  pickMultiSelectTopic(topicId)
}
async function handleSaveMultiSelect() {
  try {
    const result = await saveMultiSelectTopic()
    // 没有差异时**不能**报「已保存」：一个请求都没发，那句提示是假的（D1）。
    if (!result || !result.changed) {
      flash('没有改动，无需保存 —— 勾选与已保存的订阅一致', 'info')
      return
    }
    const parts = []
    if (result.added) parts.push(`新增 ${result.added} 个渠道`)
    if (result.removed) parts.push(`停用 ${result.removed} 个渠道`)
    flash(`订阅已保存（${parts.join('、')}），下一次触发即按新订阅投递`, 'success')
  } catch (e) { flash(e.message, 'error') }
}
/**
 * 保存任务后把这张卡"点"一下（UI 走查 U1）。
 *
 * 列表按 id 稳定排序（后端 `wecom_jobs_all`），所以保存不会换位；但这条 tab 上还有别的
 * 卡片与滚动，店长刚点完「保存任务」得能一眼确认**哪张卡被改了**、改成了什么。短时高亮
 * 把它标出来，`scrollIntoView` 保证它在视口里（长列表里保存的那张可能正在屏幕外）。
 *
 * 高亮是"刚发生的事"，2.4 秒后自己退掉 —— 常驻的话就变成了另一种选中态，与卡片本来
 * 就有的选中边框分不开。
 */
const flashJobId = ref(null)
/**
 * 任务卡的 DOM 引用（按 id）。用普通 Map 而不是响应式对象：函数式 ref 每次重渲染都会
 * 被调一次，写进响应式状态会自己触发下一轮渲染。
 */
const jobCards = new Map()
function setJobCardRef(id) {
  return (el) => {
    if (el) jobCards.set(id, el)
    else jobCards.delete(id)
  }
}
let flashTimer = null
function flashSavedJob(id) {
  if (!id) return
  flashJobId.value = id
  clearTimeout(flashTimer)
  flashTimer = setTimeout(() => { flashJobId.value = null }, 2400)
  nextTick(() => {
    const card = jobCards.get(id)
    // jsdom 没有 scrollIntoView；真机上滚动失败也不该影响保存这条路。
    if (card && typeof card.scrollIntoView === 'function') {
      card.scrollIntoView({ block: 'nearest', behavior: 'smooth' })
    }
  })
}
onBeforeUnmount(() => {
  clearTimeout(flashTimer)
  jobCards.clear()
  // 离开页面时停掉「本次发送」的轮询（票 05）：组件没了还留着定时器只会白发请求。
  stopSendPolling()
})

// 发送记录的「最后一次错误」：展开看完整原文（U16）。一次只展开一行 —— 一屏几十行里
// 同时摊开多条错误，反而看不出哪一行是哪一条。
const expandedDeliveryId = ref(null)
function toggleDeliveryDetail(id) {
  expandedDeliveryId.value = expandedDeliveryId.value === id ? null : id
}

async function handleSaveJob() {
  // 名称必填：点击保存这条路不经过原生表单校验（见按钮上的 `.prevent`），这里补上 ——
  // 否则能存出一条没有名字的任务。
  if (!String(jobForm.name || '').trim()) {
    flash('请填写任务名称', 'error')
    return
  }
  try {
    await saveJob()
    flashSavedJob(selectedJobId.value)
    flash('推送任务已保存', 'success')
  } catch (e) { flash(e.message, 'error') }
}
async function handleDeleteJob(id) {
  if (!window.confirm('确定删除该任务？')) return
  try {
    await deleteJob(id)
    flash('推送任务已删除', 'success')
  } catch (e) { flash(e.message, 'error') }
}
async function handlePreview() {
  try {
    await previewSelectedJob()
  } catch (e) { flash(e.message, 'error') }
}
async function handleSend() {
  // 确认框的文案必须跟着页面状态走：预览空着的时候原来的文案照样说"当前预览对应的
  // 销售报表"，用户既不知道发给谁也不知道多少字节（见 sendNowConfirmText 的注释）。
  // 收件群名（U7）从已经加载的订阅矩阵里取：确认框只说"3 个群"时，店长看不出里面
  // 有没有那个不该收的群，而这条消息发出去撤不回来。
  const text = sendNowConfirmText({
    job: selectedJob.value,
    bytes: previewMeta.value.bytes,
    content: previewContent.value,
    targetNames: sendTargetNames.value,
    kind: previewMeta.value.kind,
    // 图与字的上限不同，分开报（v7）：只看总字节数看不出是图要压还是文字要拆条。
    textBytes: previewMeta.value.textBytes,
    imageBytes: previewMeta.value.imageBytes,
    // 预览失效时确认框不能给出正文首行（票 01）：那一行属于上一条任务 / 上一版参数。
    staleReason: previewStaleReason.value,
    // v8：@所有人。只发图时后端会补一条文字来挂 @，确认框要提前说清楚。
    mentionAll: previewMeta.value.mentionAll,
    mentionText: previewMeta.value.mentionText,
  })
  if (!window.confirm(text)) return
  const job = selectedJob.value
  const topicId = String((job && job.topic_id) || '')
  // 本次是**哪条任务**发的：结果卡按它取行，比按内容类型筛更准（同一个内容类型可以
  // 挂多条任务，按类型筛会把别的任务刚发的行也算进来）。
  const jobId = Number((job && job.id) || 0) || null
  const jobName = (job && job.name) || ''
  // 发送结果留在原地（票 05）：`send-now` 只是**入队**，真正发出去由出站做（30 秒一轮）。
  // 3 秒 toast 一闪，店长还得自己去「发送记录」里翻哪几条是刚才发的 —— 所以这里落一张
  // 卡，下面按上限轮询它。
  try {
    const result = await sendSelectedJob()
    stopSendPolling()
    const ok = Boolean(result && result.success)
    sendOutcome.value = {
      jobName,
      jobId,
      topicId,
      targetCount: Number(result && result.target_count) || 0,
      error: ok ? '' : String((result && (result.error || result.response_text)) || '发送失败'),
      exhausted: false,
      rows: [],
    }
    if (ok) {
      startSendPolling()
      // 先立刻取一次，别让店长先盯着空卡等满 10 秒。
      await refreshSendOutcomeRows()
      // toast 降成辅助：真正的结果与逐条状态在「本次发送」卡上。
      flash('已加入发送队列，约半分钟内出结果（见「本次发送」）', 'success')
    } else {
      flash('发送失败，原因见「本次发送」', 'error')
    }
  } catch (e) {
    stopSendPolling()
    sendOutcome.value = {
      jobName, jobId, topicId, targetCount: 0, error: e.message || '发送失败',
      exhausted: false, rows: [],
    }
    flash(e.message, 'error')
  }
}

// ── 「本次发送」结果卡（票 05）────────────────────────────────────────────────
// 出站每 30 秒一轮，所以这里只能承诺「约半分钟内出结果」，不能写「已发送」。轮询有
// 上限（12 轮 × 10 秒 = 2 分钟）：一次投递可能因为退避重试几分钟后才落定，页面无限
// 轮询既没有意义，也会让一个开着不动的后台标签页一直发请求。
const SEND_POLL_INTERVAL_MS = 10000
const SEND_POLL_MAX_ROUNDS = 12

const sendOutcome = ref(null)
let sendPollTimer = null
let sendPollRounds = 0

/**
 * 卡上列「最近 3 条」。
 *
 * **不读 `deliveries.rows`**：那是「发送记录」tab 的当前一页，随时会被用户在那边换筛选、
 * 翻页。借它来画结果卡，就会出现「在发送记录里筛了『只看失败』→ 结果卡里待发的那行不见了」
 * 「翻到第 2 页 → 结果卡列的是上周的行」。这里只认自己按任务 id 取回来的那几行。
 */
const sendOutcomeRows = computed(() => {
  const outcome = sendOutcome.value
  return (outcome && outcome.rows) || []
})

/** 按本次任务取最新几行（票 05）。与发送记录 tab 的筛选/页码完全无关。 */
async function refreshSendOutcomeRows() {
  const outcome = sendOutcome.value
  if (!outcome) return
  try {
    const rows = await fetchDeliveryRows({
      jobId: outcome.jobId, topicId: outcome.topicId, pageSize: 3,
    })
    if (sendOutcome.value === outcome) sendOutcome.value = { ...outcome, rows }
  } catch (err) {
    // 取行失败不动卡上已有内容：下一轮再来，别把「确实入队了」这条抹掉。
    console.warn('[wecom-push] 取本次发送的投递行失败，保留上一轮:', err)
  }
}

function stopSendPolling() {
  if (sendPollTimer) {
    clearInterval(sendPollTimer)
    sendPollTimer = null
  }
}

async function pollSendOutcome() {
  // 轮询失败不动卡上的旧内容：下一次再来，别把「刚才确实入队了」这条信息抹掉。
  // 但要留痕 —— 连续几轮都失败时，卡上显示的还是「发送中」，没有日志就查不出
  // 是后端慢还是请求打不通。
  await refreshSendOutcomeRows()
  sendPollRounds += 1
  if (sendPollRounds >= SEND_POLL_MAX_ROUNDS) {
    stopSendPolling()
    if (sendOutcome.value) sendOutcome.value = { ...sendOutcome.value, exhausted: true }
  }
}

function startSendPolling() {
  stopSendPolling()
  sendPollRounds = 0
  sendPollTimer = setInterval(() => { pollSendOutcome() }, SEND_POLL_INTERVAL_MS)
}

/** 「查看全部 →」：落到**已经按这条任务的内容类型筛过**的发送记录，而不是全表。 */
async function handleViewSendResults() {
  stopSendPolling()
  const topicId = (sendOutcome.value && sendOutcome.value.topicId) || ''
  deliveryFilterForm.value = { topicId, channelId: '', status: '' }
  handleSwitchTab('logs')
  try {
    await applyDeliveryFilters(deliveryFilterForm.value)
  } catch (e) { flash(e.message, 'error') }
}
async function copyPreview() {
  if (!previewContent.value) return
  await navigator.clipboard.writeText(previewContent.value)
  flash('预览内容已复制', 'success')
}
function handlePickJobTopic(topicId) {
  // 换内容类型就是换一整套参数：直接按新类型的 schema 默认值铺满参数区，
  // 推送时间也回到这一类内容的默认（周排班是「每周日 13:00」）。
  pickJobTopic(topicId)
}

// 推送时间（v6）：一条任务可以有好几个触发点。上限与后端 SCHEDULE_SLOT_LIMIT 一致，
// 前端先拦住能少一趟 400；后端仍然会校验（另有 422 的静态上限）。
const SLOT_LIMIT = 12
const WEEKDAY_LABELS = ['周一', '周二', '周三', '周四', '周五', '周六', '周日']
/** 「哪天」这一格选的是「指定日期」时用的哨兵值（与 weekday 的 0-6 / 空串分开）。 */
const DATE_SLOT = 'date'
const weekdaySlotChoices = [
  { value: '', label: '每天' },
  ...WEEKDAY_LABELS.map((label, day) => ({ value: day, label })),
  // v7：指定日期 = 一次性，发完这一条任务就自动停用。
  { value: DATE_SLOT, label: '指定日期' },
]

/** 本地日历日（yyyy-MM-dd）：与后端「消息真正发出的那个日历日」同一把尺子，不做时区换算。 */
function localDateIso(offsetDays = 0) {
  const day = new Date()
  day.setDate(day.getDate() + offsetDays)
  const pad = (value) => String(value).padStart(2, '0')
  return `${day.getFullYear()}-${pad(day.getMonth() + 1)}-${pad(day.getDate())}`
}
/** 日期选择器最早只能选今天：选昨天等于永远不发。 */
const slotMinDate = computed(() => localDateIso(0))

/** 这一行现在是哪种「哪天」：有日期就是指定日期，否则是星期几（空串 = 每天）。 */
function slotMode(slot) {
  if (slot && slot.date) return DATE_SLOT
  return slot && slot.weekday !== null && slot.weekday !== undefined ? slot.weekday : ''
}

/**
 * 换「哪天」的形态。
 *
 * 日期与星期是互斥的两套口径（后端也这么判）：切到「指定日期」时把 weekday 清空、
 * 给一个明天做起点（今天多半已经过了要发的钟点，选今天等于建一条不会发的任务）；
 * 切回星期时把 date 清掉 —— 留着 date 会让下拉显示「每天」而实际按旧日期发。
 */
function setSlotMode(slot, value) {
  if (value === DATE_SLOT) {
    slot.date = slot.date || localDateIso(1)
    slot.weekday = null
    return
  }
  slot.date = ''
  slot.weekday = value === '' ? null : Number(value)
}
function addJobSlot() {
  if (jobForm.slots.length >= SLOT_LIMIT) return
  const last = jobForm.slots[jobForm.slots.length - 1]
  // 新行沿用上一行的时刻：多数人多半只想再加一个别的钟点，先给个能改的起点。
  // 「哪天」不沿用（尤其是指定日期 —— 两个一次性点撞在同一天基本不是想要的），
  // 默认回到「每天」，要指定日期再自己选。
  jobForm.slots.push({ weekday: null, date: '', time: last ? last.time : '' })
}
function removeJobSlot(index) {
  // 至少留一行：全删光后表单会变成「没有推送时间」，保存只能报错。
  if (jobForm.slots.length <= 1) return
  jobForm.slots.splice(index, 1)
}
function handleApplyPreset(topicId) {
  try {
    applyJobPreset(topicId)
    flash('已新建一条草稿：这一类的默认参数已填好，改完名称与时间后保存', 'success')
  } catch (e) { flash(e.message, 'error') }
}

onMounted(async () => {
  // 首屏三份数据（meta / 渠道 / 任务）+ 发送记录一页一起拉；失败的落点与「重试」按钮
  // 走同一条路（composable 的 reloadAll），页面只管展示 `error` / `errorDetail`。
  await reloadAll()
  // 默认落点要等数据回来才知道（有没有渠道 / 任务），所以放在 reloadAll 之后；URL 深链
  // 已经先落了地，用户自己也点过 tab 的话不再覆盖。
  if (!userPickedTab && !tabFromQuery()) activeTab.value = defaultTabForState()
})
</script>

<template>
  <div class="wp-page">
    <!-- 页头：这一页是做什么的 + 现在什么状态。原来的页面一打开就是表单与表格，
         没有一个「总览」的位置；渠道/任务/记录三块数放在这里，点一下就去对应 tab。 -->
    <header class="wp-hero">
      <div class="wp-hero__intro">
        <div class="wp-eyebrow">WECOM PUSH · 企业微信</div>
        <h1 class="wp-hero__title">推送中心</h1>
        <p class="wp-hero__sub">经营报表、门店提醒和自定义消息，按时发到该收的群。渠道、订阅、定时任务与发送记录都在这一页。</p>
      </div>
      <div class="wp-hero__stats">
        <button
          v-for="stat in heroStats"
          :key="stat.id"
          class="wp-stat"
          type="button"
          :aria-label="`${stat.label} ${stat.value} ${stat.unit}，去${stat.label}页`"
          @click="handleSwitchTab(stat.id)"
        >
          <span class="wp-stat__label">{{ stat.label }}</span>
          <span class="wp-stat__value">{{ stat.value }}<span class="wp-stat__unit">{{ stat.unit }}</span></span>
          <span class="wp-stat__hint">{{ stat.hint }}</span>
        </button>
      </div>
    </header>
    <!-- 加载失败：只给人话 + 重试，技术原文折叠进「详情」（U5）。后端 5xx 的 detail 是
         英文的 `Internal Server Error`，直接透传给店长等于没说。 -->
    <div v-if="error" class="dash-error-banner wp-load-error">
      <SvgIcon name="alert-triangle" :size="14" />
      <span class="wp-load-error__text">企微推送数据加载失败：{{ error }}</span>
      <button class="btn btn-sm" type="button" @click="handleRetryLoad">重试</button>
      <details v-if="errorDetail && errorDetail !== error" class="wp-load-error__detail">
        <summary>详情</summary>
        <pre>{{ errorDetail }}</pre>
      </details>
    </div>
    <!-- 接口版本不匹配：只提示，不阻断操作（旧页面照样能读，写接口由后端把关） -->
    <div v-if="contractWarning" class="dash-error-banner"><SvgIcon name="alert-triangle" :size="14" /> {{ contractWarning }}</div>
    <!-- 零订阅：这类内容当前一条都不发，页面上不写出来店长只会以为"今天没有"。
         文案末尾的「去「订阅」勾选」做成可点的（票 02）：光说去哪个 tab 还得自己找过去，
         这里直接切过去。 -->
    <div v-if="zeroSubscriptionTip" class="dash-error-banner">
      <SvgIcon name="alert-triangle" :size="14" />
      <span>{{ zeroSubscriptionTip }}</span>
      <button class="btn btn-sm" type="button" @click="handleSwitchTab('subscriptions')">去「订阅」勾选</button>
    </div>
    <!-- toast 只是辅助（票 05）：真正的发送结果在「本次发送」卡上，这里让读屏也能听到。 -->
    <div
      v-if="toastMsg"
      class="badge wp-toast"
      role="status"
      aria-live="polite"
      :style="toastType === 'error' ? 'color:var(--red);border-color:var(--red)' : 'color:var(--green);border-color:var(--green)'"
    >
      {{ toastMsg }}
    </div>

    <!-- 页内 tab 条：390 下 5 个标签 + 版本徽章抢同一行，标签会被压成「渠 道」这种
         竖排（D4）。所以标签进一个可横向滚动的行、版本徽章窄屏让位（不匹配时页顶
         有专门的提示条），见 <style scoped> 里的 .wp-tabbar / .wp-api-version。 -->
    <div class="view-tabs wp-toolbar">
      <div class="wp-tabbar luyun-scrollbar">
        <button
          v-for="tab in TABS"
          :key="tab.id"
          class="view-tab"
          :class="{ active: activeTab === tab.id }"
          type="button"
          @click="handleSwitchTab(tab.id)"
        >{{ tab.name }}</button>
      </div>
      <span class="wp-api-version">接口版本 {{ WECOM_PUSH_API_VERSION }}</span>
    </div>

    <!-- ═══ 渠道 ══════════════════════════════════════════════════════════ -->
    <div v-if="activeTab === 'channels'" class="grid wp-channels-grid">
      <!-- 渠道表单 -->
      <div class="card">
        <div class="panel-title">
          <span>渠道设置</span>
        </div>
          <form @submit.prevent="handleSaveChannel" style="display:flex;flex-direction:column;gap:10px">
            <div class="badge" :style="isEditingChannel ? 'color:var(--yellow);border-color:var(--yellow)' : ''">
              {{ isEditingChannel ? `正在编辑：${channelForm.name}` : '新增渠道' }}
              <button v-if="isEditingChannel" type="button" class="btn btn-sm" style="margin-left:8px" @click="resetChannelForm">取消编辑</button>
            </div>
            <div class="form-row">
              <label for="wp-channel-name">名称</label>
              <input id="wp-channel-name" class="input" v-model="channelForm.name" placeholder="例如：管理群日报" maxlength="60" required />
            </div>
            <div class="form-row">
              <label for="wp-channel-url">Webhook 地址</label>
              <input id="wp-channel-url" class="input" v-model="channelForm.webhook_url" :placeholder="isEditingChannel ? '留空表示不更换地址' : 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...'" maxlength="500" />
            </div>
            <div class="form-row">
              <label for="wp-channel-notes">备注</label>
              <textarea id="wp-channel-notes" class="input" v-model="channelForm.notes" maxlength="200" placeholder="可选" style="min-height:74px;resize:vertical"></textarea>
            </div>
            <div class="form-row">
              <label>所属群组（可多选）</label>
              <div v-if="!groups.length" style="color:var(--text-dim);font-size:var(--fs-12)">还没有群组，可在「渠道群组」卡片里新建</div>
              <label v-for="g in groups" :key="g.id" class="luyun-check-row">
                <LuyunCheckbox
                  :model-value="channelForm.group_ids.includes(g.id)"
                  @update:model-value="(checked) => {
                    channelForm.group_ids = checked
                      ? [...channelForm.group_ids, g.id]
                      : channelForm.group_ids.filter((id) => id !== g.id)
                  }"
                />
                {{ g.name }}<span v-if="!g.enabled" style="color:var(--text-dim)">（停用）</span>
              </label>
            </div>
            <label class="luyun-check-row">
              <LuyunCheckbox v-model="channelForm.enabled" /> 启用
            </label>
            <div style="display:flex;gap:8px">
              <button class="btn btn-primary" type="submit">{{ isEditingChannel ? '保存修改' : '新增渠道' }}</button>
              <button class="btn" type="button" @click="resetChannelForm">清空 / 新增</button>
            </div>
          </form>
      </div>

      <!-- 渠道列表 -->
      <div class="card">
        <div class="panel-title" style="display:flex;justify-content:space-between">
          <span>渠道</span>
          <!-- 数据没回来时说「加载中…」，不说「0 个」——后者是"确实一个都没有"（U4）。 -->
          <span style="color:var(--text-dim);font-size:var(--fs-12)">
            {{ channelsLoading ? '加载中…' : `${channels.length} 个` }}
          </span>
        </div>
        <div style="display:flex;flex-direction:column;gap:8px">
            <div v-if="channelsLoading" class="wp-skeleton" role="status" aria-live="polite" aria-label="正在加载渠道">
              <span class="wp-skeleton__line"></span>
              <span class="wp-skeleton__line"></span>
              <span class="wp-skeleton__line wp-skeleton__line--short"></span>
            </div>
            <div v-else-if="!channels.length" class="empty-state">暂无渠道</div>
            <div v-for="item in channels" :key="item.id" class="card wp-hook-card" style="padding:10px">
              <div class="wp-hook-head">
                <strong class="wp-hook-name">{{ item.name }}</strong>
                <span class="wp-hook-badges">
                  <span class="badge" :style="item.enabled ? 'color:var(--green);border-color:var(--green)' : ''">{{ item.enabled ? '启用' : '停用' }}</span>
                  <span v-if="(item.topics || []).length === 0" class="badge" style="color:var(--yellow);border-color:var(--yellow)">未订阅</span>
                </span>
              </div>
              <div style="color:var(--text-dim);font-size:var(--fs-12);word-break:break-all">{{ item.webhook_url_masked }}</div>
              <div v-if="item.notes" style="color:var(--text-dim);font-size:var(--fs-12)">{{ item.notes }}</div>
              <div style="color:var(--text-dim);font-size:var(--fs-12)">
                群组：{{ channelGroupNames(item) || '未分组' }}
              </div>
              <div style="color:var(--text-dim);font-size:var(--fs-12)">
                订阅内容：{{ channelTopicNames(item) || '未订阅任何内容' }}
                <!-- 票 08：这枚徽章点得开 —— 说出是哪个群组带来了哪几类订阅。 -->
                <span
                  v-if="(item.topics || []).some((t) => t.via_group)"
                  class="badge wp-badge-btn"
                  style="margin-left:4px"
                  role="button"
                  tabindex="0"
                  :aria-label="`「${item.name}」含群组订阅，点开看是哪个群组带来的`"
                  @click="handleChannelGroupBadge(item)"
                  @keydown.enter.prevent="handleChannelGroupBadge(item)"
                  @keydown.space.prevent="handleChannelGroupBadge(item)"
                >含群组订阅</span>
              </div>
              <div style="color:var(--text-dim);font-size:var(--fs-12)">最近一次发送成功：{{ formatSentAt(item) }}</div>
              <div v-if="item.job_count" style="color:var(--text-dim);font-size:var(--fs-12)">被 {{ item.job_count }} 条推送任务引用</div>
              <div style="display:flex;gap:6px;margin-top:8px">
                <button class="btn btn-sm" @click="editChannel(item)">编辑</button>
                <button class="btn btn-sm" @click="handleToggleChannel(item)">{{ item.enabled ? '停用' : '启用' }}</button>
                <button class="btn btn-sm" @click="handleTestChannel(item)">测试</button>
                <button class="btn btn-sm btn-danger" @click="handleDeleteChannel(item)">删除</button>
              </div>
            </div>
          </div>
        </div>

      <!-- 群组与成员 -->
      <div class="card">
        <div class="panel-title" style="display:flex;justify-content:space-between">
            <span>渠道群组</span>
            <span style="color:var(--text-dim);font-size:var(--fs-12)">
              {{ groupsLoading ? '加载中…' : `${groups.length} 个` }}
            </span>
          </div>
          <p style="color:var(--text-dim);font-size:var(--fs-12);margin:0 0 8px">
            群组是可以整体订阅的一组渠道；一个渠道可以同时属于多个群组。停用群组只暂停这一组的订阅，
            不影响成员自己的订阅。
          </p>
          <form @submit.prevent="handleSaveChannelGroup" style="display:flex;flex-direction:column;gap:10px">
            <div class="badge" :style="isEditingGroup ? 'color:var(--yellow);border-color:var(--yellow)' : ''">
              {{ isEditingGroup ? `正在编辑：${channelGroupForm.name}` : '新增群组' }}
              <button v-if="isEditingGroup" type="button" class="btn btn-sm" style="margin-left:8px" @click="resetChannelGroupForm">取消编辑</button>
            </div>
            <div class="form-row">
              <label for="wp-group-name">群组名称</label>
              <input id="wp-group-name" class="input" v-model="channelGroupForm.name" maxlength="60" placeholder="例如：日报群组" required />
            </div>
            <div class="form-row">
              <label for="wp-group-notes">备注</label>
              <input id="wp-group-notes" class="input" v-model="channelGroupForm.notes" maxlength="200" placeholder="可选" />
            </div>
            <label class="luyun-check-row">
              <LuyunCheckbox v-model="channelGroupForm.enabled" /> 启用
            </label>
            <div style="display:flex;gap:8px">
              <button class="btn btn-primary" type="submit">{{ isEditingGroup ? '保存修改' : '新增群组' }}</button>
              <button class="btn" type="button" @click="resetChannelGroupForm">清空</button>
            </div>
          </form>

          <div style="display:flex;flex-direction:column;gap:8px;margin-top:12px">
            <div v-if="groupsLoading" class="wp-skeleton" role="status" aria-live="polite" aria-label="正在加载群组">
              <span class="wp-skeleton__line"></span>
              <span class="wp-skeleton__line wp-skeleton__line--short"></span>
            </div>
            <div v-else-if="!groups.length" class="empty-state">暂无群组</div>
            <div v-for="item in groups" :key="item.id" class="card" style="padding:10px">
              <div class="wp-hook-head">
                <strong class="wp-hook-name">{{ item.name }}</strong>
                <span class="wp-hook-badges">
                  <span class="badge" :style="item.enabled ? 'color:var(--green);border-color:var(--green)' : ''">{{ item.enabled ? '启用' : '停用' }}</span>
                  <span class="badge">{{ (item.member_channel_ids || []).length }} 个成员</span>
                </span>
              </div>
              <div v-if="item.notes" style="color:var(--text-dim);font-size:var(--fs-12)">{{ item.notes }}</div>
              <!-- 成员列表只列已勾选的渠道（U15），其余折进下面那个「展开全部 N 个渠道」。
                   3 群组 × 10 渠道全平铺时整页 2588px，「这个群有哪些渠道」要一行行读。 -->
              <div style="display:flex;flex-direction:column;gap:4px;margin-top:6px">
                <label v-for="channel in groupMemberChannels(item)" :key="channel.id" class="luyun-check-row">
                  <LuyunCheckbox
                    :model-value="(item.member_channel_ids || []).includes(channel.id)"
                    @update:model-value="() => handleToggleMember(item, channel.id)"
                  />
                  {{ channel.name }}<span v-if="!channel.enabled" style="color:var(--text-dim)">（停用）</span>
                </label>
                <div
                  v-if="channels.length && !groupMemberChannels(item).length"
                  style="color:var(--text-dim);font-size:var(--fs-12)"
                >未勾选任何渠道</div>
              </div>
              <button
                v-if="isGroupExpanded(item.id) || groupMemberChannels(item).length < channels.length"
                class="btn btn-sm"
                type="button"
                style="margin-top:6px"
                :aria-expanded="isGroupExpanded(item.id)"
                @click="toggleGroupExpand(item.id)"
              >{{ isGroupExpanded(item.id) ? '收起' : `展开全部 ${channels.length} 个渠道` }}</button>
              <div v-if="!channels.length" style="color:var(--text-dim);font-size:var(--fs-12);margin-top:6px">还没有渠道可加入</div>
              <div style="display:flex;gap:6px;margin-top:8px">
                <button class="btn btn-sm" @click="editChannelGroup(item)">编辑</button>
                <button class="btn btn-sm btn-danger" @click="handleDeleteChannelGroup(item)">删除</button>
              </div>
            </div>
          </div>
        </div>
    </div>

    <!-- ═══ 订阅 ══════════════════════════════════════════════════════════ -->
    <div v-if="activeTab === 'subscriptions'" style="display:flex;flex-direction:column;gap:12px">
      <div class="card">
        <div class="panel-title" style="display:flex;justify-content:space-between;align-items:center">
          <span>订阅：哪类内容发给哪些渠道</span>
          <span style="color:var(--text-dim);font-size:var(--fs-12)">
            {{ subscriptionsLoading ? '加载中…' : `${matrixColumns.length} 个渠道 · ${matrixRows.length} 类内容` }}
          </span>
        </div>

        <!-- 渠道不超过阈值：内容 × 渠道的勾选矩阵 -->
        <template v-if="!isMultiSelectView">
          <div v-if="subscriptionsLoading" class="wp-skeleton" role="status" aria-live="polite" aria-label="正在加载订阅">
            <span class="wp-skeleton__line"></span>
            <span class="wp-skeleton__line"></span>
            <span class="wp-skeleton__line wp-skeleton__line--short"></span>
          </div>
          <p v-else-if="!matrixColumns.length" class="empty-state">还没有渠道。先到「渠道」tab 新增一个。</p>
          <template v-else>
            <!-- 窄屏只有这条横向滚动的表格（发送记录 / 变更历史都改成了卡片）：没有提示
                 的话「右边还有渠道」是看不出来的（U2）。桌面档整张表摆得下，不显示。 -->
            <p class="wp-scroll-hint">表格可左右滑动，查看其余渠道 →</p>
            <div class="data-table-wrap wp-matrix-wrap luyun-scrollbar" style="max-height:520px">
              <table class="data-table wp-matrix">
                <thead>
                  <tr>
                    <th class="wp-th">内容类型</th>
                    <th v-for="channel in matrixColumns" :key="channel.id" class="wp-th">
                      {{ channel.name }}<span v-if="!channel.enabled" style="color:var(--text-dim)">（停用）</span>
                    </th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="row in matrixRows" :key="row.id" :class="{ 'wp-matrix-zero': zeroTopicIds.includes(row.id) }">
                    <td>
                      <strong>{{ row.name }}</strong>
                      <span v-if="topicHasPhotos(row)" class="badge" style="margin-left:6px;color:var(--cyan);border-color:var(--cyan)">含员工实拍照片</span>
                      <!-- 票 07：这类内容是「什么时候发」的——多数只有事件触发，任务覆盖不到。 -->
                      <div v-if="topicTriggerLabel(row)" class="wp-topic-trigger">{{ topicTriggerLabel(row) }}</div>
                      <div v-if="zeroTopicIds.includes(row.id)" style="color:var(--yellow);font-size:var(--fs-11)">零订阅：当前不会发出</div>
                    </td>
                    <!-- 整格都是热区（U3）：原来只有 16×16 的勾选框可点，矩阵 64 格实测 192 次
                         点空。格子里留一个 ≥44×44 的命中区，点击由整格接管；勾选框自己是
                         可聚焦的按钮，键盘 Space/Enter 照旧可切（见 handleMatrixCellClick）。 -->
                    <td
                      v-for="channel in matrixColumns"
                      :key="channel.id"
                      class="wp-matrix-cell"
                      @click="handleMatrixCellClick(row, channel, $event)"
                    >
                      <!-- 票 04：渠道停用时这一格是**只读**的。原来渲染成未勾的复选框，
                           点一下 POST、重载还是未勾（渠道停用不算「会真的收到」）—— 死交互。
                           订阅还在的写「已停用（订阅保留）」，点一下说去哪儿启用。 -->
                      <span v-if="!channel.enabled" class="wp-matrix-off">{{
                        matrixCellState(row, channel) === 'disabled-subscribed'
                          ? '已停用（订阅保留）'
                          : '已停用'
                      }}</span>
                      <!-- 票 08：仅经群组订的那一格也只读 —— 直接取消勾选写的是「渠道这一条
                           停用」，群组仍然覆盖它，重载之后还是勾着。 -->
                      <span v-else-if="topicChannelViaGroup(row, channel.id)" class="wp-matrix-off"
                        >经群组订阅</span>
                      <span v-else class="wp-matrix-hit">
                        <LuyunCheckbox
                          :id="matrixCellId(row, channel)"
                          :model-value="topicSubscribed(row.id, channel.id)"
                          :aria-label="matrixCellLabel(row, channel)"
                          @update:model-value="() => handleToggleSubscription(row, channel)"
                        />
                      </span>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
          </template>
        </template>

        <!-- 渠道超过阈值：先选内容、再勾群（手机上可点） -->
        <template v-else>
          <!-- 0 类内容（U13）：注册表里一个内容类型都没有时给空态。少了这一支，页面写的是
               「10 个渠道 · 0 类内容」+「先选一类内容，再勾渠道。」—— 让店长去选一个不存在
               的东西（矩阵分支有对应空态，见上面那一支）。加载中不算空态，理由同 U4。 -->
          <p v-if="!subscriptionsLoading && !matrixRows.length" class="empty-state">
            注册表里还没有内容类型，暂无可订阅的内容。
          </p>
          <template v-else>
            <p style="color:var(--text-dim);font-size:var(--fs-12);margin:0 0 8px">
              渠道已有 {{ matrixColumns.length }} 个（超过 {{ MATRIX_CHANNEL_LIMIT }} 个），
              改为「先选内容类型、再勾渠道」—— 手机上更好点。
            </p>
            <div style="display:flex;flex-direction:column;gap:8px">
              <button
                v-for="row in matrixRows"
                :key="row.id"
                class="btn wp-pick-row"
                :class="{ active: multiSelect.topicId === row.id, 'wp-matrix-zero': zeroTopicIds.includes(row.id) }"
                type="button"
                @click="handlePickTopic(row.id)"
              >
                <span>{{ row.name }}</span>
                <span v-if="topicTriggerLabel(row)" class="wp-topic-trigger">{{ topicTriggerLabel(row) }}</span>
                <span v-if="topicHasPhotos(row)" class="badge" style="color:var(--cyan);border-color:var(--cyan)">含员工实拍照片</span>
                <span class="badge">{{ (subscriptionIds[row.id] || []).length }} 个渠道</span>
                <span v-if="zeroTopicIds.includes(row.id)" class="badge" style="color:var(--yellow);border-color:var(--yellow)">零订阅</span>
              </button>
            </div>
            <div v-if="multiSelect.topicId" style="margin-top:12px;display:flex;flex-direction:column;gap:6px">
              <div style="font-size:var(--fs-13)">
                勾选要接收「{{ (matrixRows.find((r) => r.id === multiSelect.topicId) || {}).name }}」的渠道：
              </div>
              <!-- 票 04：停用渠道在多选列表里同样是只读的（同一份状态，另一种渲染）。 -->
              <label
                v-for="channel in matrixColumns"
                :key="channel.id"
                class="luyun-check-row"
                :class="{ 'is-off': !channel.enabled || topicChannelViaGroup(pickedTopicRow, channel.id) }"
                @click="handleMultiSelectRowClick(channel)"
              >
                <span v-if="!channel.enabled" class="wp-matrix-off">{{
                  matrixCellState(pickedTopicRow, channel) === 'disabled-subscribed'
                    ? '已停用（订阅保留）'
                    : '已停用'
                }}</span>
                <!-- 票 08：仅经群组订的渠道在多选列表里也只读（同一份状态，另一种渲染）。 -->
                <span v-else-if="topicChannelViaGroup(pickedTopicRow, channel.id)" class="wp-matrix-off"
                  >经群组订阅</span>
                <LuyunCheckbox
                  v-else
                  :model-value="(multiSelect.channelIds || []).includes(channel.id)"
                  @update:model-value="(checked) => {
                    multiSelect.channelIds = checked
                      ? [...multiSelect.channelIds, channel.id]
                      : multiSelect.channelIds.filter((id) => id !== channel.id)
                  }"
                />
                {{ channel.name }}<span v-if="!channel.enabled" style="color:var(--text-dim)">（停用）</span>
              </label>
              <div style="display:flex;gap:8px;margin-top:6px">
                <button class="btn btn-primary" type="button" @click="handleSaveMultiSelect">保存订阅</button>
                <button class="btn" type="button" @click="multiSelect.channelIds = []">全不选</button>
              </div>
            </div>
            <p v-else style="color:var(--text-dim);font-size:var(--fs-12);margin-top:12px">先选一类内容，再勾渠道。</p>
          </template>
        </template>

        <!-- 群组整体订阅（票 08）：勾一次 = 这个组里的渠道一起订。渠道 ≤8 的矩阵与 >8 的
             多选列表都保留这一块 —— 渠道一多，更需要「一次订一组」而不是挨个点。 -->
        <div v-if="matrixGroupRows.length" class="wp-group-block">
          <div class="panel-title" style="margin-top:16px">
            <span>群组整体订阅</span>
            <span style="color:var(--text-dim);font-size:var(--fs-12)">
              {{ matrixGroupRows.length }} 个群组 · 勾一次，这个组里的渠道一起订
            </span>
          </div>
          <div class="data-table-wrap luyun-scrollbar">
            <table class="data-table wp-matrix wp-group-matrix">
              <thead>
                <tr>
                  <th class="wp-th">群组</th>
                  <th v-for="row in matrixRows" :key="row.id" class="wp-th">{{ row.name }}</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="group in matrixGroupRows" :key="group.id">
                  <td>
                    <strong>{{ group.name }}</strong>
                    <span v-if="!group.enabled" class="badge" style="margin-left:6px;color:var(--yellow);border-color:var(--yellow)">群组停用</span>
                    <div style="color:var(--text-dim);font-size:var(--fs-11)">{{ groupMemberIds(group).length }} 个渠道</div>
                  </td>
                  <td
                    v-for="row in matrixRows"
                    :key="row.id"
                    class="wp-matrix-cell"
                    @click="handleGroupCellClick(row, group, $event)"
                  >
                    <!-- 群组停用时整组订阅暂停（后端对停用群组整组跳过）：格子只读，
                         订阅还在就写「已停用（订阅保留）」，与停用渠道同一套语义。 -->
                    <span v-if="!group.enabled" class="wp-matrix-off">{{
                      groupCellState(row, group) === 'group-disabled-subscribed'
                        ? '已停用（订阅保留）'
                        : '已停用'
                    }}</span>
                    <span v-else class="wp-matrix-hit">
                      <LuyunCheckbox
                        :id="groupCellId(row, group)"
                        :model-value="groupCellState(row, group) === 'subscribed'
                          || groupCellState(row, group) === 'direct-covered'"
                        :indeterminate="groupCellState(row, group) === 'partial'"
                        :aria-label="groupCellLabel(row, group)"
                        @update:model-value="() => handleToggleGroupSubscription(row, group)"
                      />
                    </span>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <p style="color:var(--text-dim);font-size:var(--fs-12);margin:8px 0 0">
            群组里只有一部分渠道被单独订阅时，这一格是半选：勾一次把整组补齐。
            群组停用时订阅还在、投递暂停，到「渠道」tab 启用这个群组即可恢复。
          </p>
        </div>

        <!-- 票 04：这段原来写「渠道停用时订阅保留、投递跳过」，但停用渠道那几格看起来
             就是未勾 —— 文案与画面互相打脸。现在停用格是只读标记，文案照实说。 -->
        <p style="color:var(--text-dim);font-size:var(--fs-12);margin:10px 0 0">
          取消勾选是停用那条订阅（保留配置，重新勾上不用重配）；保存后下一次触发即按新订阅投递。
          渠道停用时对应格子变成「已停用（订阅保留）」的只读标记：订阅还在，到「渠道」tab
          启用后自动恢复投递，不用重新勾。
        </p>
      </div>
    </div>

    <!-- ═══ 定时任务（左：任务表单 + 任务卡；右：消息预览）══════════════════
         两列 grid 只属于「定时任务」这一个 tab：它左列窄、右列是预览，摆得下。
         「发送记录」以前被并进这个 `v-if`，而左列自己带 `v-if="activeTab === 'jobs'"` ——
         切过去时左列不渲染，剩下的卡片被 grid 自动放进第一列 `minmax(280px,420px)`，
         1440 下 7 列表格只有 388px 可视宽（要横向滚动），右边 1000px 空白（D2）。 -->
    <div v-if="activeTab === 'jobs'" class="grid" style="grid-template-columns: minmax(280px, 420px) minmax(0, 1fr)">
      <div style="display:flex;flex-direction:column;gap:12px">
        <!-- 推送任务 -->
        <div class="card">
          <div class="panel-title" style="display:flex;justify-content:space-between">
            <span>推送任务</span>
            <span style="color:var(--text-dim);font-size:var(--fs-12)">{{ jobs.length }} 个</span>
          </div>
          <form @submit.prevent="handleSaveJob" style="display:flex;flex-direction:column;gap:10px">
            <div class="form-row">
              <label for="wp-job-name">任务名称</label>
              <input id="wp-job-name" class="input" v-model="jobForm.name" maxlength="60" required />
            </div>
            <!-- 内容类型下拉来自 `/meta` 的注册表，只列**支持定时触发**的（票 08）：事件类
                 内容没有定时侧、也就没有表单参数，不能建成任务。收件人不再由任务指定 ——
                 它由该内容类型的订阅决定。 -->
            <div class="form-row">
              <label for="wp-job-topic">内容类型</label>
              <LuyunSelect
                id="wp-job-topic"
                aria-label="内容类型"
                :model-value="jobForm.topic_id"
                :options="jobTopicChoices"
                @update:model-value="handlePickJobTopic($event)"
              />
            </div>
            <!-- 推送时间（v6）：一条任务可以有好几个触发点，每行 = 星期几 + 时刻。
                 它与内容参数分开摆：参数说「发什么」，这块说「什么时候发几次」。
                 不选内容类型也能先填（要新建时才套默认值）。 -->
            <div class="form-row">
              <label>推送时间</label>
              <div class="wp-slot-list">
                <div
                  v-for="(slot, index) in jobForm.slots"
                  :key="index"
                  class="wp-slot-row"
                  :class="{ 'is-one-off': Boolean(slot.date) }"
                >
                  <LuyunSelect
                    class="wp-slot-mode"
                    :model-value="slotMode(slot)"
                    :options="weekdaySlotChoices"
                    :aria-label="`第 ${index + 1} 个推送时间的日期`"
                    @update:model-value="setSlotMode(slot, $event)"
                  />
                  <!-- 指定日期（一次性）：日期排在时刻前面，读起来就是「2026-12-01 09:00」。
                       放不下一行 —— 日期控件要 ~130px 才不把日期截成「2026-12-」，所以
                       一次性行改成两行（日期 / 时刻），见 .wp-slot-row.is-one-off。 -->
                  <LuyunDatePicker
                    v-if="slot.date"
                    v-model="slot.date"
                    :dark="false"
                    :min-date="slotMinDate"
                    :aria-label="`第 ${index + 1} 个推送时间的日期`"
                    class="wp-slot-date"
                  />
                  <LuyunTimePicker
                    v-model="slot.time"
                    class="wp-slot-time"
                    :aria-label="`第 ${index + 1} 个推送时刻`"
                  />
                  <button
                    class="btn btn-sm wp-slot-del"
                    type="button"
                    :disabled="jobForm.slots.length <= 1"
                    @click="removeJobSlot(index)"
                  >删除</button>
                </div>
                <!-- 还没选内容类型时这一块是空的：不写一句说明，看着像漏了控件。 -->
                <div v-if="!jobForm.slots.length" class="wp-job-hint">
                  选内容类型后会自动带一个默认时间；也可以直接点下面的「+ 加一个时间」。
                </div>
                <div class="wp-slot-foot">
                  <button
                    class="btn btn-sm"
                    type="button"
                    :disabled="jobForm.slots.length >= SLOT_LIMIT"
                    @click="addJobSlot"
                  >+ 加一个时间</button>
                  <span class="wp-job-hint">同一份内容发几次；每次都会单独出现在发送记录里。</span>
                </div>
              </div>
            </div>
            <!-- 参数区：字段名、标签、下拉选项、默认值全部来自这一类内容的 `params_schema` +
                 `uischema`（ADR 0097）。页面不认识任何一类内容 —— 注册表加一类就是加一个
                 下拉项和一套它的字段，前端零改动。 -->
            <PushParamsForm
              v-if="selectedJobTopic"
              :schema="selectedJobTopic.params_schema"
              :uischema="selectedJobTopic.uischema"
              :data="jobForm.params"
              @update:data="jobForm.params = $event"
            />
            <div v-else class="wp-job-hint">
              {{ jobTopics.length ? '选择内容类型后，这里出现它的参数。' : '注册表里还没有支持定时触发的内容类型。' }}
            </div>
            <div class="form-row">
              <label for="wp-job-notes">备注</label>
              <textarea id="wp-job-notes" class="input" v-model="jobForm.notes" maxlength="200" placeholder="可选" style="min-height:74px;resize:vertical"></textarea>
            </div>
            <label class="luyun-check-row">
              <LuyunCheckbox v-model="jobForm.mention_all" /> 发送时 @所有人
            </label>
            <!-- 企微的图片消息没有 @ 字段（v8）：只发图时后端会多补一条「见上图」的文字来挂 @。
                 这不是隐藏行为，勾选时就在这里说清，否则群里会莫名多一条消息。 -->
            <div v-if="jobForm.mention_all" class="wp-job-hint">
              企微只有文字消息能 @ 人：只发图的任务会在图片后面自动补一条「见上图」的文字来 @所有人。
            </div>
            <label class="luyun-check-row">
              <LuyunCheckbox v-model="jobForm.enabled" /> 启用定时推送
            </label>
            <div style="display:flex;gap:8px;flex-wrap:wrap">
              <!-- 点击自己走保存（`.prevent` 挡掉随之而来的表单提交，否则一次点击会存两遍）；
                   在输入框里回车仍走 `<form>` 的 submit。两条路径都指向 handleSaveJob。 -->
              <button class="btn btn-primary" type="submit" @click.prevent="handleSaveJob">保存任务</button>
              <button class="btn" type="button" @click="resetJobForm">清空</button>
              <!-- 同一内容类型可以有多条任务（不同时间 / 参数），这是新建第二条的入口：
                   按这一类内容的默认值铺一份草稿，改完名称与时间再保存。 -->
              <button
                v-if="selectedJobTopic"
                class="btn"
                type="button"
                :title="`按「${selectedJobTopic.name}」的默认参数新建一条任务`"
                @click="handleApplyPreset(selectedJobTopic.id)"
              >+ 新建此类任务</button>
            </div>
          </form>

          <div style="display:flex;flex-direction:column;gap:8px;margin-top:12px">
            <div v-if="!jobs.length" class="empty-state">暂无推送任务</div>
            <!-- 卡片顺序 = 后端给的顺序，**按 id 稳定排**（`wecom_jobs_all` 的 ORDER BY id）：
                 推送时间只显示在卡上，不参与排序 —— 改完时间保存后这张卡不会跳到别处（U1），
                 按位置连点「编辑」也就不会改到另一条任务上。 -->
            <div
              v-for="item in jobs"
              :key="item.id"
              :ref="setJobCardRef(item.id)"
              class="card wp-job-card"
              :class="{ 'is-saved': flashJobId === item.id }"
              :data-job-id="item.id"
              style="padding:10px;cursor:pointer"
              :style="selectedJobId === item.id ? 'border-color:var(--accent)' : ''"
              @click="selectedJobId = item.id"
            >
              <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
                <strong style="font-size:var(--fs-13)">{{ item.name }}</strong>
                <!-- 一次性任务发完就自动停用（后端 dispatch 收尾），但它不是「被停用」，
                     所以徽章要分三种：已完成 / 停用 / 正常的推送时间。 -->
                <span
                  v-if="item.one_off_finished"
                  class="badge wp-badge-done"
                >已完成（一次性）</span>
                <span
                  v-else
                  class="badge"
                  :style="item.enabled ? 'color:var(--green);border-color:var(--green)' : ''"
                >{{ item.enabled ? (item.schedule_text || item.schedule_time) : '停用' }}</span>
              </div>
              <div style="color:var(--text-dim);font-size:var(--fs-12)">内容类型：{{ item.topic_name || item.topic_id }}</div>
              <!-- 收件人来自订阅（票 08）：卡片说清这类内容当前有几个群会收到，而不是某个群名。
                   一个都没有时直接写出来 —— 否则店长会以为任务照发。 -->
              <div style="color:var(--text-dim);font-size:var(--fs-12)">
                订阅目标：{{ item.target_count ? `${item.target_count} 个群` : '暂无群订阅，不会投递' }}
                <span v-if="item.mention_all" class="badge wp-job-mention">@所有人</span>
              </div>
              <div style="color:var(--text-dim);font-size:var(--fs-12);display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                <!-- 一天可以有多个点，只报日期看不出是哪个点发的（v6）→ 报具体时刻；
                     还没有任何一次时说实话「未发送」，别留空。 -->
                <span>{{ jobLastSentLabel(item) || '上次发送：未发送' }}</span>
                <!-- 今天这一次到点了没发（票 10）：调度器在那一分钟没跑到，当天就漏了，
                     第二天才自动恢复。只看「上次发送」时，今天还没到点与今天漏了
                     长得一模一样，所以两种都说一句；真漏了才用警示色，并点名是哪个时刻。 -->
                <span
                  v-if="!item.one_off_finished && (jobMissedLabel(item) || jobTodayStateLabel(item.today_state))"
                  class="badge"
                  :style="item.today_state === 'missed' ? 'color:var(--yellow);border-color:var(--yellow)' : ''"
                >{{ jobMissedLabel(item) || jobTodayStateLabel(item.today_state) }}</span>
              </div>
              <div style="display:flex;gap:6px;margin-top:8px" @click.stop>
                <button class="btn btn-sm" @click="editJob(item)">编辑</button>
                <button class="btn btn-sm" @click="selectedJobId = item.id; handlePreview()">预览</button>
                <button class="btn btn-sm btn-danger" @click="handleDeleteJob(item.id)">删除</button>
              </div>
            </div>
          </div>
        </div>
      </div>

      <div style="display:flex;flex-direction:column;gap:12px">
        <div v-if="activeTab === 'jobs'" class="card">
          <div class="panel-title" style="display:flex;justify-content:space-between;align-items:center">
            <span>消息预览</span>
            <div style="display:flex;gap:6px">
              <button class="btn btn-sm" @click="handlePreview">刷新预览</button>
              <!-- 禁用态（U8）：原来是绿底 + `opacity:.5`，看着仍是最显眼的主按钮，而预览
                   空着时点它没有任何可核对的内容。现在禁用就是灰底（.wp-send-now:disabled），
                   `title` 也说清"差哪一步"—— 进 tab 时任务已经默认选中，再写"先选择任务"
                   与卡片右上角的「当前任务：…」自相矛盾。 -->
              <button
                class="btn btn-sm wp-send-now"
                :disabled="!sendReady"
                :title="sendReady ? '发送前会再确认一次' : '点「刷新预览」后可发送'"
                @click="handleSend"
              >立即发送</button>
              <button
                class="btn btn-sm"
                :disabled="!previewHasText"
                :title="previewHasText ? '' : '这次没有文字正文可复制'"
                @click="copyPreview"
              >复制</button>
            </div>
          </div>
          <div style="display:flex;justify-content:space-between;color:var(--text-dim);font-size:var(--fs-12);margin-bottom:8px">
            <span>{{ selectedJob ? `当前任务：${selectedJob.name}` : '请选择任务' }}</span>
            <!-- 图与字各有各的上限：分开报，否则「共 12 万字节」看不出是图要压还是文字要拆条。 -->
            <span :style="previewMeta.chunkCount > 1 ? 'color:var(--yellow)' : ''">
              <template v-if="previewHasImage && previewHasText">
                图片 {{ formatBytes(previewMeta.imageBytes) }} / 2 MB · 文字 {{ previewMeta.textBytes }} / 2048 字节
                {{ previewMeta.chunkCount > 1 ? ` · 发送时共 ${previewMeta.chunkCount} 条` : '' }}
                {{ previewMeta.mentionAll ? ' · @所有人' : '' }}
              </template>
              <template v-else-if="previewHasImage">
                图片 {{ formatBytes(previewMeta.imageBytes) }} / 2 MB · 一条图片消息
                {{ previewMeta.mentionAll ? ' · @所有人（另补一条文字）' : '' }}
              </template>
              <template v-else>
                {{ previewMeta.bytes }} / 2048 字节{{ previewMeta.chunkCount > 1 ? ` · 发送时拆为 ${previewMeta.chunkCount} 条` : '' }}
                {{ previewMeta.mentionAll ? ' · @所有人' : '' }}
              </template>
            </span>
          </div>
          <!-- 预览失效（票 01）：换了任务 / 改了参数 / 刚保存过，预览就不再属于当前这条
               任务，正文已清空、「立即发送」置灰。这里说清**为什么**变灰，否则店长只会
               以为按钮坏了。 -->
          <div v-if="previewStaleReason" class="wp-preview-stale">{{ previewStaleReason }}</div>
          <!-- 预览与实际外发是同一条渲染路径：后端给图就显示图。图片按原比例缩到面板宽，
               不裁不放大 —— 店长要看的是"这周末谁上班"，不是缩略图本身。
               v7 起图与字可以同时有（自定义消息）：两样一起显示，顺序就是外发顺序 ——
               先图后字，因为企微的图片消息带不了说明文字。 -->
          <div v-if="previewHasImage" class="wp-preview-image">
            <img :src="previewImage" alt="消息预览图片" />
          </div>
          <div v-if="previewHasImage && previewHasText" class="wp-preview-order">
            上面这张图先发，紧接着发下面这段文字：
          </div>
          <!-- 只发图 + @所有人（v8）：补的那条文字不在上面这段说明里，单独说一句。 -->
          <div v-if="previewMeta.mentionText && !previewHasText" class="wp-preview-order">
            图片发完后会自动补一条「{{ previewMeta.mentionText }}」的文字，用来 @所有人：
          </div>
          <textarea
            v-if="previewHasText || !previewHasImage"
            id="wp-job-preview"
            class="input"
            readonly
            aria-label="消息预览内容"
            :value="previewContent"
            placeholder="点「刷新预览」生成内容"
            style="min-height:280px;width:100%;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;white-space:pre-wrap"
          ></textarea>
        </div>

        <!-- ═══ 本次发送（票 05）══════════════════════════════════════════
             `send-now` 只是**入队**，出站 30 秒一轮才真正发出去。所以点完「立即发送」
             不能只弹一条 3 秒 toast 就把人打回列表：店长要的是「刚才那几条现在什么状态」，
             而那几条此刻还散在「发送记录」里。结果留在这张卡上，按上限轮询刷新；文案只
             承诺「约半分钟内出结果」，不写「已发送」—— 这里没说谎。 -->
        <div
          v-if="activeTab === 'jobs' && sendOutcome"
          class="card wp-send-result"
          role="status"
          aria-live="polite"
        >
          <div class="panel-title" style="display:flex;justify-content:space-between;align-items:center">
            <span>本次发送</span>
            <button class="btn btn-sm" type="button" @click="handleViewSendResults">查看全部 →</button>
          </div>
          <div v-if="sendOutcome.error" class="wp-send-result__error">
            <SvgIcon name="alert-triangle" :size="14" /> 发送失败：{{ sendOutcome.error }}
          </div>
          <template v-else>
            <div class="wp-send-result__head">
              已加入发送队列：将发给 {{ sendOutcome.targetCount }} 个群，约半分钟内出结果。
            </div>
            <div v-if="!sendOutcomeRows.length" class="wp-job-hint">
              投递记录还没出来，点「查看全部」可去发送记录跟。
            </div>
            <ul v-else class="wp-send-result__rows">
              <li
                v-for="row in sendOutcomeRows"
                :key="row.id"
                :class="{ 'is-failed': row.status === 'failed' }"
              >
                <span class="wp-send-result__channel">{{ row.channel_name || '—' }}</span>
                <span class="wp-send-result__status">{{ deliveryStatusLabel(row.status) }}</span>
                <span class="wp-send-result__error-text">{{ deliveryErrorSummary(row.last_error) }}</span>
              </li>
            </ul>
            <div class="wp-job-hint">
              <template v-if="sendOutcome.exhausted">轮询已停止：可稍后在「发送记录」查看结果。</template>
              <template v-else>出站每 30 秒一轮，这张卡每 10 秒自动刷新（最多约 2 分钟）。</template>
            </div>
          </template>
        </div>
      </div>
    </div>

    <!-- ═══ 发送记录（票 07）══════════════════════════════════════════════
         整行铺开：7 列表格塞进两列 grid 的左列（minmax(280px, 420px)）时 1440 下只有
         388px 可视宽、右边 1000px 空白，字节数 / 尝试次数 / 最后一次错误全要横向滚动
         （D2）。它不跟「定时任务」共用那个 grid，直接占满整行。 -->
    <div v-if="activeTab === 'logs'" class="card">
      <div class="panel-title" style="display:flex;justify-content:space-between">
        <span>发送记录</span>
        <span style="display:flex;gap:8px;align-items:center">
          <span style="color:var(--text-dim);font-size:var(--fs-12)">共 {{ deliveries.total }} 条</span>
          <button class="btn btn-sm" @click="handleRefreshDeliveries">刷新</button>
        </span>
      </div>

      <!-- 筛选：内容类型（来自 /meta 注册表）/ 渠道 / 状态 + 分页。三个下拉是同一排的
           筛选控件、没有各自的可见标签，用 aria-label 给程序化名称（U10）。 -->
      <div class="wp-delivery-filters">
        <div class="form-row">
          <label>内容类型</label>
          <LuyunSelect
            aria-label="按内容类型筛选"
            v-model="deliveryFilterForm.topicId"
            :options="deliveryTopicChoices"
          />
        </div>
        <div class="form-row">
          <label>目标渠道</label>
          <LuyunSelect
            aria-label="按目标渠道筛选"
            v-model="deliveryFilterForm.channelId"
            :options="deliveryChannelChoices"
          />
        </div>
        <div class="form-row">
          <label>状态</label>
          <LuyunSelect
            aria-label="按状态筛选"
            v-model="deliveryFilterForm.status"
            :options="deliveryStatusChoices"
          />
        </div>
        <div style="display:flex;gap:8px;align-items:flex-end">
          <button class="btn btn-primary btn-sm" type="button" @click="handleApplyDeliveryFilters">筛选</button>
          <button
            class="btn btn-sm"
            type="button"
            :disabled="!deliveryFiltered"
            @click="deliveryFilterForm = { topicId: '', channelId: '', status: '' }; handleApplyDeliveryFilters()"
          >清空筛选</button>
        </div>
      </div>

      <!-- ≤700px 这张八列表格会切成一行一卡（U2）：`data-label` 就是卡片里的字段名。 -->
      <div class="data-table-wrap wp-card-table-wrap luyun-scrollbar" style="max-height:420px">
        <table class="data-table wp-card-table wp-delivery-table">
          <thead>
            <tr>
              <th class="wp-th">时间</th>
              <th class="wp-th">目标渠道</th>
              <th class="wp-th">内容类型</th>
              <th class="wp-th">任务</th>
              <th class="wp-th">状态</th>
              <th class="wp-th">字节数</th>
              <th class="wp-th">尝试次数</th>
              <th class="wp-th">最后一次错误</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="!deliveries.rows.length">
              <td colspan="8" class="empty-state">
                {{ deliveryFiltered ? '没有符合条件的记录，可换个筛选条件或清空筛选' : '暂无发送记录' }}
              </td>
            </tr>
            <template v-for="item in deliveries.rows" :key="item.id">
              <tr :class="{ 'wp-delivery-failed': item.status === 'failed' }">
                <!-- 时间不换行是全局 `table.data-table td` 就有的（桌面档），这里不再写内联：
                     内联的 nowrap 在 ≤700px 的卡片式里会把这一格顶出横向滚动。 -->
                <td data-label="时间">
                  {{ formatDeliveryTime(item.finished_at || item.created_at) }}
                  <span v-if="!item.finished_at" style="color:var(--text-dim);font-size:var(--fs-11)">（未完成，这是入队时间）</span>
                </td>
                <td data-label="目标渠道">{{ item.channel_name || (item.channel_id ? `#${item.channel_id}` : '渠道已删除') }}</td>
                <!-- 内容类型 + 正文首行：同一个内容类型可以有完全不同的几封信
                     （「请假申请」与「请假已批」都挂在 `leave_request` 上），只写类型名，
                     这一列就全长得一样，店长得逐条点开才知道哪条是批准。`content_summary`
                     后端本来就存了（`services/wecom_outbox.py:209` 的 `default_summary`，
                     注释写着「发送记录页要能一眼认出这是哪一封」），前端之前没显示。 -->
                <td data-label="内容类型">
                  <div>{{ item.topic_name }}</div>
                  <div
                    v-if="item.content_summary"
                    class="wp-delivery-summary"
                    :title="item.content_summary"
                  >{{ item.content_summary }}</div>
                </td>
                <!-- 第 4 列（票 03）：这封信是哪条任务、怎么发出去的。「去这条任务」只给
                     失败行 —— 成功的那一行没有什么要处理的；任务被删了也点得到，会如实说。 -->
                <td data-label="任务">
                  <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap">
                    <span>{{ deliveryTaskLabel(item) }}</span>
                    <span class="badge" style="font-size:var(--fs-11)">{{ deliveryTriggerLabel(item.trigger) }}</span>
                    <button
                      v-if="item.status === 'failed' && item.schedule_id"
                      class="btn btn-sm"
                      type="button"
                      @click.stop="handleDeliveryTask(item)"
                    >去这条任务</button>
                  </div>
                </td>
                <td data-label="状态">
                  <span
                    class="badge"
                    :style="item.status === 'sent'
                      ? 'color:var(--green);border-color:var(--green)'
                      : (item.status === 'failed' ? 'color:var(--red);border-color:var(--red)' : '')"
                  >{{ deliveryStatusLabel(item.status) }}</span>
                </td>
                <td data-label="字节数">{{ item.message_bytes }}</td>
                <td data-label="尝试次数">{{ item.attempts }}</td>
                <!-- 第 8 列（U16）：这里原来 `overflow:hidden` 硬裁、没有展开入口，而失败原因
                     正是这一页最需要读的东西。现在显示人话版摘要，「详情」展开完整原文，
                     触屏（没有 hover）也读得到。 -->
                <td data-label="最后一次错误" class="wp-delivery-error">
                  <template v-if="item.last_error">
                    <span class="wp-delivery-error__text">{{ deliveryErrorSummary(item.last_error) }}</span>
                    <button
                      class="btn btn-sm wp-delivery-error__toggle"
                      type="button"
                      :aria-expanded="expandedDeliveryId === item.id"
                      @click.stop="toggleDeliveryDetail(item.id)"
                    >{{ expandedDeliveryId === item.id ? '收起' : '详情' }}</button>
                  </template>
                  <span v-else style="color:var(--text-dim)">—</span>
                </td>
              </tr>
              <tr v-if="expandedDeliveryId === item.id" class="wp-delivery-detail">
                <td colspan="8">
                  <div class="wp-error-full">
                    <div class="wp-error-full__title">最后一次错误（原文）</div>
                    <pre class="wp-error-full__raw">{{ item.last_error }}</pre>
                    <div v-if="item.content_summary" class="wp-error-full__meta">
                      内容摘要：{{ item.content_summary }}
                    </div>
                  </div>
                </td>
              </tr>
            </template>
          </tbody>
        </table>
      </div>

      <!-- 空表时不给分页条（U14）：一条记录都没有时它恒为「第 1 / 1 页」+ 两个禁用按钮，
           占满一行却什么都做不了。有记录才出现。 -->
      <div v-if="deliveries.total > 0" class="wp-delivery-pager">
        <button
          class="btn btn-sm"
          type="button"
          :disabled="deliveries.page <= 1"
          @click="handleDeliveryPage(deliveries.page - 1)"
        >上一页</button>
        <span style="color:var(--text-dim);font-size:var(--fs-12)">
          第 {{ deliveries.page }} / {{ Math.max(deliveries.pages, 1) }} 页
        </span>
        <button
          class="btn btn-sm"
          type="button"
          :disabled="deliveries.page >= deliveries.pages"
          @click="handleDeliveryPage(deliveries.page + 1)"
        >下一页</button>
        <span style="color:var(--text-dim);font-size:var(--fs-11)">
          超过保留天数的记录会被自动清理；待发与发送中的行不会被清理。
        </span>
      </div>
    </div>
    <!-- ═══ 变更历史（票 11）══════════════════════════════════════════════ -->
    <div v-if="activeTab === 'audit'" class="card">
      <div class="panel-title" style="display:flex;justify-content:space-between">
        <span>变更历史</span>
        <span style="display:flex;gap:8px;align-items:center">
          <span style="color:var(--text-dim);font-size:var(--fs-12)">共 {{ audit.total }} 条</span>
          <button class="btn btn-sm" @click="handleRefreshAudit">刷新</button>
        </span>
      </div>
      <p style="color:var(--text-dim);font-size:var(--fs-12);margin:0 0 8px">
        渠道、群组与成员、订阅、任务的每一次变更都留一条记录：谁、什么时候、改了什么。
        与「发送记录」不同，变更历史<strong>长期保留</strong>，不会被自动清理。
      </p>

      <!-- 筛选：对象类型（选项来自读接口，加一种对象类型只改后端）+ 分页 -->
      <div class="wp-audit-filters">
        <div class="form-row">
          <label>对象类型</label>
          <LuyunSelect
            aria-label="按对象类型筛选"
            v-model="auditFilterForm.objectType"
            :options="auditObjectTypeChoices"
          />
        </div>
        <div style="display:flex;gap:8px;align-items:flex-end">
          <button class="btn btn-primary btn-sm" type="button" @click="handleApplyAuditFilters">筛选</button>
          <button
            class="btn btn-sm"
            type="button"
            :disabled="!auditFiltered"
            @click="auditFilterForm = { objectType: '' }; handleApplyAuditFilters()"
          >清空筛选</button>
        </div>
      </div>

      <div class="data-table-wrap wp-card-table-wrap luyun-scrollbar" style="max-height:520px">
        <table class="data-table wp-card-table wp-audit-table">
          <thead>
            <tr>
              <th class="wp-th">时间</th>
              <th class="wp-th">操作人</th>
              <th class="wp-th">操作</th>
              <th class="wp-th">对象</th>
              <th class="wp-th">变更内容</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="!audit.rows.length">
              <td colspan="5" class="empty-state">
                {{ auditFiltered ? '没有符合条件的记录，可换个对象类型或清空筛选' : '暂无变更记录' }}
              </td>
            </tr>
            <tr v-for="item in audit.rows" :key="item.id">
              <td data-label="时间">{{ formatDeliveryTime(item.created_at) }}</td>
              <td data-label="操作人">{{ item.actor || '（未知）' }}</td>
              <td data-label="操作">
                <!-- 动作的颜色是给人扫的：停用 / 删除是"少了一个收件人"的两种，红色。 -->
                <span
                  class="badge"
                  :style="item.action === 'delete'
                    ? 'color:var(--red);border-color:var(--red)'
                    : (item.action === 'disable' ? 'color:var(--yellow);border-color:var(--yellow)' : '')"
                >{{ auditActionLabel(item.action) }}</span>
              </td>
              <td data-label="对象">
                <div>{{ auditObjectLabel(item.object_type) }}</div>
                <div style="color:var(--text-dim);font-size:var(--fs-12)">{{ item.object_name }}</div>
              </td>
              <td data-label="变更内容">
                <div
                  v-for="(line, index) in auditChanges(item)"
                  :key="index"
                  style="font-size:var(--fs-12)"
                >{{ line }}</div>
                <span v-if="!auditChanges(item).length" style="color:var(--text-dim);font-size:var(--fs-12)">
                  未改动任何字段
                </span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <!-- 空表时不给分页条（U14），理由同发送记录。 -->
      <div v-if="audit.total > 0" class="wp-audit-pager">
        <button
          class="btn btn-sm"
          type="button"
          :disabled="audit.page <= 1"
          @click="handleAuditPage(audit.page - 1)"
        >上一页</button>
        <span style="color:var(--text-dim);font-size:var(--fs-12)">
          第 {{ audit.page }} / {{ Math.max(audit.pages, 1) }} 页
        </span>
        <button
          class="btn btn-sm"
          type="button"
          :disabled="audit.page >= audit.pages"
          @click="handleAuditPage(audit.page + 1)"
        >下一页</button>
        <span style="color:var(--text-dim);font-size:var(--fs-11)">
          变更历史长期保留，不随发送记录的保留天数清理。
        </span>
      </div>
    </div>
  </div>
</template>

<style scoped>
/* 页内 tab 条（D4）：390 下 5 个标签与「接口版本 v2」抢同一行，flex 会把每个按钮压到
   比文字还窄，中文就逐字换行成「渠 道」「定时任 务」那一列。两条一起上：
   - 标签行自己横向滚动，按钮不收缩、不换行（`flex: 0 0 auto` + `white-space: nowrap`）；
   - 版本徽章窄屏让位 —— 它只是"这份 bundle 是哪一版"，真不匹配时页顶有专门的提示条。 */
.view-tabs { flex-wrap: nowrap; }
.wp-tabbar {
  display: flex;
  gap: 4px;
  flex: 1 1 auto;
  min-width: 0;
  overflow-x: auto;
  overflow-y: hidden;
}
.wp-tabbar .view-tab { flex: 0 0 auto; white-space: nowrap; }
.wp-api-version {
  margin-left: auto;
  align-self: center;
  flex: 0 0 auto;
  white-space: nowrap;
  color: var(--text-dim);
  font-size: var(--fs-11);
}
@media (max-width: 700px) {
  .wp-api-version { display: none; }
}

@media (max-width: 980px) {
  /* 窄屏单列。**必须是 `minmax(0, 1fr)` 而不是 `1fr`**：轨道里的卡片带
     `display:flex` 的标题行与 form，`1fr` 的自动最小尺寸会被内容的固有宽度顶起来
     ——390 下实测轨道被撑到 493px（页面体 scrollWidth 503 > 390，需横向拖动），
     换成 `minmax(0, 1fr)` 才会真正收缩到 370px。这一层是 A11 里「卫生群 / 启用徽章
     被挤出屏幕」的根因，徽章换行只是让内容更窄，挡不住轨道自己被撑宽。 */
  .grid { grid-template-columns: minmax(0, 1fr) !important; }
  /* 卡片本身也要能收缩：块级子元素的 min-width 默认是 0。 */
  .grid > div > * { min-width: 0; }

  /* 浅色页头在单列档改成上下排：标题占整行，三块数均分一行。
     选择器带 .wp-page 是为了压过后面的基础样式（基础样式定义在文件末尾）。 */
  .wp-page { gap: 12px; }
  .wp-page .wp-hero { flex-direction: column; align-items: stretch; padding: 16px; }
  .wp-page .wp-hero__stats { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .wp-page .wp-stat { min-width: 0; }
  .wp-page .wp-toolbar { margin-left: -4px; margin-right: -4px; padding-left: 4px; padding-right: 4px; }
}

/* 渠道卡片的标题行（名称 + 启用/未订阅徽章）：桌面档是左右各一边，窄屏
   （390 下卡片内容区只有 ~300px）必须允许换行 —— 原来是 `justify-content: space-between`
   且名称不收缩，徽章被顶到 380–431px，视口 390px 直接看不见。
   而"这个群收到了什么"正是这一页最关键的信息。 */
.wp-hook-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  margin-bottom: 6px;
}
.wp-hook-name { font-size: var(--fs-13); min-width: 0; overflow-wrap: anywhere; }
.wp-hook-badges { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; }

/* 窄屏直接把徽章换到名称下一行，不再和名称抢同一行的宽度。 */
@media (max-width: 560px) {
  .wp-hook-head { justify-content: flex-start; }
  .wp-hook-name { flex: 1 1 100%; }
  .wp-hook-badges { flex: 1 1 100%; }

  /* 390 下页头的三块数仍然横排：压缩内边距与字号，隐藏「共 N 条」这类补充说明。
     带 .wp-page 同样是为了压过文件末尾的基础样式。 */
  .wp-page .wp-hero { padding: 14px; }
  .wp-page .wp-hero__title { font-size: var(--fs-20); }
  .wp-page .wp-hero__sub { font-size: var(--fs-12); }
  .wp-page .wp-stat { padding: 8px 10px; }
  .wp-page .wp-stat__value { font-size: var(--fs-20); }
  .wp-page .wp-stat__hint { display: none; }
  .wp-page :deep(.card) { padding: 14px; }
}

/* 订阅矩阵：零订阅的行整行高亮（页顶还有一条提示条，两处说的是同一件事）。 */
:deep(.data-table tr.wp-matrix-zero) td { background: rgba(245, 158, 11, 0.08); }
:deep(.data-table.wp-matrix th),
:deep(.data-table.wp-matrix td) { white-space: nowrap; }

/* 票 07：一类内容「什么时候会发」（可建定时任务 / 自动触发）。
   矩阵首列与多选行共用；首列外层是 nowrap（横滑表格的规矩），这里显式允许折行，
   否则「自动触发，不用建任务」会把冻结列顶宽。 */
.wp-topic-trigger {
  font-size: var(--fs-11);
  line-height: 1.4;
  color: var(--text-dim);
  white-space: normal;
}

/* 票 04：停用渠道的格子 / 勾选行是只读标记 —— 它原来是个「勾了也不生效」的复选框。 */
.wp-matrix-off {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-height: 26px;
  padding: 0 6px;
  font-size: var(--fs-11);
  line-height: 1.3;
  color: var(--text-dim);
  border: 1px dashed var(--border);
  border-radius: 6px;
}
.luyun-check-row.is-off { cursor: help; }

/* 表头格不显示手型（这些表头点不动）。原来散着写了 17 处内联 `cursor:default`，
   收成一个类 —— 设计护栏的棘轮只许本页内联样式往下走，散着写迟早破线（2026-11-02）。 */
.wp-th { cursor: default; }

/* 票 08：群组整体订阅那一块（与渠道矩阵同一种表格，只是行是群组）。 */
.wp-group-block .panel-title { align-items: baseline; }
/* 「含群组订阅」徽章点了才有内容：光标与键盘焦点都要看得出来它是个入口。 */
.wp-badge-btn { cursor: pointer; }
.wp-badge-btn:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }

/* 多选列表里「先选内容类型」的那一列按钮：选中态要看得出来。 */
.wp-pick-row {
  display: flex;
  align-items: center;
  gap: 8px;
  text-align: left;
  width: 100%;
}
.wp-pick-row.active { border-color: var(--accent); color: var(--accent); }
.wp-pick-row.wp-matrix-zero { color: var(--yellow); }
.wp-pick-row.wp-matrix-zero.active { border-color: var(--yellow); }

/* 未选内容类型时参数区的占位：它说明"这块地方是什么"，不是错误提示。 */
.wp-job-hint {
  font-size: var(--fs-11);
  line-height: 1.5;
  color: var(--text-dim);
}

/* 任务卡「订阅目标」行尾的 @所有人 徽章：跟在渠道数后面，别贴着字数。 */
.wp-job-mention { margin-left: 6px; }

/* 推送时间列表（v6）：一条任务可以有好几个触发点，每行「星期 + 时刻 + 删除」。
   星期列定宽、时刻列吃满，删除按钮按内容宽 —— 行与行之间对齐才不会看成两条记录。 */
.wp-slot-list { display: flex; flex-direction: column; gap: 6px; }
.wp-slot-row {
  display: grid;
  grid-template-columns: 84px minmax(0, 1fr) auto;
  gap: 6px;
  align-items: center;
}
/* 一次性行不挤成一行：日期控件在 ~120px 里会把「2026-12-01」截成「2026-12-」，
   所以让日期与时刻上下两行，左侧「指定日期」与右侧删除各自跨两行居中。 */
.wp-slot-row.is-one-off {
  grid-template-columns: 100px minmax(0, 1fr) auto;
  grid-template-areas:
    "mode date del"
    "mode time del";
}
.wp-slot-row.is-one-off .wp-slot-mode { grid-area: mode; }
.wp-slot-row.is-one-off .wp-slot-date { grid-area: date; width: 100%; }
/* 时刻跟日期左对齐、不拉满：一行 09:00 摊到 200px 宽会像漏了控件。 */
.wp-slot-row.is-one-off .wp-slot-time { grid-area: time; width: 120px; justify-self: start; }
.wp-slot-row.is-one-off .wp-slot-del { grid-area: del; }
/* 「已完成（一次性）」徽章：比正常的时间徽章弱一档，但它不是「停用」。 */
.wp-badge-done { color: var(--text-dim); }
/* 图 + 字两条消息时的顺序提示：外发顺序就是屏幕上的顺序。 */
.wp-preview-order {
  margin: 10px 0 6px;
  font-size: var(--fs-12);
  color: var(--text-dim);
}
.wp-slot-row .select,
.wp-slot-row .input { width: 100%; min-width: 0; }
.wp-slot-foot { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }

/* 预览失效的原因（票 01）：与「字节数」同一处视线里，说清「立即发送」为什么变灰。 */
.wp-preview-stale {
  font-size: var(--fs-12);
  color: var(--yellow);
  margin-bottom: 8px;
}

/* 「本次发送」（票 05）：发送后不离开当前 tab 就能看到这几条投递的具体状态。 */
.wp-send-result__head {
  font-size: var(--fs-12);
  color: var(--text-dim);
  margin-bottom: 8px;
}
.wp-send-result__error {
  font-size: var(--fs-12);
  color: var(--red);
  word-break: break-word;
}
.wp-send-result__rows {
  list-style: none;
  margin: 0 0 8px;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: var(--fs-12);
}
.wp-send-result__rows li {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: baseline;
}
.wp-send-result__channel { color: var(--text); }
.wp-send-result__status { color: var(--text-dim); }
.wp-send-result__rows li.is-failed .wp-send-result__status { color: var(--red); }
.wp-send-result__error-text { color: var(--red); word-break: break-word; }

/* 发送记录（票 07）：筛选行在窄屏要能换行（三个下拉 + 两个按钮在一行里挤不下）。 */
.wp-delivery-filters {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  align-items: flex-end;
  margin-bottom: 10px;
}
.wp-delivery-filters .form-row { min-width: 150px; flex: 1 1 150px; }

/* 失败行整行标出来：一屏几十行里，失败的那几条要第一眼看得见。 */
:deep(.data-table tr.wp-delivery-failed) td {
  background: rgba(239, 68, 68, 0.08);
  border-left-color: var(--red);
}
:deep(.data-table tr.wp-delivery-failed) td:first-child { border-left: 2px solid var(--red); }

.wp-delivery-pager {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  margin-top: 10px;
}

/* 变更历史（票 11）：筛选行与分页条与发送记录同一套写法，窄屏要能换行。 */
.wp-audit-filters {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  align-items: flex-end;
  margin-bottom: 10px;
}
.wp-audit-filters .form-row { min-width: 150px; flex: 1 1 150px; }

.wp-audit-pager {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  margin-top: 10px;
}

/* 变更内容那一列是「改前 → 改后」的逐行文本：允许换行，别把表格撑出横向滚动。 */
:deep(.data-table.wp-audit-table td) { vertical-align: top; }
:deep(.data-table.wp-audit-table td:nth-child(5)) { white-space: normal; min-width: 200px; }

/* ══ U4 · 加载态 ═══════════════════════════════════════════════════════════
   数据没回来时显示骨架，不显示「0 个 / 暂无渠道」那种空态文案 —— 后者是"确实没有"。
   类名里带 skeleton：真机走查按 `loading|skeleton|spinner|加载中` 统计加载中的可见节点。 */
.wp-skeleton { display: flex; flex-direction: column; gap: 8px; padding: 10px 0; }
.wp-skeleton__line {
  height: 12px;
  border-radius: 6px;
  background: linear-gradient(90deg, var(--card2), var(--border), var(--card2));
  background-size: 200% 100%;
  animation: wp-skeleton-shine 1.4s ease-in-out infinite;
}
.wp-skeleton__line--short { width: 45%; }
@keyframes wp-skeleton-shine {
  from { background-position: 200% 0; }
  to { background-position: -200% 0; }
}
@media (prefers-reduced-motion: reduce) {
  .wp-skeleton__line { animation: none; }
}

/* ══ U5 · 加载失败提示条 ═══════════════════════════════════════════════════
   人话（`error`）在明面上、技术原文折叠在「详情」里，旁边一个「重试」。 */
.wp-load-error { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.wp-load-error__text { flex: 1 1 220px; }
.wp-load-error__detail { flex: 1 1 100%; font-size: var(--fs-11); }
.wp-load-error__detail summary { cursor: pointer; color: var(--text-dim); }
.wp-load-error__detail pre {
  margin: 6px 0 0;
  padding: 6px 8px;
  border-radius: 6px;
  background: var(--card2);
  color: var(--text-dim);
  font-size: var(--fs-11);
  white-space: pre-wrap;
  word-break: break-all;
}

/* ══ U8 · 「立即发送」的禁用态 · U9 · 它可点时的对比度 ═════════════════════
   禁用（U8）：原来只靠全局 `.btn:disabled{opacity:.5}`：绿底透出来仍是最显眼的主按钮。
   禁用就该是灰的，可点才上绿。
   可点（U9）：底色原来是内联的 `var(--green)`（#22c55e）+ 白字 —— 按 WCAG 只有 **2.28:1**
   （正文要 4.5:1），而这是全页唯一会真外发的按钮。改深绿 #15803d：白字 **5.02:1**（两处
   独立验算：组件测试里的 `contrastRatio`、真机复验的 `verify_after_b.py`）。
   **只改本页这一处**：`--green` 还被渠道 / 群组 / 状态的徽章共用，动它会让本页与其它页
   的同一控件颜色不一致（全局配色是另一个议题）。 */
.wp-send-now { background: #15803d; border-color: #15803d; color: #fff; }
.wp-send-now:hover:not(:disabled) { border-color: #15803d; }
.wp-send-now:disabled {
  background: var(--card2);
  border-color: var(--border);
  color: var(--text-dim);
  opacity: 1;
}

/* ══ U1 · 保存后把改过的那张任务卡标出来 ═══════════════════════════════════
   列表按 id 稳定排（后端 ORDER BY id），保存后不会换位；高亮 + scrollIntoView 让店长
   确认"改的是这一张"。2.4 秒后自己退掉，不跟卡片本身的选中边框混成一种状态。 */
.wp-job-card.is-saved { animation: wp-job-flash 2.4s ease-out; }
@keyframes wp-job-flash {
  from { box-shadow: 0 0 0 3px rgba(242, 106, 69, 0.6); }
  to { box-shadow: 0 0 0 3px rgba(242, 106, 69, 0); }
}
@media (prefers-reduced-motion: reduce) {
  .wp-job-card.is-saved { animation: none; border-color: var(--accent); }
}

/* ══ U3 · 订阅矩阵的整格热区 ═══════════════════════════════════════════════
   每一格原来只有一个 16×16 的勾选框可点（64 格 × 3 档实测 192 次点空）。命中的是整格：
   `<td>` 接管点击（见 handleMatrixCellClick），里面这层命中区把热区撑到 ≥44×44。 */
:deep(.data-table.wp-matrix td.wp-matrix-cell) { cursor: pointer; padding: 4px 8px; }
.wp-matrix-hit {
  display: flex;
  align-items: center;
  justify-content: center;
  min-width: 44px;
  min-height: 44px;
}
:deep(.data-table.wp-matrix td.wp-matrix-cell:hover) { background: rgba(242, 106, 69, 0.1); }

/* ══ U2 · 窄屏的宽表与矩阵 ═════════════════════════════════════════════════
   两个方向：
   - 发送记录 / 变更历史在 ≤700px 改**卡片式**（一行一卡、字段名 + 值），不再靠横向拖；
   - 订阅矩阵 ≤8 渠道时仍是表格，至少冻结「内容类型」列，右侧加渐隐，提示右边还有渠道。 */
.wp-scroll-hint { display: none; }
.wp-matrix-wrap {
  /* 滚动阴影（纯 CSS）：内容没滚到头时左右边缘各有渐隐，滚到底自己消失，
     不需要 JS 判断能不能滚。四层顺序 = 两个"遮罩" + 两个"阴影"，
     配套的 local / local / scroll / scroll 由简写里的顺序给出。 */
  background:
    linear-gradient(to right, var(--card) 40%, rgba(17, 24, 39, 0)) left center / 28px 100% no-repeat local,
    linear-gradient(to left, var(--card) 40%, rgba(17, 24, 39, 0)) right center / 28px 100% no-repeat local,
    radial-gradient(farthest-side at 0 50%, rgba(0, 0, 0, 0.45), rgba(0, 0, 0, 0)) left center / 12px 100% no-repeat scroll,
    radial-gradient(farthest-side at 100% 50%, rgba(0, 0, 0, 0.45), rgba(0, 0, 0, 0)) right center / 12px 100% no-repeat scroll;
}
/* 冻结「内容类型」列：横向滚动时它留在原地，否则滑到右边就不知道这一行是哪类内容。
   表头那格还要保住全局的 `position: sticky; top: 0`，两层一起生效。 */
:deep(.data-table.wp-matrix th:first-child),
:deep(.data-table.wp-matrix td:first-child) {
  position: sticky;
  left: 0;
  z-index: var(--z-shell);
  background: var(--card);
}
:deep(.data-table.wp-matrix th:first-child) { background: var(--card2); z-index: var(--z-shell); }

/* ══ U16 · 发送记录里的「最后一次错误」 ════════════════════════════════════
   原来是 `overflow:hidden` 硬裁 + 只有桌面 hover 才看得到的 `title`。现在：行内最多两行
   摘要（人话），「详情」展开完整原文 —— 触屏也读得到。 */
:deep(.data-table.wp-delivery-table td.wp-delivery-error) {
  white-space: normal;
  color: var(--text-dim);
}
@media (min-width: 701px) {
  /* 只在桌面档限宽：7 列同排时第 7 列不设上限会把「尝试次数」挤没。
     ≤700px 是卡片式（每格整行宽），限宽只会把内容顶出横向滚动。 */
  :deep(.data-table.wp-delivery-table td.wp-delivery-error) { max-width: 320px; }
}
.wp-delivery-error__text {
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  /* `min-width:0` + `anywhere` 是必需的：flex 子项默认不肯缩到 min-content 以下，
     而企微的错误原文里常有 `HTTPSConnectionPool(host='qyapi.weixin.qq.com',` 这种
     40+ 字符的不可断词 —— 不压住它，摘要自己就把卡片顶出横向滚动（390 实测 26px）。 */
  min-width: 0;
  overflow-wrap: anywhere;
}
.wp-delivery-error__toggle { margin-top: 4px; }

/* 内容类型格里的正文首行：同一个内容类型的几封信（申请 / 已批 / 被驳）靠它分开。
   最多两行 + 省略号，200 字的报表标题也不会把行撑成半屏。 */
.wp-delivery-summary {
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  margin-top: 2px;
  font-size: var(--fs-11);
  line-height: 1.35;
  color: var(--text-dim);
  min-width: 0;
  overflow-wrap: anywhere;
}
.wp-error-full__title { color: var(--text-dim); font-size: var(--fs-11); margin-bottom: 4px; }
.wp-error-full__raw {
  margin: 0;
  padding: 6px 8px;
  border-radius: 6px;
  background: var(--card2);
  color: var(--text);
  font-size: var(--fs-11);
  white-space: pre-wrap;
  word-break: break-all;
}
.wp-error-full__meta { color: var(--text-dim); font-size: var(--fs-11); margin-top: 4px; }
:deep(.data-table tr.wp-delivery-detail td) { background: rgba(17, 24, 39, 0.6); }

/* ══ U11 · 触屏档（≤700px）把控件放大到能点 ═══════════════════════════════
   三档实测控件尺寸完全相同：`.btn-sm` 42×24、页内 tab 52×31、输入框高 34 —— 手机档
   仍是桌面尺寸。桌面档维持现状，只在窄屏这一档放大。 */
@media (max-width: 700px) {
  :deep(.btn) { min-height: 44px; }
  :deep(.btn-sm) { min-height: 44px; padding: 8px 12px; font-size: var(--fs-12); }
  .wp-tabbar .view-tab { min-height: 44px; padding: 10px 14px; }
  :deep(.input), :deep(.select) { min-height: 44px; }
  .wp-matrix-hit { min-width: 44px; min-height: 44px; }

  /* 宽表 → 卡片式：一行一卡，`data-label` 当字段名。表头不再需要（每个值自己带名字）。 */
  .wp-card-table-wrap { max-height: none !important; overflow-x: visible; }
  .wp-card-table,
  .wp-card-table tbody,
  .wp-card-table tr,
  .wp-card-table td { display: block; width: 100%; }
  .wp-card-table thead { display: none; }
  .wp-card-table tbody tr {
    border: 1px solid var(--border);
    border-radius: 8px;
    margin: 0 0 8px;
    padding: 6px 8px;
    background: var(--card2);
  }
  .wp-card-table tbody tr:hover { background: var(--card2); }
  .wp-card-table td {
    display: flex;
    gap: 8px;
    padding: 3px 0;
    border-bottom: none;
    white-space: normal;
    text-align: left;
    min-width: 0;
  }
  .wp-card-table td::before {
    content: attr(data-label);
    flex: 0 0 76px;
    color: var(--text-dim);
  }
  /* 没有 data-label 的格子（空态行 / 展开的详情行）不占那 76px 的字段名列。 */
  .wp-card-table td:not([data-label])::before { display: none; }
  .wp-card-table tr td.empty-state { display: block; }
  .wp-card-table tr.wp-delivery-detail { padding: 0 8px 6px; }
  .wp-scroll-hint { display: block; color: var(--text-dim); font-size: var(--fs-11); margin: 0 0 6px; }
}
/* 图片预览（下周排班表）：浅色底 + 撑满面板宽。深色背景套一张白底排班图会像贴纸，
   这里给容器白底；高度封顶，长表在面板内滚动而不是把整页顶长。 */
.wp-preview-image {
  border: 1px solid var(--border);
  border-radius: 8px;
  overflow: auto;
  max-height: 620px;
  background: white;
  /* 网格子项默认 min-width:auto：图片的固有宽度（1242px）会把整列撑宽、顶出卡片，
     于是「周日」那列被卡片右边界切掉。图片一律按容器缩放。 */
  min-width: 0;
  max-width: 100%;
}
/* 只缩不放：排班图 880px 比面板窄时按原尺寸显示，放大到面板宽反而会糊。 */
.wp-preview-image img { display: block; max-width: 100%; height: auto; margin: 0 auto; }

/* ══ 浅色皮肤 · 专业科技（2026-11-30）══════════════════════════════════════
   这一页单独走浅色：冷灰蓝底、白卡、信息密、数字等宽。做法是**只在本页作用域**
   把语义令牌回指到 theme.css 里的 --push-*，全局 card / input / badge / 表格
   都按令牌走，于是它们不用逐条改；只有卡片背景是硬编码的 rgba，必须覆盖。
   不动 theme.css 的 :root，后台其余页面仍然是暗色。 */
.wp-page {
  --bg: var(--push-bg);
  --card: var(--push-surface);
  --card2: var(--push-surface-muted);
  --border: var(--push-line);
  --text: var(--push-ink);
  --text-dim: var(--push-ink-muted);
  --accent: var(--push-primary);
  --green: var(--push-ok);
  --red: var(--push-danger);
  --yellow: var(--push-warn);
  --cyan: var(--push-info);
  --blue: var(--push-primary);
  --surface-0: var(--push-bg);
  --surface-1: var(--push-surface);
  --surface-2: var(--push-surface-muted);
  --ink: var(--push-ink);
  --ink-dim: var(--push-ink-muted);
  --ink-faint: var(--push-ink-muted);
  --edge: var(--push-line);
  --action: var(--push-primary);
  --action-soft: hsl(225 91% 55% / 0.08);
  --paper-shadow: var(--push-shadow);
  display: flex;
  flex-direction: column;
  gap: 14px;
  padding-bottom: 8px;
  color: var(--push-ink);
  font-family: "PingFang SC", "HarmonyOS Sans SC", "Microsoft YaHei", system-ui, sans-serif;
  font-variant-numeric: tabular-nums;
}

/* 页头：左标题、右三块数。数字是主信息，所以用 24px / 600；单位与说明退到次要色。 */
.wp-hero {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: 20px;
  padding: 20px 22px;
  background: linear-gradient(120deg, var(--push-surface) 0%, var(--push-surface-muted) 100%);
  border: 1px solid var(--push-line);
  border-left: 3px solid var(--push-accent);
  border-radius: 8px;
  box-shadow: var(--push-shadow);
}
.wp-hero__intro { min-width: 0; }
.wp-eyebrow {
  color: var(--push-accent);
  font-size: var(--fs-11);
  font-weight: 700;
  letter-spacing: 0.12em;
}
.wp-hero__title {
  margin: 4px 0 6px;
  color: var(--push-ink);
  font-size: var(--fs-24);
  font-weight: 600;
  letter-spacing: 0.01em;
  line-height: 1.2;
}
.wp-hero__sub {
  margin: 0;
  max-width: 640px;
  color: var(--push-ink-muted);
  font-size: var(--fs-13);
  line-height: 1.6;
}
.wp-channels-grid { grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); align-items: start; }
.wp-hero__stats { display: flex; gap: 8px; flex: 0 0 auto; }
.wp-stat {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 104px;
  padding: 10px 12px;
  text-align: left;
  background: var(--push-surface);
  border: 1px solid var(--push-line);
  border-radius: 8px;
  cursor: pointer;
  transition: border-color 0.15s, box-shadow 0.15s;
}
.wp-stat:hover { border-color: var(--push-primary); box-shadow: var(--push-shadow); }
.wp-stat:focus-visible { outline: 2px solid var(--push-primary); outline-offset: 2px; }
.wp-stat__label { color: var(--push-ink-muted); font-size: var(--fs-11); }
.wp-stat__value {
  color: var(--push-ink);
  font-size: var(--fs-24);
  font-weight: 600;
  line-height: 1.15;
  font-variant-numeric: tabular-nums;
}
.wp-stat__unit { margin-left: 2px; color: var(--push-ink-muted); font-size: var(--fs-11); font-weight: 500; }
.wp-stat__hint { color: var(--push-ink-muted); font-size: var(--fs-11); }

/* tab 条：切页时停在页顶，长页面滚到一半也能换 tab。底色跟页面一致，
   横向滚动条只出现在标签放不下时（窄屏）。 */
.wp-toolbar {
  position: sticky;
  top: 0;
  z-index: var(--z-tabbar);
  margin-bottom: 0;
  padding: 4px 0 0;
  background: hsl(219 33% 97% / 0.94);
  border-bottom: 1px solid var(--push-line);
}
.wp-page .view-tab {
  padding: 8px 14px;
  color: var(--push-ink-muted);
  font-size: var(--fs-13);
}
.wp-page .view-tab:hover { color: var(--push-ink); }
.wp-page .view-tab.active {
  color: var(--push-primary);
  border-bottom-color: var(--push-primary);
  background: hsl(225 91% 55% / 0.06);
  border-radius: 6px 6px 0 0;
}
.wp-api-version { color: var(--push-ink-muted); }

/* 卡片：白底、8px 圆角、一档浅阴影。嵌在卡片里的条目（渠道 / 群组 / 任务卡）用
   浅灰面，否则白卡套白卡只剩一条边框，层级看不出来。 */
.wp-page :deep(.card) {
  background: var(--push-surface);
  border: 1px solid var(--push-line);
  border-radius: 8px;
  box-shadow: var(--push-shadow);
  padding: 16px;
}
.wp-page :deep(.card .card) {
  background: var(--push-surface-muted);
  box-shadow: none;
}
.wp-page :deep(.card .wp-job-card) { background: var(--push-surface); }
.wp-page :deep(.panel-title) {
  margin-bottom: 12px;
  padding-bottom: 10px;
  border-bottom: 1px solid var(--push-line);
  color: var(--push-ink);
  font-size: var(--fs-14);
  font-weight: 600;
}
.wp-page :deep(.form-row) { margin-bottom: 12px; }
.wp-page :deep(.form-row label) {
  color: var(--push-ink-muted);
  font-size: var(--fs-11);
  letter-spacing: 0.01em;
}
.wp-page :deep(.input),
.wp-page :deep(.select) {
  background: var(--push-surface);
  border-color: var(--push-line);
  border-radius: 6px;
  color: var(--push-ink);
}
.wp-page :deep(.input:focus),
.wp-page :deep(.select:focus) {
  border-color: var(--push-primary);
  box-shadow: 0 0 0 2px var(--push-focus);
}
.wp-page :deep(.badge) {
  gap: 5px;
  background: var(--push-surface-muted);
  border-color: var(--push-line);
  color: var(--push-ink-muted);
  border-radius: 6px;
}
.wp-page :deep(.wp-job-card .badge)::before,
.wp-page :deep(.wp-delivery-table .badge)::before {
  content: "";
  flex: 0 0 auto;
  width: 6px;
  height: 6px;
  border-radius: 999px;
  background: currentColor;
}
.wp-page :deep(.empty-state) { color: var(--push-ink-muted); }
.wp-page :deep(.dash-error-banner) {
  background: hsl(38 92% 95%);
  border-color: hsl(32 95% 74%);
  border-radius: 8px;
  color: var(--push-warn);
}
.wp-toast { align-self: flex-start; }
.wp-page :deep(.wp-load-error) { align-items: center; }

/* 表格：表头浅灰、行高 44–48、数字等宽。失败行在首列留一道红边，扫一眼就能定位。 */
.wp-page :deep(.data-table-wrap) {
  background: var(--push-surface);
  border-color: var(--push-line);
  border-radius: 8px;
}
.wp-page :deep(table.data-table) { color: var(--push-ink); }
.wp-page :deep(table.data-table th) {
  background: var(--push-surface-muted);
  color: var(--push-ink-muted);
  font-size: var(--fs-11);
  font-weight: 600;
  letter-spacing: 0.02em;
}
.wp-page :deep(table.data-table th),
.wp-page :deep(table.data-table td) { border-bottom-color: var(--push-line); }
.wp-page :deep(table.data-table td) { padding: 12px; line-height: 20px; }
.wp-page :deep(table.data-table tbody tr:hover) { background: hsl(219 33% 97%); }
.wp-page :deep(.wp-delivery-failed td:first-child) { box-shadow: inset 3px 0 0 var(--push-danger); }
.wp-page :deep(.wp-delivery-table td) { font-variant-numeric: tabular-nums; }
.wp-page :deep(.wp-delivery-detail td) { background: var(--push-surface-muted); }
.wp-page :deep(.wp-error-full__raw) {
  background: var(--push-surface-muted);
  color: var(--push-ink);
  border: 1px solid var(--push-line);
}
.wp-page :deep(.wp-th) { white-space: nowrap; }

/* 任务卡：选中态除了外框换成主色，保存后的一闪再多一圈柔光，扫视时找得到刚改的那条。 */
.wp-page :deep(.wp-job-card) { border-radius: 8px; transition: border-color 0.15s, box-shadow 0.15s; }
.wp-page :deep(.wp-job-card.is-saved) { box-shadow: 0 0 0 3px hsl(225 91% 55% / 0.14); }
.wp-page :deep(.wp-job-card:hover) { border-color: hsl(225 91% 55% / 0.45); }
.wp-page :deep(.wp-badge-done) { color: var(--push-ink-muted); }
.wp-page :deep(.wp-job-mention) { color: var(--push-info); border-color: hsl(197 90% 32% / 0.35); }

/* 预览面板：正文区是「读」不是「填」，用浅灰面把它压下去。 */
.wp-page :deep(.wp-preview-stale) { color: var(--push-warn); }
.wp-page :deep(.wp-preview-order) { color: var(--push-ink-muted); }
.wp-page :deep(#wp-job-preview) { background: var(--push-surface-muted); }
.wp-page :deep(.wp-preview-image) { border-color: var(--push-line); border-radius: 8px; }
.wp-page :deep(.wp-send-result) { border-color: var(--push-line); }

/* 筛选行在窄屏会挤成三行；给一条浅灰底把它和表格分开。 */
.wp-page :deep(.wp-delivery-filters),
.wp-page :deep(.wp-audit-filters) {
  padding: 12px;
  background: var(--push-surface-muted);
  border: 1px solid var(--push-line);
  border-radius: 8px;
}
.wp-page :deep(.wp-delivery-pager),
.wp-page :deep(.wp-audit-pager) { color: var(--push-ink-muted); }

/* 自绘控件的浮层（LuyunSelect 的菜单是触发器的兄弟节点、TimePicker 的浮层在组件根里）
   会继承页面令牌；只有阴影与强调底色是组件里写死的，需要按浅色重答。 */
.wp-page :deep(.luyun-time-picker__popover) {
  background: var(--push-surface);
  border-color: var(--push-line);
  box-shadow: var(--push-shadow-raised);
}
.wp-page :deep(.luyun-time-picker__item.is-active) { background: var(--action-soft); color: var(--push-primary); }
.wp-page :deep(.wp-skeleton__line) { background: hsl(214 32% 91% / 0.8); }

</style>