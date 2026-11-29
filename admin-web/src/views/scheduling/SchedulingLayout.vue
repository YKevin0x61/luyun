<script setup>
// 人事四个域（排班 / 考勤 / 员工 / 培训）的落点壳；每个域下面的分面由域内 tab 切。
//
// **③-2 起它只是统一壳的一层薄包装**：顶上那条栏、身份切换器、工作台级导航、退出、手机档
// 页头、底栏、样式表挂载全在 `views/workbench/WorkbenchShell.vue` 里（三个壳共用一份，
// ADR 0105）。这里只留本组自己的东西：
//   ① 实时连接点（`App.vue` provide 的 `wsConnected`）—— 排班页要能看出「别人改了会不会
//      自己刷新」，它是人事这一组的附加件。
//   ② 人事四个域的页内 tab（2026-11-29 用户裁定：九个并列入口收成排班 / 考勤 / 员工 /
//      培训四扇门）。域根就是默认 tab，每条 tab 仍有自己的地址；旧地址不留别名。
// 花名册那条补内边距在票 04 退场（见下面那段注释）：值与页面组件的样式一起走。
import { computed, inject, watch } from 'vue'
import { useRoute } from 'vue-router'
import WorkbenchShell from '../workbench/WorkbenchShell.vue'
import WorkbenchSectionTabs from '../../components/workbench/WorkbenchSectionTabs.vue'
import { pageMeta } from '../../router/pageRoutes.js'
import { useSchedulingPendingStore } from '../../stores/schedulingPending'
import { useWorkbenchIdentityStore } from '../../stores/workbenchIdentity'
import { pageVisibleFor, workbenchAudienceFor } from '../../utils/workbenchNav'
import { HR_SECTION_TABS, HR_SCHEDULING_INBOX_PATH } from '../../utils/hrPaths'
import { useNudgePull } from '../../composables/useNudgePull'

const route = useRoute()
const identityStore = useWorkbenchIdentityStore()
const pending = useSchedulingPendingStore()
const audience = computed(() => workbenchAudienceFor(identityStore.identity))
const caps = computed(() => identityStore.staffCaps)

// `App.vue` provide 的实时连接状态。
const connected = inject('wsConnected', null)
const offline = computed(() => connected && connected.value === false)

/** 当前落在人事的哪个域：按最长前缀认（域根与它下面的 tab 都归同一个域）。
 *  路由只注册了这四个域，认不出时整条 tab 不渲染，不做猜测。 */
const sectionKey = computed(() => {
  const hit = Object.entries(HR_SECTION_TABS).find(([, section]) =>
    route.path === section.path || route.path.startsWith(section.path + '/'),
  )
  return hit ? hit[0] : ''
})
const section = computed(() => HR_SECTION_TABS[sectionKey.value] || null)

/** 能批请假 / 换班的人才有「待办」这个 tab；判据与路由守卫、底栏同一份。 */
const canReview = computed(() =>
  pageVisibleFor(pageMeta(HR_SCHEDULING_INBOX_PATH), audience.value, caps.value),
)

/** tab 的可见性与工作台导航同一条规则；「待办」把底栏那个数字也带在 tab 上。
 *  数字没读出来（null）时不标，不能拿 0 冒充「没有待批」。 */
const sectionTabs = computed(() => {
  const rows = (section.value && section.value.tabs) || []
  return rows
    .filter((tab) => pageVisibleFor(pageMeta(tab.to), audience.value, caps.value))
    .map((tab) =>
      tab.key === 'inbox' && pending.hasPending
        ? { ...tab, badge: pending.count, badgeLabel: '条待批' }
        : tab,
    )
})

/** 只在排班域、且这个人能批的时候读待批数 —— 其余域没有「待办」tab，读了也没处显示。
 *  底栏自己也会在手机档刷新同一个 store，inflight 挡住重复请求。 */
const watchingPending = computed(() => sectionKey.value === 'scheduling' && canReview.value)
const pullPending = () => {
  if (!watchingPending.value) return
  return pending.refresh()
}
watch(watchingPending, (on) => {
  if (on) pullPending()
}, { immediate: true })
useNudgePull({ id: 'hr-section-tabs', topics: ['scheduling'], pull: pullPending, fallback: false })
</script>

<template>
  <WorkbenchShell class="sched-shell">
    <template #meta>
      <span
        class="sched-conn"
        :class="{ off: offline }"
        :title="offline ? '实时已断开：别人改了排班这一页不会自己刷新' : '实时已连接'"
      ><i aria-hidden="true"></i><b>实时</b><span>{{ offline ? '已断开' : '已连接' }}</span></span>
    </template>
    <WorkbenchSectionTabs
      :tabs="sectionTabs"
      :aria-label="(section && section.label) || '人事'"
      :wide="sectionKey !== 'employees'"
      :full="sectionKey === 'employees'"
    />
    <router-view />
  </WorkbenchShell>
</template>

<style scoped>
/* 实时状态做成一枚三段读数：LED · 标签 · 状态（不是只闪一个点）。组壳只放本组自己的
   东西：内容区的内边距与 `:deep()` 都归统一壳（ADR 0106 决策 2/3），这里不写。 */
.sched-conn {
  flex: 0 0 auto;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-family: var(--font-mono);
  font-size: 10px;
  line-height: 1;
  letter-spacing: .06em;
  color: var(--ink-faint);
}
.sched-conn i {
  width: 6px; height: 6px; flex: none; border-radius: 50%;
  background: var(--action); box-shadow: 0 0 0 3px var(--wb-tint-14);
}
.sched-conn b {
  font-family: var(--font-sans); font-size: 9.5px; font-weight: 600;
  letter-spacing: .12em; color: var(--ink-dim);
}
.sched-conn.off { color: var(--danger-bright); }
.sched-conn.off i { background: var(--danger); box-shadow: 0 0 0 3px var(--wb-danger-a16); }
.sched-conn.off b { color: var(--danger-bright); }

/* 花名册那条补内边距（票 05 从卫生搬过来时补的 `:deep(.roster-page)`）随票 04 退场：
   组壳只剩本组自己的东西（实时点）。它的**数字一字不差**地落在花名册页面自己的样式里
   （`views/hygiene/HygieneRosterView.vue`）—— 人事组里其余页的根自带内边距
   （`18px 16px 40px` 那一档），组级给一个非零值会把它们推走 4–14px，所以壳给人事组 0、
   这一页的值跟着它自己走。 */
</style>