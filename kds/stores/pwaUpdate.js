import { defineStore } from 'pinia'
import { PrintQueueManager } from '../utils/storage.js'
import { createPwaUpdateController } from '../utils/pwaUpdate.js'

const UPDATE_CHECK_INTERVAL_MS = 30 * 60 * 1000

let sharedController = null
let updateCheckTimer = null
let visibilityHandler = null

/** KDS 常驻后厨，不会像手机 App 那样天天冷启动：靠定时 + 回前台补一次检查。 */
function startPeriodicUpdateChecks(controller) {
  if (updateCheckTimer || typeof globalThis.setInterval !== 'function') return
  updateCheckTimer = globalThis.setInterval(() => {
    void controller.checkForUpdate()
  }, UPDATE_CHECK_INTERVAL_MS)

  if (typeof globalThis.document?.addEventListener !== 'function') return
  visibilityHandler = () => {
    if (globalThis.document.visibilityState === 'visible') {
      void controller.checkForUpdate()
    }
  }
  globalThis.document.addEventListener('visibilitychange', visibilityHandler)
}

function stopPeriodicUpdateChecks() {
  if (updateCheckTimer) {
    globalThis.clearInterval(updateCheckTimer)
    updateCheckTimer = null
  }
  if (visibilityHandler) {
    globalThis.document?.removeEventListener?.('visibilitychange', visibilityHandler)
    visibilityHandler = null
  }
}

export function confirmPendingPrintUpdate() {
  const queue = PrintQueueManager.getQueue()
  const failed = queue.filter((job) => job?.status === 'failed').length
  const pending = queue.length - failed
  if (pending === 0 && failed === 0) return Promise.resolve(true)

  if (typeof uni === 'undefined' || typeof uni.showModal !== 'function') {
    return Promise.resolve(false)
  }

  return new Promise((resolve) => {
    uni.showModal({
      title: '更新前确认',
      content: `当前还有 ${pending} 个待打印任务、${failed} 个失败任务。更新会重启页面，任务会保留并在恢复后继续处理。`,
      confirmText: '更新并重启',
      cancelText: '稍后',
      success: (result) => resolve(Boolean(result.confirm)),
      fail: () => resolve(false),
    })
  })
}

function reloadKds() {
  if (globalThis.location?.reload) {
    globalThis.location.reload()
    return
  }
  if (typeof uni !== 'undefined' && typeof uni.reLaunch === 'function') {
    uni.reLaunch({ url: '/pages/index/index' })
  }
}

function getController() {
  if (!sharedController) {
    sharedController = createPwaUpdateController({
      confirmApply: confirmPendingPrintUpdate,
      reload: reloadKds,
    })
  }
  return sharedController
}

export function resetPwaUpdateControllerForTests() {
  stopPeriodicUpdateChecks()
  sharedController = null
}

export const usePwaUpdateStore = defineStore('pwaUpdate', {
  state: () => ({
    visible: false,
    applying: false,
    error: '',
    initialized: false,
  }),
  actions: {
    initialize() {
      if (this.initialized) return
      this.initialized = true
      const controller = getController()
      controller.subscribe((state) => {
        this.visible = state.visible
        this.applying = state.applying
        this.error = state.error
      })
      void controller.initialize()
      startPeriodicUpdateChecks(controller)
    },
    dismiss() {
      getController().dismiss()
    },
    apply() {
      return getController().applyUpdate()
    },
  },
})
