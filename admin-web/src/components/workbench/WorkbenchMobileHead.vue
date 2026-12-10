<script setup>
// 工作台三套壳共用的**手机档页头**（方案 C，2026-10-08 用户裁定）。
//
// 为什么要有它：手机档顶部原来可能摞着两条横带 —— 工作台壳的 `hy-header` / `wb-top`
// （身份 / 退出 / 后台，49–87px），加上组内那一条（卫生是八格的横滑带 93px；后勤组更狠，
// 配方页自己还带一条 133px 的 `header.site-header` 白条）。两块一叠就是「两条黑带」，
// 首屏 180px 上下没了，而组里的页在 390px 下一屏本来也摆不下。方案 C 把组内导航整个收进
// 一个下拉，顶部只剩一行：
//   `[组名 ▾] ……… [● 身份] [⋮]`
// 56px，剩下的全还给内容。
//
// 2026-10-08 用户裁定「头部顶栏最左侧的页面标题不要」：原来那个 `[当前页 ▾]` 是这一行里
// 最重的元素，而页名在页内有 H1、顶栏再写一遍是重复。于是**页面名退出顶栏，换页的入口
// 挪到组名上**（组名保持安静小标签的外观）—— 顶栏更空，换页能力一个没丢。
//
// 三件事各有各的出口，一个都没丢：
//   - **换页**（原来横滑带 / 白条上的入口）→ 点**组名**展开那一组的页面列表（当前页高亮）；
//   - **身份**（原来顶栏那颗）→ 直接挂 `WorkbenchIdentitySwitcher`，它自己是收起态 + 菜单；
//   - **退出 / 回后台**（原来顶栏那两颗按钮）→ 收进 `⋮`。
//
// **只在手机档渲染**（`max-width: 720px`）：桌面档是左 rail / 顶栏那条 tab，空间宽裕，
// 横滑带与白条的问题根本不存在。
//
// 页名与组名都从 `utils/workbenchNav.js` 那张表来（不在这里写第二份）：
// 组由当前路径判（`workbenchGroupOf`），组里的页由页面清单派生（`workbenchPagesOf`）。
// 调用方可以传 `items` 覆盖那份名单（卫生壳传自己那份带图标的 `HYGIENE_ADMIN_NAV`）。
import { computed, defineAsyncComponent, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import ConfirmDialog from '../admin/ConfirmDialog.vue'
// 扫码器（jsQR）按需加载：不扫的人不必为这 30KB 付首屏。
const QrScannerDialog = defineAsyncComponent(() => import('../login/QrScannerDialog.vue'))
import SvgIcon from '../SvgIcon.vue'
import WorkbenchIdentitySwitcher from './WorkbenchIdentitySwitcher.vue'
import { useWorkbenchLogout } from '../../composables/useWorkbenchLogout'
import { useWorkbenchTheme } from '../../composables/useWorkbenchTheme'
import { pageRow } from '../../router/pageRoutes.js'
import { useWorkbenchIdentityStore } from '../../stores/workbenchIdentity'
import { workbenchAudienceFor, workbenchGroup, workbenchGroupOf, workbenchPagesOf } from '../../utils/workbenchNav'
import { IDENTITY_STAFF } from '../../utils/workbenchIdentity'

const props = defineProps({
  /** 组内页面名单（可选）：不传就从页面清单按当前组派生。传的项可以有 `icon` / `code`。 */
  items: { type: Array, default: null },
})

const route = useRoute()
const identityStore = useWorkbenchIdentityStore()
const { ask, exit, confirmOpen, queuedCount, cancel } = useWorkbenchLogout()
/** 浅 / 深皮肤（2026-10-17）：手机上放 `⋮` 菜单里 —— 页头一行只有 56px，
 *  皮肤不是高频操作，塞进菜单不占那一行。 */
const { isDark, toggle: toggleTheme } = useWorkbenchTheme()

/** 员工那一档不渲染「回管理后台」（D7，与 `WorkbenchLayout` 的 `showBackToAdmin` 同一条
 *  判据）：那一扇门通向 `/` —— 店长专属的运营仪表盘，员工点下去只会吃一张「无权访问」。
 *  挂着一扇**必然被拒**的门比没有门更糟：它天天在那儿，点一次损失一次。 */
const showBackToAdmin = computed(() => identityStore.identity !== IDENTITY_STAFF)

/** 只取路径最后一段认「现在在哪一页」——与各壳里那条导航同一套判据（不跟前缀绑死）。 */
function navKey(path) {
  const parts = String(path || '').split('/').filter(Boolean)
  return parts.length ? parts[parts.length - 1] : ''
}

/** 组内页的高亮：本级或子路径都算（`/prep-plan` 与 `/prep-plan/items`）。
 *
 *  2026-11-17 备货计划收出模块 tab 之后，`/prep-plan/items` 的最后一段是 `items`；
 *  继续按 `navKey` 比会让下拉里的「备货计划」不亮。整段前缀比较，尾斜杠先归一，
 *  `/prep-plan-other` 不会被误认成 `/prep-plan`。 */
function isUnder(path) {
  const base = String(path || '').replace(/\/+$/, '')
  const current = String(route.path || '').replace(/\/+$/, '')
  return current === base || current.startsWith(`${base}/`)
}

const groupKey = computed(() => workbenchGroupOf(route.path))
const group = computed(() => workbenchGroup(groupKey.value))
/** 组名标签：组表里的 `headLabel` 优先（首页那一组用它写「工作台」—— 它的组名与唯一那一页
 *  的标题都是「今天」，并排写两遍是废话）；拿不到组（清单里没有的路径，比如测试里的临时
 *  路由）时是空串，整条不渲染页面那一段。 */
const groupLabel = computed(() => {
  const g = group.value
  if (!g) return ''
  return g.headLabel || g.label
})

const pages = computed(() => {
  if (props.items && props.items.length) return props.items
  if (!groupKey.value) return []
  // 组里的页按**当前身份 + 员工能力键**过滤（2026-10-14）：员工那一档的人事组只该看到
  // 排班 / 考勤两个域根（勾了「人事管理」时），员工 / 培训两个域根不出现。
  return workbenchPagesOf(
    groupKey.value,
    workbenchAudienceFor(identityStore.identity),
    identityStore.staffCaps,
  )
})

/** 这一刻站的那一页：**页面清单优先**。
 *
 *  不能只在组内名单里找 —— 像「配方详情」「配方打印」这种是**从列表点进去**的功能页，
 *  它们不在入口名单里（名单只放能当入口的页），但在站在它们上面时页头仍要报出正确的页名；
 *  只查名单会回退到第一项（实测显示成「选择岗位」，与本页不符）。
 *  清单里也没有（测试里的临时路由）才回退到名单第一项。 */
const current = computed(() => {
  const row = pageRow(route.path)
  if (row) return { path: route.path, title: row.title }
  return pages.value.find((item) => navKey(item.path) === navKey(route.path)) || pages.value[0] || null
})

/** 只有一页的组（「今天」就是）不给下拉：点开是空的比不显示更糟。 */
const canSwitch = computed(() => pages.value.length > 1)

const pagesOpen = ref(false)
const moreOpen = ref(false)
// 「扫一扫」：手机扫电脑上的登录二维码（ADR 0173）。放 ⋮ 里，页头只占 56px。
const scanOpen = ref(false)

function closeAll() {
  pagesOpen.value = false
  moreOpen.value = false
}

/** 两个浮层互斥：点页名时先把 `⋮` 那个收掉，反之亦然（同屏开两个面板会叠在一起）。 */
function togglePages() {
  if (!canSwitch.value) return
  const next = !pagesOpen.value
  closeAll()
  pagesOpen.value = next
}

function toggleMore() {
  const next = !moreOpen.value
  closeAll()
  moreOpen.value = next
}

function onScan() {
  closeAll()
  scanOpen.value = true
}

function onExit() {
  closeAll()
  void ask()
}

/** 切皮肤：先收菜单，再翻 —— 翻完页面立刻变色，菜单留着会挡住第一眼。 */
function onToggleTheme() {
  closeAll()
  toggleTheme()
}

/** ESC 关浮层（键盘 / 外接键盘的场景）。 */
function onKeydown(event) {
  if (event.key === 'Escape') closeAll()
}

onMounted(() => window.addEventListener('keydown', onKeydown))
onBeforeUnmount(() => window.removeEventListener('keydown', onKeydown))
</script>

<template>
  <header v-if="group" class="wmh">
    <!-- 组名兼换页入口（2026-10-08 用户裁定：「头部顶栏最左侧的页面标题不要」）——
         页面名在页内已经有 H1，顶栏再写一遍是重复；换页的入口挪到组名上，功能一个没丢。
         视觉上它仍是个安静的小标签（热区照旧 44px），顶栏因此比原来空一截。 -->
    <button
      v-if="groupLabel"
      class="wmh-grp"
      :class="{ 'is-static': !canSwitch }"
      type="button"
      :aria-haspopup="canSwitch ? 'true' : undefined"
      :aria-expanded="canSwitch ? String(pagesOpen) : undefined"
      :aria-label="canSwitch ? `切换页面，当前：${current ? current.title : groupLabel}` : undefined"
      @click="togglePages"
    >
      <span class="wmh-grp-name">{{ groupLabel }}</span>
      <SvgIcon v-if="canSwitch" class="wmh-caret" name="chevron-down" :size="13" />
    </button>

    <span class="wmh-sp"></span>

    <WorkbenchIdentitySwitcher class="wmh-id" />

    <button
      class="wmh-more"
      type="button"
      aria-haspopup="true"
      :aria-expanded="String(moreOpen)"
      aria-label="更多：扫一扫 / 退出 / 回管理后台"
      @click="toggleMore"
    >
      <svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true">
        <circle cx="12" cy="5.4" r="1.7" fill="currentColor" />
        <circle cx="12" cy="12" r="1.7" fill="currentColor" />
        <circle cx="12" cy="18.6" r="1.7" fill="currentColor" />
      </svg>
    </button>

    <!-- 组里的页：原来那条横滑带 / 白条上的入口，收到这儿。 -->
    <div v-if="pagesOpen" class="wmh-panel wmh-pages" role="menu">
      <p class="wmh-panel-hd">{{ groupLabel }} · {{ pages.length }} 个页面</p>
      <router-link
        v-for="item in pages"
        :key="item.path"
        class="wmh-item"
        :class="{ 'is-on': isUnder(item.path) }"
        :to="item.path"
        role="menuitem"
        @click="closeAll"
      >
        <SvgIcon v-if="item.icon" :name="item.icon" :size="18" />
        <span class="wmh-item-name">{{ item.title }}</span>
        <span v-if="item.code" class="wmh-item-code">{{ item.code }}</span>
      </router-link>
    </div>

    <!-- 退出 / 回后台：原来顶栏那两颗按钮，收到这儿。 -->
    <div v-if="moreOpen" class="wmh-panel wmh-more-menu" role="menu">
      <button class="wmh-item wmh-item-btn" type="button" role="menuitem" @click="onScan">
        <svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">
          <path d="M4 9V6.5A2.5 2.5 0 0 1 6.5 4H9M15 4h2.5A2.5 2.5 0 0 1 20 6.5V9M20 15v2.5a2.5 2.5 0 0 1-2.5 2.5H15M9 20H6.5A2.5 2.5 0 0 1 4 17.5V15" />
          <path d="M4 12h16" />
        </svg>
        <span class="wmh-item-name">扫一扫</span>
      </button>
      <button class="wmh-item wmh-item-btn" type="button" role="menuitem" @click="onToggleTheme">
        <svg v-if="isDark" viewBox="0 0 24 24" width="18" height="18" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round">
          <circle cx="12" cy="12" r="4.1" />
          <path d="M12 2.8v2.1M12 19.1v2.1M2.8 12h2.1M19.1 12h2.1M5.5 5.5l1.5 1.5M17 17l1.5 1.5M18.5 5.5 17 7M7 17l-1.5 1.5" />
        </svg>
        <svg v-else viewBox="0 0 24 24" width="18" height="18" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">
          <path d="M20.2 14.3A8.1 8.1 0 0 1 9.7 3.8 8.4 8.4 0 1 0 20.2 14.3Z" />
        </svg>
        <span class="wmh-item-name">{{ isDark ? '用浅色模式' : '用深色模式' }}</span>
      </button>
      <button class="wmh-item wmh-item-btn" type="button" role="menuitem" @click="onExit">
        <SvgIcon name="x-circle" :size="18" />
        <span class="wmh-item-name">退出登录</span>
      </button>
      <router-link v-if="showBackToAdmin" class="wmh-item" to="/" role="menuitem" @click="closeAll">
        <SvgIcon name="home" :size="18" />
        <span class="wmh-item-name">回管理后台</span>
      </router-link>
    </div>

    <!-- 点浮层外面关掉：一层遮罩而不是 document 监听 —— 手机上它同时把内容压暗，
         一眼能看出"现在点的是浮层"。 -->
    <div v-if="pagesOpen || moreOpen" class="wmh-backdrop" @click="closeAll"></div>

    <QrScannerDialog v-if="scanOpen" @close="scanOpen = false" />

    <ConfirmDialog
      v-if="confirmOpen"
      title="还有照片没传完"
      :message="`还有 ${queuedCount} 张照片在上传队列里。退出登录会清掉它们，需要重新拍。`"
      confirm-label="仍然退出"
      danger
      @confirm="exit"
      @cancel="cancel"
    />
  </header>
</template>

<style scoped>
/* 桌面档不渲染这一条：那里是左 rail / 顶栏那条 tab，空间宽裕。 */
.wmh { display: none; }

@media (max-width: 720px) {
  .wmh {
    display: flex;
    align-items: center;
    gap: 8px;
    flex: 0 0 auto;
    /* 浮层要相对这一条定位。层级取 `--z-dialog`（**不是**底栏那档 `--z-shell`）：
       这一条自己就是一个层叠上下文（`position: relative` + z-index），下拉面板的
       `--z-dialog` 出不了它 —— 与页面里的 `position: sticky` 表头（周表 `thead` 用的
       就是 `--z-shell`）同档时，表头在 DOM 里排在后面，会把打开的下拉菜单盖穿
       （2026-10-29 用户截图：「花名册 / 加班统计」两项之间透出周表表头）。
       底栏 `--z-tabbar`=15 仍低于这一档，菜单遮罩照旧压得住它。 */
    position: relative;
    z-index: var(--z-dialog);
    min-height: 56px;
    padding: 6px max(12px, env(safe-area-inset-right)) 6px max(12px, env(safe-area-inset-left));
    /* 贴纸风（2026-11-20）：暖纸底 + 2px 深墨压边，与页面同色不割裂、靠一条硬线分界。 */
    background: var(--chrome);
    border-bottom: var(--edge-w) solid var(--edge);
  }
}

/* 组名（2026-10-08 起它同时是换页入口）：**安静的小标签**，不是这一行里最重的东西。
   2026-11-20 之前它是个贴纸按钮（2px 压边 + 硬阴影 + 700 字重），比页内 H1 还重，
   手机上一屏里于是有三层标题在抢眼（顶栏组名 / 页头眉标 / H1）。眉标删掉之后，
   顶栏这一处退回真正的「标签」：无边框、无底、无阴影，灰字 + 箭头，热区照旧 ≥44px 可点。
   颜色取 --hy-muted 而不是 --hy-ink —— 页面标题才是这一屏最深的字。 */
.wmh-grp {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  flex: 0 0 auto;
  min-height: 44px;
  padding: 0 4px;
  /* 热区往左撑 4px 再吃回来：文字与页内容左缘对齐，44px 的点击区一点没丢。 */
  margin-left: -4px;
  border: 0;
  border-radius: var(--r-1);
  background: none;
  color: var(--hy-muted);
  font: inherit;
  font-size: var(--fs-13);
  font-weight: 600;
  white-space: nowrap;
  cursor: pointer;
}
.wmh-grp:hover { background: var(--hy-surface-2); color: var(--hy-ink); }
.wmh-grp:active { background: var(--hy-mint-soft); }
/* 组里只有一页（「今天」）：它是标签不是按钮，别画成可点的样子。 */
.wmh-grp.is-static { cursor: default; }
.wmh-grp-name { max-width: 7.5em; overflow: hidden; text-overflow: ellipsis; }
/* 箭头跟文字同色（原来单独给薄荷绿：在一处本该安静的标签上，那点彩色比字还显眼）。 */
.wmh-caret { color: inherit; opacity: .65; }

.wmh-sp { flex: 1 1 auto; min-width: 0; }

/* 身份那一颗（`WorkbenchIdentitySwitcher`）：手机上这一行放不下「共享账号」那个后缀，
   收掉它 —— 页头里只有一处身份，不存在跟谁混淆。 */
.wmh-id :deep(.wb-id-hint) { display: none; }
.wmh-id :deep(.wb-id-current) { padding: 0 6px; }

.wmh-more {
  flex: 0 0 auto;
  width: 44px;
  height: 44px;
  display: grid;
  place-items: center;
  border: 0;
  border-radius: var(--r-1);
  background: none;
  color: var(--hy-muted);
  cursor: pointer;
}
.wmh-more:hover { background: var(--hy-surface-2); color: var(--hy-ink); }

.wmh-panel {
  position: absolute;
  top: calc(100% - 2px);
  z-index: var(--z-dialog);
  padding: 6px;
  background: var(--hy-surface);
  border: 1px solid var(--hy-line-strong);
  border-radius: var(--r-2);
  box-shadow: var(--hy-shadow-md);
}
.wmh-pages { left: 8px; right: 8px; }
.wmh-more-menu { right: 8px; min-width: 190px; }

.wmh-panel-hd {
  margin: 0;
  padding: 8px 12px 6px;
  font-family: var(--font-mono);
  font-size: 10px;
  letter-spacing: .2em;
  text-transform: uppercase;
  color: var(--hy-faint);
}

.wmh-item {
  display: flex;
  align-items: center;
  gap: 12px;
  width: 100%;
  min-height: 48px;
  padding: 0 12px;
  border: 0;
  border-radius: 10px;
  background: none;
  color: var(--hy-muted);
  font: inherit;
  font-size: 14.5px;
  font-weight: 600;
  text-align: left;
  text-decoration: none;
  cursor: pointer;
}
.wmh-item:hover { background: var(--hy-surface-2); color: var(--hy-ink); }
.wmh-item.is-on { background: var(--hy-mint-soft); color: var(--hy-mint); }
.wmh-item-code {
  margin-left: auto;
  font-family: var(--font-mono);
  font-size: 10.5px;
  letter-spacing: .12em;
  color: var(--hy-faint);
}
.wmh-item.is-on .wmh-item-code { color: var(--hy-mint); }

.wmh-backdrop {
  position: fixed;
  inset: 0;
  z-index: var(--z-scrim);
  background: rgba(5, 13, 15, .55);
}
</style>
