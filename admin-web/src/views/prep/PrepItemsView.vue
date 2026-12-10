<script setup>
import { computed, onMounted, reactive, ref } from 'vue'
import { api } from '../../api/client'
import { workbenchDocumentTitle } from '../../utils/workbenchCopy'
import LuyunSelect from '../../components/ui/LuyunSelect.vue'
import LuyunCheckbox from '../../components/ui/LuyunCheckbox.vue'
import { HORIZON_OPTIONS, horizonLabel } from '../../utils/prepPlanCopy'

/**
 * 备货品主数据（2026-10-27）。
 *
 * 备货计划按「备货品」出清单、换算规则按「备货品」算系数，但主数据本身一直只能从
 * 数据管理那张裸表里改。这一页补上维护面：列表（含停用的品）+ 就地编辑
 * 名称 / 单位 / 岗位 / 分类 / 时间跨度 / 备注 / 启用。
 *
 * 分类是用户可见的那一个下拉：内置「半成品 / 原料」决定计算口径（`kind`），
 * 自定义分类保留该品原来的 `kind`。岗位决定档口（`POSITION_STATION_MAP`），
 * 档口也不单独填。
 */

workbenchDocumentTitle('备货品')

const KIND_LABEL = { made: '半成品', bought: '原料' }

const items = ref([])
const categories = ref([])
const loading = ref(true)
const errorText = ref('')
const keyword = ref('')
const positionFilter = ref('')
const categoryFilter = ref('')
const statusFilter = ref('')
// 「没有换算规则」是个可点的筛选：手机档把规则数列收掉了，缺口只能靠这个入口找。
const missingOnly = ref(false)

const editing = ref(null)
const form = reactive({
  item_name: '',
  unit: '',
  position: '',
  category: '半成品',
  horizon_hours: '24',
  active: true,
  notes: '',
})
const saving = ref(false)
const formError = ref('')

// 编辑弹窗里就地新建分类：不打断当前保存流程，建完直接把新名字选上。
const newCategoryOpen = ref(false)
const newCategoryName = ref('')
const creatingCategory = ref(false)
const categoryError = ref('')

// 分类管理弹窗：内置分类只读；自定义分类可改名、调顺序、停用，有品在用时不能删。
const managingCategories = ref(false)
const categoryDrafts = ref([])
const categoryBusyId = ref(null)
const categoryManagerError = ref('')
const managerNewName = ref('')

const positions = computed(() => {
  const seen = new Set()
  for (const row of items.value) {
    if (row.position) seen.add(row.position)
  }
  return [...seen].sort((a, b) => a.localeCompare(b, 'zh-CN'))
})

const positionFilterChoices = computed(() => [
  { value: '', label: '全部岗位' },
  ...positions.value.map((position) => ({ value: position, label: position })),
])
const positionFormChoices = computed(() => [
  { value: '', label: '— 未定 —' },
  ...positions.value.map((position) => ({ value: position, label: position })),
])
// 分类选项以分类表为准；表还没读到时至少给出内置两类，编辑弹窗不至于空着。
// 停用的分类只在「当前就选着它」时可保留，别的品不能改选过去。
const categoryNames = computed(() => {
  const names = []
  const seen = new Set()
  const add = (name) => {
    const value = String(name || '').trim()
    if (!value || seen.has(value)) return
    seen.add(value)
    names.push(value)
  }
  for (const row of categories.value) add(row.name)
  for (const row of items.value) add(row.category || KIND_LABEL[row.kind])
  return names
})
const categoryFilterChoices = computed(() => [
  { value: '', label: '全部分类' },
  ...categoryNames.value.map((name) => ({ value: name, label: name })),
])
const categoryFormChoices = computed(() => {
  const rows = categories.value.length
    ? categories.value
    : [
        { name: '半成品', active: true },
        { name: '原料', active: true },
      ]
  const options = rows.map((row) => ({
    value: row.name,
    label: row.active ? row.name : `${row.name}（已停用）`,
    disabled: !row.active && row.name !== form.category,
  }))
  for (const name of categoryNames.value) {
    if (!options.some((option) => option.value === name)) {
      options.push({ value: name, label: name })
    }
  }
  if (form.category && !options.some((option) => option.value === form.category)) {
    options.push({
      value: form.category,
      label: `${form.category}（已停用）`,
      disabled: true,
    })
  }
  return options
})
// 时间跨度按字符串进出：LuyunSelect 的 modelValue 与选项 value 要同一个类型。
const horizonFormChoices = HORIZON_OPTIONS.map((option) => ({
  value: String(option.hours),
  label: option.label,
}))
const statusFilterChoices = [
  { value: '', label: '全部状态' },
  { value: 'active', label: '在用' },
  { value: 'inactive', label: '已停用' },
]

const counts = computed(() => ({
  total: items.value.length,
  active: items.value.filter((row) => row.active).length,
  unused: items.value.filter((row) => row.active && !row.rule_count).length,
}))

const filtered = computed(() => {
  const text = keyword.value.trim().toLowerCase()
  return items.value.filter((row) => {
    if (text && !row.item_name.toLowerCase().includes(text)) return false
    if (positionFilter.value && (row.position || '') !== positionFilter.value) return false
    const rowCategory = row.category || KIND_LABEL[row.kind] || ''
    if (categoryFilter.value && rowCategory !== categoryFilter.value) return false
    if (statusFilter.value === 'active' && !row.active) return false
    if (statusFilter.value === 'inactive' && row.active) return false
    if (missingOnly.value && row.rule_count) return false
    return true
  })
})

async function load({ silent = false } = {}) {
  if (!silent) loading.value = true
  errorText.value = ''
  try {
    const data = await api.get('/api/semi-rules/prep-items/manage')
    items.value = data.items || []
  } catch (err) {
    errorText.value = err.message || '备货品清单读不出来'
  } finally {
    if (!silent) loading.value = false
  }
}

async function loadCategories() {
  try {
    const data = await api.get('/api/semi-rules/prep-item-categories', {
      include_inactive: true,
    })
    categories.value = data.categories || []
  } catch (err) {
    // 分类表读不到时还可用内置两类，页面不至于打不开；错误留在分类管理里看。
    categoryError.value = err.message || '分类读不出来'
  }
}

async function reloadAll() {
  await Promise.all([load({ silent: true }), loadCategories()])
}

function startEdit(row) {
  editing.value = row
  form.item_name = row.item_name
  form.unit = row.unit
  form.position = row.position
  form.category = row.category || KIND_LABEL[row.kind] || '半成品'
  form.horizon_hours = String(row.horizon_hours || 24)
  form.active = row.active
  form.notes = row.notes
  formError.value = ''
  newCategoryOpen.value = false
  newCategoryName.value = ''
  categoryError.value = ''
}

function closeEdit() {
  if (saving.value) return
  editing.value = null
  formError.value = ''
}

async function removeItem() {
  if (saving.value || !editing.value) return
  const row = editing.value
  const impact = row.rule_count
    ? `它被 ${row.rule_count} 条换算规则引用：删掉后那些规则会变成「未对准备货品」，不再产生备货建议。\n已经算过的备货记录会保留。`
    : '目前没有换算规则引用它。'
  const ok = window.confirm(`删除备货品「${row.item_name}」？\n${impact}`)
  if (!ok) return
  saving.value = true
  formError.value = ''
  try {
    await api.delete(`/api/semi-rules/prep-items/${row.id}`)
    items.value = items.value.filter((item) => item.id !== row.id)
    editing.value = null
  } catch (err) {
    formError.value = err.message || '删除失败'
  } finally {
    saving.value = false
  }
}

async function save() {
  if (saving.value || !editing.value) return
  const name = form.item_name.trim()
  if (!name) {
    formError.value = '名称不能为空'
    return
  }
  const category = form.category.trim()
  if (!category) {
    formError.value = '分类不能为空'
    return
  }
  saving.value = true
  formError.value = ''
  try {
    const data = await api.patch(`/api/semi-rules/prep-items/${editing.value.id}`, {
      item_name: name,
      unit: form.unit.trim(),
      position: form.position,
      category,
      horizon_hours: Number(form.horizon_hours),
      active: form.active,
      notes: form.notes.trim(),
    })
    const next = data.item
    items.value = items.value.map((row) => (row.id === next.id ? { ...row, ...next } : row))
    editing.value = null
  } catch (err) {
    formError.value = err.message || '保存失败'
  } finally {
    saving.value = false
  }
}

/** 新建分类的公共路径：POST 成功后立刻刷新分类选项，调用方负责选中它。 */
async function addCategory(name) {
  const data = await api.post('/api/semi-rules/prep-item-categories', { name })
  await loadCategories()
  return data.category
}

async function createCategory() {
  const name = newCategoryName.value.trim()
  if (!name) {
    categoryError.value = '分类名称不能为空'
    return
  }
  creatingCategory.value = true
  categoryError.value = ''
  try {
    const category = await addCategory(name)
    form.category = category?.name || name
    newCategoryOpen.value = false
    newCategoryName.value = ''
  } catch (err) {
    categoryError.value = err.message || '新建分类失败'
  } finally {
    creatingCategory.value = false
  }
}

async function openCategoryManager() {
  if (!categories.value.length) await loadCategories()
  categoryDrafts.value = categories.value.map((row) => ({
    id: row.id,
    name: row.name,
    kind: row.kind,
    is_builtin: Boolean(row.is_builtin),
    active: Boolean(row.active),
    usage_count: Number(row.usage_count) || 0,
    sort_order: Number(row.sort_order) || 0,
    draft_name: row.name,
    draft_sort: String(row.sort_order ?? 100),
  }))
  managerNewName.value = ''
  categoryManagerError.value = ''
  managingCategories.value = true
}

async function saveCategoryDraft(row) {
  if (row.is_builtin || categoryBusyId.value) return
  const name = row.draft_name.trim()
  if (!name) {
    categoryManagerError.value = '分类名称不能为空'
    return
  }
  const sort = Number(row.draft_sort)
  if (!Number.isInteger(sort) || sort < 0) {
    categoryManagerError.value = '排序要填 0 或正整数'
    return
  }
  const patch = {}
  if (name !== row.name) patch.name = name
  if (sort !== row.sort_order) patch.sort_order = sort
  if (!Object.keys(patch).length) return
  categoryBusyId.value = row.id
  categoryManagerError.value = ''
  try {
    await api.patch(`/api/semi-rules/prep-item-categories/${row.id}`, patch)
    await reloadAll()
    await openCategoryManager()
  } catch (err) {
    categoryManagerError.value = err.message || '保存分类失败'
  } finally {
    categoryBusyId.value = null
  }
}

async function toggleCategory(row) {
  if (row.is_builtin || categoryBusyId.value) return
  categoryBusyId.value = row.id
  categoryManagerError.value = ''
  try {
    await api.patch(`/api/semi-rules/prep-item-categories/${row.id}`, {
      active: !row.active,
    })
    await reloadAll()
    await openCategoryManager()
  } catch (err) {
    categoryManagerError.value = err.message || '改分类状态失败'
  } finally {
    categoryBusyId.value = null
  }
}

async function deleteCategory(row) {
  if (row.is_builtin || row.usage_count || categoryBusyId.value) return
  const ok = window.confirm(`删除分类「${row.name}」？`)
  if (!ok) return
  categoryBusyId.value = row.id
  categoryManagerError.value = ''
  try {
    await api.delete(`/api/semi-rules/prep-item-categories/${row.id}`)
    await reloadAll()
    await openCategoryManager()
  } catch (err) {
    categoryManagerError.value = err.message || '删除分类失败'
  } finally {
    categoryBusyId.value = null
  }
}

async function createCategoryFromManager() {
  const name = managerNewName.value.trim()
  if (!name) {
    categoryManagerError.value = '分类名称不能为空'
    return
  }
  creatingCategory.value = true
  categoryManagerError.value = ''
  try {
    await addCategory(name)
    managerNewName.value = ''
    await reloadAll()
    await openCategoryManager()
  } catch (err) {
    categoryManagerError.value = err.message || '新建分类失败'
  } finally {
    creatingCategory.value = false
  }
}

onMounted(() => {
  void load()
  void loadCategories()
})
</script>

<template>
  <div class="pi">
    <header class="pi-head">
      <div>
        <p class="pi-kicker">备货品 · 主数据</p>
        <h1 class="pi-title">
          备货品清单 <b>{{ counts.total }}</b> 个
        </h1>
        <p class="pi-sub">
          在用 {{ counts.active }} 个 ·
          <button
            type="button"
            class="pi-gap"
            :class="{ 'is-on': missingOnly }"
            :aria-pressed="missingOnly"
            :title="missingOnly ? '取消筛选，看全部备货品' : '只看没有换算规则的备货品（列表里只留这些）'"
            @click="missingOnly = !missingOnly"
          >没有换算规则 {{ counts.unused }} 个</button>
          · 名称、单位、岗位、分类、时间跨度改在这一页，备货计划和换算规则都读它
        </p>
      </div>
      <div class="pi-head-actions">
        <button type="button" class="pi-refresh" @click="openCategoryManager">
          分类管理
        </button>
        <button type="button" class="pi-refresh" @click="load">刷新</button>
      </div>
    </header>

    <div class="pi-toolbar">
      <input
        v-model="keyword"
        class="pi-search"
        type="search"
        placeholder="搜备货品名…"
        aria-label="搜备货品名"
      >
      <div class="pi-filter-wrap">
        <LuyunSelect
          v-model="positionFilter"
          aria-label="按岗位筛选"
          :options="positionFilterChoices"
        />
      </div>
      <div class="pi-filter-wrap pi-filter-wrap-sm">
        <LuyunSelect
          v-model="categoryFilter"
          aria-label="按分类筛选"
          :options="categoryFilterChoices"
        />
      </div>
      <div class="pi-filter-wrap pi-filter-wrap-sm">
        <LuyunSelect
          v-model="statusFilter"
          aria-label="按状态筛选"
          :options="statusFilterChoices"
        />
      </div>
    </div>

    <p v-if="errorText" class="pi-error" role="status">{{ errorText }}</p>
    <p v-else-if="loading" class="pi-empty">正在读备货品清单…</p>
    <p v-else-if="!filtered.length" class="pi-empty">没有符合条件的备货品。</p>

    <ul v-else class="pi-rows">
      <li v-for="row in filtered" :key="row.id" class="pi-row" :class="{ 'is-off': !row.active }">
        <button type="button" class="pi-row-main" @click="startEdit(row)">
          <span class="pi-name">{{ row.item_name }}</span>
          <span class="pi-meta">
            {{ row.position || '未定岗位' }} · {{ row.category || KIND_LABEL[row.kind] || row.kind }}
            <i class="pi-horizon" :class="{ 'is-wide': Number(row.horizon_hours) !== 24 }">
              {{ horizonLabel(row.horizon_hours) }}
            </i>
          </span>
        </button>
        <span class="pi-unit">{{ row.unit || '—' }}</span>
        <span class="pi-rules" :class="{ 'is-none': !row.rule_count }">
          {{ row.rule_count ? `${row.rule_count} 条规则` : '没有规则' }}
        </span>
        <span class="pi-status" :class="{ 'is-off': !row.active }">
          {{ row.active ? '在用' : '已停用' }}
        </span>
        <button type="button" class="pi-edit" @click="startEdit(row)">编辑</button>
      </li>
    </ul>

    <div v-if="editing" class="pi-mask" @click.self="closeEdit">
      <form class="pi-sheet" role="dialog" aria-label="编辑备货品" @submit.prevent="save">
        <header class="pi-sheet-head">
          <h2>编辑备货品</h2>
          <button type="button" class="pi-close" aria-label="关闭" @click="closeEdit">×</button>
        </header>

        <label class="pi-field">
          <span>名称</span>
          <input v-model="form.item_name" class="pi-input" type="text">
        </label>
        <div class="pi-field-row">
          <label class="pi-field">
            <span>单位</span>
            <input v-model="form.unit" class="pi-input" type="text" placeholder="个 / 份 / 斤">
          </label>
          <label class="pi-field">
            <span>岗位</span>
            <LuyunSelect v-model="form.position" aria-label="岗位" :options="positionFormChoices" />
          </label>
        </div>
        <div class="pi-field">
          <span>分类</span>
          <div class="pi-cat-row">
            <div class="pi-cat-select">
              <LuyunSelect v-model="form.category" aria-label="分类" :options="categoryFormChoices" />
            </div>
            <button type="button" class="pi-cat-new" @click="newCategoryOpen = !newCategoryOpen">
              {{ newCategoryOpen ? '收起' : '+ 新分类' }}
            </button>
          </div>
          <div v-if="newCategoryOpen" class="pi-new-cat">
            <input
              v-model="newCategoryName"
              class="pi-input"
              type="text"
              placeholder="新分类名称"
              @keyup.enter.prevent="createCategory"
            >
            <button
              type="button"
              class="pi-cat-create"
              :disabled="creatingCategory"
              @click="createCategory"
            >
              {{ creatingCategory ? '添加中…' : '添加' }}
            </button>
          </div>
          <p v-if="categoryError" class="pi-error" role="status">{{ categoryError }}</p>
        </div>
        <label class="pi-field pi-check">
          <LuyunCheckbox v-model="form.active" />
          <span>在用</span>
        </label>
        <label class="pi-field">
          <span>时间跨度</span>
          <LuyunSelect
            v-model="form.horizon_hours"
            aria-label="时间跨度"
            :options="horizonFormChoices"
          />
        </label>
        <label class="pi-field">
          <span>备注</span>
          <input v-model="form.notes" class="pi-input" type="text" placeholder="选填">
        </label>

        <p v-if="formError" class="pi-error" role="status">{{ formError }}</p>

        <footer class="pi-sheet-foot">
          <button type="button" class="pi-delete" :disabled="saving" @click="removeItem">
            删除
          </button>
          <button type="submit" class="pi-save" :disabled="saving">
            {{ saving ? '保存中…' : '保存' }}
          </button>
          <button type="button" class="pi-cancel" @click="closeEdit">取消</button>
        </footer>
      </form>
    </div>

    <div v-if="managingCategories" class="pi-mask" @click.self="managingCategories = false">
      <section class="pi-sheet pi-sheet-wide" role="dialog" aria-label="分类管理">
        <header class="pi-sheet-head">
          <h2>分类管理</h2>
          <button type="button" class="pi-close" aria-label="关闭" @click="managingCategories = false">×</button>
        </header>
        <p class="pi-cat-hint">
          内置「半成品 / 原料」不能改名、停用或删除。自定义分类可改名、调顺序、停用；
          有备货品在用的分类不能删，先把那些品换到别的分类。
        </p>
        <div class="pi-new-cat">
          <input
            v-model="managerNewName"
            class="pi-input"
            type="text"
            placeholder="新分类名称"
            @keyup.enter.prevent="createCategoryFromManager"
          >
          <button
            type="button"
            class="pi-cat-create"
            :disabled="creatingCategory"
            @click="createCategoryFromManager"
          >
            {{ creatingCategory ? '添加中…' : '新建分类' }}
          </button>
        </div>
        <ul class="pi-cat-manage">
          <li v-for="row in categoryDrafts" :key="row.id" class="pi-cat-manage-row">
            <input
              v-model="row.draft_name"
              class="pi-input pi-cat-manage-name"
              type="text"
              :disabled="row.is_builtin || categoryBusyId === row.id"
              :aria-label="`${row.name}的名称`"
            >
            <input
              v-model="row.draft_sort"
              class="pi-input pi-cat-manage-sort"
              type="number"
              min="0"
              :disabled="row.is_builtin || categoryBusyId === row.id"
              :aria-label="`${row.name}的排序`"
            >
            <span class="pi-cat-manage-use">{{ row.usage_count }} 个在用</span>
            <span v-if="row.is_builtin" class="pi-cat-manage-badge">内置</span>
            <span v-else class="pi-cat-manage-badge" :class="{ 'is-off': !row.active }">
              {{ row.active ? '在用' : '已停用' }}
            </span>
            <div class="pi-cat-manage-actions">
              <button
                type="button"
                class="pi-cat-manage-btn"
                :disabled="row.is_builtin || categoryBusyId === row.id"
                @click="saveCategoryDraft(row)"
              >保存</button>
              <button
                type="button"
                class="pi-cat-manage-btn"
                :disabled="row.is_builtin || categoryBusyId === row.id"
                @click="toggleCategory(row)"
              >{{ row.active ? '停用' : '启用' }}</button>
              <button
                type="button"
                class="pi-cat-manage-btn is-danger"
                :disabled="row.is_builtin || row.usage_count > 0 || categoryBusyId === row.id"
                :title="row.usage_count ? '先把用这个分类的备货品换掉' : ''"
                @click="deleteCategory(row)"
              >删除</button>
            </div>
          </li>
        </ul>
        <p v-if="categoryManagerError" class="pi-error" role="status">{{ categoryManagerError }}</p>
        <footer class="pi-sheet-foot">
          <button type="button" class="pi-cancel" @click="managingCategories = false">关闭</button>
        </footer>
      </section>
    </div>
  </div>
</template>

<style scoped>
.pi {
  display: flex;
  flex-direction: column;
  gap: var(--sp-3, 12px);
  width: 100%;
  max-width: 1080px;
  min-width: 0;
  margin: 0 auto;
  padding: var(--sp-2, 8px) var(--sp-3, 12px) var(--sp-8, 32px);
  box-sizing: border-box;
  color: var(--ink);
}

.pi-head {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: var(--sp-3, 12px);
  flex-wrap: wrap;
}

.pi-kicker {
  margin: 0 0 2px;
  font-size: var(--fs-12, 12px);
  color: var(--ink-dim);
  letter-spacing: var(--ls-2, 0.08em);
}

.pi-title {
  margin: 0;
  font-size: var(--fs-20, 20px);
  font-weight: 600;
}

.pi-title b {
  font-size: var(--fs-24, 24px);
  color: var(--action);
}

.pi-sub {
  margin: 4px 0 0;
  font-size: var(--fs-12, 12px);
  color: var(--ink-faint);
  font-variant-numeric: tabular-nums;
}

/* 副标题里内联的「没有换算规则 N 个」：点一下只看缺口，再点恢复。
   做成可点的最小控件，但仍保留文字链外观，不抢页头「刷新」的层级。 */
.pi-gap {
  display: inline;
  margin: 0;
  padding: 0;
  border: 0;
  background: none;
  color: inherit;
  font: inherit;
  font-variant-numeric: inherit;
  text-decoration: underline;
  text-underline-offset: 2px;
  cursor: pointer;
}

.pi-gap:hover {
  color: var(--ink);
}

.pi-gap.is-on {
  color: var(--warn);
  text-decoration-thickness: 2px;
}

.pi-head-actions {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-2, 8px);
}

.pi-refresh {
  min-height: 44px;
  padding: 0 14px;
  border: var(--edge-w, 2px) solid var(--edge);
  box-shadow: var(--paper-shadow-sm);
  border-radius: var(--r-1, 8px);
  background: var(--surface-1);
  color: var(--ink-dim);
  font-size: var(--fs-12, 12px);
}

.pi-toolbar {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-2, 8px);
}

.pi-search {
  flex: 1 1 220px;
  min-width: 0;
  min-height: 44px;
  padding: 0 12px;
  border: var(--edge-w, 2px) solid var(--edge);
  border-radius: var(--r-1, 8px);
  background: var(--surface-2);
  color: var(--ink);
  font-size: var(--fs-13, 13px);
}

.pi-filter {
  min-height: 44px;
  padding: 0 10px;
  border: var(--edge-w, 2px) solid var(--edge);
  border-radius: var(--r-1, 8px);
  background: var(--surface-2);
  color: var(--ink-dim);
  font-size: var(--fs-12, 12px);
}

.pi-filter-wrap {
  width: 140px;
}

.pi-filter-wrap-sm {
  width: 130px;
}

.pi-rows {
  list-style: none;
  margin: 0;
  padding: 0;
}

.pi-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 64px 92px 72px 56px;
  align-items: center;
  gap: var(--sp-2, 8px);
  min-height: 60px;
  padding: 6px 0;
  border-bottom: 1px solid var(--line-control);
}

.pi-row-main {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 2px;
  min-width: 0;
  min-height: 44px;
  border: 0;
  background: none;
  color: inherit;
  text-align: left;
}

.pi-name {
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: var(--fs-14, 14px);
}

.pi-meta {
  font-size: var(--fs-11, 11px);
  color: var(--ink-faint);
}

/* 时间跨度：默认 24 小时是常态，跟 meta 同色；改成别的档才用警示色，一眼看得出
   这个品不是按一天的量备的。 */
.pi-horizon {
  margin-left: 4px;
  padding: 0 4px;
  border: 1px dashed var(--line-control);
  border-radius: 4px;
  font-style: normal;
  white-space: nowrap;
}

.pi-horizon.is-wide {
  border-color: var(--warn);
  color: var(--warn);
}

.pi-unit {
  font-size: var(--fs-13, 13px);
  color: var(--ink-dim);
  text-align: right;
}

.pi-rules {
  font-size: var(--fs-11, 11px);
  color: var(--ink-dim);
  text-align: right;
  font-variant-numeric: tabular-nums;
}

.pi-rules.is-none {
  color: var(--warn);
}

.pi-status {
  justify-self: end;
  padding: 2px 8px;
  border-radius: var(--r-full, 999px);
  background: var(--action-soft);
  color: var(--action);
  font-size: var(--fs-11, 11px);
}

.pi-status.is-off {
  background: none;
  border: var(--edge-w, 2px) solid var(--edge);
  color: var(--ink-faint);
}

.pi-edit {
  min-height: 44px;
  border: var(--edge-w, 2px) solid var(--edge);
  border-radius: var(--r-1, 8px);
  background: var(--surface-2);
  color: var(--ink-dim);
  font-size: var(--fs-12, 12px);
}

.pi-row.is-off .pi-name {
  color: var(--ink-faint);
}

.pi-empty {
  padding: var(--sp-6, 24px) var(--sp-4, 16px);
  border: var(--edge-w, 2px) solid var(--edge);
  box-shadow: var(--paper-shadow-sm);
  border-radius: var(--r-2, 12px);
  background: var(--surface-1);
  color: var(--ink-dim);
  font-size: var(--fs-13, 13px);
  text-align: center;
}

.pi-error {
  margin: 0;
  padding: 10px 12px;
  border: 1px solid var(--danger);
  border-radius: var(--r-1, 8px);
  color: var(--danger-bright);
  font-size: var(--fs-12, 12px);
}

.pi-mask {
  position: fixed;
  inset: 0;
  z-index: var(--z-dialog);
  display: flex;
  align-items: flex-end;
  justify-content: center;
  background: var(--wb-scrim);
}

.pi-sheet {
  display: flex;
  flex-direction: column;
  gap: var(--sp-3, 12px);
  width: 100%;
  max-width: 520px;
  max-height: 92vh;
  overflow-y: auto;
  padding: var(--sp-4, 16px);
  border: var(--edge-w, 2px) solid var(--edge);
  border-radius: var(--r-2, 12px) var(--r-2, 12px) 0 0;
  background: var(--surface-0);
}

.pi-sheet-wide {
  max-width: 760px;
}

.pi-sheet-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
}

.pi-sheet-head h2 {
  margin: 0;
  font-size: var(--fs-16, 16px);
}

.pi-close {
  width: 44px;
  height: 44px;
  border: 0;
  background: none;
  color: var(--ink-dim);
  font-size: var(--fs-20, 20px);
}

.pi-field {
  display: flex;
  flex-direction: column;
  gap: 6px;
  flex: 1;
  min-width: 0;
}

.pi-field > span {
  font-size: var(--fs-11, 11px);
  color: var(--ink-dim);
}

.pi-field-row {
  display: flex;
  gap: var(--sp-3, 12px);
}

.pi-check {
  flex-direction: row;
  align-items: center;
  gap: 8px;
  min-height: 44px;
}

.pi-check input {
  width: 22px;
  height: 22px;
}

.pi-check span {
  font-size: var(--fs-13, 13px);
  color: var(--ink);
}

/* 分类下拉与「+ 新分类」并排：下拉占满剩余宽度，按钮保持 44px 点击区。 */
.pi-cat-row {
  display: flex;
  align-items: center;
  gap: var(--sp-2, 8px);
}

.pi-cat-select {
  flex: 1 1 auto;
  min-width: 0;
}

.pi-cat-new,
.pi-cat-create {
  flex: none;
  min-height: 44px;
  padding: 0 12px;
  border: var(--edge-w, 2px) solid var(--edge);
  border-radius: var(--r-1, 8px);
  background: var(--surface-2);
  color: var(--ink-dim);
  font-size: var(--fs-12, 12px);
}

.pi-cat-create {
  border-color: var(--action);
  background: var(--action);
  color: var(--action-ink);
  font-weight: 600;
}

.pi-cat-create[disabled] {
  opacity: 0.6;
}

.pi-new-cat {
  display: flex;
  align-items: center;
  gap: var(--sp-2, 8px);
  margin-top: 6px;
}

.pi-new-cat .pi-input {
  flex: 1 1 auto;
  min-width: 0;
}

.pi-cat-hint {
  margin: 0;
  color: var(--ink-faint);
  font-size: var(--fs-12, 12px);
  line-height: 1.5;
}

.pi-cat-manage {
  list-style: none;
  margin: 0;
  padding: 0;
}

.pi-cat-manage-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--sp-2, 8px);
  padding: var(--sp-2, 8px) 0;
  border-bottom: 1px solid var(--line-control);
}

.pi-cat-manage-name {
  flex: 1 1 160px;
  min-width: 120px;
}

.pi-cat-manage-sort {
  flex: none;
  width: 76px;
}

.pi-cat-manage-use {
  flex: none;
  min-width: 64px;
  color: var(--ink-faint);
  font-size: var(--fs-11, 11px);
  text-align: right;
  font-variant-numeric: tabular-nums;
}

.pi-cat-manage-badge {
  flex: none;
  padding: 2px 8px;
  border-radius: var(--r-full, 999px);
  background: var(--action-soft);
  color: var(--action);
  font-size: var(--fs-11, 11px);
}

.pi-cat-manage-badge.is-off {
  border: 1px solid var(--line-control);
  background: none;
  color: var(--ink-faint);
}

.pi-cat-manage-actions {
  display: flex;
  flex: none;
  gap: var(--sp-2, 8px);
}

.pi-cat-manage-btn {
  flex: none;
  min-height: 44px;
  padding: 0 10px;
  border: var(--edge-w, 2px) solid var(--edge);
  border-radius: var(--r-1, 8px);
  background: var(--surface-2);
  color: var(--ink-dim);
  font-size: var(--fs-12, 12px);
}

.pi-cat-manage-btn.is-danger {
  border-color: var(--wb-danger-a45);
  color: var(--danger-bright);
}

.pi-cat-manage-btn[disabled] {
  opacity: 0.45;
}

.pi-input {
  min-height: 44px;
  padding: 0 10px;
  border: var(--edge-w, 2px) solid var(--edge);
  border-radius: var(--r-1, 8px);
  background: var(--surface-2);
  color: var(--ink);
  font-size: var(--fs-13, 13px);
}

.pi-sheet-foot {
  display: flex;
  gap: var(--sp-2, 8px);
  justify-content: flex-end;
  padding-top: 4px;
}

.pi-delete {
  margin-right: auto;
  min-height: 44px;
  padding: 0 16px;
  border: 1px solid var(--wb-danger-a45);
  border-radius: var(--r-1, 8px);
  background: none;
  color: var(--danger-bright);
  font-size: var(--fs-13, 13px);
}

.pi-delete[disabled] {
  opacity: 0.6;
}

.pi-save,
.pi-cancel {
  min-height: 44px;
  padding: 0 18px;
  border-radius: var(--r-1, 8px);
  font-size: var(--fs-13, 13px);
}

.pi-save {
  border: 1px solid var(--action);
  background: var(--action);
  color: var(--action-ink);
  font-weight: 600;
}

.pi-save[disabled] {
  opacity: 0.6;
}

.pi-cancel {
  border: var(--edge-w, 2px) solid var(--edge);
  background: none;
  color: var(--ink-dim);
}

@media (min-width: 720px) {
  .pi-mask {
    align-items: center;
  }

  .pi-sheet {
    border-radius: var(--r-2, 12px);
  }
}

@media (max-width: 720px) {
  /* 手机上收掉「规则数」这一列（它是维护参考，不是日常读数），
     单位与状态留着 —— 备货按个 / 份 / 斤，单位丢掉就看不懂数量。 */
  .pi-row {
    grid-template-columns: minmax(0, 1fr) 44px 60px 52px;
    gap: 6px;
  }

  .pi-rules {
    display: none;
  }

  /* 分类管理在窄屏上把名称、排序、用量和状态压进第一行，按钮换到第二行；
     否则「内置」徽标会被挤到按钮那一行，读数和使用数分家。 */
  .pi-cat-manage-name {
    flex: 1 1 100px;
    min-width: 0;
  }

  .pi-cat-manage-sort {
    width: 64px;
  }

  .pi-cat-manage-use {
    min-width: 52px;
  }

  .pi-cat-manage-badge {
    padding: 2px 6px;
  }
}
</style>
