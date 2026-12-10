import { computed, reactive, ref } from 'vue'
import { api } from '../api/client'
import { logoutAdminSession } from '../utils/adminLogout'
import { formatTs } from '../utils/backupProgress'

/** Setup page — session / password / API tokens.
 *
 *  `router` 由页面传进来（`views/SetupView.vue` 的 `useRouter()`）：退出登录走的是
 *  `utils/adminLogout.js` 那一处唯一实现（客户端路由 + 带原目标），composable 自己
 *  不引 router 单例 —— 那样单测就没法换一份内存路由。 */
export function useAccountSettings({ showAlert, clearAlert, router }) {
  const sessionUserHint = ref('加载中…')
  /** 只放用户名：总览条的事实列需要短值，完整说明走 hint 文案。 */
  const sessionUsername = ref('')

  async function loadSessionInfo() {
    try {
      const data = await api.get('/api/auth/status')
      if (!data.logged_in) {
        sessionUsername.value = ''
        sessionUserHint.value = '当前未登录，请刷新页面或重新登录。'
        return
      }
      sessionUsername.value = data.username || ''
      sessionUserHint.value = data.username
        ? `已登录为 ${data.username}。退出后需重新输入密码才能访问管理页面。`
        : '已登录。退出后需重新输入密码才能访问管理页面。'
    } catch (err) {
      // Previous raw fetch treated any non-OK as "未登录"; keep that for HTTP errors.
      sessionUsername.value = ''
      if (err && err.status) {
        sessionUserHint.value = '当前未登录，请刷新页面或重新登录。'
        return
      }
      sessionUserHint.value = '无法获取登录状态'
    }
  }

  /** 危险动作：确认弹窗由页面层的两步确认负责（不用浏览器原生 confirm）。
   *  真正的离开交给唯一那处实现（票 10）：客户端路由 + `?next=` 回到本页，
   *  不再整页重载。请求失败也照样离开 —— 会话可能已经没了。 */
  async function handleLogout() {
    await logoutAdminSession(router)
  }

  const changePwdForm = reactive({ oldPassword: '', newPassword: '' })
  const changingPwd = ref(false)
  const changePwdBtnLabel = computed(() => (changingPwd.value ? '更新中…' : '更新密码'))

  async function onChangePassword() {
    clearAlert()
    changingPwd.value = true
    try {
      await api.post('/api/auth/change-password', {
        old_password: changePwdForm.oldPassword,
        new_password: changePwdForm.newPassword,
      })
      showAlert('success', '密码已更新')
      changePwdForm.oldPassword = ''
      changePwdForm.newPassword = ''
    } catch (err) {
      showAlert('error', '修改密码失败：' + err.message)
    } finally {
      changingPwd.value = false
    }
  }

  // ── 扫码登录总开关（设置页）────────────────────────────────────────────
  /** 三个字段都由后端给：`enabled` 是**生效值**，`deployEnabled` 是部署配置那道硬闸
   *  （`QR_LOGIN_ENABLED`），`updatedAt` 供界面说明"什么时候改的"。
   *  这里拨的是运行期开关（`app_settings` 一行 JSON），与部署配置不是一回事：
   *  部署配置关着时后端会 409 拒绝，控件据 `deployEnabled` 置灰。 */
  const loginQr = reactive({
    enabled: true,
    deployEnabled: true,
    loaded: false,
    loading: false,
    saving: false,
    error: '',
    updatedAt: '',
  })

  function applyLoginQr(data) {
    loginQr.enabled = data?.enabled !== false
    loginQr.deployEnabled = data?.deploy_enabled !== false
    loginQr.updatedAt = data?.updated_at || ''
    loginQr.loaded = true
    loginQr.error = ''
  }

  async function loadLoginQrSettings() {
    loginQr.loading = true
    loginQr.error = ''
    try {
      applyLoginQr(await api.get('/api/login-qr/settings'))
    } catch (err) {
      // 读不到就只说读不到，不把开关预设成"关"：写不写由后端判，前端猜错了
      // 反而会让人以为功能被自己关掉了。
      loginQr.error = err.message || '加载失败'
    } finally {
      loginQr.loading = false
    }
  }

  /** 拨开关。返回是否保存成功 —— 失败时调用方要把 checkbox 拨回原位。 */
  async function setLoginQrEnabled(enabled) {
    clearAlert()
    loginQr.saving = true
    try {
      applyLoginQr(await api.put('/api/login-qr/settings', { enabled }))
      showAlert('success', enabled ? '扫码登录已开启' : '扫码登录已关闭')
      return true
    } catch (err) {
      showAlert('error', '保存失败：' + err.message)
      return false
    } finally {
      loginQr.saving = false
    }
  }

  const tokenLabel = ref('')
  const tokens = ref([])
  const tokensLoading = ref(false)
  const tokensError = ref('')
  const generatingToken = ref(false)
  const genTokenBtnLabel = computed(() => (generatingToken.value ? '生成中…' : '生成新 Token'))

  async function loadTokenList() {
    tokensLoading.value = true
    tokensError.value = ''
    try {
      const data = await api.get('/api/auth/tokens')
      tokens.value = data.tokens || []
    } catch (err) {
      tokensError.value = err.message || '加载失败'
    } finally {
      tokensLoading.value = false
    }
  }

  const tokenModal = reactive({ show: false, plaintext: '' })
  const copyLabel = ref('复制')

  async function genToken() {
    clearAlert()
    generatingToken.value = true
    try {
      const label = tokenLabel.value.trim()
      const data = await api.post('/api/auth/token', { label })
      tokenModal.plaintext = data.api_token
      tokenModal.show = true
      tokenLabel.value = ''
      await loadTokenList()
    } catch (err) {
      showAlert('error', '生成 Token 失败：' + err.message)
    } finally {
      generatingToken.value = false
    }
  }

  /** 危险动作：确认弹窗由页面层的两步确认负责（不用浏览器原生 confirm）。 */
  async function revokeToken(prefix) {
    try {
      await api.delete('/api/auth/token/' + encodeURIComponent(prefix))
      showAlert('success', 'Token 已撤销')
      await loadTokenList()
    } catch (err) {
      showAlert('error', '撤销失败：' + err.message)
    }
  }

  function closeTokenModal() {
    tokenModal.show = false
    tokenModal.plaintext = ''
    copyLabel.value = '复制'
  }

  async function copyToken() {
    try {
      await navigator.clipboard.writeText(tokenModal.plaintext)
      copyLabel.value = '已复制'
      setTimeout(() => {
        copyLabel.value = '复制'
      }, 2000)
    } catch (_) {
      showAlert('error', '复制失败，请手动选择复制')
    }
  }

  return {
    sessionUserHint,
    sessionUsername,
    loadSessionInfo,
    handleLogout,
    changePwdForm,
    changingPwd,
    changePwdBtnLabel,
    onChangePassword,
    loginQr,
    loadLoginQrSettings,
    setLoginQrEnabled,
    tokenLabel,
    tokens,
    tokensLoading,
    tokensError,
    generatingToken,
    genTokenBtnLabel,
    loadTokenList,
    formatTs,
    tokenModal,
    copyLabel,
    genToken,
    revokeToken,
    closeTokenModal,
    copyToken,
  }
}
