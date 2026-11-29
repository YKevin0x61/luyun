<script setup>
/** 题库：左侧列表、右侧编辑。停用是软删，已经交过的卷子仍能回看。 */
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
const keyword = ref('')
const kind = ref('')
const kindChoices = [
  { value: '', label: '全部题型' },
  ...kinds.map((item) => ({ value: item.key, label: item.label })),
]
const selectedId = ref(0)
const draft = ref(null)
const saving = ref(false)
let timer = null

const current = computed(() => items.value.find((item) => item.id === selectedId.value) || null)

function blank(kindValue = 'single') {
  return {
    id: 0,
    kind: kindValue,
    stem: '',
    options: kindValue === 'truefalse' ? ['正确', '错误'] : ['', '', '', ''],
    correct: [],
    explanation: '',
    tags: [],
    active: true,
  }
}

function selectQuestion(question) {
  selectedId.value = question.id
  draft.value = {
    ...question,
    options: [...(question.options || [])],
    correct: [...(question.correct || [])],
    tags: [...(question.tags || [])],
  }
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    const data = await trainingAdminApi.get('/questions', {
      q: keyword.value || undefined, kind: kind.value || undefined, include_inactive: true,
    })
    items.value = data.items || []
    if (!selectedId.value && items.value.length) selectQuestion(items.value[0])
  } catch (err) {
    error.value = errorMessage(err)
  } finally {
    loading.value = false
  }
}

function startNew() {
  selectedId.value = 0
  draft.value = blank(kind.value || 'single')
}

function setKind(value) {
  if (!draft.value) return
  draft.value.kind = value
  draft.value.correct = []
  draft.value.options = value === 'truefalse' ? ['正确', '错误'] : ['', '', '', '']
}

function toggleCorrect(index) {
  if (!draft.value) return
  if (draft.value.kind === 'multiple') {
    const at = draft.value.correct.indexOf(index)
    if (at >= 0) draft.value.correct.splice(at, 1)
    else draft.value.correct.push(index)
  } else {
    draft.value.correct = [index]
  }
}

function addOption() {
  if (draft.value.options.length < 8) draft.value.options.push('')
}

function removeOption(index) {
  if (draft.value.options.length <= 2) return
  draft.value.options.splice(index, 1)
  draft.value.correct = draft.value.correct.filter((value) => value !== index).map((value) => (value > index ? value - 1 : value))
}

async function save() {
  if (!draft.value) return
  saving.value = true
  error.value = ''
  notice.value = ''
  try {
    const payload = {
      kind: draft.value.kind,
      stem: draft.value.stem,
      options: draft.value.options,
      correct: draft.value.correct,
      explanation: draft.value.explanation,
      tags: draft.value.tags,
      active: draft.value.active,
    }
    const saved = draft.value.id
      ? await trainingAdminApi.patch('/questions/' + draft.value.id, payload)
      : await trainingAdminApi.post('/questions', payload)
    notice.value = '已保存'
    await load()
    if (saved?.id) selectQuestion(saved)
    else if (saved?.question?.id) selectQuestion(saved.question)
  } catch (err) {
    error.value = errorMessage(err)
  } finally {
    saving.value = false
  }
}

async function deactivate() {
  if (!draft.value?.id || !window.confirm('停用这道题？已经交过的卷子不受影响。')) return
  try {
    await trainingAdminApi.del('/questions/' + draft.value.id)
    selectedId.value = 0
    draft.value = null
    await load()
  } catch (err) {
    error.value = errorMessage(err)
  }
}

onMounted(load)
</script>

<template>
  <div class="trn-stack">
    <div class="trn-toolbar">
      <label class="trn-search">
        <TrainingIcon name="search" class="icon" />
        <input v-model="keyword" type="search" placeholder="搜题干或标签" @input="clearTimeout(timer); timer = setTimeout(load, 300)" />
      </label>
      <LuyunSelect
        v-model="kind"
        aria-label="按题型筛选"
        :options="kindChoices"
        class="trn-toolbar-filter"
        @change="load"
      />
      <button type="button" class="trn-btn is-primary" @click="startNew"><TrainingIcon name="plus" />新建题目</button>
    </div>

    <div class="trn-split">
      <section class="trn-card">
        <div class="trn-row is-between">
          <h2 class="trn-h1">题库</h2>
          <span class="trn-faint">共 {{ items.length }} 题</span>
        </div>
        <div v-if="loading" class="trn-empty">正在加载题库…</div>
        <div v-else-if="!items.length" class="trn-empty">没有题目。</div>
        <div v-else class="trn-question-list">
          <button
            v-for="question in items"
            :key="question.id"
            type="button"
            class="trn-question-row"
            :class="{ 'is-on': question.id === selectedId }"
            @click="selectQuestion(question)"
          >
            <span class="trn-faint">{{ question.id }}</span>
            <span class="trn-question-stem">{{ question.stem }}</span>
            <span class="trn-badge">{{ kinds.find((k) => k.key === question.kind)?.label || question.kind }}</span>
            <span class="trn-badge" :class="{ 'is-ok': question.active }">{{ question.active ? '启用' : '停用' }}</span>
          </button>
        </div>
      </section>

      <section v-if="draft" class="trn-card trn-stack">
        <div class="trn-row is-between">
          <h2 class="trn-h3">{{ draft.id ? '第 ' + draft.id + ' 题' : '新题目' }}</h2>
          <label class="trn-row trn-muted"><LuyunCheckbox v-model="draft.active" />启用</label>
        </div>
        <div class="trn-field">
          <span>题型</span>
          <div class="trn-row">
            <button
              v-for="item in kinds"
              :key="item.key"
              type="button"
              class="trn-chip"
              :class="{ 'is-on': draft.kind === item.key }"
              @click="setKind(item.key)"
            >{{ item.label }}</button>
          </div>
        </div>
        <label class="trn-field"><span>题干</span>
          <textarea v-model="draft.stem" class="trn-textarea" rows="3" placeholder="写清楚问什么" />
        </label>
        <div class="trn-field">
          <span>选项（点圆点设正确答案）</span>
          <div v-for="(option, index) in draft.options" :key="index" class="trn-option" :class="{ 'is-on': draft.correct.includes(index) }">
            <button type="button" class="trn-answer-dot" :aria-label="'把选项 ' + (index + 1) + ' 设为正确答案'" @click="toggleCorrect(index)">{{ String.fromCharCode(65 + index) }}</button>
            <input v-if="draft.kind !== 'truefalse'" v-model="draft.options[index]" class="trn-input" :placeholder="'选项 ' + String.fromCharCode(65 + index)" />
            <span v-else class="trn-strong">{{ option }}</span>
            <button v-if="draft.kind !== 'truefalse'" type="button" class="trn-btn is-sm is-ghost trn-danger" aria-label="删除选项" @click="removeOption(index)"><TrainingIcon name="trash" /></button>
          </div>
          <button v-if="draft.kind !== 'truefalse'" type="button" class="trn-btn is-sm" @click="addOption">＋ 选项</button>
        </div>
        <label class="trn-field"><span>解析（答错后显示）</span>
          <textarea v-model="draft.explanation" class="trn-textarea" rows="3" />
        </label>
        <label class="trn-field"><span>标签（逗号分隔）</span>
          <input :value="draft.tags.join('、')" class="trn-input" placeholder="食品安全、洗手消毒" @input="draft.tags = $event.target.value.split(/[、,，]/).map((v) => v.trim()).filter(Boolean)" />
        </label>
        <div v-if="error" class="trn-danger">{{ error }}</div>
        <div v-if="notice" class="trn-link">{{ notice }}</div>
        <div class="trn-row">
          <button type="button" class="trn-btn is-primary" :disabled="saving" @click="save">{{ saving ? '保存中…' : '保存' }}</button>
          <button v-if="draft.id" type="button" class="trn-btn trn-danger" @click="deactivate">停用</button>
        </div>
      </section>
    </div>
  </div>
</template>

<style scoped>
.trn-h3 { font-family: var(--font-display); font-size: var(--fs-20); font-weight: 800; margin: 0; }
.trn-toolbar .trn-toolbar-filter { width: auto; min-width: 130px; }
/* 隐式 auto 轨道会取行内 nowrap 题干的 min-content，窄屏把整张卡撑宽；轨道和行都允许压到 0 以下。 */
.trn-question-list { display: grid; grid-template-columns: minmax(0, 1fr); gap: 4px; margin-top: 8px; }
.trn-question-row { display: flex; align-items: center; gap: 8px; text-align: left; padding: 8px 6px; border: 0; border-bottom: 1px solid var(--line); background: transparent; cursor: pointer; width: 100%; min-width: 0; }
.trn-question-row.is-on { background: var(--action-soft); border-radius: 8px; }
.trn-question-stem { flex: 1; min-width: 0; font-size: var(--fs-12); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
</style>
