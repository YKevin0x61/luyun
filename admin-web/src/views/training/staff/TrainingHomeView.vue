<script setup>
/** 员工「我的培训」：待学、进行中、已完成、视频库、档案。 */
import { computed, onMounted, ref } from 'vue'
import { RouterLink } from 'vue-router'
import { useScopedStylesheet } from '../../../composables/useScopedStylesheet'
import { trainingStaffApi, errorMessage } from '../../../utils/trainingApi'
import { formatMinutes, progressLevel } from '../../../utils/trainingFormat'
import {
  TRAINING_ARCHIVE_PATH, TRAINING_VIDEOS_PATH,
  trainingStaffChapterPath, trainingStaffCoursePath, trainingStaffExamPath,
} from '../../../utils/trainingPaths'

useScopedStylesheet('/training.css')

const state = ref('loading')
const errorText = ref('')
const data = ref({ stats: {}, items: [] })

const stats = computed(() => data.value.stats || {})
const active = computed(() => (data.value.items || []).filter((row) => row.status === 'active'))
const completed = computed(() => (data.value.items || []).filter((row) => row.status === 'completed'))
const focus = computed(() => active.value.slice().sort((a, b) => {
  if (a.overdue !== b.overdue) return a.overdue ? -1 : 1
  const da = a.days_left === null || a.days_left === undefined ? 9999 : a.days_left
  const db = b.days_left === null || b.days_left === undefined ? 9999 : b.days_left
  return da - db
})[0] || null)

function dueText(row) {
  if (!row || row.days_left === null || row.days_left === undefined) return '不限时间'
  if (row.days_left < 0) return '已逾期 ' + Math.abs(row.days_left) + ' 天'
  if (row.days_left === 0) return '今天截止'
  if (row.days_left === 1) return '明天截止'
  return '还剩 ' + row.days_left + ' 天'
}

function continueLink(row) {
  if (!row) return TRAINING_VIDEOS_PATH
  if (row.exam_task && row.exam_task.status === 'assigned' && row.completed_chapters >= row.total_chapters) {
    return trainingStaffExamPath(row.exam_task.id)
  }
  if (row.next_chapter_id) return trainingStaffChapterPath(row.course_id, row.next_chapter_id)
  return trainingStaffCoursePath(row.course_id)
}

function nextLabel(row) {
  if (!row) return '去课程'
  if (row.exam_task && row.exam_task.status === 'assigned' && row.completed_chapters >= row.total_chapters) return '去考试'
  return row.next_chapter_title ? '继续：' + row.next_chapter_title : '打开课程'
}

onMounted(async () => {
  try {
    data.value = await trainingStaffApi.get('/home')
    state.value = 'ready'
  } catch (err) {
    errorText.value = errorMessage(err)
    state.value = 'error'
  }
})
</script>

<template>
  <div class="trn-staff-page">
    <header class="trn-staff-head">
      <p class="trn-staff-kicker">培训 · 我的学习</p>
      <h1 class="trn-staff-title">我的培训</h1>
      <p class="trn-staff-lead">这个月要学 {{ stats.assigned || 0 }} 门，学完 {{ stats.completed || 0 }} 门。到期前会提醒你，学完还能回看。</p>
    </header>

    <div v-if="state === 'loading'" class="trn-empty">正在读你的学习进度…</div>
    <div v-else-if="state === 'error'" class="trn-empty">{{ errorText }}</div>
    <template v-else>
      <article v-if="focus" class="trn-focus">
        <div class="trn-focus-top">
          <span class="trn-focus-kicker">{{ focus.overdue ? '已经逾期' : '接下来要学' }}</span>
          <span class="trn-badge" :class="focus.overdue ? 'is-warn' : ''">{{ dueText(focus) }}</span>
        </div>
        <h2>{{ focus.title }}</h2>
        <p class="trn-focus-sub">{{ focus.next_chapter_title || '课程已学完，可以回看' }} · {{ focus.completed_chapters }}/{{ focus.total_chapters }} 章</p>
        <div class="trn-progress"><i :class="'trn-lvl-' + progressLevel((focus.progress || 0) / 100)" /></div>
        <RouterLink class="trn-focus-link" :to="continueLink(focus)">{{ nextLabel(focus) }} →</RouterLink>
      </article>

      <div class="trn-m-stat-grid">
        <div class="trn-m-stat"><span>待学</span><b>{{ stats.not_started || 0 }}</b><em>门</em></div>
        <div class="trn-m-stat is-accent"><span>进行中</span><b>{{ stats.active || 0 }}</b><em>门</em></div>
        <div class="trn-m-stat"><span>已完成</span><b>{{ stats.completed || 0 }}</b><em>门</em></div>
        <div class="trn-m-stat"><span>本月学时</span><b>{{ formatMinutes(stats.minutes || 0) }}</b><em>视频+图文</em></div>
      </div>

      <section class="trn-m-section">
        <div class="trn-m-section-head"><h2>还没学完</h2><span>{{ active.length }} 门</span></div>
        <div v-if="!active.length" class="trn-empty">没有待学的课程。</div>
        <RouterLink v-for="row in active" :key="row.enrollment_id" class="trn-m-course" :to="trainingStaffCoursePath(row.course_id)">
          <span class="trn-m-thumb" :class="{ 'is-photo': row.cover_url }">
            <img v-if="row.cover_url" :src="row.cover_url" alt="" />
            <span v-if="row.cover_url" class="trn-m-thumb-label">{{ row.title.slice(0, 2) }}</span>
            <span v-else>{{ row.title.slice(0, 2) }}</span>
          </span>
          <span class="trn-m-course-main">
            <span class="trn-m-course-title">{{ row.title }}</span>
            <span class="trn-m-course-meta">{{ row.completed_chapters }}/{{ row.total_chapters }} 章 · {{ dueText(row) }}</span>
            <span class="trn-m-course-progress"><i :class="'trn-lvl-' + progressLevel((row.progress || 0) / 100)" /></span>
          </span>
          <span class="trn-badge" :class="row.overdue ? 'is-warn' : ''">{{ row.overdue ? '逾期' : (row.progress || 0) + '%' }}</span>
        </RouterLink>
      </section>

      <section class="trn-m-section">
        <div class="trn-m-section-head"><h2>学完了</h2><span>{{ completed.length }} 门</span></div>
        <div v-if="!completed.length" class="trn-empty">还没有学完的课程。</div>
        <RouterLink v-for="row in completed" :key="row.enrollment_id" class="trn-m-course is-done" :to="trainingStaffCoursePath(row.course_id)">
          <span class="trn-m-thumb" :class="{ 'is-photo': row.cover_url }">
            <img v-if="row.cover_url" :src="row.cover_url" alt="" />
            <span v-if="row.cover_url" class="trn-m-thumb-label">{{ row.title.slice(0, 2) }}</span>
            <span v-else>{{ row.title.slice(0, 2) }}</span>
          </span>
          <span class="trn-m-course-main">
            <span class="trn-m-course-title">{{ row.title }}</span>
            <span class="trn-m-course-meta">{{ row.completed_at ? row.completed_at.slice(0, 10) : '' }} · 已学完</span>
          </span>
          <span class="trn-badge is-ok">已学完</span>
        </RouterLink>
      </section>

      <div class="trn-m-links">
        <RouterLink to="/workbench/staff/training/videos">菜品视频库<span>按菜找做法 →</span></RouterLink>
        <RouterLink :to="TRAINING_ARCHIVE_PATH">我的档案<span>学时、考试、记录 →</span></RouterLink>
      </div>
    </template>
  </div>
</template>

<style scoped>
.trn-staff-head { margin-bottom: 14px; }
.trn-staff-kicker { font-size: var(--fs-12); color: var(--ink-faint); margin: 0 0 4px; }
.trn-staff-title { font-family: var(--font-display); font-size: var(--fs-24); line-height: 1.15; font-weight: 800; margin: 0; }
.trn-staff-lead { font-size: var(--fs-12); color: var(--ink-dim); margin: 6px 0 0; line-height: 1.55; }
.trn-focus { display: block; border: var(--edge-w) solid var(--edge); border-radius: 18px; background: var(--action-soft); box-shadow: var(--paper-shadow-sm); padding: 14px 15px; margin-bottom: 12px; color: var(--ink); }
.trn-focus-top { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
.trn-focus-kicker { font-size: var(--fs-12); font-weight: 700; color: var(--warn); }
.trn-focus h2 { font-family: var(--font-display); font-size: var(--fs-24); font-weight: 800; margin: 8px 0 4px; }
.trn-focus-sub { font-size: var(--fs-12); color: var(--ink-dim); margin: 0 0 8px; }
.trn-focus-link { display: inline-flex; margin-top: 9px; font-size: var(--fs-12); font-weight: 700; color: var(--ink); }
.trn-m-stat-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; margin-top: 12px; }
.trn-m-stat { border: 1.4px solid var(--line-control); border-radius: 13px; background: var(--surface-0); padding: 10px 11px; }
.trn-m-stat.is-accent { background: var(--action-soft); }
.trn-m-stat span { display: block; font-size: var(--fs-12); color: var(--ink-faint); }
.trn-m-stat b { display: block; font-family: var(--font-display); font-size: var(--fs-24); font-weight: 800; line-height: 1.2; margin-top: 2px; }
.trn-m-stat em { display: block; font-style: normal; font-size: var(--fs-12); color: var(--ink-faint); }
.trn-m-section { margin-top: 20px; }
.trn-m-section-head { display: flex; align-items: baseline; justify-content: space-between; margin-bottom: 8px; }
.trn-m-section-head h2 { font-family: var(--font-display); font-size: var(--fs-20); font-weight: 800; margin: 0; }
.trn-m-section-head span { font-size: var(--fs-12); color: var(--ink-faint); }
.trn-m-course { display: flex; align-items: center; gap: 10px; padding: 10px 0; border-bottom: 1px solid var(--line); color: var(--ink); }
.trn-m-course:last-of-type { border-bottom: 0; }
.trn-m-thumb { position: relative; width: 58px; height: 58px; border-radius: 10px; border: 1.4px solid var(--edge); overflow: hidden; background: var(--surface-3); display: flex; align-items: center; justify-content: center; flex: none; font-family: var(--font-song); font-size: var(--fs-12); letter-spacing: 2px; writing-mode: vertical-rl; }
.trn-m-thumb img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }
.trn-m-thumb.is-photo { writing-mode: horizontal-tb; }
.trn-m-thumb-label { position: absolute; left: 4px; bottom: 4px; writing-mode: vertical-rl; text-orientation: upright; letter-spacing: 1px; font-family: var(--font-song); font-size: var(--fs-11); color: var(--on-ink); text-shadow: 0 1px 3px var(--edge); }
.trn-m-course-main { flex: 1; min-width: 0; }
.trn-m-course-title { display: block; font-size: var(--fs-13); font-weight: 700; }
.trn-m-course-meta { display: block; font-size: var(--fs-12); color: var(--ink-faint); margin-top: 2px; }
.trn-m-course-progress { display: block; height: 4px; background: var(--surface-3); border-radius: 99px; overflow: hidden; margin-top: 6px; }
.trn-m-course-progress i, .trn-progress i { display: block; height: 100%; background: var(--action); border-radius: inherit; }
.trn-m-links { display: grid; gap: 8px; margin-top: 18px; }
.trn-m-links a { display: flex; justify-content: space-between; align-items: center; padding: 12px 13px; border: 1.4px solid var(--line-control); border-radius: 12px; background: var(--surface-0); color: var(--ink); font-size: var(--fs-12); font-weight: 700; }
.trn-m-links a span { font-size: var(--fs-12); color: var(--ink-faint); font-weight: 400; }
.trn-badge.is-ok { color: var(--ok); }
</style>
