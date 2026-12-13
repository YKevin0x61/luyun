<script setup>
import { computed, ref, watch } from 'vue'
import { useStationsStore } from '../../stores/stations'
import {
  getColumnLabel,
  isIntegerColumnType,
  isNumericColumnType,
  isTimestampColumn,
} from '../../utils/adminLabels'
import SvgIcon from '../SvgIcon.vue'
import LuyunCheckbox from '../ui/LuyunCheckbox.vue'
import LuyunNumberInput from '../ui/LuyunNumberInput.vue'
import LuyunSelect from '../ui/LuyunSelect.vue'

const props = defineProps({
  schema: { type: Array, required: true },
  table: { type: String, required: true },
  selectedCount: { type: Number, required: true },
})
const emit = defineEmits(['close', 'submit'])

const stationsStore = useStationsStore()
stationsStore.load()

const selectedColumn = ref('')
const textValue = ref('')
const toggleValue = ref(true)
const stationValue = ref('')
const error = ref('')
const invalid = ref(false)

const editableColumns = computed(() =>
  props.schema.filter((col) => {
    const name = String(col.name || '').toLowerCase()
    // tenant_id 是租户隔离边界，后端 update/batch_update 都会 403，这里直接不给选。
    return name !== 'rowid' && name !== 'tenant_id' && !col.pk && !isTimestampColumn(col.name)
  }),
)

const currentColumn = computed(() =>
  editableColumns.value.find((col) => col.name === selectedColumn.value) || null,
)
const columnChoices = computed(() =>
  editableColumns.value.map((col) => ({ value: col.name, label: getColumnLabel(props.table, col.name) })),
)
const stationChoices = computed(() =>
  stationsStore.list.map((station) => ({ value: station.id, label: station.name })),
)

function isStationField(name) {
  const lower = String(name || '').toLowerCase()
  return lower === 'station' || lower === 'station_id'
}

function isToggleField(name, type) {
  const lower = String(name || '').toLowerCase()
  return isNumericColumnType(type) && (lower === 'enabled' || lower === 'active')
}

const inputMode = computed(() => {
  const col = currentColumn.value
  if (!col) return 'text'
  if (isStationField(col.name)) return 'station'
  if (isToggleField(col.name, col.type)) return 'toggle'
  if (isNumericColumnType(col.type)) return 'number'
  return 'text'
})

watch(
  () => selectedColumn.value,
  (name) => {
    const col = editableColumns.value.find((c) => c.name === name)
    if (!col) return
    if (isToggleField(col.name, col.type)) toggleValue.value = true
    else if (isStationField(col.name)) stationValue.value = ''
    else textValue.value = ''
    error.value = ''
    invalid.value = false
  },
)

function buildValue() {
  const col = currentColumn.value
  if (!col) return null
  if (inputMode.value === 'station') {
    const v = stationValue.value.trim()
    return v || null
  }
  if (inputMode.value === 'toggle') {
    return toggleValue.value ? 1 : 0
  }
  const raw = textValue.value
  const v = typeof raw === 'string' ? raw.trim() : raw
  if (v === '' || v === null || v === undefined) return null
  if (isNumericColumnType(col.type)) {
    const parsed = Number(v)
    if (!Number.isFinite(parsed) || (isIntegerColumnType(col.type) && !Number.isInteger(parsed))) {
      return null
    }
    return parsed
  }
  return v
}

function previewValue() {
  const col = currentColumn.value
  if (!col) return '—'
  if (inputMode.value === 'station') {
    return stationValue.value ? stationsStore.nameOf(stationValue.value) : '（空）'
  }
  if (inputMode.value === 'toggle') {
    return toggleValue.value ? '是 (1)' : '否 (0)'
  }
  const v = buildValue()
  return v === null || v === undefined || v === '' ? '（空）' : String(v)
}

function submit() {
  error.value = ''
  if (!selectedColumn.value) return
  const col = currentColumn.value
  if (invalid.value) {
    error.value = '数字格式不正确，请先修正后再提交'
    return
  }
  const raw = textValue.value
  const v = typeof raw === 'string' ? raw.trim() : raw
  const isEmpty = v === '' || v === null || v === undefined
  if (isEmpty && col.notnull && col.dflt_value == null) {
    error.value = `「${getColumnLabel(props.table, col.name)}」非空，不能批量置空`
    return
  }
  if (inputMode.value === 'number' && !isEmpty) {
    const parsed = Number(v)
    const integer = isIntegerColumnType(col.type)
    if (!Number.isFinite(parsed) || (integer && !Number.isInteger(parsed))) {
      error.value = `「${getColumnLabel(props.table, col.name)}」必须是${integer ? '整数' : '数字'}`
      return
    }
  }
  emit('submit', { column: selectedColumn.value, value: buildValue() })
}
</script>

<template>
  <div class="modal-overlay" role="dialog" aria-modal="true" aria-label="批量修改" @click.self="emit('close')">
    <div class="modal-box" style="width:min(460px, 100%)">
      <div class="modal-header">
        <h3>批量修改</h3>
        <button class="btn btn-sm" aria-label="关闭" @click="emit('close')"><SvgIcon name="x" :size="14" /></button>
      </div>

      <p style="font-size:13px;color:var(--text-dim);margin:0 0 12px">
        将统一修改已选的 <strong>{{ selectedCount }}</strong> 条记录。
      </p>

      <div class="form-row">
        <label>修改字段</label>
        <LuyunSelect
          v-model="selectedColumn"
          aria-label="修改字段"
          :options="columnChoices"
          placeholder="-- 选择字段 --"
        />
      </div>

      <div v-if="currentColumn" class="form-row">
        <label>
          新值
          <code style="color:var(--accent);margin-left:4px">{{ currentColumn.type }}</code>
        </label>

        <LuyunSelect
          v-if="inputMode === 'station'"
          v-model="stationValue"
          aria-label="选择档口"
          :options="stationChoices"
          placeholder="-- 选择档口 --"
        />

        <label v-else-if="inputMode === 'toggle'" class="luyun-check-row" style="font-weight:500">
          <LuyunCheckbox v-model="toggleValue" />
          {{ toggleValue ? '启用 (1)' : '停用 (0)' }}
        </label>

        <LuyunNumberInput
          v-else-if="inputMode === 'number'"
          v-model="textValue"
          :decimal="!isIntegerColumnType(currentColumn.type)"
          :step="isIntegerColumnType(currentColumn.type) ? 1 : 0.1"
          :placeholder="`输入${getColumnLabel(table, currentColumn.name)}`"
          @invalid="invalid = $event"
        />

        <input
          v-else
          class="input"
          type="text"
          v-model="textValue"
          :placeholder="`输入${getColumnLabel(table, currentColumn.name)}`"
        />
      </div>

      <p v-if="selectedColumn" style="font-size:12px;color:var(--text-dim);margin:12px 0 0">
        预览：{{ getColumnLabel(table, selectedColumn) }} → {{ previewValue() }}
      </p>

      <p v-if="error" role="alert" class="batch-edit-error">{{ error }}</p>

      <div class="modal-footer">
        <button class="btn" @click="emit('close')">取消</button>
        <button class="btn btn-primary" :disabled="!selectedColumn" @click="submit">确认修改</button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.batch-edit-error {
  color: var(--red);
  margin: 8px 0 0;
}
</style>
