<script setup>
/** 培训数据：完成率、逾期、通过率、学时；口径统一按所选区间。 */
import { computed, onMounted, ref } from 'vue'
import { trainingAdminApi, errorMessage } from '../../../utils/trainingApi'
import { formatMinutes, progressLevel } from '../../../utils/trainingFormat'
import { employeeTitle } from '../../../utils/employeeTitle'
import TrainingIcon from '../components/TrainingIcon.vue'
import LuyunDatePicker from '../../../components/ui/LuyunDatePicker.vue'

const loading = ref(true)
const error = ref('')
const summary = ref(null)
const courses = ref([])
const people = ref([])
const overdue = ref([])
const preset = ref('7d')
const start = ref('')
const end = ref('')
const exporting = ref(false)
const exportNote = ref('')

function iso(date) {
  const pad = (n) => String(n).padStart(2, '0')
  return date.getFullYear() + '-' + pad(date.getMonth() + 1) + '-' + pad(date.getDate())
}

function applyPreset(key) {
  preset.value = key
  const now = new Date()
  if (key === 'today') {
    start.value = iso(now)
    end.value = iso(now)
  } else if (key === '30d') {
    const from = new Date(now)
    from.setDate(from.getDate() - 29)
    start.value = iso(from)
    end.value = iso(now)
  } else {
    const from = new Date(now)
    from.setDate(from.getDate() - 6)
    start.value = iso(from)
    end.value = iso(now)
  }
  load()
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    const params = { start: start.value, end: end.value }
    const [s, c, p, o] = await Promise.all([
      trainingAdminApi.get('/stats/summary', params),
      trainingAdminApi.get('/stats/courses', params),
      trainingAdminApi.get('/stats/people', params),
      trainingAdminApi.get('/stats/overdue', params),
    ])
    summary.value = s
    courses.value = c.items || []
    people.value = p.items || []
    overdue.value = o.items || []
  } catch (err) {
    error.value = errorMessage(err)
  } finally {
    loading.value = false
  }
}

async function exportCsv() {
  exporting.value = true
  exportNote.value = ''
  try {
    const job = await trainingAdminApi.post('/export', { start: start.value, end: end.value })
    const id = job.job_id || job.id
    for (let i = 0; i < 100; i += 1) {
      const state = await trainingAdminApi.get('/export/' + id)
      if (state.state === 'done' || state.status === 'done') {
        window.location.href = trainingAdminApi.downloadUrl('/export/' + id + '/download')
        exportNote.value = '已开始下载'
        break
      }
      if (state.state === 'failed' || state.status === 'failed') throw new Error(state.error || '导出失败')
      await new Promise((resolve) => setTimeout(resolve, 1500))
    }
  } catch (err) {
    error.value = errorMessage(err)
  } finally {
    exporting.value = false
  }
}

const rate = computed(() => summary.value?.completion_rate || 0)

onMounted(() => applyPreset('30d'))
</script>

<template>
  <div class="trn-stack">
    <div class="trn-row is-between">
      <div class="trn-date-range">
        <button type="button" class="trn-chip" :class="{ 'is-on': preset === 'today' }" @click="applyPreset('today')">今天</button>
        <button type="button" class="trn-chip" :class="{ 'is-on': preset === '7d' }" @click="applyPreset('7d')">近 7 天</button>
        <button type="button" class="trn-chip" :class="{ 'is-on': preset === '30d' }" @click="applyPreset('30d')">近 30 天</button>
        <span class="trn-faint">或</span>
        <LuyunDatePicker v-model="start" aria-label="起始日期" class="trn-date-picker" />
        <span class="trn-faint">至</span>
        <LuyunDatePicker v-model="end" aria-label="结束日期" class="trn-date-picker" />
        <button type="button" class="trn-btn is-sm" @click="load">查询</button>
      </div>
      <button type="button" class="trn-btn" :disabled="exporting" @click="exportCsv">
        <TrainingIcon name="download" />{{ exporting ? '导出中…' : '导出 CSV' }}
      </button>
    </div>
    <p v-if="exportNote" class="trn-link">{{ exportNote }}</p>

    <div v-if="loading" class="trn-empty">正在统计…</div>
    <div v-else-if="error" class="trn-empty">{{ error }}</div>
    <template v-else-if="summary">
      <div class="trn-stats">
        <div class="trn-stat"><div class="trn-stat-label">应完成</div><div class="trn-stat-num">{{ summary.required || 0 }}<small>人次</small></div><div class="trn-stat-sub">区间内到期或完成</div></div>
        <div class="trn-stat is-accent"><div class="trn-stat-label">完成率</div><div class="trn-stat-num">{{ rate }}<small>%</small></div><div class="trn-stat-sub">{{ summary.completed || 0 }} / {{ summary.required || 0 }}</div></div>
        <div class="trn-stat"><div class="trn-stat-label">逾期</div><div class="trn-stat-num">{{ summary.overdue || 0 }}<small>人</small></div><div class="trn-stat-sub">到期未完成</div></div>
        <div class="trn-stat"><div class="trn-stat-label">平均学时</div><div class="trn-stat-num">{{ formatMinutes(summary.minutes ? summary.minutes / Math.max(1, summary.people) : 0) }}</div><div class="trn-stat-sub">视频 + 图文 + 考试</div></div>
        <div class="trn-stat"><div class="trn-stat-label">考试通过率</div><div class="trn-stat-num">{{ summary.exam_pass_rate || 0 }}<small>%</small></div><div class="trn-stat-sub">{{ summary.exam_passed || 0 }} / {{ summary.exam_total || 0 }} 人次</div></div>
      </div>

      <div class="trn-split">
        <section class="trn-card">
          <h2 class="trn-h3">按课程</h2>
          <div class="trn-table-wrap">
            <table class="trn-table">
              <thead><tr><th>课程</th><th>应完成</th><th>已完成</th><th>逾期</th><th>完成率</th></tr></thead>
              <tbody>
                <tr v-for="row in courses" :key="row.course_id || row.id">
                  <td>{{ row.title }}</td>
                  <td>{{ row.assigned || 0 }}</td>
                  <td>{{ row.completed || 0 }}</td>
                  <td :class="{ 'trn-danger': row.overdue }">{{ row.overdue || 0 }}</td>
                  <td>
                    <div class="trn-progress"><i :class="'trn-lvl-' + progressLevel((row.rate || 0) / 100)" /></div>
                    <span class="trn-faint">{{ row.rate || 0 }}%</span>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <p v-if="!courses.length" class="trn-empty">这个区间还没有课程数据。</p>
        </section>

        <aside class="trn-stack">
          <section class="trn-card">
            <h2 class="trn-h3">逾期名单</h2>
            <div v-if="!overdue.length" class="trn-empty">没有逾期。</div>
            <div v-else class="trn-stack">
              <div v-for="row in overdue" :key="row.employee_id + '-' + row.course_id" class="trn-overdue-row">
                <div class="trn-row is-between">
                  <b>{{ row.employee_name }}</b>
                  <span class="trn-badge is-warn">逾期 {{ row.days_overdue }} 天</span>
                </div>
                <span class="trn-faint">{{ row.course_title }} · {{ row.done_chapters }}/{{ row.total_chapters }} 章</span>
              </div>
            </div>
          </section>
        </aside>
      </div>

      <section class="trn-card">
        <h2 class="trn-h3">按人</h2>
        <div class="trn-table-wrap">
          <table class="trn-table">
            <thead><tr><th>员工</th><th>岗位</th><th>应完成</th><th>已完成</th><th>逾期</th><th>完成率</th></tr></thead>
            <tbody>
              <tr v-for="row in people" :key="row.id">
                <td>{{ row.name }}</td>
                <td>{{ employeeTitle(row) || '—' }}</td>
                <td>{{ row.assigned || 0 }}</td>
                <td>{{ row.completed || 0 }}</td>
                <td :class="{ 'trn-danger': row.overdue }">{{ row.overdue || 0 }}</td>
                <td>{{ row.rate || 0 }}%</td>
              </tr>
            </tbody>
          </table>
        </div>
        <p v-if="!people.length" class="trn-empty">这个区间还没有人员数据。</p>
      </section>
    </template>
  </div>
</template>

<style scoped>
.trn-h3 { font-family: var(--font-display); font-size: var(--fs-20); font-weight: 800; margin: 0 0 8px; }
.trn-table-wrap { overflow-x: auto; }
.trn-table { width: 100%; border-collapse: collapse; font-size: var(--fs-12); }
.trn-table th { text-align: left; font-size: var(--fs-12); color: var(--ink-faint); font-weight: 600; padding: 7px 8px; border-bottom: 1px solid var(--line-control); white-space: nowrap; }
.trn-table td { padding: 8px; border-bottom: 1px solid var(--line); vertical-align: middle; }
.trn-overdue-row { border-bottom: 1px dashed var(--line); padding: 6px 0; }
.trn-overdue-row b { font-size: var(--fs-12); }
.trn-date-range .trn-date-picker { width: 150px; }
</style>
