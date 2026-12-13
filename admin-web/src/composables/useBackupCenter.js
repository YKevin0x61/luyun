import { computed, reactive, ref } from 'vue'
import { api } from '../api/client'
import { logoutAdminSession } from '../utils/adminLogout'
import {
  createProgressController,
  createProgressState,
  exportStageIndeterminate,
  exportStageLabel,
  exportStagePercent,
  formatBytes,
  formatTs,
  progressLabel,
} from '../utils/backupProgress'
import {
  CONTENT_APP_PG,
  CONTENT_LABELS,
  CONTENT_OTHER_PHOTOS,
  CONTENT_STANDARD_PHOTOS,
  CONTENT_WASTAGE_PHOTOS,
  PHOTO_CONTENTS,
  backupPointRow,
  backupPointsEmptyHint,
  cleanupDeleteSummary,
} from '../utils/backupPoints'

// 与后端 credentials_store.BACKUP_PASSPHRASE_MIN_LENGTH 保持一致：口令太短时，
// 一份含整库与凭据的离线包被离线爆破的成本太低，200k 轮 PBKDF2 也救不回来。
const BACKUP_PASSPHRASE_MIN_LENGTH = 12

/**
 * 从备份点里取回滚要用的快照时间戳。
 *
 * 后端 `list_snapshots()` 给的是 `detail.ts`（就是快照目录名，回滚接口的路径参数），
 * 备份点 id 则是 `snapshot:<ts>`。两个都要认：调用方可能传整个备份点（有 detail），
 * 也可能只传一个时间戳字符串。**取不到时返回空串而不是 undefined** —— 调用方据此
 * 拒绝继续，而不是把 undefined 拼进确认文案里当成一份真实的快照名。
 *
 * 校验形状（`YYYYMMDD_HHMMSS`，与后端 `_SNAPSHOT_TS_RE` 同一口径）：拼进 URL 前先挡住
 * 明显不是时间戳的值比事后吃 404 强，也让"取到了个东西"和"取到了正确的快照"区分开。
 */
const SNAPSHOT_TS_RE = /^\d{8}_\d{6}$/

export function resolveSnapshotTs(point) {
  const candidates = [
    point?.detail?.ts,
    point?.ts,
    String(point?.id || '').replace(/^snapshot:/, ''),
  ]
  for (const candidate of candidates) {
    const ts = String(candidate ?? '').trim()
    if (SNAPSHOT_TS_RE.test(ts)) return ts
  }
  return ''
}

/**
 * Setup page — 备份中心：备份健康 / 备份点列表 / 导出备份 / 恢复 / 保留与清理。
 *
 * 恢复动作一律走本 composable 内的两步确认（不使用浏览器原生 confirm）：
 * 先 requestConfirm 展示将要发生什么与风险勾选项，再由页面上的确认按钮调用
 * onConfirmClick；覆盖导入、数据回滚、清理与保存保留配置都复用这一条通道。
 *
 * `router` 由页面传进来（`views/SetupView.vue` 的 `useRouter()`）：还原了业务库之后
 * 会话在服务端就没了，离开这一页要走 `utils/adminLogout.js` 那一处唯一实现
 * （客户端路由 + 带原目标），composable 自己不引 router 单例。
 *
 * @param {{ showAlert: Function, clearAlert: Function, router: object, onAfterRollback?: () => Promise<void> }} opts
 */
export function useBackupCenter({ showAlert, clearAlert, router, onAfterRollback }) {
  // ==================== 导出备份 ====================
  /** 后端数据库形态（"sqlite" | "postgres"）与「业务数据能否打进导出包」的能力位。 */
  const dbBackend = ref('')
  /**
   * 初始与未知（老后端没有该字段、请求失败）时都按 true 处理：只有后端明确说
   * 不支持，才关掉业务数据，避免误伤 SQLite 门店的既有行为。
   */
  const exportAppDbSupported = ref(true)
  /**
   * 业务数据的打包形态：'sqlite'（app.db 文件，可合并导入）或 'pgdump'
   * （PostgreSQL 整库快照，只能整库覆盖）。未知时按 sqlite 处理。
   */
  const appDbExportFormat = ref('sqlite')
  const exportForm = reactive({
    passphrase: '',
    passphrase2: '',
    include_runtime: false,
    include_app_db: true,
    include_standard_photos: true,
    include_other_photos: true,
    include_wastage_photos: true,
    include_scraper_state: true,
    // 整库导出会把管理员密码哈希 / 会话标识一起搬走：必须显式勾选确认。
    acknowledge_auth_columns: false,
  })
  const exporting = ref(false)
  const exportBtnLabel = computed(() => (exporting.value ? '导出中…' : '生成并下载备份'))
  /**
   * 导出任务状态（服务端后台打包）。导出改任务式的原因：100 MB 级的库要跑
   * pg_dump + 归档 + 加密，同步请求期间界面上什么都没有，用户只会以为按钮没反应。
   */
  const exportJob = ref(null)
  /** 当前运行中的导出任务 id；取消按钮与超时提示都靠它。 */
  const activeExportJobId = ref(null)
  const exportCancelRequested = ref(false)
  const canCancelExport = computed(
    () => exporting.value && !!activeExportJobId.value && !exportCancelRequested.value,
  )
  const exportStageText = computed(() =>
    exportStageLabel(
      exportJob.value?.stage || '',
      exportJob.value?.done || 0,
      exportJob.value?.total || 0,
      exportJob.value?.unit || 'count',
    ),
  )
  const exportPercent = computed(() =>
    exportStagePercent(
      exportJob.value?.stage || '',
      exportJob.value?.done || 0,
      exportJob.value?.total || 0,
      exportJob.value?.unit || 'count',
    ),
  )
  const exportIndeterminate = computed(() =>
    exportStageIndeterminate(
      exportJob.value?.stage || '',
      exportJob.value?.total || 0,
      exportJob.value?.unit || 'count',
    ),
  )
  /** 业务数据（整库快照，含配方表）是唯一的大负载来源。 */
  const exportHasLargePayload = computed(
    () => exportAppDbSupported.value && exportForm.include_app_db,
  )
  /** 勾了业务数据才需要确认认证列；取消业务数据时确认项随之消失。 */
  const exportAuthAckRequired = computed(
    () => exportAppDbSupported.value && exportForm.include_app_db,
  )
  const exportAuthAckMissing = computed(
    () => exportAuthAckRequired.value && !exportForm.acknowledge_auth_columns,
  )

  /** PG 门店不允许把业务数据打进导出包：每次拿到能力位后都强制关掉该项。 */
  function applyExportAppDbCapability() {
    if (!exportAppDbSupported.value) exportForm.include_app_db = false
  }

  /** 轮询间隔与上限：导出是分钟级的活，但也不能无限等下去。 */
  const EXPORT_POLL_INTERVAL_MS = 700
  const EXPORT_JOB_TIMEOUT_MS = 30 * 60 * 1000

  /** 轮询导出任务直到 done / failed；间隔可注入，测试里传 0 免等。 */
  async function waitForExportJob(jobId, intervalMs = EXPORT_POLL_INTERVAL_MS) {
    const deadline = Date.now() + EXPORT_JOB_TIMEOUT_MS
    for (;;) {
      // 用户点过「取消导出」：立即结束轮询，不再等后端下一次状态
      if (exportCancelRequested.value) throw new Error('导出已取消')
      const state = await api.get(`/api/backup/export/jobs/${jobId}`, null, null, 'no-store')
      exportJob.value = state
      if (state?.state === 'failed') throw new Error(state.error || '导出失败')
      if (state?.state === 'done') return state
      if (Date.now() > deadline) {
        throw new Error('导出超时，请稍后到备份点列表确认是否已生成')
      }
      if (intervalMs > 0) {
        await new Promise((resolve) => {
          setTimeout(resolve, intervalMs)
        })
      }
    }
  }

  async function onExportBackup() {
    clearAlert()
    if (exportForm.passphrase.length < BACKUP_PASSPHRASE_MIN_LENGTH) {
      showAlert('error', `导出口令至少 ${BACKUP_PASSPHRASE_MIN_LENGTH} 位`)
      return
    }
    if (exportForm.passphrase !== exportForm.passphrase2) {
      showAlert('error', '两次输入的口令不一致')
      return
    }
    if (exportAuthAckMissing.value) {
      showAlert('error', '请先勾选确认：整库导出包含管理员密码哈希与会话标识')
      return
    }
    exporting.value = true
    exportCancelRequested.value = false
    activeExportJobId.value = null
    exportJob.value = { state: 'running', stage: 'collecting', done: 0, total: 0 }
    try {
      // 兜底：表单被改回 true 也不允许在 PG 下带 include_app_db: true。
      const includeAppDb = exportAppDbSupported.value && exportForm.include_app_db
      if (!exportAppDbSupported.value) exportForm.include_app_db = false
      const started = await api.post('/api/backup/export/jobs', {
        passphrase: exportForm.passphrase,
        include_runtime: exportForm.include_runtime,
        include_app_db: includeAppDb,
        include_standard_photos: exportForm.include_standard_photos,
        include_other_photos: exportForm.include_other_photos,
        include_wastage_photos: exportForm.include_wastage_photos,
        include_scraper_state: exportForm.include_scraper_state,
        acknowledge_auth_columns: exportAuthAckRequired.value
          && exportForm.acknowledge_auth_columns,
      })
      const jobId = started?.job_id
      if (!jobId) throw new Error('导出任务创建失败')
      activeExportJobId.value = jobId
      // 打包在服务端后台跑：这里按 stage/done/total 把进度显示出来，打完才下载。
      const state = await waitForExportJob(jobId)
      // 原生下载：整包交给浏览器流式落盘（下载进度由浏览器自己的下载列表给，
      // 页面里不再假装一条"下载进度条"）
      api.downloadUrl(
        `/api/backup/export/jobs/${jobId}/download`,
        state?.name || 'luyun_backup.luyunbak',
      )
      showAlert(
        'success',
        '已开始下载加密导出备份（进度见浏览器下载列表）；口令遗失将无法解密恢复，请牢记',
      )
      exportForm.passphrase = ''
      exportForm.passphrase2 = ''
      // 导出同时在本机登记一条导出备份点，列表与健康结论都需要刷新。
      await Promise.all([loadPoints(), loadHealth()])
    } catch (err) {
      if (err?.message === '导出已取消') {
        showAlert('info', '已取消导出；后台打包会在当前步骤结束后停止')
      } else {
        showAlert('error', '导出失败：' + err.message)
      }
    } finally {
      exporting.value = false
      exportJob.value = null
      activeExportJobId.value = null
      exportCancelRequested.value = false
    }
  }

  /** 取消运行中的导出任务；后端已结束（404）时静默，让轮询自己收尾。 */
  async function cancelExport() {
    const jobId = activeExportJobId.value
    if (!jobId || exportCancelRequested.value) return
    try {
      await api.post(`/api/backup/export/jobs/${jobId}/cancel`, {})
      exportCancelRequested.value = true
    } catch (err) {
      if (!String(err?.message || '').includes('不存在或已过期')) {
        showAlert('error', '取消导出失败：' + err.message)
      }
    }
  }

  // ==================== 两步确认 ====================
  const confirmState = reactive({
    open: false,
    title: '',
    message: '',
    details: [],
    danger: false,
    confirmLabel: '确认',
    checkboxes: [],
    onConfirm: null,
  })
  const confirmChecked = reactive({})

  function requestConfirm(opts = {}, onConfirm = null) {
    confirmState.open = true
    confirmState.title = opts.title || '请确认'
    confirmState.message = opts.message || ''
    confirmState.details = Array.isArray(opts.details) ? opts.details : []
    confirmState.danger = !!opts.danger
    confirmState.confirmLabel = opts.confirmLabel || '确认'
    confirmState.checkboxes = (opts.checkboxes || []).map((box) => ({
      key: String(box.key),
      label: box.label || '',
      required: box.required !== false,
    }))
    confirmState.onConfirm = typeof onConfirm === 'function' ? onConfirm : null
    for (const key of Object.keys(confirmChecked)) delete confirmChecked[key]
    for (const box of confirmState.checkboxes) confirmChecked[box.key] = false
  }

  function closeConfirm() {
    confirmState.open = false
    confirmState.onConfirm = null
    confirmState.checkboxes = []
    confirmState.details = []
  }

  const confirmReady = computed(() =>
    confirmState.checkboxes.every((box) => !box.required || !!confirmChecked[box.key]),
  )

  async function onConfirmClick() {
    if (!confirmReady.value) return
    const action = confirmState.onConfirm
    closeConfirm()
    if (action) await action()
  }

  // ==================== 备份健康 ====================
  const health = ref(null)
  const healthLoading = ref(false)
  const healthError = ref('')

  function applyHealth(next) {
    if (next) health.value = next
  }

  async function loadHealth() {
    healthLoading.value = true
    healthError.value = ''
    try {
      const data = await api.get('/api/backup/health', null, null, 'no-store')
      applyHealth(data?.health)
    } catch (err) {
      healthError.value = err.message || '加载失败'
      health.value = null
    } finally {
      healthLoading.value = false
    }
  }

  async function refreshHealth() {
    healthLoading.value = true
    healthError.value = ''
    try {
      const data = await api.post('/api/backup/health/refresh', {})
      applyHealth(data?.health)
    } catch (err) {
      healthError.value = err.message || '重跑备份健康失败'
      showAlert('error', '重跑备份健康失败：' + (err.message || '未知错误'))
    } finally {
      healthLoading.value = false
    }
  }

  const healthView = computed(() => {
    const h = health.value
    if (!h) return null
    return {
      status: h.status || '',
      summary: h.summary || '',
      next_step: h.next_step || '',
      last_success_at: h.last_success_at || null,
      last_success_medium_label: h.last_success_medium_label || '',
      checks: Array.isArray(h.checks) ? h.checks : [],
      counts: h.counts || { total: 0, usable: 0, unusable: 0, by_medium: {} },
      coverage: Array.isArray(h.coverage) ? h.coverage : [],
      coverage_labels: Array.isArray(h.coverage_labels) ? h.coverage_labels : [],
      total_bytes: h.total_bytes || 0,
      computed_at: h.computed_at || null,
    }
  })

  // ==================== 备份点列表 ====================
  const points = ref([])
  const pointsLoading = ref(false)
  const pointsError = ref('')
  const validatingId = ref('')
  const validateResults = reactive({})
  const notBackedUp = ref([])
  const mediumLabels = ref({})
  const mediumPurposes = ref({})
  /** 快照根目录下名字不合规的目录：只读展示，不进可恢复清单。 */
  const unknownDirs = ref([])

  const snapshotPoints = computed(() =>
    points.value.filter((p) => p.medium === 'local_snapshot'))
  const exportPoints = computed(() =>
    points.value.filter((p) => p.medium === 'export_backup'))
  const coldPoints = computed(() =>
    points.value.filter((p) => p.medium === 'cold_backup'))

  /** 空列表时给一句可操作的话，而不是一张空表。 */
  const pointsEmptyHint = computed(() => backupPointsEmptyHint(points.value))

  async function loadPoints() {
    pointsLoading.value = true
    pointsError.value = ''
    try {
      const data = await api.get('/api/backup/points', null, null, 'no-store')
      points.value = Array.isArray(data?.points) ? data.points : []
      notBackedUp.value = Array.isArray(data?.not_backed_up) ? data.not_backed_up : []
      mediumLabels.value = data?.medium_labels || {}
      mediumPurposes.value = data?.medium_purposes || {}
      unknownDirs.value = Array.isArray(data?.unknown_dirs) ? data.unknown_dirs : []
      dbBackend.value = typeof data?.backend === 'string' ? data.backend : ''
      exportAppDbSupported.value = data?.export_app_db_supported !== false
      appDbExportFormat.value = data?.app_db_export_format === 'pgdump' ? 'pgdump' : 'sqlite'
      // 刷新后必须继续保持 PG 下的关闭状态，不能把已禁用的项又打开。
      applyExportAppDbCapability()
      applyHealth(data?.health)
    } catch (err) {
      pointsError.value = err.message || '加载失败'
      points.value = []
      notBackedUp.value = []
      unknownDirs.value = []
    } finally {
      pointsLoading.value = false
    }
  }

  /** 按备份点下载导出包：不依赖 30 分钟后过期的导出任务记录。 */
  function downloadPoint(point) {
    const name = point?.detail?.name
    if (point?.medium !== 'export_backup' || !name) {
      showAlert('error', '这份备份没有可下载的导出文件')
      return false
    }
    clearAlert()
    try {
      api.downloadUrl(
        `/api/backup/points/${encodeURIComponent(point.id)}/download`,
        name,
      )
      showAlert('success', `已开始下载：${name}`)
      return true
    } catch (err) {
      showAlert('error', '下载失败：' + err.message)
      return false
    }
  }

  async function validatePoint(id) {
    if (!id) return null
    validatingId.value = id
    clearAlert()
    try {
      const data = await api.post(
        `/api/backup/points/${encodeURIComponent(id)}/validate`,
        {},
      )
      const result = data?.result || null
      if (result) validateResults[id] = result
      if (result?.ok) {
        showAlert('success', `备份点基础校验通过：${id}`)
      } else {
        showAlert(
          'error',
          `备份点基础校验未通过：${(result?.messages || []).join('；') || '未知原因'}`,
        )
      }
      return result
    } catch (err) {
      showAlert('error', '备份点校验失败：' + err.message)
      return null
    } finally {
      validatingId.value = ''
    }
  }

  function pointDisplay(point) {
    return backupPointRow(point, {
      mediumLabels: mediumLabels.value,
      mediumPurposes: mediumPurposes.value,
      validateResult: validateResults[point?.id] || null,
    })
  }

  // ==================== 导入 / 恢复预览 ====================
  const importState = reactive({
    file: null,
    fileName: '',
    passphrase: '',
    mode: 'merge',
    apply_credentials: true,
    apply_runtime: false,
    apply_app_db: false,
    apply_recipes: false,
    apply_standard_photos: false,
    apply_other_photos: false,
    apply_wastage_photos: false,
    apply_scraper_state: false,
  })
  const importPreview = ref(null)
  const importToken = ref('')
  const previewing = ref(false)
  const importing = ref(false)
  const previewBtnLabel = computed(() => (previewing.value ? '预览中…' : '预览'))
  const importApplyLabel = computed(() => (importing.value ? '导入中…' : '确认恢复'))
  /** 强制继续（跨备份点差异）必须由操作者显式勾选，默认关闭。 */
  const forceContinue = ref(false)

  const previewProgress = reactive(createProgressState())
  const importProgress = reactive(createProgressState())
  const { startProgress, makeProgressHandler, finishProgress } = createProgressController()

  const importPreviewMeta = computed(() => importPreview.value?.meta || null)
  const importPreviewCredentials = computed(() => importPreview.value?.credentials_preview || null)
  const importIncludes = computed(() => importPreviewMeta.value?.includes || {})

  const importPhotos = computed(() => importPreview.value?.photos || null)
  const importMissing = computed(() =>
    Array.isArray(importPreview.value?.missing) ? importPreview.value.missing : [])
  const importValidation = computed(() => importPreview.value?.validation || null)
  const restoreAllowed = computed(() => {
    if (importPreview.value?.restore_allowed !== undefined) {
      return !!importPreview.value.restore_allowed
    }
    return importValidation.value?.in_backup?.ok !== false
  })
  const requiresForce = computed(() => {
    if (importPreview.value?.requires_force !== undefined) {
      return !!importPreview.value.requires_force
    }
    return !!importValidation.value?.cross_point?.has_difference
  })
  const importErrors = computed(() =>
    importValidation.value?.in_backup?.errors || [])
  const importHasErrors = computed(() =>
    importValidation.value?.in_backup?.ok === false)
  /** 这份包的「业务数据」是 PG 整库 dump：只能整库覆盖，没有合并语义。 */
  const importHasPgAppDb = computed(() => importPreview.value?.has_app_pg === true)
  /** 恢复模式选项：PG 整库快照下直接不给「合并去重追加」，避免选了必然 400。 */
  const importModeOptions = computed(() =>
    importHasPgAppDb.value
      ? [{ value: 'overwrite', label: '覆盖恢复 · 整库替换' }]
      : [
          { value: 'merge', label: '合并去重追加' },
          { value: 'overwrite', label: '覆盖恢复 · 整库替换' },
        ],
  )

  const importCrossPoint = computed(() => importValidation.value?.cross_point || null)
  const crossPointStandardMissing = computed(() =>
    importCrossPoint.value?.standard_missing
    ?? (importCrossPoint.value?.missing?.standard || []).length)
  const crossPointOtherMissing = computed(() =>
    importCrossPoint.value?.other_missing
    ?? (importCrossPoint.value?.missing?.other || []).length)
  const crossPointWastageMissing = computed(() =>
    importCrossPoint.value?.wastage_missing
    ?? (importCrossPoint.value?.missing?.wastage || []).length)
  const crossPointMissingLabels = computed(() => {
    const labels = []
    if (crossPointStandardMissing.value) labels.push(CONTENT_LABELS.standard_photos)
    if (crossPointOtherMissing.value) labels.push(CONTENT_LABELS.other_photos)
    if (crossPointWastageMissing.value) labels.push(CONTENT_LABELS.wastage_photos)
    return labels
  })
  const importPhotoItems = computed(() => {
    const photos = importPhotos.value
    if (!photos) return []
    return PHOTO_CONTENTS
      .map((kind) => {
        const entry = photos[kind]
        if (!entry) return null
        const label = entry.label || CONTENT_LABELS[kind]
        if (!entry.included) return `${label}：未包含`
        const missingRefs = Number(entry.missing_references) || 0
        return `${label}：${entry.count ?? 0} 张（清单 ${entry.declared_count ?? 0}${
          missingRefs ? `，缺失引用 ${missingRefs}` : ''
        }）`
      })
      .filter(Boolean)
  })

  const importPreviewItems = computed(() => {
    const meta = importPreviewMeta.value
    const cred = importPreviewCredentials.value
    if (!meta) return []
    return [
      ['账号', cred?.phone_masked || '—'],
      ['shop_id', cred?.shop_id || '—'],
      ['company_id', cred?.company_id || '—'],
      ['门店名', cred?.shop_name || '—'],
      ['含运行配置', meta.includes?.runtime ? '是' : '否'],
      ['含业务数据', meta.includes?.app_db ? '是' : '否'],
      ['含配方', meta.includes?.recipes_db ? '是' : '否'],
      ['含标准图', meta.includes?.standard_photos ? '是' : '否'],
      ['含其它照片', meta.includes?.other_photos ? '是' : '否'],
      ['含损耗照片', meta.includes?.wastage_photos ? '是' : '否'],
      ['含采集状态', meta.includes?.scraper_state ? '是' : '否'],
      ['导出时间', meta.exported_at ? formatTs(meta.exported_at) : '—'],
      ['应用版本', meta.app_version || '—'],
    ]
  })

  /**
   * 应用项的默认勾选：以服务端 default_apply 为准（跨备份点差异会让受影响
   * 的照片类默认不勾选）。旧版预览没有 default_apply 时退化为按 includes 推导。
   */
  function syncImportApplyOptions() {
    const defaults = importPreview.value?.default_apply
    if (defaults) {
      importState.apply_credentials = !!defaults.credentials
      importState.apply_runtime = !!defaults.runtime
      // 两种后端的业务数据共用这一个勾选（成员分别是 app.db / app.pgdump）
      importState.apply_app_db = !!(defaults.app_db || defaults.app_pg)
      importState.apply_recipes = !!defaults.recipes_db
      importState.apply_standard_photos = !!defaults.standard_photos
      importState.apply_other_photos = !!defaults.other_photos
      importState.apply_wastage_photos = !!defaults.wastage_photos
      importState.apply_scraper_state = !!defaults.scraper_state
      return
    }
    const includes = importIncludes.value
    importState.apply_credentials = true
    importState.apply_runtime = !!includes.runtime
    importState.apply_app_db = !!(includes.app_db || includes.app_pg)
    importState.apply_recipes = !!includes.recipes_db
    importState.apply_standard_photos = !!includes.standard_photos
    importState.apply_other_photos = !!includes.other_photos
    importState.apply_wastage_photos = !!includes.wastage_photos
    importState.apply_scraper_state = !!includes.scraper_state
  }

  /**
   * 被跨备份点差异影响、且操作者又勾回来的照片类。只有这种情况下才需要
   * 「我已知晓并强制继续」，避免影响无关的合并导入。
   */
  const importRecheckedMissing = computed(() => {
    const rechecked = []
    if (importState.apply_standard_photos && crossPointStandardMissing.value) {
      rechecked.push(CONTENT_LABELS.standard_photos)
    }
    if (importState.apply_other_photos && crossPointOtherMissing.value) {
      rechecked.push(CONTENT_LABELS.other_photos)
    }
    if (importState.apply_wastage_photos && crossPointWastageMissing.value) {
      rechecked.push(CONTENT_LABELS.wastage_photos)
    }
    return rechecked
  })

  const forceRequired = computed(
    () => requiresForce.value && importRecheckedMissing.value.length > 0,
  )
  const forceSatisfied = computed(() => !forceRequired.value || forceContinue.value)

  /** 恢复按钮是否可用：备份自身损坏时不可覆盖；照片差异需要显式强制勾选。 */
  const canApplyImport = computed(
    () => !!importPreview.value && !!importToken.value && !importing.value
      && restoreAllowed.value && forceSatisfied.value,
  )

  const importInvalidReason = computed(() => {
    if (!importPreview.value) return ''
    if (!restoreAllowed.value) return '这份备份自身不一致，已阻止恢复'
    if (!forceSatisfied.value) {
      return `已勾选备份中缺失的${importRecheckedMissing.value.join('、')}，需先勾选强制继续`
    }
    return ''
  })

  function onImportFileChange(file) {
    importPreview.value = null
    importToken.value = ''
    forceContinue.value = false
    if (!file) {
      importState.file = null
      importState.fileName = ''
      return
    }
    importState.file = file
    importState.fileName = file.name
  }

  async function onPreviewImport() {
    clearAlert()
    if (!importState.file) {
      showAlert('error', '请先选择备份文件')
      return
    }
    if (!importState.passphrase) {
      showAlert('error', '请输入解密口令')
      return
    }
    previewing.value = true
    startProgress(previewProgress, 'preview')
    try {
      const formData = new FormData()
      formData.append('file', importState.file)
      formData.append('passphrase', importState.passphrase)
      const data = await api.upload(
        '/api/backup/import/preview',
        formData,
        makeProgressHandler(previewProgress),
      )
      importPreview.value = data
      importToken.value = data.import_token || ''
      forceContinue.value = false
      // PG 整库快照只有覆盖一种恢复方式：预览一出来就把模式摆正
      if (data?.has_app_pg) importState.mode = 'overwrite'
      syncImportApplyOptions()
      finishProgress(previewProgress, 'preview', true)
      if (data?.validation?.in_backup?.ok === false) {
        showAlert('error', '这份备份自身不一致，已阻止恢复；请改用其它备份点')
      } else if (data?.validation?.cross_point?.has_difference) {
        showAlert('info', '解密成功；这份备份缺少当前数据引用的部分照片，请核对后确认恢复')
      } else {
        showAlert('info', '解密成功，请核对下方内容后确认恢复')
      }
    } catch (err) {
      importPreview.value = null
      importToken.value = ''
      forceContinue.value = false
      finishProgress(previewProgress, 'preview', false)
      showAlert('error', '预览失败：' + err.message)
    } finally {
      previewing.value = false
    }
  }

  const importSuccessModal = reactive({ show: false, message: '', sessionInvalidated: false })

  function importSuccessMessage(data, verb) {
    const parts = []
    if (data?.applied_labels?.length) parts.push(`已恢复：${data.applied_labels.join('、')}`)
    else parts.push('没有任何内容被恢复')
    const photos = data?.photos_restored || {}
    if (photos.standard || photos.other || photos.wastage) {
      const photoParts = [
        `标准图 ${photos.standard || 0} 张`,
        `其它照片 ${photos.other || 0} 张`,
      ]
      if (photos.wastage) photoParts.push(`损耗照片 ${photos.wastage} 张`)
      parts.push(`照片：${photoParts.join('、')}`)
    }
    if (data?.snapshot_ts) parts.push(`已生成新的本机回滚快照 ${data.snapshot_ts}`)
    let msg = `${verb}成功。${parts.join('；')}。`
    const consistency = data?.photo_consistency
    if (consistency && consistency.ok === false) {
      const missingParts = [
        `${consistency.standard_missing || 0} 张标准图`,
        `${consistency.other_missing || 0} 张其它照片`,
      ]
      if (consistency.wastage_missing) {
        missingParts.push(`${consistency.wastage_missing} 张损耗照片`)
      }
      msg += `⚠️ 但库里引用的照片有 ${missingParts.join('、')}在磁盘上找不到，`
        + '标准图清单会缺这些项；请重新上传这些标准图，或用含照片的冷备归档补齐。'
    }
    if (data?.session_invalidated) msg += '当前登录会话已失效，请点击确认后重新登录。'
    // 恢复成功了，但运行期还差一步（例如采集器没有重读状态、必须重启）。
    // 后端已经把这些从「只写日志」改成随响应返回，界面必须说到操作人眼前。
    const restoreWarnings = Array.isArray(data?.warnings) ? data.warnings : []
    if (restoreWarnings.length) {
      const text = restoreWarnings
        .map((item) => String(item).replace(/[。；]+$/, ''))
        .join('；')
      msg += `⚠️ ${text}。`
    }
    // 合并模式可能有个别行写不进去（约束冲突 / 类型不匹配 / 磁盘错误）：
    // 后端会带回逐表报告，这里如实说明，不能只说「恢复成功」。
    const failedRows = Number(data?.merge_failed_rows) || 0
    if (failedRows) {
      const samples = []
      for (const report of Object.values(data?.merge_reports || {})) {
        for (const table of report?.results || []) {
          for (const err of table?.errors || []) {
            samples.push(`${table.table}${err.key ? `（${err.key}）` : ''}：${err.error}`)
          }
        }
      }
      msg += `⚠️ 有 ${failedRows} 行没能写入，这些行没有恢复成功`
        + (samples.length ? `。例如 ${samples.slice(0, 3).join('；')}` : '')
        + '。'
    }
    return msg
  }

  async function applyImportNow() {
    importing.value = true
    startProgress(importProgress, 'import')
    try {
      const formData = new FormData()
      formData.append('import_token', importToken.value)
      formData.append('mode', importHasPgAppDb.value ? 'overwrite' : importState.mode)
      formData.append('apply_credentials', importState.apply_credentials ? 'true' : 'false')
      formData.append('apply_runtime', importState.apply_runtime ? 'true' : 'false')
      formData.append('apply_app_db', importState.apply_app_db ? 'true' : 'false')
      formData.append('apply_recipes', importState.apply_recipes ? 'true' : 'false')
      formData.append('apply_standard_photos', importState.apply_standard_photos ? 'true' : 'false')
      formData.append('apply_other_photos', importState.apply_other_photos ? 'true' : 'false')
      formData.append('apply_wastage_photos', importState.apply_wastage_photos ? 'true' : 'false')
      formData.append('apply_scraper_state', importState.apply_scraper_state ? 'true' : 'false')
      formData.append('force', forceRequired.value && forceContinue.value ? 'true' : 'false')
      const data = await api.upload(
        '/api/backup/import/apply',
        formData,
        makeProgressHandler(importProgress),
      )
      finishProgress(importProgress, 'import', true)
      importPreview.value = null
      importToken.value = ''
      importState.passphrase = ''
      forceContinue.value = false
      importSuccessModal.message = importSuccessMessage(data, '恢复')
      importSuccessModal.sessionInvalidated = !!data?.session_invalidated
      importSuccessModal.show = true
      await Promise.all([loadPoints(), loadHealth()])
    } catch (err) {
      finishProgress(importProgress, 'import', false)
      const detail = err.detail
      if (err.status === 409 && detail && detail.reason === 'backup_corrupt') {
        showAlert('error', detail.message || '这份备份自身不一致，已阻止恢复')
        return
      }
      if (err.status === 409 && detail && detail.reason === 'photo_mismatch') {
        // 预览时可能还没有差异（数据在预览之后才变化），这里把服务端的最新
        // 结论合并回预览，forceRequired 才会重新计算、页面上出现强制继续勾选。
        if (importPreview.value) {
          importPreview.value = {
            ...importPreview.value,
            requires_force: true,
            validation: {
              ...(importPreview.value.validation || {}),
              cross_point: detail.cross_point || importPreview.value.validation?.cross_point,
            },
          }
        }
        // 强制继续必须是一次新的显式确认：之前勾过也重新勾。
        forceContinue.value = false
        showAlert(
          'error',
          (detail.message || '备份缺少当前数据引用的照片，请确认后强制继续')
            + ' 已刷新「强制继续」选项，勾选后再点一次确认恢复。',
        )
        return
      }
      showAlert('error', '恢复失败：' + err.message)
    } finally {
      importing.value = false
    }
  }

  const appliedSelectionLabels = computed(() => {
    const labels = []
    if (importState.apply_credentials) labels.push('凭据')
    if (importState.apply_runtime) labels.push('运行配置')
    if (importState.apply_app_db) labels.push('业务数据')
    if (importState.apply_recipes) labels.push('配方数据')
    if (importState.apply_standard_photos) labels.push('标准图')
    if (importState.apply_other_photos) labels.push('其它照片')
    if (importState.apply_wastage_photos) labels.push('损耗照片')
    if (importState.apply_scraper_state) labels.push('采集状态')
    return labels
  })

  /** 覆盖导入会替换整库，必须先过两步确认；其它模式只做一次风险确认。 */
  function onApplyImport() {
    if (!canApplyImport.value) {
      if (importInvalidReason.value) showAlert('error', importInvalidReason.value)
      else showAlert('error', '请先预览确认备份内容')
      return
    }
    const overwrite = importState.mode === 'overwrite'
    const details = [
      `恢复模式：${overwrite ? '覆盖恢复 · 整库替换' : '合并去重追加'}`,
      `应用项：${appliedSelectionLabels.value.join('、') || '（无）'}`,
    ]
    if (forceRequired.value) {
      details.push(`强制继续：备份中缺失${importRecheckedMissing.value.join('、')}`)
    }
    requestConfirm(
      {
        title: overwrite ? '确认覆盖恢复' : '确认恢复备份',
        message: overwrite
          ? '将替换整库并覆盖当前数据，系统会先自动生成一份本机回滚快照。'
          : '将把所选内容合并进当前数据，系统不会删除现有记录。',
        details,
        danger: overwrite,
        confirmLabel: overwrite ? '确认覆盖恢复' : '确认恢复',
        checkboxes: overwrite
          ? [{
            key: 'overwrite',
            label: '我确认覆盖当前数据（会先自动生成本机回滚快照）',
            required: true,
          }]
          : [],
      },
      applyImportNow,
    )
  }

  /**
   * 恢复导入成功后的落点：只有后端明确说会话已失效（还原了业务库）才登出并回登录页；
   * 只恢复了照片 / 配方这类不碰业务库的内容时会话还在，关掉弹窗留在本页即可。
   */
  async function confirmImportSuccessRedirect() {
    importSuccessModal.show = false
    if (!importSuccessModal.sessionInvalidated) return
    // 走唯一那处客户端登出（票 10）：不再整页重载（SW、实时连接、身份记忆都不丢），
    // 并带上本页作为原目标 —— 重新登录后回到备份中心。
    await logoutAdminSession(router)
  }

  // ==================== 本机回滚快照 ====================
  const rollingBackTs = ref('')
  const snapshotListLoading = ref(false)
  const snapshotListError = ref('')
  const snapshots = computed(() =>
    points.value
      .filter((p) => p.medium === 'local_snapshot')
      .map((p) => ({
        ts: p.detail?.ts || String(p.id || '').replace(/^snapshot:/, ''),
        created_at: p.created_at,
        size_bytes: p.size_bytes,
        files: p.detail?.files || [],
        provenance_label: p.provenance_label,
        contents: p.contents || [],
        contents_labels: p.contents_labels || [],
        recoverable: p.recoverable !== false,
        basic_check: p.basic_check || null,
      })))
  const snapshotsLoading = computed(() => pointsLoading.value || snapshotListLoading.value)
  const snapshotsError = computed(() => pointsError.value || snapshotListError.value)

  /** 兼容旧调用名：本机回滚快照现在来自统一备份点清单。 */
  async function loadSnapshots() {
    snapshotListLoading.value = true
    snapshotListError.value = ''
    try {
      await loadPoints()
    } catch (err) {
      snapshotListError.value = err.message || '加载失败'
    } finally {
      snapshotListLoading.value = false
    }
  }

  async function rollbackSnapshotNow(ts, photoFlags) {
    rollingBackTs.value = ts
    clearAlert()
    try {
      const data = await api.post(
        `/api/backup/snapshots/${encodeURIComponent(ts)}/rollback`,
        {},
        photoFlags,
      )
      const hasWarnings = Array.isArray(data?.warnings) && data.warnings.length > 0
      showAlert(
        hasWarnings || (data?.photo_consistency && data.photo_consistency.ok === false)
          ? 'error'
          : 'success',
        importSuccessMessage(data, '数据回滚'),
      )
      if (typeof onAfterRollback === 'function') await onAfterRollback()
      await Promise.all([loadPoints(), loadHealth()])
    } catch (err) {
      const detail = err.detail
      showAlert('error', '数据回滚失败：'
        + (detail?.message || err.message || '未知错误'))
    } finally {
      rollingBackTs.value = ''
    }
  }

  /**
   * 数据回滚走两步确认。文案与照片选项随这份快照实际包含的内容变化：
   * 没有照片成员的旧快照不会声称能恢复照片。
   */
  function onRollbackSnapshot(tsOrPoint) {
    const point = typeof tsOrPoint === 'string'
      ? snapshots.value.find((s) => s.ts === tsOrPoint) || { ts: tsOrPoint }
      : (tsOrPoint || {})
    // 快照标识有两个来源：`detail.ts`（后端 list_snapshots 给的时间戳，也是回滚接口的
    // 路径参数）与 `id`（`snapshot:<ts>`）。**必须在这里取，不能在调用方取**：调用方
    // 传字符串时上面那条分支会现造一个只有 ts 的对象，而列表给的对象里 ts 的真身在
    // detail 里。以前直接读 `point.ts`，两者对不上时就变成 `undefined`，确认框于是
    // 渲染成「替换为本机回滚快照 undefined 的内容」——最危险的一个操作，用户看不到
    // 自己要覆盖成哪一份快照。取不到就根本不该让这次回滚继续（见下）。
    const ts = resolveSnapshotTs(point)
    if (!ts) {
      showAlert('error', '无法确定这份快照的标识，已阻止回滚。请刷新备份点列表后重试。')
      return
    }
    const contents = Array.isArray(point.contents_labels) ? point.contents_labels : []
    const contentCodes = Array.isArray(point.contents) ? point.contents : []
    const hasStandard = contentCodes.includes(CONTENT_STANDARD_PHOTOS)
    const hasOther = contentCodes.includes(CONTENT_OTHER_PHOTOS)
    const hasWastage = contentCodes.includes(CONTENT_WASTAGE_PHOTOS)
    const photoFlags = {
      apply_standard_photos: hasStandard,
      apply_other_photos: hasOther,
      apply_wastage_photos: hasWastage,
    }
    const details = [
      `目标本机回滚快照：${ts}`,
      `恢复内容：${contents.length ? contents.join('、') : '（该快照没有覆盖内容清单）'}`,
      '会先自动生成一份新的本机回滚快照',
    ]
    // PG 快照是整库 pg_restore：会 drop 并重建对象，恢复期间采集会中断一轮，
    // 后台会话表也被一起替换，所以要把代价说清楚，而不是只说「数据回滚」。
    const hasPgDump = contentCodes.includes(CONTENT_APP_PG)
    if (hasPgDump) {
      details.push('恢复方式：pg_restore --clean，会先删除并重建数据库对象')
      details.push('恢复期间采集会中断，恢复完成后需要重新登录后台')
    }
    if (!hasStandard && !hasOther && !hasWastage) {
      details.push('该快照不含照片，恢复后标准图、其它照片与损耗照片保持现状')
    }
    requestConfirm(
      {
        title: hasPgDump ? '确认恢复整库数据' : '确认数据回滚',
        message: hasPgDump
          ? `将用 pg_restore 把 PostgreSQL 整库替换为本机回滚快照 ${ts} 的内容，并先为当前状态新建一份本机回滚快照。恢复期间服务会短暂无法写库。`
          : `将把当前业务数据替换为本机回滚快照 ${ts} 的内容，并先为当前状态新建一份本机回滚快照。`,
        details,
        danger: true,
        confirmLabel: hasPgDump ? '确认恢复整库数据' : '确认数据回滚',
        checkboxes: [{
          key: 'rollback',
          label: hasPgDump
            ? '我确认用这份快照替换 PostgreSQL 整库（会重建数据库对象）'
            : '我确认用这份本机回滚快照替换当前数据',
          required: true,
        }],
      },
      () => rollbackSnapshotNow(ts, photoFlags),
    )
  }

  // ==================== 「这个包里装了什么」的表清单 ====================
  // 整库 pg_dump 覆盖全部表；分组来自后端 db_core/schema.py 的 TABLE_GROUPS，
  // 页面不自己维护一份表名（会漂移）。
  const backupTableGroups = ref([])
  const backupTableTotal = ref(0)
  const backupTablePresentCount = ref(0)
  const backupTablePending = ref([])

  async function loadBackupTables() {
    try {
      const data = await api.get('/api/backup/tables', null, null, 'no-store')
      backupTableGroups.value = Array.isArray(data?.groups) ? data.groups : []
      backupTableTotal.value = Number(data?.total) || 0
      backupTablePresentCount.value = Number(data?.present_count) || 0
      backupTablePending.value = Array.isArray(data?.pending) ? data.pending : []
    } catch (err) {
      // 表清单只是说明性信息：拿不到就不列，不打扰用户
      backupTableGroups.value = []
    }
  }

  // ==================== 保留与清理 ====================
  const retention = ref(null)
  const retentionLimits = ref(null)
  const retentionLoading = ref(false)
  const retentionSaving = ref(false)
  const retentionForm = reactive({ snapshot_keep: 5, export_keep: 5, cold_keep: 14 })
  const cleanupPreview = ref(null)
  const cleanupPreviewLoading = ref(false)
  const cleaningUp = ref(false)
  // 「立即清理」的二次确认令牌：由最近一次预览/保存返回，服务端据此校验
  // 「删的还是不是这一批」。计划一变（多/少了备份点）令牌就对不上，接口回 409。
  const cleanupPlanToken = ref(null)

  function applyRetention(data) {
    if (data?.config) {
      retention.value = data.config
      retentionForm.snapshot_keep = data.config.snapshot_keep
      retentionForm.export_keep = data.config.export_keep
      retentionForm.cold_keep = data.config.cold_keep
    }
    if (data?.limits) retentionLimits.value = data.limits
    if (data?.preview) cleanupPreview.value = data.preview
    cleanupPlanToken.value = data?.plan_token || null
  }

  async function loadRetention() {
    retentionLoading.value = true
    try {
      const data = await api.get('/api/backup/retention', null, null, 'no-store')
      applyRetention(data)
    } catch (err) {
      showAlert('error', '加载保留配置失败：' + err.message)
    } finally {
      retentionLoading.value = false
    }
  }

  /** 预览清理计划。传 `null` = 按**已保存**的配置预览（服务端自己读配置）。 */
  async function previewCleanup(config) {
    cleanupPreviewLoading.value = true
    try {
      const body = config
        ? {
          snapshot_keep: Number(config.snapshot_keep ?? retentionForm.snapshot_keep),
          export_keep: Number(config.export_keep ?? retentionForm.export_keep),
          cold_keep: Number(config.cold_keep ?? retentionForm.cold_keep),
        }
        : null
      const data = await api.post('/api/backup/cleanup/preview', body)
      if (data?.preview) cleanupPreview.value = data.preview
      cleanupPlanToken.value = data?.plan_token || null
      return data?.preview || null
    } catch (err) {
      showAlert('error', '预览清理失败：' + err.message)
      return null
    } finally {
      cleanupPreviewLoading.value = false
    }
  }

  const retentionPreviewSummary = computed(() =>
    cleanupDeleteSummary(cleanupPreview.value))

  /**
   * 保存保留配置。**保存不删除**（P1-1）：这里只把「按新配置会清掉哪些」提前说清楚，
   * 删除要用户另外点「立即清理」并再确认一次。
   */
  async function saveRetention() {
    if (retentionSaving.value) return
    clearAlert()
    const snapshotKeep = Number(retentionForm.snapshot_keep)
    const exportKeep = Number(retentionForm.export_keep)
    const coldKeep = Number(retentionForm.cold_keep)
    if (![snapshotKeep, exportKeep, coldKeep].every(Number.isFinite)) {
      showAlert('error', '请填写有效的保留份数')
      return
    }
    const preview = await previewCleanup({
      snapshot_keep: snapshotKeep,
      export_keep: exportKeep,
      cold_keep: coldKeep,
    })
    if (!preview) return
    const summary = cleanupDeleteSummary(preview)
    const totalDelete = summary.snapshotDelete + summary.exportDelete + summary.coldDelete
    requestConfirm(
      {
        title: '确认保存保留配置',
        message:
          `保存只更新保留份数，不会删除任何备份点：本机回滚快照保留 ${snapshotKeep} 份、`
          + `导出备份保留 ${exportKeep} 份、冷备保留 ${coldKeep} 份。`,
        details: totalDelete > 0
          ? [
            `按新配置有 ${totalDelete} 个备份点超出份数，点「立即清理」后才会删除：`,
            `· 本机回滚快照 ${summary.snapshotDelete} 份`,
            `· 导出备份 ${summary.exportDelete} 份`,
            `· 冷备 ${summary.coldDelete} 份`,
            `受保护、不会自动清理的条目：${summary.protected} 份`,
          ]
          : [`按新配置没有超出份数的备份点（受保护条目 ${summary.protected} 份）`],
        danger: false,
        confirmLabel: '保存配置',
      },
      saveRetentionNow,
    )
  }

  async function saveRetentionNow() {
    retentionSaving.value = true
    try {
      const data = await api.put('/api/backup/retention', {
        snapshot_keep: Number(retentionForm.snapshot_keep),
        export_keep: Number(retentionForm.export_keep),
        cold_keep: Number(retentionForm.cold_keep),
      })
      applyRetention(data)
      const summary = cleanupDeleteSummary(data?.preview)
      const pending = summary.snapshotDelete + summary.exportDelete + summary.coldDelete
      showAlert(
        'success',
        pending > 0
          ? `保留配置已保存；有 ${pending} 个备份点超出份数，点「立即清理」后才会删除`
          : '保留配置已保存，没有超出份数的备份点',
      )
      await Promise.all([loadPoints(), loadHealth()])
    } catch (err) {
      showAlert('error', '保存保留配置失败：' + err.message)
    } finally {
      retentionSaving.value = false
    }
  }

  async function runCleanupNow() {
    cleaningUp.value = true
    clearAlert()
    try {
      const data = await api.post('/api/backup/cleanup', { plan_token: cleanupPlanToken.value })
      if (data?.preview) cleanupPreview.value = data.preview
      cleanupPlanToken.value = data?.plan_token || null
      const freed = formatBytes(data?.freed_bytes)
      const deleted = (data?.deleted || []).length
      showAlert('success', `已清理 ${deleted} 个备份点（释放 ${freed}）`)
      await Promise.all([loadPoints(), loadHealth()])
    } catch (err) {
      if (err.status === 409) {
        // 确认前后计划变了（另一处清理过 / 刚生成了新备份点）：令牌作废，重新预览
        showAlert('info', err.message)
        await previewCleanup(null)
      } else {
        showAlert('error', '清理失败：' + err.message)
      }
    } finally {
      cleaningUp.value = false
    }
  }

  /** 清理是不可逆动作，走两步确认并展示预览里的删除集合。 */
  async function runCleanup() {
    if (cleaningUp.value) return
    clearAlert()
    // 按**已保存的配置**现算一次：确认弹窗里的份数、要删的条目和 plan_token
    // 必须来自同一次服务端计算，不能拿页面上可能已经过期的缓存。
    const preview = await previewCleanup(null)
    if (!preview) return
    const summary = cleanupDeleteSummary(preview)
    const totalDelete = summary.snapshotDelete + summary.exportDelete + summary.coldDelete
    const details = [
      `本机回滚快照：删除 ${summary.snapshotDelete} 份`,
      `导出备份：删除 ${summary.exportDelete} 份`,
      `冷备：删除 ${summary.coldDelete} 份`,
      `受保护的条目不会删除：${summary.protected} 份`,
    ]
    if (totalDelete === 0) {
      details.push('按当前保留配置没有可删除的备份点')
    }
    requestConfirm(
      {
        title: '确认清理备份点',
        message: '将按当前保留配置删除超出份数的备份点，此操作不可撤销。',
        details,
        danger: totalDelete > 0,
        confirmLabel: '确认清理',
        checkboxes: totalDelete > 0
          ? [{ key: 'cleanup', label: '我已知晓清理不可撤销', required: true }]
          : [],
      },
      runCleanupNow,
    )
  }

  return {
    // 导出备份
    dbBackend,
    exportAppDbSupported,
    appDbExportFormat,
    exportForm,
    exporting,
    exportBtnLabel,
    exportJob,
    exportStageText,
    exportPercent,
    exportIndeterminate,
    exportHasLargePayload,
    exportAuthAckRequired,
    exportAuthAckMissing,
    onExportBackup,
    canCancelExport,
    cancelExport,
    // 备份健康
    health,
    healthLoading,
    healthError,
    healthView,
    loadHealth,
    refreshHealth,
    // 备份点列表
    points,
    pointsLoading,
    pointsError,
    loadPoints,
    notBackedUp,
    unknownDirs,
    backupTableGroups,
    backupTableTotal,
    backupTablePresentCount,
    backupTablePending,
    loadBackupTables,
    mediumLabels,
    mediumPurposes,
    snapshotPoints,
    exportPoints,
    coldPoints,
    pointsEmptyHint,
    validatingId,
    validateResults,
    validatePoint,
    downloadPoint,
    pointDisplay,
    // 两步确认
    confirmState,
    confirmChecked,
    confirmReady,
    requestConfirm,
    closeConfirm,
    onConfirmClick,
    // 导入 / 恢复
    importState,
    importPreview,
    importToken,
    previewing,
    importing,
    previewBtnLabel,
    importApplyLabel,
    previewProgress,
    importProgress,
    progressLabel,
    importPreviewMeta,
    importPreviewCredentials,
    importIncludes,
    importHasPgAppDb,
    importModeOptions,
    importPreviewItems,
    importPhotos,
    importPhotoItems,
    importMissing,
    importValidation,
    importErrors,
    importHasErrors,
    restoreAllowed,
    requiresForce,
    forceRequired,
    forceContinue,
    importRecheckedMissing,
    importInvalidReason,
    canApplyImport,
    onImportFileChange,
    onPreviewImport,
    onApplyImport,
    importSuccessModal,
    confirmImportSuccessRedirect,
    // 本机回滚快照
    snapshots,
    snapshotsLoading,
    snapshotsError,
    rollingBackTs,
    loadSnapshots,
    onRollbackSnapshot,
    // 保留与清理
    retention,
    retentionLimits,
    retentionForm,
    retentionLoading,
    retentionSaving,
    cleanupPreview,
    cleanupPreviewLoading,
    cleaningUp,
    cleanupPlanToken,
    retentionPreviewSummary,
    loadRetention,
    previewCleanup,
    saveRetention,
    runCleanup,
    // 格式化
    formatBytes,
    formatTs,
  }
}
