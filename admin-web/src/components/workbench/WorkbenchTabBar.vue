<script setup>
// 工作台**底部**标签栏（C 方向，2026-10-05 用户裁定）。
//
// 为什么要有它：工作台级导航（今天 / 人事 / 卫生 / 后勤 / 我的）原本长在顶栏第二行 ——
// 手机上一只手拿着、另一只手在忙，顶栏那一条够起来别扭。挪到底部拇指区是移动端的主流
// 解法（iOS / Android / 微信都是这个范式），顶栏因此只剩「返回 + 页名 + 身份」。
//
// 与 `WorkbenchNav.vue` 的分工（同一个抽屉的两面，别各写一份表）：
//   - 两者都读 `utils/workbenchNav.js` 的两张表（按身份取一张）、都用 `workbenchGroupOf` 判当前格；
//   - **顶栏那条（`WorkbenchNav`）是"组的入口"**：后勤那格拆成三扇门（配方 / 备货计划 / 损耗分析），
//     站哪一页亮哪一半；
//   - **底栏这条是"一级导航"**：一格一组、只显示组名（后勤就是「后勤」），点进去是该组
//     第一页，组内怎么走交给顶栏。底部一格放不下两扇门，也不该放 —— 一级导航的粒度就是组。
//
// 只在手机档渲染（`max-width: 720px`）：桌面空间宽裕，顶栏那一条 tab 更好用；
// 底栏是移动端范式，不是"两处都放"。
import { computed, onMounted, watch } from 'vue'
import { useRoute } from 'vue-router'
import { useNudgePull } from '../../composables/useNudgePull'
import { useSchedulingPendingStore } from '../../stores/schedulingPending'
import { useTaskPendingStore } from '../../stores/taskPending'
import { useWorkbenchIdentityStore } from '../../stores/workbenchIdentity'
import { IDENTITY_ADMIN } from '../../utils/workbenchIdentity'
import { workbenchGroupOf, workbenchNavFor } from '../../utils/workbenchNav'

const route = useRoute()
const identityStore = useWorkbenchIdentityStore()

const identity = computed(() => identityStore.identity)
const currentGroup = computed(() => workbenchGroupOf(route.path))

// ── 「人事」这一格：有待批就直接落待办页 ────────────────────────────────────
//
// 2026-11-02 店长要求「审批入口更便捷」。原来要：底栏「人事」→ 月历 → 滚到底那根
// 「待批请假影响的日子」→ 待办页（手机上还要滑一整屏）。现在只要**有待批**，点「人事」
// 就直接到待办列表，角标上写着还剩几条；没有待批时仍旧回月历（那才是这一组平时的落点）。
//
// 只有**批得动人**才这么走：管理端会话，或花名册上开了「人事管理」（`schedule`）的员工。
// 其余员工读 `/inbox` 会被 403 —— 对他们不拉数据、不标角标、落点不变。
const pendingStore = useSchedulingPendingStore()
const canApprove = computed(
  () => identity.value === IDENTITY_ADMIN
    || (identityStore.staffCaps || []).includes('schedule'),
)
const INBOX_PATH = '/workbench/hr/scheduling/inbox'
/** 底栏只在手机档渲染（见下面的 `@media`）。手机这格自己拉一次待批数；桌面上由人事域
 *  页壳的「待办」tab 角标负责（`SchedulingLayout` 拉同一份 store），底栏不必每个页面都问。 */
const isPhoneWidth = () => typeof window !== 'undefined'
  && typeof window.matchMedia === 'function'
  && window.matchMedia('(max-width: 720px)').matches

function refreshPending() {
  if (!isPhoneWidth() || !canApprove.value) return
  void pendingStore.refresh()
}

onMounted(refreshPending)
// 身份探出来（`null` → 具体身份）之后补一次：`onMounted` 那会儿可能还没探完。
watch(canApprove, (can) => { if (can) refreshPending() })
// 别人刚提 / 刚撤一条，这边角标要跟着动。nudge 只发给相关的人，所以这里只是
// 「本店有人动了排班」时的一次补拉，不指望它覆盖全部情况（切页也会再刷一次，见下）。
useNudgePull({
  id: 'workbench-tabbar',
  topics: ['scheduling'],
  pull: refreshPending,
  fallback: false,
})
// 换一页就再问一次：手机上切页本来就换上下文，这一次请求很便宜；也把「别人在
// 另一台设备上提的假」补进来（那件事不会给本机发 nudge）。
watch(() => route.path, refreshPending)

/** 「任务」这一格的角标（票 07）：管理端会话读任务板的待验收数。员工会话不读 ——
 *  任务板接口对员工是 403，员工端的任务数在首页自己那张卡上。 */
const taskPendingStore = useTaskPendingStore()
const canBadgeTasks = computed(() => identity.value === IDENTITY_ADMIN)

function refreshTaskPending() {
  if (!isPhoneWidth() || !canBadgeTasks.value) return
  void taskPendingStore.refresh()
}

onMounted(refreshTaskPending)
watch(canBadgeTasks, (can) => { if (can) refreshTaskPending() })
// 任务动了（发布 / 提交 / 验收 / 撤回）：任务格的角标跟着动。
useNudgePull({
  id: 'workbench-tabbar-tasks',
  topics: ['tasks'],
  pull: refreshTaskPending,
  fallback: false,
})
watch(() => route.path, refreshTaskPending)

/** 一格一组（与顶栏同一个抽屉顺序）。表里同 key 的多条链接（后勤两扇门）在这里只留
 *  第一条当落点，标签仍用**组名**。 */
const cells = computed(() => {
  const seen = new Map()
  // 员工那一档按能力键过滤（`staffCap` 页：排班四页与损耗分析，2026-10-14）。
  for (const item of workbenchNavFor(identity.value, identityStore.staffCaps)) {
    if (!seen.has(item.key)) {
      seen.set(item.key, { key: item.key, label: item.label, to: item.to })
    }
  }
  return [...seen.values()].map((cell) => {
    // 人事：有待批时这一格改成待办页，并带上条数（角标）。
    if (cell.key === 'hr' && canApprove.value && pendingStore.hasPending) {
      return { ...cell, to: INBOX_PATH, badge: pendingStore.count, badgeLabel: '条待批' }
    }
    // 任务：有待验收时标数字（落点不变，还是任务页）。
    if (cell.key === 'tasks' && canBadgeTasks.value && taskPendingStore.hasPending) {
      return { ...cell, badge: taskPendingStore.count, badgeLabel: '条待验收' }
    }
    return cell
  })
})

/** 图标：手写的 21px 描边 SVG（同一支笔：1.7 的线宽、圆头圆角）。
 *  不用 emoji / Unicode 字符顶替 —— 那在不同手机上字形不同、粗细也不齐。 */
const ICONS = {
  // 今天：日历
  home: [
    'M4.2 7.2A1.7 1.7 0 0 1 5.9 5.5h12.2a1.7 1.7 0 0 1 1.7 1.7v10.9a1.7 1.7 0 0 1-1.7 1.7H5.9a1.7 1.7 0 0 1-1.7-1.7z',
    'M4.2 9.8h15.6',
    'M8.6 3.8v3.2',
    'M15.4 3.8v3.2',
  ],
  // 人事：两个人（班组）
  hr: [
    'M9.2 11.2a3.1 3.1 0 1 0 0-6.2 3.1 3.1 0 0 0 0 6.2z',
    'M3.4 19.6c0-3.1 2.6-5.2 5.8-5.2s5.8 2.1 5.8 5.2',
    'M15.9 8.7a2.6 2.6 0 0 1 0 5.1',
    'M17.4 14.9c2 .6 3.3 2.3 3.3 4.7',
  ],
  // 卫生：四格（工作区 / 日常 / 专项 / 整改这些"卫生的事"）
  floor: [
    'M4.3 4.3h6.2v6.2H4.3z',
    'M13.5 4.3h6.2v6.2h-6.2z',
    'M4.3 13.5h6.2v6.2H4.3z',
    'M13.5 13.5h6.2v6.2h-6.2z',
  ],
  // 卫生（员工那一格）：一滴水 —— 清洁这件事最直白的形状
  hygiene: [
    'M12 3.6c3.2 3.9 5.2 6.7 5.2 9.2a5.2 5.2 0 0 1-10.4 0c0-2.5 2-5.3 5.2-9.2z',
    'M9.7 13.5a2.5 2.5 0 0 0 2.5 2.5',
  ],
  // 后勤：料箱
  kitchen: [
    'M4.6 9.4 6.1 5.2h11.8l1.5 4.2',
    'M4.6 9.4h14.8v9.1a1.3 1.3 0 0 1-1.3 1.3H5.9a1.3 1.3 0 0 1-1.3-1.3z',
    'M9.9 12.9h4.2',
  ],
  // 我的：一个人
  me: [
    'M12 11.4a3.4 3.4 0 1 0 0-6.8 3.4 3.4 0 0 0 0 6.8z',
    'M5.2 20c0-3.2 3-5.4 6.8-5.4s6.8 2.2 6.8 5.4',
  ],
  // 任务：清单 + 三个勾 —— 派下去的事、做完打勾（2026-11-11 新增的一级格）
  tasks: [
    'M4.6 6.6 5.8 7.8l2-2.2',
    'M10.4 6.7h9',
    'M4.6 11.8 5.8 13l2-2.2',
    'M10.4 11.9h9',
    'M4.6 17 5.8 18.2l2-2.2',
    'M10.4 17.1h9',
  ],
}
</script>

<template>
  <nav class="wb-tabbar" aria-label="工作台主导航">
    <router-link
      v-for="cell in cells"
      :key="cell.key"
      class="wb-tab"
      :class="{ 'is-on': cell.key === currentGroup }"
      :aria-current="cell.key === currentGroup ? 'page' : undefined"
      :to="cell.to"
    >
      <span class="wb-tab-icon-wrap">
        <svg
          class="wb-tab-icon"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          stroke-width="1.7"
          stroke-linecap="round"
          stroke-linejoin="round"
          aria-hidden="true"
        >
          <path v-for="(d, i) in ICONS[cell.key] || []" :key="i" :d="d" />
        </svg>
        <!-- 角标只出现在「人事」：有待批时它就是待办页的入口（见 script 里的说明）。
             用 `aria-label` 把数字也读出来，不然读屏只知道有个点。 -->
        <span
          v-if="cell.badge"
          class="wb-tab-badge"
          :aria-label="`${cell.badge} ${cell.badgeLabel || '条待批'}`"
        >{{ cell.badge > 99 ? '99+' : cell.badge }}</span>
      </span>
      <span class="wb-tab-label">{{ cell.label }}</span>
    </router-link>
  </nav>
</template>

<style scoped>
/* 桌面档不渲染这一条：那里空间宽裕，顶栏的 tab 更顺手。底栏是移动端范式。 */
.wb-tabbar { display: none; }

@media (max-width: 720px) {
  .wb-tabbar {
    display: flex;
    align-items: stretch;
    /* **`fixed` 而不是 `sticky`**：这套结构里真正的滚动容器是更外层的 `.app-shell`
       的 `.page-body`，而这一条的包含块是工作台外壳 —— `sticky; bottom: 0` 只能在外壳
       自己的高度内粘住，外壳高度跟着内容长时它就等于"排在内容最后"
       （实测 390×844 下量到 y=990，整条在视口之外，用户根本看不见）。
       钉在视口底则与内容多长无关；代价是脱离文档流，内容区要自己让出高度
       （见各壳里 `.wb-main` 的 `padding-bottom`）。 */
    position: fixed;
    left: 0;
    right: 0;
    bottom: 0;
    z-index: var(--z-tabbar);
    /* 贴纸风（2026-11-20）：暖纸底 + 2px 深墨上边 —— 与手机页头同一套硬分界。 */
    background: var(--chrome);
    border-top: var(--edge-w) solid var(--edge);
    /* iPhone 的 home indicator 区域：不给这一条留白，最后一格会被系统手势条压住。 */
    padding-bottom: env(safe-area-inset-bottom, 0px);
  }

  .wb-tab {
    flex: 1 1 0;
    min-width: 0;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    gap: 3px;
    /* 触控下限（B6 的账）：底栏是手机上点得最多的东西，56px 起步。 */
    min-height: 56px;
    padding: 7px 2px 6px;
    color: var(--hy-faint);
    text-decoration: none;
    font-size: 11.5px;
    line-height: 1.1;
  }
  .wb-tab-label { white-space: nowrap; }
  .wb-tab-icon { width: 21px; height: 21px; flex: 0 0 auto; }
  /* 图标 + 角标的定位壳：角标压在图标右上角，不占这一格的布局宽度。 */
  .wb-tab-icon-wrap { position: relative; display: inline-flex; }
  .wb-tab-badge {
    position: absolute;
    top: -5px;
    left: 13px;
    min-width: 15px;
    height: 15px;
    padding: 0 4px;
    border-radius: 999px;
    background: var(--warn);
    color: var(--action-ink);
    font-size: 10px;
    font-weight: 700;
    line-height: 15px;
    text-align: center;
    /* 底栏底色上压一个描边，数字才不会被图标线条吃进去。 */
    box-shadow: 0 0 0 1.5px var(--surface-1);
  }

  /* 选中格：图标托一块浅主色圆角贴纸 + 主色字（不铺满整格，底栏留白才不闷）。 */
  .wb-tab.is-on { color: var(--hy-mint); font-weight: 700; }
  .wb-tab.is-on .wb-tab-icon-wrap {
    padding: 2px 9px;
    border-radius: 10px;
    background: var(--action-soft);
  }
}
</style>
