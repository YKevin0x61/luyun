import { beforeEach, describe, expect, it, vi } from 'vitest'

const apiGet = vi.fn()
const apiPost = vi.fn()
const apiPut = vi.fn()
const apiUpload = vi.fn()
const downloadPost = vi.fn()
const download = vi.fn()
const downloadUrl = vi.fn()

vi.mock('../../api/client', () => ({
  api: {
    get: (...args) => apiGet(...args),
    post: (...args) => apiPost(...args),
    put: (...args) => apiPut(...args),
    upload: (...args) => apiUpload(...args),
    downloadPost: (...args) => downloadPost(...args),
    download: (...args) => download(...args),
    downloadUrl: (...args) => downloadUrl(...args),
  },
}))

const { useBackupCenter } = await import('../useBackupCenter.js')

// 退出这一页（还原了业务库、会话已失效）走的是 `utils/adminLogout.js` 那一处唯一
// 实现：它需要页面把自己的 router 交进来（票 10）。内存里给一份最小的替身。
function makeHarness() {
  const router = {
    currentRoute: { value: { fullPath: '/settings?section=backup' } },
    replace: vi.fn(async () => {}),
  }
  return { ...useBackupCenter({ showAlert: vi.fn(), clearAlert: vi.fn(), router }), router }
}

function healthPayload(overrides = {}) {
  return {
    success: true,
    health: {
      status: 'ok',
      summary: '最近备份点校验通过，可恢复',
      next_step: '保持定期导出并复制到别处；需要时可在本页恢复',
      last_success_at: '2026-09-01T10:00:00+08:00',
      last_success_medium: 'local_snapshot',
      last_success_medium_label: '本机回滚快照',
      coverage: ['credentials', 'app_db'],
      coverage_labels: ['凭据', '业务数据'],
      checks: [
        { code: 'has_backup', ok: true, message: '存在备份点' },
        { code: 'has_usable_backup', ok: true, message: '1 个备份点校验通过' },
        { code: 'photos_covered', ok: false, message: '可用备份点缺少卫生照片' },
      ],
      counts: { total: 2, usable: 1, unusable: 1, by_medium: { local_snapshot: 1, export_backup: 1, cold_backup: 0 } },
      total_bytes: 2048,
      computed_at: '2026-09-01T10:05:00+08:00',
      ...overrides,
    },
  }
}

function pointsPayload(overrides = {}) {
  return {
    success: true,
    points: [
      {
        id: 'snapshot:20260901_100000',
        medium: 'local_snapshot',
        medium_label: '本机回滚快照',
        purpose: '快速回滚',
        location: 'data/backups/snapshots/20260901_100000',
        created_at: '2026-09-01T10:00:00+08:00',
        provenance: 'pre_update',
        provenance_label: '更新作业前',
        size_bytes: 1024,
        contents: ['credentials', 'app_db'],
        contents_labels: ['凭据', '业务数据'],
        photos: { standard: { count: 0, bytes: 0, included: false, missing: 2 }, other: { count: 0, bytes: 0, included: false, missing: 0 } },
        restorable: true,
        missing: [{ content: 'standard_photos', label: '标准图' }],
        basic_check: { ok: true, messages: [] },
        recoverable: true,
        detail: { ts: '20260901_100000', files: ['app.db'] },
      },
      {
        id: 'export:luyun_backup_20260901_090000.luyunbak',
        medium: 'export_backup',
        medium_label: '导出备份',
        purpose: '离机保存',
        location: 'data/backups/exports/luyun_backup_20260901_090000.luyunbak',
        created_at: '2026-09-01T09:00:00+08:00',
        provenance: 'manual',
        provenance_label: '手动',
        size_bytes: 4096,
        contents: ['credentials', 'app_db'],
        contents_labels: ['凭据', '业务数据'],
        photos: {},
        restorable: true,
        missing: [],
        basic_check: { ok: false, messages: ['归档校验和不一致，文件可能被改动'] },
        recoverable: false,
        detail: { name: 'luyun_backup_20260901_090000.luyunbak' },
      },
      {
        id: 'cold:20260901_080000',
        medium: 'cold_backup',
        medium_label: '冷备',
        purpose: '宿主机定时产出',
        location: '/srv/luyun/cold/20260901_080000.tar',
        created_at: null,
        provenance: 'manual',
        provenance_label: '冷备目录（任务未报告）',
        size_bytes: 8192,
        contents: ['app_db'],
        contents_labels: ['业务数据'],
        photos: {},
        restorable: false,
        missing: [],
        basic_check: { ok: false, messages: ['冷备任务未报告校验结论'] },
        recoverable: false,
        detail: { cold_scan: { ts: '20260901_080000' }, read_only: true, reported: false },
      },
    ],
    health: healthPayload().health,
    not_backed_up: [
      { name: '日志库', reason: '写入量大且非业务数据，回滚它没有意义' },
    ],
    medium_labels: { local_snapshot: '本机回滚快照', export_backup: '导出备份', cold_backup: '冷备' },
    medium_purposes: { local_snapshot: '快速回滚', export_backup: '离机保存', cold_backup: '宿主机定时产出' },
    ...overrides,
  }
}

function previewPayload(overrides = {}) {
  return {
    success: true,
    import_token: 'tok-1',
    meta: {
      exported_at: '2026-09-01T09:00:00+08:00',
      app_version: '0.2.0',
      includes: { runtime: false, app_db: true, recipes_db: true, standard_photos: false, other_photos: true },
    },
    includes: { runtime: false, app_db: true, recipes_db: true, standard_photos: false, other_photos: true },
    credentials_preview: { phone_masked: '138****0000', shop_id: '100001', company_id: '200002', shop_name: 'LuckIn' },
    has_runtime: false,
    has_app_db: true,
    has_recipes: true,
    photos: {
      standard: { label: '标准图', included: false, count: 0, bytes: 0, declared_count: 0, missing_references: 0 },
      other: { label: '其它照片', included: true, count: 3, bytes: 123, declared_count: 3, missing_references: 0 },
    },
    missing: [{ content: 'runtime', label: '运行配置' }],
    validation: {
      in_backup: { ok: true, errors: [] },
      cross_point: {
        has_difference: true,
        missing: { standard: ['a.jpg', 'b.jpg'] },
        standard_missing: 2,
        other_missing: 0,
      },
    },
    restore_allowed: true,
    requires_force: true,
    default_apply: {
      credentials: true,
      runtime: false,
      app_db: true,
      recipes_db: true,
      standard_photos: false,
      other_photos: true,
    },
    pre_snapshot_provenance: 'pre_import',
    ...overrides,
  }
}

const exportPoint = {
  id: 'snapshot:20260901_100000',
  medium: 'local_snapshot',
  medium_label: '本机回滚快照',
  provenance_label: '更新作业前',
  recoverable: true,
  contents: ['credentials', 'app_db', 'recipes_db', 'standard_photos', 'other_photos'],
  contents_labels: ['凭据', '业务数据', '配方数据', '标准图', '其它照片'],
  detail: { ts: '20260901_100000' },
  size_bytes: 1024,
  created_at: '2026-09-01T10:00:00+08:00',
}

describe('useBackupCenter', () => {
  beforeEach(() => {
    apiGet.mockReset()
    apiPost.mockReset()
    apiPut.mockReset()
    apiUpload.mockReset()
    downloadPost.mockReset()
    download.mockReset()
    downloadUrl.mockReset()
  })

  /**
   * 任务式导出的标准桩：POST 拿 job_id → 轮询一次就 done → 下载。
   * 返回的 points 可覆盖（用于断言后端能力位）。
   */
  function stubExportJob({ points = pointsPayload(), jobState } = {}) {
    apiPost.mockResolvedValue({ job_id: 'job-1', state: 'running' })
    downloadUrl.mockReturnValue(undefined)
    apiGet.mockImplementation((path) => {
      if (path === '/api/backup/export/jobs/job-1') {
        return Promise.resolve(jobState || {
          state: 'done',
          stage: 'done',
          done: 0,
          total: 0,
          bytes: 10,
          name: 'luyun_backup_x.luyunbak',
        })
      }
      if (path === '/api/backup/points') return Promise.resolve(points)
      if (path === '/api/backup/health') return Promise.resolve(healthPayload())
      return Promise.resolve({})
    })
  }

  it('loads 备份健康 and exposes render-ready summary / checks / counts', async () => {
    apiGet.mockResolvedValue(healthPayload())
    const showAlert = vi.fn()
    const { health, healthLoading, healthError, healthView, loadHealth } = useBackupCenter({
      showAlert,
      clearAlert: vi.fn(),
    })

    await loadHealth()

    expect(apiGet).toHaveBeenCalledWith('/api/backup/health', null, null, 'no-store')
    expect(healthLoading.value).toBe(false)
    expect(healthError.value).toBe('')
    expect(health.value.status).toBe('ok')
    expect(healthView.value.summary).toContain('校验通过')
    expect(healthView.value.next_step).toContain('定期导出')
    expect(healthView.value.checks).toHaveLength(3)
    expect(healthView.value.counts.usable).toBe(1)
    expect(showAlert).not.toHaveBeenCalled()
  })

  it('refreshes 备份健康 through POST /health/refresh and reports failures', async () => {
    apiPost.mockResolvedValueOnce(healthPayload({ status: 'no_backup', summary: '还没有可用于恢复的备份' }))
    const showAlert = vi.fn()
    const { health, refreshHealth, loadHealth, healthError } = useBackupCenter({
      showAlert,
      clearAlert: vi.fn(),
    })

    await refreshHealth()
    expect(apiPost).toHaveBeenCalledWith('/api/backup/health/refresh', {})
    expect(health.value.status).toBe('no_backup')

    apiGet.mockRejectedValueOnce(new Error('网络错误'))
    await loadHealth()
    expect(healthError.value).toContain('网络错误')
  })

  it('splits 备份点 list by medium and marks 冷备 as read-only / unreported', async () => {
    apiGet.mockResolvedValue(pointsPayload())
    const { points, snapshotPoints, exportPoints, coldPoints, notBackedUp, pointDisplay, loadPoints } =
      makeHarness()

    await loadPoints()

    expect(points.value).toHaveLength(3)
    expect(snapshotPoints.value.map((p) => p.id)).toEqual(['snapshot:20260901_100000'])
    expect(exportPoints.value.map((p) => p.id)).toEqual(['export:luyun_backup_20260901_090000.luyunbak'])
    expect(coldPoints.value.map((p) => p.id)).toEqual(['cold:20260901_080000'])
    expect(notBackedUp.value[0].name).toBe('日志库')
    expect(notBackedUp.value[0].reason).toContain('回滚它没有意义')

    const snapshot = pointDisplay(points.value[0])
    expect(snapshot.mediumLabel).toBe('本机回滚快照')
    expect(snapshot.provenanceLabel).toBe('更新作业前')
    expect(snapshot.contentsLabels).toEqual(['凭据', '业务数据'])
    expect(snapshot.missingLabels).toEqual(['标准图'])
    expect(snapshot.recoverable).toBe(true)
    expect(snapshot.checkOk).toBe(true)

    const cold = pointDisplay(points.value[2])
    expect(cold.mediumLabel).toBe('冷备')
    expect(cold.recoverable).toBe(false)
    expect(points.value[2].restorable).toBe(false)
    expect(points.value[2].detail.reported).toBe(false)
  })

  it('validates a single 备份点 and keeps the last result on it', async () => {
    apiPost.mockResolvedValue({
      success: true,
      result: {
        ok: false,
        messages: ['归档校验和不一致，文件可能被改动'],
        id: 'export:broken.luyunbak',
        medium: 'export_backup',
        checked_at: '2026-09-01T10:06:00+08:00',
        recoverable: false,
      },
    })
    const showAlert = vi.fn()
    const { validatingId, validatePoint, validateResults, pointDisplay } = useBackupCenter({
      showAlert,
      clearAlert: vi.fn(),
    })

    const result = await validatePoint('export:broken.luyunbak')

    expect(apiPost).toHaveBeenCalledWith(
      '/api/backup/points/export%3Abroken.luyunbak/validate',
      {},
    )
    expect(validatingId.value).toBe('')
    expect(validateResults['export:broken.luyunbak'].ok).toBe(false)
    expect(pointDisplay({ id: 'export:broken.luyunbak', recoverable: true }).recoverable).toBe(false)
    expect(showAlert).toHaveBeenCalledWith('error', expect.stringContaining('校验未通过'))
  })

  it('exports through the job API and reloads points + health', async () => {
    stubExportJob()
    const showAlert = vi.fn()
    const { exportForm, onExportBackup, exportJob } = useBackupCenter({ showAlert, clearAlert: vi.fn() })

    expect(exportForm.include_standard_photos).toBe(true)
    expect(exportForm.include_other_photos).toBe(true)

    exportForm.passphrase = 'secret-pass-1'
    exportForm.passphrase2 = 'secret-pass-1'
    exportForm.include_runtime = true
    exportForm.include_standard_photos = false
    exportForm.acknowledge_auth_columns = true

    await onExportBackup()

    expect(apiPost).toHaveBeenCalledWith('/api/backup/export/jobs', {
      passphrase: 'secret-pass-1',
      include_runtime: true,
      include_app_db: true,
      acknowledge_auth_columns: true,
      include_standard_photos: false,
      include_other_photos: true,
      include_wastage_photos: true,
      include_scraper_state: true,
    })
    // 打包完成才下载，文件名用服务端给的那个
    expect(downloadUrl).toHaveBeenCalledWith(
      '/api/backup/export/jobs/job-1/download',
      'luyun_backup_x.luyunbak',
    )
    expect(apiGet).toHaveBeenCalledWith('/api/backup/points', null, null, 'no-store')
    expect(apiGet).toHaveBeenCalledWith('/api/backup/health', null, null, 'no-store')
    expect(exportForm.passphrase).toBe('')
    // 任务收尾后进度状态清空
    expect(exportJob.value).toBe(null)
  })

  it('按备份点下载导出包，不再依赖 30 分钟过期的导出任务', () => {
    const showAlert = vi.fn()
    const { downloadPoint } = useBackupCenter({ showAlert, clearAlert: vi.fn() })
    const point = pointsPayload().points[1]

    expect(downloadPoint(point)).toBe(true)
    expect(downloadUrl).toHaveBeenCalledWith(
      '/api/backup/points/export%3Aluyun_backup_20260901_090000.luyunbak/download',
      'luyun_backup_20260901_090000.luyunbak',
    )
    expect(showAlert).toHaveBeenCalledWith('success', expect.stringContaining('已开始下载'))

    downloadUrl.mockClear()
    expect(downloadPoint(pointsPayload().points[0])).toBe(false)
    expect(downloadUrl).not.toHaveBeenCalled()
  })

  it('shows server-reported export progress while the job is still packing', async () => {
    let polls = 0
    apiPost.mockResolvedValue({ job_id: 'job-1' })
    downloadUrl.mockReturnValue(undefined)
    apiGet.mockImplementation((path) => {
      if (path === '/api/backup/export/jobs/job-1') {
        polls += 1
        if (polls === 1) {
          return Promise.resolve({ state: 'running', stage: 'photos', done: 12, total: 40 })
        }
        return Promise.resolve({
          state: 'done',
          stage: 'done',
          done: 40,
          total: 40,
          bytes: 10,
          name: 'luyun_backup_x.luyunbak',
        })
      }
      if (path === '/api/backup/points') return Promise.resolve(pointsPayload())
      if (path === '/api/backup/health') return Promise.resolve(healthPayload())
      return Promise.resolve({})
    })
    const { exportForm, onExportBackup, exportStageText, exportPercent, exportIndeterminate, exporting } =
      makeHarness()
    exportForm.passphrase = 'secret-pass-1'
    exportForm.passphrase2 = 'secret-pass-1'
    exportForm.acknowledge_auth_columns = true

    const pending = onExportBackup()
    await vi.waitFor(() => {
      expect(exportStageText.value).toBe('正在打包照片 12/40…')
    })
    expect(exportPercent.value).toBe(58)
    expect(exportIndeterminate.value).toBe(false)
    expect(exporting.value).toBe(true)

    await pending
    expect(downloadUrl).toHaveBeenCalledTimes(1)
  })

  it('surfaces a failed export job as an error alert', async () => {
    const showAlert = vi.fn()
    stubExportJob({
      jobState: { state: 'failed', stage: 'app_data', done: 0, total: 0, error: '未找到 pg_dump' },
    })
    const { exportForm, onExportBackup } = useBackupCenter({ showAlert, clearAlert: vi.fn() })
    exportForm.passphrase = 'secret-pass-1'
    exportForm.passphrase2 = 'secret-pass-1'
    exportForm.acknowledge_auth_columns = true

    await onExportBackup()

    expect(showAlert).toHaveBeenCalledWith('error', expect.stringContaining('未找到 pg_dump'))
    expect(downloadUrl).not.toHaveBeenCalled()
  })

  it('cancels a running export job from the progress area', async () => {
    let polls = 0
    apiPost.mockImplementation((path) => {
      if (path === '/api/backup/export/jobs/job-1/cancel') {
        return Promise.resolve({ job_id: 'job-1', state: 'failed', error: '用户取消导出' })
      }
      return Promise.resolve({ job_id: 'job-1', state: 'running' })
    })
    apiGet.mockImplementation((path) => {
      if (path === '/api/backup/export/jobs/job-1') {
        polls += 1
        return Promise.resolve({ state: 'running', stage: 'photos', done: 1, total: 40 })
      }
      if (path === '/api/backup/points') return Promise.resolve(pointsPayload())
      if (path === '/api/backup/health') return Promise.resolve(healthPayload())
      return Promise.resolve({})
    })
    const showAlert = vi.fn()
    const { exportForm, onExportBackup, cancelExport, canCancelExport, exporting } =
      useBackupCenter({ showAlert, clearAlert: vi.fn() })
    exportForm.passphrase = 'secret-pass-1'
    exportForm.passphrase2 = 'secret-pass-1'
    exportForm.acknowledge_auth_columns = true

    const pending = onExportBackup()
    await vi.waitFor(() => expect(polls).toBeGreaterThan(0))
    expect(canCancelExport.value).toBe(true)
    await cancelExport()
    await pending

    expect(apiPost).toHaveBeenCalledWith('/api/backup/export/jobs/job-1/cancel', {})
    expect(exporting.value).toBe(false)
    expect(downloadUrl).not.toHaveBeenCalled()
    expect(showAlert).toHaveBeenCalledWith('info', expect.stringContaining('已取消导出'))
  })

  it('PG 后端下业务数据被禁用：提交始终不带 include_app_db，刷新也不会重新打开', async () => {
    stubExportJob({
      points: pointsPayload({ backend: 'postgres', export_app_db_supported: false }),
    })
    const {
      dbBackend, exportAppDbSupported, exportForm, exportHasLargePayload, loadPoints, onExportBackup,
    } = makeHarness()

    await loadPoints()
    expect(dbBackend.value).toBe('postgres')
    expect(exportAppDbSupported.value).toBe(false)
    expect(exportForm.include_app_db).toBe(false)
    // PG 下业务数据被禁用，就没有大负载了
    expect(exportHasLargePayload.value).toBe(false)

    // 就算有人手动把表单项改回 true，提交时也必须是 false
    exportForm.include_app_db = true
    exportForm.passphrase = 'secret-pass-1'
    exportForm.passphrase2 = 'secret-pass-1'
    await onExportBackup()

    expect(apiPost).toHaveBeenCalledTimes(1)
    expect(apiPost.mock.calls[0][1].include_app_db).toBe(false)
    // 导出成功后的 loadPoints 刷新不会把 PG 下已禁用的项又打开
    expect(exportForm.include_app_db).toBe(false)
    expect(exportAppDbSupported.value).toBe(false)

    // 刷新失败同样不能把已禁用的项重新打开
    apiGet.mockRejectedValueOnce(new Error('网络错误'))
    await loadPoints()
    expect(exportAppDbSupported.value).toBe(false)
    expect(exportForm.include_app_db).toBe(false)
  })

  it('后端明确说支持（sqlite）时按用户勾选提交业务数据', async () => {
    stubExportJob({
      points: pointsPayload({ backend: 'sqlite', export_app_db_supported: true }),
    })
    const { dbBackend, exportAppDbSupported, exportForm, loadPoints, onExportBackup } = makeHarness()

    await loadPoints()
    expect(dbBackend.value).toBe('sqlite')
    expect(exportAppDbSupported.value).toBe(true)
    expect(exportForm.include_app_db).toBe(true)

    exportForm.passphrase = 'secret-pass-1'
    exportForm.passphrase2 = 'secret-pass-1'
    exportForm.acknowledge_auth_columns = true
    await onExportBackup()
    expect(apiPost.mock.calls[0][1].include_app_db).toBe(true)
    expect(exportForm.include_app_db).toBe(true)
  })

  it('能力字段缺失（老后端）时行为不变：业务数据默认勾选并照常提交', async () => {
    stubExportJob()
    const { dbBackend, exportAppDbSupported, exportForm, loadPoints, onExportBackup } = makeHarness()

    expect(exportAppDbSupported.value).toBe(true)
    await loadPoints()
    expect(dbBackend.value).toBe('')
    expect(exportAppDbSupported.value).toBe(true)
    expect(exportForm.include_app_db).toBe(true)

    exportForm.passphrase = 'secret-pass-1'
    exportForm.passphrase2 = 'secret-pass-1'
    exportForm.acknowledge_auth_columns = true
    await onExportBackup()
    expect(apiPost.mock.calls[0][1].include_app_db).toBe(true)
  })

  it('previews 恢复 and seeds apply switches from default_apply', async () => {
    apiUpload.mockResolvedValue(previewPayload())
    const { importState, onImportFileChange, onPreviewImport, importPhotos, importMissing, importValidation, restoreAllowed, requiresForce, canApplyImport, forceRequired, forceContinue } =
      makeHarness()

    onImportFileChange({ name: 'backup.luyunbak' })
    importState.passphrase = 'secret-pass-1'
    await onPreviewImport()

    expect(apiUpload).toHaveBeenCalledWith(
      '/api/backup/import/preview',
      expect.any(FormData),
      expect.any(Function),
    )
    // default_apply 已经把缺失标照片的类默认置为不勾选。
    expect(importState.apply_standard_photos).toBe(false)
    expect(importState.apply_other_photos).toBe(true)
    expect(importState.apply_credentials).toBe(true)
    expect(importState.apply_app_db).toBe(true)
    expect(importState.apply_recipes).toBe(true)
    expect(importState.apply_runtime).toBe(false)

    expect(importPhotos.value.other.count).toBe(3)
    expect(importMissing.value.map((m) => m.label)).toEqual(['运行配置'])
    expect(importValidation.value.cross_point.standard_missing).toBe(2)
    expect(restoreAllowed.value).toBe(true)
    expect(requiresForce.value).toBe(true)
    // 未勾回被影响的类时无需强制，可直接恢复。
    expect(forceRequired.value).toBe(false)
    expect(canApplyImport.value).toBe(true)

    // 勾回备份里缺失的标准图 → 必须显式勾选强制继续。
    importState.apply_standard_photos = true
    expect(forceRequired.value).toBe(true)
    expect(canApplyImport.value).toBe(false)
    forceContinue.value = true
    expect(canApplyImport.value).toBe(true)
  })

  it('reads 业务数据打包形态 from points（PG 是整库快照）', async () => {
    apiGet.mockImplementation((path) => {
      if (path === '/api/backup/points') {
        return Promise.resolve(pointsPayload({
          backend: 'postgres',
          export_app_db_supported: true,
          app_db_export_format: 'pgdump',
          app_db_restore_mode: 'overwrite_only',
        }))
      }
      if (path === '/api/backup/health') return Promise.resolve(healthPayload())
      return Promise.resolve({})
    })
    const { appDbExportFormat, loadPoints } = makeHarness()

    // 未知时按 SQLite 处理，别把老后端的界面文案带偏
    expect(appDbExportFormat.value).toBe('sqlite')
    await loadPoints()
    expect(appDbExportFormat.value).toBe('pgdump')
  })

  it('PG 整库快照的包：恢复模式只给覆盖，业务数据默认勾上', async () => {
    const pgIncludes = {
      runtime: false, app_db: false, app_pg: true,
      recipes_db: false, standard_photos: false, other_photos: false,
    }
    apiUpload.mockResolvedValue(previewPayload({
      meta: { exported_at: '2026-09-21T22:00:00+08:00', app_version: '0.6.11', includes: pgIncludes },
      includes: pgIncludes,
      has_app_db: false,
      has_app_pg: true,
      has_recipes: false,
      default_apply: {
        credentials: true, runtime: false, app_db: false, app_pg: true,
        recipes_db: false, standard_photos: false, other_photos: false,
      },
      requires_force: false,
      validation: { in_backup: { ok: true, errors: [] }, cross_point: { has_difference: false, missing: {} } },
    }))
    const harness = makeHarness()
    harness.importState.mode = 'merge'
    harness.onImportFileChange({ name: 'pg.luyunbak' })
    harness.importState.passphrase = 'secret-pass-1'
    await harness.onPreviewImport()

    // 整库 dump 没有合并语义：预览一出来就把模式摆正，选项里也不给合并
    expect(harness.importHasPgAppDb.value).toBe(true)
    expect(harness.importState.mode).toBe('overwrite')
    expect(harness.importModeOptions.value.map((o) => o.value)).toEqual(['overwrite'])
    // 业务数据勾选对 app_pg 成员同样生效（两个成员共用这一个开关）
    expect(harness.importState.apply_app_db).toBe(true)
  })

  it('blocks apply when the 备份 itself is corrupt (cannot be overridden)', async () => {
    apiUpload.mockResolvedValue(previewPayload({
      validation: {
        in_backup: { ok: false, errors: ['标准图数量与清单不符（清单 3，归档 1）'] },
        cross_point: { has_difference: false, missing: {}, standard_missing: 0, other_missing: 0 },
      },
      restore_allowed: false,
      requires_force: false,
      default_apply: {
        credentials: true, runtime: false, app_db: true, recipes_db: true,
        standard_photos: false, other_photos: true,
      },
    }))
    const showAlert = vi.fn()
    const { importState, onImportFileChange, onPreviewImport, importErrors, importHasErrors, restoreAllowed, canApplyImport, onApplyImport, confirmState } =
      useBackupCenter({ showAlert, clearAlert: vi.fn() })

    onImportFileChange({ name: 'corrupt.luyunbak' })
    importState.passphrase = 'secret-pass-1'
    await onPreviewImport()

    expect(importHasErrors.value).toBe(true)
    expect(importErrors.value).toEqual(['标准图数量与清单不符（清单 3，归档 1）'])
    expect(restoreAllowed.value).toBe(false)
    expect(canApplyImport.value).toBe(false)

    onApplyImport()
    expect(confirmState.open).toBe(false)
    expect(showAlert).toHaveBeenCalledWith('error', expect.stringContaining('阻止恢复'))
  })

  it('applies 恢复 through the two-step confirm with photo flags + force', async () => {
    apiUpload.mockResolvedValueOnce(previewPayload()).mockResolvedValueOnce({
      success: true,
      mode: 'merge',
      applied: { credentials: true, runtime: false, app_db: true, recipes_db: false, standard_photos: true, other_photos: false },
      applied_labels: ['凭据', '业务数据', '标准图'],
      photos_restored: { standard: 3, other: 0 },
      snapshot_ts: '20260901_120000',
      session_invalidated: true,
    })
    apiGet.mockImplementation((path) => {
      if (path === '/api/backup/points') return Promise.resolve(pointsPayload())
      if (path === '/api/backup/health') return Promise.resolve(healthPayload())
      return Promise.resolve({})
    })
    const { importState, onImportFileChange, onPreviewImport, onApplyImport, forceContinue, confirmState, confirmChecked, confirmReady, onConfirmClick, importSuccessModal } =
      makeHarness()

    onImportFileChange({ name: 'backup.luyunbak' })
    importState.passphrase = 'secret-pass-1'
    await onPreviewImport()

    importState.apply_standard_photos = true
    forceContinue.value = true
    onApplyImport()
    // 需要强制勾选时，两步确认里的必选项必须先勾上。
    expect(confirmReady.value).toBe(true)

    await onConfirmClick()
    expect(confirmState.open).toBe(false)

    const applyCall = apiUpload.mock.calls[1]
    expect(applyCall[0]).toBe('/api/backup/import/apply')
    const form = applyCall[1]
    expect(form.get('import_token')).toBe('tok-1')
    expect(form.get('mode')).toBe('merge')
    expect(form.get('apply_standard_photos')).toBe('true')
    expect(form.get('apply_other_photos')).toBe('true')
    expect(form.get('force')).toBe('true')

    expect(importSuccessModal.show).toBe(true)
    expect(importSuccessModal.message).toContain('凭据、业务数据、标准图')
    expect(importSuccessModal.message).toContain('标准图 3 张')
    expect(importSuccessModal.message).toContain('20260901_120000')
    expect(importSuccessModal.message).toContain('重新登录')
    expect(confirmChecked.overwrite).toBeUndefined()
  })

  it('只恢复照片这类不动业务库的内容时，不强制登出', async () => {
    apiUpload.mockResolvedValueOnce(previewPayload()).mockResolvedValueOnce({
      success: true,
      mode: 'merge',
      applied: { credentials: false, runtime: false, app_db: false, recipes_db: false, standard_photos: false, other_photos: true },
      applied_labels: ['其它照片'],
      photos_restored: { standard: 0, other: 3 },
      session_invalidated: false,
    })
    apiGet.mockResolvedValue({})
    const fetchMock = vi.fn(async () => ({ ok: true, status: 200, json: async () => ({}) }))
    vi.stubGlobal('fetch', fetchMock)
    try {
      const {
        importState,
        onImportFileChange,
        onPreviewImport,
        onApplyImport,
        onConfirmClick,
        importSuccessModal,
        confirmImportSuccessRedirect,
        router,
      } = makeHarness()

      onImportFileChange({ name: 'backup.luyunbak' })
      importState.passphrase = 'secret-pass-1'
      await onPreviewImport()
      // other_photos 在 default_apply 里默认勾选，且没有跨备份点差异 → 不需要强制继续
      expect(importState.apply_other_photos).toBe(true)
      onApplyImport()
      await onConfirmClick()

      expect(importSuccessModal.show).toBe(true)
      expect(importSuccessModal.sessionInvalidated).toBe(false)

      await confirmImportSuccessRedirect()
      expect(importSuccessModal.show).toBe(false)
      // 会话还在：不登出、也不离开这一页。
      expect(fetchMock.mock.calls.filter(([url]) => url === '/api/auth/logout')).toHaveLength(0)
      expect(router.replace).not.toHaveBeenCalled()
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('还原了业务库（会话已失效）时才客户端登出并回登录页（不整页重载）', async () => {
    apiUpload.mockResolvedValueOnce(previewPayload()).mockResolvedValueOnce({
      success: true,
      mode: 'merge',
      applied: { credentials: false, runtime: false, app_db: true, recipes_db: false, standard_photos: false, other_photos: false },
      applied_labels: ['业务数据'],
      photos_restored: { standard: 0, other: 0 },
      session_invalidated: true,
    })
    apiGet.mockResolvedValue({})
    const fetchMock = vi.fn(async () => ({ ok: true, status: 200, json: async () => ({}) }))
    vi.stubGlobal('fetch', fetchMock)
    try {
      const {
        importState,
        onImportFileChange,
        onPreviewImport,
        onApplyImport,
        onConfirmClick,
        importSuccessModal,
        confirmImportSuccessRedirect,
        router,
      } = makeHarness()

      onImportFileChange({ name: 'backup.luyunbak' })
      importState.passphrase = 'secret-pass-1'
      await onPreviewImport()
      onApplyImport()
      await onConfirmClick()

      expect(importSuccessModal.sessionInvalidated).toBe(true)
      await confirmImportSuccessRedirect()

      // 登出请求照发，但落点是**客户端路由** + 带原目标（票 10 消掉的整页重载）。
      expect(fetchMock.mock.calls.filter(([url]) => url === '/api/auth/logout')).toHaveLength(1)
      expect(router.replace).toHaveBeenCalledWith({
        path: '/login',
        query: { next: '/settings?section=backup' },
      })
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('合并导入有未写入的行时如实提示，不只说成功', async () => {
    apiUpload.mockResolvedValueOnce(previewPayload()).mockResolvedValueOnce({
      success: true,
      mode: 'merge',
      applied: { credentials: false, runtime: false, app_db: true, recipes_db: false, standard_photos: false, other_photos: false },
      applied_labels: ['业务数据'],
      photos_restored: { standard: 0, other: 0 },
      snapshot_ts: '20260901_120000',
      session_invalidated: false,
      merge_failed_rows: 3,
      merge_reports: {
        app_db: {
          total_imported: 10,
          total_failed: 3,
          results: [
            {
              table: 'orders',
              status: 'PARTIAL',
              imported: 10,
              failed: 3,
              errors: [
                { table: 'orders', key: 'mf-1', error: 'NOT NULL constraint failed' },
              ],
            },
          ],
        },
      },
    })
    apiGet.mockResolvedValue({})
    const {
      importState,
      onImportFileChange,
      onPreviewImport,
      onApplyImport,
      onConfirmClick,
      importSuccessModal,
    } = makeHarness()

    onImportFileChange({ name: 'backup.luyunbak' })
    importState.passphrase = 'secret-pass-1'
    await onPreviewImport()
    onApplyImport()
    await onConfirmClick()

    expect(importSuccessModal.show).toBe(true)
    expect(importSuccessModal.message).toContain('3 行没能写入')
    expect(importSuccessModal.message).toContain('orders（mf-1）：NOT NULL constraint failed')
  })

  it('warns when the restored library references photos missing on disk', async () => {
    apiUpload.mockResolvedValueOnce(previewPayload()).mockResolvedValueOnce({
      success: true,
      mode: 'merge',
      applied: { credentials: false, runtime: false, app_db: true, recipes_db: false, standard_photos: false, other_photos: false },
      applied_labels: ['业务数据'],
      photos_restored: { standard: 0, other: 0 },
      photo_consistency: {
        ok: false,
        missing: { standard: ['s1'], other: ['o1', 'o2'] },
        standard_missing: 1,
        other_missing: 2,
        checked_at: '2026-09-01T12:00:00+08:00',
      },
      snapshot_ts: '20260901_120000',
      session_invalidated: false,
    })
    apiGet.mockImplementation((path) => {
      if (path === '/api/backup/points') return Promise.resolve(pointsPayload())
      if (path === '/api/backup/health') return Promise.resolve(healthPayload())
      return Promise.resolve({})
    })
    const {
      importState,
      onImportFileChange,
      onPreviewImport,
      onApplyImport,
      forceContinue,
      onConfirmClick,
      importSuccessModal,
    } = makeHarness()

    onImportFileChange({ name: 'backup.luyunbak' })
    importState.passphrase = 'secret-pass-1'
    await onPreviewImport()
    importState.apply_standard_photos = true
    forceContinue.value = true
    onApplyImport()
    await onConfirmClick()

    expect(importSuccessModal.show).toBe(true)
    expect(importSuccessModal.message).toContain('恢复成功')
    expect(importSuccessModal.message).toContain('1 张标准图')
    expect(importSuccessModal.message).toContain('2 张其它照片')
    expect(importSuccessModal.message).toContain('冷备归档')
  })

  it('rolls back a 本机回滚快照 through the two-step confirm with photo query params', async () => {
    apiGet.mockResolvedValue(pointsPayload({ points: [exportPoint] }))
    apiPost.mockResolvedValue({
      success: true,
      ts: '20260901_100000',
      applied: { app_db: true },
      applied_labels: ['业务数据'],
      photos_restored: { standard: 0, other: 0 },
      snapshot_ts: '20260901_130000',
      session_invalidated: true,
      warnings: [
        '采集状态已回滚，但运行中的采集器没有重读成功（boom）：请重启应用，否则回滚后到重启前的订单可能漏采',
      ],
    })
    const showAlert = vi.fn()
    const {
      loadSnapshots,
      snapshots,
      snapshotsLoading,
      onRollbackSnapshot,
      confirmState,
      confirmChecked,
      confirmReady,
      onConfirmClick,
      rollingBackTs,
    } = useBackupCenter({ showAlert, clearAlert: vi.fn() })

    await loadSnapshots()
    expect(snapshots.value[0].ts).toBe('20260901_100000')
    expect(snapshots.value[0].provenance_label).toBe('更新作业前')
    expect(snapshotsLoading.value).toBe(false)

    onRollbackSnapshot('20260901_100000')
    expect(confirmState.open).toBe(true)
    expect(confirmState.title).toContain('数据回滚')
    expect(confirmState.danger).toBe(true)
    expect(confirmReady.value).toBe(false)

    // 必选项未勾选时确认按钮不可用，也不会发起回滚。
    await onConfirmClick()
    expect(apiPost).not.toHaveBeenCalled()

    confirmChecked.rollback = true
    expect(confirmReady.value).toBe(true)
    await onConfirmClick()

    expect(apiPost).toHaveBeenCalledWith(
      '/api/backup/snapshots/20260901_100000/rollback',
      {},
      {
        apply_standard_photos: true,
        apply_other_photos: true,
        apply_wastage_photos: false,
      },
    )
    expect(confirmState.open).toBe(false)
    expect(rollingBackTs.value).toBe('')
    // 恢复成功但采集器没重读：必须按错误提示，且把「请重启应用」说到操作人眼前。
    expect(showAlert).toHaveBeenCalledWith('error', expect.stringContaining('数据回滚成功'))
    const [, rollbackMessage] = showAlert.mock.calls.at(-1)
    expect(rollbackMessage).toContain('请重启应用')
    expect(rollbackMessage).toContain('采集器没有重读成功')
  })

  it('PG 快照的回滚确认说明业务数据不在范围内', async () => {
    const pgPoint = {
      id: 'snapshot:20260919_051032',
      medium: 'local_snapshot',
      medium_label: '本机回滚快照',
      provenance_label: '更新作业前',
      size_bytes: 87 * 1024 * 1024,
      contents: ['app_pg', 'runtime', 'credentials', 'other_photos'],
      contents_labels: ['业务数据 (PostgreSQL)', '运行配置', '凭据', '其它照片'],
      detail: { ts: '20260919_051032' },
      created_at: '2026-09-19T05:10:34+08:00',
      recoverable: true,
    }
    apiGet.mockResolvedValue(pointsPayload({ points: [pgPoint] }))
    const { loadPoints, onRollbackSnapshot, confirmState, snapshots } = makeHarness()

    await loadPoints()
    onRollbackSnapshot('20260919_051032')

    expect(snapshots.value[0].contents).toContain('app_pg')
    // PG 是整库 pg_restore：标题、代价说明与勾选项都要说清会重建数据库对象
    expect(confirmState.title).toContain('恢复整库数据')
    expect(confirmState.message).toContain('pg_restore')
    const details = confirmState.details.join('；')
    expect(details).toContain('pg_restore --clean')
    expect(details).toContain('需要重新登录后台')
    expect(confirmState.checkboxes[0].label).toContain('重建数据库对象')
  })

  it('escalates a 回滚 whose library references photos missing on disk', async () => {
    apiGet.mockResolvedValue(pointsPayload({ points: [exportPoint] }))
    apiPost.mockResolvedValue({
      success: true,
      ts: '20260901_100000',
      applied: { app_db: true },
      applied_labels: ['业务数据'],
      photos_restored: { standard: 0, other: 0 },
      photo_consistency: {
        ok: false,
        missing: { standard: ['s1'], other: [] },
        standard_missing: 1,
        other_missing: 0,
      },
      snapshot_ts: '20260901_130000',
      session_invalidated: false,
    })
    const showAlert = vi.fn()
    const {
      loadSnapshots,
      onRollbackSnapshot,
      confirmChecked,
      onConfirmClick,
    } = useBackupCenter({ showAlert, clearAlert: vi.fn() })

    await loadSnapshots()
    onRollbackSnapshot('20260901_100000')
    confirmChecked.rollback = true
    await onConfirmClick()

    expect(showAlert).toHaveBeenCalledWith(
      'error',
      expect.stringContaining('1 张标准图'),
    )
  })

  it('saves 保留配置 only after showing the deletion preview', async () => {
    const preview = {
      config: { snapshot_keep: 2, export_keep: 5, cold_keep: 3 },
      snapshot: {
        keep: 2,
        protected: [{ id: 'snapshot:20260901_100000', ts: '20260901_100000', provenance: 'pre_update', provenance_label: '更新作业前', protected: true, reason: '更新前快照，永不自动清理', size_bytes: 10 }],
        delete: [{ id: 'snapshot:20260801_100000', ts: '20260801_100000', provenance: 'manual', provenance_label: '手动', protected: false, size_bytes: 20 }],
        kept: ['20260901_100000'],
      },
      cold: { keep: 3, protected: [], delete: [], kept: [] },
    }
    apiPost.mockResolvedValueOnce({ success: true, preview, plan_token: 'tok-1' })
    const showAlert = vi.fn()
    const {
      retentionForm,
      loadRetention,
      retentionLimits,
      cleanupPreview,
      saveRetention,
      confirmState,
      confirmReady,
      confirmChecked,
      onConfirmClick,
      retentionPreviewSummary,
    } = useBackupCenter({ showAlert, clearAlert: vi.fn() })

    apiGet.mockResolvedValue({
      success: true,
      config: { snapshot_keep: 5, export_keep: 5, cold_keep: 14 },
      limits: { snapshot_keep_default: 5, snapshot_keep_min: 1, snapshot_keep_max: 20, export_keep_default: 5, export_keep_min: 1, export_keep_max: 20, cold_keep_default: 14, cold_keep_min: 1, cold_keep_max: 90 },
      preview,
    })
    await loadRetention()
    expect(retentionForm.snapshot_keep).toBe(5)
    expect(retentionForm.cold_keep).toBe(14)
    expect(retentionLimits.value.snapshot_keep_max).toBe(20)
    expect(cleanupPreview.value.snapshot.delete).toHaveLength(1)

    apiPut.mockResolvedValue({
      success: true,
      config: { snapshot_keep: 2, export_keep: 5, cold_keep: 3 },
      limits: { snapshot_keep_max: 20 },
      cleanup: { preview, deleted: [{ id: 'snapshot:20260801_100000', size_bytes: 20 }], freed_bytes: 20 },
      preview,
    })
    apiGet.mockImplementation((path) => {
      if (path === '/api/backup/points') return Promise.resolve(pointsPayload())
      if (path === '/api/backup/health') return Promise.resolve(healthPayload())
      return Promise.resolve({})
    })

    retentionForm.snapshot_keep = 2
    retentionForm.cold_keep = 3
    await saveRetention()

    expect(apiPost).toHaveBeenLastCalledWith('/api/backup/cleanup/preview', {
      snapshot_keep: 2,
      export_keep: 5,
      cold_keep: 3,
    })
    expect(retentionPreviewSummary.value.snapshotDelete).toBe(1)
    expect(apiPut).not.toHaveBeenCalled()
    expect(confirmState.open).toBe(true)
    expect(confirmState.details.join(' ')).toContain('本机回滚快照 1 份')

    // 保存不再删东西：无需勾选不可逆确认，直接可以保存
    expect(confirmState.checkboxes).toEqual([])
    expect(confirmReady.value).toBe(true)
    await onConfirmClick()

    expect(apiPut).toHaveBeenCalledWith('/api/backup/retention', {
      snapshot_keep: 2,
      export_keep: 5,
      cold_keep: 3,
    })
    expect(retentionForm.snapshot_keep).toBe(2)
    expect(showAlert).toHaveBeenCalledWith('success', expect.stringContaining('保留配置已保存'))
  })

  it('runs 清理 through the two-step confirm and surfaces protected reasons', async () => {
    const preview = {
      config: { snapshot_keep: 5, cold_keep: 14 },
      snapshot: {
        keep: 5,
        protected: [{ id: 'snapshot:20260901_100000', ts: '20260901_100000', protected: true, reason: '更新前快照，永不自动清理', provenance_label: '更新作业前' }],
        delete: [],
        kept: [],
      },
      cold: {
        keep: 14,
        protected: [{ id: 'cold:20260901_080000', ts: '20260901_080000', protected: true, reason: '最近一份备份点，永不自动清理' }],
        delete: [{ id: 'cold:20260701_080000', ts: '20260701_080000', protected: false, size_bytes: 64 }],
        kept: [],
      },
    }
    apiGet.mockResolvedValue({ success: true, config: { snapshot_keep: 5, cold_keep: 14 }, limits: {}, preview })
    apiPost.mockImplementation(async (url) => {
      if (url === '/api/backup/cleanup/preview') return { success: true, preview, plan_token: 'tok-1' }
      if (url === '/api/backup/cleanup') {
        return { success: true, plan_token: 'tok-1', preview, deleted: [{ id: 'cold:20260701_080000', size_bytes: 64 }], freed_bytes: 64 }
      }
      throw new Error('没用到的 POST：' + url)
    })
    const showAlert = vi.fn()
    const { loadRetention, runCleanup, confirmState, confirmChecked, confirmReady, onConfirmClick, cleaningUp } =
      useBackupCenter({ showAlert, clearAlert: vi.fn() })

    await loadRetention()
    await runCleanup()

    expect(confirmState.open).toBe(true)
    expect(confirmState.danger).toBe(true)
    expect(confirmState.details.join(' ')).toContain('冷备：删除 1 份')
    expect(confirmReady.value).toBe(false)
    confirmChecked.cleanup = true
    await onConfirmClick()

    expect(apiPost).toHaveBeenLastCalledWith('/api/backup/cleanup', { plan_token: 'tok-1' })
    expect(cleaningUp.value).toBe(false)
    expect(showAlert).toHaveBeenCalledWith('success', expect.stringContaining('已清理 1 个备份点'))
  })

  it('uses the two-step confirm instead of window.confirm', async () => {
    const fs = await import('node:fs')
    const path = await import('node:path')
    const source = fs.readFileSync(
      path.resolve(process.cwd(), 'src/composables/useBackupCenter.js'),
      'utf8',
    )
    expect(source).not.toMatch(/window\.confirm/)
    expect(source).toMatch(/function requestConfirm/)
  })

  // 「恢复整库数据」是全站最危险的一个动作：确认框里必须能读到**具体哪一份快照**。
  // 快照标识在备份点里有两个来源（detail.ts / id 的 snapshot: 前缀），只认顶层 ts 时，
  // 从列表点进来的那份会渲染成「替换为本机回滚快照 undefined 的内容」——用户看不到
  // 自己要覆盖成什么，却已经勾了「我确认」。
  it('确认框里的快照标识来自 detail.ts，不会渲染成 undefined', async () => {
    const pgPoint = {
      id: 'snapshot:20260919_051032',
      medium: 'local_snapshot',
      medium_label: '本机回滚快照',
      provenance_label: '更新作业前',
      contents: ['app_pg', 'runtime'],
      contents_labels: ['业务数据 (PostgreSQL)', '运行配置'],
      // 注意：**没有**顶层 ts —— 后端 list_snapshots 只给 detail.ts。
      detail: { ts: '20260919_051032', files: ['app.pgdump'] },
      created_at: '2026-09-19T05:10:34+08:00',
      recoverable: true,
      basic_check: { ok: true, messages: [] },
      photos: {},
      missing: [],
    }
    apiGet.mockResolvedValue(pointsPayload({ points: [pgPoint] }))
    const { loadPoints, onRollbackSnapshot, confirmState } = makeHarness()

    await loadPoints()
    onRollbackSnapshot(pgPoint)

    expect(confirmState.message).toContain('20260919_051032')
    expect(confirmState.message).not.toContain('undefined')
    expect(confirmState.details.join('；')).toContain('目标本机回滚快照：20260919_051032')
    expect(confirmState.details.join('；')).not.toContain('undefined')
  })

  it('只给 id（snapshot:<ts>）的快照也认得出标识', async () => {
    const bare = {
      id: 'snapshot:20260919_051032',
      medium: 'local_snapshot',
      contents: ['app_pg'],
      contents_labels: ['业务数据 (PostgreSQL)'],
      recoverable: true,
    }
    apiGet.mockResolvedValue(pointsPayload({ points: [bare] }))
    const { loadPoints, onRollbackSnapshot, confirmState } = makeHarness()

    await loadPoints()
    onRollbackSnapshot(bare)

    expect(confirmState.message).toContain('20260919_051032')
    expect(confirmState.message).not.toContain('undefined')
  })

  // 取不到标识时不能"照常弹框、把 undefined 拼进 URL"：后端 404，而用户已经勾了
  // 那个不可撤销的确认项。宁可什么都不做，并说清为什么。
  it('标识无法确定时拒绝开始回滚，并给出原因', () => {
    const showAlert = vi.fn()
    const { onRollbackSnapshot, confirmState } = useBackupCenter({
      showAlert,
      clearAlert: vi.fn(),
    })

    onRollbackSnapshot({ medium: 'local_snapshot', contents: ['app_pg'] })
    expect(confirmState.open).toBe(false)
    expect(showAlert).toHaveBeenCalledWith('error', expect.stringContaining('无法确定'))

    onRollbackSnapshot(undefined)
    expect(confirmState.open).toBe(false)
  })

  it('resolveSnapshotTs 认 detail.ts / ts / id 三种来源，形状不对一律返回空串', async () => {
    const { resolveSnapshotTs } = await import('../useBackupCenter.js')
    expect(resolveSnapshotTs({ detail: { ts: '20260919_051032' } })).toBe('20260919_051032')
    expect(resolveSnapshotTs({ ts: '20260919_051032' })).toBe('20260919_051032')
    expect(resolveSnapshotTs({ id: 'snapshot:20260919_051032' })).toBe('20260919_051032')
    // 旧快照目录名不是 YYYYMMDD_HHMMSS 时不能拿来拼 URL
    expect(resolveSnapshotTs({ id: 'snapshot:snap-2026-09-19' })).toBe('')
    expect(resolveSnapshotTs({})).toBe('')
    expect(resolveSnapshotTs(null)).toBe('')
  })
})
