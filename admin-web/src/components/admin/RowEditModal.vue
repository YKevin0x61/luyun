<script setup>
import { computed, reactive, ref, watch } from 'vue'
import {
  getColumnLabel,
  isAutoColumn,
  isIntegerColumnType,
  isNumericColumnType,
  isTimestampColumn,
} from '../../utils/adminLabels'
import SvgIcon from '../SvgIcon.vue'
import LuyunNumberInput from '../ui/LuyunNumberInput.vue'

const props = defineProps({
  schema: { type: Array, required: true },
  initialValues: { type: Object, default: () => ({}) },
  title: { type: String, default: '编辑记录' },
  table: { type: String, default: '' },
  mode: { type: String, default: 'edit' }, // 'create' | 'edit'
})
const emit = defineEmits(['close', 'submit'])

// 新增记录：排除自增/自动列（id/rowid/created_at/updated_at），保留可填的非自增主键列（如 dish_name）。
// 编辑记录：rowid 及时间戳列由后端维护，不出现在表单中；主键列以只读形式展示，不可修改、也不随表单提交。
const visibleColumns = computed(() => {
  if (props.mode === 'create') {
    return props.schema.filter((col) => !isAutoColumn(col.name))
  }
  return props.schema.filter((col) => col.name.toLowerCase() !== 'rowid' && !isTimestampColumn(col.name))
})

function isReadonly(col) {
  if (props.mode !== 'edit') return false
  // tenant_id 是租户隔离边界，后端 update/batch_update 都会 403，编辑时只读展示。
  return !!col.pk || String(col.name).toLowerCase() === 'tenant_id'
}

const form = reactive({})
const error = ref('')
const invalidColumns = new Set()

function onNumericInvalid(name, invalid) {
  if (invalid) invalidColumns.add(name)
  else invalidColumns.delete(name)
}

function normalizeValue(value) {
  if (value === null || value === undefined) return ''
  return String(value).trim()
}

// 编辑时只提交真正改过的字段：整表回写会把并发修改覆盖掉，也会让
// "没动过" 的列因为格式差异（12 vs "12"）被重写。
function sameAsOriginal(name, value) {
  return normalizeValue(props.initialValues?.[name]) === normalizeValue(value)
}

watch(
  [() => props.initialValues, () => props.schema, () => props.mode],
  () => {
    Object.keys(form).forEach((k) => delete form[k])
    invalidColumns.clear()
    error.value = ''
    for (const col of visibleColumns.value) {
      const v = props.initialValues?.[col.name]
      form[col.name] = v ?? ''
    }
  },
  { immediate: true },
)

function submit() {
  error.value = ''
  if (invalidColumns.size) {
    error.value = '有数字字段格式不正确，请先修正后再保存'
    return
  }
  const values = {}
  const missing = []
  for (const col of visibleColumns.value) {
    if (isReadonly(col)) continue
    const raw = form[col.name]
    const v = typeof raw === 'string' ? raw.trim() : raw
    if (v === '' || v === null || v === undefined) {
      if (props.mode === 'edit' && sameAsOriginal(col.name, '')) continue
      // NOT NULL 且没有数据库默认值的列，留空必须当场拦下；直接提交 null
      // 只会换来一句英文的 PG 约束报错。
      const hasDefault = col.dflt_value !== null && col.dflt_value !== undefined
      if (col.notnull && !hasDefault) {
        missing.push(getColumnLabel(props.table, col.name))
        continue
      }
      // 新增时留空交给数据库默认值；编辑时留空表示清空这一列。
      if (props.mode === 'create') continue
      values[col.name] = null
    } else if (isNumericColumnType(col.type)) {
      const integer = isIntegerColumnType(col.type)
      const parsed = Number(v)
      if (!Number.isFinite(parsed) || (integer && !Number.isInteger(parsed))) {
        error.value = `「${getColumnLabel(props.table, col.name)}」必须是${integer ? '整数' : '数字'}`
        return
      }
      if (props.mode === 'edit' && sameAsOriginal(col.name, parsed)) continue
      values[col.name] = parsed
    } else {
      if (props.mode === 'edit' && sameAsOriginal(col.name, v)) continue
      values[col.name] = v
    }
  }
  if (missing.length) {
    error.value = `必填字段不能为空：${missing.join('、')}`
    return
  }
  if (props.mode === 'edit' && !Object.keys(values).length) {
    error.value = '没有需要保存的修改'
    return
  }
  emit('submit', values)
}
</script>

<template>
  <div class="modal-overlay" @click.self="emit('close')">
    <div class="modal-box">
      <div class="modal-header">
        <h3>{{ title }}</h3>
        <button class="btn btn-sm" @click="emit('close')"><SvgIcon name="x" :size="14" /></button>
      </div>
      <div v-for="col in visibleColumns" :key="col.name" class="form-row">
        <label>
          {{ getColumnLabel(table, col.name) }}{{ col.notnull ? ' *' : '' }}
          <span v-if="col.pk" class="badge" style="margin-left:4px;padding:0 6px">主键</span>
          <code style="color:var(--accent);margin-left:4px">{{ col.type }}</code>
        </label>
        <LuyunNumberInput
          v-if="isNumericColumnType(col.type)"
          v-model="form[col.name]"
          :decimal="!isIntegerColumnType(col.type)"
          :step="isIntegerColumnType(col.type) ? 1 : 0.1"
          :readonly="isReadonly(col)"
          :placeholder="col.type"
          @invalid="onNumericInvalid(col.name, $event)"
        />
        <input
          v-else
          class="input"
          type="text"
          v-model="form[col.name]"
          :readonly="isReadonly(col)"
          :style="isReadonly(col) ? 'opacity:0.6;cursor:not-allowed' : ''"
          :placeholder="col.type"
        />
      </div>
      <div v-if="error" role="alert" class="row-edit-error">{{ error }}</div>
      <div class="modal-footer">
        <button class="btn" @click="emit('close')">取消</button>
        <button class="btn btn-primary" @click="submit">保存</button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.row-edit-error {
  color: var(--red);
  font-size: var(--fs-12);
  margin: 8px 0 0;
}
</style>
