<script setup>
// 职级（工作台 · 员工域的第三个页签，2026-11-30 用户裁定从设置页搬来单开一页）。
//
// 这一页只维护一件事：`app_settings.employee_ranks`。清单的语义、三条守恒（至少 2 档 /
// 改名级联 / 在用删不掉）与增删改的控件都在 `RankOptionsEditor` 里 —— 它原来是设置页
// 系统节的一块，整块搬过来复用，行为一个字没改。
//
// 页面位置放在「员工」域而不是单开一个左侧入口：它管的是员工档案上的那一列，花名册 /
// 人事提醒 / 职级是同一件事的三个面（ADR 0166）。
import { onMounted } from 'vue'
import RankOptionsEditor from '../../components/hr/RankOptionsEditor.vue'
import { workbenchDocumentTitle } from '../../utils/workbenchCopy'

onMounted(() => {
  document.title = workbenchDocumentTitle('职级')
})
</script>

<template>
  <div class="hygiene-admin hr-ranks">
    <header class="hTop">
      <p class="hKicker">人事 · 员工</p>
      <div class="hTitleRow">
        <h1>职级</h1>
      </div>
      <p class="hSub">
        考勤表里同一层的人按这份清单的先后排（先管理层、再到员工，管理层由权限开关判、不看职级）；
        改完保存立即生效。改名会级联到用着旧名的员工，还有人用的档位删不掉。
      </p>
    </header>

    <RankOptionsEditor legend="职级清单" />
  </div>
</template>

<style scoped>
/* 与人事组其它页同一条版式：960 容器 + 页头 3 行（kicker / H1 / 副标题）。
   字号一律走令牌（designGuard 对写死 px 字号只减不增）。 */
.hr-ranks {
  display: flex; flex-direction: column; gap: var(--sp-4); width: 100%;
  padding: 18px clamp(16px, 4vw, 32px) calc(40px + var(--safe-b));
  max-width: 960px; margin: 0 auto; font-family: var(--font-sans);
}
.hTop { display: grid; gap: 7px; }
.hKicker {
  margin: 0; font-family: var(--font-sans); font-size: var(--fs-11); line-height: 1;
  font-weight: 600; letter-spacing: .26em; color: var(--ink-faint);
}
.hTitleRow { display: flex; align-items: baseline; gap: var(--sp-4); min-width: 0; }
.hTop h1 {
  margin: 0; font-family: var(--font-sans); font-size: var(--fs-24); line-height: 1;
  font-weight: 600; letter-spacing: .01em; color: var(--ink);
}
.hSub { margin: 0; max-width: 760px; font-size: var(--fs-12); line-height: 1.6; color: var(--ink-dim); }
</style>