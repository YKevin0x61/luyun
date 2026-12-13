<script setup>
// 本机发行包（离线导入）：上传 → 服务端校验 → 入库；应用是第二个显式动作。
//
// 与上面的「正式发行版目录」分工：那边是 GitHub Release 目录（0.10.0 的过渡桥接，
// 0.10.1 删除）；这边只列已经落到本机 data/release_bundles/ 的包，不联网。
// 反馈只落在本面板内，不走 composable 的 showAlert —— 否则会被父级分到作业提示条，
// 离触发它的上传按钮很远。
import { computed, ref } from 'vue'
import ConfirmDialog from '../admin/ConfirmDialog.vue'
import LuyunCheckbox from '../ui/LuyunCheckbox.vue'
import SvgIcon from '../SvgIcon.vue'
import { formatBytes, formatTs } from '../../utils/backupProgress'

const props = defineProps({
  releases: { type: Array, default: () => [] },
  meta: { type: Object, default: null },
  loading: { type: Boolean, default: false },
  uploading: { type: Boolean, default: false },
  progress: { type: Object, default: null },
  error: { type: String, default: '' },
  notice: { type: String, default: '' },
  applying: { type: Boolean, default: false },
  deleting: { type: String, default: '' },
  peakHoursActive: { type: Boolean, default: false },
  discardLocalChangesAllowed: { type: Boolean, default: false },
})

const emit = defineEmits(['import', 'apply', 'delete', 'refresh'])

const bundleFile = ref(null)
const checksumsFile = ref(null)
const bundleInput = ref(null)
const checksumsInput = ref(null)
const peakOverride = ref(false)
const discardLocalChanges = ref(false)

/** 应用/删除共用同一个确认框；kind 决定文案与确认后发出的动作。 */
const dialog = ref(null)

const currentVersion = computed(
  () => props.meta?.current_version || props.releases.find((r) => r.is_current)?.version || '',
)
const busy = computed(() => props.uploading || props.applying || !!props.deleting)
const canImport = computed(
  () => !busy.value && !!bundleFile.value && !!checksumsFile.value,
)
const hasOptions = computed(
  () => props.peakHoursActive || props.discardLocalChangesAllowed,
)

function submitImport() {
  if (!canImport.value) return
  emit('import', { bundle: bundleFile.value, checksums: checksumsFile.value })
}

function shortSha(value) {
  return value ? `${String(value).slice(0, 12)}…` : '—'
}

function versionKey(version) {
  const parts = String(version || '').split('.').map((n) => Number.parseInt(n, 10) || 0)
  return (parts[0] || 0) * 1000000 + (parts[1] || 0) * 1000 + (parts[2] || 0)
}

function isDowngrade(release) {
  return !!currentVersion.value && versionKey(release.version) < versionKey(currentVersion.value)
}

function askApply(release) {
  if (busy.value || !release?.is_applicable) return
  dialog.value = { kind: 'apply', release }
}

function askDelete(release) {
  if (busy.value || !release?.valid || release.is_current || release.is_job_target) return
  dialog.value = { kind: 'delete', release }
}

function closeDialog() {
  dialog.value = null
  peakOverride.value = false
  discardLocalChanges.value = false
}

function confirmDialog() {
  const pending = dialog.value
  if (!pending) return
  const { kind, release } = pending
  if (kind === 'apply') {
    emit('apply', {
      version: release.version,
      peakOverride: peakOverride.value,
      discardLocalChanges: discardLocalChanges.value,
    })
  } else {
    emit('delete', release.version)
  }
  dialog.value = null
  peakOverride.value = false
  discardLocalChanges.value = false
}

const dialogTitle = computed(() =>
  dialog.value?.kind === 'delete' ? '删除本机发行包' : '确认应用本机发行包',
)
const dialogConfirmLabel = computed(() =>
  dialog.value?.kind === 'delete' ? '确认删除' : '确认应用',
)
const dialogDanger = computed(() => dialog.value?.kind === 'delete')
const dialogMessage = computed(() => {
  const pending = dialog.value
  if (!pending) return ''
  const r = pending.release
  if (pending.kind === 'delete') {
    return `将从本机删除 v${r.version}（commit ${r.commit}，SHA256 ${r.sha256}，包大小 ${formatBytes(r.size)}）。删除后要恢复这个版本，必须重新上传发行包。`
  }
  const downgrade = isDowngrade(r)
  const parts = [
    `将把运行实例切换到 v${r.version}（commit ${r.commit}，SHA256 ${r.sha256}，包大小 ${formatBytes(r.size)}）。`,
    `当前运行版本：${currentVersion.value || '未知'}。`,
    '作业会先备份，再应用本机包、按需同步依赖并重启主服务；失败会用更新前备份恢复。',
  ]
  if (downgrade) parts.push('目标版本低于当前版本，属降级；数据库迁移不可逆，请确认已备份。')
  if (peakOverride.value) parts.push('已勾选营业高峰覆盖。')
  if (discardLocalChanges.value) parts.push('将丢弃部署目录中的本地改动。')
  return parts.join('')
})

function clearSelected() {
  bundleFile.value = null
  checksumsFile.value = null
  if (bundleInput.value) bundleInput.value.value = ''
  if (checksumsInput.value) checksumsInput.value.value = ''
}

defineExpose({ clearSelected })
</script>

<template>
  <fieldset class="local-release">
    <legend>本机发行包（离线导入）</legend>

    <div class="local-head">
      <p class="local-lead">
        上传本机构建的发行包；导入只入本机版本库，不会立即安装。确认版本、commit 与 SHA256 后再点「应用此版本」。
      </p>
      <button type="button" class="btn btn-sm" :disabled="loading || busy" @click="emit('refresh')">
        {{ loading ? '刷新中…' : '刷新列表' }}
      </button>
    </div>

    <div class="local-upload">
      <label class="local-file">
        <span>发行包（必选）</span>
        <input
          ref="bundleInput"
          type="file"
          accept=".tar.gz,application/gzip"
          :disabled="uploading"
          @change="bundleFile = $event.target.files?.[0] || null"
        >
      </label>
      <label class="local-file">
        <span>SHA256SUMS（必选）</span>
        <input
          ref="checksumsInput"
          type="file"
          :disabled="uploading"
          @change="checksumsFile = $event.target.files?.[0] || null"
        >
      </label>
      <button type="button" class="btn btn-primary" :disabled="!canImport" @click="submitImport">
        {{ uploading ? '上传并校验中…' : '导入到本机' }}
      </button>
    </div>

    <div v-if="uploading" class="local-progress" aria-live="polite">
      <progress :value="progress?.percent || 0" max="100"></progress>
      <span>
        上传 {{ progress?.percent || 0 }}%
        <template v-if="progress?.total">（{{ formatBytes(progress.loaded || 0) }} / {{ formatBytes(progress.total) }}）</template>
        ；服务端还要解包校验，请勿关闭页面。
      </span>
    </div>

    <p v-if="error" class="local-error" role="alert">{{ error }}</p>
    <p v-else-if="notice" class="local-notice" role="status">{{ notice }}</p>

    <details v-if="!loading" class="local-help">
      <summary>
        <SvgIcon name="chevron-right" :size="14" class="local-help__icon" />
        <span>导入要求（文件名 / 校验 / 上限）</span>
      </summary>
      <p class="local-help__body">
        发行包文件名必须是 <code>luyun-release-bundle-&lt;版本&gt;.tar.gz</code>，校验文件名必须是
        <code>SHA256SUMS</code>；包内根目录须有 <code>RELEASE_MANIFEST.json</code>，且
        manifest 的 tag / app_version 与文件名版本一致。压缩包上限
        {{ meta?.max_upload_mb || 512 }} MiB，解压后上限
        {{ meta?.max_extract_mb || 2048 }} MiB；只保留最近
        {{ meta?.keep_versions || 5 }} 个成功导入的版本，当前运行版本永不自动删。
      </p>
      <p class="local-help__path">本机存储：<code>{{ meta?.store_dir || 'data/release_bundles/' }}</code></p>
    </details>

    <div v-if="hasOptions" class="local-options">
      <label v-if="discardLocalChangesAllowed" class="local-check">
        <LuyunCheckbox v-model="discardLocalChanges" />
        <span>本机部署目录有未提交改动；我确认用发行包覆盖</span>
      </label>
      <label v-if="peakHoursActive" class="local-check">
        <LuyunCheckbox v-model="peakOverride" />
        <span>当前处于营业高峰；我已知晓风险仍要应用</span>
      </label>
    </div>

    <div v-if="loading" class="local-empty">加载中…</div>
    <div v-else-if="!releases.length" class="local-empty">
      尚未导入任何本地发行包。先用 <code>scripts/build_release.sh</code> 在仓库里构建，再上传这里生成的包与 SHA256SUMS。
    </div>
    <div v-else class="local-table-wrap">
      <table class="local-list">
        <thead>
          <tr>
            <th>版本</th>
            <th>commit</th>
            <th>导入时间</th>
            <th>大小</th>
            <th>SHA256</th>
            <th></th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="r in releases" :key="r.version" :class="{ 'is-current': r.is_current, 'is-invalid': !r.valid }">
            <td class="local-version">
              <span class="mono">v{{ r.version }}</span>
              <span v-if="r.is_current" class="local-badge">当前</span>
              <span v-else-if="r.is_job_target" class="local-badge is-warn">作业目标</span>
              <span v-if="!r.valid" class="local-badge is-error">损坏</span>
            </td>
            <td class="mono">{{ shortSha(r.commit) }}</td>
            <td>{{ formatTs(r.uploaded_at) }}</td>
            <td>{{ formatBytes(r.size) }}</td>
            <td class="mono" :title="r.sha256">{{ shortSha(r.sha256) }}</td>
            <td>
              <div class="local-actions">
                <button
                  type="button"
                  class="btn btn-primary btn-sm"
                  :disabled="busy || !r.is_applicable"
                  @click="askApply(r)"
                >
                  {{ r.is_current ? '当前版本' : '应用此版本' }}
                </button>
                <button
                  type="button"
                  class="btn btn-danger btn-sm"
                  :disabled="busy || r.is_current || r.is_job_target || !r.valid"
                  @click="askDelete(r)"
                >
                  {{ deleting === r.version ? '删除中…' : '删除' }}
                </button>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <ConfirmDialog
      v-if="dialog"
      :title="dialogTitle"
      :message="dialogMessage"
      :confirm-label="dialogConfirmLabel"
      :danger="dialogDanger"
      :prompt="{
        label: `输入目标版本号 ${dialog.release.version} 以确认`,
        hint: '必须一字不差',
        placeholder: dialog.release.version,
        required: true,
        equals: dialog.release.version,
      }"
      @confirm="confirmDialog"
      @cancel="closeDialog"
    />
  </fieldset>
</template>

<style scoped>
.local-release { min-width: 0; }
.local-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.local-lead { margin: 0 0 12px; font-size: var(--fs-12); color: var(--text-dim); line-height: 1.6; max-width: 78ch; }
.local-upload { display: flex; align-items: flex-end; gap: 10px; flex-wrap: wrap; }
.local-file { display: flex; flex-direction: column; gap: 6px; min-width: 0; font-size: var(--fs-11); color: var(--text-dim); }
.local-file input { max-width: 260px; font-size: var(--fs-11); color: var(--text); }
.local-file input::file-selector-button { margin-right: 8px; }
.local-progress { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin-top: 10px; font-size: var(--fs-11); color: var(--text-dim); }
.local-progress progress { width: 180px; max-width: 100%; height: 8px; }
.local-error, .local-notice { margin: 10px 0 0; padding: 9px 12px; border-radius: 8px; font-size: var(--fs-12); line-height: 1.5; }
.local-error { background: rgba(239, 68, 68, 0.12); border: 1px solid rgba(239, 68, 68, 0.3); color: #fca5a5; }
.local-notice { background: rgba(34, 197, 94, 0.12); border: 1px solid rgba(34, 197, 94, 0.3); color: #86efac; }
.local-help { margin-top: 10px; }
.local-help > summary { display: flex; align-items: center; gap: 6px; min-height: 32px; cursor: pointer; font-size: var(--fs-12); font-weight: 600; color: var(--text-dim); list-style: none; }
.local-help > summary::-webkit-details-marker { display: none; }
.local-help__icon { color: var(--text-dim); transition: transform 0.15s ease; }
.local-help[open] > summary, .local-help[open] .local-help__icon { color: var(--text); }
.local-help[open] .local-help__icon { transform: rotate(90deg); }
.local-help__body, .local-help__path { margin: 4px 0 0; max-width: 82ch; font-size: var(--fs-11); line-height: 1.65; color: var(--text-dim); }
.local-help code, .local-empty code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; overflow-wrap: anywhere; }
.local-options { display: flex; flex-direction: column; gap: 8px; margin-top: 10px; }
.local-check { display: flex; align-items: flex-start; gap: 8px; font-size: var(--fs-12); color: var(--text-dim); }
.local-empty { margin-top: 12px; font-size: var(--fs-12); color: var(--text-dim); line-height: 1.6; }
.local-table-wrap { margin-top: 12px; overflow-x: auto; }
.local-list { width: 100%; border-collapse: collapse; font-size: var(--fs-12); }
.local-list th, .local-list td { padding: 8px 10px; text-align: left; border-bottom: 1px solid var(--border); vertical-align: middle; }
.local-list th { color: var(--text-dim); font-weight: 600; white-space: nowrap; }
.local-list th:last-child, .local-list td:last-child { text-align: right; white-space: nowrap; width: 1%; }
.local-list tr.is-invalid { opacity: 0.65; }
.local-version { white-space: nowrap; }
.local-badge { display: inline-block; margin-left: 6px; padding: 0 6px; border-radius: 999px; font-size: 10px; line-height: 18px; background: rgba(59, 130, 246, 0.15); color: #93c5fd; }
.local-badge.is-warn { background: rgba(245, 158, 11, 0.15); color: #fcd34d; }
.local-badge.is-error { background: rgba(239, 68, 68, 0.15); color: #fca5a5; }
.local-actions { display: flex; justify-content: flex-end; gap: 8px; flex-wrap: wrap; }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
@media (max-width: 700px) {
  .local-list th:nth-child(3), .local-list td:nth-child(3),
  .local-list th:nth-child(5), .local-list td:nth-child(5) { display: none; }
  .local-actions { width: 100%; }
}
@media (max-width: 430px) {
  .local-help > summary { min-height: 44px; }
  .local-upload { flex-direction: column; align-items: stretch; }
  .local-file input { max-width: 100%; }
}
@media (prefers-reduced-motion: reduce) { .local-help__icon { transition: none; } }
</style>
