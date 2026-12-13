<script setup>
// 备货计划的模块壳（2026-11-17 用户裁定）：计划 / 备货品 / 换算规则 / 复盘 / 状态 五个子页
// 共用一条模块 tab。
//
// 为什么把 tab 放在这里而不是四个页面各画一遍：这四个地址本来就是同一件事的分面
// （计划看参考值、复盘看准不准、另外两页维护它依赖的数据），过去是四扇并列的门，
// 用户的原话是「入口太杂」。收成一层 tab 之后，工作台只留一个「备货计划」入口。
//
// 权限过滤与工作台导航用同一个判据（`pageVisibleFor`）：员工只看到「计划」，
// 勾了复盘能力的员工多看到「复盘」，备货品 / 换算规则只给管理端。没权限的 tab
// 不渲染、不置灰 —— 置灰的入口在手机上就是一行点不动的噪音。
//
// 2026-11-29 人事四个域也要同一条控件，于是把它抽成 `WorkbenchSectionTabs`；这里只
// 保留「有哪些 tab、谁能看」两件事，样式与 active 判定都归共用件。
import { computed } from 'vue'
import WorkbenchShell from '../workbench/WorkbenchShell.vue'
import WorkbenchSectionTabs from '../../components/workbench/WorkbenchSectionTabs.vue'
import { pageMeta } from '../../router/pageRoutes.js'
import { useWorkbenchIdentityStore } from '../../stores/workbenchIdentity'
import { pageVisibleFor, workbenchAudienceFor } from '../../utils/workbenchNav'
import { PREP_PLAN_PATH, PREP_REVIEW_PATH } from '../../utils/prepPlanPaths'
import { PREP_RULES_PATH } from '../../utils/prepRulePaths'
import { PREP_ITEMS_PATH, PREP_STATUS_PATH } from '../../utils/prepItemPaths'

const identityStore = useWorkbenchIdentityStore()
const audience = computed(() => workbenchAudienceFor(identityStore.identity))
const caps = computed(() => identityStore.staffCaps)

// 顺序是用户定的（计划 / 备货品 / 换算规则 / 复盘）：先看今天要备什么，再看它依赖的
// 两份主数据，最后才看昨天备得准不准。
const ALL_TABS = [
  { to: PREP_PLAN_PATH, label: '计划' },
  { to: PREP_ITEMS_PATH, label: '备货品' },
  { to: PREP_RULES_PATH, label: '换算规则' },
  { to: PREP_REVIEW_PATH, label: '复盘' },
  // 2026-12-12 新增：把移动银台的沽清 / 限量收进工作台。员工要 `sellout` 能力才看到。
  { to: PREP_STATUS_PATH, label: '状态' },
]

const tabs = computed(() =>
  ALL_TABS.filter((tab) => pageVisibleFor(pageMeta(tab.to), audience.value, caps.value)),
)
</script>

<template>
  <WorkbenchShell>
    <WorkbenchSectionTabs :tabs="tabs" aria-label="备货" />
    <router-view />
  </WorkbenchShell>
</template>
