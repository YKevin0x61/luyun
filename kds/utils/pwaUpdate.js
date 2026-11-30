const CONTROLLER_CHANGE_TIMEOUT_MS = 3000
const INSTALL_TIMEOUT_MS = 12000
const UPDATE_TIMEOUT_MS = 3000
const ACTIVATION_POLL_MS = 250

export function isSecurePwaContext(
  locationRef = globalThis.location,
  serviceWorker = globalThis.navigator?.serviceWorker,
) {
  if (!locationRef || !serviceWorker) return false
  if (locationRef.protocol === 'https:') return true
  return ['localhost', '127.0.0.1', '[::1]', '::1'].includes(locationRef.hostname)
}

/** 给一个 promise 加超时；超时或失败都 resolve(null)，调用方按「没等到」处理。 */
function withTimeout(promise, timeoutMs, setTimer, clearTimer) {
  return new Promise((resolve) => {
    let settled = false
    const timer = setTimer(() => {
      if (settled) return
      settled = true
      resolve(null)
    }, timeoutMs)

    Promise.resolve(promise).then(
      (value) => {
        if (settled) return
        settled = true
        clearTimer(timer)
        resolve(value)
      },
      () => {
        if (settled) return
        settled = true
        clearTimer(timer)
        resolve(null)
      },
    )
  })
}

export function createPwaUpdateController({
  serviceWorker = globalThis.navigator?.serviceWorker,
  locationRef = globalThis.location,
  swUrl = '/kds/sw.js',
  scope = '/kds/',
  confirmApply = async () => true,
  reload = () => globalThis.location?.reload(),
  controllerChangeTimeoutMs = CONTROLLER_CHANGE_TIMEOUT_MS,
  installTimeoutMs = INSTALL_TIMEOUT_MS,
  updateTimeoutMs = UPDATE_TIMEOUT_MS,
  activationPollMs = ACTIVATION_POLL_MS,
  setTimer = setTimeout,
  clearTimer = clearTimeout,
  setIntervalFn = setInterval,
  clearIntervalFn = clearInterval,
} = {}) {
  const listeners = new Set()
  const state = {
    visible: false,
    applying: false,
    error: '',
  }
  let initialized = false
  let registration = null
  let refreshAvailable = false
  let dismissed = false

  function snapshot() {
    return { ...state }
  }

  function publish() {
    state.visible = refreshAvailable && !dismissed
    const current = snapshot()
    for (const listener of listeners) {
      try {
        listener(current)
      } catch (error) {
        console.error('[PWA] 更新状态订阅失败:', error)
      }
    }
  }

  function markRefreshAvailable() {
    refreshAvailable = true
    publish()
  }

  function observeRegistration(nextRegistration) {
    if (!nextRegistration) return
    registration = nextRegistration

    if (registration.waiting && serviceWorker?.controller) {
      markRefreshAvailable()
    }

    registration.addEventListener?.('updatefound', () => {
      const installing = registration.installing
      if (!installing) return
      installing.addEventListener?.('statechange', () => {
        if (installing.state === 'installed' && serviceWorker?.controller) {
          markRefreshAvailable()
        }
      })
    })
  }

  async function initialize() {
    if (initialized) return isSecurePwaContext(locationRef, serviceWorker)
    initialized = true
    if (!isSecurePwaContext(locationRef, serviceWorker)) return false

    try {
      const nextRegistration = await serviceWorker.register(swUrl, {
        scope,
        updateViaCache: 'none',
      })
      observeRegistration(nextRegistration)
      // 启动时顺便问一次浏览器有没有新版本；3s 内不回来就不等它，别卡住首屏。
      await withTimeout(
        nextRegistration?.update?.(),
        updateTimeoutMs,
        setTimer,
        clearTimer,
      )
      return true
    } catch (error) {
      state.error = '检查更新失败'
      publish()
      console.warn('[PWA] Service Worker 注册失败:', error)
      return false
    }
  }

  /** 主动向浏览器要一次更新检查（KDS 常驻，靠 store 定时/回前台调它）。 */
  async function checkForUpdate() {
    if (!registration?.update) return false
    try {
      await registration.update()
      return true
    } catch {
      return false
    }
  }

  function waitForWorkerInstalled(worker, timeoutMs) {
    if (!worker) return Promise.resolve(null)
    // 没有 state 的对象（测试替身、老浏览器）拿不到安装阶段，直接交给激活等待。
    if (worker.state !== 'installing') return Promise.resolve(worker)

    return new Promise((resolve) => {
      let settled = false

      function finish(value) {
        if (settled) return
        settled = true
        clearTimer(timer)
        worker.removeEventListener?.('statechange', onStateChange)
        resolve(value)
      }

      function onStateChange() {
        if (worker.state === 'installed' || worker.state === 'activated') {
          finish(worker)
        } else if (worker.state === 'redundant') {
          finish(null)
        }
      }

      const timer = setTimer(() => finish(null), timeoutMs)
      worker.addEventListener?.('statechange', onStateChange)
    })
  }

  /**
   * 等新 worker 接管页面。三个信号任一即可：controllerchange、worker 自己
   * activated、或（兜底）轮询 registration.active 变成这个 worker。
   * 返回 false 表示没等到 —— 调用方**不能** reload，否则可能白刷一次。
   */
  function waitForWorkerActivated(worker) {
    if (!worker) return Promise.resolve(false)
    if (worker.state === 'activated') return Promise.resolve(true)

    return new Promise((resolve, reject) => {
      let settled = false
      let timer = null
      let poller = null

      function cleanup() {
        if (timer) clearTimer(timer)
        if (poller) clearIntervalFn(poller)
        serviceWorker?.removeEventListener?.('controllerchange', onControllerChange)
        worker.removeEventListener?.('statechange', onStateChange)
      }

      function finish(value) {
        if (settled) return
        settled = true
        cleanup()
        resolve(value)
      }

      function onControllerChange() {
        finish(true)
      }

      function onStateChange() {
        if (worker.state === 'activated') finish(true)
        else if (worker.state === 'redundant') finish(false)
      }

      timer = setTimer(() => finish(false), controllerChangeTimeoutMs)
      serviceWorker?.addEventListener?.('controllerchange', onControllerChange)
      worker.addEventListener?.('statechange', onStateChange)
      poller = setIntervalFn(() => {
        if (registration?.active === worker) finish(true)
      }, activationPollMs)

      if (worker.postMessage) {
        try {
          worker.postMessage({ type: 'SKIP_WAITING' })
        } catch (error) {
          if (settled) return
          settled = true
          cleanup()
          reject(error)
        }
      } else {
        finish(false)
      }
    })
  }

  async function applyUpdate() {
    if (!state.visible || state.applying) return false
    if (!(await confirmApply())) return false

    state.applying = true
    state.error = ''
    publish()

    try {
      // 先催浏览器再查一次：等待中的 worker 可能已经是最新的，也可能还在下载。
      await withTimeout(
        registration?.update?.(),
        updateTimeoutMs,
        setTimer,
        clearTimer,
      )
      let worker = registration?.installing || registration?.waiting || null
      if (!worker) {
        state.applying = false
        state.error = '新版本还没下载好，请稍后再试'
        publish()
        return false
      }

      if (worker.state === 'installing') {
        const installed = await waitForWorkerInstalled(worker, installTimeoutMs)
        if (!installed) {
          state.applying = false
          state.error = '新版本正在下载，完成后会再提示你更新'
          publish()
          return false
        }
        worker = installed
      }

      const activated = await waitForWorkerActivated(worker)
      if (!activated) {
        state.applying = false
        state.error = '新版本已下载，但页面还没切换，请再点一次'
        publish()
        return false
      }

      reload()
      state.applying = false
      publish()
      return true
    } catch (error) {
      state.applying = false
      state.error = error?.message || '更新失败，请稍后重试'
      publish()
      return false
    }
  }

  function dismiss() {
    dismissed = true
    publish()
  }

  function subscribe(listener) {
    listeners.add(listener)
    listener(snapshot())
    return () => listeners.delete(listener)
  }

  return {
    initialize,
    checkForUpdate,
    applyUpdate,
    dismiss,
    subscribe,
    snapshot,
  }
}
