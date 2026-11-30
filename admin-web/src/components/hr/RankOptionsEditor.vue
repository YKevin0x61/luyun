<script setup>
/**
 * 「人事 · 职级选项」——工作台 员工 → 职级 页的主体（2026-11-30，ADR 0166；
 * 2026-11-30 用户裁定从设置页搬出来单开一页）。
 *
 * 改的是 `app_settings.employee_ranks`：**顺序即排序次序**，考勤表拿它排管理层组的组内次序。
 * 三条口径跟着服务端（services/identity/ranks.py）走，界面只负责别让人误触：
 *   - 至少 2 档：少了保存会被拒（这里也先拦一道，省一次往返）；
 *   - 改名会级联：保存成功后，花名册里用着旧名的员工已经跟着改成新名（提示里说清）；
 *   - 在用的档位删不掉：服务端按人数拦住，把「还有 N 人在用」原样显示出来。
 *
 * `id` 不进界面，但**必须原样往返**（只对老行）：服务端靠它认「改名」还是「删了又加」——
 * 丢了 id 的改名会被当成删档，在用的人就会把保存拦下来。
 */
import { onMounted, ref } from 'vue'
import { api } from '../../api/client'

// legend 由页面给：单开页（「职级清单」）与还没搬完的嵌用场景可以各起各的名，
// 默认值留成设置页时代的旧名不怕，调用方显式传。
const props = defineProps({
  legend: { type: String, default: '人事 · 职级选项' },
})

const rows = ref([])
const loading = ref(true)
const saving = ref(false)
const error = ref('')
const saved = ref('')

// 行的本地键：服务端 id 可能是空（新加的行），不能拿来当 v-for 的 :key。
let seq = 0
const nextKey = () => 'row-' + (++seq)

function toRows(items) {
  return (items || []).map((item) => ({
    key: nextKey(),
    id: String(item?.id || ''),
    label: String(item?.label || ''),
  }))
}

async function load() {
  loading.value = true
  error.value = ''
  saved.value = ''
  try {
    const data = await api.get('/api/employee-ranks')
    rows.value = toRows(data.items)
  } catch (err) {
    error.value = err.message || '读取职级清单失败'
    rows.value = []
  } finally {
    loading.value = false
  }
}

function touch() {
  saved.value = ''
}

function addRow() {
  rows.value.push({ key: nextKey(), id: '', label: '' })
  touch()
}

function removeRow(index) {
  rows.value.splice(index, 1)
  touch()
}

function moveRow(index, delta) {
  const target = index + delta
  if (target < 0 || target >= rows.value.length) return
  const list = rows.value.slice()
  const [row] = list.splice(index, 1)
  list.splice(target, 0, row)
  rows.value = list
  touch()
}

function validate(items) {
  if (items.length < 2) return '职级至少要保留 2 档'
  if (items.some((item) => !item.label)) return '每一档都要有名称'
  const labels = items.map((item) => item.label)
  if (new Set(labels).size !== labels.length) return '职级名不能重复'
  return ''
}

async function save() {
  if (saving.value) return
  const items = rows.value.map((row) => ({ id: row.id || null, label: row.label.trim() }))
  const problem = validate(items)
  if (problem) {
    error.value = problem
    saved.value = ''
    return
  }
  saving.value = true
  error.value = ''
  saved.value = ''
  try {
    const data = await api.put('/api/employee-ranks', { items })
    rows.value = toRows(data.items)
    saved.value = '已保存'
  } catch (err) {
    error.value = err.message || '保存失败'
  } finally {
    saving.value = false
  }
}

onMounted(load)
</script>

<template>
  <fieldset class="ranks">
    <legend>{{ props.legend }}</legend>
    <!-- 默认态只留标题与清单：系统节有「默认可见说明 ≤200 字」的预算（ADR 0099），
         机制解释一律折起来，别把预算吃在默认态。 -->
    <details class="ranks-help">
      <summary>改名、删除会怎样</summary>
      <p class="hint ranks-lead">
        考勤表按这份顺序排管理层组的组内次序（先管理层、再到员工，与权限开关无关）。
        改名保存后，花名册里用着旧名的员工会一起改成新名；还有人用的档位删不掉。
      </p>
    </details>

    <p v-if="loading" class="ranks-loading">加载中…</p>
    <template v-else>
      <ol class="ranks-list">
        <li v-for="(row, index) in rows" :key="row.key" class="ranks-row">
          <span class="ranks-no" aria-hidden="true">{{ index + 1 }}</span>
          <input
            v-model="row.label"
            class="input ranks-input"
            type="text"
            maxlength="20"
            :aria-label="'第 ' + (index + 1) + ' 档名称'"
            :disabled="saving"
            @input="touch"
          >
          <span class="ranks-actions">
            <button
              type="button"
              class="btn btn-sm ranks-icon"
              :disabled="saving || index === 0"
              aria-label="上移"
              title="上移"
              @click="moveRow(index, -1)"
            >↑</button>
            <button
              type="button"
              class="btn btn-sm ranks-icon"
              :disabled="saving || index === rows.length - 1"
              aria-label="下移"
              title="下移"
              @click="moveRow(index, 1)"
            >↓</button>
            <button
              type="button"
              class="btn btn-sm"
              :disabled="saving"
              @click="removeRow(index)"
            >删除</button>
          </span>
        </li>
      </ol>

      <p v-if="!rows.length" class="hint is-warn">清单是空的：至少要 2 档才能保存。</p>
      <p v-if="error" class="hint is-error" role="alert">{{ error }}</p>
      <p v-if="saved" class="hint is-ok" role="status">{{ saved }}</p>

      <div class="actions is-start ranks-actions-bottom">
        <button type="button" class="btn" :disabled="saving" @click="addRow">新增一档</button>
        <button type="button" class="btn btn-primary" :disabled="saving" @click="save">
          {{ saving ? '保存中…' : '保存职级' }}
        </button>
      </div>
    </template>
  </fieldset>
</template>

<style scoped>
fieldset {
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 16px 18px 18px;
  margin-bottom: 16px;
  background: var(--surface-1);
}
legend { font-size: var(--fs-12); font-weight: 700; color: var(--text-dim); padding: 0 8px; letter-spacing: 0.5px; }
.hint { font-size: var(--fs-11); color: var(--text-dim); margin-top: 4px; line-height: 1.5; opacity: 0.85; }
.hint.is-warn { color: var(--yellow); opacity: 1; }
.hint.is-error { color: var(--red); opacity: 1; }
.hint.is-ok { color: var(--green); opacity: 1; }
.ranks-lead { margin: 6px 0 0; max-width: 76ch; }
.ranks-help { margin: 0 0 12px; }
.ranks-help summary { font-size: var(--fs-12); color: var(--text-dim); cursor: pointer; }
.ranks-loading { font-size: var(--fs-12); color: var(--text-dim); margin: 8px 0; }

.ranks-list { list-style: none; margin: 0; padding: 0; display: grid; gap: 8px; }
/* 行首的上移与行尾的下移在边界上禁用：得看得出来「到头了」，不能只是点了没反应。 */
.ranks-icon:disabled { opacity: 0.35; cursor: not-allowed; }
.ranks-row { display: flex; align-items: center; gap: 10px; }
.ranks-no {
  width: 20px; flex: none; text-align: right;
  font-size: var(--fs-12); color: var(--text-dim);
  font-variant-numeric: tabular-nums;
}
.ranks-input { flex: 1; min-width: 0; }
.ranks-actions { display: flex; gap: 6px; flex: none; }
.ranks-icon { width: 32px; padding-left: 0; padding-right: 0; }
.ranks-actions-bottom { margin-top: 14px; }

.actions { display: flex; gap: 10px; justify-content: flex-end; margin-top: 8px; flex-wrap: wrap; }
.actions.is-start { justify-content: flex-start; }

@media (max-width: 430px) {
  /* 窄屏把上下移挪到名称下面一行：三个按钮 + 输入框挤在 320px 上，输入框只剩一半宽。 */
  .ranks-row { flex-wrap: wrap; }
  .ranks-input { flex-basis: calc(100% - 30px); }
  .ranks-actions { margin-left: 30px; }
}
</style>
