<script setup>
/** 培训档案：按人一页。只给培训管理员和本人看，不进公共花名册。 */
import { computed, onMounted, ref } from 'vue'
import { trainingAdminApi, errorMessage } from '../../../utils/trainingApi'
import { ENROLLMENT_STATUS, formatDateTime, formatMinutes, progressLevel } from '../../../utils/trainingFormat'
import { employeeTitle } from '../../../utils/employeeTitle'
import TrainingIcon from '../components/TrainingIcon.vue'

const loading = ref(true)
const error = ref('')
const items = ref([])
const keyword = ref('')
const selected = ref(null)
const detail = ref(null)
const detailLoading = ref(false)

const filtered = computed(() => {
  const q = keyword.value.trim()
  if (!q) return items.value
  return items.value.filter((row) => (row.name || '').includes(q) || employeeTitle(row).includes(q))
})

async function load() {
  loading.value = true
  error.value = ''
  try {
    const data = await trainingAdminApi.get('/archive')
    items.value = data.items || []
    if (!selected.value && items.value.length) await openPerson(items.value[0])
  } catch (err) {
    error.value = errorMessage(err)
  } finally {
    loading.value = false
  }
}

async function openPerson(row) {
  selected.value = row
  detailLoading.value = true
  try {
    detail.value = await trainingAdminApi.get('/archive/' + row.id)
  } catch (err) {
    error.value = errorMessage(err)
  } finally {
    detailLoading.value = false
  }
}

function pct(row) {
  return Math.round(((row.completed || 0) * 100) / Math.max(1, (row.assigned || 0) + (row.completed || 0)))
}

onMounted(load)
</script>

<template>
  <div class="trn-stack">
    <div class="trn-toolbar">
      <label class="trn-search">
        <TrainingIcon name="search" class="icon" />
        <input v-model="keyword" type="search" placeholder="搜姓名或岗位" />
      </label>
      <span class="trn-faint">{{ items.length }} 人在册</span>
    </div>

    <div v-if="loading" class="trn-empty">正在加载档案…</div>
    <div v-else-if="error" class="trn-empty">{{ error }}</div>
    <div v-else class="trn-split">
      <section class="trn-card">
        <div class="trn-archive-head">
          <span>员工</span><span>报名</span><span>完成</span><span>逾期</span><span>最近活动</span>
        </div>
        <button
          v-for="row in filtered"
          :key="row.id"
          type="button"
          class="trn-archive-row"
          :class="{ 'is-on': selected?.id === row.id }"
          @click="openPerson(row)"
        >
          <span class="trn-person">
            <span class="trn-avatar">{{ (row.name || '?').slice(0, 1) }}</span>
            <span class="trn-person-text"><b>{{ row.name }}</b><small>{{ employeeTitle(row) || '未设岗位' }}</small></span>
          </span>
          <span>{{ row.assigned || 0 }}</span>
          <span>{{ row.completed || 0 }}</span>
          <span :class="{ 'trn-danger': row.overdue }">{{ row.overdue || 0 }}</span>
          <span class="trn-faint">{{ formatDateTime(row.last_at).slice(5) }}</span>
        </button>
        <p class="trn-faint trn-archive-tip">点某个人看右侧详情。</p>
      </section>

      <aside class="trn-card">
        <div v-if="detailLoading" class="trn-empty">正在加载档案…</div>
        <div v-else-if="detail" class="trn-stack">
          <div class="trn-row">
            <span class="trn-avatar is-lg">{{ (detail.employee?.name || '?').slice(0, 1) }}</span>
            <div>
              <h2 class="trn-h3">{{ detail.employee?.name }}</h2>
              <p class="trn-faint">{{ employeeTitle(detail.employee) || '未设岗位' }} · {{ detail.employee?.hire_date || '未填入职日期' }}</p>
            </div>
          </div>
          <div class="trn-grid-2">
            <div class="trn-pstat"><b>{{ formatMinutes(detail.minutes) }}</b><span>累计学时</span></div>
            <div class="trn-pstat"><b>{{ detail.enrollments?.length || 0 }}</b><span>报名</span></div>
          </div>

          <div class="trn-staff-section-head"><span class="trn-staff-section-title">在学与完成</span></div>
          <div v-if="!detail.enrollments?.length" class="trn-empty">还没有报名记录。</div>
          <div v-else class="trn-stack">
            <div v-for="row in detail.enrollments" :key="row.id" class="trn-enroll-item">
              <div class="trn-row is-between">
                <b>{{ row.course_title || row.title }}</b>
                <span class="trn-badge">{{ ENROLLMENT_STATUS[row.status] || row.status }}</span>
              </div>
              <span class="trn-faint">v{{ row.version_no }} · {{ row.done_chapters || 0 }}/{{ row.total_chapters || 0 }} 章 · {{ row.due_at ? '截止 ' + formatDateTime(row.due_at).slice(0, 10) : '不限时间' }}</span>
              <div class="trn-progress"><i :class="'trn-lvl-' + progressLevel((row.progress || 0) / 100)" /></div>
            </div>
          </div>

          <div class="trn-staff-section-head"><span class="trn-staff-section-title">考试</span></div>
          <div v-if="!detail.attempts?.length" class="trn-empty">还没有考试记录。</div>
          <div v-else class="trn-stack">
            <div v-for="row in detail.attempts" :key="row.id" class="trn-row is-between trn-record-row">
              <span>{{ row.exam_title }}</span>
              <span :class="row.passed ? 'trn-ok' : 'trn-danger'">{{ row.score ?? '—' }} 分</span>
            </div>
          </div>

          <div class="trn-staff-section-head"><span class="trn-staff-section-title">实操</span></div>
          <div v-if="!detail.practicals?.length" class="trn-empty">还没有实操记录。</div>
          <div v-else class="trn-stack">
            <div v-for="row in detail.practicals" :key="row.id" class="trn-row is-between trn-record-row">
              <span>{{ row.chapter_title }}</span>
              <span class="trn-faint">{{ row.status }}</span>
            </div>
          </div>
        </div>
      </aside>
    </div>
  </div>
</template>

<style scoped>
.trn-h3 { font-family: var(--font-display); font-size: var(--fs-20); font-weight: 800; margin: 0; }
.trn-archive-head, .trn-archive-row { display: grid; grid-template-columns: minmax(120px, 1.6fr) .4fr .4fr .4fr .8fr; gap: 8px; align-items: center; text-align: left; }
.trn-archive-head { padding: 8px 10px; font-size: var(--fs-12); color: var(--ink-faint); border-bottom: 1px solid var(--line); }
.trn-archive-row { border: 0; border-bottom: 1px solid var(--line); background: transparent; padding: 9px 10px; cursor: pointer; width: 100%; font-size: var(--fs-12); }
.trn-archive-row.is-on { background: var(--action-soft); }
.trn-person { display: flex; align-items: center; gap: 8px; }
.trn-person-text b { display: block; font-size: var(--fs-12); }
.trn-person-text small { display: block; font-size: var(--fs-12); color: var(--ink-faint); }
.trn-avatar { width: 30px; height: 30px; border-radius: 50%; display: inline-flex; align-items: center; justify-content: center; background: var(--action-soft); border: 1.4px solid var(--line-control); font-weight: 800; font-size: var(--fs-12); flex: none; }
.trn-avatar.is-lg { width: 46px; height: 46px; font-size: var(--fs-16); }
.trn-archive-tip { margin-top: 10px; font-size: var(--fs-12); }
.trn-pstat { border: 1.4px solid var(--line-control); border-radius: 11px; background: var(--surface-2); padding: 8px; text-align: center; }
.trn-pstat b { display: block; font-family: var(--font-display); font-size: var(--fs-20); font-weight: 800; }
.trn-pstat span { display: block; font-size: var(--fs-12); color: var(--ink-faint); margin-top: 2px; }
.trn-record-row { padding: 6px 0; border-bottom: 1px dashed var(--line); font-size: var(--fs-12); }
.trn-ok { color: var(--ok); font-weight: 700; }
@media (max-width: 720px) { .trn-archive-head { display: none; } .trn-archive-row { grid-template-columns: minmax(100px, 1.6fr) .4fr .4fr .4fr; } .trn-archive-row > :last-child { display: none; } }
</style>
