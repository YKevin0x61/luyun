<script setup>
/** 考试：组卷规则、严格模式、指派范围。 */
import { computed, onMounted, ref } from 'vue'
import { trainingAdminApi, errorMessage } from '../../../utils/trainingApi'
import TrainingIcon from '../components/TrainingIcon.vue'
import LuyunCheckbox from '../../../components/ui/LuyunCheckbox.vue'
import LuyunSelect from '../../../components/ui/LuyunSelect.vue'

const kinds = [
  { key: 'single', label: '单选' },
  { key: 'multiple', label: '多选' },
  { key: 'truefalse', label: '判断' },
]
const loading = ref(true)
const error = ref('')
const notice = ref('')
const items = ref([])
const meta = ref({ stations: [], employees: [] })
const selectedId = ref(0)
const draft = ref(null)
const saving = ref(false)
const assign = ref({ target_kind: 'station', target_value: '', due_days: 14 })
const statusChoices = [
  { value: 'draft', label: '草稿' },
  { value: 'published', label: '启用' },
  { value: 'archived', label: '停用' },
]
const targetKindChoices = [
  { value: 'station', label: '按岗位' },
  { value: 'employee', label: '按个人' },
]
const targetValueChoices = computed(() => {
  if (assign.value.target_kind === 'station') {
    return [
      { value: '', label: '选择岗位' },
      ...meta.value.stations.map((station) => ({ value: station.slug, label: station.title })),
    ]
  }
  return [
    { value: '', label: '选择员工' },
    ...meta.value.employees.map((employee) => ({ value: employee.id, label: employee.name })),
  ]
})

const selected = computed(() => items.value.find((item) => item.id === selectedId.value) || null)
const bankCounts = computed(() => selected.value?.bank_counts || {})

function blank() {
  return {
    id: 0,
    title: '',
    description: '',
    status: 'draft',
    pass_score: 80,
    duration_minutes: 30,
    max_attempts: 3,
    retry_gap_minutes: 10,
    rules: {
      strict: false,
      tags: [],
      items: kinds.map((kind) => ({ kind: kind.key, count: kind.key === 'single' ? 10 : 5, points: kind.key === 'multiple' ? 4 : 2 })),
    },
    assignments: [],
  }
}

function select(item) {
  selectedId.value = item.id
  draft.value = JSON.parse(JSON.stringify(item))
  if (!draft.value.assignments) draft.value.assignments = []
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    const [list, metaData] = await Promise.all([
      trainingAdminApi.get('/exams'),
      trainingAdminApi.get('/meta'),
    ])
    items.value = list.items || []
    meta.value = metaData
    if (selectedId.value) {
      const detail = await trainingAdminApi.get('/exams/' + selectedId.value)
      select(detail)
    } else if (items.value.length) {
      select(items.value[0])
    }
  } catch (err) {
    error.value = errorMessage(err)
  } finally {
    loading.value = false
  }
}

function startNew() {
  selectedId.value = 0
  draft.value = blank()
}

function ruleOf(kind) {
  return draft.value.rules.items.find((item) => item.kind === kind)
}

function totalCount() {
  return draft.value.rules.items.reduce((sum, item) => sum + (Number(item.count) || 0), 0)
}

function totalPoints() {
  return draft.value.rules.items.reduce((sum, item) => sum + (Number(item.count) || 0) * (Number(item.points) || 0), 0)
}

async function save() {
  if (!draft.value) return
  saving.value = true
  error.value = ''
  notice.value = ''
  try {
    const payload = {
      title: draft.value.title,
      description: draft.value.description,
      status: draft.value.status,
      pass_score: Number(draft.value.pass_score) || 0,
      duration_minutes: Number(draft.value.duration_minutes) || 0,
      max_attempts: Number(draft.value.max_attempts) || 1,
      retry_gap_minutes: Number(draft.value.retry_gap_minutes) || 0,
      rules: draft.value.rules,
    }
    const saved = draft.value.id
      ? await trainingAdminApi.patch('/exams/' + draft.value.id, payload)
      : await trainingAdminApi.post('/exams', payload)
    notice.value = '已保存'
    await load()
    select(saved.id ? saved : { ...saved, assignments: [] })
  } catch (err) {
    error.value = errorMessage(err)
  } finally {
    saving.value = false
  }
}

async function addAssignment() {
  if (!draft.value?.id || !assign.value.target_value) return
  try {
    await trainingAdminApi.post('/exams/' + draft.value.id + '/assignments', {
      target_kind: assign.value.target_kind,
      target_value: assign.value.target_value,
      due_days: Number(assign.value.due_days) || 0,
    })
    assign.value.target_value = ''
    await load()
  } catch (err) {
    error.value = errorMessage(err)
  }
}

async function removeAssignment(row) {
  try {
    await trainingAdminApi.del('/exams/' + draft.value.id + '/assignments/' + row.id)
    await load()
  } catch (err) {
    error.value = errorMessage(err)
  }
}

function targetLabel(row) {
  if (row.target_kind === 'station') return meta.value.stations.find((s) => s.slug === row.target_value)?.title || row.target_value
  return meta.value.employees.find((e) => String(e.id) === String(row.target_value))?.name || row.target_value
}

onMounted(load)
</script>

<template>
  <div class="trn-stack">
    <div class="trn-row is-between">
      <p class="trn-muted">结业考试在课程发布时自动创建；也可以按岗位或个人单独指派。严格模式切屏一次自动交卷。</p>
      <div class="trn-row">
        <button type="button" class="trn-btn" @click="$emit('navigate', 'questions')">题库</button>
        <button type="button" class="trn-btn is-primary" @click="startNew"><TrainingIcon name="plus" />新建考试</button>
      </div>
    </div>

    <div v-if="loading" class="trn-empty">正在加载考试…</div>
    <div v-else-if="error && !draft" class="trn-empty">{{ error }}</div>
    <div v-else class="trn-split">
      <section class="trn-card">
        <div class="trn-row is-between"><h2 class="trn-h1">考试列表</h2><span class="trn-faint">{{ items.length }} 场</span></div>
        <div class="trn-exam-list">
          <button
            v-for="item in items"
            :key="item.id"
            type="button"
            class="trn-exam-row"
            :class="{ 'is-on': item.id === selectedId }"
            @click="select(item)"
          >
            <b>{{ item.title }}</b>
            <span>{{ item.question_count || 0 }} 题 · {{ item.total_points || 0 }} 分 · {{ item.pass_score }}% 通过</span>
            <span class="trn-badge">{{ item.status === 'published' ? '已启用' : '草稿' }}</span>
          </button>
        </div>
      </section>

      <section v-if="draft" class="trn-stack">
        <section class="trn-card trn-stack">
          <div class="trn-row is-between">
            <h2 class="trn-h3">{{ draft.id ? '第 ' + draft.id + ' 场' : '新考试' }}</h2>
            <LuyunSelect
              v-model="draft.status"
              class="trn-status-select"
              aria-label="考试状态"
              :options="statusChoices"
            />
          </div>
          <label class="trn-field"><span>考试名称</span><input v-model="draft.title" class="trn-input" maxlength="120" /></label>
          <label class="trn-field"><span>说明</span><textarea v-model="draft.description" class="trn-textarea" rows="2" /></label>
          <div class="trn-grid-4">
            <label class="trn-field"><span>及格分 %</span><input v-model.number="draft.pass_score" class="trn-input" type="number" min="0" max="100" /></label>
            <label class="trn-field"><span>时长（分钟）</span><input v-model.number="draft.duration_minutes" class="trn-input" type="number" min="1" max="240" /></label>
            <label class="trn-field"><span>次数</span><input v-model.number="draft.max_attempts" class="trn-input" type="number" min="1" /></label>
            <label class="trn-field"><span>补考间隔（分钟）</span><input v-model.number="draft.retry_gap_minutes" class="trn-input" type="number" min="0" /></label>
          </div>
        </section>

        <section class="trn-card">
          <h2 class="trn-h3">组卷规则</h2>
          <p class="trn-muted">从题库按题型随机抽，每次卷子不一样。</p>
          <div class="trn-rule-table">
            <div class="trn-rule-head"><span>题型</span><span>抽题数</span><span>每题分</span><span>小计</span></div>
            <div v-for="rule in draft.rules.items" :key="rule.kind" class="trn-rule-row">
              <span class="trn-badge">{{ kinds.find((k) => k.key === rule.kind)?.label || rule.kind }}</span>
              <input v-model.number="rule.count" class="trn-input" type="number" min="0" />
              <input v-model.number="rule.points" class="trn-input" type="number" min="0" />
              <span class="trn-strong">{{ (rule.count || 0) * (rule.points || 0) }} 分</span>
            </div>
            <div class="trn-rule-row is-total"><span>合计</span><span>{{ totalCount() }} 题</span><span /><span>{{ totalPoints() }} 分</span></div>
          </div>
          <p v-for="rule in draft.rules.items" :key="'c' + rule.kind" class="trn-faint">
            {{ kinds.find((k) => k.key === rule.kind)?.label }}题：题库可用 {{ bankCounts[rule.kind] || 0 }} 道，本次抽 {{ rule.count }} 道
          </p>
          <label class="trn-row trn-strict-row">
            <LuyunCheckbox v-model="draft.rules.strict" />
            严格模式：切屏一次自动交卷
          </label>
        </section>

        <section v-if="draft.id" class="trn-card">
          <div class="trn-row is-between">
            <h2 class="trn-h3">指派范围</h2>
            <span class="trn-faint">{{ draft.assignments.length }} 条</span>
          </div>
          <div v-if="!draft.assignments.length" class="trn-empty">还没有独立指派。课程考试不在这里。</div>
          <div v-else class="trn-stack">
            <div v-for="row in draft.assignments" :key="row.id" class="trn-row is-between trn-assign-row">
              <span>{{ targetLabel(row) }} · {{ row.due_days ? row.due_days + ' 天内完成' : '不限时间' }}</span>
              <button type="button" class="trn-btn is-sm trn-danger" @click="removeAssignment(row)">移除</button>
            </div>
          </div>
          <div class="trn-row trn-assign-add">
            <LuyunSelect
              v-model="assign.target_kind"
              aria-label="指派对象类型"
              :options="targetKindChoices"
            />
            <LuyunSelect
              v-model="assign.target_value"
              aria-label="指派对象"
              :options="targetValueChoices"
            />
            <input v-model.number="assign.due_days" class="trn-input trn-days-input" type="number" min="0" aria-label="完成天数" />
            <button type="button" class="trn-btn" @click="addAssignment">加派</button>
          </div>
        </section>

        <div v-if="error" class="trn-danger">{{ error }}</div>
        <div v-if="notice" class="trn-link">{{ notice }}</div>
        <div class="trn-row">
          <button type="button" class="trn-btn is-primary" :disabled="saving" @click="save">{{ saving ? '保存中…' : '保存考试' }}</button>
          <button type="button" class="trn-btn" @click="$emit('navigate', 'questions')">去题库加题</button>
        </div>
      </section>
    </div>
  </div>
</template>

<style scoped>
.trn-h3 { font-family: var(--font-display); font-size: var(--fs-20); font-weight: 800; margin: 0; }
.trn-status-select { width: 110px; }
.trn-exam-list { display: grid; gap: 6px; margin-top: 10px; }
.trn-exam-row { display: grid; gap: 3px; text-align: left; padding: 10px; border: 1.4px solid var(--line); border-radius: 10px; background: var(--surface-1); cursor: pointer; }
.trn-exam-row.is-on { background: var(--action-soft); border-color: var(--edge); }
.trn-exam-row b { font-size: var(--fs-13); }
.trn-exam-row span { font-size: var(--fs-12); color: var(--ink-faint); }
.trn-rule-table { border: 1px solid var(--line); border-radius: 10px; overflow: hidden; margin-top: 8px; }
.trn-rule-head, .trn-rule-row { display: grid; grid-template-columns: 1.1fr 1fr 1fr 1fr; gap: 6px; align-items: center; padding: 7px 10px; }
.trn-rule-head { background: var(--surface-2); font-size: var(--fs-12); color: var(--ink-faint); }
.trn-rule-row { border-top: 1px solid var(--line); font-size: var(--fs-12); }
.trn-rule-row .trn-input { width: 100%; }
.trn-rule-row.is-total { background: var(--surface-2); font-weight: 700; }
.trn-strict-row { margin-top: 8px; font-size: var(--fs-12); }
.trn-assign-row { padding: 6px 0; border-bottom: 1px dashed var(--line); font-size: var(--fs-12); }
.trn-assign-add { margin-top: 8px; }
.trn-days-input { width: 80px; }
</style>
