<script setup>
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { LOGIN_PATH, QR_CONFIRM_PATH } from '../utils/loginNext'
import {
  confirmQrTicket,
  peekQrTicket,
  rejectQrTicket,
  scanQrTicket,
} from '../utils/loginQr'

/** 手机端的确认页（ADR 0173）：扫码之后落到这里。
 *
 *  这一页**不产生会话**，也不下任何 cookie 到被登录设备 —— 它只是把票从
 *  「待扫码」推到「已扫码」，再由手机主人点确认推到「已确认」。真正签会话发生在
 *  电脑那次轮询的响应里，所以登录态一定落在展示端。
 *
 *  phase 与用户的每一种处境对齐：
 *  - loading    正在读票
 *  - ready      票已锁在你名下，等确认
 *  - confirmed  已确认，回电脑上继续
 *  - cancelled  已取消
 *  - dead       票过期 / 不存在 / 已被别处用掉
 *  - taken      票已经被**另一个同身份账号**扫走（同事先扫到了）
 *  - mismatch   手机上登的是另一种身份（员工扫了超管的码）
 *  - error      网络或服务端异常
 */
const route = useRoute()
const router = useRouter()

const phase = ref('loading')
const busy = ref(false)
const errorText = ref('')
const view = ref(null)
const purpose = ref('')
const device = ref({ browser: '', os: '' })

const ticketId = computed(() => String(route.query.t || ''))
const queryPurpose = computed(() => String(route.query.p || ''))

/** 登录页回来时用的地址：把当前这一页原样带回去，登录完自动回到这里。 */
const selfPath = computed(() => {
  const params = new URLSearchParams({ t: ticketId.value })
  if (queryPurpose.value) params.set('p', queryPurpose.value)
  return QR_CONFIRM_PATH + '?' + params.toString()
})

const isStaff = computed(() => (view.value && view.value.purpose ? view.value.purpose : queryPurpose.value) === 'staff')

const title = computed(() => {
  if (phase.value === 'loading') return '正在读取二维码'
  if (phase.value === 'ready') return '确认扫码登录'
  if (phase.value === 'confirmed') return '已确认登录'
  if (phase.value === 'cancelled') return '已取消登录'
  if (phase.value === 'taken') return '二维码已被占用'
  if (phase.value === 'mismatch') return '身份不匹配'
  if (phase.value === 'dead') return '二维码已失效'
  return '出了点问题'
})

const subtitle = computed(() => {
  if (phase.value === 'ready') {
    return isStaff.value
      ? '确认后，这台设备会用你的员工身份登录'
      : '确认后，这台设备会登录管理后台'
  }
  // 收尾那几态（已确认 / 已取消 / 身份不匹配）只留正文一句话：
  // 副标题再写一遍同一件事，页面上就会并排出现两句一模一样的话。
  return ''
})

/** 身份不匹配时的正文：既说清哪边不对，也说清下一步怎么走。 */
const mismatchText = computed(() =>
  isStaff.value
    ? '这张二维码要用「员工」身份扫。这台手机现在登的是超级管理员 —— 换成员工账号登录后再来扫这张码。'
    : '这张二维码要用「超级管理员」身份扫。这台手机现在登的是员工端 —— 换成超管账号登录后再来扫这张码。',
)

/** 票被别人扫走时的正文：说清是谁、也说清下一步谁该动。 */
const takenText = computed(() => {
  const who = (view.value && view.value.scanned_by && view.value.scanned_by.name) || '另一个账号'
  return `这张二维码已经被「${who}」扫走了。请让电脑前的人点「刷新二维码」生成新的，再扫一次。`
})

onMounted(() => {
  void load()
})

async function load() {
  if (!ticketId.value) {
    phase.value = 'dead'
    errorText.value = '这个链接不完整，请重新扫一次二维码'
    return
  }
  let data
  try {
    data = await peekQrTicket(ticketId.value)
  } catch (err) {
    if (err && (err.status === 404 || err.status === 410)) {
      phase.value = 'dead'
      errorText.value = err.message || '二维码已失效，请在电脑上重新生成'
      return
    }
    phase.value = 'error'
    errorText.value = (err && err.message) || '读不到二维码信息，请重试'
    return
  }
  view.value = data
  purpose.value = data.purpose || queryPurpose.value
  device.value = describeDevice(data.login_device && data.login_device.ua)

  if (data.status === 'confirmed' || data.status === 'consumed') {
    phase.value = 'confirmed'
    return
  }
  if (data.status === 'cancelled') {
    phase.value = 'cancelled'
    return
  }
  if (data.status === 'expired') {
    phase.value = 'dead'
    errorText.value = '二维码已过期，请在电脑上刷新后重新扫码'
    return
  }

  // 手机上没有任何登录态 -> 去登录页，登录完自动回到这一页（复用现有 next 回跳）。
  const kinds = Array.isArray(data.signed_in_kinds) ? data.signed_in_kinds : []
  if (!kinds.length) {
    goLogin()
    return
  }
  if (!kinds.includes(purpose.value)) {
    phase.value = 'mismatch'
    return
  }

  if (data.status === 'scanned') {
    // 票已经锁在某个身份上。`by_me` 是服务端按 kind + ref 算的：
    // - 锁在我名下（自己刚才扫的 / 这一页刷新过）→ 直接进确认态；
    // - 锁在别人名下（同事的账号先扫到了）→ 这里绝不能再去 scan，那只会换来
    //   一个 409；直接说清「被谁扫了、下一步去电脑上刷新」。
    phase.value = data.by_me ? 'ready' : 'taken'
    return
  }
  await markScanned()
}

/** 先「锁票」再让人确认：锁定只是告诉电脑「有人扫了」，不是授权。 */
async function markScanned() {
  phase.value = 'loading'
  try {
    const data = await scanQrTicket(ticketId.value)
    if (data) view.value = { ...view.value, ...data }
    phase.value = 'ready'
  } catch (err) {
    handleActionError(err)
  }
}

async function doConfirm() {
  if (busy.value) return
  busy.value = true
  try {
    await confirmQrTicket(ticketId.value)
    phase.value = 'confirmed'
  } catch (err) {
    handleActionError(err)
  } finally {
    busy.value = false
  }
}

async function doReject() {
  if (busy.value) return
  busy.value = true
  try {
    await rejectQrTicket(ticketId.value)
    phase.value = 'cancelled'
  } catch (err) {
    handleActionError(err)
  } finally {
    busy.value = false
  }
}

function handleActionError(err) {
  const status = err && err.status
  if (status === 401) {
    goLogin()
    return
  }
  if (status === 403) {
    phase.value = 'mismatch'
    return
  }
  if (status === 410) {
    phase.value = 'dead'
    errorText.value = (err && err.message) || '二维码已过期，请在电脑上刷新后重新扫码'
    return
  }
  if (status === 409) {
    // 服务端只为「被别人扫走」单独写了一句「…已经被另一个账号扫描了…」。
    // 响应体里没有机器码（detail 是给人看的句子），只能认这句话；认不到就是
    // 票真的关了（已用掉 / 已取消）。
    const message = (err && err.message) || ''
    if (message.indexOf('另一个账号') !== -1) {
      phase.value = 'taken'
      return
    }
    phase.value = 'dead'
    errorText.value = message || '这张二维码已经不能再使用了'
    return
  }
  phase.value = 'error'
  errorText.value = (err && err.message) || '操作失败，请重试'
}

function goLogin() {
  phase.value = 'loading'
  router.replace({ path: LOGIN_PATH, query: { next: selfPath.value } })
}

/** 把 UA 说成人话：确认页上要让人认出「是不是自己那台电脑」。 */
function describeDevice(ua) {
  const text = String(ua || '')
  let os = ''
  if (/Android/i.test(text)) os = 'Android'
  else if (/iPhone|iPad|iPod/i.test(text)) os = 'iOS'
  else if (/Windows/i.test(text)) os = 'Windows'
  else if (/Mac OS X|Macintosh/i.test(text)) os = 'macOS'
  else if (/Linux/i.test(text)) os = 'Linux'
  let browser = ''
  if (/Edg\//i.test(text)) browser = 'Edge'
  else if (/OPR\/|Opera/i.test(text)) browser = 'Opera'
  else if (/Firefox\//i.test(text)) browser = 'Firefox'
  else if (/Chrome\//i.test(text) || /CriOS/i.test(text)) browser = 'Chrome'
  else if (/Safari\//i.test(text)) browser = 'Safari'
  if (!browser && !os) return { browser: '未知设备', os: '' }
  return { browser: browser || '浏览器', os: os || '未知系统' }
}

const deviceLabel = computed(() => {
  const parts = [device.value.browser, device.value.os].filter(Boolean)
  return parts.length ? parts.join(' · ') : '未知设备'
})

const loginIp = computed(() => {
  const ip = view.value && view.value.login_device ? view.value.login_device.ip : ''
  return ip || '未知'
})
</script>

<template>
  <div class="confirm-page">
    <div class="confirm-card">
      <header class="confirm-head">
        <p class="confirm-brand">厨务管家</p>
        <h1 class="confirm-title">{{ title }}</h1>
        <p v-if="subtitle" class="confirm-subtitle">{{ subtitle }}</p>
      </header>

      <p v-if="phase === 'loading'" class="confirm-body loading">正在读取二维码…</p>

      <div v-else-if="phase === 'ready'" class="confirm-body">
        <div class="device-box">
          <p class="device-label">发起登录的设备</p>
          <p class="device-main">{{ deviceLabel }}</p>
          <p class="device-meta">IP {{ loginIp }}</p>
        </div>
        <p class="device-warn">确认后，这台设备会立刻登录你的账号，请先确认是你自己的设备。</p>
        <div class="confirm-actions">
          <button type="button" class="act act-primary" :disabled="busy" @click="doConfirm">
            {{ busy ? '处理中…' : '确认登录' }}
          </button>
          <button type="button" class="act" :disabled="busy" @click="doReject">取消</button>
        </div>
      </div>

      <div v-else-if="phase === 'confirmed'" class="confirm-body">
        <p class="state-mark is-ok">✓</p>
        <p class="state-text">已确认，请回到电脑上继续。</p>
      </div>

      <div v-else-if="phase === 'cancelled'" class="confirm-body">
        <p class="state-mark">×</p>
        <p class="state-text">这一次扫码登录已取消，电脑上不会登录。</p>
      </div>

      <div v-else-if="phase === 'taken'" class="confirm-body">
        <p class="state-mark">!</p>
        <p class="state-text">{{ takenText }}</p>
      </div>

      <div v-else-if="phase === 'mismatch'" class="confirm-body">
        <p class="state-mark">!</p>
        <p class="state-text">{{ mismatchText }}</p>
        <div class="confirm-actions">
          <button type="button" class="act act-primary" @click="goLogin">换一个账号登录</button>
        </div>
      </div>

      <div v-else class="confirm-body">
        <p class="state-mark">!</p>
        <p class="state-text">{{ errorText }}</p>
        <div class="confirm-actions">
          <button type="button" class="act" @click="load">重新读取</button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.confirm-page {
  min-height: 100vh;
  min-height: 100dvh;
  display: grid;
  place-items: center;
  padding: 20px;
  box-sizing: border-box;
  background:
    radial-gradient(900px 520px at 18% -8%, color-mix(in srgb, var(--accent) 22%, transparent), transparent 62%),
    radial-gradient(760px 480px at 88% 108%, color-mix(in srgb, var(--green) 14%, transparent), transparent 60%),
    var(--bg);
  color: var(--text);
  font-family: inherit;
}

.confirm-card {
  width: 100%;
  max-width: 392px;
  padding: 26px 22px 22px;
  border-radius: 18px;
  background: var(--card);
  border: 1px solid var(--border);
  box-shadow: var(--paper-shadow);
}

.confirm-head {
  text-align: center;
  margin-bottom: 18px;
}

.confirm-brand {
  font-size: var(--fs-12);
  letter-spacing: .22em;
  color: var(--text-dim);
  margin: 0 0 10px;
}

.confirm-title {
  font-size: var(--fs-20);
  font-weight: 700;
  margin: 0;
}

.confirm-subtitle {
  margin: 8px 0 0;
  font-size: var(--fs-13);
  line-height: 1.6;
  color: var(--text-dim);
}

.confirm-body {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.loading {
  padding: 24px 0;
  text-align: center;
  font-size: var(--fs-13);
  color: var(--text-dim);
}

/* 设备信息：确认页上最要紧的一块，读的人靠它判断「是不是我自己那台电脑」。 */
.device-box {
  padding: 14px 16px;
  border-radius: 12px;
  border: 1px solid var(--border);
  background: var(--card2);
  text-align: center;
}

.device-label {
  margin: 0 0 6px;
  font-size: var(--fs-12);
  color: var(--text-dim);
}

.device-main {
  margin: 0;
  font-size: var(--fs-16);
  font-weight: 600;
}

.device-meta {
  margin: 4px 0 0;
  font-size: var(--fs-12);
  color: var(--text-dim);
  font-variant-numeric: tabular-nums;
}

.device-warn {
  margin: 0;
  font-size: var(--fs-12);
  line-height: 1.65;
  color: var(--text-dim);
  text-align: center;
}

.confirm-actions {
  display: flex;
  flex-direction: column;
  gap: 10px;
  margin-top: 2px;
}

/* 不用全局 .btn：这一页是独立入口，视觉上要跟登录卡片同一套，不吃后台的按钮配色。 */
.act {
  min-height: 46px;
  padding: 0 16px;
  border-radius: 10px;
  border: 1px solid var(--border);
  background: var(--card2);
  color: var(--text);
  font-size: var(--fs-14);
  font-family: inherit;
  cursor: pointer;
  transition: background .15s ease, border-color .15s ease, opacity .15s ease;
}
.act:hover:not(:disabled) {
  border-color: var(--border);
}
.act:disabled {
  opacity: .55;
  cursor: not-allowed;
}
.act-primary {
  background: var(--accent);
  border-color: var(--accent);
  color: var(--bg);
  font-weight: 600;
}

.state-mark {
  margin: 6px auto 0;
  width: 52px;
  height: 52px;
  border-radius: 50%;
  display: grid;
  place-items: center;
  font-size: var(--fs-24);
  font-weight: 700;
  border: 1px solid var(--border);
  color: var(--text-dim);
}
.state-mark.is-ok {
  color: var(--green);
  border-color: var(--green);
  background: color-mix(in srgb, var(--green) 14%, transparent);
}

.state-text {
  margin: 0;
  font-size: var(--fs-13);
  line-height: 1.7;
  color: var(--text-dim);
  text-align: center;
}

@media (max-width: 430px) {
  .confirm-card {
    padding: 22px 18px 18px;
  }
  .confirm-title {
    font-size: var(--fs-16);
  }
}
</style>
