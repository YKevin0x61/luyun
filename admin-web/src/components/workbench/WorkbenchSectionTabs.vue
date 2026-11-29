<script setup>
// 页内模块 tab（2026-11-17 备货计划先做，2026-11-29 抽成共用件给人事四个域）。
//
// 一件事的几个分面收进一颗分段控件，工作台一级导航只留一个入口。视觉照 2026-11-17
// 用户认可的备货计划那版：浅底分段控件、当前项是浮在上面的白药丸；不做下划线、不吸顶。
//
// 可见性由调用方先过滤（pageVisibleFor）——这里不认身份，只负责画。
import { useRoute } from 'vue-router'

defineProps({
  /** [{ to, label, badge?, badgeLabel? }]；只有一项时整条不渲染。 */
  tabs: { type: Array, default: () => [] },
  /** 控件名（屏幕阅读器读的那句）。 */
  ariaLabel: { type: String, default: '' },
  /** 人事那四页用宽档：与页面内容同宽（1052）同内边距；备货计划用默认那档（980）。 */
  wide: { type: Boolean, default: false },
  /** 花名册那类通栏页：没有 1052 上限，内边距也跟页面自己走（见下面样式）。 */
  full: { type: Boolean, default: false },
})

const route = useRoute()
/** 只认精确地址：/scheduling 是父路由，不能因为它是 /scheduling/inbox 的前缀
 *  就把「月历」也点亮。 */
const isActive = (tab) => route.path === tab.to
const tabAria = (tab) =>
  tab.badge == null ? undefined : tab.label + '，' + tab.badge + ' ' + (tab.badgeLabel || '条')
</script>

<template>
  <div v-if="tabs.length > 1" class="wst-row" :class="{ 'is-wide': wide, 'is-full': full }">
    <nav class="wst-tabs" :aria-label="ariaLabel || undefined">
      <router-link
        v-for="tab in tabs"
        :key="tab.to"
        :to="tab.to"
        class="wst-tab"
        :class="{ 'is-on': isActive(tab) }"
        :aria-current="isActive(tab) ? 'page' : undefined"
        :aria-label="tabAria(tab)"
      >
        <span>{{ tab.label }}</span>
        <span v-if="tab.badge != null" class="wst-badge" aria-hidden="true">{{ tab.badge }}</span>
      </router-link>
    </nav>
  </div>
</template>

<style scoped>
/* 默认那档与备货计划原来那条一字不差：内容顶部、不吸顶，宽度对齐计划页的 980 / 12。
   宽档给人事四个域：它们的内容是 1052 居中、左右 clamp(16px, 4vw, 32px)，tab 条跟着
   同一组数走，才与下面的页头在同一条左线上。 */
.wst-row {
  width: 100%;
  max-width: 980px;
  margin: 0 auto;
  padding: 10px 12px 0;
  box-sizing: border-box;
}

.wst-row.is-wide {
  max-width: 1052px;
  padding: 14px clamp(16px, 4vw, 32px) 0;
}

/* 花名册是通栏页（1202 宽、左右 41.6），没有 1052 上限；tab 条跟它同一条左线。 */
.wst-row.is-full {
  max-width: none;
  padding: 14px clamp(1.2rem, 3vw, 2.6rem) 0;
}

.wst-tabs {
  display: flex;
  align-items: center;
  gap: 2px;
  width: max-content;
  max-width: 100%;
  margin: 0 0 12px;
  padding: 4px;
  box-sizing: border-box;
  background: var(--surface-2);
  border: var(--edge-w, 2px) solid var(--edge);
  border-radius: var(--r-1);
  overflow-x: auto;
  scrollbar-width: none;
}

.wst-tabs::-webkit-scrollbar {
  display: none;
}

.wst-tab {
  flex: 0 0 auto;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  padding: 9px 18px;
  border-radius: var(--r-1);
  color: var(--ink-dim);
  font-size: var(--fs-13);
  line-height: 1.2;
  text-decoration: none;
  white-space: nowrap;
  transition: color .16s ease, background .16s ease;
}

.wst-tab:hover {
  color: var(--ink);
}

.wst-tab.is-on {
  color: var(--ink);
  background: var(--surface-1);
  font-weight: 700;
  box-shadow: inset 0 0 0 2px var(--edge);
}

/* 待办角标：与手机底栏、「待批 N 条」同一个琥珀（等着人处理）。 */
.wst-badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 18px;
  height: 18px;
  padding: 0 5px;
  border-radius: 999px;
  background: var(--warn);
  color: var(--surface-1);
  font-family: var(--font-mono);
  font-size: var(--fs-11);
  font-weight: 700;
  line-height: 1;
  letter-spacing: 0;
  box-sizing: border-box;
}

@media (max-width: 720px) {
  .wst-row {
    padding: 8px 12px 0;
  }

  .wst-row.is-wide {
    padding: 10px 16px 0;
  }

  .wst-row.is-full {
    padding: 10px clamp(.85rem, 2vw, 1.5rem) 0;
  }

  .wst-tabs {
    width: 100%;
    margin: 0 0 14px;
    padding: 3px;
  }

  .wst-row.is-wide .wst-tabs {
    margin-bottom: 0;
  }

  .wst-tab {
    flex: 1 0 0;
    padding: 9px 0;
    font-size: var(--fs-13);
    text-align: center;
  }
}
</style>