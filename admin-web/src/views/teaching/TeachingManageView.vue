<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { RouterLink } from 'vue-router'
import { api } from '../../api/client'
import LuyunCheckbox from '../../components/ui/LuyunCheckbox.vue'
import { useScopedStylesheet } from '../../composables/useScopedStylesheet'
import {
  formatBytes,
  formatClock,
  formatDateTime,
  progressLevel,
  versionStatusLabel,
} from '../../utils/teachingFormat'
import { TEACHING_HOME_PATH, TEACHING_STATS_PATH, teachingDetailPath } from '../../utils/teachingPaths'

useScopedStylesheet('/teaching.css')

const LIB_REFRESH_MS = 6000
const EXPORT_POLL_MS = 1500
const UPLOAD_TIMEOUT_MS = 6 * 60 * 60 * 1000

const library = ref(null)
const videos = ref([])
const meta = ref({ dishes: [], tags: [], stations: [] })
const loading = ref(true)
const error = ref('')
const notice = ref('')
const includeArchived = ref(true)

const form = reactive({ dish_name: '', title: '', summary: '', station_slugs: [], tags: '' })
const files = ref([])
const uploading = ref(false)
const uploadPercent = ref(0)
const uploadMessage = ref('')

const editingId = ref(0)
const draft = reactive({ dish_name: '', title: '', summary: '', station_slugs: [], tags: '' })
const savingMeta = ref(false)

const versionTargetId = ref(0)
const versionInput = ref(null)
const versionUploadingId = ref(0)
const versionPercent = ref(0)
const expandedId = ref(0)

// 导出视频库的作业状态：{ job_id, state: running|done|failed, done, total, count, skipped, bytes }
const exporting = ref(null)
const exportMessage = ref('')
let exportJobId = ''

let refreshTimer = null
let exportTimer = null

const queue = computed(() => library.value?.queue || {})
const busy = computed(() => {
  if (queue.value.running || queue.value.queued) return true
  return videos.value.some((row) => (row.versions || []).some((v) => v.status === 'transcoding' || v.status === 'uploading'))
})

const stationTitle = computed(() => {
  const map = {}
  for (const row of meta.value.stations || []) map[row.slug] = row.title
  return map
})

function parseTags(text) {
  return Array.from(
    new Set(
      String(text || '')
        .split(/[,，、;；\s]+/)
        .map((word) => word.trim())
        .filter(Boolean),
    ),
  ).slice(0, 12)
}

function toggleStation(list, slug) {
  const index = list.indexOf(slug)
  if (index >= 0) list.splice(index, 1)
  else list.push(slug)
}

async function loadMeta() {
  try {
    meta.value = await api.get('/api/teaching/admin/meta')
  } catch (_err) {
    // 元数据拿不到不挡列表，只是筛选项为空。
  }
}

async function loadVideos() {
  try {
    const rows = await api.get('/api/teaching/admin/videos', {
      include_archived: includeArchived.value ? 1 : undefined,
    })
    videos.value = rows.items || []
    error.value = ''
  } catch (err) {
    error.value = err.message || '视频列表加载失败'
  } finally {
    loading.value = false
  }
}

async function loadLibrary() {
  try {
    library.value = await api.get('/api/teaching/admin/library')
  } catch (_err) {
    // 库信息是辅助面板，拿不到不影响上传与列表。
  }
}

async function refreshAll() {
  await Promise.all([loadVideos(), loadLibrary()])
}

function pickFiles(event) {
  files.value = Array.from(event.target.files || [])
  uploadMessage.value = ''
}

async function submitUpload() {
  if (!files.value.length) {
    uploadMessage.value = '先选一个（或几个）视频文件'
    return
  }
  if (!form.dish_name.trim()) {
    uploadMessage.value = '菜名要填 —— 列表是按菜品分组的'
    return
  }
  uploading.value = true
  uploadPercent.value = 0
  uploadMessage.value = ''
  const fd = new FormData()
  for (const file of files.value) fd.append(files.value.length > 1 ? 'files' : 'file', file)
  fd.append('dish_name', form.dish_name.trim())
  fd.append('title', form.title.trim())
  fd.append('summary', form.summary.trim())
  fd.append('station_slugs', form.station_slugs.join(','))
  fd.append('tags', parseTags(form.tags).join(','))
  const path = files.value.length > 1 ? '/api/teaching/admin/videos/batch' : '/api/teaching/admin/videos/upload'
  try {
    const result = await api.upload(
      path,
      fd,
      (percent) => (uploadPercent.value = percent),
      { timeoutMs: UPLOAD_TIMEOUT_MS },
    )
    if (files.value.length > 1) {
      const created = (result.created || []).filter((row) => !row.error).length
      const failed = (result.created || []).filter((row) => row.error)
      uploadMessage.value = `已排入 ${created} 条转码` + (failed.length ? `，${failed.length} 条失败：${failed[0].error}` : '')
    } else {
      uploadMessage.value = '已上传，正在转码；转完列表里会变成「可播放」'
    }
    files.value = []
    form.title = ''
    await refreshAll()
  } catch (err) {
    uploadMessage.value = err.message || '上传失败'
  } finally {
    uploading.value = false
  }
}

function startEdit(video) {
  editingId.value = video.id
  draft.dish_name = video.dish_name || ''
  draft.title = video.title || ''
  draft.summary = video.summary || ''
  draft.station_slugs = [...(video.station_slugs || [])]
  draft.tags = (video.tags || []).join('、')
}

async function saveMeta() {
  if (!editingId.value) return
  if (!draft.title.trim()) {
    error.value = '标题不能空'
    return
  }
  savingMeta.value = true
  try {
    await api.patch(`/api/teaching/admin/videos/${editingId.value}`, {
      dish_name: draft.dish_name.trim(),
      title: draft.title.trim(),
      summary: draft.summary.trim(),
      station_slugs: draft.station_slugs,
      tags: parseTags(draft.tags),
    })
    editingId.value = 0
    notice.value = '已保存'
    await refreshAll()
  } catch (err) {
    error.value = err.message || '保存失败'
  } finally {
    savingMeta.value = false
  }
}

async function archive(video, restore = false) {
  const action = restore ? '恢复上架' : '下架'
  if (!restore && !window.confirm(`把「${video.title}」${action}？下架后员工看不到，历史观看数据保留。`)) return
  try {
    await api.post(`/api/teaching/admin/videos/${video.id}/${restore ? 'restore' : 'archive'}`)
    notice.value = `已${action}`
    await refreshAll()
  } catch (err) {
    error.value = err.message || `${action}失败`
  }
}

function pickVersionFile(videoId) {
  versionTargetId.value = videoId
  versionInput.value?.click()
}

async function onVersionFile(event) {
  const file = (event.target.files || [])[0]
  event.target.value = ''
  const videoId = versionTargetId.value
  if (!file || !videoId) return
  versionUploadingId.value = videoId
  versionPercent.value = 0
  const fd = new FormData()
  fd.append('file', file)
  try {
    await api.upload(
      `/api/teaching/admin/videos/${videoId}/versions`,
      fd,
      (percent) => (versionPercent.value = percent),
      { timeoutMs: UPLOAD_TIMEOUT_MS },
    )
    notice.value = '新版本已上传，转码完成后会自动切成当前版本'
    await refreshAll()
  } catch (err) {
    error.value = err.message || '新版本上传失败'
  } finally {
    versionUploadingId.value = 0
  }
}

async function retryVersion(version) {
  try {
    await api.post(`/api/teaching/admin/versions/${version.id}/retry`)
    notice.value = `第 ${version.version_no} 版已重新排队转码`
    await refreshAll()
  } catch (err) {
    error.value = err.message || '重试失败'
  }
}

async function promoteVersion(video, version) {
  if (!window.confirm(`把第 ${version.version_no} 版切成当前版本？员工之后看的是它。`)) return
  try {
    await api.post(`/api/teaching/admin/versions/${version.id}/promote`)
    notice.value = `第 ${version.version_no} 版已成为当前版本`
    await refreshAll()
  } catch (err) {
    error.value = err.message || '切换失败'
  }
}

async function removeVersionFile(version) {
  if (!window.confirm(`删掉第 ${version.version_no} 版的文件？版本记录会留着（观看历史还要它对时长）。`)) return
  try {
    await api.delete(`/api/teaching/admin/versions/${version.id}/file`)
    notice.value = `第 ${version.version_no} 版文件已删除`
    await refreshAll()
  } catch (err) {
    error.value = err.message || '删除失败'
  }
}

// 导出视频库（spec §9）：冷备包默认不带视频，搬走只走这条 tar。打包是服务端
// 边读边写的，几 GB 也要几十秒，所以先起作业再轮询；下载交给浏览器原生流式
// （downloadUrl），不用 api.download —— 那会把整个 tar 读成 blob 再落盘一遍。
function stopExportPoll() {
  if (exportTimer) {
    clearTimeout(exportTimer)
    exportTimer = null
  }
}

function pollExport() {
  stopExportPoll()
  exportTimer = setTimeout(async () => {
    const jobId = exportJobId
    if (!jobId) return
    try {
      const job = await api.get(`/api/teaching/admin/export/${jobId}`)
      if (exportJobId !== jobId) return
      exporting.value = job
      if (job.state === 'running') {
        pollExport()
        return
      }
      if (job.state === 'done') {
        api.downloadUrl(`/api/teaching/admin/export/${jobId}/download`)
        exportMessage.value = `已打包 ${job.count || 0} 个成品（${formatBytes(job.bytes || 0)}${
          job.skipped ? `，${job.skipped} 个文件不在服务器上被跳过` : ''
        }），浏览器正在下载。`
      } else {
        exportMessage.value = job.error || '导出失败'
      }
    } catch (err) {
      exportMessage.value = err.message || '导出状态读取失败'
    }
  }, EXPORT_POLL_MS)
}

async function startExport() {
  if (exporting.value && exporting.value.state === 'running') return
  exportMessage.value = ''
  try {
    const started = await api.post('/api/teaching/admin/export')
    exportJobId = started.job_id
    exporting.value = { ...started, done: 0, total: 0 }
    pollExport()
  } catch (err) {
    exportMessage.value = err.message || '导出没能启动'
  }
}

onMounted(async () => {
  document.title = '视频管理 · 厨务管家'
  await Promise.all([loadMeta(), refreshAll()])
  refreshTimer = setInterval(() => {
    if (busy.value) refreshAll()
  }, LIB_REFRESH_MS)
})

onBeforeUnmount(() => {
  clearInterval(refreshTimer)
  stopExportPoll()
})
</script>

<template>
  <div class="tch-page">
    <header class="tch-head">
      <div class="tch-head-main">
        <p class="tch-kicker">后勤 · 菜品教学</p>
        <h1 class="tch-title">视频管理</h1>
        <p class="tch-lead">上传后服务端转成 720p 再发出去；原片留 7 天自动清理。整条只能下架，不能删——历史观看数据要留住。</p>
      </div>
      <div class="tch-head-actions">
        <RouterLink class="tch-btn is-sm" :to="TEACHING_HOME_PATH">去列表</RouterLink>
        <RouterLink class="tch-btn is-sm" :to="TEACHING_STATS_PATH">观看数据</RouterLink>
      </div>
    </header>

    <p v-if="error" class="tch-error">{{ error }}</p>
    <p v-if="notice" class="tch-ok">{{ notice }}</p>
    <p v-if="library && !library.ffmpeg" class="tch-error">
      服务器上找不到 ffmpeg/ffprobe：现有视频能看，但上传会失败（装好 ffmpeg 再重启服务）。
    </p>

    <section v-if="library" class="tch-panel">
      <h2 class="tch-panel-title">视频库</h2>
      <div class="tch-lib">
        <div class="tch-lib-item"><b>{{ library.videos }}</b><span>条视频</span></div>
        <div class="tch-lib-item"><b>{{ library.ready_versions }}</b><span>个可播版本</span></div>
        <div class="tch-lib-item"><b>{{ formatBytes(library.ready_bytes) }}</b><span>成品占用</span></div>
        <div class="tch-lib-item"><b>{{ formatBytes(library.transcoding_bytes) }}</b><span>原片待清</span></div>
        <div class="tch-lib-item"><b>{{ formatBytes(library.disk_free_bytes) }}</b><span>磁盘剩余</span></div>
        <div class="tch-lib-item">
          <b>{{ queue.running ? `第 ${queue.current || '—'} 个` : '空闲' }}</b>
          <span>转码队列 · 排队 {{ queue.queued || 0 }}</span>
        </div>
      </div>
      <div class="tch-lib-actions">
        <button
          type="button"
          class="tch-btn is-sm"
          :disabled="exporting && exporting.state === 'running'"
          @click="startExport"
        >
          {{ exporting && exporting.state === 'running' ? '正在打包…' : '导出视频库' }}
        </button>
        <span class="tch-field-hint">
          视频不进冷备包（太大）；导出是把所有可播版本打成一个 tar，边读边写，另存到外置盘。
        </span>
      </div>
      <p v-if="exporting && exporting.state === 'running'" class="tch-field-hint">
        已打包 {{ exporting.done || 0 }} / {{ exporting.total || '…' }} 个文件，打包完浏览器会自动下载。
      </p>
      <p v-if="exportMessage" class="tch-field-hint">{{ exportMessage }}</p>
      <p class="tch-field-hint">存放位置：{{ library.root }}</p>
      <p v-if="queue.last_error" class="tch-error">上次转码错误：{{ queue.last_error }}</p>
    </section>

    <section class="tch-panel">
      <h2 class="tch-panel-title">上传新视频</h2>
      <div class="tch-form-grid">
        <div class="tch-field">
          <label for="tch-dish">菜名（列表按它分组）</label>
          <input id="tch-dish" v-model="form.dish_name" class="tch-input" list="tch-dish-options" placeholder="如 宫保鸡丁" />
          <datalist id="tch-dish-options">
            <option v-for="name in meta.dishes" :key="name" :value="name"></option>
          </datalist>
        </div>
        <div class="tch-field">
          <label for="tch-title">标题（批量上传时用文件名）</label>
          <input id="tch-title" v-model="form.title" class="tch-input" placeholder="如 宫保鸡丁·过油版" />
        </div>
        <div class="tch-field">
          <label for="tch-tags">分类标签（逗号分隔，最多 12 个）</label>
          <input id="tch-tags" v-model="form.tags" class="tch-input" placeholder="如 热菜、川菜" />
        </div>
        <div class="tch-field">
          <label for="tch-files">视频文件（可多选，逐个排队转码）</label>
          <input id="tch-files" type="file" class="tch-file-hidden" accept="video/*,.mov,.mp4,.m4v,.webm,.mkv,.avi,.mpg,.mpeg,.3gp" multiple @change="pickFiles" />
          <label for="tch-files" class="tch-btn is-sm tch-file-pick">选择视频…</label>
          <span class="tch-field-hint">不设大小上限，但会把服务器磁盘占满——剩余空间不够会直接拒绝。</span>
        </div>
        <div class="tch-field is-span">
          <label for="tch-summary">说明（可选）</label>
          <textarea id="tch-summary" v-model="form.summary" class="tch-textarea" placeholder="要点、注意事项…"></textarea>
        </div>
        <div class="tch-field is-span">
          <span class="tch-field-hint">岗位标签（只做筛选与统计，不是权限）</span>
          <div class="tch-chiprow">
            <button
              v-for="row in meta.stations"
              :key="row.slug"
              type="button"
              class="tch-chip"
              :class="{ 'is-on': form.station_slugs.includes(row.slug) }"
              @click="toggleStation(form.station_slugs, row.slug)"
            >
              {{ row.title }}
            </button>
          </div>
        </div>
      </div>

      <div v-if="uploading" class="tch-upload-progress" aria-label="上传进度">
        <i :class="`tch-lvl-${progressLevel(uploadPercent / 100)}`"></i>
      </div>
      <p v-if="uploading" class="tch-field-hint">正在上传 {{ uploadPercent }}%（转码在后台排队）</p>
      <p v-if="uploadMessage" class="tch-note">{{ uploadMessage }}</p>

      <div class="tch-controls">
        <button class="tch-btn is-primary" type="button" :disabled="uploading || !files.length" @click="submitUpload">
          {{ uploading ? '上传中…' : files.length > 1 ? `上传 ${files.length} 个文件` : '上传并转码' }}
        </button>
        <span v-if="files.length" class="tch-field-hint">已选：{{ files.map((f) => f.name).join('、') }}</span>
      </div>
    </section>

    <section class="tch-panel">
      <h2 class="tch-panel-title">全部视频（{{ videos.length }}）</h2>
      <label class="tch-field-hint tch-field-inline">
        <LuyunCheckbox v-model="includeArchived" @update:model-value="refreshAll" />
        包含已下架
      </label>

      <div v-if="loading" class="tch-empty">正在加载…</div>
      <div v-else-if="!videos.length" class="tch-empty">还没有视频，上面传第一条。</div>

      <div v-else class="tch-table-wrap">
        <table class="tch-table">
          <thead>
            <tr>
              <th>视频</th>
              <th>岗位 / 分类</th>
              <th>当前版本</th>
              <th class="is-num">时长</th>
              <th class="is-num">大小</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            <template v-for="video in videos" :key="video.id">
              <tr>
                <td data-label="视频" class="is-strong">
                  {{ video.title }}
                  <div class="tch-field-hint">{{ video.dish_name || '未填菜名' }}</div>
                  <span v-if="video.status === 'archived'" class="tch-badge is-muted">已下架</span>
                </td>
                <td data-label="岗位 / 分类">
                  <span v-for="slug in video.station_slugs || []" :key="slug" class="tch-tag">{{ stationTitle[slug] || slug }}</span>
                  <span v-for="tag in video.tags || []" :key="tag" class="tch-tag">{{ tag }}</span>
                </td>
                <td data-label="当前版本">
                  <template v-if="video.version">
                    第 {{ video.version.version_no }} 版 ·
                    <span :class="video.version.status === 'ready' ? 'tch-ok' : 'tch-badge is-muted'">
                      {{ versionStatusLabel(video.version.status) }}
                      <template v-if="video.version.status === 'transcoding'"> {{ video.version.progress }}%</template>
                    </span>
                  </template>
                  <span v-else class="tch-field-hint">—</span>
                </td>
                <td data-label="时长" class="is-num">{{ video.version?.duration_ms ? formatClock(video.version.duration_ms) : '—' }}</td>
                <td data-label="大小" class="is-num">{{ video.version?.size_bytes ? formatBytes(video.version.size_bytes) : '—' }}</td>
                <td data-label="操作">
                  <div class="tch-version-actions">
                    <RouterLink
                      v-if="video.version?.status === 'ready'"
                      class="tch-btn is-sm"
                      :to="teachingDetailPath(video.id, video.version.id)"
                    >
                      预览
                    </RouterLink>
                    <button class="tch-btn is-sm" type="button" @click="startEdit(video)">改资料</button>
                    <button
                      class="tch-btn is-sm"
                      type="button"
                      :disabled="versionUploadingId === video.id"
                      @click="pickVersionFile(video.id)"
                    >
                      {{ versionUploadingId === video.id ? `上传 ${versionPercent}%` : '换版本' }}
                    </button>
                    <button class="tch-btn is-sm" type="button" @click="expandedId = expandedId === video.id ? 0 : video.id">
                      {{ expandedId === video.id ? '收起版本' : `版本 (${(video.versions || []).length})` }}
                    </button>
                    <button
                      class="tch-btn is-sm"
                      :class="{ 'is-danger': video.status !== 'archived' }"
                      type="button"
                      @click="archive(video, video.status === 'archived')"
                    >
                      {{ video.status === 'archived' ? '恢复上架' : '下架' }}
                    </button>
                  </div>
                </td>
              </tr>

              <tr v-if="editingId === video.id">
                <td colspan="6" data-label="改资料">
                  <div class="tch-form-grid">
                    <div class="tch-field">
                      <label>菜名</label>
                      <input v-model="draft.dish_name" class="tch-input" />
                    </div>
                    <div class="tch-field">
                      <label>标题</label>
                      <input v-model="draft.title" class="tch-input" />
                    </div>
                    <div class="tch-field">
                      <label>分类标签</label>
                      <input v-model="draft.tags" class="tch-input" placeholder="逗号分隔" />
                    </div>
                    <div class="tch-field is-span">
                      <label>说明</label>
                      <textarea v-model="draft.summary" class="tch-textarea"></textarea>
                    </div>
                    <div class="tch-field is-span">
                      <label>岗位</label>
                      <div class="tch-chiprow">
                        <button
                          v-for="row in meta.stations"
                          :key="row.slug"
                          type="button"
                          class="tch-chip"
                          :class="{ 'is-on': draft.station_slugs.includes(row.slug) }"
                          @click="toggleStation(draft.station_slugs, row.slug)"
                        >
                          {{ row.title }}
                        </button>
                      </div>
                    </div>
                  </div>
                  <div class="tch-controls">
                    <button class="tch-btn is-primary is-sm" type="button" :disabled="savingMeta" @click="saveMeta">保存</button>
                    <button class="tch-btn is-sm" type="button" @click="editingId = 0">取消</button>
                  </div>
                </td>
              </tr>

              <tr v-if="expandedId === video.id">
                <td colspan="6" data-label="版本">
                  <div class="tch-row-versions">
                    <div
                      v-for="version in video.versions || []"
                      :key="version.id"
                      class="tch-version"
                      :class="{ 'is-current': version.id === video.current_version_id }"
                    >
                      <span class="tch-version-name">第 {{ version.version_no }} 版</span>
                      <span class="tch-badge" :class="version.status === 'ready' ? 'is-learned' : version.status === 'failed' ? 'is-danger' : 'is-muted'">
                        {{ versionStatusLabel(version.status) }}
                        <template v-if="version.status === 'transcoding'"> {{ version.progress }}%</template>
                      </span>
                      <span v-if="version.duration_ms">{{ formatClock(version.duration_ms) }}</span>
                      <span v-if="version.size_bytes">{{ formatBytes(version.size_bytes) }}</span>
                      <span class="tch-field-hint">{{ formatDateTime(version.created_at, { withYear: true }) }}</span>
                      <span v-if="version.id === video.current_version_id" class="tch-ok">当前</span>
                      <span v-if="version.error" class="tch-error">{{ version.error }}</span>
                      <span class="tch-version-actions">
                        <RouterLink
                          v-if="version.status === 'ready'"
                          class="tch-btn is-sm is-ghost"
                          :to="teachingDetailPath(video.id, version.id)"
                        >
                          看
                        </RouterLink>
                        <button
                          v-if="version.status === 'failed'"
                          class="tch-btn is-sm"
                          type="button"
                          @click="retryVersion(version)"
                        >
                          重试
                        </button>
                        <button
                          v-if="version.status === 'ready' && version.id !== video.current_version_id"
                          class="tch-btn is-sm"
                          type="button"
                          @click="promoteVersion(video, version)"
                        >
                          设为当前
                        </button>
                        <button
                          v-if="version.id !== video.current_version_id && version.status !== 'file_removed'"
                          class="tch-btn is-sm is-danger"
                          type="button"
                          @click="removeVersionFile(version)"
                        >
                          删文件
                        </button>
                      </span>
                    </div>
                  </div>
                </td>
              </tr>
            </template>
          </tbody>
        </table>
      </div>
    </section>

    <input ref="versionInput" type="file" accept="video/*" hidden @change="onVersionFile" />
  </div>
</template>
