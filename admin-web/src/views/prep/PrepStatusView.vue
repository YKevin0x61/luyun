<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import LuyunNumberInput from '../../components/ui/LuyunNumberInput.vue'
import LuyunRadioGroup from '../../components/ui/LuyunRadioGroup.vue'
import { api } from '../../api/client'
import { useStationsStore } from '../../stores/stations'
import { useWorkbenchIdentityStore } from '../../stores/workbenchIdentity'
import { hasCap } from '../../utils/adminCaps'
import { IDENTITY_ADMIN, IDENTITY_STAFF } from '../../utils/workbenchIdentity'
import { workbenchDocumentTitle } from '../../utils/workbenchCopy'

/**
 * 备货计划 ·「状态」页（2026-12-12）：把移动银台的沽清 / 限量搬到工作台。
 *
 * 设计稿 `design/prep-sellout/prep-plan.html` 是定稿，但样式一律走工作台令牌与自绘组件，
 * 不抄它的裸 CSS；下拉 / 单选 / 数字都用 `components/ui/` 里的自绘件（项目硬规矩：
 * 界面里不出现浏览器原生控件）。
 *
 * ## 两道门：页面（tab + 路由）与写操作（能力）
 *
 * 页面本身登记成 `audience: both` + `staffCap: sellout`：管理端直接进；员工要靠
 * `sellout` 这一项能力才在备货计划的 tab 栏里看到「状态」（`pageVisibleFor` 判）。
 * **写面还要再判一次**：`canWrite` 认管理端会话，或带 `sellout` 能力的员工会话；
 * 两种都没有时整页只读——按钮不渲染，函数里也再挡一道（防 JSON 注入式调用，
 * 也防身份探针还没回来时误点）。
 *
 * ## 为什么错误一律「提示 + 重拉」
 *
 * 写接口返回的 `confirmed` 才是服务端对 POS 的确认结果：为 `false` 时本地状态未必生效，
 * 所以提示「服务端未确认」并把 items / methods 一起重拉，界面只信服务端下一次给的事实。
 */

const POS_ITEMS_ENDPOINT = '/api/pos/menu/items'
const POS_METHODS_ENDPOINT = '/api/pos/menu/methods'
// 员工端读不到 /api/stations（管理端门）。后端在 `/api/pos/menu/` 下给两种身份都能读的
// 档口清单；接口还没上线时静默跳过，由 items 响应里的 `stations` / 当前单选档兜底。
const POS_STATIONS_ENDPOINT = '/api/pos/menu/stations'
const POS_SELLOUT_ENDPOINT = '/api/pos/menu/sellout'
const POS_LIMIT_ENDPOINT = '/api/pos/menu/limit'
const POS_METHOD_SELLOUT_ENDPOINT = '/api/pos/menu/method-sellout'

/** 沽清原因：后端契约里的默认值（`售罄`）。界面只展示、不提供切换。 */
const DEFAULT_REASON_ID = 22
const SELLOUT_TYPE_SALES_PERIOD = 1
const SELLOUT_TYPE_BUSINESS_DAY = 2
const SELLOUT_TYPE_PERMANENT = 3
const SELLOUT_TYPE_LABELS = {
  [SELLOUT_TYPE_SALES_PERIOD]: '当前市别',
  [SELLOUT_TYPE_BUSINESS_DAY]: '当前营业日',
  [SELLOUT_TYPE_PERMANENT]: '永久',
}
/** 设计稿的顺序：当前营业日 / 当前市别 / 永久（值仍是契约里的 2 / 1 / 3）。 */
const SELLOUT_TYPE_OPTIONS = [
  { value: String(SELLOUT_TYPE_BUSINESS_DAY), label: SELLOUT_TYPE_LABELS[SELLOUT_TYPE_BUSINESS_DAY] },
  { value: String(SELLOUT_TYPE_SALES_PERIOD), label: SELLOUT_TYPE_LABELS[SELLOUT_TYPE_SALES_PERIOD] },
  { value: String(SELLOUT_TYPE_PERMANENT), label: SELLOUT_TYPE_LABELS[SELLOUT_TYPE_PERMANENT] },
]
/** 新建限量时的默认份数（点开弹层就有个能直接提交的数，不拿 0 当起点）。 */
const DEFAULT_LIMIT_REST = 5
const ITEM_STATUS_LABELS = {
  soldout: '已沽清',
  limit: '已限量',
  onsale: '在售',
}

const identityStore = useWorkbenchIdentityStore()
const stationsStore = useStationsStore()
const canWrite = computed(() => {
  if (identityStore.identity === IDENTITY_ADMIN) return true
  if (identityStore.identity === IDENTITY_STAFF) return hasCap(identityStore.staffCaps, 'sellout')
  // 身份探针还没回来：先按只读渲染，等 `refresh()` 落定后再放开（与备货复盘页同口径）。
  return false
})

const loading = ref(false)
const refreshing = ref(false)
const loadError = ref('')
const notice = ref('')
const noticeTone = ref('ok')
const stationChoices = ref([])
const currentStation = ref('')
const stationLabel = ref('')
const items = ref([])
const itemCounts = ref({ sellout: 0, limit: 0 })
const methods = ref([])
/** 做法 id → 后端 `sellouts[]` 里那一行（做法列表本身没有沽清时长，只有这一项可能有）。 */
const methodSellouts = ref({})
const methodSelloutCount = ref(0)
const methodMaxModifyTime = ref('')
const busyKey = ref('')

const dialog = reactive({ open: false, kind: '', title: '', error: '' })
const dialogTarget = ref(null)
const saving = ref(false)
const form = reactive({
  selloutType: String(SELLOUT_TYPE_BUSINESS_DAY),
  restQuantity: DEFAULT_LIMIT_REST,
})

let noticeTimer = 0
onBeforeUnmount(() => clearTimeout(noticeTimer))

workbenchDocumentTitle('状态')

const stationName = computed(() => {
  const found = stationChoices.value.find((station) => station.id === currentStation.value)
  return found?.label || stationLabel.value || currentStation.value || '未选档口'
})

const stats = computed(() => {
  const soldout = itemCounts.value.sellout
  const limit = itemCounts.value.limit
  return { soldout, limit, onsale: Math.max(items.value.length - soldout - limit, 0) }
})

const dialogConfirmLabel = computed(() => {
  if (dialog.kind === 'item-limit') return '保存份数'
  return '确定沽清'
})

function flash(text, tone = 'ok') {
  notice.value = text
  noticeTone.value = tone
  clearTimeout(noticeTimer)
  noticeTimer = setTimeout(() => {
    notice.value = ''
  }, 5000)
}

function errorMessage(error) {
  const detail = error && error.detail
  if (typeof detail === 'string' && detail) return detail
  return (error && error.message) || '请求失败，请稍后重试'
}

/** 档口清单归一：`/api/stations` 给 `{id,name}`，pos 侧给 `{id,label}`，都收。 */
function normalizeStationList(list) {
  if (!Array.isArray(list)) return []
  const rows = []
  for (const raw of list) {
    if (typeof raw === 'string') {
      if (raw) rows.push({ id: raw, label: raw })
      continue
    }
    if (!raw) continue
    const id = raw.id ?? raw.station
    if (id === null || id === undefined || id === '') continue
    const label = raw.label ?? raw.name ?? raw.stationLabel ?? String(id)
    rows.push({ id: String(id), label: String(label) })
  }
  return rows
}

/** 并入档口清单（缺失的补上、已知的用后端标签修正 id 占位）。 */
function mergeStations(list) {
  const rows = normalizeStationList(list)
  if (!rows.length) return
  const merged = [...stationChoices.value]
  for (const row of rows) {
    const index = merged.findIndex((station) => station.id === row.id)
    if (index === -1) merged.push(row)
    else if (row.label && (!merged[index].label || merged[index].label === merged[index].id)) {
      merged[index] = row
    }
  }
  stationChoices.value = merged
}

function pickFirstStation() {
  if (!currentStation.value && stationChoices.value.length) {
    currentStation.value = stationChoices.value[0].id
  }
}

/**
 * 取档口清单：管理端走 `/api/stations` 缓存（`config.KITCHEN_STATIONS` 的前端来源）；
 * 员工会话它 401，改读 pos 侧只读清单；都拿不到就等 items 响应自带的 `stations`。
 */
async function resolveStations() {
  const fromStore = normalizeStationList(stationsStore.list)
  if (fromStore.length) {
    stationChoices.value = fromStore
    pickFirstStation()
    return
  }
  try {
    await stationsStore.load()
    const loaded = normalizeStationList(stationsStore.list)
    if (loaded.length) {
      stationChoices.value = loaded
      pickFirstStation()
      return
    }
  } catch {
    // 员工会话读 /api/stations 是 401（管理端门）：不是错误，走下面那条员工可读的清单。
  }
  try {
    const payload = await api.get(POS_STATIONS_ENDPOINT)
    const rows = normalizeStationList(payload && payload.stations ? payload.stations : payload)
    if (rows.length) {
      stationChoices.value = rows
      pickFirstStation()
    }
  } catch {
    // 接口尚未上线：静默。items 响应里的 stations / 当前单选档会把这个空补上。
  }
}

function applyItemsPayload(payload) {
  const rows = payload && Array.isArray(payload.items) ? payload.items : []
  items.value = rows
  const selloutCount = Number(payload && (payload.selloutCount ?? payload.sellout_count))
  const limitCount = Number(payload && (payload.limitCount ?? payload.limit_count))
  itemCounts.value = {
    sellout: Number.isFinite(selloutCount)
      ? selloutCount
      : rows.filter((item) => itemStatus(item) === 'soldout').length,
    limit: Number.isFinite(limitCount) ? limitCount : rows.filter((item) => itemStatus(item) === 'limit').length,
  }
  if (payload && payload.station) {
    const id = String(payload.station)
    currentStation.value = id
    const label = payload.stationLabel ? String(payload.stationLabel) : ''
    if (label) {
      stationLabel.value = label
      mergeStations([{ id, label }])
    }
  } else if (payload && payload.stationLabel) {
    stationLabel.value = String(payload.stationLabel)
  }
  if (payload) mergeStations(payload.stations)
}

function applyMethodsPayload(payload) {
  methods.value = payload && Array.isArray(payload.methods) ? payload.methods : []
  const byId = {}
  const sellouts = payload && Array.isArray(payload.sellouts) ? payload.sellouts : []
  for (const row of sellouts) {
    if (!row) continue
    const id = row.methodId ?? row.method_id ?? row.id
    if (id !== null && id !== undefined && id !== '') byId[String(id)] = row
  }
  methodSellouts.value = byId
  const count = Number(payload && (payload.sellout_count ?? payload.selloutCount))
  methodSelloutCount.value = Number.isFinite(count)
    ? count
    : methods.value.filter((method) => methodIsSoldout(method)).length
  // 后端这个锚点用的是下划线键（`max_modify_time`），camel 那版只是兜底。
  const anchor = payload && (payload.max_modify_time ?? payload.maxModifyTime)
  methodMaxModifyTime.value = anchor ? String(anchor) : ''
}

async function loadItems({ quiet = false } = {}) {
  if (quiet) refreshing.value = true
  else loading.value = true
  try {
    const payload = await api.get(
      POS_ITEMS_ENDPOINT,
      currentStation.value ? { station: currentStation.value } : undefined,
    )
    applyItemsPayload(payload)
    loadError.value = ''
  } catch (error) {
    if (!quiet) items.value = []
    loadError.value = errorMessage(error)
  } finally {
    if (quiet) refreshing.value = false
    else loading.value = false
  }
}

async function loadMethods({ quiet = false } = {}) {
  if (quiet) refreshing.value = true
  else loading.value = true
  try {
    const payload = await api.get(POS_METHODS_ENDPOINT)
    applyMethodsPayload(payload)
  } catch (error) {
    if (!quiet) methods.value = []
    loadError.value = errorMessage(error)
  } finally {
    if (quiet) refreshing.value = false
    else loading.value = false
  }
}

async function loadAll({ quiet = false } = {}) {
  if (!stationChoices.value.length) await resolveStations()
  if (!currentStation.value) {
    loadError.value = '还没取到档口清单，暂时无法加载菜品状态。'
    return
  }
  loadError.value = ''
  await Promise.all([loadItems({ quiet }), loadMethods({ quiet })])
}

async function selectStation(id) {
  if (!id || id === currentStation.value || loading.value || refreshing.value) return
  stationLabel.value = ''
  items.value = []
  methods.value = []
  methodSellouts.value = {}
  itemCounts.value = { sellout: 0, limit: 0 }
  methodSelloutCount.value = 0
  currentStation.value = id
  await loadAll()
}

function itemStatus(item) {
  if (item && item.sellout) return 'soldout'
  if (item && item.limit) return 'limit'
  return 'onsale'
}

function formatPrice(value) {
  const price = Number(value)
  if (!Number.isFinite(price)) return ''
  return Number.isInteger(price) ? `¥${price}` : `¥${price.toFixed(2)}`
}

function itemMeta(item) {
  const parts = []
  if (item && item.code !== null && item.code !== undefined && item.code !== '') parts.push(String(item.code))
  const price = formatPrice(item && item.price)
  if (price) parts.push(price)
  return parts.join(' · ')
}

function selloutPeriodText(sellout) {
  if (!sellout) return ''
  if (sellout.typeLabel) return String(sellout.typeLabel)
  const type = Number(sellout.type)
  return SELLOUT_TYPE_LABELS[type] || ''
}

function itemDetail(item) {
  if (item && item.sellout) {
    const period = selloutPeriodText(item.sellout)
    const reason = item.sellout.reasonLabel || '售罄'
    return period ? `${period} · ${reason}` : reason
  }
  if (item && item.limit) {
    const rest = Number(item.limit.restQuantity)
    return Number.isFinite(rest) ? `剩 ${rest} 份 · 当前营业日` : '已限量 · 当前营业日'
  }
  return '当前营业日 · 无限制'
}

/** 永久沽清在设计稿里是红字（与「剩 3 份」那种普通说明区分开）。 */
function itemDetailIsPermanent(item) {
  if (!item || !item.sellout) return false
  if (Number(item.sellout.type) === SELLOUT_TYPE_PERMANENT) return true
  return itemDetail(item).startsWith('永久')
}

function methodName(method) {
  if (!method) return ''
  return String(method.name ?? method.methodName ?? method.label ?? method.id ?? '')
}

function methodCodeText(method) {
  const code = method && method.code
  return code === null || code === undefined || code === '' ? '—' : String(code)
}

function methodSelloutRecord(method) {
  if (!method) return null
  return methodSellouts.value[String(method.id)] || null
}

function methodIsSoldout(method) {
  if (!method) return false
  return Boolean(method.isSellout) || Boolean(methodSelloutRecord(method))
}

function methodSelloutType(method) {
  const record = methodSelloutRecord(method) || {}
  const type = Number(record.type ?? record.selloutType ?? (method && (method.type ?? method.selloutType)))
  return Number.isFinite(type) ? type : 0
}

/** 做法卡的副行：已沽清显示时长（拿不到就写「已沽清」），可用显示编码。 */
function methodStateText(method) {
  if (!methodIsSoldout(method)) return methodCodeText(method)
  const record = methodSelloutRecord(method) || {}
  const label = record.typeLabel || (record && record.type_label) || (method && method.typeLabel)
  if (label) return String(label)
  return SELLOUT_TYPE_LABELS[methodSelloutType(method)] || '已沽清'
}

function isBusy(key) {
  return busyKey.value === key
}

function openDialog(kind, target, title) {
  dialog.kind = kind
  dialog.target = target
  dialogTarget.value = target
  dialog.title = title
  dialog.error = ''
  dialog.open = true
}

function closeDialog() {
  if (saving.value) return
  dialog.open = false
  dialogTarget.value = null
  dialog.error = ''
}

function openItemSellout(item) {
  if (!canWrite.value) return
  const type = Number(item && item.sellout && item.sellout.type)
  form.selloutType = String(Number.isFinite(type) && type ? type : SELLOUT_TYPE_BUSINESS_DAY)
  openDialog('item-sellout', item, `${item.sellout ? '修改沽清' : '沽清'} · ${item.name}`)
}

function openItemLimit(item) {
  if (!canWrite.value) return
  const rest = Number(item && item.limit && item.limit.restQuantity)
  form.restQuantity = Number.isFinite(rest) && rest > 0 ? Math.floor(rest) : DEFAULT_LIMIT_REST
  openDialog('item-limit', item, `${item.limit ? '改份数' : '限量'} · ${item.name}`)
}

function openMethodSellout(method) {
  if (!canWrite.value) return
  const type = methodSelloutType(method)
  form.selloutType = String(type > 0 ? type : SELLOUT_TYPE_BUSINESS_DAY)
  openDialog('method-sellout', method, `${methodIsSoldout(method) ? '修改沽清' : '沽清'} · ${methodName(method)}`)
}

/** 写操作的共同收尾：`confirmed:false` 一律提示「服务端未确认」并重拉。 */
function afterWrite(result, successText) {
  if (result && result.confirmed === false) flash('服务端未确认，已重新拉取状态', 'warn')
  else flash(successText)
}

async function runItemWrite(item, endpoint, body, successText) {
  if (!canWrite.value) return
  busyKey.value = `item:${item.itemId}`
  try {
    const result = await api.post(endpoint, body)
    afterWrite(result, successText)
    await loadAll({ quiet: true })
  } catch (error) {
    flash(errorMessage(error), 'warn')
  } finally {
    busyKey.value = ''
  }
}

function clearItemSellout(item) {
  return runItemWrite(item, POS_SELLOUT_ENDPOINT, { item_ids: [item.itemId], sellout: false }, `${item.name} 已解除沽清`)
}

function clearItemLimit(item) {
  return runItemWrite(item, POS_LIMIT_ENDPOINT, { item_ids: [item.itemId], limit: false }, `${item.name} 已解除限量`)
}

async function clearMethodSellout(method) {
  if (!canWrite.value) return
  busyKey.value = `method:${method.id}`
  try {
    const result = await api.post(POS_METHOD_SELLOUT_ENDPOINT, {
      method_ids: [String(method.id)],
      sellout: false,
    })
    afterWrite(result, `${methodName(method)} 已解除沽清`)
    await loadAll({ quiet: true })
  } catch (error) {
    flash(errorMessage(error), 'warn')
  } finally {
    busyKey.value = ''
  }
}

function dialogSuccessText(target) {
  if (dialog.kind === 'item-limit') return `${target.name} 已限量 ${Number(form.restQuantity)} 份`
  if (dialog.kind === 'method-sellout') return `${methodName(target)} 已沽清`
  return `${target.name} 已沽清`
}

async function confirmDialog() {
  if (saving.value || !dialogTarget.value || !canWrite.value) return
  const target = dialogTarget.value
  const selloutType = Number(form.selloutType) || SELLOUT_TYPE_BUSINESS_DAY
  saving.value = true
  dialog.error = ''
  try {
    let result = null
    if (dialog.kind === 'item-sellout') {
      result = await api.post(POS_SELLOUT_ENDPOINT, {
        item_ids: [target.itemId],
        sellout: true,
        reason_id: DEFAULT_REASON_ID,
        sellout_type: selloutType,
      })
    } else if (dialog.kind === 'item-limit') {
      const quantity = Number(form.restQuantity)
      if (!Number.isFinite(quantity) || quantity < 1) {
        dialog.error = '可售份数至少填 1 份'
        return
      }
      result = await api.post(POS_LIMIT_ENDPOINT, {
        item_ids: [target.itemId],
        limit: true,
        rest_quantity: Math.floor(quantity),
      })
    } else if (dialog.kind === 'method-sellout') {
      result = await api.post(POS_METHOD_SELLOUT_ENDPOINT, {
        method_ids: [String(target.id)],
        sellout: true,
        sellout_type: selloutType,
      })
    } else {
      return
    }
    afterWrite(result, dialogSuccessText(target))
    dialog.open = false
    dialogTarget.value = null
    await loadAll({ quiet: true })
  } catch (error) {
    dialog.error = errorMessage(error)
  } finally {
    saving.value = false
  }
}

function reload() {
  return loadAll({ quiet: true })
}

onMounted(() => {
  void identityStore.refresh()
  void loadAll()
})
</script>

<template>
  <section class="ps">
    <header class="ps-head">
      <div class="ps-heading">
        <p class="ps-kicker">备货计划 · 状态</p>
        <h1 class="ps-title">菜品状态</h1>
        <p class="ps-sub">
          <span>{{ stationName }}</span>
          <span v-if="methodMaxModifyTime">做法可改到 {{ methodMaxModifyTime }}</span>
        </p>
      </div>
      <p v-if="!canWrite" class="ps-readonly">只读 · 当前账号没有「菜品状态」能力</p>
    </header>

    <div v-if="loadError" class="ps-error" role="alert">
      <span>{{ loadError }}</span>
      <button type="button" class="ps-btn" @click="reload">重试</button>
    </div>
    <p v-if="notice" class="ps-notice" :class="`is-${noticeTone}`" role="status">{{ notice }}</p>

    <div class="ps-filters">
      <div v-if="stationChoices.length > 1" class="ps-chips" role="group" aria-label="档口筛选">
        <button
          v-for="station in stationChoices"
          :key="station.id"
          type="button"
          class="ps-chip"
          :aria-pressed="station.id === currentStation"
          :disabled="loading || refreshing"
          @click="selectStation(station.id)"
        >
          {{ station.label }}
        </button>
      </div>
      <span v-else-if="stationChoices.length === 1" class="ps-chip is-static">{{ stationChoices[0].label }}</span>
      <span class="ps-count">{{ loading ? '加载中…' : `本档口 ${items.length} 道菜` }}</span>
    </div>

    <div class="ps-summary" role="group" aria-label="菜品状态统计">
      <span class="ps-sum is-sellout">已沽清<b>{{ stats.soldout }}</b></span>
      <span class="ps-sum is-limit">已限量<b>{{ stats.limit }}</b></span>
      <span class="ps-sum is-ok">在售<b>{{ stats.onsale }}</b></span>
    </div>

    <p v-if="loading" class="ps-empty">正在加载菜品状态…</p>
    <p v-else-if="!items.length && !loadError" class="ps-empty">这个档口暂时没有菜品。</p>
    <div v-else class="ps-list">
      <article
        v-for="item in items"
        :key="item.itemId"
        class="ps-dish"
        :data-state="itemStatus(item)"
        :data-item-id="item.itemId"
      >
        <div class="ps-dish-top">
          <span class="ps-dish-name">{{ item.name }}</span>
          <span v-if="itemMeta(item)" class="ps-dish-code">{{ itemMeta(item) }}</span>
        </div>
        <span class="ps-pill" :class="`is-${itemStatus(item)}`">{{ ITEM_STATUS_LABELS[itemStatus(item)] }}</span>
        <p class="ps-dish-detail" :class="{ 'is-permanent': itemDetailIsPermanent(item) }">{{ itemDetail(item) }}</p>
        <div v-if="canWrite" class="ps-acts">
          <template v-if="itemStatus(item) === 'soldout'">
            <button type="button" class="ps-btn" :disabled="isBusy(`item:${item.itemId}`)" @click="openItemSellout(item)">
              修改
            </button>
            <button
              type="button"
              class="ps-btn is-danger"
              :disabled="isBusy(`item:${item.itemId}`)"
              @click="clearItemSellout(item)"
            >
              解除
            </button>
          </template>
          <template v-else-if="itemStatus(item) === 'limit'">
            <button type="button" class="ps-btn" :disabled="isBusy(`item:${item.itemId}`)" @click="openItemLimit(item)">
              改份数
            </button>
            <button
              type="button"
              class="ps-btn is-danger"
              :disabled="isBusy(`item:${item.itemId}`)"
              @click="clearItemLimit(item)"
            >
              解除
            </button>
          </template>
          <template v-else>
            <button
              type="button"
              class="ps-btn is-primary"
              :disabled="isBusy(`item:${item.itemId}`)"
              @click="openItemSellout(item)"
            >
              沽清
            </button>
            <button type="button" class="ps-btn" :disabled="isBusy(`item:${item.itemId}`)" @click="openItemLimit(item)">
              限量
            </button>
          </template>
        </div>
      </article>
    </div>

    <section class="ps-methods" aria-labelledby="ps-methods-title">
      <div class="ps-sub-head">
        <h2 id="ps-methods-title">做法</h2>
        <span>整店生效 · {{ methodSelloutCount }} 项已沽清</span>
      </div>
      <p v-if="!methods.length" class="ps-empty">还没有做法数据。</p>
      <div v-else class="ps-methods-grid">
        <article
          v-for="method in methods"
          :key="method.id"
          class="ps-method"
          :data-state="methodIsSoldout(method) ? 'soldout' : 'onsale'"
          :data-method-id="method.id"
        >
          <div class="ps-method-top">
            <span class="ps-method-name">{{ methodName(method) }}</span>
            <span class="ps-pill" :class="methodIsSoldout(method) ? 'is-soldout' : 'is-onsale'">
              {{ methodIsSoldout(method) ? '已沽清' : '可用' }}
            </span>
          </div>
          <p class="ps-method-state" :class="{ 'is-permanent': methodIsSoldout(method) && methodStateText(method) === '永久' }">
            {{ methodStateText(method) }}
          </p>
          <div v-if="canWrite" class="ps-method-acts">
            <template v-if="methodIsSoldout(method)">
              <button
                type="button"
                class="ps-btn"
                :disabled="isBusy(`method:${method.id}`)"
                @click="openMethodSellout(method)"
              >
                修改
              </button>
              <button
                type="button"
                class="ps-btn is-danger"
                :disabled="isBusy(`method:${method.id}`)"
                @click="clearMethodSellout(method)"
              >
                解除
              </button>
            </template>
            <button
              v-else
              type="button"
              class="ps-btn is-primary"
              :disabled="isBusy(`method:${method.id}`)"
              @click="openMethodSellout(method)"
            >
              沽清
            </button>
          </div>
        </article>
      </div>
    </section>

    <div v-if="dialog.open" class="ps-mask" @click.self="closeDialog">
      <section class="ps-dialog" role="dialog" aria-modal="true" :aria-label="dialog.title">
        <header class="ps-dialog-head">
          <h2>{{ dialog.title }}</h2>
          <button type="button" class="ps-dialog-close" aria-label="关闭" @click="closeDialog"></button>
        </header>
        <div class="ps-dialog-body">
          <template v-if="dialog.kind === 'item-limit'">
            <div class="ps-field">
              <span class="ps-field-label">可售份数</span>
              <LuyunNumberInput v-model="form.restQuantity" :min="1" :max="9999" />
              <p class="ps-field-hint">改份数会把当前营业日的剩余可售份数改成这个数。</p>
            </div>
          </template>
          <template v-else>
            <div class="ps-field">
              <span class="ps-field-label">沽清时长</span>
              <LuyunRadioGroup
                v-model="form.selloutType"
                :options="SELLOUT_TYPE_OPTIONS"
                orientation="horizontal"
                name="ps-sellout-type"
                class="ps-type-group"
              />
            </div>
            <div v-if="dialog.kind === 'item-sellout'" class="ps-field">
              <span class="ps-field-label">沽清原因</span>
              <p class="ps-static">售罄</p>
            </div>
          </template>
          <p v-if="dialog.error" class="ps-dialog-error" role="alert">{{ dialog.error }}</p>
        </div>
        <footer class="ps-dialog-foot">
          <button type="button" class="ps-btn" :disabled="saving" @click="closeDialog">取消</button>
          <button type="button" class="ps-btn is-primary" :disabled="saving" @click="confirmDialog">
            {{ saving ? '提交中…' : dialogConfirmLabel }}
          </button>
        </footer>
      </section>
    </div>
  </section>
</template>

<style scoped>
.ps {
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
  width: 100%;
  max-width: 1080px;
  margin: 0 auto;
  padding: var(--sp-2) var(--sp-3) var(--sp-8);
  color: var(--ink);
}

/* ---- 页头 ---- */
.ps-head {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: var(--sp-3);
  flex-wrap: wrap;
}
.ps-heading {
  min-width: 0;
}
.ps-kicker {
  margin: 0;
  font-size: var(--fs-12);
  color: var(--ink-faint);
  letter-spacing: var(--ls-2);
}
.ps-title {
  margin: 2px 0 0;
  font-size: var(--fs-20);
  font-weight: 600;
}
.ps-sub {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-2);
  margin: 4px 0 0;
  font-size: var(--fs-12);
  color: var(--ink-faint);
  font-variant-numeric: tabular-nums;
}
.ps-readonly {
  margin: 0;
  padding: 4px 10px;
  border: 1px solid var(--line-control);
  border-radius: var(--r-full);
  color: var(--ink-faint);
  font-size: var(--fs-12);
}

/* ---- 提示条 ---- */
.ps-error {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  padding: var(--sp-2) var(--sp-3);
  border: var(--edge-w) solid var(--danger);
  border-radius: var(--r-1);
  background: var(--danger-soft);
  font-size: var(--fs-13);
}
.ps-error span {
  flex: 1;
  min-width: 0;
}
.ps-notice {
  margin: 0;
  padding: var(--sp-2) var(--sp-3);
  border: var(--edge-w) solid var(--edge);
  border-radius: var(--r-1);
  background: var(--surface-0);
  box-shadow: var(--paper-shadow-sm);
  font-size: var(--fs-13);
}
.ps-notice.is-warn {
  border-color: var(--warn);
  background: var(--warn-soft);
}

/* ---- 档口筛选行 ---- */
.ps-filters {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
}
.ps-chips {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-2);
}
.ps-chip {
  min-height: var(--tap);
  padding: 0 var(--sp-3);
  border: var(--edge-w) solid var(--edge);
  border-radius: var(--r-full);
  background: var(--surface-1);
  color: var(--ink-dim);
  font: inherit;
  font-size: var(--fs-13);
  box-shadow: var(--paper-shadow-sm);
  cursor: pointer;
}
.ps-chip[aria-pressed='true'] {
  border-color: var(--action);
  background: var(--action-soft);
  color: var(--action);
  font-weight: 600;
}
.ps-chip.is-static {
  display: inline-flex;
  align-items: center;
  cursor: default;
}
.ps-count {
  margin-left: auto;
  font-size: var(--fs-12);
  color: var(--ink-faint);
  font-variant-numeric: tabular-nums;
}

/* ---- 统计条 ---- */
.ps-summary {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-4);
  padding: var(--sp-2) var(--sp-3);
  border: 1px solid var(--line);
  border-radius: var(--r-1);
  background: var(--surface-2);
  font-size: var(--fs-12);
  color: var(--ink-dim);
}
.ps-sum b {
  margin-left: 4px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}
.ps-sum.is-sellout b {
  color: var(--danger-bright);
}
.ps-sum.is-limit b {
  color: var(--action);
}
.ps-sum.is-ok b {
  color: var(--ink);
}

.ps-empty {
  margin: 0;
  padding: var(--sp-4);
  border: 1px dashed var(--line-control);
  border-radius: var(--r-1);
  color: var(--ink-faint);
  font-size: var(--fs-13);
  text-align: center;
}

/* ---- 菜品长条卡 ---- */
.ps-list {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
}
.ps-dish {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  padding: var(--sp-3) var(--sp-4);
  border: var(--edge-w) solid var(--edge);
  border-radius: var(--r-1);
  background: var(--surface-0);
  box-shadow: var(--paper-shadow-sm);
}
.ps-dish[data-state='soldout'] {
  border-color: var(--danger);
}
.ps-dish[data-state='limit'] {
  border-color: var(--action);
}
.ps-dish-top {
  display: flex;
  align-items: baseline;
  gap: var(--sp-2);
  flex: 1 1 260px;
  min-width: 0;
}
.ps-dish-name {
  font-size: var(--fs-14);
  font-weight: 600;
}
.ps-dish-code {
  color: var(--ink-faint);
  font-size: var(--fs-12);
  font-variant-numeric: tabular-nums;
}
.ps-pill {
  flex: none;
  padding: 2px 10px;
  border: 1px solid var(--line);
  border-radius: var(--r-full);
  background: var(--surface-2);
  color: var(--ink-dim);
  font-size: var(--fs-12);
  font-weight: 600;
}
.ps-pill.is-soldout {
  border-color: var(--danger);
  background: var(--danger-soft);
  color: var(--danger-bright);
}
.ps-pill.is-limit {
  border-color: var(--action);
  background: var(--action-soft);
  color: var(--action);
}
.ps-pill.is-onsale {
  border-color: var(--line-control);
  background: var(--surface-2);
  color: var(--ink-dim);
}
.ps-dish-detail {
  flex: 0 1 auto;
  min-width: 170px;
  margin: 0;
  color: var(--ink-dim);
  font-size: var(--fs-12);
  font-variant-numeric: tabular-nums;
}
.ps-dish-detail.is-permanent {
  color: var(--danger-bright);
  font-weight: 600;
}
.ps-acts {
  display: flex;
  gap: var(--sp-2);
  margin-left: auto;
  flex: none;
}

/* ---- 按钮（工作台纸风：2px 墨框 + 硬阴影） ---- */
.ps-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-height: var(--tap);
  padding: 0 var(--sp-3);
  border: var(--edge-w) solid var(--edge);
  border-radius: var(--r-1);
  background: var(--surface-1);
  color: var(--ink);
  font: inherit;
  font-size: var(--fs-13);
  cursor: pointer;
}
.ps-btn.is-primary {
  border-color: var(--edge);
  background: var(--action);
  color: var(--action-ink);
  font-weight: 600;
}
.ps-btn.is-danger {
  border-color: var(--danger);
  color: var(--danger-bright);
}
.ps-btn:disabled {
  opacity: 0.5;
  cursor: default;
}

/* ---- 做法区 ---- */
.ps-sub-head {
  display: flex;
  align-items: baseline;
  gap: var(--sp-2);
  margin: var(--sp-6) 0 var(--sp-2);
}
.ps-sub-head h2 {
  margin: 0;
  font-size: var(--fs-16);
  font-weight: 600;
}
.ps-sub-head span {
  color: var(--ink-faint);
  font-size: var(--fs-12);
}
.ps-methods-grid {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: var(--sp-2);
}
.ps-method {
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
  padding: var(--sp-3);
  border: var(--edge-w) solid var(--edge);
  border-radius: var(--r-1);
  background: var(--surface-2);
  box-shadow: var(--paper-shadow-sm);
}
.ps-method[data-state='soldout'] {
  border-color: var(--danger);
  background: var(--surface-0);
}
.ps-method-top {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
}
.ps-method-name {
  font-size: var(--fs-14);
  font-weight: 600;
}
.ps-method-top .ps-pill {
  margin-left: auto;
}
.ps-method-state {
  margin: 0;
  color: var(--ink-faint);
  font-size: var(--fs-12);
  font-variant-numeric: tabular-nums;
}
.ps-method-state.is-permanent {
  color: var(--danger-bright);
  font-weight: 600;
}
.ps-method-acts {
  display: flex;
  gap: var(--sp-2);
  margin-top: auto;
  padding-top: var(--sp-1);
}
.ps-method-acts .ps-btn {
  flex: 1;
  padding: 0 var(--sp-1);
}

/* ---- 确认弹层 ---- */
.ps-mask {
  position: fixed;
  inset: 0;
  z-index: var(--z-dialog);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: var(--sp-4);
  background: var(--scrim);
}
.ps-dialog {
  display: flex;
  flex-direction: column;
  width: min(440px, 100%);
  max-height: 92vh;
  overflow-y: auto;
  border: var(--edge-w) solid var(--edge);
  border-radius: var(--r-2);
  background: var(--surface-0);
  box-shadow: var(--paper-shadow);
}
.ps-dialog-head {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  padding: var(--sp-3) var(--sp-4);
  border-bottom: 1px solid var(--line);
}
.ps-dialog-head h2 {
  margin: 0;
  font-size: var(--fs-16);
  font-weight: 600;
}
.ps-dialog-close {
  position: relative;
  margin-left: auto;
  width: var(--tap);
  height: var(--tap);
  padding: 0;
  border: 0;
  border-radius: var(--r-0);
  background: transparent;
  cursor: pointer;
}
.ps-dialog-close::before,
.ps-dialog-close::after {
  content: '';
  position: absolute;
  left: 50%;
  top: 50%;
  width: 14px;
  height: 2px;
  border-radius: 2px;
  background: var(--ink-dim);
}
.ps-dialog-close::before {
  transform: translate(-50%, -50%) rotate(45deg);
}
.ps-dialog-close::after {
  transform: translate(-50%, -50%) rotate(-45deg);
}
.ps-dialog-body {
  display: flex;
  flex-direction: column;
  gap: var(--sp-4);
  padding: var(--sp-4);
}
.ps-field {
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
}
.ps-field-label {
  font-size: var(--fs-11);
  color: var(--ink-faint);
  letter-spacing: var(--ls-2);
}
.ps-field-hint {
  margin: 0;
  font-size: var(--fs-12);
  color: var(--ink-faint);
}
/* 沽清原因目前只有一个值（售罄），不做可点控件：画成设计稿里「已选中」的那颗分段按钮，
 * 让它读起来是只读结论，不是输入框。 */
.ps-static {
  margin: 0;
  padding: 9px var(--sp-3);
  border: 1px solid transparent;
  border-radius: var(--r-1);
  background: var(--action-soft);
  color: var(--action);
  font-size: var(--fs-12);
  font-weight: 600;
}
.ps-dialog-error {
  margin: 0;
  color: var(--danger-bright);
  font-size: var(--fs-12);
}
.ps-dialog-foot {
  display: flex;
  justify-content: flex-end;
  gap: var(--sp-2);
  padding: var(--sp-3) var(--sp-4);
  border-top: 1px solid var(--line);
}

/* 三段式单选：仍是自绘的 `LuyunRadioGroup`，这里只把它排成设计稿那种等宽分段。 */
.ps-type-group {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--sp-2);
}
.ps-type-group :deep(.luyun-radio-row) {
  justify-content: center;
  min-height: var(--tap);
  padding: 0 var(--sp-1);
  border: var(--edge-w) solid var(--line-control);
  border-radius: var(--r-1);
  background: var(--surface-1);
}
.ps-type-group :deep(.luyun-radio-row:has(.luyun-radio[data-state='checked'])) {
  border-color: var(--action);
  background: var(--action-soft);
  font-weight: 600;
}

@media (max-width: 720px) {
  .ps {
    padding: var(--sp-2) 0 var(--sp-6);
  }
  .ps-head {
    align-items: flex-start;
  }
  .ps-readonly {
    width: 100%;
  }
  .ps-count {
    margin-left: 0;
    width: 100%;
  }
  .ps-dish {
    flex-wrap: wrap;
    align-items: flex-start;
  }
  .ps-dish-top {
    flex: 1 1 100%;
  }
  .ps-dish-detail {
    flex: 1 1 100%;
    min-width: 0;
  }
  .ps-acts {
    width: 100%;
    margin-left: 0;
  }
  .ps-acts .ps-btn {
    flex: 1;
  }
  .ps-methods-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .ps-mask {
    align-items: flex-end;
    padding: 0;
  }
  .ps-dialog {
    width: 100%;
    max-height: 88vh;
    border-radius: var(--r-2) var(--r-2) 0 0;
  }
}
</style>
