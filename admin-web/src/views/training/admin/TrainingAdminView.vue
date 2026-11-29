<script setup>
/**
 * 培训管理（人事组）。八个入口按「干什么」收成五个一级页签：
 * 总览 / 课程（课程库·视频库）/ 题库 / 考试 / 档案（培训档案·数据），
 * 设置留在行末的齿轮。课程编辑器 / 题库详情 / 考试详情仍是页内面板，
 * 不新增路由 —— 与 .scratch/training-system/spec.md 的页面口径一致。
 */
import { computed, ref } from 'vue'
import { useScopedStylesheet } from '../../../composables/useScopedStylesheet'
import TrainingIcon from '../components/TrainingIcon.vue'
import AdminOverview from './AdminOverview.vue'
import AdminCourses from './AdminCourses.vue'
import AdminQuestions from './AdminQuestions.vue'
import AdminExams from './AdminExams.vue'
import AdminArchive from './AdminArchive.vue'
import AdminStats from './AdminStats.vue'
import AdminSettings from './AdminSettings.vue'
import AdminVideoLibrary from './AdminVideoLibrary.vue'

useScopedStylesheet('/training.css')

const groups = [
  { key: 'overview', label: '总览', panels: [{ key: 'overview', label: '总览', component: AdminOverview }] },
  {
    key: 'courses',
    label: '课程',
    panels: [
      { key: 'courses', label: '课程库', component: AdminCourses },
      { key: 'videos', label: '视频库', component: AdminVideoLibrary },
    ],
  },
  { key: 'questions', label: '题库', panels: [{ key: 'questions', label: '题库', component: AdminQuestions }] },
  { key: 'exams', label: '考试', panels: [{ key: 'exams', label: '考试', component: AdminExams }] },
  {
    key: 'archive',
    label: '档案',
    panels: [
      { key: 'archive', label: '培训档案', component: AdminArchive },
      { key: 'stats', label: '数据', component: AdminStats },
    ],
  },
]
const activeGroup = ref('overview')
const activePanel = ref('overview')
const currentGroup = computed(() => groups.find((group) => group.key === activeGroup.value) || null)
const currentPanel = computed(() => currentGroup.value?.panels.find((panel) => panel.key === activePanel.value) || null)
const inSettings = computed(() => activeGroup.value === 'settings')

function openGroup(group) {
  activeGroup.value = group.key
  if (!group.panels.some((panel) => panel.key === activePanel.value)) {
    activePanel.value = group.panels[0].key
  }
}

/** 面板内部也会发 key（题库、档案、数据…），这里统一映射回所属的一级页签。 */
function go(key) {
  if (key === 'settings') {
    activeGroup.value = 'settings'
    return
  }
  const group = groups.find((item) => item.panels.some((panel) => panel.key === key))
  if (!group) return
  activeGroup.value = group.key
  activePanel.value = key
}
</script>

<template>
  <div class="trn-page">
    <div class="trn-pagehead">
      <div class="trn-head-main">
        <p class="trn-kicker">人事 · 培训</p>
        <h1 class="trn-h1">培训</h1>
      </div>
    </div>

    <div class="trn-tabs" role="tablist" aria-label="培训栏目">
      <button
        v-for="group in groups"
        :key="group.key"
        type="button"
        role="tab"
        class="trn-tab"
        :class="{ 'is-on': activeGroup === group.key }"
        :aria-selected="activeGroup === group.key"
        @click="openGroup(group)"
      >{{ group.label }}</button>
      <button
        type="button"
        role="tab"
        class="trn-tab"
        :class="{ 'is-on': inSettings }"
        aria-label="设置"
        :aria-selected="inSettings"
        @click="go('settings')"
      ><TrainingIcon name="gear" /></button>
    </div>

    <div v-if="currentGroup && currentGroup.panels.length > 1" class="trn-subtabs" role="tablist" :aria-label="currentGroup.label + '分类'">
      <button
        v-for="panel in currentGroup.panels"
        :key="panel.key"
        type="button"
        role="tab"
        class="trn-subtab"
        :class="{ 'is-on': activePanel === panel.key }"
        :aria-selected="activePanel === panel.key"
        @click="activePanel = panel.key"
      >{{ panel.label }}</button>
    </div>

    <AdminSettings v-if="inSettings" />
    <component v-else-if="currentPanel" :is="currentPanel.component" :key="activePanel" @navigate="go" />
  </div>
</template>
