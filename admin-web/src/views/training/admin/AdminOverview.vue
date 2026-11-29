<script setup>
/** 培训总览：先处理待签、看整体进度；数据都来自 /api/training/admin。 */
import { computed, onMounted, ref } from 'vue'
import { trainingAdminApi, errorMessage } from '../../../utils/trainingApi'
import { formatDateTime, formatMinutes, progressLevel } from '../../../utils/trainingFormat'
import TrainingIcon from '../components/TrainingIcon.vue'

const emit = defineEmits(['navigate'])
const loading = ref(true)
const error = ref('')
const data = ref(null)
const pending = ref([])
const busy = ref(0)

const stats = computed(() => data.value?.stats || {})
const courses = computed(() => data.value?.courses || [])
const exam = computed(() => data.value?.exam || { passed: 0, total: 0 })

async function load() {
  loading.value = true
  error.value = ''
  try {
    const [overview, practicals] = await Promise.all([
      trainingAdminApi.get('/overview'),
      trainingAdminApi.get('/practical', { status_value: 'pending' }),
    ])
    data.value = overview
    pending.value = practicals.items || []
  } catch (err) {
    error.value = errorMessage(err)
  } finally {
    loading.value = false
  }
}

async function approve(item) {
  if (!window.confirm('确认通过「' + item.employee_name + '」的「' + item.chapter_title + '」实操？')) return
  busy.value = item.id
  try {
    await trainingAdminApi.post('/practical/' + item.id + '/approve', {})
    await load()
  } catch (err) {
    error.value = errorMessage(err)
  } finally {
    busy.value = 0
  }
}

async function reject(item) {
  const reason = window.prompt('驳回理由（员工会看到）')
  if (!reason) return
  busy.value = item.id
  try {
    await trainingAdminApi.post('/practical/' + item.id + '/reject', { reason })
    await load()
  } catch (err) {
    error.value = errorMessage(err)
  } finally {
    busy.value = 0
  }
}

onMounted(load)
</script>

<template>
  <div v-if="loading" class="trn-empty">正在加载培训总览…</div>
  <div v-else-if="error" class="trn-empty">
    {{ error }}
    <button type="button" class="trn-btn is-sm" @click="load">重试</button>
  </div>
  <div v-else class="trn-stack">
    <div class="trn-stats">
      <div class="trn-stat">
        <div class="trn-stat-label">在学</div>
        <div class="trn-stat-num">{{ stats.active || 0 }}<small>人</small></div>
        <div class="trn-stat-sub">已完成 {{ stats.completed || 0 }} 人</div>
      </div>
      <div class="trn-stat">
        <div class="trn-stat-label">完成率</div>
        <div class="trn-stat-num">{{ stats.completion_rate || 0 }}<small>%</small></div>
        <div class="trn-stat-sub">按当前应完成报名</div>
      </div>
      <div class="trn-stat">
        <div class="trn-stat-label">逾期</div>
        <div class="trn-stat-num">{{ stats.overdue || 0 }}<small>人</small></div>
        <div class="trn-stat-sub">到期未完成</div>
      </div>
      <div class="trn-stat is-accent">
        <div class="trn-stat-label">待签实操</div>
        <div class="trn-stat-num">{{ stats.pending_practical || 0 }}<small>份</small></div>
        <div class="trn-stat-sub">超过 48 小时 {{ stats.pending_practical_old || 0 }} 份</div>
      </div>
      <div class="trn-stat">
        <div class="trn-stat-label">考试通过率</div>
        <div class="trn-stat-num">{{ stats.exam_pass_rate || 0 }}<small>%</small></div>
        <div class="trn-stat-sub">{{ exam.passed || 0 }} / {{ exam.total || 0 }} 人次</div>
      </div>
    </div>

    <div class="trn-split">
      <div class="trn-stack">
        <section class="trn-card">
          <div class="trn-row is-between">
            <div>
              <h2 class="trn-h3">今天先处理</h2>
              <p class="trn-muted">待签的实操、快到期的课都在这里。</p>
            </div>
            <button type="button" class="trn-link" @click="emit('navigate', 'archive')">全部档案 →</button>
          </div>
          <div v-if="!pending.length" class="trn-empty">没有待签的实操。</div>
          <div v-else class="trn-stack">
            <article v-for="item in pending" :key="item.id" class="trn-queue-item">
              <div class="trn-queue-icon"><TrainingIcon name="camera" /></div>
              <div class="trn-queue-main">
                <b>{{ item.employee_name }} 提交了「{{ item.chapter_title }}」实操</b>
                <span>{{ item.course_title }} · {{ formatDateTime(item.created_at) }}</span>
                <small v-if="item.note">{{ item.note }}</small>
              </div>
              <div class="trn-queue-actions">
                <button type="button" class="trn-btn is-sm is-primary" :disabled="busy === item.id" @click="approve(item)">通过</button>
                <button type="button" class="trn-btn is-sm" :disabled="busy === item.id" @click="reject(item)">驳回</button>
              </div>
            </article>
          </div>
        </section>

        <section class="trn-card">
          <div class="trn-row is-between">
            <div>
              <h2 class="trn-h3">课程进度</h2>
              <p class="trn-muted">按已发布课程看整体完成。</p>
            </div>
            <button type="button" class="trn-link" @click="emit('navigate', 'courses')">课程库 →</button>
          </div>
          <div v-if="!courses.length" class="trn-empty">还没有已发布的课程。</div>
          <div v-else class="trn-stack">
            <div v-for="course in courses" :key="course.id" class="trn-course-line">
              <div class="trn-row is-between">
                <b>{{ course.title }}</b>
                <span class="trn-faint">{{ course.completed_count }} / {{ course.active_count + course.completed_count }} · {{ course.progress }}%</span>
              </div>
              <div class="trn-progress"><i :class="'trn-lvl-' + progressLevel(course.progress / 100)" /></div>
            </div>
          </div>
        </section>
      </div>

      <aside class="trn-stack">
        <section class="trn-card is-soft">
          <h2 class="trn-h3">培训档案</h2>
          <p class="trn-muted">一个人一页：报了哪些课、学到哪、考过几次、实操谁签的。</p>
          <button type="button" class="trn-btn is-block" @click="emit('navigate', 'archive')">打开档案</button>
        </section>
        <section class="trn-card">
          <h2 class="trn-h3">快捷入口</h2>
          <div class="trn-stack">
            <button type="button" class="trn-btn" @click="emit('navigate', 'questions')">题库</button>
            <button type="button" class="trn-btn" @click="emit('navigate', 'exams')">考试</button>
            <button type="button" class="trn-btn" @click="emit('navigate', 'stats')">培训数据</button>
            <button type="button" class="trn-btn" @click="emit('navigate', 'settings')">培训设置</button>
          </div>
        </section>
      </aside>
    </div>
  </div>
</template>

<style scoped>
.trn-h3 { font-family: var(--font-display); font-size: var(--fs-20); font-weight: 800; margin: 0 0 2px; }
.trn-queue-item { display: flex; gap: 10px; align-items: flex-start; padding: 10px 0; border-top: 1px solid var(--line); }
.trn-queue-item:first-child { border-top: 0; }
.trn-queue-icon { width: 34px; height: 34px; border-radius: 10px; border: 1.4px solid var(--edge); background: var(--surface-2); display: flex; align-items: center; justify-content: center; flex: none; }
.trn-queue-main { flex: 1; min-width: 0; }
.trn-queue-main b { display: block; font-size: var(--fs-13); }
.trn-queue-main span { display: block; font-size: var(--fs-12); color: var(--ink-faint); margin-top: 2px; }
.trn-queue-main small { display: block; font-size: var(--fs-12); color: var(--ink-dim); margin-top: 4px; }
.trn-queue-actions { display: flex; gap: 6px; flex: none; }
.trn-course-line { display: grid; gap: 5px; }
.trn-course-line b { font-size: var(--fs-13); }
@media (max-width: 720px) { .trn-queue-actions { width: 100%; } .trn-queue-item { flex-wrap: wrap; } }
</style>
