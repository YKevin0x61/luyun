import { reactive } from 'vue'

/**
 * 全局确认/提示弹窗（自绘，替代 window.confirm / window.alert）。
 *
 * 用法：
 *   const { confirm, alert } = useConfirm()
 *   if (!(await confirm('确定删除？', { danger: true }))) return
 *   await alert('已保存')
 *
 * 需要输入框时传 prompt（形状同 components/admin/ConfirmDialog.vue）：
 *   const reason = await confirm('驳回原因', { prompt: { required: true, hint: '写清楚哪里不行' } })
 *   // 取消返回 null
 *
 * 同一时间只保留一个未决弹窗：新的弹窗会把旧的按取消结掉，避免 Promise 永远悬着。
 */
const state = reactive({
  open: false,
  title: '请确认',
  message: '',
  confirmLabel: '确认',
  cancelLabel: '取消',
  danger: false,
  prompt: null,
  alertOnly: false,
})

let resolver = null

function settle(result) {
  state.open = false
  const resolve = resolver
  resolver = null
  if (resolve) resolve(result)
}

export function useConfirm() {
  function ask(options = {}) {
    if (state.open) settle(null)
    return new Promise((resolve) => {
      resolver = resolve
      state.open = true
      state.title = options.title || (options.alert ? '提示' : '请确认')
      state.message = String(options.message ?? '')
      state.confirmLabel = options.confirmLabel || (options.alert ? '知道了' : '确认')
      state.cancelLabel = options.cancelLabel || '取消'
      state.danger = Boolean(options.danger)
      state.prompt = options.prompt || null
      state.alertOnly = Boolean(options.alert)
    })
  }

  function confirm(message, options = {}) {
    return ask({ ...options, message })
  }

  function alert(message, options = {}) {
    return ask({ ...options, message, alert: true }).then(() => undefined)
  }

  return { state, ask, confirm, alert, settle }
}
