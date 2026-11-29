<script setup>
/** 视频库：课程编辑器的素材来源。复用教学视频的上传/转码/版本接口。 */
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { api } from '../../../api/client'
import { formatBytes, formatClock, formatDateTime, progressLevel, versionStatusLabel } from '../../../utils/teachingFormat'
import TrainingIcon from '../components/TrainingIcon.vue'
import LuyunSelect from '../../../components/ui/LuyunSelect.vue'

// 视频没有业务体积上限，弱网/大文件上传可能远超默认的 10 分钟；给到 6 小时。
const VIDEO_UPLOAD_TIMEOUT_MS = 6 * 60 * 60 * 1000

const loading = ref(true)
const error = ref('')
const notice = ref('')
const items = ref([])
const meta = ref({ stations: [] })
const library = ref(null)
const keyword = ref('')
const statusFilter = ref('all')
const statusFilterChoices = [
  { value: 'all', label: '全部状态' },
  { value: 'ready', label: '可播' },
  { value: 'transcoding', label: '转码中' },
  { value: 'failed', label: '转码失败' },
  { value: 'unlinked', label: '未挂课程' },
]
const selectedId = ref(0)
const uploading = ref(false)
const uploadPercent = ref(0)
const uploadNote = ref('')
const fileInput = ref(null)
const files = ref([])
const form = reactive({ dish_name: '', title: '', summary: '', tags: '', station_slugs: [] })
const versionInput = ref(null)
const versionTarget = ref(0)
const versionBusy = ref(0)
const previewVersionId = ref(0)
const detailOpen = ref(false)
const isMobile = ref(false)
const playerBox = ref(null)
let mobileQuery = null
const editing = reactive({ dish_name: '', title: '', summary: '', tags: '', station_slugs: [] })
const saving = ref(false)
const exporting = ref(null)
let pollTimer = null
let exportTimer = null

const selected = computed(() => items.value.find((row) => Number(row.id) === Number(selectedId.value)) || null)
const currentVersion = computed(() => {
  const row = selected.value
  if (!row) return null
  return (row.versions || []).find((v) => Number(v.id) === Number(row.current_version_id)) || null
})
const readyVersions = computed(() => (selected.value?.versions || []).filter((v) => v.status === 'ready'))
const playerVersion = computed(() => {
  const row = selected.value
  if (!row) return null
  const versions = row.versions || []
  const picked = versions.find((v) => Number(v.id) === Number(previewVersionId.value) && v.status === 'ready')
  if (picked) return picked
  if (currentVersion.value?.status === 'ready') return currentVersion.value
  return versions.find((v) => v.status === 'ready') || null
})
const isPreviewingOld = computed(() => Boolean(playerVersion.value && currentVersion.value && Number(playerVersion.value.id) !== Number(currentVersion.value.id)))
const playerUrl = computed(() => (playerVersion.value ? '/api/teaching/videos/' + selected.value.id + '/stream?v=' + playerVersion.value.id : ''))
const stationTitle = computed(() => {
  const map = {}
  for (const row of meta.value.stations || []) map[row.slug] = row.title
  return map
})
const filtered = computed(() => {
  const q = keyword.value.trim().toLowerCase()
  return items.value.filter((row) => {
    if (statusFilter.value === 'unlinked' && (row.course_count || 0) > 0) return false
    if (statusFilter.value === 'ready' && !(row.versions || []).some((v) => v.status === 'ready')) return false
    if (statusFilter.value === 'transcoding' && !(row.versions || []).some((v) => ['transcoding', 'uploading'].includes(v.status))) return false
    if (statusFilter.value === 'failed' && !(row.versions || []).some((v) => v.status === 'failed')) return false
    if (!q) return true
    return [row.dish_name, row.title, row.summary, ...(row.tags || [])].join(' ').toLowerCase().includes(q)
  })
})
const busy = computed(() => {
  if (library.value?.queue?.running || library.value?.queue?.queued) return true
  return items.value.some((row) => (row.versions || []).some((v) => ['transcoding', 'uploading'].includes(v.status)))
})

function coverUrl(row) {
  if (!row) return ''
  const version = (row.versions || []).find((v) => Number(v.id) === Number(row.current_version_id)) || (row.versions || []).find((v) => v.status === 'ready') || (row.versions || [])[0]
  return version ? '/api/teaching/videos/' + row.id + '/cover?v=' + version.id : ''
}

function parseTags(text) {
  return Array.from(new Set(String(text || '').split(/[,，、;；\s]+/).map((word) => word.trim()).filter(Boolean))).slice(0, 12)
}

function toggleStation(list, slug) {
  const index = list.indexOf(slug)
  if (index >= 0) list.splice(index, 1)
  else list.push(slug)
}

async function load() {
  try {
    const [rows, lib, info] = await Promise.all([
      api.get('/api/teaching/admin/videos', { include_archived: 1 }),
      api.get('/api/teaching/admin/library'),
      api.get('/api/teaching/admin/meta'),
    ])
    items.value = rows.items || []
    library.value = lib
    meta.value = info
    if (!selectedId.value && items.value.length) select(items.value[0])
    error.value = ''
  } catch (err) {
    error.value = err.message || '视频库加载失败'
  } finally {
    loading.value = false
  }
}

function select(row) {
  selectedId.value = row.id
  previewVersionId.value = Number(row.current_version_id) || 0
  editing.dish_name = row.dish_name || ''
  editing.title = row.title || ''
  editing.summary = row.summary || ''
  editing.tags = (row.tags || []).join('、')
  editing.station_slugs = [...(row.station_slugs || [])]
}

function openDetail(row) {
  select(row)
  if (isMobile.value) detailOpen.value = true
}

function closeDetail() {
  detailOpen.value = false
}

async function previewVersion(version) {
  if (!version || version.status !== 'ready') return
  previewVersionId.value = Number(version.id)
  await nextTick()
  playerBox.value?.scrollIntoView({ block: 'nearest', behavior: 'smooth' })
}

function handleViewport(event) {
  isMobile.value = event.matches
  if (!isMobile.value) detailOpen.value = false
}

function handleKeydown(event) {
  if (event.key === 'Escape' && detailOpen.value) closeDetail()
}

function pickFiles(event) {
  files.value = Array.from(event.target.files || [])
  uploadNote.value = ''
}

async function submitUpload() {
  if (!files.value.length) { uploadNote.value = '先选视频文件'; return }
  if (!form.dish_name.trim()) { uploadNote.value = '菜名要填，列表按菜品分组'; return }
  uploading.value = true
  uploadPercent.value = 0
  uploadNote.value = ''
  const fd = new FormData()
  for (const file of files.value) fd.append(files.value.length > 1 ? 'files' : 'file', file)
  fd.append('dish_name', form.dish_name.trim())
  fd.append('title', form.title.trim())
  fd.append('summary', form.summary.trim())
  fd.append('station_slugs', form.station_slugs.join(','))
  fd.append('tags', parseTags(form.tags).join(','))
  try {
    const path = files.value.length > 1 ? '/api/teaching/admin/videos/batch' : '/api/teaching/admin/videos/upload'
    await api.upload(path, fd, (percent) => { uploadPercent.value = percent }, { timeoutMs: VIDEO_UPLOAD_TIMEOUT_MS })
    uploadNote.value = '已上传并排队转码，转完状态会变成「可播」。'
    files.value = []
    form.title = ''
    await load()
  } catch (err) {
    uploadNote.value = err.message || '上传失败'
  } finally {
    uploading.value = false
  }
}

function pickVersionFile(videoId) {
  versionTarget.value = videoId
  versionInput.value?.click()
}

async function onVersionFile(event) {
  const file = (event.target.files || [])[0]
  event.target.value = ''
  if (!file || !versionTarget.value) return
  const id = versionTarget.value
  versionBusy.value = id
  const fd = new FormData()
  fd.append('file', file)
  try {
    await api.upload('/api/teaching/admin/videos/' + id + '/versions', fd, null, { timeoutMs: VIDEO_UPLOAD_TIMEOUT_MS })
    notice.value = '新版本已上传，转码完成后自动切为当前版本'
    await load()
  } catch (err) {
    error.value = err.message || '新版本上传失败'
  } finally {
    versionBusy.value = 0
  }
}

async function saveMeta() {
  if (!selected.value) return
  saving.value = true
  try {
    await api.patch('/api/teaching/admin/videos/' + selected.value.id, {
      dish_name: editing.dish_name.trim(), title: editing.title.trim(), summary: editing.summary.trim(),
      station_slugs: editing.station_slugs, tags: parseTags(editing.tags),
    })
    notice.value = '资料已保存'
    await load()
  } catch (err) {
    error.value = err.message || '保存失败'
  } finally {
    saving.value = false
  }
}

async function toggleArchive(row) {
  const restore = row.status === 'archived'
  if (!restore && !window.confirm('下架「' + row.title + '」？员工端会看不到，课程里的旧章节仍保留。')) return
  try {
    await api.post('/api/teaching/admin/videos/' + row.id + '/' + (restore ? 'restore' : 'archive'))
    notice.value = restore ? '已恢复' : '已下架'
    await load()
  } catch (err) {
    error.value = err.message || '操作失败'
  }
}

async function versionAction(version, action) {
  const text = action === 'retry' ? '重新转码' : action === 'promote' ? '切成当前版本' : '删掉这个版本的文件（版本记录保留）'
  if (!window.confirm(text + '？')) return
  try {
    if (action === 'delete') await api.delete('/api/teaching/admin/versions/' + version.id + '/file')
    else await api.post('/api/teaching/admin/versions/' + version.id + '/' + action)
    notice.value = '已执行：' + text
    await load()
  } catch (err) {
    error.value = err.message || '操作失败'
  }
}

async function startExport() {
  try {
    const started = await api.post('/api/teaching/admin/export')
    exporting.value = { ...started, state: 'running' }
    pollExport()
  } catch (err) {
    error.value = err.message || '导出启动失败'
  }
}

function pollExport() {
  clearTimeout(exportTimer)
  exportTimer = setTimeout(async () => {
    try {
      const state = await api.get('/api/teaching/admin/export/' + exporting.value.job_id)
      exporting.value = state
      if (state.state === 'running') { pollExport(); return }
      if (state.state === 'done') {
        api.downloadUrl('/api/teaching/admin/export/' + exporting.value.job_id + '/download')
        notice.value = '打包完成，浏览器正在下载 tar'
      } else {
        error.value = state.error || '导出失败'
      }
    } catch (err) {
      error.value = err.message || '导出状态读取失败'
    }
  }, 1500)
}

watch([detailOpen, isMobile], ([open, mobile]) => {
  document.body.style.overflow = open && mobile ? 'hidden' : ''
})

onMounted(async () => {
  mobileQuery = window.matchMedia('(max-width: 900px)')
  isMobile.value = mobileQuery.matches
  mobileQuery.addEventListener?.('change', handleViewport)
  window.addEventListener('keydown', handleKeydown)
  await load()
  pollTimer = setInterval(() => { if (busy.value) load() }, 6000)
})
onBeforeUnmount(() => {
  clearInterval(pollTimer)
  clearTimeout(exportTimer)
  mobileQuery?.removeEventListener?.('change', handleViewport)
  window.removeEventListener('keydown', handleKeydown)
  document.body.style.overflow = ''
})
</script>

<template>
  <div class="trn-stack">
    <div class="trn-row is-between">
      <p class="trn-faint">课程章节从这里选片，员工端「视频库」也读这里。上传后自动转 720p，原片 7 天后清理。</p>
      <button type="button" class="trn-btn is-sm" :disabled="exporting?.state === 'running'" @click="startExport">
        <TrainingIcon name="download" />{{ exporting?.state === 'running' ? '打包中…' : '导出视频库' }}
      </button>
    </div>
    <div v-if="error" class="trn-error">{{ error }}</div>
    <p v-if="notice" class="trn-ok">{{ notice }}</p>

    <div v-if="library" class="trn-stats">
      <div class="trn-stat"><div class="trn-stat-label">视频总数</div><div class="trn-stat-num">{{ library.videos || 0 }}<small>条</small></div><div class="trn-stat-sub">{{ items.filter((v) => v.archived === false || v.status === 'active').length }} 条在用</div></div>
      <div class="trn-stat"><div class="trn-stat-label">可播版本</div><div class="trn-stat-num">{{ library.ready_versions || 0 }}<small>个</small></div><div class="trn-stat-sub">转码完成</div></div>
      <div class="trn-stat"><div class="trn-stat-label">成品占用</div><div class="trn-stat-num">{{ formatBytes(library.ready_bytes || 0) }}</div><div class="trn-stat-sub">转码后视频 + 封面</div></div>
      <div class="trn-stat is-accent"><div class="trn-stat-label">原片待清</div><div class="trn-stat-num">{{ library.transcoding_versions || library.original_versions || 0 }}<small>条</small></div><div class="trn-stat-sub">7 天后自动删</div></div>
      <div class="trn-stat"><div class="trn-stat-label">磁盘剩余</div><div class="trn-stat-num">{{ formatBytes(library.disk_free_bytes || 0) }}</div><div class="trn-stat-sub">不足 3 倍会拒绝上传</div></div>
    </div>

    <div class="trn-upload-strip">
      <span class="trn-upload-icon"><TrainingIcon name="upload" /></span>
      <div class="trn-upload-main">
        <b>传新视频，或给旧视频换版本</b>
        <span>支持 mp4 / mov，可多选；上传即排队转码。整条只能下架，不能删——观看历史要留。</span>
        <div class="trn-upload-form">
          <input v-model="form.dish_name" class="trn-input" placeholder="菜名（分组用）" aria-label="菜名" />
          <input v-model="form.title" class="trn-input" placeholder="标题（可选，默认文件名）" aria-label="标题" />
          <input v-model="form.tags" class="trn-input" placeholder="标签，逗号分隔" aria-label="标签" />
          <button type="button" class="trn-btn is-sm" @click="fileInput?.click()">选择文件</button>
          <input ref="fileInput" class="trn-hidden-file" type="file" accept="video/*" multiple @change="pickFiles" />
          <span class="trn-upload-note">{{ files.length ? files.length + ' 个文件待上传' : '未选文件' }}</span>
          <button type="button" class="trn-btn is-primary is-sm" :disabled="uploading || !files.length" @click="submitUpload">{{ uploading ? '上传中 ' + uploadPercent + '%' : '上传并转码' }}</button>
        </div>
        <div v-if="uploading" class="trn-progress"><i :class="'trn-lvl-' + progressLevel(uploadPercent / 100)" /></div>
        <p v-if="uploadNote" class="trn-lib-note">{{ uploadNote }}</p>
      </div>
    </div>

    <div class="trn-toolbar">
      <label class="trn-search"><TrainingIcon name="search" class="icon" /><input v-model="keyword" type="search" placeholder="搜菜名、标题或标签" /></label>
      <LuyunSelect
        v-model="statusFilter"
        aria-label="状态筛选"
        :options="statusFilterChoices"
        class="trn-toolbar-filter"
      />
      <span class="trn-faint">共 {{ filtered.length }} 条</span>
    </div>

    <div v-if="loading" class="trn-empty">正在加载视频库…</div>
    <div v-else-if="!filtered.length" class="trn-empty">还没有视频。</div>
    <div v-else class="trn-lib-layout">
      <section class="trn-card trn-lib-tablecard">
        <div class="trn-table-wrap">
          <table class="trn-table trn-lib-table">
            <thead><tr><th>视频</th><th>状态</th><th>版本</th><th>被引用</th><th>更新</th><th></th></tr></thead>
            <tbody>
              <tr v-for="row in filtered" :key="row.id" :class="{ 'is-selected': Number(selectedId) === Number(row.id) }" @click="openDetail(row)">
                <td>
                  <div class="trn-lib-video">
                    <span class="trn-lib-thumb"><img v-if="coverUrl(row)" :src="coverUrl(row)" alt="" /><span v-if="row.version">{{ formatClock(row.version.duration_ms || 0) }}</span></span>
                    <div><b>{{ row.title }}</b><span>{{ row.dish_name }} · {{ (row.station_slugs || []).map((s) => stationTitle[s] || s).join(' / ') || '未设岗位' }}</span></div>
                  </div>
                </td>
                <td>
                  <span v-if="row.status === 'archived'" class="trn-badge">已下架</span>
                  <span v-else-if="(row.versions || []).some((v) => v.status === 'ready')" class="trn-badge is-ok">可播</span>
                  <span v-else-if="(row.versions || []).some((v) => v.status === 'failed')" class="trn-badge is-warn">转码失败</span>
                  <span v-else class="trn-badge is-warn">转码 {{ (row.versions || []).find((v) => v.status === 'transcoding')?.progress || 0 }}%</span>
                </td>
                <td>v{{ row.version?.version_no || 1 }}</td>
                <td>{{ row.course_count || 0 }} 门</td>
                <td>{{ formatDateTime(row.updated_at).slice(5) }}</td>
                <td><button type="button" class="trn-iconbtn" aria-label="查看视频详情" @click.stop="openDetail(row)">···</button></td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <button v-if="isMobile && detailOpen" type="button" class="trn-lib-backdrop" aria-label="关闭视频详情" @click="closeDetail"></button>
      <aside
        v-if="selected && (!isMobile || detailOpen)"
        class="trn-card trn-lib-detail"
        :class="{ 'is-modal': isMobile }"
        :role="isMobile ? 'dialog' : undefined"
        :aria-modal="isMobile ? 'true' : undefined"
        aria-label="视频详情"
        @click.stop
      >
        <div v-if="isMobile" class="trn-lib-modal-head">
          <b>视频详情</b>
          <button type="button" class="trn-btn is-sm trn-lib-close" @click="closeDetail">关闭</button>
        </div>
        <div ref="playerBox" class="trn-lib-player">
          <video
            v-if="playerVersion"
            :key="playerVersion.id"
            class="trn-lib-player-video"
            controls
            playsinline
            preload="metadata"
            :poster="coverUrl(selected)"
            :src="playerUrl"
          ></video>
          <div v-else class="trn-lib-player-empty">
            <TrainingIcon name="video" />
            <span>还没有可播版本，转码完成后就能在这里预览</span>
          </div>
          <span v-if="playerVersion" class="trn-lib-detail-ver">{{ isPreviewingOld ? '预览' : '当前' }} v{{ playerVersion.version_no }}</span>
        </div>
        <p v-if="isPreviewingOld" class="trn-lib-preview-note">
          正在预览旧版本，员工端播放当前 v{{ currentVersion?.version_no }}。
          <button type="button" class="trn-btn is-sm" @click="previewVersion(currentVersion)">回到当前版本</button>
        </p>
        <h2 class="trn-lib-title">{{ selected.title }}</h2>
        <p class="trn-lib-sub">{{ selected.dish_name }} · {{ (selected.station_slugs || []).map((s) => stationTitle[s] || s).join(' / ') || '未设岗位' }}</p>
        <div class="trn-lib-kpis">
          <div><b>{{ selected.course_count || 0 }}</b><span>门课引用</span></div>
          <div><b>{{ selected.viewer_count || 0 }}</b><span>员工看过</span></div>
          <div><b>{{ selected.average_coverage || 0 }}%</b><span>平均覆盖</span></div>
        </div>

        <div class="trn-lib-subhead"><b>资料</b><span class="trn-faint">改完不影响版本</span></div>
        <div class="trn-stack">
          <input v-model="editing.dish_name" class="trn-input" aria-label="菜名" />
          <input v-model="editing.title" class="trn-input" aria-label="标题" />
          <textarea v-model="editing.summary" class="trn-textarea" rows="2" aria-label="说明" />
          <div class="trn-chips">
            <button v-for="station in meta.stations" :key="station.slug" type="button" class="trn-chip" :class="{ 'is-on': editing.station_slugs.includes(station.slug) }" @click="toggleStation(editing.station_slugs, station.slug)">{{ station.title }}</button>
          </div>
          <button type="button" class="trn-btn is-sm" :disabled="saving" @click="saveMeta">{{ saving ? '保存中…' : '保存资料' }}</button>
        </div>

        <div class="trn-lib-subhead"><b>版本</b><span class="trn-faint">换文件不新建视频</span></div>
        <div class="trn-stack">
          <div v-for="version in selected.versions" :key="version.id" class="trn-version-row">
            <div>
              <b>v{{ version.version_no }} · {{ formatClock((version.duration_ms || 0)) }}</b>
              <span class="trn-faint">{{ versionStatusLabel(version.status) }} · {{ formatBytes(version.size_bytes || 0) }} · {{ formatDateTime(version.created_at).slice(0, 10) }}</span>
            </div>
            <div class="trn-row">
              <button v-if="version.status === 'ready'" type="button" class="trn-btn is-sm" @click="previewVersion(version)">预览</button>
              <button v-if="version.status === 'ready' && Number(version.id) !== Number(selected.current_version_id)" type="button" class="trn-btn is-sm" @click="versionAction(version, 'promote')">设为当前</button>
              <button v-if="version.status === 'failed'" type="button" class="trn-btn is-sm" @click="versionAction(version, 'retry')">重试</button>
              <button v-if="Number(version.id) !== Number(selected.current_version_id)" type="button" class="trn-btn is-sm" @click="versionAction(version, 'delete')">删文件</button>
            </div>
          </div>
          <button type="button" class="trn-btn is-primary is-block" :disabled="versionBusy === selected.id" @click="pickVersionFile(selected.id)">{{ versionBusy === selected.id ? '上传中…' : '换文件（新建版本）' }}</button>
          <input ref="versionInput" class="trn-hidden-file" type="file" accept="video/*" @change="onVersionFile" />
        </div>

        <div class="trn-lib-subhead"><b>整条</b></div>
        <button type="button" class="trn-btn is-block" @click="toggleArchive(selected)">{{ selected.status === 'archived' ? '恢复上架' : '下架整条' }}</button>
        <p class="trn-lib-note">下架后员工端看不到，课程里的旧章节仍可看；观看历史保留。</p>
      </aside>
    </div>
  </div>
</template>

<style scoped>
.trn-upload-form { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-top: 8px; }
.trn-upload-form .trn-input { width: 160px; min-height: 44px; font-size: var(--fs-12); }
.trn-toolbar .trn-toolbar-filter { width: auto; min-width: 130px; }
.trn-hidden-file { display: none; }
.trn-chips { display: flex; flex-wrap: wrap; gap: 5px; }
.trn-version-row { display: flex; justify-content: space-between; gap: 8px; border: 1px solid var(--line); border-radius: 9px; padding: 8px; }
.trn-version-row b { display: block; font-size: var(--fs-12); }
.trn-version-row .trn-faint { display: block; font-size: var(--fs-12); margin-top: 2px; }
.trn-version-row > .trn-row { justify-content: flex-end; flex-wrap: wrap; }
.is-block { width: 100%; }
.trn-lib-detail .trn-table-wrap { overflow: visible; }
@media (max-width: 720px) { .trn-upload-strip { align-items: flex-start; } .trn-upload-main { width: 100%; } .trn-upload-form .trn-input { width: 100%; } }
</style>
