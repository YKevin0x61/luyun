<script setup>
/** 员工课程详情：章节顺序、锁定状态、结业考试、截止日。 */
import { computed, onMounted, ref } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import { useScopedStylesheet } from '../../../composables/useScopedStylesheet'
import { trainingStaffApi, errorMessage } from '../../../utils/trainingApi'
import { CHAPTER_KIND, formatMinutes, progressLevel } from '../../../utils/trainingFormat'
import {
  TRAINING_STAFF_HOME_PATH,
  trainingStaffChapterPath, trainingStaffExamPath,
} from '../../../utils/trainingPaths'

useScopedStylesheet('/training.css')

const route = useRoute()
const router = useRouter()
const courseId = computed(() => Number(route.query.id || 0))
const state = ref('loading')
const errorText = ref('')
const course = ref(null)
const enrolling = ref(false)

const chapters = computed(() => course.value?.chapters || [])
const my = computed(() => course.value?.my || null)
const examTask = computed(() => course.value?.exam_task || null)
const allDone = computed(() => chapters.value.length > 0 && chapters.value.every((c) => c.progress?.status === 'completed'))
const examReady = computed(() => allDone.value && examTask.value && examTask.value.status === 'assigned')
const due = computed(() => {
  if (!my.value?.due_at) return ''
  const days = Math.ceil((new Date(my.value.due_at).getTime() - Date.now()) / 86400000)
  if (days < 0) return '已逾期 ' + Math.abs(days) + ' 天'
  if (days === 0) return '今天截止'
  if (days === 1) return '明天截止'
  return '还剩 ' + days + ' 天'
})

function statusText(chapter) {
  if (chapter.progress?.status === 'completed') return '已学完'
  if (chapter.progress?.status === 'locked' || chapter.locked) return '未解锁'
  return '去学习'
}

const CHAPTER_ICON = { video: '▶', richtext: '≡', quiz: '?', practical: '◉' }

function chapterIcon(kind) {
  return CHAPTER_ICON[kind] || '≡'
}

function openChapter(chapter) {
  if (chapter.locked) return
  router.push(trainingStaffChapterPath(courseId.value, chapter.id))
}

async function enroll() {
  enrolling.value = true
  try {
    course.value = await trainingStaffApi.post('/courses/' + courseId.value + '/enroll', {})
  } catch (err) {
    errorText.value = errorMessage(err)
  } finally {
    enrolling.value = false
  }
}

onMounted(async () => {
  if (!courseId.value) { state.value = 'error'; errorText.value = '缺少课程编号'; return }
  try {
    course.value = await trainingStaffApi.get('/courses/' + courseId.value)
    state.value = 'ready'
  } catch (err) {
    errorText.value = errorMessage(err)
    state.value = 'error'
  }
})
</script>

<template>
  <div class="trn-staff-page">
    <RouterLink class="trn-m-back" :to="TRAINING_STAFF_HOME_PATH">← 全部课程</RouterLink>
    <div v-if="state === 'loading'" class="trn-empty">正在加载课程…</div>
    <div v-else-if="state === 'error'" class="trn-empty">{{ errorText }}</div>
    <template v-else-if="course">
      <div class="trn-m-cover" :class="{ 'is-photo': course.cover_url }">
        <img v-if="course.cover_url" :src="course.cover_url" alt="" />
        <div class="trn-m-cover-body">
          <span class="trn-m-cover-kicker">{{ my ? '必修 · 培训课程' : '培训课程 · 可自选' }}</span>
          <h1>{{ course.title }}</h1>
          <p>{{ course.summary || '按章节学完，再做结业考试。' }}</p>
        </div>
      </div>

      <header class="trn-staff-head">
        <h2 class="trn-m-course-title-lg">{{ course.title }}</h2>
        <p class="trn-m-course-meta-lg">{{ chapters.length }} 章 · {{ formatMinutes(course.duration_minutes) }} · {{ examTask ? '结业考试' : '无结业考试' }}</p>
      </header>

      <div v-if="my" class="trn-m-progress-block">
        <div class="trn-m-progress-label"><span>已完成 {{ my.completed_chapters }} / {{ my.total_chapters }} 章</span><b>{{ my.progress }}%</b></div>
        <div class="trn-progress"><i :class="'trn-lvl-' + progressLevel((my.progress || 0) / 100)" /></div>
      </div>

      <p v-if="due" class="trn-m-deadline" :class="{ 'is-warn': due.includes('逾期') }">
        <b>{{ due }}</b><span v-if="my?.due_at">过了截止会记逾期，现在提交还来得及。</span>
      </p>

      <p class="trn-chapter-note">{{ course.summary }}</p>

      <div v-if="!my" class="trn-m-enroll">
        <p>这门课还没报名。自选课报名后从第一章开始学。</p>
        <button type="button" class="trn-btn is-primary is-block" :disabled="enrolling" @click="enroll">{{ enrolling ? '报名中…' : '报名学习' }}</button>
      </div>

      <section class="trn-m-section">
        <div class="trn-m-section-head"><h2>章节</h2><span>{{ course.allow_free_order ? '可自由顺序' : '按顺序学' }}</span></div>
        <button
          v-for="(chapter, index) in chapters"
          :key="chapter.id"
          type="button"
          class="trn-m-chapter"
          :class="{ 'is-locked': chapter.locked, 'is-current': chapter.progress?.status === 'unlocked' }"
          :disabled="chapter.locked"
          @click="openChapter(chapter)"
        >
          <span class="trn-m-chapter-icon" :class="'is-' + chapter.kind">{{ chapterIcon(chapter.kind) }}</span>
          <span class="trn-m-chapter-main">
            <span class="trn-m-chapter-title">{{ index + 1 }} · {{ chapter.title }}</span>
            <span class="trn-m-chapter-meta">{{ CHAPTER_KIND[chapter.kind] || chapter.kind }}<template v-if="chapter.kind === 'video' && chapter.video_duration_ms"> · {{ formatMinutes(chapter.video_duration_ms / 60000) }}</template></span>
          </span>
          <span class="trn-badge" :class="chapter.progress?.status === 'completed' ? 'is-ok' : chapter.locked ? 'is-muted' : 'is-warn'">{{ statusText(chapter) }}</span>
        </button>
      </section>

      <section v-if="examTask" class="trn-m-exam-card">
        <div class="trn-m-section-head"><h2>结业考试</h2><span>{{ examTask.status === 'passed' ? '已通过' : '章节学完才能考' }}</span></div>
        <p>考过才能算完成这门课。{{ examTask.best_score ? '目前最高 ' + examTask.best_score + ' 分。' : '还没有考过。' }}</p>
        <RouterLink v-if="examReady" class="trn-btn is-primary is-block" :to="trainingStaffExamPath(examTask.id)">去考试 →</RouterLink>
        <span v-else class="trn-btn is-block is-disabled">{{ examTask.status === 'passed' ? '已通过' : '先学完章节' }}</span>
      </section>
    </template>
  </div>
</template>

<style scoped>
.trn-m-back { display: inline-flex; min-height: 44px; align-items: center; padding: 0 14px; border: 1.4px solid var(--line-control); border-radius: 999px; background: var(--surface-0); color: var(--ink); font-size: var(--fs-12); font-weight: 700; margin-bottom: 12px; }
.trn-m-cover { position: relative; aspect-ratio: 16/9; border: var(--edge-w) solid var(--edge); border-radius: 16px; overflow: hidden; background: var(--ink);  box-shadow: var(--paper-shadow-sm); }
.trn-m-cover img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }
.trn-m-cover-body { position: absolute; left: 0; right: 0; bottom: 0; padding: 42px 16px 14px; z-index: var(--z-shell); background: linear-gradient(transparent, color-mix(in srgb, var(--ink) 72%, transparent)); }
.trn-m-cover h1 { color: var(--on-ink); text-shadow: 0 1px 2px var(--edge); }
.trn-m-cover-kicker { font-size: var(--fs-12); }
.trn-m-cover h1 { font-family: var(--font-song); font-size: var(--fs-24); font-weight: 700; margin: 5px 0 4px; }
.trn-m-cover p { font-size: var(--fs-12); margin: 0; line-height: 1.5; }
.trn-staff-head { margin: 12px 0 10px; }
.trn-m-course-title-lg { font-family: var(--font-display); font-size: var(--fs-24); font-weight: 800; margin: 0; }
.trn-m-course-meta-lg { font-size: var(--fs-12); color: var(--ink-faint); margin: 4px 0 0; }
.trn-m-progress-block { margin: 10px 0; }
.trn-m-progress-label { display: flex; justify-content: space-between; font-size: var(--fs-12); color: var(--ink-dim); margin-bottom: 4px; }
.trn-m-deadline { display: flex; flex-direction: column; gap: 2px; border-left: 3px solid var(--warn); background: var(--action-soft); border-radius: 9px; padding: 8px 10px; margin: 10px 0; }
.trn-m-deadline b { font-size: var(--fs-12); color: var(--warn); }
.trn-m-deadline span { font-size: var(--fs-12); color: var(--ink-dim); }
.trn-m-deadline.is-warn { border-left-color: var(--danger-bright); }
.trn-m-enroll { border: 1.4px dashed var(--line-control); border-radius: 12px; padding: 11px; margin: 12px 0; }
.trn-m-enroll p { font-size: var(--fs-12); color: var(--ink-dim); margin: 0 0 8px; }
.trn-m-section { margin-top: 18px; }
.trn-m-section-head { display: flex; align-items: baseline; justify-content: space-between; margin-bottom: 7px; }
.trn-m-section-head h2 { font-family: var(--font-display); font-size: var(--fs-20); font-weight: 800; margin: 0; }
.trn-m-section-head span { font-size: var(--fs-12); color: var(--ink-faint); }
.trn-m-chapter { display: flex; width: 100%; align-items: center; gap: 9px; text-align: left; padding: 9px 10px; border: 1.3px solid var(--line-control); border-radius: 11px; background: var(--surface-0); margin-bottom: 7px; color: var(--ink); cursor: pointer; }
.trn-m-chapter.is-current { border-color: var(--action); background: var(--action-soft); }
.trn-m-chapter.is-locked { opacity: .62; cursor: default; }
.trn-m-chapter-icon { width: 34px; height: 34px; border-radius: 9px; display: flex; align-items: center; justify-content: center; border: 1.3px solid var(--line-control); background: var(--surface-2); font-size: var(--fs-14); flex: none; }
.trn-m-chapter-icon.is-video { background: var(--danger-soft); }
.trn-m-chapter-icon.is-quiz { background: var(--ok-soft); }
.trn-m-chapter-icon.is-practical { background: var(--warn-soft); }
.trn-m-chapter-main { flex: 1; min-width: 0; }
.trn-m-chapter-title { display: block; font-size: var(--fs-12); font-weight: 700; }
.trn-m-chapter-meta { display: block; font-size: var(--fs-12); color: var(--ink-faint); margin-top: 2px; }
.trn-m-exam-card { border: 1.4px solid var(--line-control); border-radius: 13px; background: var(--surface-0); padding: 12px; margin-top: 18px; }
.trn-m-exam-card p { font-size: var(--fs-12); color: var(--ink-dim); margin: 0 0 8px; }
.is-block { width: 100%; }
.is-disabled { display: flex; align-items: center; justify-content: center; opacity: .6; }
.trn-m-course-progress { display: none; }
</style>
