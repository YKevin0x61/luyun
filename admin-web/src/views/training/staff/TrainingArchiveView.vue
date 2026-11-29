<script setup>
/** 员工培训档案：累计学时、在学与已完成。 */
import { computed, onMounted, ref } from 'vue'
import { RouterLink } from 'vue-router'
import { useScopedStylesheet } from '../../../composables/useScopedStylesheet'
import { trainingStaffApi, errorMessage } from '../../../utils/trainingApi'
import { formatMinutes, progressLevel } from '../../../utils/trainingFormat'
import {
  TRAINING_STAFF_HOME_PATH,
  TRAINING_VIDEOS_PATH,
  trainingStaffCoursePath,
} from '../../../utils/trainingPaths'

useScopedStylesheet('/training.css')

const state = ref('loading')
const errorText = ref('')
const data = ref(null)

const stats = computed(() => data.value?.stats || {})
const items = computed(() => data.value?.items || [])
const active = computed(() => items.value.filter((row) => row.status === 'active'))
const completed = computed(() => items.value.filter((row) => row.status === 'completed'))

onMounted(async () => {
  try {
    data.value = await trainingStaffApi.get('/me/archive')
    state.value = 'ready'
  } catch (err) {
    errorText.value = errorMessage(err)
    state.value = 'error'
  }
})
</script>

<template>
  <div class="trn-staff-page">
    <RouterLink class="trn-m-back" :to="TRAINING_STAFF_HOME_PATH">← 我的培训</RouterLink>
    <header class="trn-staff-head">
      <p class="trn-staff-kicker">培训档案</p>
      <h1 class="trn-staff-title">我的档案</h1>
      <p class="trn-staff-lead">学过的、考过的，都记在这里。换岗或离职后历史仍保留。</p>
    </header>

    <div v-if="state === 'loading'" class="trn-empty">正在加载档案…</div>
    <div v-else-if="state === 'error'" class="trn-empty">{{ errorText }}</div>

    <template v-else>
      <div class="trn-m-archive-stats">
        <div class="trn-stat"><span>累计学时</span><b>{{ formatMinutes(stats.minutes) }}</b><em>视频 + 图文 + 考试</em></div>
        <div class="trn-stat"><span>学完课程</span><b>{{ stats.completed_courses || 0 }}</b><em>按当前版本算</em></div>
        <div class="trn-stat"><span>在学</span><b>{{ stats.active || 0 }}</b><em>门课程</em></div>
        <div class="trn-stat"><span>逾期</span><b>{{ stats.overdue || 0 }}</b><em>门课程</em></div>
      </div>

      <section class="trn-m-section">
        <div class="trn-m-section-head"><h2>在学</h2><span>{{ active.length }} 门</span></div>
        <p v-if="!active.length" class="trn-empty">现在没有在学的课程。</p>
        <RouterLink v-for="item in active" :key="item.enrollment_id" class="trn-m-archive-course" :to="trainingStaffCoursePath(item.course_id)">
          <div class="trn-m-archive-course-head">
            <b>{{ item.title }}</b>
            <span class="trn-badge" :class="item.overdue ? 'is-danger' : 'is-warn'">{{ item.overdue ? '逾期' : '进行中' }}</span>
          </div>
          <p>{{ item.completed_chapters }} / {{ item.total_chapters }} 章 · {{ item.due_at ? '截止 ' + item.due_at.slice(0, 10) : '未设截止' }}</p>
          <div class="trn-progress"><i :class="'trn-lvl-' + progressLevel((item.progress || 0) / 100)" /></div>
        </RouterLink>
      </section>

      <section class="trn-m-section">
        <div class="trn-m-section-head"><h2>已完成</h2><span>{{ completed.length }} 门</span></div>
        <p v-if="!completed.length" class="trn-empty">还没有学完的课程。</p>
        <RouterLink v-for="item in completed" :key="item.enrollment_id" class="trn-m-archive-course" :to="trainingStaffCoursePath(item.course_id)">
          <div class="trn-m-archive-course-head">
            <b>{{ item.title }}</b>
            <span class="trn-badge is-ok">已学完</span>
          </div>
          <p>{{ item.completed_at ? '完成于 ' + item.completed_at.slice(0, 10) : '已完成' }} · {{ item.total_chapters }} 章</p>
        </RouterLink>
      </section>

      <RouterLink class="trn-m-archive-link" :to="TRAINING_VIDEOS_PATH">
        <span>菜品视频库</span><em>单条教学，不计入课程完成率</em><b>去看 →</b>
      </RouterLink>
    </template>
  </div>
</template>

<style scoped>
.trn-m-back { display: inline-flex; min-height: 44px; align-items: center; padding: 0 13px; border: 1.4px solid var(--line-control); border-radius: 999px; background: var(--surface-0); color: var(--ink); font-size: var(--fs-12); font-weight: 700; margin-bottom: 10px; }
.trn-m-archive-stats { display: grid; grid-template-columns: repeat(2, minmax(0,1fr)); gap: 8px; margin: 12px 0 6px; }
.trn-m-archive-stats .trn-stat { padding: 10px 11px; }
.trn-m-archive-stats .trn-stat b { font-size: var(--fs-24); }
.trn-m-archive-stats .trn-stat span, .trn-m-archive-stats .trn-stat em { display: block; font-size: var(--fs-12); }
.trn-m-section { margin-top: 18px; }
.trn-m-section-head { display: flex; justify-content: space-between; align-items: baseline; margin-bottom: 7px; }
.trn-m-section-head h2 { margin: 0; font-size: var(--fs-20); }
.trn-m-section-head span { font-size: var(--fs-12); color: var(--ink-faint); }
.trn-m-archive-course { display: block; border: 1.3px solid var(--line-control); border-radius: 11px; background: var(--surface-0); padding: 9px 10px; margin-bottom: 7px; color: var(--ink); }
.trn-m-archive-course-head { display: flex; justify-content: space-between; gap: 8px; align-items: center; }
.trn-m-archive-course-head b { font-size: var(--fs-12); }
.trn-m-archive-course p { margin: 3px 0 5px; font-size: var(--fs-12); color: var(--ink-faint); }
.trn-m-archive-link { display: flex; align-items: center; gap: 8px; border: 1.4px solid var(--line-control); border-radius: 11px; background: var(--surface-0); padding: 10px; margin-top: 18px; color: var(--ink); }
.trn-m-archive-link span { font-weight: 700; font-size: var(--fs-12); }
.trn-m-archive-link em { flex: 1; font-style: normal; font-size: var(--fs-12); color: var(--ink-faint); }
.trn-m-archive-link b { color: var(--accent); font-size: var(--fs-12); }
</style>
