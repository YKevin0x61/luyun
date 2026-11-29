<script setup>
/** 员工考试：开考、倒计时、自动保存、严格模式切屏交卷、结果。 */
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { useConfirm } from '../../../composables/useConfirm'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import { useScopedStylesheet } from '../../../composables/useScopedStylesheet'
import { trainingStaffApi, errorMessage } from '../../../utils/trainingApi'
import { EXAM_TASK_STATUS, formatClock, formatDateTime, optionLetter } from '../../../utils/trainingFormat'
import { TRAINING_STAFF_HOME_PATH } from '../../../utils/trainingPaths'

useScopedStylesheet('/training.css')

const route = useRoute()
const router = useRouter()
const taskId = computed(() => Number(route.query.task || 0))

const { confirm } = useConfirm()
const state = ref('loading')
const errorText = ref('')
const task = ref(null)
const attempt = ref(null)
const answers = reactive({})
const saving = ref('')
const submitting = ref(false)
const now = ref(Date.now())
const violationSent = ref(false)

let tickTimer = null
let saveTimer = null
let lastSaved = ''
let autoSubmitted = false

const isRunning = computed(() => attempt.value?.status === 'in_progress')
const result = computed(() => attempt.value?.result || null)
const questions = computed(() => attempt.value?.questions || [])
const strict = computed(() => Boolean(attempt.value?.strict))
const remaining = computed(() => {
  if (!attempt.value?.deadline_at) return 0
  return Math.max(0, Math.floor((new Date(attempt.value.deadline_at).getTime() - now.value) / 1000))
})
const remainingText = computed(() => formatClock(remaining.value))
const answeredCount = computed(() => questions.value.filter((q) => (answers[q.id] || []).length > 0).length)
const currentIndex = ref(0)
const currentQuestion = computed(() => questions.value[currentIndex.value] || null)

function goTo(index) {
  if (!questions.value.length) return
  currentIndex.value = Math.max(0, Math.min(index, questions.value.length - 1))
}
const submitted = computed(() => attempt.value && attempt.value.status !== 'in_progress')
const displayItems = computed(() => {
  const items = result.value?.items || []
  return strict.value ? items.filter((row) => !row.passed) : items
})

function isChosen(questionId, index) {
  return (answers[questionId] || []).includes(index)
}

function choose(question, index) {
  if (!isRunning.value) return
  const current = answers[question.id] || []
  if (question.kind === 'multiple') {
    answers[question.id] = current.includes(index) ? current.filter((i) => i !== index) : [...current, index]
  } else {
    answers[question.id] = [index]
  }
}

function payloadAnswers() {
  const out = {}
  for (const question of questions.value) out[String(question.id)] = answers[question.id] || []
  return out
}

function hydrate(source) {
  currentIndex.value = 0
  for (const key of Object.keys(answers)) delete answers[key]
  const saved = source?.answers || {}
  for (const question of source?.questions || []) {
    const value = saved[String(question.id)] ?? saved[question.id] ?? []
    answers[question.id] = Array.isArray(value) ? value.map(Number) : []
  }
  lastSaved = JSON.stringify(payloadAnswers())
}

async function load() {
  if (!taskId.value) { state.value = 'error'; errorText.value = '缺少考试编号'; return }
  try {
    task.value = await trainingStaffApi.get('/exams/tasks/' + taskId.value)
    if (task.value.attempt && task.value.attempt.status === 'in_progress') {
      attempt.value = task.value.attempt
      hydrate(attempt.value)
    } else if (task.value.last_attempt) {
      const last = await trainingStaffApi.get('/exams/attempts/' + task.value.last_attempt.id + '/result')
      attempt.value = last
    }
    state.value = 'ready'
  } catch (err) {
    errorText.value = errorMessage(err)
    state.value = 'error'
  }
}

async function startExam() {
  submitting.value = true
  errorText.value = ''
  try {
    attempt.value = await trainingStaffApi.post('/exams/tasks/' + taskId.value + '/start', {})
    hydrate(attempt.value)
    startTimers()
  } catch (err) {
    errorText.value = errorMessage(err)
  } finally {
    submitting.value = false
  }
}

async function save(force = false) {
  if (!isRunning.value) return
  const snapshot = JSON.stringify(payloadAnswers())
  if (!force && snapshot === lastSaved) return
  saving.value = '保存中…'
  try {
    const next = await trainingStaffApi.patch('/exams/attempts/' + attempt.value.attempt_id + '/answers', {
      answers: payloadAnswers(),
      violation: false,
    })
    lastSaved = snapshot
    saving.value = '已保存 ' + formatClock(Math.floor((Date.now() - new Date(next.started_at).getTime()) / 1000))
    if (next.status !== 'in_progress') attempt.value = next
  } catch (err) {
    saving.value = '没保存上：' + errorMessage(err)
  }
}

async function submit(auto = false) {
  if (!isRunning.value || submitting.value) return
  submitting.value = true
  try {
    attempt.value = await trainingStaffApi.post('/exams/attempts/' + attempt.value.attempt_id + '/submit', { auto })
    stopTimers()
  } catch (err) {
    errorText.value = errorMessage(err)
  } finally {
    submitting.value = false
  }
}

async function confirmSubmit() {
  if (!isRunning.value) return
  if (await confirm('交卷后不能改答案，确定交卷？', { confirmLabel: '交卷' })) submit(false)
}

async function reportViolation() {
  if (!isRunning.value || !strict.value || violationSent.value) return
  violationSent.value = true
  try {
    const next = await trainingStaffApi.patch('/exams/attempts/' + attempt.value.attempt_id + '/answers', {
      answers: payloadAnswers(),
      violation: true,
    })
    attempt.value = next
    stopTimers()
  } catch (_err) {
    violationSent.value = false
  }
}

function onVisibility() {
  if (document.hidden) reportViolation()
}

function onBlur() {
  reportViolation()
}

function startTimers() {
  stopTimers()
  tickTimer = setInterval(() => {
    now.value = Date.now()
    if (remaining.value <= 0 && isRunning.value && !autoSubmitted) {
      autoSubmitted = true
      submit(true)
    }
  }, 1000)
  saveTimer = setInterval(() => save(false), 5000)
}

function stopTimers() {
  clearInterval(tickTimer)
  clearInterval(saveTimer)
  tickTimer = null
  saveTimer = null
}

onMounted(async () => {
  await load()
  if (isRunning.value) startTimers()
  document.addEventListener('visibilitychange', onVisibility)
  window.addEventListener('blur', onBlur)
})

onBeforeUnmount(() => {
  stopTimers()
  document.removeEventListener('visibilitychange', onVisibility)
  window.removeEventListener('blur', onBlur)
})
</script>

<template>
  <div class="trn-staff-page trn-exam-page">
    <RouterLink class="trn-m-back" :to="TRAINING_STAFF_HOME_PATH">← 退出</RouterLink>
    <div v-if="state === 'loading'" class="trn-empty">正在打开考试…</div>
    <div v-else-if="state === 'error'" class="trn-empty">{{ errorText }}</div>

    <template v-else-if="task">
      <div v-if="isRunning" class="trn-m-exam-timer">
        <b>{{ remainingText }}</b><span>剩余</span>
        <span v-if="strict" class="trn-m-strict">严格模式 · 切屏一次即交卷</span>
        <button type="button" class="trn-m-submit-mini" @click="confirmSubmit">交卷</button>
      </div>

      <div v-if="!isRunning" class="trn-m-exam-intro">
        <p class="trn-m-cover-kicker">{{ task.course_title || '独立考试' }}</p>
        <h1 class="trn-staff-title">{{ task.exam_title }}</h1>
        <p class="trn-staff-lead">{{ task.description || '按规则作答，达到通过分数即算通过。' }}</p>
        <div class="trn-m-exam-facts">
          <div><b>{{ task.max_attempts_total || task.max_attempts }}</b><span>次机会</span></div>
          <div><b>{{ task.duration_minutes }}</b><span>分钟</span></div>
          <div><b>{{ task.pass_score }}</b><span>分通过</span></div>
          <div><b>{{ task.attempts_left ?? '-' }}</b><span>还剩次数</span></div>
        </div>
        <p v-if="task.due_at" class="trn-m-exam-due">截止 {{ formatDateTime(task.due_at) }}</p>
        <p v-if="task.status === 'passed'" class="trn-m-exam-passed">这场已经通过了，最高 {{ task.best_score }} 分。</p>
        <p v-if="errorText" class="trn-danger">{{ errorText }}</p>
        <button v-if="task.status !== 'passed'" type="button" class="trn-btn is-primary is-block" :disabled="submitting" @click="startExam">{{ submitting ? '开考中…' : '开始考试' }}</button>
      </div>

      <div v-if="result" class="trn-m-exam-result">
        <h2>{{ result.passed ? '通过了' : '没过' }} · {{ result.score }} 分</h2>
        <p>{{ result.passed ? '成绩已记入培训档案。' : '可以看看错在哪，下次补考。' }}</p>
        <p v-if="!result.passed" class="trn-faint">补考前先看看下面的错题；严格模式只给错题和正确答案，不给整卷解析。</p>
      </div>

      <section v-if="isRunning" class="trn-m-exam-questions">
        <div v-if="currentQuestion" class="trn-m-exam-head">
          <span class="trn-m-cover-kicker">{{ task.exam_title }}</span>
          <span>{{ currentIndex + 1 }} / {{ questions.length }}</span>
        </div>
        <div v-if="currentQuestion" class="trn-question">
          <div class="trn-question-head"><b>{{ currentIndex + 1 }}. {{ currentQuestion.stem }}</b><span>{{ currentQuestion.kind === 'multiple' ? '多选' : currentQuestion.kind === 'truefalse' ? '判断' : '单选' }} · {{ currentQuestion.points }} 分</span></div>
          <button
            v-for="(option, optionIndex) in currentQuestion.options"
            :key="optionIndex"
            type="button"
            class="trn-option"
            :class="{ 'is-on': isChosen(currentQuestion.id, optionIndex) }"
            @click="choose(currentQuestion, optionIndex)"
          >
            <span class="trn-answer-dot">{{ optionLetter(optionIndex) }}</span>{{ option }}
          </button>
        </div>
        <div class="trn-m-exam-dots" aria-label="题目导航">
          <button v-for="(row, index) in questions" :key="row.id" type="button" class="trn-m-exam-dot" :class="{ 'is-on': index === currentIndex, 'is-done': (answers[row.id] || []).length }" :aria-label="'第 ' + (index + 1) + ' 题'" @click="goTo(index)"></button>
        </div>
        <div class="trn-m-exam-nav">
          <button type="button" class="trn-btn is-ghost is-sm" :disabled="currentIndex === 0" @click="goTo(currentIndex - 1)">上一题</button>
          <span class="trn-faint">已答 {{ answeredCount }} / {{ questions.length }} 题 · {{ saving || '答案会自动保存' }}</span>
          <button v-if="currentIndex < questions.length - 1" type="button" class="trn-btn is-primary is-sm" @click="goTo(currentIndex + 1)">下一题</button>
          <button v-else type="button" class="trn-btn is-primary is-sm" :disabled="submitting" @click="confirmSubmit">交卷</button>
        </div>
        <div class="trn-m-exam-footer">
          <span>倒计时结束会自动交卷，交卷后不能再改。</span>
          <button type="button" class="trn-btn is-primary" :disabled="submitting" @click="confirmSubmit">交卷</button>
        </div>
      </section>

      <section v-if="submitted" class="trn-m-exam-review">
        <h2>{{ strict ? '错题与正确答案' : '整卷回看' }}</h2>
        <div v-for="row in displayItems" :key="row.question_id" class="trn-m-review-item">
          <p><b>{{ row.stem }}</b><span class="trn-faint"> {{ row.passed ? '答对' : '答错' }} {{ row.earned }} / {{ row.points }} 分</span></p>
          <p class="trn-faint">你的答案：{{ (row.your_answers || []).map(optionLetter).join('、') || '未答' }}</p>
          <p class="trn-ok">正确答案：{{ (row.correct || []).map(optionLetter).join('、') }}</p>
        </div>
        <p v-if="strict && !displayItems.length" class="trn-ok">整卷没有错题。</p>
        <RouterLink class="trn-btn is-primary is-block" :to="TRAINING_STAFF_HOME_PATH">回我的培训</RouterLink>
      </section>

      <p v-if="task.status === 'failed'" class="trn-danger">次数用完了，找店长加派次数后再考。</p>
    </template>
  </div>
</template>

<style scoped>
.trn-m-back { display: inline-flex; min-height: 44px; align-items: center; padding: 0 13px; border: 1.4px solid var(--line-control); border-radius: 999px; background: var(--surface-0); color: var(--ink); font-size: var(--fs-12); font-weight: 700; margin-bottom: 10px; }
.trn-m-exam-timer { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 8px; border-radius: 11px; background: var(--ink); color: var(--on-ink); padding: 9px 12px; margin-bottom: 12px; }
.trn-m-exam-timer b { font-family: var(--font-mono); font-size: var(--fs-20); }
.trn-m-exam-timer span { font-size: var(--fs-12); color: var(--on-ink); opacity: .7; }
.trn-m-strict { order: 4; flex: 1 0 100%; width: 100%; border: 1px solid color-mix(in srgb, var(--on-ink) 35%, transparent); border-radius: 999px; padding: 3px 8px; background: color-mix(in srgb, var(--on-ink) 8%, transparent); color: var(--on-ink); opacity: 1; font-size: var(--fs-11); }
.trn-m-submit-mini { order: 3; margin-left: auto; min-height: 44px; padding: 0 14px; border: 0; border-radius: 999px; background: var(--action); color: var(--action-ink); font-size: var(--fs-12); font-weight: 700; }
.trn-m-exam-head .trn-m-cover-kicker { color: var(--ink-dim); opacity: 1; }
.trn-m-exam-intro { padding-top: 6px; }
.trn-m-exam-facts { display: grid; grid-template-columns: repeat(4, minmax(0,1fr)); gap: 6px; margin: 14px 0; }
.trn-m-exam-facts div { border: 1.3px solid var(--line-control); border-radius: 10px; background: var(--surface-0); padding: 8px; text-align: center; }
.trn-m-exam-facts b { display: block; font-size: var(--fs-20); }
.trn-m-exam-facts span { font-size: var(--fs-12); color: var(--ink-faint); }
.trn-m-exam-due { font-size: var(--fs-12); color: var(--ink-dim); }
.trn-m-exam-passed { border-left: 3px solid var(--ok); background: var(--surface-2); padding: 8px 10px; border-radius: 8px; font-size: var(--fs-12); }
.trn-m-exam-questions { margin-top: 12px; }
.trn-m-exam-head { display:flex; justify-content:space-between; align-items:center; gap:8px; font-size:var(--fs-12); color:var(--ink-dim); margin: 2px 0 8px; }
.trn-m-exam-dots { display:flex; flex-wrap:wrap; gap:6px; margin-top:12px; }
.trn-m-exam-dot { width:18px; height:18px; border-radius:50%; border:1.3px solid var(--line-control); background:var(--surface-0); padding:0; }
.trn-m-exam-dot.is-done { background:var(--surface-3); border-color:var(--ink-faint); }
.trn-m-exam-dot.is-on { background:var(--action); border-color:var(--edge); box-shadow:0 0 0 2px var(--surface-0) inset; }
.trn-m-exam-nav { display:flex; align-items:center; justify-content:space-between; gap:8px; margin-top:10px; flex-wrap:wrap; }
.trn-m-exam-nav .trn-faint { flex:1; text-align:center; min-width:120px; }
.trn-m-exam-footer { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-top: 14px; border-top:1px dashed var(--line); padding-top:12px; }
.trn-m-exam-footer span { font-size: var(--fs-12); color: var(--ink-faint); }
.trn-m-exam-result { border: 1.4px solid var(--line-control); border-radius: 12px; background: var(--surface-0); padding: 12px; margin-bottom: 10px; }
.trn-m-exam-result h2 { margin: 0 0 3px; font-size: var(--fs-24); }
.trn-m-exam-result p { margin: 0; font-size: var(--fs-12); color: var(--ink-dim); }
.trn-m-exam-review { margin-top: 10px; }
.trn-m-exam-review h2 { font-size: var(--fs-20); }
.trn-m-review-item { border-bottom: 1px dashed var(--line); padding: 8px 0; }
.trn-m-review-item p { margin: 2px 0; font-size: var(--fs-12); }
.trn-faint { color: var(--ink-faint); font-size: var(--fs-12); }
.trn-danger { color: var(--danger-bright); font-size: var(--fs-12); }
.trn-ok { color: var(--ok); font-size: var(--fs-12); }
.trn-question-head { display: flex; justify-content: space-between; gap: 8px; font-size: var(--fs-12); }
</style>
