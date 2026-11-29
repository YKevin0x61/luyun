<script setup>
/** 培训设置：学时口径、周报时间、推送群。只有超级管理员能改。 */
import { computed, onMounted, ref } from 'vue'
import { trainingAdminApi, errorMessage } from '../../../utils/trainingApi'
import LuyunSelect from '../../../components/ui/LuyunSelect.vue'
import LuyunTimePicker from '../../../components/ui/LuyunTimePicker.vue'

const loading = ref(true)
const saving = ref(false)
const error = ref('')
const saved = ref('')
const settings = ref({ weekly_enabled: 1, weekly_dow: 1, weekly_time: '09:00', minutes_per_1000_chars: 3, webhook_id: null })
const webhooks = ref([])

const WEEKDAYS = ['周日', '周一', '周二', '周三', '周四', '周五', '周六']
const weekdayChoices = WEEKDAYS.map((label, value) => ({ value, label }))
const webhookChoices = computed(() => [
  { value: '', label: '不推送' },
  ...webhooks.value.map((hook) => ({ value: hook.id, label: hook.name })),
])

async function load() {
  loading.value = true
  error.value = ''
  try {
    const data = await trainingAdminApi.get('/settings')
    settings.value = { ...settings.value, ...(data.settings || {}) }
    webhooks.value = data.webhooks || []
  } catch (err) {
    error.value = errorMessage(err)
  } finally {
    loading.value = false
  }
}

async function save() {
  saving.value = true
  error.value = ''
  saved.value = ''
  try {
    const payload = {
      weekly_enabled: !!Number(settings.value.weekly_enabled),
      weekly_dow: Number(settings.value.weekly_dow),
      weekly_time: settings.value.weekly_time,
      minutes_per_1000_chars: Number(settings.value.minutes_per_1000_chars),
      webhook_id: settings.value.webhook_id ? Number(settings.value.webhook_id) : null,
    }
    const data = await trainingAdminApi.patch('/settings', payload)
    settings.value = { ...settings.value, ...(data.settings || {}) }
    saved.value = '已保存，下一次统计按新口径算'
  } catch (err) {
    error.value = errorMessage(err)
  } finally {
    saving.value = false
  }
}

onMounted(load)
</script>

<template>
  <div v-if="loading" class="trn-empty">正在加载设置…</div>
  <div v-else-if="error && !settings" class="trn-empty">{{ error }}</div>
  <div v-else class="trn-settings-grid">
    <section class="trn-card">
      <h2 class="trn-h3">学时怎么算</h2>
      <p class="trn-faint">员工「我的档案」里的学时用这套口径。改完只影响以后的数据。</p>
      <div class="trn-setting-row">
        <div><b>图文每 1000 字折算</b><span>按正文字数算，图片和附件不计；跳读按比例。</span></div>
        <div class="trn-setting-control">
          <input v-model="settings.minutes_per_1000_chars" class="trn-input" type="number" min="0.5" max="60" step="0.5" aria-label="每 1000 字折算分钟" />
          <span>分钟</span>
        </div>
      </div>
      <div class="trn-setting-row">
        <div><b>视频学时</b><span>按有效覆盖时长算，来回拖不重复计；看到 90% 记「已学完」。</span></div>
        <span class="trn-badge">按实际覆盖</span>
      </div>
      <div class="trn-setting-row">
        <div><b>考试学时</b><span>按实际作答时长算，切屏自动交卷的也计入（但不通过）。</span></div>
        <span class="trn-badge">按实际用时</span>
      </div>
    </section>

    <aside class="trn-stack">
      <section class="trn-card">
        <h2 class="trn-h3">提醒与周报</h2>
        <p class="trn-faint">发到门店企微群，不发个人。</p>
        <div class="trn-setting-row">
          <div><b>每周汇总</b><span>完成率、逾期名单、本周到期；只发一次，失败不重试。</span></div>
          <label class="trn-switch"><input v-model="settings.weekly_enabled" type="checkbox" :true-value="1" :false-value="0" /><i /></label>
        </div>
        <div class="trn-setting-row">
          <div><b>发送时间</b><span>周一早上，赶在班前会前。</span></div>
          <div class="trn-setting-control">
            <LuyunSelect
              v-model="settings.weekly_dow"
              class="trn-setting-select"
              aria-label="星期"
              :options="weekdayChoices"
            />
            <LuyunTimePicker v-model="settings.weekly_time" aria-label="发送时间" class="trn-setting-time" />
          </div>
        </div>
        <div class="trn-setting-row">
          <div><b>推送到群</b><span>群机器人由企微推送页管理。</span></div>
          <LuyunSelect
            class="trn-webhook-select"
            aria-label="推送群"
            :model-value="settings.webhook_id ?? ''"
            :options="webhookChoices"
            @update:model-value="settings.webhook_id = $event === '' ? null : $event"
          />
        </div>
        <p v-if="error" class="trn-danger">{{ error }}</p>
        <p v-if="saved" class="trn-ok">{{ saved }}</p>
        <button type="button" class="trn-btn is-primary is-block" :disabled="saving" @click="save">{{ saving ? '保存中…' : '保存设置' }}</button>
      </section>

      <section class="trn-card">
        <h2 class="trn-h3">谁可以管培训</h2>
        <div class="trn-setting-row">
          <div><b>超级管理员</b><span>全部权限，含设置。</span></div>
          <span class="trn-badge">1 人</span>
        </div>
        <div class="trn-setting-row">
          <div><b>有「培训管理」权限的人</b><span>建课、组卷、签核实操、看档案；不能改设置。</span></div>
          <span class="trn-badge is-warn">按花名册</span>
        </div>
        <p class="trn-faint">到「人事 · 花名册」给店长 / 主管勾培训管理权限。</p>
      </section>
    </aside>
  </div>
</template>

<style scoped>
.trn-h3 { font-family: var(--font-display); font-size: var(--fs-20); font-weight: 800; margin: 0 0 4px; }
.trn-settings-grid { display: grid; grid-template-columns: minmax(0, 1.5fr) minmax(0, 1fr); gap: 14px; align-items: start; }
.trn-setting-row { display: flex; align-items: center; justify-content: space-between; gap: 16px; padding: 13px 0; border-bottom: 1px solid var(--line); }
.trn-setting-row b { display: block; font-size: var(--fs-13); }
.trn-setting-row span { display: block; font-size: var(--fs-12); color: var(--ink-faint); margin-top: 2px; }
.trn-setting-control { display: flex; align-items: center; gap: 6px; flex: none; }
.trn-setting-control .trn-input { width: 90px; }
.trn-setting-control .trn-setting-select { width: 96px; }
.trn-setting-control .trn-setting-time { width: 110px; }
.trn-setting-row > .trn-webhook-select { max-width: 190px; }
.trn-switch { position: relative; display: inline-flex; width: 44px; height: 26px; flex: none; }
.trn-switch input { position: absolute; opacity: 0; width: 100%; height: 100%; margin: 0; cursor: pointer; z-index: var(--z-shell); }
.trn-switch i { width: 44px; height: 26px; border-radius: 999px; background: var(--surface-3); border: 1.6px solid var(--line-control); display: block; }
.trn-switch i::after { content: ""; display: block; width: 18px; height: 18px; border-radius: 50%; background: var(--surface-1); border: 1.4px solid var(--line-control); margin: 2px; transition: transform .16s; }
.trn-switch input:checked + i { background: var(--action); }
.trn-switch input:checked + i::after { transform: translateX(16px); background: var(--surface-1); }
.trn-ok { color: var(--ok); font-size: var(--fs-12); }
.is-block { width: 100%; margin-top: 12px; }
@media (max-width: 900px) { .trn-settings-grid { grid-template-columns: minmax(0, 1fr); } .trn-setting-row { flex-direction: column; align-items: flex-start; } .trn-setting-control { width: 100%; } .trn-setting-control .trn-input { flex: 1; width: auto; } }
</style>
