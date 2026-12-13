import { computed, getCurrentInstance, onUnmounted, ref } from 'vue'
import { api } from '../api/client'

const DEGRADED_REASON_LABELS = {
  missing_manifest: '本机缺少版本清单（非发行包安装）',
  invalid_manifest: '版本清单无效或无法解析',
  inconsistent: '本机版本清单与远端同 tag 发行版不一致',
  // Legacy git-era codes (preflight / older payloads).
  not_on_tag: '当前不在精确 git tag 上',
  dirty: '工作区有未提交改动',
  git_unavailable: '无法读取本机 git 状态',
}

export const STAGE_LABELS = {
  idle: '空闲',
  queued: '已排队',
  backing_up: '正在备份',
  fetching_bundle: '正在下载发行包',
  installing: '正在安装发行包',
  syncing_deps: '正在同步依赖',
  applying_migrations: '正在应用数据库迁移',
  restarting: '已切换、重启中',
  succeeded: '已成功',
  succeeded_but_unhealthy: '已切换但未健康',
  failed: '已失败',
  // Legacy ADR 0010 stages (in-flight cutover / older payloads).
  fetching: '正在拉取代码',
  installing_assets: '正在安装前端资产',
}

const IN_PROGRESS = new Set([
  'queued',
  'backing_up',
  'fetching_bundle',
  'installing',
  'syncing_deps',
  'applying_migrations',
  'restarting',
  'fetching',
  'installing_assets',
])

/**
 * 需要页面持续做健康确认（带冷却自动重检）的阶段。
 *
 * 只有 `restarting`（已切换、重启中）需要自动重检：主服务还在恢复时页面应自己
 * 刷新，而不是让管理员狂点。`succeeded_but_unhealthy` 是终态——宽限期已过、
 * 结论已定，只保留手动「重新检测」与「回到上一版本」，不自动重试也不自动回滚。
 */
const HEALTH_PENDING = new Set(['restarting'])

/**
 * 未健康（`succeeded_but_unhealthy`）时给操作者的「下一步」清单。
 *
 * 这个面板只在主服务活着时打得开，而最典型的病根恰恰是**主服务起不来**
 * （没配 `REDIS_URL` → lifespan 直接抛错，`StartLimitBurst=5` 用尽后 unit 进
 * failed，此后 `systemctl start` / `restart` 都会被拒绝）。操作者那时看不到本页，
 * 所以宿主机路径必须写进清单：先 `reset-failed`，再判「改环境」还是「回退版本」。
 */
export const UNHEALTHY_NEXT_STEPS = [
  '本页打不开、或 systemctl status luyun 显示 failed：先在宿主机执行 '
    + 'sudo systemctl reset-failed luyun.service，再 sudo systemctl start luyun.service'
    + '（失败计数用尽后 start / restart 都会被拒绝）。',
  '看原因：journalctl -u luyun -n 100 --no-pager 与本页日志；缺 REDIS_URL、'
    + 'POSTGRES_DSN 写错这类环境问题，改好 deploy/env.production 重启即可，不必回退版本。',
  '新版本自身起不来才回退：点上面的「回到上一版本」重装旧发行包；页面打不开时按 '
    + 'deploy/README.md 的「更新后起不来」在 SSH 上换回保留的上一版应用树。',
]

const DEFAULT_POLL_INTERVAL_MS = 2000
/**
 * 下载发行包阶段的附加轮询间隔：常规 2s 只够看到阶段切换，看不到速率怎么变；
 * 那段（弱网门店可达几分钟）单独每 500ms 拉一次 `/job`，出进度条才有意义。
 */
const DOWNLOAD_POLL_INTERVAL_MS = 500
const DEFAULT_RECHECK_INTERVAL_MS = 10_000
const RECHECK_TICK_MS = 1000

/** 正式发行版目录默认直接列出多少个（其余进「展开」区）。 */
export const RELEASE_PREVIEW_LIMIT = 3

/** Human-readable label for Version Check degraded_reason codes. */
export function degradedReasonLabel(reason) {
  if (!reason) return ''
  return DEGRADED_REASON_LABELS[reason] || String(reason)
}

export function stageLabel(stage) {
  if (!stage) return ''
  return STAGE_LABELS[stage] || String(stage)
}

/**
 * Setup page —「系统更新」Version Check + Apply Update + job polling.
 *
 * 更新成功拆成两个事实：作业只负责「已切换发行包并发出重启」，健康确认由这里
 * 轮询 `/job` 与 `/job/health-check` 完成。`succeeded_but_unhealthy` 是终态之一，
 * 页面给出「看日志 / 重新检测 / 回到上一版本」三条出路，绝不自动重试或自动回滚。
 *
 * @param {{
 *   showAlert: Function,
 *   clearAlert: Function,
 *   pollIntervalMs?: number,
 *   recheckIntervalMs?: number,
 * }} opts
 */
export function useSystemUpdate({
  showAlert,
  clearAlert,
  pollIntervalMs = DEFAULT_POLL_INTERVAL_MS,
  recheckIntervalMs = DEFAULT_RECHECK_INTERVAL_MS,
}) {
  const versionCheck = ref(null)
  const versionLoading = ref(false)

  const githubConfig = ref(null)
  const githubLoading = ref(false)
  const githubSaving = ref(false)
  const githubForm = ref({
    token: '',
    clear_token: false,
  })

  const selectedTag = ref('')
  const confirmOpen = ref(false)
  const peakOverride = ref(false)
  const needsPeakOverride = ref(false)
  const discardLocalChanges = ref(false)
  const applying = ref(false)

  const job = ref(null)
  const jobLogTail = ref('')
  const jobPolling = ref(false)
  const cancelling = ref(false)
  let pollTimer = null
  /** 下载阶段的附加快速轮询（一次性 setTimeout 链，随 stopPolling 一起清）。 */
  let fastPollTimer = null

  /** 健康确认：手动重检的结果与状态。 */
  const healthChecking = ref(false)
  const healthCheckError = ref('')
  /** 冷却自动重检：只在 restarting / succeeded_but_unhealthy 时运行。 */
  const autoRecheckEnabled = ref(true)
  const recheckIn = ref(0)
  let recheckTimer = null
  let recheckCooldownUntil = 0

  /** 更新历史（旁路 JSON，默认 30 条，时间倒序）。 */
  const historyEntries = ref([])
  const historyLoading = ref(false)
  const historyError = ref('')

  /** 本机离线发行包：上传成功只入库，不动正在运行的应用；应用要再点一次。 */
  const localReleases = ref([])
  const localMeta = ref(null)
  const localLoading = ref(false)
  const localUploading = ref(false)
  const localProgress = ref(null)
  const localError = ref('')
  const localNotice = ref('')
  const localApplying = ref(false)
  const localDeleting = ref('')

  const updateAvailable = computed(() => !!versionCheck.value?.update_available)
  const jobStageLabel = computed(() => stageLabel(job.value?.stage))
  const jobInProgress = computed(() => IN_PROGRESS.has(job.value?.stage))
  const canCancelJob = computed(
    () =>
      jobInProgress.value
      && !cancelling.value
      && !applying.value
      && !job.value?.cancel_requested,
  )

  // 正式发行版目录默认只列最新几个（后端已按新→旧排序），其余折叠展开。
  const releases = computed(() =>
    (Array.isArray(versionCheck.value?.releases) ? versionCheck.value.releases : []))
  const visibleReleases = computed(() => releases.value.slice(0, RELEASE_PREVIEW_LIMIT))
  const hiddenReleases = computed(() => releases.value.slice(RELEASE_PREVIEW_LIMIT))
  /** 折叠区里是否含当前安装版本：回滚时最关心的就是它在哪一段。 */
  const hiddenReleasesHasInstalled = computed(() => {
    const installed = versionCheck.value?.installed_tag
    if (!installed) return false
    return hiddenReleases.value.some((release) => release?.tag === installed)
  })

  /** 已切换发行包并发出重启，但健康确认还没通过。 */
  const unhealthy = computed(() => job.value?.stage === 'succeeded_but_unhealthy')
  const healthPending = computed(() => HEALTH_PENDING.has(job.value?.stage))
  const autoRecheckActive = computed(
    () => autoRecheckEnabled.value && healthPending.value,
  )
  /** 未健康时页面要一并给出「为什么」与「日志在哪」。 */
  const healthDetailView = computed(() => {
    if (!job.value) return null
    return {
      stage: job.value.stage,
      stageLabel: stageLabel(job.value.stage),
      healthDetail: job.value.health_detail || '',
      logPath: job.value.log_path || '',
      targetTag: job.value.target_tag || '',
      previousRef: job.value.previous_ref || '',
      restartRequestedAt: job.value.restart_requested_at || null,
      healthConfirmedAt: job.value.health_confirmed_at || null,
      startupId: job.value.startup_id || null,
      error: job.value.error || '',
    }
  })

  /** 展示用的「回退点」：可能是 tag，本机身份缺 tag 时也可能是 commit（仅供排查）。 */
  const previousRef = computed(() => job.value?.previous_ref || '')
  /**
   * 可回退目标：apply 只接受 GitHub 正式发行 tag。previous_ref 若是 commit，
   * 点了必然 400，所以只有后端给出 previous_tag 时才给「回到上一版本」入口。
   */
  const previousTag = computed(() => job.value?.previous_tag || '')
  const canRollbackToPrevious = computed(
    () => !!previousTag.value && !applying.value && !jobInProgress.value,
  )

  function applyJobPayload(data) {
    job.value = data?.job || null
    if (typeof data?.log_tail === 'string') {
      jobLogTail.value = data.log_tail
    }
  }

  /** 上一次成功更新（历史时间倒序，第一条成功即最近一次）。 */
  const lastSuccessEntry = computed(
    () => historyEntries.value.find((entry) => entry?.result === 'succeeded') || null,
  )
  /** 最近一次成功之后失败（含健康确认失败）过几次。 */
  const failureCount = computed(() => {
    const entries = historyEntries.value
    const lastSuccessIndex = entries.findIndex((entry) => entry?.result === 'succeeded')
    const window = lastSuccessIndex < 0 ? entries : entries.slice(0, lastSuccessIndex)
    return window.filter((entry) => entry?.result !== 'succeeded').length
  })

  const preflight = computed(() => versionCheck.value?.preflight || null)
  const preflightChecks = computed(() => preflight.value?.checks || [])
  const healthyRuntime = computed(() => !!preflight.value?.healthy_runtime)
  const discardLocalChangesAllowed = computed(
    () => !!preflight.value?.discard_local_changes_allowed,
  )
  /** Hide Apply when this is not a healthy Runtime Instance. */
  const canShowApply = computed(() => {
    if (!versionCheck.value) return false
    if (!preflight.value) return true
    return !!preflight.value.healthy_runtime
  })
  /** Enable Apply when preflight allows, or dirty override is checked. */
  const applyEnabled = computed(() => {
    if (!canShowApply.value || applying.value || jobInProgress.value) return false
    const pf = preflight.value
    if (!pf) return true
    if (pf.apply_allowed) return true
    return !!pf.discard_local_changes_allowed && !!discardLocalChanges.value
  })

  /** 营业高峰：后端在版本检测里预先告知，勾选项据此提前出现。 */
  const peakHoursActive = computed(() => !!versionCheck.value?.peak_hours?.active)
  /** 高峰时先展示覆盖项；被 409 拦下后仍要保留它，别让勾选瞬间消失。 */
  const showPeakOverride = computed(
    () => peakHoursActive.value || needsPeakOverride.value,
  )
  const peakBlocked = computed(
    () => showPeakOverride.value && !peakOverride.value,
  )

  const statusSummary = computed(() => {
    const vc = versionCheck.value
    if (!vc) return ''
    // 目录没读到 ≠ 已是最新：断网/限流时 latest_tag 为空、update_available 为 false，
    // 若照旧报「已是最新正式发行版」，管理员会漏掉真实更新。
    if (vc.catalogue_ok === false) {
      return '无法访问发行目录，版本对比不可用'
    }
    if (vc.degraded) {
      return '已装身份异常，版本检测结果仅供参考'
    }
    if (vc.update_available) {
      return '有可用更新'
    }
    return '已是最新正式发行版'
  })

  function stopPolling() {
    if (pollTimer != null) {
      clearInterval(pollTimer)
      pollTimer = null
    }
    if (fastPollTimer != null) {
      clearTimeout(fastPollTimer)
      fastPollTimer = null
    }
    jobPolling.value = false
  }

  /**
   * 下载发行包时的附加轮询：500ms 一次，只为让进度条与速率看起来是连续的。
   *
   * 只在下一次拉取**成功**且仍处于 fetching_bundle 时续链 —— 主服务正在重启时
   * 请求会失败，那时刻不该以 500ms 频率去捅一个还没起来的服务，交给常规 2s 轮询。
   */
  function scheduleFastPoll() {
    if (fastPollTimer != null) return
    fastPollTimer = setTimeout(async () => {
      fastPollTimer = null
      if (!jobPolling.value) return
      const ok = await pollJobOnce()
      if (ok && jobPolling.value && job.value?.stage === 'fetching_bundle') {
        scheduleFastPoll()
      }
    }, DOWNLOAD_POLL_INTERVAL_MS)
  }

  function stopAutoRecheck() {
    if (recheckTimer != null) {
      clearInterval(recheckTimer)
      recheckTimer = null
    }
    recheckIn.value = 0
  }

  /** 冷却自动重检：只重跑就绪检查，不重试更新、不回滚。 */
  function startAutoRecheck() {
    if (recheckTimer != null) return
    recheckCooldownUntil = Date.now() + recheckIntervalMs
    recheckIn.value = Math.round(recheckIntervalMs / RECHECK_TICK_MS)
    recheckTimer = setInterval(() => {
      if (!autoRecheckEnabled.value || !healthPending.value) {
        stopAutoRecheck()
        return
      }
      const remaining = recheckCooldownUntil - Date.now()
      recheckIn.value = Math.max(0, Math.ceil(remaining / RECHECK_TICK_MS))
      if (remaining <= 0) {
        recheckCooldownUntil = Date.now() + recheckIntervalMs
        recheckIn.value = Math.round(recheckIntervalMs / RECHECK_TICK_MS)
        runHealthCheck()
      }
    }, RECHECK_TICK_MS)
  }

  /**
   * 就绪检查（POST /job/health-check）：作业会在这次调用里落成 succeeded 或
   * succeeded_but_unhealthy。unhealthy 不弹成功提示，交给页面持续展示。
   */
  async function runHealthCheck() {
    healthChecking.value = true
    healthCheckError.value = ''
    try {
      const data = await api.post('/api/release-update/job/health-check', {})
      applyJobPayload(data)
      const stage = job.value?.stage
      if (stage === 'succeeded') {
        stopPolling()
        stopAutoRecheck()
        showAlert('success', `应用更新成功：${job.value.target_tag || ''}`)
        // 已切到新版本：版本卡不应还显示旧 installed_tag。
        void loadVersionCheck()
        return 'succeeded'
      }
      if (stage === 'succeeded_but_unhealthy') {
        stopPolling()
        return 'succeeded_but_unhealthy'
      }
      if (stage === 'failed') {
        stopPolling()
        stopAutoRecheck()
        const reason = job.value?.error || '未知错误'
        const log = job.value?.log_path ? `（日志：${job.value.log_path}）` : ''
        showAlert('error', `应用更新失败：${reason}${log}`)
        return 'failed'
      }
      return stage
    } catch (err) {
      healthCheckError.value = err.message || '就绪检查失败'
      return null
    } finally {
      healthChecking.value = false
      // 终态后不再需要冷却倒计时。
      if (!healthPending.value) stopAutoRecheck()
    }
  }

  /** 「重新检测」按钮：清掉旧提示后立刻做一次就绪检查。 */
  function recheckHealth() {
    clearAlert()
    return runHealthCheck()
  }

  /** @returns {Promise<boolean>} 这次拉取是否成功（失败时调用方不该加密轮询节奏）。 */
  async function pollJobOnce() {
    try {
      const data = await api.get('/api/release-update/job', null, null, 'no-store')
      applyJobPayload(data)
      const stage = job.value?.stage
      if (stage === 'succeeded') {
        stopPolling()
        stopAutoRecheck()
        showAlert('success', `应用更新成功：${job.value.target_tag || ''}`)
        // 已切到新版本：版本卡不应还显示旧 installed_tag。
        void loadVersionCheck()
        return true
      }
      if (stage === 'succeeded_but_unhealthy') {
        // 已切换但健康确认未通过：终态，保留日志与回退点，等操作者决定。
        stopPolling()
        stopAutoRecheck()
        return true
      }
      if (stage === 'failed') {
        stopPolling()
        stopAutoRecheck()
        const reason = job.value?.error || '未知错误'
        const log = job.value?.log_path ? `（日志：${job.value.log_path}）` : ''
        showAlert('error', `应用更新失败：${reason}${log}`)
        return true
      }
      // restarting 不是成功：继续轮询，并准备好冷却自动重检。
      if (stage === 'restarting' && autoRecheckActive.value) {
        startAutoRecheck()
      }
      // 下载发行包：切到 500ms 的附加轮询，让进度与速率连续可见。
      if (stage === 'fetching_bundle') scheduleFastPoll()
      return true
    } catch (_) {
      // Brief main-service restart: keep polling until success/failure.
      return false
    }
  }

  function startPolling() {
    stopPolling()
    jobPolling.value = true
    pollTimer = setInterval(() => {
      pollJobOnce()
    }, pollIntervalMs)
    // Kick once immediately.
    pollJobOnce()
    if (autoRecheckActive.value) startAutoRecheck()
  }

  async function loadGithubConfig() {
    githubLoading.value = true
    try {
      const data = await api.get('/api/release-update/github-config', null, null, 'no-store')
      githubConfig.value = data
      githubForm.value = {
        token: '',
        clear_token: false,
      }
    } catch (err) {
      githubConfig.value = null
      showAlert('error', '加载 GitHub 配置失败：' + err.message)
    } finally {
      githubLoading.value = false
    }
  }

  async function saveGithubConfig() {
    if (githubSaving.value) return
    clearAlert()
    githubSaving.value = true
    try {
      const body = {
        clear_token: !!githubForm.value.clear_token,
      }
      const token = (githubForm.value.token || '').trim()
      if (token) body.token = token
      const data = await api.put('/api/release-update/github-config', body)
      githubConfig.value = data
      githubForm.value.token = ''
      githubForm.value.clear_token = false
      showAlert('success', 'GitHub 配置已保存（立即生效，无需重启）')
      // Re-run Version Check with the new credentials.
      await loadVersionCheck()
    } catch (err) {
      showAlert('error', '保存 GitHub 配置失败：' + err.message)
    } finally {
      githubSaving.value = false
    }
  }

  async function loadVersionCheck() {
    versionLoading.value = true
    try {
      const data = await api.get('/api/release-update/version-check', null, null, 'no-store')
      versionCheck.value = data
      if (!data?.preflight?.discard_local_changes_allowed) {
        discardLocalChanges.value = false
      }
    } catch (err) {
      versionCheck.value = null
      discardLocalChanges.value = false
      showAlert('error', '版本检测失败：' + err.message)
    } finally {
      versionLoading.value = false
    }
  }

  function refreshVersionCheck() {
    clearAlert()
    return loadVersionCheck()
  }

  async function loadJobStatus() {
    try {
      const data = await api.get('/api/release-update/job', null, null, 'no-store')
      applyJobPayload(data)
      if (jobInProgress.value) {
        startPolling()
      } else if (healthPending.value && autoRecheckActive.value) {
        startAutoRecheck()
      }
    } catch (_) {
      // ignore — section may open while service is restarting
    }
  }

  async function loadHistory() {
    historyLoading.value = true
    historyError.value = ''
    try {
      const data = await api.get('/api/release-update/history', null, null, 'no-store')
      historyEntries.value = Array.isArray(data?.entries) ? data.entries : []
    } catch (err) {
      historyError.value = err.message || '加载失败'
      historyEntries.value = []
    } finally {
      historyLoading.value = false
    }
  }

  /** 后端 detail 可能是 {code,message}（本地导入/应用统一这种形状），也可能是字符串。 */
  function localFailureMessage(err, fallback) {
    const detail = err?.detail
    if (typeof detail === 'string' && detail) return detail
    if (detail && typeof detail.message === 'string' && detail.message) return detail.message
    return err?.message || fallback
  }

  /** 拉取本机已经导入的版本；失败只落在面板内，不抢顶部/作业提示条。 */
  async function loadLocalReleases({ quiet = false } = {}) {
    if (!quiet) localLoading.value = true
    try {
      const data = await api.get('/api/release-update/local/releases', null, null, 'no-store')
      localMeta.value = data || null
      localReleases.value = Array.isArray(data?.versions) ? data.versions : []
      localError.value = ''
    } catch (err) {
      localReleases.value = []
      localMeta.value = null
      localError.value = localFailureMessage(err, '无法读取本机发行包列表')
    } finally {
      if (!quiet) localLoading.value = false
    }
  }

  /** 上传 + 服务端完整校验；成功只入库，不启动更新作业。 */
  async function importLocalRelease(bundleFile, checksumsFile, onProgress) {
    if (localUploading.value) return null
    localError.value = ''
    localNotice.value = ''
    if (!bundleFile || !checksumsFile) {
      localError.value = '请同时选择发行包与 SHA256SUMS 文件'
      return null
    }
    const form = new FormData()
    form.append('bundle', bundleFile, bundleFile.name)
    form.append('checksums', checksumsFile, checksumsFile.name)
    localUploading.value = true
    localProgress.value = { loaded: 0, total: bundleFile.size || 0, percent: 0, done: false }
    try {
      const data = await api.upload(
        '/api/release-update/local/releases/import',
        form,
        (progress) => {
          localProgress.value = progress
          if (typeof onProgress === 'function') onProgress(progress)
        },
        { timeoutMs: 30 * 60 * 1000 },
      )
      localReleases.value = Array.isArray(data?.versions) ? data.versions : localReleases.value
      localNotice.value = `已导入 ${data?.release?.version || bundleFile.name}，尚未安装；确认无误后再点「应用此版本」。`
      return data?.release || null
    } catch (err) {
      localError.value = localFailureMessage(err, '导入本地发行包失败')
      return null
    } finally {
      localUploading.value = false
      localProgress.value = null
    }
  }

  /** 应用已导入版本：只提交意图并启动作业，真正切换在 oneshot 里完成。 */
  async function applyLocalRelease(version, { peakOverride = false, discardLocalChanges = false } = {}) {
    if (localApplying.value) return false
    localError.value = ''
    localNotice.value = ''
    localApplying.value = true
    try {
      const data = await api.post('/api/release-update/local/releases/apply', {
        version,
        peak_override: !!peakOverride,
        discard_local_changes: !!discardLocalChanges,
      })
      applyJobPayload(data)
      localNotice.value = `已开始应用 ${version}；可在下方「更新作业进度」查看结果。`
      startPolling()
      void loadLocalReleases({ quiet: true })
      return true
    } catch (err) {
      localError.value = localFailureMessage(err, '应用本地发行包失败')
      return false
    } finally {
      localApplying.value = false
    }
  }

  async function deleteLocalRelease(version) {
    if (localDeleting.value) return false
    localError.value = ''
    localNotice.value = ''
    localDeleting.value = version
    try {
      const data = await api.delete(
        `/api/release-update/local/releases/${encodeURIComponent(version)}`,
      )
      localReleases.value = Array.isArray(data?.versions) ? data.versions : []
      localNotice.value = `已删除本机版本 ${version}`
      return true
    } catch (err) {
      localError.value = localFailureMessage(err, '删除本地发行包失败')
      return false
    } finally {
      localDeleting.value = ''
    }
  }

  async function cancelJob() {
    if (!canCancelJob.value) return
    clearAlert()
    cancelling.value = true
    try {
      const data = await api.post('/api/release-update/job/cancel', {})
      job.value = data.job || null
      if (typeof data.log_tail === 'string') {
        jobLogTail.value = data.log_tail
      }
      if (IN_PROGRESS.has(job.value?.stage)) {
        startPolling()
        showAlert('info', '已请求终止更新，等待作业收尾…')
      } else {
        stopPolling()
        const forced = data.forced ? '（强制收尾；若已切树请再 Apply 回退点）' : ''
        showAlert('success', `更新作业已终止${forced}`)
      }
    } catch (err) {
      const detail = err.detail
      const msg = typeof detail === 'string'
        ? detail
        : (detail && detail.message) || err.message
      showAlert('error', '终止更新失败：' + msg)
    } finally {
      cancelling.value = false
    }
  }

  function openApplyConfirm(tag) {
    selectedTag.value = tag
    confirmOpen.value = true
    needsPeakOverride.value = false
    peakOverride.value = false
    // Keep discard choice if operator already confirmed for a dirty tree.
    if (!discardLocalChangesAllowed.value) {
      discardLocalChanges.value = false
    }
  }

  function cancelApplyConfirm() {
    confirmOpen.value = false
  }

  /**
   * 回到上一版本：复用既有「应用更新」确认与预检，不新开更新通道。
   * 目标必须是正式发行 tag（previous_tag）；只有 commit 时没有可回退的入口。
   */
  function rollbackToPrevious() {
    if (!previousTag.value) return
    openApplyConfirm(previousTag.value)
  }

  async function confirmApply() {
    if (!selectedTag.value || applying.value) return
    clearAlert()
    applying.value = true
    try {
      const data = await api.post('/api/release-update/apply', {
        target_tag: selectedTag.value,
        peak_override: !!peakOverride.value,
        discard_local_changes: !!discardLocalChanges.value,
      })
      job.value = data.job || null
      needsPeakOverride.value = false
      confirmOpen.value = false
      showAlert('success', `已开始应用更新：${selectedTag.value}`)
      startPolling()
    } catch (err) {
      const detail = err.detail
      if (err.status === 409 && detail && detail.reason === 'peak_hours') {
        needsPeakOverride.value = true
        showAlert('error', detail.message || '当前处于营业高峰时段，请确认后勾选覆盖再试')
        return
      }
      if (err.status === 409 && detail && detail.reason === 'dirty_tree') {
        showAlert('error', detail.message || '部署目录有本地改动，请确认丢弃后再试')
        return
      }
      if (err.status === 409 && detail && detail.reason === 'preflight') {
        showAlert('error', detail.message || '更新环境自检未通过，无法应用更新')
        return
      }
      const msg = typeof detail === 'string'
        ? detail
        : (detail && detail.message) || err.message
      showAlert('error', '启动应用更新失败：' + msg)
    } finally {
      applying.value = false
    }
  }

  if (getCurrentInstance()) {
    onUnmounted(() => {
      stopPolling()
      stopAutoRecheck()
    })
  }

  return {
    stopPolling,
    versionCheck,
    visibleReleases,
    hiddenReleases,
    hiddenReleasesHasInstalled,
    versionLoading,
    updateAvailable,
    statusSummary,
    loadVersionCheck,
    refreshVersionCheck,
    githubConfig,
    githubLoading,
    githubSaving,
    githubForm,
    loadGithubConfig,
    saveGithubConfig,
    degradedReasonLabel,
    selectedTag,
    confirmOpen,
    peakOverride,
    needsPeakOverride,
    peakHoursActive,
    showPeakOverride,
    peakBlocked,
    discardLocalChanges,
    discardLocalChangesAllowed,
    preflight,
    preflightChecks,
    healthyRuntime,
    canShowApply,
    applyEnabled,
    applying,
    openApplyConfirm,
    cancelApplyConfirm,
    confirmApply,
    job,
    jobLogTail,
    jobPolling,
    jobStageLabel,
    jobInProgress,
    canCancelJob,
    cancelling,
    cancelJob,
    loadJobStatus,
    // 健康确认（succeeded_but_unhealthy）
    unhealthy,
    healthPending,
    unhealthyNextSteps: UNHEALTHY_NEXT_STEPS,
    healthDetailView,
    healthChecking,
    healthCheckError,
    recheckHealth,
    recheckIn,
    autoRecheckEnabled,
    autoRecheckActive,
    startAutoRecheck,
    stopAutoRecheck,
    // 版本回滚入口
    previousRef,
    previousTag,
    canRollbackToPrevious,
    rollbackToPrevious,
    // 更新历史
    historyEntries,
    historyLoading,
    historyError,
    loadHistory,
    // 本机离线发行包（上传只入库，应用另点一次）
    localReleases,
    localMeta,
    localLoading,
    localUploading,
    localProgress,
    localError,
    localNotice,
    localApplying,
    localDeleting,
    loadLocalReleases,
    importLocalRelease,
    applyLocalRelease,
    deleteLocalRelease,
    lastSuccessEntry,
    failureCount,
    stageLabel,
    STAGE_LABELS,
  }
}
